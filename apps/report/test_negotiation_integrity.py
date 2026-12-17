from types import SimpleNamespace
from unittest.mock import patch

from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete
from django.template.loader import get_template
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from apps.administration.models import EmitterDeposit
from apps.administration.api.serializers.emitterDeposit.index import (
    EmitterDepositSerializer, check_version,
)
from apps.report.models import PendingAccount, NegotiationSummary
from apps.report.api.serializers.negotiationSummary.index import NegotiationSummarySerializer


class NegotiationIntegrityTests(SimpleTestCase):
    def test_cascade_cannot_delete_active_or_cancelled_rows(self):
        for model in (EmitterDeposit, PendingAccount):
            for active in (True, False):
                with self.subTest(model=model, active=active), self.assertRaises(ProtectedError):
                    pre_delete.send(sender=model, instance=model(state=active))

    def test_deposit_cannot_be_unlinked_or_transferred(self):
        row = EmitterDeposit(operation_id='original', state=True, amount=1)
        serializer = EmitterDepositSerializer(row, data={}, partial=True)
        for detail in (None, SimpleNamespace(pk='other')):
            with self.assertRaises(ValidationError):
                serializer.validate({'operation': detail})

    def test_cannot_edit_cancelled_or_stale_deposit(self):
        with self.assertRaises(ValidationError):
            check_version(EmitterDeposit(state=False), {})
        with self.assertRaises(ValidationError):
            check_version(EmitterDeposit(state=True), {'expectedUpdatedAt': '2026-01-01T00:00:00Z'})

    def test_discounts_on_create_must_belong_to_the_summary(self):
        for wrong_id in (None, '123'):
            req = SimpleNamespace(data={'pendingAccounts': [{'opId': wrong_id}]})
            with self.assertRaises(ValidationError):
                NegotiationSummarySerializer(context={'request': req}).create({'opId': '4745'})

    def test_stale_summary_changes_are_rejected(self):
        row = NegotiationSummary(id='summary', opId='4745', observations='nueva')
        request = SimpleNamespace(data={'expectedSummary': {'observations': 'anterior'}})
        with patch.object(NegotiationSummary.objects, 'select_for_update') as locked:
            locked.return_value.get.return_value = row
            with self.assertRaisesMessage(ValidationError, 'Otro usuario'):
                NegotiationSummarySerializer(context={'request': request}).update(row, {'observations': ''})

    def test_preoperation_cannot_be_deleted_after_confirmation(self):
        from apps.operation.models import PreOperation

        detail = PreOperation(opId=4745)
        with patch.object(NegotiationSummary.objects, 'filter') as summaries:
            summaries.return_value.exists.return_value = True
            with self.assertRaises(ProtectedError):
                pre_delete.send(sender=PreOperation, instance=detail)

    def test_concurrent_deposit_is_not_silently_ignored(self):
        from apps.report.negotiation import verify_deposits
        with patch.object(EmitterDeposit.objects, 'filter') as rows:
            rows.return_value.values_list.return_value = [('new', None)]
            with self.assertRaises(ValidationError):
                verify_deposits('4745', {})
            verify_deposits('4745', {'new': None})

    def test_pdf_shows_all_active_rows_even_after_five_cancelled_deposits(self):
        html = get_template('negotiationSummary.html').render({
            'pendingAccounts': [{'description': f'DISCOUNT-{i}'} for i in range(7)],
            'emitterDeposits': [{'state': False, 'beneficiary': 'CANCELLED'}] * 5 + [
                {'state': True, 'beneficiary': f'DEPOSIT-{i}'} for i in range(7)],
        })
        self.assertNotIn('CANCELLED', html)
        self.assertEqual(html.count('DISCOUNT-'), 7)
        self.assertEqual(html.count('DEPOSIT-'), 7)
