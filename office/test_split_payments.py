from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from .banking import allocate_payment, auto_match_transaction, undo_payment
from .models import Invoice, PaymentMatch
from .test_banking import BankingFixtureMixin
from .views import build_accounting_report


class SplitPaymentTests(BankingFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.accountant)
        self.first = self.issued_invoice('100')
        self.second = self.issued_invoice('100')
        self.receipt = self.bank_transaction(amount_minor=20000, description='Personal transfer')
        self.url = reverse('office:payment-split', args=[self.receipt.pk])
        self.data = {
            f'allocate_{self.first.pk}': '100.00',
            f'allocate_{self.second.pk}': '100',
            'note': 'Forwarded from personal account',
        }

    def report(self, month=None):
        return build_accounting_report(
            date(2026, month, 1) if month else date(2020, 1, 1),
            date(2026, month, 28) if month else date(2099, 1, 1),
        )

    def allocate(self, receipt, amounts):
        return allocate_payment(
            receipt, amounts, method=PaymentMatch.Method.MANUAL, user=self.accountant
        )

    def test_combined_receipt_and_undo(self):
        self.assertContains(self.client.get(self.url), self.first.number)
        self.assertRedirects(self.client.post(self.url, self.data), reverse('office:payments'))
        self.assertEqual(Invoice.objects.filter(status='paid').count(), 2)
        self.assertEqual(self.receipt.allocations.count(), 2)
        self.assertEqual(self.report()['recorded_payments'], Decimal('200'))
        self.assertEqual(self.report()['current_outstanding'], 0)
        page = self.client.get(reverse('office:payments'), {'status': 'matched'})
        self.assertEqual(page.context['matched_count'], 1)
        self.assertContains(page, 'Personal transfer', count=1)
        self.assertContains(page, self.second.number)
        self.assertContains(page, self.data['note'])
        self.client.post(self.url, self.data)
        self.assertEqual(self.receipt.allocations.count(), 2)
        self.assertIsNone(auto_match_transaction(self.receipt))
        match = self.receipt.allocations.first()
        self.assertEqual(match.amount, 100)
        self.assertEqual(match.matched_by, self.accountant)
        self.client.post(reverse('office:payment-unmatch', args=[match.pk]))
        self.assertEqual(Invoice.objects.filter(status='issued').count(), 2)
        self.assertEqual(self.report()['current_outstanding'], 200)
        self.assertFalse(PaymentMatch.objects.exists())

    def test_part_payment_then_final_receipt_in_different_month_and_undo(self):
        first = self.bank_transaction(amount_minor=13501)
        final = self.bank_transaction(amount_minor=6499, reference=self.second.number)
        for receipt, month in [(first, 11), (final, 12)]:
            receipt.settled_at = receipt.settled_at.replace(year=2026, month=month, day=10)
            receipt.save()
        matches = self.allocate(first, {self.first.pk: 10000, self.second.pk: 3501})
        self.assertEqual(self.report(11)['current_outstanding'], Decimal('64.99'))
        self.assertEqual(self.report(11)['recorded_payments'], Decimal('135.01'))
        self.second.refresh_from_db()
        self.assertEqual(self.second.status, 'issued')
        with self.assertRaises(ValidationError):
            self.second.mark_paid()
        with self.assertRaises(ValidationError):
            self.second.cancel()
        self.assertIsNotNone(auto_match_transaction(final))
        self.assertEqual(self.report(12)['recorded_payments'], Decimal('64.99'))
        self.assertEqual(self.report(11)['recorded_payments'], Decimal('135.01'))
        self.assertEqual(self.report()['current_outstanding'], 0)
        undo_payment(matches[0])
        self.assertEqual(self.report()['current_outstanding'], Decimal('135.01'))
        self.assertEqual(self.report()['recorded_payments'], Decimal('64.99'))

    def test_invalid_amounts_and_stale_form(self):
        for bad in ['0', '-1', '100.001', '99.99', '100.01', '']:
            data = self.data.copy()
            data[f'allocate_{self.second.pk}'] = bad
            self.assertTrue(self.client.post(self.url, data).context['form'].errors)
        self.second.mark_paid()
        with self.assertRaises(ValidationError):
            self.allocate(self.receipt, {self.first.pk: 10000, self.second.pk: 10000})
        self.assertFalse(PaymentMatch.objects.exists())
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, 'issued')

    def test_duplicate_ignored_and_outgoing_receipts(self):
        amounts = {self.first.pk: 10000, self.second.pk: 10000}
        self.allocate(self.receipt, amounts)
        with self.assertRaises(ValidationError):
            self.allocate(self.receipt, amounts)
        outgoing = self.bank_transaction(amount_minor=-20000)
        ignored = self.bank_transaction(amount_minor=20000)
        ignored.ignored_at = ignored.transaction_at
        ignored.save()
        for receipt in [ignored, outgoing]:
            with self.assertRaises(ValidationError):
                self.allocate(receipt, amounts)
        self.assertEqual(PaymentMatch.objects.count(), 2)

    def test_manual_paid_reconciliation_keeps_payment_on_undo(self):
        self.first.mark_paid()
        receipt = self.bank_transaction(amount_minor=10000, reference=self.first.number)
        match = auto_match_transaction(receipt)
        self.assertEqual(self.report()['recorded_payments'], 100)
        undo_payment(match)
        self.assertEqual(self.report()['recorded_payments'], 100)

    def test_guest_cannot_allocate(self):
        self.client.logout()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertFalse(PaymentMatch.objects.exists())
