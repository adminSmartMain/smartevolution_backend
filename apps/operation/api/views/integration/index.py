from apps.report.negotiation import summary_context
# Rest framework
from rest_framework.generics import GenericAPIView

# Models 
from apps.report.api.models.index import NegotiationSummary
from apps.operation.api.models.index import PreOperation, BuyOrder, IntegrationHistory
# Serializers

# Utils
from apps.base.utils.index import response, pdfToBase64, gen_uuid
from django.template.loader import get_template
from base64 import b64decode
from apps.report.utils.index import getSignatureStatus
import requests
import os
from base64 import b64decode


class OperationIntegrationAV(GenericAPIView):

    def post(self, request):
        try:
            # Get the operations with the bills who has the same integrationCode
            operations = PreOperation.objects.filter(bill__integrationCode=request.data['integrationCode'])
            # get the buy order code from one of the operations
            code = ""
            route = ""
            investor = ""
            opId = 0
            for operation in operations:
                try:
                    buyOrder = BuyOrder.objects.get(operation=operation.id)
                    code = buyOrder.code
                    opId = operation.opId
                    investor = operation.investor.social_reason if operation.investor.social_reason else operation.investor.first_name + " " + operation.investor.last_name
                    break
                except:
                    pass

            signature = getSignatureStatus(code)
            # check if the status is finish
            if signature['message']['status'] != 'FINISH':
                return response({'error': False, 'message': 'La operación aun no esta aprobada'}, 200)

            negotiationSummary = NegotiationSummary.objects.get(opId=opId)
            data = summary_context(negotiationSummary)
            template = get_template('negotiationSummary.html')
            data = template.render(data)
            parseBase64 = pdfToBase64(data)
            # Add the data:application/pdf;base64, to the base64 string
            file = parseBase64['pdf']
            # Save temporal pdf
            fileName = f'resumen-de-negociacion-{gen_uuid()}.pdf'
            xmlData = b64decode(file, validate=True)
            with open(fileName, 'wb') as f:
                f.write(xmlData)

            # Get the document from niyaraki
            downloadDocument = requests.get(signature['message']['url'])
            if downloadDocument.status_code == 200:
                route = f'orden-de-compra-{gen_uuid()}.pdf'
                with open(route, 'wb') as archivo:
                    archivo.write(downloadDocument.content)
            else:
                print(f"Error al descargar el archivo: {downloadDocument.status_code}")

            headers = {
                'Authorization':'opuD1A63bkjnYULV1gDieYG+9B/R4D1kcYrwCB/qLjo='
            }

            filesBody = [
                ('archivo', (f'ORDEN DE COMPRA OP {opId} - {investor.upper()}.pdf', open(route, 'rb'), 'application/pdf')),
                ('archivo', (f'RESUMEN DE NEGOCIACION OP {opId}.pdf', open(fileName, 'rb'), 'application/pdf'))
                ]

            dataBody = {
                'numeroOperacion':request.data['integrationCode']
            }
 
            requestUrl = f"https://fd-appservice-test.azurewebsites.net/api/v1/Negotiation/{request.data['integrationCode']}/IntegrateNegotiation"
            request = requests.post(requestUrl, files=filesBody, data=dataBody, headers=headers)
            
            # Delete the files
            os.remove(route)
            os.remove(fileName)


            if request.status_code != 200:
                IntegrationHistory.objects.create(
                id=gen_uuid(),
                integrationCode=request.data['integrationCode'],
                status='FAILED',
                message=request.json()['message'],
                response=request.json()
                )
            else:
            # save the integration history
                IntegrationHistory.objects.create(
                    id=gen_uuid(),
                    integrationCode=request.data['integrationCode'],
                    status='SUCCESS',
                    message=request.json()['message'],
                    response=request.json()
                )

            return response({'error': False, 'message': 'operación realizada con éxito'}, 200)
        except Exception as e:
            IntegrationHistory.objects.create(
                id=gen_uuid(),
                integrationCode=None,
                status='FAILED',
                message=str(e),
                response=None
            )
            return response({'error': True, 'message': e}, 500)
