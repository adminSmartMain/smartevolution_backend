from decimal import Decimal

from django.template.loader import get_template
from django.test import SimpleTestCase
from django.utils import translation


class NegotiationPdfColumnTests(SimpleTestCase):
    def test_future_column_uses_amount_and_subtotals_have_no_decimals(self):
        context = {
            'sellReport': {'billsList': [{
                'payer': 'PAGADOR_PRUEBA', 'VRBuy': 12345678,
                'VRFuture': 21470583, 'VRAmount': 22600614, 'totalGM': 106429,
            }]},
            'negotiationSummary': {'totalDiscounts': Decimal('25000000.0'),
                                   'total': Decimal('174780197.0'),
                                   'totalDeposits': Decimal('174780197.0'),
                                   'pendingToDeposit': Decimal('0.0')},
        }
        with translation.override('es'):
            html = get_template('negotiationSummary.html').render(context)
        row = html.split('PAGADOR_PRUEBA', 1)[1].split('</tr>', 1)[0]
        self.assertIn('22.600.614', row)
        self.assertIn('21.470.583', row)
        self.assertNotIn('106.429', row)
        self.assertIn('25.000.000', html)
        self.assertNotIn('25.000.000,0', html)
        self.assertNotIn('174.780.197,0', html)

    def test_investor_purchase_order_still_renders_gm(self):
        with translation.override('es'):
            html = get_template('newBuyOrderSignatureTemplate.html').render({
                'bills': [{'VRFuture': 21470583, 'totalGM': 106429}]
            })
        self.assertIn('106.429', html)
