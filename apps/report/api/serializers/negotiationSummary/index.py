# Rest Framework
from rest_framework import serializers
# Serializers
from apps.report.api.serializers.pendingAccount.index import PendingAccountSerializer
from apps.administration.api.serializers.emitterDeposit.index import EmitterDepositSerializer
from apps.administration.api.serializers.accountingControl.index import AccountingControlSerializer
# Utils
from apps.report.api.models.index import NegotiationSummary
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from decimal import Decimal
from apps.base.utils.index import gen_uuid
# Exceptions
from apps.base.exceptions import HttpException

# Models 
from apps.report.api.models.pendingAccounts.index import PendingAccount
from apps.administration.api.models.emitterDeposit.index import EmitterDeposit
from apps.operation.models import PreOperation, OperationLog
from apps.operation.utils.penny_allocation import as_decimal, build_summary_settlement, round_cop, settle_operations
import logging

# Configurar el logger
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

# Crear un handler de consola y definir el nivel
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.DEBUG)

# Crear un formato para los mensajes de log
formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
console_handler.setFormatter(formatter)

# Añadir el handler al logger
logger.addHandler(console_handler)

class NegotiationSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = NegotiationSummary
        fields = '__all__'
        extra_kwargs = {'billId': {'allow_blank': True}}

    def validate_billId(self, value):
        # Older clients send the prefix alone before an invoice is issued.
        return '' if value.upper() == 'FE-' else value

    def create(self, validated_data):
        self._apply_settlement(validated_data)
        validated_data['id'] = gen_uuid()
        validated_data['created_at'] = timezone.now()
        validated_data['user_created_at'] = self.context['request'].user
        # create the pending Accounts of the operation
        if 'pendingAccounts' in self.context['request'].data:
            for x in self.context['request'].data['pendingAccounts']:
                serializer = PendingAccountSerializer(data=x, context={'request': self.context['request']})
                if serializer.is_valid():
                    serializer.save()
                else:
                    raise serializers.ValidationError({'pendingAccounts': serializer.errors})
        return NegotiationSummary.objects.create(**validated_data)

    def update(self, instance, validated_data):
        instance = NegotiationSummary.objects.select_for_update().get(pk=instance.pk)
        if validated_data.get('opId', instance.opId) != instance.opId:
            raise serializers.ValidationError({'opId': 'No se puede cambiar la operación del resumen.'})
        if set(validated_data) - {'opId', 'observations', 'billId'}:
            raise serializers.ValidationError({'detail': 'No se pueden modificar los valores originales de la operación.'})
        incoming = self.context['request'].data.get('pendingAccounts')
        if not isinstance(incoming, list):
            raise serializers.ValidationError({'pendingAccounts': 'Envía la lista de descuentos actualizada.'})
        if any(not isinstance(item, dict) for item in incoming):
            raise serializers.ValidationError({'pendingAccounts': 'Cada descuento debe contener datos válidos.'})
        existing = {str(item.pk): item for item in PendingAccount.objects.select_for_update().filter(opId=instance.opId)}
        received_ids = [str(item['id']) for item in incoming if item.get('id')]
        expected = self.context['request'].data.get('expectedPendingAccounts')
        if not isinstance(expected, list) or any(not isinstance(item, dict) or not item.get('id') for item in expected):
            raise serializers.ValidationError({'pendingAccounts': 'Recarga el resumen antes de guardar los descuentos.'})
        expected_by_id = {str(item['id']): item.get('updated_at') for item in expected}
        if (len(expected_by_id) != len(expected) or set(expected_by_id) != set(existing)
                or len(received_ids) != len(set(received_ids)) or not set(received_ids).issubset(existing)):
            raise serializers.ValidationError({'pendingAccounts': 'Los descuentos existentes cambiaron. Recarga el resumen y vuelve a intentarlo.'})
        for item_id, item in existing.items():
            expected_date = expected_by_id[item_id]
            try:
                expected_date = parse_datetime(expected_date) if expected_date else None
            except (TypeError, ValueError):
                raise serializers.ValidationError({'pendingAccounts': 'La versión de los descuentos no es válida. Recarga el resumen.'})
            if expected_date != item.updated_at:
                raise serializers.ValidationError({'pendingAccounts': 'Los descuentos existentes cambiaron. Recarga el resumen y vuelve a intentarlo.'})
        serializers_to_save = []
        total_discounts = Decimal('0')
        for item in incoming:
            item_id = str(item['id']) if item.get('id') else None
            payload = {key: item[key] for key in ('description', 'amount', 'date', 'third', 'accountingControl', 'typeExpenditure') if key in item}
            payload['opId'] = instance.opId
            serializer = PendingAccountSerializer(existing.get(item_id), data=payload,
                                                  partial=bool(item_id), context=self.context)
            serializer.is_valid(raise_exception=True)
            amount = as_decimal(serializer.validated_data.get('amount', existing[item_id].amount if item_id else 0))
            total_discounts += amount
            serializers_to_save.append(serializer)
        total = round_cop(as_decimal(instance.valueToDiscount) - as_decimal(instance.investorDiscount)
                          - as_decimal(instance.billValue) - total_discounts)
        deposits = sum((as_decimal(item.amount) for item in EmitterDeposit.objects.filter(
            operation__opId=instance.opId, state=True)), Decimal('0'))
        pending = total - deposits - as_decimal(instance.manualAdjustment)
        def snapshot(item):
            return {'id': str(item.pk), 'amount': str(item.amount), 'description': item.description,
                    'date': str(item.date) if item.date else None, 'third': str(item.third_id) if item.third_id else None,
                    'accountingControl': str(item.accountingControl_id) if item.accountingControl_id else None,
                    'typeExpenditure': str(item.typeExpenditure_id) if item.typeExpenditure_id else None}
        discounts_before = [snapshot(item) for item in existing.values()]
        saved = [serializer.save() for serializer in serializers_to_save]
        for item_id in set(existing) - set(received_ids):
            existing[item_id].delete()
        before = {'totalDiscounts': str(instance.totalDiscounts), 'total': str(instance.total),
                  'pendingToDeposit': str(instance.pendingToDeposit)}
        instance.totalDiscounts = int(round_cop(total_discounts))
        instance.total = int(total)
        instance.totalDeposits = int(round_cop(deposits))
        instance.pendingToDeposit = int(round_cop(pending))
        instance.observations = validated_data.get('observations', instance.observations)
        instance.user_updated_at = self.context['request'].user
        instance.updated_at = timezone.now()
        update_fields = ['totalDiscounts', 'total', 'totalDeposits', 'pendingToDeposit',
                         'observations', 'user_updated_at', 'updated_at']
        if 'billId' in validated_data:
            instance.billId = validated_data['billId']
            update_fields.append('billId')
        instance.save(update_fields=update_fields)
        discounts_after = [snapshot(item) for item in saved]
        if discounts_before != discounts_after:
            OperationLog.objects.create(
                id=gen_uuid(), opId=instance.opId, source='SETTLEMENT', action='UPDATE_DISCOUNTS',
                status='SUCCESS', message='Descuentos actualizados en el resumen de negociación',
                extra_data={'before': before, 'after': {'totalDiscounts': str(instance.totalDiscounts),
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


class NegotiationSummaryReadOnlySerializer(serializers.ModelSerializer):
    class Meta:
        model = NegotiationSummary
        fields = '__all__'

    def to_representation(self, instance):
        #accountingControl = []
        data = super().to_representation(instance)
       
        data['pendingAccounts']  = PendingAccountSerializer(PendingAccount.objects.filter(opId=instance.opId), many=True).data
        
     
        data['emitterDeposits']  = EmitterDepositSerializer(EmitterDeposit.objects.filter(operation__opId=instance.opId), many=True).data
        
        data['totalDeposits'] = sum(
            (as_decimal(deposit.amount)
             for deposit in EmitterDeposit.objects.filter(operation__opId=instance.opId, state=True)),
            Decimal('0'),
        )
        data['pendingToDeposit'] = as_decimal(data['total']) - data['totalDeposits'] - as_decimal(instance.manualAdjustment)
        # get the account control of the emitter deposits
        #for x in data['emitterDeposits']:
            # get the account control of the emitter deposit
        #    accountingControlData = AccountingControlSerializer(AccountingControlSerializer.Meta.model.objects.get(emitterDeposit__id=x['id'])).data
        #    accountingControl.append(accountingControlData)
        #data['accountingControl'] = accountingControl
        return data
