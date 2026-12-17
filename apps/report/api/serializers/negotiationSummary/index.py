# Rest Framework
from rest_framework import serializers
# Serializers
from apps.report.api.serializers.pendingAccount.index import PendingAccountSerializer
from apps.administration.api.serializers.emitterDeposit.index import EmitterDepositSerializer, EmitterDepositNSSerializer
# Utils
from apps.report.api.models.index import NegotiationSummary
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from decimal import Decimal
from apps.base.utils.index import gen_uuid

# Models 
from apps.report.api.models.pendingAccounts.index import PendingAccount
from apps.administration.api.models.emitterDeposit.index import EmitterDeposit
from apps.operation.models import PreOperation, OperationLog
from apps.operation.utils.penny_allocation import as_decimal, build_summary_settlement, round_cop, settle_operations


DISCOUNT_FIELDS = ('description', 'amount', 'date', 'third', 'accountingControl', 'typeExpenditure')


def unchanged(row, values):
    for field, value in values.items():
        if field in ('third', 'accountingControl', 'typeExpenditure'):
            if getattr(row, field + '_id') != getattr(value, 'pk', None):
                return False
        elif field != 'opId' and getattr(row, field) != value:
            return False
    return True


class NegotiationSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = NegotiationSummary
        fields = '__all__'
        extra_kwargs = {'billId': {'allow_blank': True}}

    def validate_opId(self, value):
        if not value.isascii() or not value.isdigit() or not 0 < int(value) < 2**63:
            raise serializers.ValidationError('Número de operación inválido.')
        return str(int(value))

    def validate_billId(self, value):
        # Older clients send the prefix alone before an invoice is issued.
        return '' if value.upper() == 'FE-' else value

    def create(self, validated_data):
        incoming = self.context['request'].data.get('pendingAccounts', [])
        if not isinstance(incoming, list) or any(not isinstance(row, dict) for row in incoming):
            raise serializers.ValidationError({'pendingAccounts': 'Lista de descuentos inválida.'})
        op_id = validated_data['opId']
        rows = []
        for item in incoming:
            if item.get('id') or str(item.get('opId', op_id)) != op_id:
                raise serializers.ValidationError({'pendingAccounts': 'El descuento no pertenece a esta operación.'})
            payload = {k: item[k] for k in DISCOUNT_FIELDS if k in item}
            row = PendingAccountSerializer(data={**payload, 'opId': op_id}, context=self.context)
            row.is_valid(raise_exception=True)
            rows.append(row)
        self._apply_settlement(validated_data)
        if PendingAccount.objects.filter(opId=op_id, state=True).exists():
            raise serializers.ValidationError({'pendingAccounts': 'Existen descuentos previos. Requieren conciliación.'})
        validated_data['id'] = gen_uuid()
        validated_data['created_at'] = timezone.now()
        validated_data['user_created_at'] = self.context['request'].user
        summary = NegotiationSummary.objects.create(**validated_data)
        if rows:
            saved = [row.save() for row in rows]
            user = self.context['request'].user
            OperationLog.objects.create(
                id=gen_uuid(), opId=op_id, source='SETTLEMENT', action='CREATE_DISCOUNTS',
                status='SUCCESS', message='Descuentos registrados con el resumen',
                extra_data={'summary': str(summary.pk), 'discounts': [
                    {'id': str(row.pk), 'amount': str(row.amount)} for row in saved]},
                user_id_ref=str(user.pk), user_email=user.email)
        return summary

    def update(self, instance, validated_data):
        instance = NegotiationSummary.objects.select_for_update().get(pk=instance.pk)
        if validated_data.get('opId', instance.opId) != instance.opId:
            raise serializers.ValidationError({'opId': 'No se puede cambiar la operación del resumen.'})
        if set(validated_data) - {'opId', 'observations', 'billId', 'manualAdjustment'}:
            raise serializers.ValidationError({'detail': 'No se pueden modificar los valores originales de la operación.'})
        request_data = self.context['request'].data
        original = request_data.get('expectedSummary')
        if original is not None and original != summary_version(instance):
            raise serializers.ValidationError({'detail': 'Otro usuario modificó el resumen. Recarga antes de guardar.'})
        if 'expectedDeposits' in request_data:
            from apps.report.negotiation import verify_deposits
            verify_deposits(instance.opId, request_data['expectedDeposits'])
        incoming = request_data.get('pendingAccounts')
        if not isinstance(incoming, list):
            raise serializers.ValidationError({'pendingAccounts': 'Envía la lista de descuentos actualizada.'})
        if any(not isinstance(item, dict) for item in incoming):
            raise serializers.ValidationError({'pendingAccounts': 'Cada descuento debe contener datos válidos.'})
        existing = {str(item.pk): item for item in PendingAccount.objects.select_for_update().filter(opId=instance.opId, state=True)}
        received_ids = [str(item['id']) for item in incoming if item.get('id')]
        expected = self.context['request'].data.get('expectedPendingAccounts')
        if not isinstance(expected, list) or any(not isinstance(item, dict) or not item.get('id') for item in expected):
            raise serializers.ValidationError({'pendingAccounts': 'Recarga el resumen antes de guardar los descuentos.'})
        expected_by_id = {str(item['id']): item.get('updated_at') for item in expected}
        if (len(expected_by_id) != len(expected) or set(expected_by_id) != set(existing)
                or len(received_ids) != len(set(received_ids)) or not set(received_ids).issubset(existing)):
            raise serializers.ValidationError({'pendingAccounts': 'Los descuentos existentes cambiaron. Recarga el resumen y vuelve a intentarlo.'})
        removed = request_data.get('removedPendingAccountIds', [])
        if (not isinstance(removed, list) or not all(isinstance(key, str) for key in removed)
                or len(removed) != len(set(removed)) or set(removed) != set(existing) - set(received_ids)):
            raise serializers.ValidationError({'pendingAccounts': 'Faltan descuentos sin anulación explícita. Recarga el resumen.'})
        for item_id, item in existing.items():
            expected_date = expected_by_id[item_id]
            try:
                expected_date = parse_datetime(expected_date) if expected_date else None
            except (TypeError, ValueError):
                raise serializers.ValidationError({'pendingAccounts': 'La versión de los descuentos no es válida. Recarga el resumen.'})
            if (expected_by_id[item_id] and expected_date is None) or expected_date != item.updated_at:
                raise serializers.ValidationError({'pendingAccounts': 'Los descuentos existentes cambiaron. Recarga el resumen y vuelve a intentarlo.'})
        serializers_to_save = []
        total_discounts = Decimal('0')
        for item in incoming:
            item_id = str(item['id']) if item.get('id') else None
            payload = {key: item[key] for key in DISCOUNT_FIELDS if key in item}
            payload['opId'] = instance.opId
            serializer = PendingAccountSerializer(existing.get(item_id), data=payload,
                                                  partial=bool(item_id), context=self.context)
            serializer.is_valid(raise_exception=True)
            amount = as_decimal(serializer.validated_data.get('amount', existing[item_id].amount if item_id else 0))
            total_discounts += amount
            serializers_to_save.append((serializer, existing.get(item_id)))
        changed = bool(removed) or any(
            not row or not unchanged(row, serializer.validated_data)
            for serializer, row in serializers_to_save
        )
        adjustment = validated_data.get('manualAdjustment', instance.manualAdjustment)
        if not changed and adjustment == instance.manualAdjustment:
            # Metadata edits must not rewrite historical discounts or re-settle amounts.
            fields = [field for field in ('billId', 'observations') if field in validated_data]
            if fields:
                for field in fields:
                    setattr(instance, field, validated_data[field])
                instance.updated_at = timezone.now()
                instance.user_updated_at = self.context['request'].user
                instance.save(update_fields=fields + ['updated_at', 'user_updated_at'])
            return instance

        total = round_cop(as_decimal(instance.valueToDiscount) - as_decimal(instance.investorDiscount)
                          - as_decimal(instance.billValue) - total_discounts)
        deposits = sum((as_decimal(item.amount) for item in EmitterDeposit.objects.filter(
            operation__opId=instance.opId, state=True)), Decimal('0'))
        if not changed:
            total = as_decimal(instance.total)
            total_discounts = as_decimal(instance.totalDiscounts)
        if adjustment != instance.manualAdjustment and adjustment > total - deposits:
            raise serializers.ValidationError({'manualAdjustment': 'El ajuste supera el saldo disponible.'})
        pending = total - deposits - as_decimal(adjustment)
        def snapshot(item):
            return {'id': str(item.pk), 'amount': str(item.amount), 'description': item.description,
                    'date': str(item.date) if item.date else None, 'third': str(item.third_id) if item.third_id else None,
                    'accountingControl': str(item.accountingControl_id) if item.accountingControl_id else None,
                    'typeExpenditure': str(item.typeExpenditure_id) if item.typeExpenditure_id else None}
        discounts_before = [snapshot(item) for item in existing.values()]
        saved = [row if row and unchanged(row, serializer.validated_data) else serializer.save()
                 for serializer, row in serializers_to_save]
        for item_id in removed:
            row = existing[item_id]
            row.state = False
            row.user_updated_at = self.context['request'].user
            row.updated_at = timezone.now()
            row.save(update_fields=['state', 'user_updated_at', 'updated_at'])
        before = {'totalDiscounts': str(instance.totalDiscounts), 'total': str(instance.total),
                  'pendingToDeposit': str(instance.pendingToDeposit)}
        before['manualAdjustment'] = str(instance.manualAdjustment)
        instance.manualAdjustment = adjustment
        instance.totalDiscounts = int(round_cop(total_discounts))
        instance.total = int(total)
        instance.totalDeposits = int(round_cop(deposits))
        instance.pendingToDeposit = int(round_cop(pending))
        instance.observations = validated_data.get('observations', instance.observations)
        instance.user_updated_at = self.context['request'].user
        instance.updated_at = timezone.now()
        update_fields = ['manualAdjustment', 'totalDiscounts', 'total', 'totalDeposits', 'pendingToDeposit',
                         'observations', 'user_updated_at', 'updated_at']
        if 'billId' in validated_data:
            instance.billId = validated_data['billId']
            update_fields.append('billId')
        instance.save(update_fields=update_fields)
        discounts_after = [snapshot(item) for item in saved]
        if discounts_before != discounts_after or before['manualAdjustment'] != str(adjustment):
            OperationLog.objects.create(
                id=gen_uuid(), opId=instance.opId, source='SETTLEMENT', action='UPDATE_DISCOUNTS',
                status='SUCCESS', message='Descuentos actualizados en el resumen de negociación',
                extra_data={'before': before, 'after': {'manualAdjustment': str(adjustment), 'totalDiscounts': str(instance.totalDiscounts),
                            'total': str(instance.total), 'pendingToDeposit': str(instance.pendingToDeposit)},
                            'discounts_before': discounts_before, 'discounts_after': discounts_after},
                user_email=getattr(self.context['request'].user, 'email', None),
                user_id_ref=str(getattr(self.context['request'].user, 'id', '')),
            )
        return instance

    def _apply_settlement(self, validated_data, fallback_op_id=None):
        """Settle detail rows and derive headers in one backend-owned path."""
        op_id = validated_data.get('opId', fallback_op_id)
        if not op_id:
            return
        operations = list(
            PreOperation.objects.select_for_update().filter(opId=op_id).order_by('id')
        )
        if not operations:
            raise serializers.ValidationError({'opId': 'La operación no tiene detalles para liquidar.'})

        # The locked operation rows serialize concurrent confirmations.  Once
        # the first transaction creates its summary, a repeated confirmation
        # observes it here and cannot apply a second settlement.
        if self.instance is None and NegotiationSummary.objects.filter(opId=op_id).exists():
            raise serializers.ValidationError({
                'opId': 'La operación ya cuenta con una liquidación confirmada.'
            })

        request_data = self.context['request'].data
        if 'expectedDeposits' in request_data:
            from apps.report.negotiation import verify_deposits
            verify_deposits(op_id, request_data['expectedDeposits'])
        operations, settlement_audit = settle_operations(operations)
        settlement = build_summary_settlement(operations, validated_data)
        pending_accounts = self.context['request'].data.get('pendingAccounts', [])
        total_discounts = sum(
            (as_decimal(item.get('amount')) for item in pending_accounts), Decimal('0')
        )
        total_deposits = sum(
            (as_decimal(deposit.amount)
             for deposit in EmitterDeposit.objects.filter(operation__opId=op_id, state=1)),
            Decimal('0'),
        )
        settlement['totalDeposits'] = round_cop(total_deposits)
        settlement['totalDiscounts'] = round_cop(total_discounts)
        settlement['total'] = round_cop(
            settlement['valueToDiscount'] - settlement['investorDiscount'] - settlement['billValue'] - settlement['totalDiscounts']
        )
        manual_adjustment = round_cop(validated_data.get('manualAdjustment', 0))
        if manual_adjustment > settlement['total'] - total_deposits:
            raise serializers.ValidationError({
                'manualAdjustment': 'El ajuste manual supera el saldo autorizado para desembolsar.'
            })
        validated_data['manualAdjustment'] = manual_adjustment
        validated_data['settlementVersion'] = 1
        validated_data['roundingPolicy'] = 'LARGEST_NOMINAL_HALF_UP_V1'
        validated_data['settlementDimensions'] = {
            'by_bill': {},
            'by_investor': {},
        }
        for operation in operations:
            for group, key in (('by_bill', str(operation.bill_id)), ('by_investor', str(operation.investor_id))):
                bucket = validated_data['settlementDimensions'][group].setdefault(
                    key, {'presentValueInvestor': 0, 'payedAmount': 0}
                )
                bucket['presentValueInvestor'] += int(operation.presentValueInvestor)
                bucket['payedAmount'] += int(operation.payedAmount)
        settlement['pendingToDeposit'] = round_cop(settlement['total'] - total_deposits - manual_adjustment)
        for field, value in settlement.items():
            validated_data[field] = int(value)

        # This is intentionally a regular database write, not the best-effort
        # helper: an auditable settlement must fail atomically if its log cannot
        # be persisted.
        OperationLog.objects.create(
            id=gen_uuid(),
            opId=op_id,
            source='SETTLEMENT',
            action='PENNY_ALLOCATION',
            status='SUCCESS',
            message='Penny allocation applied',
            extra_data=settlement_audit,
            user_email=getattr(self.context['request'].user, 'email', None),
            user_id_ref=str(getattr(self.context['request'].user, 'id', '')),
        )


def summary_version(summary):
    return {'observations': summary.observations, 'billId': summary.billId,
            'manualAdjustment': str(summary.manualAdjustment)}


class NegotiationSummaryReadOnlySerializer(serializers.ModelSerializer):
    class Meta:
        model = NegotiationSummary
        fields = '__all__'

    def to_representation(self, instance):
        from apps.report.negotiation import pdf_summary_totals

        data = super().to_representation(instance)
        data['expectedSummary'] = summary_version(instance)
        data['pendingAccounts'] = PendingAccountSerializer(
            PendingAccount.objects.filter(opId=instance.opId, state=True), many=True).data
        rows = EmitterDeposit.objects.filter(operation__opId=instance.opId, state=True)
        if self.context.get('detail'):
            rows = rows.select_related('bank').prefetch_related('accountingcontrol_set')
        deposits = list(rows)
        serializer = EmitterDepositNSSerializer if self.context.get('detail') else EmitterDepositSerializer
        data['emitterDeposits'] = serializer(deposits, many=True).data
        data.update(pdf_summary_totals(instance, deposits))
        return data
