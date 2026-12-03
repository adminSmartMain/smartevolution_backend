from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.report.api.views.negotiationSummary.index import pdf_summary_totals


class NegotiationPdfTotalsTests(SimpleTestCase):
    def test_uses_current_discount_and_deposit_values_instead_of_old_snapshots(self):
        summary = SimpleNamespace(
            totalDiscounts=1500000, total=198280197, manualAdjustment=0,
            settledTotalDiscounts=0, settledTotal=199780197, settledPendingToDeposit=199780197,
        )
        deposits = [SimpleNamespace(amount=100000000, settledAmount=500, state=True),
                    SimpleNamespace(amount=12345, state=False)]
        totals = pdf_summary_totals(summary, deposits)
        self.assertEqual(totals['totalDiscounts'], 1500000)
        self.assertEqual(totals['total'], 198280197)
        self.assertEqual(totals['totalDeposits'], Decimal('100000000'))
        self.assertEqual(totals['pendingToDeposit'], Decimal('98280197'))

    def test_pending_includes_manual_adjustment(self):
        summary = SimpleNamespace(totalDiscounts=0, total=1000, manualAdjustment=100)
        totals = pdf_summary_totals(summary, [SimpleNamespace(amount=200, state=True)])
        self.assertEqual(totals['pendingToDeposit'], Decimal('700'))
