"""Protect historical movements, including Django's cascading deletes."""
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete, pre_save
from django.dispatch import receiver

from apps.administration.models import EmitterDeposit
from apps.operation.models import PreOperation
from apps.report.models import NegotiationSummary, PendingAccount


@receiver(pre_delete, sender=EmitterDeposit)
@receiver(pre_delete, sender=PendingAccount)
def keep_movement(sender, instance, **kwargs):
    raise ProtectedError('Los movimientos financieros deben anularse, no eliminarse.', [instance])


@receiver(pre_delete, sender=NegotiationSummary)
def keep_summary(sender, instance, **kwargs):
    if (PendingAccount.objects.filter(opId=instance.opId).exists() or
            EmitterDeposit.objects.filter(operation__opId=instance.opId).exists()):
        raise ProtectedError('El resumen tiene movimientos registrados.', [instance])


@receiver(pre_delete, sender=PreOperation)
def keep_detail(sender, instance, **kwargs):
    if NegotiationSummary.objects.filter(opId=instance.opId).exists():
        raise ProtectedError('La operación ya tiene un resumen de negociación.', [instance])


@receiver(pre_save, sender=PreOperation)
def keep_operation_number(sender, instance, raw=False, update_fields=None, **kwargs):
    if raw or instance._state.adding or (update_fields and 'opId' not in update_fields):
        return
    previous = sender.objects.filter(pk=instance.pk).values_list('opId', flat=True).first()
    if previous is not None and str(previous) != str(instance.opId):
        if (NegotiationSummary.objects.filter(opId__in=[previous, instance.opId]).exists() or
                EmitterDeposit.objects.filter(operation_id=instance.pk).exists()):
            raise ProtectedError('No se puede trasladar un detalle con movimientos o resumen.', [instance])
