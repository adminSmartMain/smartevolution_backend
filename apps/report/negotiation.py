"""Shared read model for the summary, purchase order and integration."""
from decimal import Decimal

from rest_framework import serializers

from apps.operation.utils.penny_allocation import as_decimal


def verify_deposits(op_id, expected):
    from apps.administration.models import EmitterDeposit

    rows = EmitterDeposit.objects.filter(operation__opId=op_id, state=True).values_list('pk', 'updated_at')
    version = serializers.DateTimeField()
    current = {str(key): version.to_representation(updated) if updated else None for key, updated in rows}
    if current != expected:
        raise serializers.ValidationError({'detail': 'Los giros cambiaron. Recarga antes de guardar.'})


def pdf_summary_totals(summary, deposits):
    paid = sum((as_decimal(row.amount) for row in deposits if row.state), Decimal(0))
    return {
        'totalDiscounts': summary.totalDiscounts,
        'totalDeposits': paid,
        'total': summary.total,
        'pendingToDeposit': as_decimal(summary.total) - paid - as_decimal(summary.manualAdjustment),
    }


def summary_context(summary):
    from apps.administration.models import EmitterDeposit
    from apps.report.api.models.pendingAccounts.index import PendingAccount

    deposits = list(EmitterDeposit.objects.filter(
        operation__opId=summary.opId, state=True).select_related('bank').order_by('-created_at', 'id'))
    fields = (
        'opId date emitter payer emitterId payerId futureValue payedPercent valueToDiscount '
        'discountTax discountedDays SMDiscount investorValue investorDiscount '
        'commissionValueBeforeTaxes operationValue tableCommission iva retIva retIca '
        'retFte billValue billId manualAdjustment'
    )
    header = {key: getattr(summary, key) for key in fields.split()}
    header.update(pdf_summary_totals(summary, deposits))
    header['observations'] = summary.observations or 'SIN OBSERVACIONES'
    report = purchase_report(summary)
    if report['billsList']:
        header['date'] = report['opDate']
    return {
        'sellReport': report,
        'negotiationSummary': header,
        'pendingAccounts': list(PendingAccount.objects.filter(
            opId=summary.opId, state=True).order_by('-created_at', 'id').values('description', 'amount', 'date')),
        'emitterDeposits': [{
            'beneficiary': row.beneficiary, 'date': row.date, 'amount': row.amount,
            'state': row.state, 'bankAccount': f'{row.bank.description} - {row.accountNumber}',
        } for row in deposits],
    }


def purchase_report(summary):
    from apps.client.models import LegalRepresentative
    from apps.operation.models import PreOperation

    rows = list(PreOperation.objects.filter(opId=summary.opId).select_related(
        'bill', 'investor', 'emitter__broker', 'emitter__type_identity').order_by('opDate', 'id'))
    if not rows:
        return {'billsList': []}

    def name(person):
        if not person:
            return ''
        return person.social_reason or f'{person.first_name or ""} {person.last_name or ""}'.strip()

    emitter = rows[0].emitter
    representative = LegalRepresentative.objects.filter(client=emitter).select_related('type_identity').first()
    return {
        'opId': summary.opId, 'opDate': rows[0].opDate, 'operations': len(rows), 'bills': len(rows),
        'emitterName': summary.emitter, 'emitterDocumentNumber': summary.emitterId,
        'emitterTypeDocument': emitter.type_identity.description,
        'emitterAddress': emitter.address, 'emitterEmail': emitter.email,
        'emitterPhoneNumber': emitter.phone_number, 'emitterBroker': name(emitter.broker),
        'sell': summary.investorValue, 'nominal': summary.valueToDiscount, 'future': summary.futureValue,
        'legalRepresentative': name(representative),
        'legalRepresentativeDocumentNumber': getattr(representative, 'document_number', ''),
        'legalRepresentativeTypeDocument': representative.type_identity.description if representative else '',
        'legalRepresentativePhone': getattr(representative, 'phone_number', ''),
        'legalRepresentativeEmail': getattr(representative, 'email', ''),
        'billsList': [{
            'id': row.bill_id, 'dateOP': row.opDate.strftime('%d/%m/%Y'), 'probDate': row.probableDate,
            'dateExp': row.opExpiration.strftime('%d/%m/%Y'), 'doc': 'FACT', 'number': row.bill.billId,
            'emitter': row.bill.emitterName, 'payer': row.bill.payerName, 'invTax': row.investorTax,
            'daysOP': row.operationDays, 'VRBuy': row.presentValueInvestor, 'VRFuture': row.payedAmount,
            'VRAmount': row.amount, 'totalGM': row.GM, 'billFraction': row.billFraction or 0,
            'Desc': row.payedPercent, 'TasaDesc': row.discountTax,
            'investor': {k: getattr(row.investor, k) for k in (
                'document_number', 'social_reason', 'first_name', 'last_name')},
        } for row in rows],
    }
