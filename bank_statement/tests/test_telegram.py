import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from bank_statement.dataclasses import StatementUploadResult
from bank_statement.models import BankStatement, BankTransaction
from bank_statement.notifications import notify_bank_statement
from bank_statement.services import StatementDispatchError


class TelegramStatementUploadTests(SimpleTestCase):
    def setUp(self):
        self.pdf = b"%PDF-1.4\nstatement fixture"
        self.download = SimpleNamespace(download_to_memory=AsyncMock(side_effect=lambda out: out.write(self.pdf)))
        self.context = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=self.download)))
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42), effective_chat=SimpleNamespace(id=123),
            message=SimpleNamespace(document=SimpleNamespace(file_id="pdf-file", file_name="statement.pdf", mime_type="application/pdf", file_size=len(self.pdf)),
                                    reply_text=AsyncMock(), chat_id=123),
        )
        auth = patch("telegram_bot.process_message.authenticate_user", new_callable=AsyncMock, return_value=True)
        self.auth = auth.start()
        self.addCleanup(auth.stop)
        ingest = patch("telegram_bot.process_message.statement_services.prepare_bank_statement_upload")
        self.ingest = ingest.start()
        self.addCleanup(ingest.stop)
        self.ingest.return_value = StatementUploadResult("00000000-0000-0000-0000-000000000001", "pending", "created", True, "00000000-0000-0000-0000-000000000002")

    def run_handler(self):
        from telegram_bot.process_message import process_bank_statement
        asyncio.run(process_bank_statement(self.update, self.context))

    def last_message(self):
        return self.update.message.reply_text.await_args_list[-1].args[0]

    def test_authenticated_pdf_upload_preserves_bytes_and_cleans_temporary_file(self):
        captured = {}
        result = self.ingest.return_value
        def ingest(path, filename, source, metadata):
            captured.update(path=path, content=Path(path).read_bytes(), filename=filename, source=source, metadata=metadata)
            return result
        self.ingest.side_effect = ingest
        self.run_handler()
        self.assertEqual(captured["content"], self.pdf)
        self.assertEqual(captured["source"], "telegram")
        self.assertEqual(captured["metadata"], {"chat_id": 123, "uploader_id": 42})
        self.assertFalse(Path(captured["path"]).exists())
        self.assertIn(result.statement_id, self.last_message())
        self.assertIn("queued", self.last_message().lower())

    def test_unauthorized_user_cannot_download_or_ingest_a_pdf(self):
        self.auth.return_value = False
        self.run_handler()
        self.assertEqual(self.context.bot.get_file.await_count, 0)
        self.assertEqual(self.ingest.call_count, 0)

    def test_duplicate_upload_reports_existing_statement_status(self):
        self.ingest.return_value = StatementUploadResult("00000000-0000-0000-0000-000000000001", "needs_review", "skip_needs_review", False, "00000000-0000-0000-0000-000000000002")
        self.run_handler()
        self.assertIn("already", self.last_message().lower())
        self.assertIn("needs review", self.last_message().lower())

    def test_dispatch_failure_is_reported_and_the_temporary_file_is_removed(self):
        captured = {}
        def fail(path, *args):
            captured["path"] = path
            raise StatementDispatchError("Could not queue statement processing. Reupload to retry.")
        self.ingest.side_effect = fail
        self.run_handler()
        self.assertIn("Could not queue", self.last_message())
        self.assertFalse(Path(captured["path"]).exists())

    @override_settings(BANK_STATEMENT_MAX_FILE_BYTES=10)
    def test_oversized_file_is_rejected_before_downloading(self):
        self.run_handler()
        self.assertEqual(self.context.bot.get_file.await_count, 0)
        self.assertIn("limit", self.last_message().lower())

    @override_settings(APPLICATION_BASE_URL="https://finance.example.test")
    def test_acknowledgement_links_to_the_staff_review_page(self):
        self.run_handler()
        self.assertIn("https://finance.example.test/bank-statements/00000000-0000-0000-0000-000000000001/", self.last_message())


class BankStatementNotificationTests(TestCase):
    def statement(self, **kwargs):
        return BankStatement.objects.create(
            file_hash="a" * 64, source_key="uploads/bank_statements/fixture.pdf", original_filename="fixture.pdf",
            source_type=kwargs.pop("source_type", "telegram"), source_metadata={"chat_id": 123},
            status=kwargs.pop("status", "needs_review"), bank_name="BANCO EJEMPLO", **kwargs,
        )

    @override_settings(APPLICATION_BASE_URL="https://finance.example.test")
    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"})
    @patch("telegram_bot.notifications.Bot")
    def test_saved_result_notifies_with_transaction_count_and_review_link(self, bot):
        bot.return_value.send_message = AsyncMock()
        statement = self.statement(validation_result={"issues": [{"severity": "warning", "code": "balance_not_verified"}]})
        BankTransaction.objects.create(statement=statement, position=0, description="CHARGE")
        self.assertTrue(notify_bank_statement(str(statement.pk)))
        text = bot.return_value.send_message.await_args.kwargs["text"]
        self.assertIn("needs review", text.lower())
        self.assertIn("Transactions: 1", text)
        self.assertIn(f"https://finance.example.test/bank-statements/{statement.pk}/", text)
        statement.refresh_from_db()
        self.assertEqual(statement.status, "needs_review")

    @patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"})
    @patch("telegram_bot.notifications.Bot")
    def test_invalid_response_format_produces_a_specific_alert(self, bot):
        bot.return_value.send_message = AsyncMock()
        statement = self.statement(status="failed", error_code="invalid_response", error_message="Response does not match the statement schema.")
        self.assertTrue(notify_bank_statement(str(statement.pk)))
        self.assertIn("invalid response format", bot.return_value.send_message.await_args.kwargs["text"].lower())

    @patch("telegram_bot.notifications.send_bank_statement_processed_notification", side_effect=AssertionError("browser uploads must not notify Telegram"))
    def test_browser_upload_skips_external_delivery(self, send):
        statement = self.statement(source_type="manual_upload")
        self.assertFalse(notify_bank_statement(str(statement.pk)))
        self.assertEqual(BankStatement.objects.get(pk=statement.pk).status, "needs_review")

    @patch("telegram_bot.notifications.send_bank_statement_processed_notification", side_effect=RuntimeError("delivery failed"))
    @patch("bank_statement.services.extract_bank_statement", side_effect=AssertionError("notification must not re-extract"))
    def test_notification_failure_never_changes_or_reextracts_saved_data(self, extractor, send):
        statement = self.statement(raw_extraction={"original": "preserved"})
        with self.assertRaises(RuntimeError):
            notify_bank_statement(str(statement.pk))
        statement.refresh_from_db()
        self.assertEqual(statement.status, "needs_review")
        self.assertEqual(statement.raw_extraction, {"original": "preserved"})
