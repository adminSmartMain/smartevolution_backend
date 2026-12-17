# Serializers
from apps.operation.api.serializers.preOperation.index import PreOperationReadOnlySerializer
from apps.administration.api.serializers.emitterDeposit.index import EmitterDepositNSSerializer
from apps.report.api.serializers.negotiationSummary.index import NegotiationSummarySerializer, NegotiationSummaryReadOnlySerializer
# Utils
from apps.base.utils.index import response, checkTypeIdentity, BaseAV
from django.template.loader import get_template
from apps.base.utils.index import pdfToBase64
# Decorators
from apps.base.decorators.index import checkRole
# Models
from apps.operation.models import PreOperation
from apps.report.models import NegotiationSummary
from apps.client.models import RiskProfile
from apps.administration.models import EmitterDeposit
import logging
from apps.report.negotiation import pdf_summary_totals, summary_context
from django.db import transaction
from rest_framework.exceptions import ValidationError
from django.db.models.deletion import ProtectedError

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


class NegotiationSummaryAV(BaseAV):
    @checkRole(['admin'])
    def get(self, request):
        try:
            query_params = request.query_params
           
            if 'opId' in request.query_params and request.query_params['opId'] != 'undefined' and len(request.query_params) == 1:
                data = {}
                operationId = []
                
                # get the operation
                operation = PreOperation.objects.filter(opId=request.query_params['opId'])
                if not operation.exists():
                    return response({'error': True, 'message': 'La operación no existe.'}, 404)
                serializer = PreOperationReadOnlySerializer(operation, many=True)
                # Prepare the data
                # emitter
                data['emitter'] = {
                'id': serializer.data[0]['emitter']['id'],
                'name': serializer.data[0]['emitter']['social_reason'] if serializer.data[0]['emitter']['social_reason'] else serializer.data[0]['emitter']['first_name'] + ' ' + serializer.data[0]['emitter']['last_name'],
                'typeDocument':  checkTypeIdentity(serializer.data[0]['emitter']['type_identity']),
                'typeClient': serializer.data[0]['emitter']['type_client'],
                'document': serializer.data[0]['emitter']['document_number'],
                 }
                #payer
                data['payer'] = {
                    'name': serializer.data[0]['payer']['social_reason'] if serializer.data[0]['payer']['social_reason'] else serializer.data[0]['payer']['first_name'] + ' ' + serializer.data[0]['payer']['last_name'],
                    'typeDocument':  checkTypeIdentity(serializer.data[0]['payer']['type_identity']),
                    'typeClient': serializer.data[0]['payer']['type_client'],
                    'document': serializer.data[0]['payer']['document_number'],
                }

                for x in serializer.data:
                    operationId.append(x['id'])

                # operation
                data['operation'] = {
                    'id': operationId,
                    'opId': serializer.data[0]['opId'],
                    'opDate': serializer.data[0]['opDate'],
                    'futureValue': 0,
                    'payedPercent': 'Ver Reporte de compra',
                    'valueToDiscount': 0,
                    'discountTax': serializer.data[0]['discountTax'],
                    'discountedDays':'Ver Reporte de compra',
                    'SMDiscount': 0,
                    'investorValue': 0,
                    'investorDiscount': 0,
                    'commissionValueBeforeTaxes': 0,
                    'operationValue': 0,
                    'tableCommission':0,
                    'iva': 0,
                    'retIva': 0,
                    'retIca': 0,
                    'retFte': 0,
                    'billValue':0
                }

                for x in serializer.data:
                    data['operation']['futureValue']     += x['amount']
                    data['operation']['valueToDiscount'] += x['payedAmount']
                    data['operation']['SMDiscount']      += x['presentValueSF']
                    data['operation']['investorValue']   += x['presentValueInvestor']

                data['operation']['investorDiscount'] = round(data['operation']['valueToDiscount'] - data['operation']['investorValue'])
                data['operation']['commissionValueBeforeTaxes'] = round(data['operation']['investorValue'] - data['operation']['SMDiscount'])
                #if  data['operation']['commissionValueBeforeTaxes'] < 165000:
                 #    data['operation']['commissionValueBeforeTaxes'] = 165000
                data['operation']['operationValue'] =  round(data['operation']['investorDiscount'] + data['operation']['commissionValueBeforeTaxes'])
                data['operation']['tableCommission'] = round(data['operation']['investorValue']  - data['operation']['SMDiscount'])
                #if data['operation']['tableCommission'] < 165000:
                #    data['operation']['tableCommission'] = 165000

                data['operation']['iva'] = round(data['operation']['tableCommission'] * 0.19)
                # risk profile
                riskProfile = RiskProfile.objects.get(client=serializer.data[0]['emitter']['id'])
                if riskProfile.iva:
                    data['operation']['retIva'] = round(data['operation']['iva'] * 0.15)
                if riskProfile.ica:
                    data['operation']['retIca'] = round(data['operation']['tableCommission'] * 0.005)

                if data['emitter']['typeClient'] == '21cf32d9-522c-43ac-b41c-4dfdf832a7b8':
                    data['operation']['retFte'] = round(data['operation']['tableCommission'] * 0.11)

                data['operation']['billValue'] = round(data['operation']['tableCommission'] +  data['operation']['iva'] - (
                    data['operation']['retIva'] + data['operation']['retIca'] + data['operation']['retFte']
                ))

                # emitter deposits
                emitterDeposits = EmitterDeposit.objects.filter(operation__opId=data['operation']['opId']).filter(state=1)
                serializer = EmitterDepositNSSerializer(emitterDeposits, many=True)
                data['emitterDeposits'] = serializer.data
                
            elif 'id' in request.query_params and request.query_params['id'] != 'undefined':
                
                try:
                    
                    data = NegotiationSummary.objects.get(id=request.query_params['id'])
                    if query_params.get('detail') == '1':
                        if NegotiationSummary.objects.filter(opId=data.opId).exclude(pk=data.pk).exists():
                            return response({'error': True, 'message': 'Hay resúmenes duplicados. Requieren conciliación.'}, 409)
                        detail = PreOperation.objects.filter(opId=data.opId).select_related('emitter', 'payer').order_by('id').first()
                        result = NegotiationSummaryReadOnlySerializer(data, context={'detail': True}).data
                        result['hasDetail'] = bool(detail)
                        result['emitterClient'] = detail.emitter_id if detail else None
                        result['emitterType'] = checkTypeIdentity(detail.emitter.type_identity_id) if detail else ''
                        result['payerType'] = checkTypeIdentity(detail.payer.type_identity_id) if detail else ''
                        return response({'error': False, 'data': result}, 200)
                    serializer = NegotiationSummaryReadOnlySerializer(data)
                    return response({'error': False, 'data': serializer.data}, 200)
                except NegotiationSummary.DoesNotExist:
                    # Handle case when NegotiationSummary is not found
                    return response({'error': True, 'message': 'NegotiationSummary matching query does not exist.'}, 404)
            #parametro para buscar por opId
            elif ('opId' in query_params and query_params['opId'] != 'undefined' and 
                'pdf' in query_params and query_params['pdf'] == 'undefined' and 
                'id' in query_params and query_params['id'] == 'undefined' and 
                len(query_params) == 3):
                
                try:
                    data = NegotiationSummary.objects.get(opId=request.query_params['opId'])
                    serializer = NegotiationSummaryReadOnlySerializer(data)
                    return response({'error': False, 'data': serializer.data}, 200)
                except NegotiationSummary.DoesNotExist:
                    return response({'error': True, 'message': 'No se encontró el registro'}, 404)
            
            elif ('mode' in query_params and query_params['mode'] == 'query' and 
              'opId' in query_params and query_params['opId'] != 'undefined' and 
              len(query_params) == 2):
                try:
                    data = NegotiationSummary.objects.get(opId=int(request.query_params['opId']))
                    serializer = NegotiationSummaryReadOnlySerializer(data)
                   
                    return response({'error': False, 'data': serializer.data}, 200)
                except NegotiationSummary.DoesNotExist:
                    # Handle case when NegotiationSummary is not found
                    return response({'error': True, 'message': 'NegotiationSummary matching query does not exist.'}, 404)
            ## FILTRO emitter opid y fecha
            elif ('mode' in query_params and 'opId' in query_params and 
              'startDate' not in query_params and 'endDate' not in query_params and 
              query_params['mode'] == 'filter' and query_params['opId'] != 'undefined' and 
              query_params.get('emitter', '') == '' and len(query_params) == 3):
                try:
                    
                    data = NegotiationSummary.objects.get(opId=int(request.query_params['opId']))
                    serializer = NegotiationSummaryReadOnlySerializer(data)
                    
                    return response({'error': False, 'data': serializer.data}, 200)
                except NegotiationSummary.DoesNotExist:
                    # Handle case when NegotiationSummary is not found
                    return response({'error': True, 'message': 'NegotiationSummary matching query does not exist.'}, 404)
            elif ('mode' in query_params and 'emitter' in query_params and 
              query_params['mode'] == 'filter' and 'startDate' not in query_params and 
              'endDate' not in query_params and query_params.get('opId', '') == '' and 
              query_params['emitter'] != ''):
                    
                    try:
                        # Filtrar por el emisor de la solicitud
                        data = NegotiationSummary.objects.filter(
                            emitter__icontains=request.query_params['emitter'].upper(),
                            state=1
                        )
                       
                        # Contar resultados filtrados
                        total_count = data.count()

                        # Instanciar el paginador
                        paginator = self.pagination_class()
                        page = paginator.paginate_queryset(data, request)
                     
                        # Si hay paginación, devolver datos paginados
                        if page is not None:
                            serializer = NegotiationSummaryReadOnlySerializer(page, many=True)
                            return paginator.get_paginated_response(serializer.data)

                        # Si no hay paginación, devolver todos los datos
                        serializer = NegotiationSummaryReadOnlySerializer(data, many=True)
                        return response({
                            'error': False, 
                            'data': serializer.data, 
                            'count': total_count
                        }, status=200)

                    except Exception as e:
                        # Manejo de errores
                        return response({'error': True, 'message': str(e)}, status=500)
                    
            elif ('mode' in query_params and 'startDate' in query_params and 
              query_params['mode'] == 'filter' and query_params.get('opId', '') == '' and 
              query_params.get('emitter', '') == '' and query_params['startDate'] != '' and 
              query_params['endDate'] != ''):
                    
                    try:
                        # Inicializar el filtro básico por estado
                        filters = {'state': 1}

                        # Verificar si 'startDate' está presente y filtrar por fecha de inicio
                        if 'startDate' in request.query_params and request.query_params['startDate']:
                            start_date = request.query_params['startDate']
                            filters['date__gte'] = start_date  # Filtrar desde la fecha de inicio

                        # Verificar si 'endDate' está presente y filtrar por fecha de fin
                        if 'endDate' in request.query_params and request.query_params['endDate']:
                            end_date = request.query_params['endDate']
                            filters['date__lte'] = end_date  # Filtrar hasta la fecha de fin

                        # Filtrar por los parámetros establecidos
                        data = NegotiationSummary.objects.filter(**filters)

                        # Contar los resultados filtrados
                        total_count = data.count()

                        # Instanciar el paginador
                        paginator = self.pagination_class()
                        page = paginator.paginate_queryset(data, request)

                        # Si hay paginación, devolver datos paginados
                        if page is not None:
                            serializer = NegotiationSummaryReadOnlySerializer(page, many=True)
                            return paginator.get_paginated_response(serializer.data)

                        # Si no hay paginación, devolver todos los datos
                        serializer = NegotiationSummaryReadOnlySerializer(data, many=True)
                        return response({
                            'error': False,
                            'data': serializer.data,
                            'count': total_count
                        }, status=200)

                    except Exception as e:
                        # Manejo de errores
                        return response({'error': True, 'message': str(e)}, status=500)

            elif ('mode' in query_params and 'startDate' in query_params and 
              'opId' in query_params and 'endDate' in query_params and 
              query_params['mode'] == 'filter' and query_params['opId'] != '' and 
              query_params.get('emitter', '') == ''):
                
                try:
                    # Filtro básico por estado
                    filters = {'state': 1}

                    # Verificar si 'id' está presente y filtramos por ID
                    if 'opId' in request.query_params and request.query_params['opId']:
                        filters['opId'] = request.query_params['opId']  # Filtrar por ID

                    # Verificar si 'startDate' está presente y filtrar por fecha de inicio
                    if 'startDate' in request.query_params and request.query_params['startDate']:
                        start_date = request.query_params['startDate']
                        filters['date__gte'] = start_date  # Filtrar desde la fecha de inicio

                    # Verificar si 'endDate' está presente y filtrar por fecha de fin
                    if 'endDate' in request.query_params and request.query_params['endDate']:
                        end_date = request.query_params['endDate']
                        filters['date__lte'] = end_date  # Filtrar hasta la fecha de fin

                    # Filtrar por los parámetros establecidos
                    data = NegotiationSummary.objects.filter(**filters)

                    # Contar los resultados filtrados
                    total_count = data.count()

                    # Instanciar el paginador
                    paginator = self.pagination_class()
                    page = paginator.paginate_queryset(data, request)

                    # Si hay paginación, devolver datos paginados
                    if page is not None:
                        serializer = NegotiationSummaryReadOnlySerializer(page, many=True)
                        return paginator.get_paginated_response(serializer.data)

                    # Si no hay paginación, devolver todos los datos
                    serializer = NegotiationSummaryReadOnlySerializer(data, many=True)
                    return response({
                        'error': False,
                        'data': serializer.data,
                        'count': total_count
                    }, status=200)

                except Exception as e:
                    # Manejo de errores
                    return response({'error': True, 'message': str(e)}, status=500)
            elif ('mode' in query_params and 'emitter' in query_params and 
              'startDate' in query_params and 'endDate' in query_params and 
              query_params['mode'] == 'filter' and query_params.get('opId', '') == '' and 
              query_params['emitter'] != ''):
                
                try:
                    # Filtro básico por estado
                    filters = {'state': 1}

                    # Verificar si 'emitter' está presente y filtramos por emisor
                    if 'emitter' in request.query_params and request.query_params['emitter']:
                        filters['emitter__icontains'] = request.query_params['emitter']  # Filtrar por emisor

                    # Verificar si 'startDate' está presente y filtrar por fecha de inicio
                    if 'startDate' in request.query_params and request.query_params['startDate']:
                        start_date = request.query_params['startDate']
                        filters['date__gte'] = start_date  # Filtrar desde la fecha de inicio

                    # Verificar si 'endDate' está presente y filtrar por fecha de fin
                    if 'endDate' in request.query_params and request.query_params['endDate']:
                        end_date = request.query_params['endDate']
                        filters['date__lte'] = end_date  # Filtrar hasta la fecha de fin

                    # Filtrar por los parámetros establecidos
                    data = NegotiationSummary.objects.filter(**filters)

                    # Contar los resultados filtrados
                    total_count = data.count()

                    # Instanciar el paginador
                    paginator = self.pagination_class()
                    page = paginator.paginate_queryset(data, request)

                    # Si hay paginación, devolver datos paginados
                    if page is not None:
                        serializer = NegotiationSummaryReadOnlySerializer(page, many=True)
                        return paginator.get_paginated_response(serializer.data)

                    # Si no hay paginación, devolver todos los datos
                    serializer = NegotiationSummaryReadOnlySerializer(data, many=True)
                    return response({
                        'error': False,
                        'data': serializer.data,
                        'count': total_count
                    }, status=200)

                except Exception as e:
                    # Manejo de errores
                    return response({'error': True, 'message': str(e)}, status=500)
            #parametro para pdf
            elif 'pdf' in request.query_params and request.query_params['pdf'] != 'undefined':
                
                
                # get the operation 
                negotiationSummary = NegotiationSummary.objects.get(opId=request.query_params['pdf'])
                data = summary_context(negotiationSummary)
                template = get_template('negotiationSummary.html')
             

                html_content = template.render(data)

                

                try:
                    # Convertir HTML a PDF (asegúrate de que pdfToBase64 esté definida)
                    parseBase64 = pdfToBase64(html_content)
                    
                    # Verificar que la respuesta tenga la estructura esperada
                    if 'pdf' in parseBase64:
                        pdf_base64 = parseBase64['pdf']
                      
                        
                        return response({
                            'error': False, 
                            'pdf': pdf_base64,  # Usar directamente el base64, no .json()
                            'data': data
                        }, 200)
                    else:
                        logger.error(f"Estructura inesperada en parseBase64: {parseBase64}")
                        return response({
                            'error': True, 
                            'message': 'Formato de PDF incorrecto'
                        }, 500)

                except Exception as e:
                    logger.error(f"Error generating PDF: {str(e)}")
                    return response({
                        'error': True, 
                        'message': f'Error al generar PDF: {str(e)}'
                    }, 500)
            
            
             #parametro para buscar por id
           
            else:
                data = NegotiationSummary.objects.filter(state = 1)
             
                page = self.paginate_queryset(data)
                if page is not None:
                    serializer = NegotiationSummaryReadOnlySerializer(page, many=True)
                    return self.get_paginated_response(serializer.data)                

            return response({'error': False, 'data': data}, 200)
        except NegotiationSummary.DoesNotExist:
            return response({'error': True, 'message': 'Resumen inexistente.'}, 404)
        except PreOperation.DoesNotExist:
            return response({'error': False, 'message':'la operacion no existe'}, 404)
        except NegotiationSummary.MultipleObjectsReturned:
            return response({'error': True, 'message': 'Hay resúmenes duplicados. Requieren conciliación.'}, 409)
        except RiskProfile.DoesNotExist:
            return response({'error': False, 'message':'El Cliente no posee perfil de riesgo'}, 404)
        except Exception as e:
            return response({'error': True, 'message': str(e)}, 500)



    @checkRole(['admin'])
    @transaction.atomic
    def post(self, request):
        try:
            serializer = NegotiationSummarySerializer(data=request.data, context={'request': request})
            if serializer.is_valid():
                serializer.save()
                return response({'error': False, 'message': 'Resumen de negociación creado', 'data': serializer.data}, 200)
            else:
                return response({'error': True, 'message': serializer.errors}, 400)
        except ValidationError as exc:
            transaction.set_rollback(True)
            return response({'error': True, 'message': exc.detail}, 400)
        except Exception:
            transaction.set_rollback(True)
            logger.exception('Error al crear resumen de negociación')
            return response({'error': True, 'message': 'No fue posible crear el resumen de negociación.'}, 500)

    @checkRole(['admin'])
    def delete(self, request, pk):
        try:
            with transaction.atomic():
                data = NegotiationSummary.objects.select_for_update().get(pk=pk)
                data.delete()
            return response({'error': False, 'message': 'Resumen de Negociación eliminado'}, 200)
        except ProtectedError as exc:
            return response({'error': True, 'message': exc.args[0]}, 409)
        except NegotiationSummary.DoesNotExist:
            return response({'error': True, 'message': 'Resumen inexistente.'}, 404)
        except Exception as e:
            return response({'error': True, 'message': str(e)}, 500)

    @checkRole(['admin'])
    @transaction.atomic
    def patch(self, request, pk):
        try:
            data = NegotiationSummary.objects.get(pk=pk)
            if NegotiationSummary.objects.filter(opId=data.opId).exclude(pk=pk).exists():
                return response({'error': True, 'message': 'Hay resúmenes duplicados. Requieren conciliación.'}, 409)
            serializer = NegotiationSummarySerializer(data, data=request.data, context={'request': request}, partial=True)
            if serializer.is_valid():
                serializer.save()
                return response({'error': False, 'data': "Resumen de Negociación actualizado"}, 200)
            else:
                return response({'error': True, 'message': serializer.errors}, 400)
        except ValidationError as exc:
            transaction.set_rollback(True)
            return response({'error': True, 'message': exc.detail}, 400)
        except NegotiationSummary.DoesNotExist:
            transaction.set_rollback(True)
            return response({'error': True, 'message': 'El resumen de negociación no existe.'}, 404)
        except Exception:
            transaction.set_rollback(True)
            logger.exception('Error al actualizar resumen de negociación')
            return response({'error': True, 'message': 'No fue posible actualizar el resumen de negociación.'}, 500)
