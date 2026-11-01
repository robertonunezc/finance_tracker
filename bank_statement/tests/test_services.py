from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from bank_statement.dataclasses import Evidence, ExtractionResult, ExtractedValue, SourceDocument, SourcePage
from bank_statement.models import BankAccount, BankStatement, BankTransaction
from bank_statement import services
from bank_statement.tests.fixtures import CARD_TEXT, card_statement
from bank_statement.tests.pdf_fixtures import write_pdf
from extract_info.bank_statement import InvalidResponseError


class BankStatementServiceTests(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.settings_override = override_settings(MEDIA_ROOT=Path(self.folder.name) / "media", BANK_STATEMENT_FINANCE_OWNER="personal")
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.path = Path(self.folder.name) / "statement.pdf"
        write_pdf(self.path, [CARD_TEXT])
        self.account = BankAccount.objects.create(owner_key="personal", label="Main card", bank_name="BANCO EJEMPLO", account_type="credit_card", currency="MXN", masked_identifier="****1234")
        notify = patch("bank_statement.tasks.notify_bank_statement_task.delay")
        notify.start()
        self.addCleanup(notify.stop)

    def upload(self, *, source="manual_upload", path=None):
        return services.prepare_bank_statement_upload(str(path or self.path), "statement.pdf", source, {"chat_id": 42} if source == "telegram" else {}, enqueue=False)

    def extraction(self):
        statement, source = card_statement()
        return ExtractionResult(statement, source, {"fixture": "original"})

    def processed(self):
        uploaded = self.upload()
        with patch("bank_statement.services.extract_bank_statement", return_value=self.extraction()):
            self.assertTrue(services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id))
        return BankStatement.objects.get(pk=uploaded.statement_id)

    def approve(self, statement, *, payload=None, account_id=None, reason=""):
        return services.approve_bank_statement(str(statement.pk), payload or statement.corrected_payload or statement.extraction_payload, version=statement.version, reviewer="reviewer", account_id=account_id or self.account.pk, invalidation_reason=reason)

    def test_processing_saves_draft_transactions_but_never_approves_automatically(self):
        statement = self.processed()
        self.assertEqual(statement.status, "needs_review")
        self.assertIsNone(statement.approved_at)
        self.assertEqual(list(statement.transactions.order_by("position").values_list("amount", flat=True)), [Decimal("2000.00"), Decimal("3000.00")])
        self.assertEqual(statement.raw_extraction, {"fixture": "original"})
        self.assertTrue(services.statement_source_path(statement).is_file())

    def test_approval_requires_confirmed_account_then_records_reviewer(self):
        statement = self.processed()
        result = services.approve_bank_statement(str(statement.pk), statement.extraction_payload, version=statement.version, reviewer="reviewer", account_id=None)
        self.assertTrue(result.has_blocking_issues)
        statement.refresh_from_db()
        self.assertEqual(statement.status, "needs_review")
        result = self.approve(statement)
        self.assertFalse(result.has_blocking_issues, result.issues)
        statement.refresh_from_db()
        self.assertEqual(statement.status, "approved")
        self.assertEqual(statement.approved_by, "reviewer")
        self.assertIsNotNone(statement.approved_at)

    def test_manual_corrections_revalidate_without_calling_openai(self):
        statement = self.processed()
        payload = deepcopy(statement.extraction_payload)
        payload["transactions"][0]["amount"]["value"] = "2500.00"
        with patch("bank_statement.services.extract_bank_statement", side_effect=AssertionError("approval must not call OpenAI")):
            result = services.save_corrections(str(statement.pk), payload, version=statement.version, reviewer="reviewer", account_id=self.account.pk)
        self.assertIn("balance_mismatch", {item.code for item in result.issues})
        statement.refresh_from_db()
        self.assertEqual(statement.status, "needs_review")
        self.assertEqual(statement.raw_extraction, {"fixture": "original"})
        self.assertEqual(statement.transactions.get(position=0).amount, Decimal("2500.00"))
        self.assertEqual(statement.corrected_payload["transactions"][0]["amount"]["origin"], "manual")
        self.assertTrue(statement.review_history)

    def test_approved_statements_and_stale_edits_cannot_be_overwritten(self):
        statement = self.processed()
        old_version = statement.version
        self.approve(statement)
        with self.assertRaises(services.ReviewConflict):
            services.save_corrections(str(statement.pk), statement.extraction_payload, version=old_version, reviewer="reviewer", account_id=self.account.pk)
        self.assertEqual(BankStatement.objects.get(pk=statement.pk).status, "approved")

    def test_a_grounded_operand_cannot_be_removed_without_audited_invalidation(self):
        statement = self.processed()
        payload = deepcopy(statement.extraction_payload)
        payload["closing_balance"]["value"] = None
        with self.assertRaises(services.InvalidCorrectionError):
            self.approve(statement, payload=payload)
        self.assertEqual(BankStatement.objects.get(pk=statement.pk).status, "needs_review")
        result = self.approve(statement, payload=payload, reason="Printed total includes future installment debt, not the comparable posted balance.")
        self.assertFalse(result.has_blocking_issues, result.issues)
        statement.refresh_from_db()
        self.assertEqual(statement.status, "approved")
        self.assertIn("balance_not_verified", {item["code"] for item in statement.validation_result["issues"]})
        self.assertIn("closing_balance", statement.invalidated_operands)

    def test_exact_file_uploads_across_channels_reuse_one_owner_and_original_source(self):
        first = self.upload()
        second = self.upload(source="telegram")
        self.assertEqual(first.statement_id, second.statement_id)
        self.assertFalse(second.should_enqueue)
        self.assertEqual(BankStatement.objects.count(), 1)
        self.assertEqual(BankStatement.objects.get().source_type, "manual_upload")
        self.assertEqual(len(list((Path(self.folder.name) / "media").rglob("*.pdf"))), 1)

    def test_duplicate_task_delivery_does_not_extract_or_insert_twice(self):
        uploaded = self.upload()
        with patch("bank_statement.services.extract_bank_statement", return_value=self.extraction()) as extractor:
            self.assertTrue(services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id))
            self.assertFalse(services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id))
        self.assertEqual(extractor.call_count, 1)
        self.assertEqual(BankTransaction.objects.count(), 2)

    def test_expired_processing_claim_is_replaced_and_old_result_is_ignored(self):
        uploaded = self.upload()
        BankStatement.objects.filter(pk=uploaded.statement_id).update(status="processing", processing_started_at=timezone.now() - timedelta(hours=1))
        retried = self.upload(source="telegram")
        self.assertEqual(retried.statement_id, uploaded.statement_id)
        self.assertNotEqual(retried.attempt_id, uploaded.attempt_id)
        self.assertTrue(retried.should_enqueue)
        self.assertFalse(services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id))

    def test_worker_that_loses_its_attempt_cannot_apply_results(self):
        uploaded = self.upload()
        def stale_worker(*args, **kwargs):
            BankStatement.objects.filter(pk=uploaded.statement_id).update(attempt_id=uuid.uuid4(), status="pending")
            return self.extraction()
        with patch("bank_statement.services.extract_bank_statement", side_effect=stale_worker):
            self.assertFalse(services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id))
        self.assertEqual(BankTransaction.objects.count(), 0)

    def test_broker_failure_leaves_retryable_statement_not_permanently_pending(self):
        with patch("bank_statement.tasks.process_bank_statement_task.delay", side_effect=RuntimeError("broker unavailable")):
            with self.assertRaises(services.StatementDispatchError):
                with self.captureOnCommitCallbacks(execute=True):
                    services.prepare_bank_statement_upload(str(self.path), "statement.pdf", "manual_upload", {})
        statement = BankStatement.objects.get()
        self.assertEqual(statement.status, "failed")
        retry = self.upload()
        self.assertEqual(retry.statement_id, str(statement.pk))
        self.assertTrue(retry.should_enqueue)

    def test_invalid_response_fails_cleanly_and_retains_the_source_for_retry(self):
        uploaded = self.upload(source="telegram")
        with patch("bank_statement.services.extract_bank_statement", side_effect=InvalidResponseError("Response did not match the schema.")):
            self.assertFalse(services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id))
        statement = BankStatement.objects.get()
        self.assertEqual(statement.status, "failed")
        self.assertEqual(statement.error_code, "invalid_response")
        self.assertEqual(statement.transactions.count(), 0)
        self.assertTrue(services.statement_source_path(statement).is_file())

    def test_wrong_account_currency_blocks_approval(self):
        statement = self.processed()
        self.account.currency = "USD"
        self.account.save()
        result = self.approve(statement)
        self.assertIn("account_mismatch", {item.code for item in result.issues})
        self.assertEqual(BankStatement.objects.get(pk=statement.pk).status, "needs_review")

    def test_unchanged_approval_preserves_missing_model_evidence_blockers(self):
        uploaded = self.upload()
        extracted = self.extraction()
        row = replace(extracted.statement.transactions[0], source=None, amount=replace(extracted.statement.transactions[0].amount, evidence=None))
        extracted = replace(extracted, statement=replace(extracted.statement, transactions=(row, extracted.statement.transactions[1])))
        with patch("bank_statement.services.extract_bank_statement", return_value=extracted):
            services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id)
        statement = BankStatement.objects.get(pk=uploaded.statement_id)
        result = self.approve(statement)
        self.assertIn("missing_evidence", {item.code for item in result.issues})
        statement.refresh_from_db()
        self.assertEqual(statement.status, "needs_review")
        self.assertEqual(statement.corrected_payload["transactions"][0]["amount"]["origin"], "model")

    def test_explicit_manual_source_confirmation_requires_a_reason(self):
        statement = self.processed()
        payload = deepcopy(statement.extraction_payload)
        payload["transactions"][0]["verify_source"] = True
        with self.assertRaises(services.InvalidCorrectionError):
            self.approve(statement, payload=payload)
        self.assertFalse(self.approve(statement, payload=payload, reason="Checked this row against the original PDF.").has_blocking_issues)

    def running_balance_mismatch(self):
        uploaded = self.upload()
        extracted = self.extraction()
        text = extracted.source.pages[0].text + "\nSALDO MOVIMIENTO 11500.00"
        row = replace(extracted.statement.transactions[0], running_balance=ExtractedValue(Decimal("11500.00"), Evidence(1, 8, 8, "SALDO MOVIMIENTO 11500.00")))
        extracted = replace(extracted, source=SourceDocument((SourcePage(1, text),)), statement=replace(extracted.statement, transaction_order="ascending", transactions=(row, extracted.statement.transactions[1])))
        with patch("bank_statement.services.extract_bank_statement", return_value=extracted):
            services.process_bank_statement(uploaded.statement_id, uploaded.attempt_id)
        statement = BankStatement.objects.get(pk=uploaded.statement_id)
        self.assertIn("running_balance_mismatch", {item["code"] for item in statement.validation_result["issues"]})
        return statement

    def test_grounded_running_balance_cannot_be_erased_without_invalidation(self):
        statement = self.running_balance_mismatch()
        payload = deepcopy(statement.extraction_payload)
        payload["transactions"][0]["running_balance"]["value"] = None
        with self.assertRaises(services.InvalidCorrectionError):
            self.approve(statement, payload=payload)
        result = self.approve(statement, payload=payload, reason="This printed figure uses a different balance basis.")
        self.assertFalse(result.has_blocking_issues, result.issues)
        statement.refresh_from_db()
        self.assertTrue(any("running_balance" in key for key in statement.invalidated_operands))

    def test_established_running_balance_order_cannot_be_disabled_without_reason(self):
        statement = self.running_balance_mismatch()
        payload = deepcopy(statement.extraction_payload)
        payload["transaction_order"] = "unknown"
        with self.assertRaises(services.InvalidCorrectionError):
            self.approve(statement, payload=payload)
        result = self.approve(statement, payload=payload, reason="The printed posting order is ambiguous.")
        self.assertFalse(result.has_blocking_issues, result.issues)
        statement.refresh_from_db()
        self.assertIn("transaction_order", statement.invalidated_operands)
        self.assertTrue(statement.invalidated_operands["transaction_order"]["prior_findings"])

    def test_source_path_must_stay_inside_managed_statement_storage(self):
        statement = self.processed()
        statement.source_key = "../outside.pdf"
        with self.assertRaises(ValueError):
            services.statement_source_path(statement)

    def test_overlapping_statements_are_flagged_and_never_merge_transaction_rows(self):
        first = self.processed()
        self.approve(first)
        other_path = Path(self.folder.name) / "different-copy.pdf"
        write_pdf(other_path, [CARD_TEXT + "\nREISSUED COPY"])
        upload = self.upload(path=other_path)
        with patch("bank_statement.services.extract_bank_statement", return_value=self.extraction()):
            services.process_bank_statement(upload.statement_id, upload.attempt_id)
        second = BankStatement.objects.get(pk=upload.statement_id)
        result = self.approve(second)
        self.assertIn("overlapping_statement", {item.code for item in result.issues})
        self.assertEqual(BankTransaction.objects.count(), 4)
