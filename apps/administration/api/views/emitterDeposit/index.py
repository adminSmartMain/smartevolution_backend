import logging
from django.db.models import Q
# Models
from apps.administration.models import EmitterDeposit, AccountingControl
# Serializers
from apps.administration.api.serializers.index import EmitterDepositSerializer, EmitterDepositReadOnlySerializer, EmitterDepositNSSerializer
# Utils
from apps.base.utils.index import response, BaseAV
# Decorators
from apps.base.decorators.index import checkRole
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from uuid import UUID
from apps.operation.models import PreOperation
from apps.report.models import NegotiationSummary
from apps.administration.api.serializers.emitterDeposit.index import check_version, record_change, snapshot


logger = logging.getLogger(__name__)


class EmitterDepositAV(BaseAV):

    @checkRole(['admin'])
    def get(self, request, pk=None):
        try:
            if pk:
                emitterDeposit = EmitterDeposit.objects.get(pk=pk)
                serializer = EmitterDepositReadOnlySerializer(emitterDeposit)
                return response({'error': False, 'data': serializer.data}, 200)

            if len(request.query_params) > 0:
                if request.query_params.get('emitter') != None:

                    EmitterDeposits   = EmitterDeposit.objects.filter(Q(client__first_name__icontains=request.query_params.get('emitter')) |
                                                        Q(client__last_name__icontains=request.query_params.get('emitter')) |
                                                        Q(client__social_reason__icontains=request.query_params.get('emitter'))).filter(state=1)
                elif request.query_params.get('id') != None:
                    EmitterDeposits   = EmitterDeposit.objects.filter(edId__icontains=request.query_params.get('id')).filter(state=1)
                elif request.query_params.get('date') != None:
                    #parse date from dd/mm/yyyy to yyyy-mm-dd
                    date = request.query_params.get('date').split('/')
                    date = date[2] + '-' + date[1] + '-' + date[0]
                    EmitterDeposits   = EmitterDeposit.objects.filter(date=date).filter(state=1)
                elif request.query_params.get('opId') != None:
                    emitterDeposits = EmitterDeposit.objects.filter(operation__opId=request.query_params.get('opId')).filter(state=1)
                    serializer = EmitterDepositNSSerializer(emitterDeposits, many=True)
                    return response({'error': False, 'data': serializer.data}, 200)

                    
                else:
                    EmitterDeposits   = EmitterDeposit.objects.filter(state=1)

                page       = self.paginate_queryset(EmitterDeposits)
                if page is not None:
                    serializer = EmitterDepositReadOnlySerializer(page, many=True)
                    return self.get_paginated_response(serializer.data)

            

        except EmitterDeposit.DoesNotExist:
            return response({'error': True, 'message': 'Giro/s no encontrados'}, 500)
        except Exception as e:
            return response({'error': True, 'message': str(e)}, e.status_code if hasattr(e, 'status_code') else 500)
    
    @checkRole(['admin'])
    def post(self, request):
        return self._write(request)

    @checkRole(['admin'])
    def patch(self, request, pk):
        return self._write(request, pk)

    @checkRole(['admin'])
    def delete(self, request, pk):
        return self._write(request, pk, cancel=True)

    def _write(self, request, pk=None, cancel=False):
        try:
            with transaction.atomic():
                return self._save(request, pk, cancel)
        except (EmitterDeposit.DoesNotExist, PreOperation.DoesNotExist):
            return response({'error': True, 'message': 'Giro u operación inexistente.'}, 404)
        except ValidationError as exc:
            return response({'error': True, 'message': exc.detail}, 400)
        except NegotiationSummary.MultipleObjectsReturned:
            return response({'error': True, 'message': 'Hay resúmenes duplicados. Requieren conciliación.'}, 409)
        except Exception:
            logger.exception('No se pudo guardar el giro')
            return response({'error': True, 'message': 'No se pudo guardar el giro.'}, 500)

    def _save(self, request, pk, cancel):
        data = request.data
        # The UI identifies the business operation. Resolve the legacy FK under lock.
        if not pk and data.get('opId') is not None:
            op_number = str(data['opId'])
            if not op_number.isascii() or not op_number.isdigit() or not 0 < int(op_number) < 2**63:
                raise ValidationError({'opId': 'Número de operación inválido.'})
            anchor = PreOperation.objects.filter(opId=op_number).order_by('id').first()
            if not anchor:
                raise ValidationError({'opId': 'La operación no existe.'})
            data = {**data, 'operation': anchor.pk}
        detail_id = EmitterDeposit.objects.get(pk=pk).operation_id if pk else data.get('operation')
        if not detail_id:
            raise ValidationError({'operation': 'Selecciona una operación para el giro.'})
        # Same lock order as summary creation, including operations without a summary yet.
        op_id = PreOperation.objects.get(pk=detail_id).opId
        if data.get('opId') is not None and str(op_id) != str(data['opId']):
            raise ValidationError({'opId': 'El giro no corresponde a la operación.'})
        details = PreOperation.objects.select_for_update().filter(opId=op_id).order_by('id')
        if str(detail_id) not in list(details.values_list('pk', flat=True)):
            raise ValidationError({'operation': 'La operación cambió. Recarga el formulario.'})
        try:
            summary = NegotiationSummary.objects.select_for_update().get(opId=op_id)
        except NegotiationSummary.DoesNotExist:
            summary = None
        if data.get('summaryId') and (not summary or summary.pk != data['summaryId']):
            raise ValidationError({'operation': 'El giro no pertenece al resumen indicado.'})
        if 'expectedDeposits' in data:
            from apps.report.negotiation import verify_deposits
            verify_deposits(op_id, data['expectedDeposits'])
        context = {'request': request, 'summary': summary}
        row = EmitterDeposit.objects.select_for_update().get(pk=pk) if pk else None
        if cancel:
            check_version(row, data)
            before = snapshot(row)
            row.state = False
            row.updated_at = timezone.now()
            row.user_updated_at = request.user
            row.save(update_fields=['state', 'updated_at', 'user_updated_at'])
            record_change(row, context, 'CANCEL_DEPOSIT', before)
            return response({'error': False, 'message': 'Giro anulado'}, 200)

        if not pk and data.get('requestId'):
            try:
                key = str(UUID(str(data['requestId'])))
            except ValueError:
                raise ValidationError({'requestId': 'Identificador de giro inválido.'})
            context['request_id'] = key
            previous = EmitterDeposit.objects.filter(pk=key).first()
            if previous:
                if previous.user_created_at_id != request.user.pk or previous.operation_id != detail_id:
                    raise ValidationError({'requestId': 'Identificador de giro en uso.'})
                return response({'error': True, 'message': 'Este giro ya fue registrado. Recarga para verificarlo.'}, 409)
        serializer = EmitterDepositSerializer(row, data=data, context=context, partial=bool(pk))
        serializer.is_valid(raise_exception=True)
        saved = serializer.save()
        return response({'error': False, 'message': 'Giro guardado', 'data': serializer.data,
                         'deposit': EmitterDepositNSSerializer(saved).data}, 200)
