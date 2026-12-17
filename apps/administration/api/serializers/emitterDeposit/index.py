# Rest Framework
from rest_framework import serializers
# Models
from apps.administration.models import EmitterDeposit, AccountingControl
# Serializers
from apps.administration.api.serializers.accountingControl.index import AccountingControlSerializer
from apps.client.api.serializers.client.index import ClientSerializer
from apps.misc.api.serializers.index import BankSerializer, AccountTypeSerializer
# Utils
from django.utils import timezone
from apps.base.utils.index import gen_uuid
# Exceptions
from django.utils.dateparse import parse_datetime
from apps.operation.models import OperationLog
from apps.operation.utils.penny_allocation import as_decimal, round_cop
from apps.report.models import NegotiationSummary


class EmitterDepositSerializer(serializers.ModelSerializer):
    class Meta:
        model  = EmitterDeposit
        fields = "__all__"
        read_only_fields = ('state', 'settledAmount', 'edId', 'user_created_at', 'user_updated_at', 'updated_at')

    def validate_amount(self, value):
        amount = as_decimal(value)
        if amount != round_cop(amount):
            raise serializers.ValidationError('El desembolso COP debe ser un valor entero, sin centavos.')
        if amount <= 0:
            raise serializers.ValidationError('El desembolso debe ser mayor que cero.')
        # Monetary source columns are persisted in COP whole units.
        return float(amount)

    def validate(self, attrs):
        operation = attrs['operation'] if 'operation' in attrs else getattr(self.instance, 'operation', None)
        amount = attrs.get('amount', getattr(self.instance, 'amount', None))
        if not operation or (self.instance and operation.pk != self.instance.operation_id):
            raise serializers.ValidationError({'operation': 'El giro debe conservar su operación.'})
        if self.instance:
            check_version(self.instance, self.initial_data)
        summary = self.context.get('summary')
        if not summary or amount is None:
            return attrs

        deposits = EmitterDeposit.objects.filter(operation__opId=operation.opId, state=True)
        if self.instance:
            deposits = deposits.exclude(pk=self.instance.pk)
        already_assigned = sum(
            (as_decimal(deposit.amount) for deposit in deposits),
            as_decimal(0),
        )
        total_to_disburse = as_decimal(summary.total) - as_decimal(getattr(summary, 'manualAdjustment', 0))
        if already_assigned + as_decimal(amount) > total_to_disburse:
            raise serializers.ValidationError({
                'amount': 'El desembolso supera el saldo disponible de la operación.'
            })
        return attrs
    
    def _save_control(self, deposit):
        data = self.initial_data
        if not data.get('account'):
            return
        controls = list(AccountingControl.objects.select_for_update().filter(emitterDeposit=deposit))
        if len(controls) > 1:
            raise serializers.ValidationError({'account': 'El giro tiene controles duplicados. Requiere conciliación.'})
        payload = {'account': data['account'], 'emitterDeposit': deposit.pk}
        if 'egressType' in data:
            payload['type'] = data['egressType']
        if 'observations' in data:
            payload['observations'] = data['observations'] or ''
        control = AccountingControlSerializer(controls[0] if controls else None, data=payload,
                                              partial=bool(controls), context=self.context)
        control.is_valid(raise_exception=True)
        control.save()

    def create(self, validated_data):
        last = EmitterDeposit.objects.select_for_update().exclude(edId=None).order_by('-edId').first()
        deposit = EmitterDeposit.objects.create(
            id=self.context.get('request_id') or gen_uuid(), edId=last.edId + 1 if last else 1,
            user_created_at=self.context['request'].user, **validated_data)
        self._save_control(deposit)
        record_change(deposit, self.context, 'CREATE_DEPOSIT')
        return deposit

    def update(self, instance, validated_data):
        before = snapshot(instance)
        instance.updated_at = timezone.now()
        instance.user_updated_at = self.context['request'].user
        deposit = super().update(instance, validated_data)
        self._save_control(deposit)
        record_change(deposit, self.context, 'UPDATE_DEPOSIT', before)
        return deposit


def check_version(deposit, data):
    if not deposit.state:
        raise serializers.ValidationError({'detail': 'El giro ya está anulado.'})
    if 'expectedUpdatedAt' in data:
        value = data['expectedUpdatedAt']
        try:
            expected = parse_datetime(value) if value else None
        except (ValueError, TypeError):
            expected = None
        if (value and expected is None) or expected != deposit.updated_at:
            raise serializers.ValidationError({'detail': 'El giro cambió. Recarga el resumen.'})


def snapshot(row):
    return {'id': str(row.pk), 'amount': str(row.amount), 'state': row.state,
            'date': str(row.date), 'operation': str(row.operation_id)}


def record_change(deposit, context, action, before=None):
    user = context['request'].user
    summary = context['summary']
    if summary:
        from apps.report.negotiation import pdf_summary_totals
        totals = pdf_summary_totals(summary, EmitterDeposit.objects.filter(
            operation__opId=summary.opId, state=True))
        summary.totalDeposits = totals['totalDeposits']
        summary.pendingToDeposit = round_cop(totals['pendingToDeposit'])
        summary.updated_at = timezone.now()
        summary.save(update_fields=['totalDeposits', 'pendingToDeposit', 'updated_at'])
    OperationLog.objects.create(
        id=gen_uuid(), opId=deposit.operation.opId, source='SETTLEMENT', action=action,
        status='SUCCESS', message='Movimiento de giro del emisor',
        extra_data={'before': before, 'after': snapshot(deposit)},
        user_email=user.email, user_id_ref=str(user.pk))


class EmitterDepositReadOnlySerializer(serializers.ModelSerializer):
    client = ClientSerializer(read_only=True)
    accountingControl = serializers.SerializerMethodField(method_name='get_accounting_control')
    class Meta:
        model  = EmitterDeposit
        fields = "__all__"

    def get_accounting_control(self, obj):
        try:
            accountingControl = AccountingControl.objects.get(emitterDeposit_id=obj.id)
            serializer = AccountingControlSerializer(accountingControl)
            return serializer.data
        except AccountingControl.DoesNotExist:
            return None
        except Exception as e:
            return None


class EmitterDepositNSSerializer(serializers.ModelSerializer):
    bank   = BankSerializer(read_only=True)
    accountingControls = serializers.SerializerMethodField(method_name='get_accounting_controls')
    class Meta:
        model  = EmitterDeposit
        fields = "__all__"

    def get_accounting_controls(self, obj):
        return AccountingControlSerializer(obj.accountingcontrol_set.all(), many=True).data
