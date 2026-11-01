from pathlib import Path
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from bank_statement.dataclasses import ExtractionResult
from bank_statement.models import BankAccount, BankStatement
from bank_statement import services
from bank_statement.tests.fixtures import CARD_TEXT, card_statement
from bank_statement.tests.pdf_fixtures import write_pdf


class BankStatementViewTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "statement.pdf"
        write_pdf(self.path, [CARD_TEXT])
        override = override_settings(MEDIA_ROOT=Path(folder.name) / "media", BANK_STATEMENT_FINANCE_OWNER="personal")
        override.enable()
        self.addCleanup(override.disable)
        self.staff = get_user_model().objects.create_user(username="statement-reviewer", is_staff=True)
        self.client.force_login(self.staff)
        self.account = BankAccount.objects.create(label="Card", bank_name="BANCO EJEMPLO", account_type="credit_card", currency="MXN", masked_identifier="****1234")

    def processed(self):
        uploaded = services.prepare_bank_statement_upload(str(self.path), "statement.pdf", "manual_upload", {}, enqueue=False)
        statement, source = card_statement()
        with patch("bank_statement.services.extract_bank_statement", return_value=ExtractionResult(statement, source, {"fixture": "raw"})):
            services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id)
        return BankStatement.objects.get(pk=uploaded.statement_id)

    def detail_url(self, statement):
        return reverse("bank-statements:detail", args=[statement.pk])

    def form_data(self, statement):
        return {
            "version": str(statement.version), "bank_name": "BANCO EJEMPLO", "account_type": "credit_card",
            "account_identifier": "****1234", "currency": "MXN", "period_start": "2026-10-01", "period_end": "2026-10-31",
            "opening_balance": "10000.00", "closing_balance": "9000.00", "total_increases": "2000.00", "total_decreases": "3000.00",
            "balance_basis": "credit_posted_balance", "transaction_order": "unknown", "account": str(self.account.pk),
            "rows-TOTAL_FORMS": "2", "rows-INITIAL_FORMS": "2", "rows-MIN_NUM_FORMS": "0", "rows-MAX_NUM_FORMS": "1000",
            "rows-0-row_key": "0", "rows-0-date": "2026-10-05", "rows-0-posting_date": "", "rows-0-description": "TIENDA",
            "rows-0-amount": "2000.00", "rows-0-effect": "increase", "rows-0-running_balance": "", "rows-0-reference": "",
            "rows-1-row_key": "1", "rows-1-date": "2026-10-10", "rows-1-posting_date": "", "rows-1-description": "PAGO",
            "rows-1-amount": "3000.00", "rows-1-effect": "decrease", "rows-1-running_balance": "", "rows-1-reference": "",
            "action": "save",
        }

    def test_statement_pages_and_source_require_staff(self):
        statement = self.processed()
        self.client.logout()
        for url in [reverse("bank-statements:list"), reverse("bank-statements:upload"), self.detail_url(statement), reverse("bank-statements:source", args=[statement.pk])]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 302)

    def test_staff_pdf_upload_creates_pending_statement_and_retains_source(self):
        uploaded = SimpleUploadedFile("statement.pdf", self.path.read_bytes(), content_type="application/pdf")
        response = self.client.post(reverse("bank-statements:upload"), {"document": uploaded})
        statement = BankStatement.objects.get()
        self.assertRedirects(response, self.detail_url(statement))
        self.assertEqual(statement.status, "pending")
        self.assertTrue(services.statement_source_path(statement).is_file())

    def test_review_shows_pdf_source_evidence_and_editable_transactions(self):
        statement = self.processed()
        response = self.client.get(self.detail_url(statement))
        self.assertContains(response, "TIENDA")
        self.assertContains(response, 'name="rows-0-amount"')
        self.assertContains(response, reverse("bank-statements:source", args=[statement.pk]))
        self.assertContains(response, "Approve statement")

    def test_balance_mismatch_is_saved_for_review_and_blocks_approval(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update(action="approve", closing_balance="9500.00")
        response = self.client.post(self.detail_url(statement), data, follow=True)
        self.assertEqual(response.status_code, 200)
        statement.refresh_from_db()
        self.assertEqual(statement.status, "needs_review")
        self.assertContains(response, "Movements imply 9000.00")

    def test_unverified_balance_warning_survives_manual_approval(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update(action="approve", opening_balance="", closing_balance="", balance_basis="unknown",
                    invalidation_reason="These figures describe total installment debt rather than the posted balance.")
        response = self.client.post(self.detail_url(statement), data, follow=True)
        statement.refresh_from_db()
        self.assertEqual(statement.status, "approved")
        self.assertContains(response, "insufficient comparable information")
        self.assertContains(response, "These figures describe total installment debt")
        self.assertNotContains(response, 'name="rows-0-amount"')

    def test_a_missing_transaction_can_be_added_without_editing_json(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update({"rows-TOTAL_FORMS": "3", "rows-2-row_key": "", "rows-2-date": "2026-10-20",
                     "rows-2-description": "MISSING CHARGE", "rows-2-amount": "10.00", "rows-2-effect": "increase",
                     "closing_balance": "9010.00", "total_increases": "2010.00"})
        response = self.client.post(self.detail_url(statement), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(statement.transactions.count(), 3)
        self.assertEqual(statement.transactions.get(position=2).description, "MISSING CHARGE")

    def test_spurious_row_can_be_removed_with_balances_corrected(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update({"rows-1-DELETE": "on", "closing_balance": "12000.00", "total_decreases": "0.00"})
        self.assertEqual(self.client.post(self.detail_url(statement), data).status_code, 302)
        self.assertEqual(statement.transactions.count(), 1)
        self.assertEqual(statement.transactions.get().description, "TIENDA")

    def test_large_review_forms_can_save_more_than_the_default_field_limit(self):
        statement = self.processed()
        data = self.form_data(statement)
        for index in range(2, 122):
            data.update({f"rows-{index}-row_key": "", f"rows-{index}-date": "2026-10-20",
                         f"rows-{index}-posting_date": "", f"rows-{index}-description": "Reviewed charge",
                         f"rows-{index}-amount": "1.00", f"rows-{index}-effect": "increase",
                         f"rows-{index}-running_balance": "", f"rows-{index}-reference": "", f"rows-{index}-DELETE": ""})
        data.update({"rows-TOTAL_FORMS": "122", "closing_balance": "9120.00", "total_increases": "2120.00"})
        self.assertEqual(self.client.post(self.detail_url(statement), data).status_code, 302)
        self.assertEqual(statement.transactions.count(), 122)

    def test_stale_form_does_not_overwrite_a_newer_correction(self):
        statement = self.processed()
        data = self.form_data(statement)
        self.assertEqual(self.client.post(self.detail_url(statement), data).status_code, 302)
        self.assertEqual(self.client.post(self.detail_url(statement), data).status_code, 409)

    def test_review_can_create_an_account_before_approval(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update(account="", new_account_label="Another card", action="approve")
        response = self.client.post(self.detail_url(statement), data)
        self.assertEqual(response.status_code, 302)
        statement.refresh_from_db()
        self.assertEqual(statement.account.label, "Another card")
        self.assertEqual(statement.status, "approved")

    def test_pdf_source_is_served_inline_and_cannot_escape_storage(self):
        statement = self.processed()
        url = reverse("bank-statements:source", args=[statement.pk])
        response = self.client.get(url)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(b"".join(response.streaming_content), self.path.read_bytes())
        BankStatement.objects.filter(pk=statement.pk).update(source_key="../outside.pdf")
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_pdf_download_is_available_without_a_builtin_browser_viewer(self):
        statement = self.processed()
        response = self.client.get(reverse("bank-statements:source", args=[statement.pk]) + "?download=1")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), self.path.read_bytes())

    def test_saved_invalidation_shows_original_value_reason_and_source_on_reload(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update(closing_balance="", balance_basis="unknown", invalidation_reason="This printed balance includes future installments.")
        self.assertEqual(self.client.post(self.detail_url(statement), data).status_code, 302)
        response = self.client.get(self.detail_url(statement))
        self.assertContains(response, "Invalidated checks and values")
        self.assertContains(response, "This printed balance includes future installments.")
        self.assertContains(response, "9000.00")
        self.assertContains(response, "SALDO AL CORTE")
        self.assertContains(response, "statement-reviewer")

    def test_manual_field_provenance_is_distinguished_from_original_extraction(self):
        statement = self.processed()
        data = self.form_data(statement)
        data.update({"rows-0-amount": "2500.00", "closing_balance": "9500.00", "total_increases": "2500.00"})
        response = self.client.post(self.detail_url(statement), data, follow=True)
        self.assertContains(response, "Corrected manually")
        self.assertContains(response, "Original extracted value: 2000.00")
        self.assertContains(response, "Correction history")
