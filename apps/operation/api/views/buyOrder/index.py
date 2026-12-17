from apps.report.negotiation import summary_context
# Models
from apps.operation.models import BuyOrder, PreOperation
# Serializers
from apps.operation.api.serializers.index import BuyOrderSerializer, BuyOrderReadOnlySerializer
# Models 
from apps.report.api.models.index import NegotiationSummary
from apps.operation.api.models.index import PreOperation, BuyOrder, IntegrationHistory
# Serializers
# Utils
from apps.base.utils.index import response, BaseAV, gen_uuid, pdfToBase64
from apps.report.utils.electronicSignatureAPI import genElectronicSignature
from apps.report.utils.index import generateSellOfferByInvestor
from django.template.loader import get_template
import requests
from django.utils import timezone
from apps.report.utils.index import getSignatureStatus
from base64 import b64decode
import environ
import os
from collections import defaultdict

# Decorators
from apps.base.decorators.index import checkRole
#utils
from apps.base.utils.logBalanceAccount import log_balance_change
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

class BuyOrderAV(BaseAV):
    
    @checkRole(['admin'])
    def post(self, request, pk=None):
        try:
            # Check if an negotiation summary exists for this operation
            summaries = NegotiationSummary.objects.filter(opId=request.data['opId'])
            if summaries.count() > 1:
                return response({'error': True, 'message': 'Hay resúmenes duplicados. Requieren conciliación.'}, 409)
            if not summaries.exists():
                return response({'error': True, 'message': 'No existe un resumen de negociación para esta operación'}, 400)
            #Get the operation
            
            operation = PreOperation.objects.filter(opId=request.data['opId'], investor=request.data['investorId']).first()
            requestId = f'ORDEN DE COMPRA OP {operation.opId} {operation.investor.first_name if operation.investor.first_name else operation.investor.social_reason}'
            sellOffer = generateSellOfferByInvestor(operation.opId,operation.investor.id)
            # gen the report
            template       = get_template('newBuyOrderSignatureTemplate.html')
            parsedTemplate = template.render(sellOffer)
            pdf            = pdfToBase64(parsedTemplate)
        
            # gen the electronic signature
            electronicSignature = genElectronicSignature(pdf, requestId, 'Orden de compra', requestId, [
            {
                'name' : sellOffer['legalRepresentative'],
                'email': sellOffer['legalRepresentativeEmail'],
                'phone': sellOffer['legalRepresentativePhone'],
                'label': True
            },])

            if electronicSignature['error'] == True:
                return response({'error': True, 'message': electronicSignature['message']['message']}, 400)
        
            buyOrderData = {
                'operation' : operation.id,
                'code'      : electronicSignature['message']['document'],
                'name'      : requestId,
                'url'       : '',
                'date'      : timezone.now().date().isoformat(),
                'status'    : 1,
                'signStatus': 0,
            }
            
            # serializer the buy order
            serializer = BuyOrderSerializer(data=buyOrderData, context={'request': request})
            if serializer.is_valid():
                serializer.save()
            else:
                return response({'error': True, 'message': serializer.errors}, 400)
            
            return response({'error': False, 'message':'Firma enviada correctamente'}, 200)
        except Exception as e:
            return response({'error': True, 'message': str(e)}, e.status_code if hasattr(e, 'status_code') else 500)
    

    @checkRole(['admin'])
    def get(self, request, pk=None):
        try:

            if len(request.query_params) > 0:
                if request.query_params.get('opId') != 'undefined':
                    buyOrder = BuyOrder.objects.get(operation__opId=request.query_params.get('opId'))
                    if buyOrder.signStatus != 1:
                        body = {
                            "request": "GET_SIGNATURE_STATUS",
                            "signature_id": buyOrder.idSignature,
                            "user": "smartevolution@co",
                            "password": "brtSji0_nQ",
                        }
                        res = requests.post('https://api.lleida.net/cs/v1/get_signature_status', json=body)
                        match res.json()['signature_status']:
                            case 'ready':
                                pass
                            case 'signed':
                                buyOrder.signStatus = 1
                                buyOrder.save()
                            case 'expired':
                                buyOrder.signStatus = 2
                                buyOrder.save()
                            case 'declined':
                                buyOrder.signStatus = 3
                                buyOrder.save()
                            case 'failed':
                                buyOrder.signStatus = 4
                                buyOrder.save()
                            case 'canceled':
                                buyOrder.signStatus = 5
                                buyOrder.save()

                    buyOrder = BuyOrder.objects.filter(operation__opId=request.query_params.get('opId'))
                    page       = self.paginate_queryset(buyOrder)
                    if page is not None:
                        serializer = BuyOrderReadOnlySerializer(page, many=True)
                        return self.get_paginated_response(serializer.data)                    
                else:
                    verifyBuyOrder   = BuyOrder.objects.all()
                    for x in verifyBuyOrder:
                        if x.signStatus != 1:
                            body = {
                                "request": "GET_SIGNATURE_STATUS",
                                "signature_id": x.idSignature,
                                "user": "smartevolution@co",
                                "password": "brtSji0_nQ",
                            }
                            # get the signature status
                            res = requests.post('https://api.lleida.net/cs/v1/get_signature_status', json=body)
                            match res.json()['signature_status']:
                                case 'ready':
                                    pass
                                case 'signed':
                                    #get all operations with the same opId
                                    operations = PreOperation.objects.filter(opId=x.operation.opId)
                                    # set the status of all operations to 3
                                    for operation in operations:
                                        operation.status = 3
                                        operation.save()
                                    x.signStatus = 1
                                    x.save()
                                case 'expired':
                                    #get all operations with the same opId
                                    operations = PreOperation.objects.filter(opId=x.operation.opId)
                                    # set the status of all operations to 3
                                    for operation in operations:
                                        operation.status = 5
                                        operation.save()
                                    x.signStatus = 2
                                    x.save()
                                case 'declined':
                                    x.signStatus = 3
                                    x.save()
                                case 'failed':
                                    x.signStatus = 4
                                    x.save()
                                case 'canceled':
                                    x.signStatus = 5
                                    x.save()
                                    
                    buyOrders  = BuyOrder.objects.all()
                    page       = self.paginate_queryset(buyOrders)
                    if page is not None:
                        serializer = BuyOrderReadOnlySerializer(page, many=True)
                        return self.get_paginated_response(serializer.data)


            if pk:
                if pk != 'all':
                    buyOrder   = BuyOrder.objects.get(pk=pk).first()
                    serializer = BuyOrderSerializer(buyOrder, context={'request': request})
                    return response({'error': False, 'data': serializer.data}, 200)
                else:
                    verifyBuyOrder   = BuyOrder.objects.all()
                    for x in verifyBuyOrder:
                        if x.signStatus != 1:
                            body = {
                                "request": "GET_SIGNATURE_STATUS",
                                "signature_id": x.idSignature,
                                "user": "smartevolution@co",
                                "password": "brtSji0_nQ",
                            }
                            # get the signature status
                            res = requests.post('https://api.lleida.net/cs/v1/get_signature_status', json=body)
                            match res.json()['signature_status']:
                                case 'ready':
                                    pass
                                case 'signed':
                                    if x.operation.status != 4:
                                        x.operation.status = 3
                                        x.operation.save()
                                    x.signStatus = 1
                                    x.save()
                                case 'expired':
                                    x.operation.status = 5
                                    x.operation.save()
                                    x.signStatus = 2
                                    x.save()
                                case 'declined':
                                    x.signStatus = 3
                                    x.save()
                                case 'failed':
                                    x.signStatus = 4
                                    x.save()
                                case 'canceled':
                                    x.signStatus = 5
                                    x.save()
                                    
                    buyOrders  = BuyOrder.objects.all()
                    page       = self.paginate_queryset(buyOrders)
                    if page is not None:
                        serializer = BuyOrderReadOnlySerializer(page, many=True)
                        return self.get_paginated_response(serializer.data)
        except Exception as e:
            return response({'error': True, 'message': str(e)}, e.status_code if hasattr(e, 'status_code') else 500)
        


class BuyOrderWebhookAV(BaseAV):
    
    def post(self, request):
        try:
            environ.Env.read_env()
            env = environ.Env()
            logger.debug(request.data)
            if request.data['status'] == 'FINISH':
                # get the buy order from the document code
                buyOrder = BuyOrder.objects.get(code=request.data['code'])
                opId = buyOrder.operation.opId
                integrationCode = buyOrder.operation.bill.integrationCode
                buyOrder.signStatus = 1
                buyOrder.save()

                # get the operations with the same opId and the same investor then update the status to 1
                operations = PreOperation.objects.filter(opId=buyOrder.operation.opId, investor=buyOrder.operation.investor)
                
                for operation in operations:
                 
                    operation.status = 1
                    log_balance_change(operation.clientAccount, operation.clientAccount.balance, (operation.clientAccount.balance - (operation.presentValueInvestor + operation.GM)), -(operation.presentValueInvestor + operation.GM), 'buy_order', operation.id, 'BuyOrderWebHookAv - post')
                    operation.clientAccount.balance -= (operation.presentValueInvestor + operation.GM)
                    operation.clientAccount.save()
                    operation.save()
                logger.debug('cambió status a 1 y guarda las operaciones')

                # get the investors from the operation 
                investors = PreOperation.objects.filter(opId=buyOrder.operation.opId).values('investor').distinct()
                logger.debug('obtiene inversores')
                allBuyOrdersSent = False
                buyOrders        = []

                # check if every investor has a buy order
                for investor in investors:
                    logger.debug('if for investors')
                    if not BuyOrder.objects.filter(operation__opId=buyOrder.operation.opId, operation__investor=investor['investor']).exists():
                        logger.debug('no encontro la orden de compra')
                        allBuyOrdersSent = False
                        break
                    else:
                        logger.debug('si encontro la orden de compra')
                        allBuyOrdersSent = True
                        buyOrders.append(BuyOrder.objects.get(operation__opId=buyOrder.operation.opId, operation__investor=investor['investor']))
                
                
                
                
                logger.debug('checked if every investor has a buy order')
                
                
                
                
                if allBuyOrdersSent == False:
                    return response({'error': False, 'message': 'ok'}, 200)
                logger.debug('condicional allBuyOrdersSent')
                buyOrdersSigned = False
                buyOrderCodes   = []

                # check if all the buy orders are signed - status 1
                for buyOrder in buyOrders:
                    if buyOrder.signStatus != 1:
                        buyOrdersSigned = False
                        break
                    else:
                        buyOrdersSigned = True
                        buyOrderCodes.append(buyOrder.code)
                logger.debug('checked if all the buy orders are signed - status 1')
                
                
                
                if buyOrdersSigned == False:
                    return response({'error': False, 'message': 'ok - buy order'}, 200)
                logger.debug('checked if buyOrdersSigned == False')
                
                
                
                
                ordersSigned = False
                ordersUrl    = []

                for buyOrderCode in buyOrderCodes:
                    # Download the buy order
                    signature = getSignatureStatus(buyOrderCode)
                    logger.debug('obtener signature')
                    logger.debug(buyOrderCode)
                    logger.debug(f'signature file {signature}')
                   # if signature['message']['status'] == 'FINISH':
                     #   ordersSigned = True
                        # get the buy order from the document code
                     #   buyOrderData = BuyOrder.objects.get(code=buyOrderCode)
                       # downloadDocument = requests.get(signature['message']['url'])
                       # logger.debug('111')
                        #if downloadDocument.status_code == 200:
                       #     route = f'orden-de-compra-{gen_uuid()}.pdf'
                           # with open(route, 'wb') as archivo:
                          #      archivo.write(downloadDocument.content)
                              #  ordersUrl.append({
                            #        'route': route,
                             #       'investor':buyOrderData.operation.investor.first_name if buyOrderData.operation.investor.first_name else buyOrderData.operation.investor.social_reason
                             #   })
                     #   else:
                              #  IntegrationHistory.objects.create(
                         #           id=gen_uuid(),
                             #       integrationCode=None,
                              #      status='FAILED',
                             #       message=f"Error al descargar el archivo: {downloadDocument.status_code}",
                             #       response=None
                             #   )
                               # return response({'error': True, 'message': f"Error al descargar el archivo: {downloadDocument.status_code}"}, downloadDocument.status_code)
                   # else:
                        #ordersSigned = False
                       # break
                    
                
                logger.debug('checked if buyOrdersSigned == False')
                
                
                #if ordersSigned == False:
                    # remove the files
                   # for order in ordersUrl:
                   #     os.remove(order['route'])
                    #return response({'error': False, 'message': 'ok'}, 200)
                
                logger.debug('checked ordersSigned == False')
                # Gen the negotiation summary
                negotiationSummary = NegotiationSummary.objects.get(opId=opId)
                data = summary_context(negotiationSummary)
                fileName = f'resumen-de-negociacion-{gen_uuid()}.pdf'
                filesBody = []
                template = get_template('negotiationSummary.html')
                renderedTemplate = template.render(data)
                parseBase64 = pdfToBase64(renderedTemplate)
                logger.debug('creating pdf') 
                # Add the data:application/pdf;base64, to the base64 string
                file = parseBase64['pdf']
                logger.debug('parsing64') 
                # Save temporal pdf                        
                xmlData = b64decode(file, validate=True)
                logger.debug('Save temporal pdf ') 
                with open(fileName, 'wb') as f:
                    f.write(xmlData)
                logger.debug('writed xml') 
                # add the negotiation summary to filesBody
                filesBody.append(('archivo', (f'RESUMEN DE NEGOCIACION OP {opId}.pdf', open(fileName, 'rb'), 'application/pdf')))
                logger.debug('added the negotiation summary to filesBody') 
                for order in ordersUrl:
                    filesBody.append(('archivo', (f'ORDEN DE COMPRA OP {opId} {order["investor"]}.pdf', open(order['route'], 'rb'), 'application/pdf')))
                logger.debug('finished for order in ordersUrl') 
                # send the request
                Headers = {
                    "Authorization":"LaKhDHjvVsmHuS/BNXfOdk1b8Y2w4fmNcDBUGtAnFnSlMieWJWvgcVHOJbgTORTJHeIXy3RgHCXEUVHGJf4cVA="
                }
                logger.debug('sent the request') 
               # url = f"https://fd-appservice-prod.azurewebsites.net/api/v1/Negotiation/{integrationCode}/IntegrateNegotiation"
               # res = requests.post(url, data={"NumeroOperacion":opId}, files=filesBody, headers=Headers)
               # logger.debug(res)
               # logger.debug('prepared url and res') 
               # if res.status_code != 200:
                   # IntegrationHistory.objects.create(
                      #  id=gen_uuid(),
                    #    integrationCode=integrationCode,
                    #    status='FAILED',
                      #  message="",
                    #    response=res.json()
                     #   )
                    
                
               # else:
                    # save the integration history
                   # IntegrationHistory.objects.create(
                    #    id=gen_uuid(),
                    #    integrationCode=integrationCode,
                    #    status='SUCCESS',
                    #    message="",
                   #     response=res.json()
                  #  )
                    
                logger.debug('if terminado de creacion de integrationHistory') 
                # delete the files
                os.remove(fileName)
                for order in ordersUrl:
                    os.remove(order['route'])
                logger.debug('deleted the files') 
                return response({'error': False, 'message': 'ok'}, 200)
                
            else:
                # ❌ Faltaba manejar el caso cuando status != 'FINISH'
                logger.debug('# ❌ Faltaba manejar el caso cuando status != FINISH') 
                return response({'error': False, 'message': 'Status not FINISH'}, 200)
        except Exception as e:
            logger.debug('# ❌ todo falló') 
            IntegrationHistory.objects.create(
            id=gen_uuid(),
            integrationCode=request.data['code'],
            status='FAILED',
            message=str(e),
            response=None
            )
            status_code = getattr(e, 'status_code', 500) if hasattr(e, 'status_code') else 500
            return response({'error': True, 'message': str(e)}, status_code)
