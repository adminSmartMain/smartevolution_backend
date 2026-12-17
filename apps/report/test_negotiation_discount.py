from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError
from apps.report.api.serializers.negotiationSummary.index import NegotiationSummarySerializer


def discount(pk, amount):
    return SimpleNamespace(pk=pk, amount=amount, description='Abono', date=None,
                           third_id=None, accountingControl_id=None, typeExpenditure_id=None,
                           updated_at=None, delete=MagicMock(), save=MagicMock())


class DiscountUpdateTests(SimpleTestCase):
    def setUp(self):
        self.summary = SimpleNamespace(
            pk='summary', opId='4702', valueToDiscount=30000000, investorDiscount=1000000,
            billValue=0, totalDiscounts=0, total=29000000, pendingToDeposit=29000000,
            manualAdjustment=0, observations='', save=MagicMock(),
        )
        self.user = SimpleNamespace(id='user', email='user@example.com')

    def run_update(self, incoming, existing=(), deposits=(), expected=None, removed=(), **changes):
        request = SimpleNamespace(user=self.user, data={
            'pendingAccounts': incoming, 'removedPendingAccountIds': list(removed),
            'expectedPendingAccounts': expected if expected is not None else [
                {'id': item.pk, 'updated_at': None} for item in existing],
        })
        with patch('apps.report.api.serializers.negotiationSummary.index.NegotiationSummary') as summaries, \
             patch('apps.report.api.serializers.negotiationSummary.index.PendingAccount') as accounts, \
             patch('apps.report.api.serializers.negotiationSummary.index.EmitterDeposit') as deposit_model, \
             patch('apps.report.api.serializers.negotiationSummary.index.PendingAccountSerializer') as serializer_class, \
             patch('apps.report.api.serializers.negotiationSummary.index.OperationLog') as audit:
            summaries.objects.select_for_update.return_value.get.return_value = self.summary
            accounts.objects.select_for_update.return_value.filter.return_value = existing
            deposit_model.objects.filter.return_value = deposits

            def build_serializer(instance, data, **kwargs):
                serializer = MagicMock()
                serializer.validated_data = data
                serializer.save.return_value = discount(instance.pk if instance else 'new', data['amount'])
                return serializer

            serializer_class.side_effect = build_serializer
            result = NegotiationSummarySerializer(context={'request': request}).update(self.summary, changes)
            return result, audit

    def test_invoice_number_can_be_updated_and_cleared(self):
        for number in ('FE-0012A', ''):
            result, _ = self.run_update([], billId=number)
            self.assertEqual(result.billId, number)
            self.assertIn('billId', result.save.call_args.kwargs['update_fields'])

    def test_omitted_invoice_number_is_preserved(self):
        self.summary.billId = 'FE-0012A'
        result, _ = self.run_update([], observations='Actualizado')
        self.assertEqual(result.billId, 'FE-0012A')
        self.assertNotIn('billId', result.save.call_args.kwargs['update_fields'])

    def test_editing_metadata_does_not_rewrite_discounts_or_settle_again(self):
        item = discount('existing', 1000)
        result, audit = self.run_update([{'id': 'existing', 'amount': 1000}], [item], billId='FE-9')
        self.assertEqual(result.save.call_args.kwargs['update_fields'], ['billId', 'updated_at', 'user_updated_at'])
        item.save.assert_not_called()
        audit.objects.create.assert_not_called()

    def test_adjustment_affects_pending_and_is_audited(self):
        result, audit = self.run_update([], manualAdjustment=1)
        self.assertEqual(result.pendingToDeposit, 28999999)
        audit.objects.create.assert_called_once()

    def test_invoice_prefix_alone_is_empty(self):
        for number in ('FE-', ''):
            serializer = NegotiationSummarySerializer(data={'billId': number}, partial=True)
            serializer.is_valid(raise_exception=True)
            self.assertEqual(serializer.validated_data['billId'], '')

    def test_invoice_edit_cannot_change_amounts(self):
        with self.assertRaises(ValidationError):
            self.run_update([], billId='FE-0012A', billValue=99)
        self.summary.save.assert_not_called()

    def test_add_discount_preserves_operation_values_with_deposits(self):
        result, audit = self.run_update([{'amount': 23998450}], deposits=[SimpleNamespace(amount=1000000)])
        self.assertEqual(result.valueToDiscount, 30000000)
        self.assertEqual(result.totalDiscounts, 23998450)
        self.assertEqual(result.pendingToDeposit, 4001550)
        audit.objects.create.assert_called_once()

    def test_edit_discount_and_keep_existing_identifier(self):
        item = discount('existing', 1000)
        result, audit = self.run_update([{'id': 'existing', 'amount': 2000}], [item])
        self.assertEqual(result.totalDiscounts, 2000)
        self.assertEqual(audit.objects.create.call_args.kwargs['extra_data']['discounts_after'][0]['id'], 'existing')
        item.delete.assert_not_called()

    def test_delete_discount_and_recalculate(self):
        item = discount('existing', 1000)
        with self.assertRaises(ValidationError):
            self.run_update([], [item])
        item.save.assert_not_called()
        result, audit = self.run_update([], [item], removed=['existing'])
        self.assertEqual(result.totalDiscounts, 0)
        item.delete.assert_not_called()
        self.assertFalse(item.state)
        item.save.assert_called_once()
        audit.objects.create.assert_called_once()

    def test_edit_after_deposit_can_produce_negative_balance(self):
        item = discount('existing', 1000)
        result, _ = self.run_update([{'id': 'existing', 'amount': 2000}], [item], [SimpleNamespace(amount=29000000)])
        self.assertEqual(result.pendingToDeposit, -2000)

    def test_stale_discount_list_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.run_update([], [discount('existing', 1000)], expected=[])
        self.summary.save.assert_not_called()
