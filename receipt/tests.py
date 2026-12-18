import asyncio
import hashlib
import os
import tempfile
from io import StringIO
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.test import TestCase
from django.utils import timezone

from receipt import services as receipt_services
from receipt.dataclasses import ReceiptData, ReceiptItem as ReceiptItemData
from receipt.models import Receipt, ReceiptExtractionReview, ReceiptItem


class ReceiptFileHashTests(TestCase):
    def test_compute_file_sha256_hashes_file_bytes(self):
        content = b"same receipt bytes"
        with tempfile.NamedTemporaryFile(delete=False) as temp_file:
            temp_file.write(content)
            temp_file_path = temp_file.name
        self.addCleanup(lambda: os.path.exists(temp_file_path) and os.unlink(temp_file_path))

        digest = receipt_services.compute_file_sha256(temp_file_path)

        self.assertEqual(digest, hashlib.sha256(content).hexdigest())

    def test_same_user_and_hash_reuses_receipt(self):
        receipt_data = ReceiptData(user_id="user-a", image_url="media/uploads/a.jpg", status="pending")

        created = receipt_services.create_receipt_with_file_hash(receipt_data, "a" * 64)
        reused = receipt_services.create_receipt_with_file_hash(receipt_data, "a" * 64)

        self.assertTrue(created.created)
        self.assertFalse(reused.created)
        self.assertEqual(created.receipt_id, reused.receipt_id)
        self.assertEqual(Receipt.objects.count(), 1)

    def test_different_users_can_use_same_hash(self):
        first = receipt_services.create_receipt_with_file_hash(
            ReceiptData(user_id="user-a", image_url="media/uploads/a.jpg", status="pending"),
            "b" * 64,
        )
        second = receipt_services.create_receipt_with_file_hash(
            ReceiptData(user_id="user-b", image_url="media/uploads/b.jpg", status="pending"),
            "b" * 64,
        )

        self.assertTrue(first.created)
        self.assertTrue(second.created)
        self.assertNotEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(Receipt.objects.count(), 2)

    def test_lookup_returns_receipt_status_and_image_url(self):
        created = receipt_services.create_receipt_with_file_hash(
            ReceiptData(
                user_id="user-a",
                image_url="media/uploads/a.jpg",
                status="completed",
                total_amount=Decimal("10.00"),
            ),
            "c" * 64,
        )

        result = receipt_services.get_receipt_by_user_and_file_hash("user-a", "c" * 64)

        self.assertIsNotNone(result)
        self.assertEqual(result.receipt_id, created.receipt_id)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.image_url, "media/uploads/a.jpg")
        self.assertFalse(result.created)

    def test_inactive_receipt_with_same_hash_does_not_block_new_active_receipt(self):
        receipt_services.create_receipt_with_file_hash(
            ReceiptData(user_id="user-a", image_url="media/uploads/old.jpg", status="completed"),
            "d" * 64,
        )
        Receipt.objects.update(is_active=False)

        created = receipt_services.create_receipt_with_file_hash(
            ReceiptData(user_id="user-a", image_url="media/uploads/new.jpg", status="pending"),
            "d" * 64,
        )

        self.assertTrue(created.created)
        self.assertEqual(Receipt.objects.filter(user_id="user-a", file_hash="d" * 64).count(), 2)
        self.assertEqual(Receipt.objects.filter(is_active=True).count(), 1)

    def test_file_hash_lookup_ignores_inactive_receipts(self):
        receipt_services.create_receipt_with_file_hash(
            ReceiptData(user_id="user-a", image_url="media/uploads/old.jpg", status="completed"),
            "e" * 64,
        )
        Receipt.objects.update(is_active=False)

        result = receipt_services.get_receipt_by_user_and_file_hash("user-a", "e" * 64)

        self.assertIsNone(result)


class ReceiptReviewStatusTests(TestCase):
    def test_needs_review_is_valid_receipt_status(self):
        self.assertIn(
            ("needs_review", "Needs review"),
            list(Receipt._meta.get_field("status").choices),
        )
        receipt = Receipt.objects.create(
            user_id="review-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("10.00"),
            image_url="receipt.jpg",
            status="needs_review",
        )

        self.assertEqual(receipt.status, "needs_review")

    def test_review_queue_has_status_updated_at_index(self):
        indexes = [tuple(index.fields) for index in ReceiptExtractionReview._meta.indexes]

        self.assertIn(("status", "-updated_at"), indexes)

    def test_active_file_hash_constraint_is_scoped_to_active_receipts(self):
        constraints = {constraint.name: constraint for constraint in Receipt._meta.constraints}

        self.assertIn("unique_active_receipt_file_hash_per_user", constraints)


class ReceiptQuantityStorageTests(TestCase):
    def test_format_quantity_hides_decimal_padding_but_keeps_fractional_values(self):
        from receipt.formatting import format_quantity

        self.assertEqual(format_quantity(Decimal("1.000")), "1")
        self.assertEqual(format_quantity(Decimal("2.000")), "2")
        self.assertEqual(format_quantity(Decimal("0.545")), "0.545")
        self.assertEqual(format_quantity(Decimal("2.050")), "2.05")

    def test_receipt_item_quantity_stores_decimal_cant_values(self):
        receipt = Receipt.objects.create(
            user_id="quantity-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("21.69"),
            image_url="receipt.jpg",
            status="completed",
        )

        item = ReceiptItem.objects.create(
            receipt=receipt,
            name="AGUACATE KG",
            unit_price=Decimal("39.80"),
            line_total=Decimal("21.69"),
            quantity=Decimal("0.545"),
            category="produce",
        )

        item.refresh_from_db()
        self.assertEqual(item.quantity, Decimal("0.545"))


class ReceiptDuplicateActionTests(TestCase):
    def test_completed_duplicate_skips_processing(self):
        from receipt.services import get_receipt_duplicate_action

        self.assertEqual(get_receipt_duplicate_action("completed"), "skip_completed")

    def test_pending_or_processing_duplicate_skips_new_task(self):
        from receipt.services import get_receipt_duplicate_action

        self.assertEqual(get_receipt_duplicate_action("pending"), "skip_in_progress")
        self.assertEqual(get_receipt_duplicate_action("processing"), "skip_in_progress")

    def test_failed_duplicate_retries_same_receipt(self):
        from receipt.services import get_receipt_duplicate_action

        self.assertEqual(get_receipt_duplicate_action("failed"), "retry")

    def test_needs_review_duplicate_skips_new_task(self):
        from receipt.services import get_receipt_duplicate_action

        self.assertEqual(get_receipt_duplicate_action("needs_review"), "skip_needs_review")

    def test_needs_review_duplicate_reply_mentions_manual_review(self):
        from telegram_bot.process_message import reply_for_existing_receipt

        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(message=message)

        asyncio.run(reply_for_existing_receipt(update, "receipt-id", "needs_review", "skip_needs_review"))

        message.reply_text.assert_awaited_once()
        self.assertIn(
            "waiting for manual review",
            message.reply_text.call_args.args[0],
        )


class TelegramReceiptUploadDelegationTests(TestCase):
    @patch("telegram_bot.process_message.process_file_task.delay")
    @patch("telegram_bot.process_message.receipt_services.prepare_receipt_upload")
    @patch("telegram_bot.process_message.authenticate_user", new_callable=AsyncMock)
    def test_photo_upload_delegates_to_shared_receipt_service_with_telegram_source(
        self,
        authenticate_user,
        prepare_receipt_upload,
        delay,
    ):
        from receipt.dataclasses import ReceiptUploadResult
        from telegram_bot.process_message import process_receipt_upload

        authenticate_user.return_value = True
        prepare_receipt_upload.return_value = ReceiptUploadResult(
            receipt_id="00000000-0000-0000-0000-000000000002",
            user_id="telegram-user",
            image_url="media/uploads/telegram.jpg",
            status="pending",
            action="created",
            file_hash="b" * 64,
            file_type="image",
            should_enqueue=True,
        )
        document_file = SimpleNamespace(
            download_to_memory=AsyncMock(side_effect=lambda out: out.write(b"telegram receipt bytes"))
        )
        context = SimpleNamespace(
            bot=SimpleNamespace(
                get_file=AsyncMock(return_value=document_file),
            )
        )
        update = SimpleNamespace(
            message=SimpleNamespace(
                photo=[SimpleNamespace(file_id="photo-file-id")],
                document=None,
                reply_text=AsyncMock(),
                from_user=SimpleNamespace(username="telegram-user", first_name="Roberto", id=42),
                chat_id=123,
            ),
            effective_chat=SimpleNamespace(id=123),
        )

        asyncio.run(process_receipt_upload(update, context))

        request = prepare_receipt_upload.call_args.args[0]
        self.assertEqual(request.user_id, "telegram-user")
        self.assertEqual(request.original_filename, "photo-file-id.jpg")
        self.assertEqual(request.file_type, "image")
        self.assertEqual(request.source_type, "telegram")
        self.assertEqual(request.source_metadata, {"chat_id": 123})
        delay.assert_called_once_with(
            receipt_id="00000000-0000-0000-0000-000000000002",
            file_path="media/uploads/telegram.jpg",
            file_type="image",
        )


class ReceiptUploadPreparationTests(TestCase):
    class DummyUploadService:
        def __init__(self):
            self.uploads = []

        def upload_file(self, file_path, object_name):
            self.uploads.append((file_path, object_name))
            return f"media/uploads/{object_name}"

    def write_upload_file(self, content=b"receipt bytes", suffix=".jpg"):
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
        temp_file.write(content)
        temp_file.close()
        self.addCleanup(lambda: os.path.exists(temp_file.name) and os.unlink(temp_file.name))
        return temp_file.name

    def upload_request(
        self,
        *,
        user_id="manual-user",
        content=b"receipt bytes",
        filename="receipt.jpg",
        file_type="image",
        source_type="manual_upload",
        source_metadata=None,
    ):
        from receipt.dataclasses import ReceiptUploadRequest

        return ReceiptUploadRequest(
            user_id=user_id,
            source_file_path=self.write_upload_file(content=content, suffix=Path(filename).suffix),
            original_filename=filename,
            file_type=file_type,
            source_type=source_type,
            source_metadata={} if source_metadata is None else source_metadata,
        )

    def test_new_image_upload_creates_pending_receipt_and_should_enqueue(self):
        request = self.upload_request(filename="receipt.jpg", file_type="image")
        upload_service = self.DummyUploadService()

        result = receipt_services.prepare_receipt_upload(request, upload_service=upload_service)

        receipt = Receipt.objects.get(receipt_id=result.receipt_id)
        self.assertEqual(result.action, "created")
        self.assertEqual(result.status, "pending")
        self.assertEqual(result.file_type, "image")
        self.assertTrue(result.should_enqueue)
        self.assertEqual(receipt.status, "pending")
        self.assertEqual(receipt.source_type, "manual_upload")
        self.assertEqual(receipt.source_metadata, {})
        self.assertEqual(receipt.file_hash, result.file_hash)
        self.assertTrue(result.image_url.startswith("media/uploads/"))
        self.assertEqual(len(upload_service.uploads), 1)
        self.assertEqual(Path(upload_service.uploads[0][1]).suffix, ".jpg")

    def test_new_pdf_upload_preserves_pdf_file_type_for_processing(self):
        request = self.upload_request(content=b"%PDF-1.4", filename="statement.pdf", file_type="pdf")
        upload_service = self.DummyUploadService()

        result = receipt_services.prepare_receipt_upload(request, upload_service=upload_service)

        self.assertEqual(result.action, "created")
        self.assertEqual(result.file_type, "pdf")
        self.assertTrue(result.should_enqueue)
        self.assertEqual(Path(upload_service.uploads[0][1]).suffix, ".pdf")

    def test_completed_duplicate_skips_upload_and_enqueue(self):
        first = receipt_services.prepare_receipt_upload(
            self.upload_request(content=b"same bytes"),
            upload_service=self.DummyUploadService(),
        )
        receipt_services.update_receipt(first.receipt_id, status="completed")
        duplicate_service = self.DummyUploadService()

        result = receipt_services.prepare_receipt_upload(
            self.upload_request(content=b"same bytes"),
            upload_service=duplicate_service,
        )

        self.assertEqual(result.receipt_id, first.receipt_id)
        self.assertEqual(result.action, "skip_completed")
        self.assertEqual(result.status, "completed")
        self.assertFalse(result.should_enqueue)
        self.assertEqual(duplicate_service.uploads, [])

    def test_in_progress_duplicates_skip_enqueue(self):
        for status in ("pending", "processing", "needs_review"):
            with self.subTest(status=status):
                request = self.upload_request(user_id=f"user-{status}", content=f"bytes-{status}".encode())
                first = receipt_services.prepare_receipt_upload(request, upload_service=self.DummyUploadService())
                receipt_services.update_receipt(first.receipt_id, status=status)
                duplicate_service = self.DummyUploadService()

                result = receipt_services.prepare_receipt_upload(
                    self.upload_request(user_id=f"user-{status}", content=f"bytes-{status}".encode()),
                    upload_service=duplicate_service,
                )

                self.assertEqual(result.receipt_id, first.receipt_id)
                self.assertIn(result.action, {"skip_in_progress", "skip_needs_review"})
                self.assertEqual(result.status, status)
                self.assertFalse(result.should_enqueue)
                self.assertEqual(duplicate_service.uploads, [])

    def test_failed_duplicate_retries_existing_receipt(self):
        first = receipt_services.prepare_receipt_upload(
            self.upload_request(content=b"retry bytes"),
            upload_service=self.DummyUploadService(),
        )
        original_image_url = first.image_url
        receipt_services.update_receipt(first.receipt_id, status="failed")
        retry_service = self.DummyUploadService()

        result = receipt_services.prepare_receipt_upload(
            self.upload_request(content=b"retry bytes", filename="retry.png"),
            upload_service=retry_service,
        )

        receipt = Receipt.objects.get(receipt_id=first.receipt_id)
        self.assertEqual(result.receipt_id, first.receipt_id)
        self.assertEqual(result.action, "retry")
        self.assertEqual(result.status, "pending")
        self.assertTrue(result.should_enqueue)
        self.assertEqual(receipt.status, "pending")
        self.assertEqual(receipt.source_type, "manual_upload")
        self.assertEqual(receipt.source_metadata, {})
        self.assertNotEqual(receipt.image_url, original_image_url)
        self.assertEqual(len(retry_service.uploads), 1)
        self.assertEqual(Path(retry_service.uploads[0][1]).suffix, ".png")


class ReceiptNotificationTaskTests(TestCase):
    def create_receipt(self, *, status="completed", source_type="telegram", source_metadata=None):
        receipt = Receipt.objects.create(
            user_id="notify-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("1249.00"),
            image_url="media/uploads/notify.jpg",
            status=status,
            source_type=source_type,
            source_metadata={"chat_id": 123} if source_metadata is None else source_metadata,
        )
        ReceiptItem.objects.create(
            receipt=receipt,
            name="AMZN MX MARKETPLACE",
            unit_price=Decimal("1249.00"),
            line_total=Decimal("1249.00"),
            quantity=1,
            category="electronics",
        )
        return receipt

    @patch("telegram_bot.notifications.asyncio.run")
    @patch("telegram_bot.notifications.Bot")
    @patch("telegram_bot.notifications.os.getenv", return_value="bot-token")
    def test_telegram_completed_notification_sends_summary(self, getenv, bot_class, run_async):
        from receipt.tasks import notify_receipt_processed_task

        receipt = self.create_receipt(status="completed")
        bot_class.return_value.send_message.return_value = "send-message"

        result = notify_receipt_processed_task.run(str(receipt.receipt_id))

        self.assertTrue(result)
        bot_class.assert_called_once_with(token="bot-token")
        message_kwargs = bot_class.return_value.send_message.call_args.kwargs
        self.assertEqual(message_kwargs["chat_id"], 123)
        self.assertIn("processed successfully", message_kwargs["text"])
        self.assertIn("Total: $1,249.00", message_kwargs["text"])
        self.assertIn("- AMZN MX MARKETPLACE (x1): $1,249.00", message_kwargs["text"])
        run_async.assert_called_once()

    @patch("telegram_bot.notifications.asyncio.run")
    @patch("telegram_bot.notifications.Bot")
    @patch("telegram_bot.notifications.os.getenv", return_value="bot-token")
    def test_telegram_needs_review_notification_sends_issue_count(self, getenv, bot_class, run_async):
        from receipt.tasks import notify_receipt_processed_task

        receipt = self.create_receipt(status="needs_review")
        ReceiptExtractionReview.objects.create(
            receipt=receipt,
            status="needs_review",
            overall_confidence=0.5,
            issues=[{"code": "low_confidence"}],
            raw_extraction={},
        )
        bot_class.return_value.send_message.return_value = "send-message"

        result = notify_receipt_processed_task.run(str(receipt.receipt_id))

        self.assertTrue(result)
        message_text = bot_class.return_value.send_message.call_args.kwargs["text"]
        self.assertIn("needs manual review", message_text)
        self.assertIn("Issues: 1", message_text)
        run_async.assert_called_once()

    @patch("telegram_bot.notifications.asyncio.run")
    @patch("telegram_bot.notifications.Bot")
    @patch("telegram_bot.notifications.os.getenv", return_value="bot-token")
    def test_telegram_failed_notification_sends_failure_message(self, getenv, bot_class, run_async):
        from receipt.tasks import notify_receipt_processed_task

        receipt = self.create_receipt(status="failed")
        bot_class.return_value.send_message.return_value = "send-message"

        result = notify_receipt_processed_task.run(str(receipt.receipt_id))

        self.assertTrue(result)
        message_kwargs = bot_class.return_value.send_message.call_args.kwargs
        self.assertEqual(message_kwargs["chat_id"], 123)
        self.assertIn("Failed to process receipt", message_kwargs["text"])
        run_async.assert_called_once()

    @patch("telegram_bot.notifications.Bot")
    def test_manual_upload_notification_skips_external_delivery(self, bot_class):
        from receipt.tasks import notify_receipt_processed_task

        receipt = self.create_receipt(status="completed", source_type="manual_upload", source_metadata={})

        result = notify_receipt_processed_task.run(str(receipt.receipt_id))

        self.assertFalse(result)
        bot_class.assert_not_called()


class ReceiptExtractionValidationTests(TestCase):
    def valid_payload(self):
        return {
            "store_name": {
                "value": "amazon",
                "source_text": "AMZN MX MARKETPLACE",
                "confidence": 0.92,
            },
            "total": {
                "value": "1249.00",
                "source_text": "TOTAL 1,249.00",
                "confidence": 0.94,
            },
            "items": [
                {
                    "name": {
                        "value": "AMZN MX MARKETPLACE",
                        "source_text": "AMZN MX MARKETPLACE 1,249.00",
                        "confidence": 0.91,
                    },
                    "unit_price": {
                        "value": "1249.00",
                        "source_text": "AMZN MX MARKETPLACE 1,249.00",
                        "confidence": 0.93,
                    },
                    "line_total": {
                        "value": "1249.00",
                        "source_text": "AMZN MX MARKETPLACE 1,249.00",
                        "confidence": 0.93,
                    },
                    "quantity": {
                        "value": 1,
                        "source_text": "AMZN MX MARKETPLACE 1,249.00",
                        "confidence": 0.95,
                    },
                    "category": {
                        "value": "electronics",
                        "source_text": "AMZN MX MARKETPLACE",
                        "confidence": 0.90,
                    },
                }
            ],
        }

    def test_valid_payload_does_not_require_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        result = validate_receipt_extraction(self.valid_payload())

        self.assertFalse(result.requires_review)
        self.assertEqual(result.issues, [])

    def test_low_confidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["line_total"]["confidence"] = 0.62

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "low_confidence")
        self.assertEqual(result.issues[0]["path"], "items[0].line_total")

    def test_missing_required_confidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        del payload["total"]["confidence"]

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_confidence")
        self.assertEqual(result.issues[0]["path"], "total")

    def test_absent_optional_amount_confidence_does_not_require_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["subtotal"] = {"value": "", "source_text": ""}
        payload["discount"] = {"value": None, "source_text": ""}

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)

    def test_source_amount_mismatch_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["line_total"]["value"] = "12490.00"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "source_amount_mismatch")
        self.assertEqual(result.issues[0]["path"], "items[0].line_total")

    def test_blank_total_source_evidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["source_text"] = ""

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_source_evidence")
        self.assertEqual(result.issues[0]["path"], "total")

    def test_non_amount_item_line_total_source_evidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["line_total"]["source_text"] = "AMZN MX MARKETPLACE"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_source_evidence")
        self.assertEqual(result.issues[0]["path"], "items[0].line_total")

    def test_single_quantity_unit_price_can_use_line_total_source_evidence(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["unit_price"] = None

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.issues, [])

    def test_single_quantity_conflicting_unit_price_without_evidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["unit_price"]["value"] = "999.00"
        payload["items"][0]["unit_price"]["source_text"] = "AMZN MX MARKETPLACE"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_source_evidence")
        self.assertEqual(result.issues[0]["path"], "items[0].unit_price")

    def test_multi_quantity_missing_unit_price_source_evidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["quantity"]["value"] = "2"
        payload["items"][0]["quantity"]["source_text"] = "CANT 2"
        payload["items"][0]["line_total"]["value"] = "2498.00"
        payload["items"][0]["line_total"]["source_text"] = "TOTAL 2498.00"
        payload["items"][0]["unit_price"] = None
        payload["total"]["value"] = "2498.00"
        payload["total"]["source_text"] = "TOTAL 2498.00"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_source_evidence")
        self.assertEqual(result.issues[0]["path"], "items[0].unit_price")

    def test_multi_quantity_line_total_as_unit_price_source_evidence_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["quantity"]["value"] = "2"
        payload["items"][0]["quantity"]["source_text"] = "CANT 2"
        payload["items"][0]["line_total"]["value"] = "2498.00"
        payload["items"][0]["line_total"]["source_text"] = "TOTAL 2498.00"
        payload["items"][0]["unit_price"]["value"] = "2498.00"
        payload["items"][0]["unit_price"]["source_text"] = "TOTAL 2498.00"
        payload["total"]["value"] = "2498.00"
        payload["total"]["source_text"] = "TOTAL 2498.00"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_source_evidence")
        self.assertEqual(result.issues[0]["path"], "items[0].unit_price")

    def test_human_reviewed_amount_can_skip_source_evidence(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["source_text"] = ""
        payload["total"]["reviewed"] = True
        payload["items"][0]["line_total"]["source_text"] = ""
        payload["items"][0]["line_total"]["reviewed"] = True

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)

    def test_zero_total_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "0.00"
        payload["total"]["source_text"] = "TOTAL 0.00"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "invalid_amount")
        self.assertEqual(result.issues[0]["path"], "total")

    def test_zero_item_line_total_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["line_total"]["value"] = "0.00"
        payload["items"][0]["line_total"]["source_text"] = "ITEM 0.00"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "invalid_amount")
        self.assertEqual(result.issues[0]["path"], "items[0].line_total")

    def test_item_sum_mismatch_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "1300.00"
        payload["total"]["source_text"] = "TOTAL 1300.00"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "item_sum_mismatch")
        self.assertEqual(result.issues[0]["path"], "total")

    def test_discount_adjusts_item_sum_mismatch_comparison(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "200.00"
        payload["total"]["source_text"] = "TOTAL 200.00"
        payload["discount"] = {
            "value": "10.00",
            "source_text": "DISCOUNT 10.00",
            "confidence": 0.93,
        }
        payload["items"][0]["unit_price"]["value"] = "210.00"
        payload["items"][0]["unit_price"]["source_text"] = "ITEM 210.00"
        payload["items"][0]["line_total"]["value"] = "210.00"
        payload["items"][0]["line_total"]["source_text"] = "ITEM 210.00"

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.issues, [])

    def test_discount_does_not_create_mismatch_when_item_sum_already_matches_total(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "808.30"
        payload["total"]["source_text"] = "TOTAL M.N. $ 808.30"
        payload["discount"] = {
            "value": "37.37",
            "source_text": "DISCOUNT 37.37",
            "confidence": 0.93,
        }
        payload["items"][0]["unit_price"]["value"] = "808.29"
        payload["items"][0]["unit_price"]["source_text"] = "ITEM 808.29"
        payload["items"][0]["line_total"]["value"] = "808.29"
        payload["items"][0]["line_total"]["source_text"] = "ITEM 808.29"

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.issues, [])

    def test_item_sum_mismatch_with_discount_includes_adjusted_compared_values(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "200.00"
        payload["total"]["source_text"] = "TOTAL 200.00"
        payload["discount"] = {
            "value": "10.00",
            "source_text": "DISCOUNT 10.00",
            "confidence": 0.93,
        }
        payload["items"][0]["unit_price"]["value"] = "220.00"
        payload["items"][0]["unit_price"]["source_text"] = "ITEM 220.00"
        payload["items"][0]["line_total"]["value"] = "220.00"
        payload["items"][0]["line_total"]["source_text"] = "ITEM 220.00"

        result = validate_receipt_extraction(payload)

        issue = result.issues[0]
        self.assertEqual(issue["code"], "item_sum_mismatch")
        self.assertEqual(
            issue["details"],
            {
                "receipt_total": "200.00",
                "item_line_total_sum": "220.00",
                "discount": "10.00",
                "adjusted_item_total": "210.00",
                "difference": "10.00",
                "tolerance": "1.00",
            },
        )

    def test_item_sum_mismatch_includes_compared_values(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "1300.00"
        payload["total"]["source_text"] = "TOTAL 1300.00"

        result = validate_receipt_extraction(payload)

        issue = result.issues[0]
        self.assertEqual(issue["code"], "item_sum_mismatch")
        self.assertIn("details", issue)
        self.assertEqual(
            issue["details"],
            {
                "receipt_total": "1300.00",
                "item_line_total_sum": "1249.00",
                "discount": "0.00",
                "adjusted_item_total": "1249.00",
                "difference": "51.00",
                "tolerance": "1.00",
            },
        )

    def test_missing_items_require_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"] = []

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_items")
        self.assertEqual(result.issues[0]["path"], "items")

    def test_fractional_quantity_is_valid(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "150.00"
        payload["total"]["source_text"] = "TOTAL 150.00"
        payload["items"][0]["quantity"]["value"] = "1.5"
        payload["items"][0]["unit_price"]["value"] = "100.00"
        payload["items"][0]["unit_price"]["source_text"] = "PRECIO 100.00"
        payload["items"][0]["line_total"]["value"] = "150.00"
        payload["items"][0]["line_total"]["source_text"] = "TOTAL 150.00"

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)

    def test_item_line_total_matches_quantity_times_unit_price_within_tolerance(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "21.69"
        payload["total"]["source_text"] = "TOTAL 21.69"
        payload["items"][0]["quantity"]["value"] = "0.545"
        payload["items"][0]["quantity"]["source_text"] = "0.545"
        payload["items"][0]["unit_price"]["value"] = "39.80"
        payload["items"][0]["unit_price"]["source_text"] = "PRECIO 39.80"
        payload["items"][0]["line_total"]["value"] = "21.69"
        payload["items"][0]["line_total"]["source_text"] = "TOTAL 21.69"

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.issues, [])

    def test_item_line_total_mismatch_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "32.50"
        payload["total"]["source_text"] = "TOTAL 32.50"
        payload["items"][0]["quantity"]["value"] = "2"
        payload["items"][0]["quantity"]["source_text"] = "CANT 2"
        payload["items"][0]["unit_price"]["value"] = "32.50"
        payload["items"][0]["unit_price"]["source_text"] = "PRECIO NORMAL 32.50"
        payload["items"][0]["line_total"]["value"] = "32.50"
        payload["items"][0]["line_total"]["source_text"] = "TOTAL 32.50"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        mismatch_issues = [
            issue for issue in result.issues if issue["code"] == "item_line_total_mismatch"
        ]
        self.assertEqual(len(mismatch_issues), 1)
        self.assertEqual(mismatch_issues[0]["path"], "items[0].line_total")
        self.assertEqual(
            mismatch_issues[0]["details"],
            {
                "quantity": "2.000",
                "unit_price": "32.50",
                "expected_line_total": "65.00",
                "line_total": "32.50",
                "difference": "32.50",
                "tolerance": "0.05",
            },
        )

    def test_item_line_total_math_check_skipped_when_unit_price_is_none(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["value"] = "410.02"
        payload["total"]["source_text"] = "TOTAL 410.02"
        payload["items"][0]["quantity"]["value"] = "2.969"
        payload["items"][0]["quantity"]["source_text"] = "2.969"
        payload["items"][0]["unit_price"] = None
        payload["items"][0]["line_total"]["value"] = "410.02"
        payload["items"][0]["line_total"]["source_text"] = "410.02"

        result = validate_receipt_extraction(payload)

        mismatch_issues = [
            issue for issue in result.issues if issue["code"] == "item_line_total_mismatch"
        ]
        self.assertEqual(mismatch_issues, [])

    def test_item_line_total_math_check_skipped_for_discount_rows(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"].append(
            {
                "name": {
                    "value": "MASON GLASSIA 1 PZA",
                    "source_text": "-1 597 MASON GLASSIA 1 PZA -32.00",
                    "confidence": 0.95,
                },
                "is_discount": True,
                "unit_price": {
                    "value": "32.00",
                    "source_text": "32.00",
                    "confidence": 0.95,
                },
                "line_total": {
                    "value": "10.00",
                    "source_text": "10.00",
                    "confidence": 0.95,
                },
                "quantity": {
                    "value": 1,
                    "source_text": "1",
                    "confidence": 0.95,
                },
                "category": {
                    "value": "other",
                    "source_text": "MASON GLASSIA 1 PZA",
                    "confidence": 0.95,
                },
            }
        )

        result = validate_receipt_extraction(payload)

        mismatch_issues = [
            issue for issue in result.issues if issue["code"] == "item_line_total_mismatch"
        ]
        self.assertEqual(mismatch_issues, [])

    def test_non_positive_quantity_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["quantity"]["value"] = "0"

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "invalid_quantity")
        self.assertEqual(result.issues[0]["path"], "items[0].quantity")

    def test_missing_required_value_requires_review(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["name"]["value"] = ""

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.issues[0]["code"], "missing_required_value")
        self.assertEqual(result.issues[0]["path"], "items[0].name")

    def test_source_amount_parser_handles_mexican_amount_format(self):
        from receipt.extraction_review import parse_amounts_from_source_text

        amounts = parse_amounts_from_source_text("AMZN MX MARKETPLACE  1,249.00")

        self.assertEqual(amounts, [Decimal("1249.00")])

    def test_source_amount_parser_handles_unseparated_four_digit_amount(self):
        from receipt.extraction_review import parse_amounts_from_source_text

        amounts = parse_amounts_from_source_text("TOTAL 1249.00")

        self.assertEqual(amounts, [Decimal("1249.00")])

    def test_unseparated_source_amount_does_not_create_false_mismatch(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["source_text"] = "TOTAL 1249.00"
        payload["items"][0]["line_total"]["source_text"] = "AMZN MX MARKETPLACE 1249.00"

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)

    def test_confidence_values_are_clamped_to_contract_range(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"]["confidence"] = 1.5

        result = validate_receipt_extraction(payload)

        self.assertEqual(result.overall_confidence, 0.93)

    def test_low_category_confidence_is_non_blocking_warning_when_financials_reconcile(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["category"]["confidence"] = 0.45

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.blocking_issues, [])
        self.assertEqual(result.overall_confidence, 0.93)
        self.assertEqual(len(result.warning_issues), 1)
        warning = result.warning_issues[0]
        self.assertEqual(warning["path"], "items[0].category")
        self.assertEqual(warning["code"], "low_confidence")
        self.assertEqual(warning["severity"], "warning")
        self.assertEqual(warning["details"], {"confidence": 0.45})

    def test_low_item_name_confidence_is_non_blocking_warning_when_financials_reconcile(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["name"]["confidence"] = 0.45

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.blocking_issues, [])
        self.assertEqual(result.overall_confidence, 0.93)
        self.assertEqual(len(result.warning_issues), 1)
        warning = result.warning_issues[0]
        self.assertEqual(warning["path"], "items[0].name")
        self.assertEqual(warning["code"], "low_confidence")
        self.assertEqual(warning["severity"], "warning")
        self.assertEqual(warning["details"], {"confidence": 0.45})

    def test_low_and_missing_store_name_confidence_is_non_blocking_warning(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["store_name"] = None

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.blocking_issues, [])
        self.assertEqual(result.overall_confidence, 0.93)
        self.assertEqual(len(result.warning_issues), 1)
        self.assertEqual(result.warning_issues[0]["path"], "store_name")
        self.assertEqual(result.warning_issues[0]["code"], "missing_confidence")
        self.assertEqual(result.warning_issues[0]["severity"], "warning")

        payload = self.valid_payload()
        payload["store_name"]["confidence"] = 0.40

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.blocking_issues, [])
        self.assertEqual(result.warning_issues[0]["path"], "store_name")
        self.assertEqual(result.warning_issues[0]["code"], "low_confidence")
        self.assertEqual(result.warning_issues[0]["severity"], "warning")

    def test_low_item_quantity_confidence_is_non_blocking_warning_when_math_reconciles(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["quantity"]["confidence"] = 0.50

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.blocking_issues, [])
        self.assertEqual(result.overall_confidence, 0.93)
        self.assertEqual(len(result.warning_issues), 1)
        warning = result.warning_issues[0]
        self.assertEqual(warning["path"], "items[0].quantity")
        self.assertEqual(warning["code"], "low_confidence")
        self.assertEqual(warning["severity"], "warning")
        self.assertEqual(warning["details"], {"confidence": 0.5})

    def test_missing_category_confidence_is_non_blocking_warning(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["items"][0]["category"].pop("confidence")

        result = validate_receipt_extraction(payload)

        self.assertFalse(result.requires_review)
        self.assertEqual(result.blocking_issues, [])
        self.assertEqual(len(result.warning_issues), 1)
        self.assertEqual(result.warning_issues[0]["path"], "items[0].category")
        self.assertEqual(result.warning_issues[0]["code"], "missing_confidence")
        self.assertEqual(result.warning_issues[0]["severity"], "warning")

    def test_missing_total_with_items_derives_total_flags_issue_and_sets_distinct_confidence(self):
        from receipt.extraction_review import DERIVED_TOTAL_CONFIDENCE, validate_receipt_extraction

        for missing_total in (None, {"value": None, "source_text": "", "confidence": 0.0}):
            with self.subTest(missing_total=missing_total):
                payload = self.valid_payload()
                payload["total"] = missing_total
                payload["items"] = [
                    {
                        "name": {"value": "ITEM A", "source_text": "ITEM A 100.00", "confidence": 0.95},
                        "unit_price": {"value": "100.00", "source_text": "100.00", "confidence": 0.95},
                        "line_total": {"value": "100.00", "source_text": "ITEM A 100.00", "confidence": 0.95},
                        "quantity": {"value": "1", "source_text": "1", "confidence": 0.95},
                        "category": {"value": "groceries", "source_text": "ITEM A", "confidence": 0.95},
                    },
                    {
                        "name": {"value": "ITEM B", "source_text": "ITEM B 49.50", "confidence": 0.95},
                        "unit_price": {"value": "49.50", "source_text": "49.50", "confidence": 0.95},
                        "line_total": {"value": "49.50", "source_text": "ITEM B 49.50", "confidence": 0.95},
                        "quantity": {"value": "1", "source_text": "1", "confidence": 0.95},
                        "category": {"value": "groceries", "source_text": "ITEM B", "confidence": 0.95},
                    },
                ]

                result = validate_receipt_extraction(payload)

                self.assertTrue(result.requires_review)
                self.assertEqual(result.overall_confidence, DERIVED_TOTAL_CONFIDENCE)
                self.assertEqual(len(result.issues), 1)
                issue = result.issues[0]
                self.assertEqual(issue["path"], "total")
                self.assertEqual(issue["code"], "total_derived_from_items")
                self.assertEqual(issue["extracted_value"], "149.50")
                self.assertEqual(
                    issue["details"],
                    {
                        "derived_total": "149.50",
                        "item_line_total_sum": "149.50",
                        "item_count": 2,
                    },
                )

    def test_missing_total_with_lower_item_confidence_keeps_lower_confidence(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"] = None
        payload["items"][0]["line_total"]["confidence"] = 0.30

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.overall_confidence, 0.3)
        codes = [issue["code"] for issue in result.issues]
        self.assertIn("total_derived_from_items", codes)
        self.assertIn("low_confidence", codes)

    def test_missing_total_without_valid_items_stays_missing_required_value(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"] = None
        payload["items"] = []

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        self.assertEqual(result.overall_confidence, 0.0)
        codes = [issue["code"] for issue in result.issues]
        self.assertIn("missing_required_value", codes)
        self.assertNotIn("total_derived_from_items", codes)

    def test_reviewed_blank_total_is_not_overwritten_by_item_sum(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = self.valid_payload()
        payload["total"] = {
            "value": "",
            "source_text": "",
            "confidence": 1.0,
            "reviewed": True,
        }

        result = validate_receipt_extraction(payload)

        self.assertTrue(result.requires_review)
        codes = [issue["code"] for issue in result.issues]
        self.assertIn("missing_required_value", codes)
        self.assertNotIn("total_derived_from_items", codes)


class ReceiptExtractionApplicationTests(TestCase):
    def create_pending_receipt(self):
        return Receipt.objects.create(
            user_id="application-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )

    def valid_payload(self):
        return ReceiptExtractionValidationTests().valid_payload()

    def enriched_items(self):
        return [
            ReceiptItemData(
                name="AMZN MX MARKETPLACE",
                unit_price=1249.00,
                line_total=1249.00,
                quantity=1,
                category="electronics",
            )
        ]

    def test_valid_extraction_marks_receipt_completed_without_review(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()

        result = apply_extraction_result(str(receipt.receipt_id), self.valid_payload(), self.enriched_items())

        receipt.refresh_from_db()
        self.assertEqual(result.status, "completed")
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.total_amount, Decimal("1249.00"))
        self.assertEqual(receipt.store_name, "amazon")
        self.assertEqual(ReceiptItem.objects.filter(receipt=receipt).count(), 1)
        self.assertFalse(ReceiptExtractionReview.objects.filter(receipt=receipt).exists())
        self.assertEqual(receipt.extraction_result["validation"]["requires_review"], False)

    def test_single_quantity_item_persists_line_total_as_missing_unit_price(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()
        payload = self.valid_payload()
        payload["items"][0]["unit_price"] = None
        items = [
            ReceiptItemData(
                name="AMZN MX MARKETPLACE",
                unit_price=None,
                line_total=1249.00,
                quantity=1,
                category="electronics",
            )
        ]

        result = apply_extraction_result(str(receipt.receipt_id), payload, items)

        item = ReceiptItem.objects.get(receipt=receipt)
        self.assertEqual(result.status, "completed")
        self.assertEqual(item.unit_price, Decimal("1249.00"))
        self.assertEqual(item.line_total, Decimal("1249.00"))
        receipt.refresh_from_db()
        self.assertIsNone(receipt.extraction_result["raw_extraction"]["items"][0]["unit_price"])
        self.assertEqual(
            receipt.extraction_result["applied_payload"]["items"][0]["unit_price"]["value"],
            "1249.00",
        )

    def test_reconciled_item_line_total_updates_applied_payload_and_preserves_raw_extraction(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()
        payload = self.valid_payload()
        payload["total"]["value"] = "71.28"
        payload["total"]["source_text"] = "CREDITO BANAMEX 71.28"
        payload["items"][0]["unit_price"]["value"] = "71.28"
        payload["items"][0]["unit_price"]["source_text"] = "PRECIO 71.28"
        payload["items"][0]["line_total"]["value"] = "71.20"
        payload["items"][0]["line_total"]["source_text"] = "71.2"
        items = [
            ReceiptItemData(
                name="AMZN MX MARKETPLACE",
                unit_price=71.28,
                line_total=71.28,
                quantity=Decimal("1.000"),
                category="electronics",
            )
        ]

        result = apply_extraction_result(str(receipt.receipt_id), payload, items)

        receipt.refresh_from_db()
        item = ReceiptItem.objects.get(receipt=receipt)
        self.assertEqual(result.status, "completed")
        self.assertEqual(item.line_total, Decimal("71.28"))
        self.assertEqual(receipt.extraction_result["raw_extraction"]["items"][0]["line_total"]["value"], "71.20")
        self.assertEqual(receipt.extraction_result["applied_payload"]["items"][0]["line_total"]["value"], "71.28")
        self.assertTrue(receipt.extraction_result["applied_payload"]["items"][0]["line_total"]["reconciled"])

    def test_low_confidence_extraction_marks_receipt_needs_review(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()
        payload = self.valid_payload()
        payload["items"][0]["line_total"]["confidence"] = 0.62

        result = apply_extraction_result(str(receipt.receipt_id), payload, self.enriched_items())

        receipt.refresh_from_db()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(receipt.status, "needs_review")
        self.assertEqual(review.status, "needs_review")
        self.assertEqual(review.issues[0]["code"], "low_confidence")
        self.assertEqual(review.raw_extraction["items"][0]["line_total"]["confidence"], 0.62)

    def test_low_category_confidence_auto_approves_receipt_and_persists_item_confidence(self):
        from receipt.dataclasses import ReceiptItem as ReceiptItemData
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()
        payload = self.valid_payload()
        payload["items"][0]["category"]["confidence"] = 0.42
        items = [
            ReceiptItemData(
                name="AMZN MX MARKETPLACE",
                unit_price=1249.00,
                line_total=1249.00,
                quantity=1,
                category="electronics",
                category_confidence=0.42,
            )
        ]

        result = apply_extraction_result(str(receipt.receipt_id), payload, items)

        receipt.refresh_from_db()
        self.assertEqual(result.status, "completed")
        self.assertEqual(receipt.status, "completed")
        self.assertFalse(ReceiptExtractionReview.objects.filter(receipt=receipt).exists())
        saved_item = receipt.items.get()
        self.assertEqual(saved_item.category_confidence, 0.42)
        self.assertEqual(len(result.validation.warning_issues), 1)
        self.assertEqual(result.validation.warning_issues[0]["path"], "items[0].category")

    def test_raw_extraction_preserves_original_llm_category_before_enrichment(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()
        payload = self.valid_payload()
        payload["items"][0]["category"]["value"] = "other"

        apply_extraction_result(str(receipt.receipt_id), payload, self.enriched_items())

        receipt.refresh_from_db()
        self.assertEqual(receipt.extraction_result["raw_extraction"]["items"][0]["category"]["value"], "other")
        self.assertEqual(receipt.extraction_result["applied_payload"]["items"][0]["category"]["value"], "electronics")

    def test_missing_total_prepopulates_receipt_and_applied_payload_while_preserving_raw_extraction(self):
        from receipt.extraction_review import DERIVED_TOTAL_CONFIDENCE, apply_extraction_result

        receipt = self.create_pending_receipt()
        payload = self.valid_payload()
        payload["total"] = None

        result = apply_extraction_result(str(receipt.receipt_id), payload, self.enriched_items())

        receipt.refresh_from_db()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(result.total_amount, Decimal("1249.00"))
        self.assertEqual(receipt.status, "needs_review")
        self.assertEqual(receipt.total_amount, Decimal("1249.00"))
        self.assertIsNone(receipt.extraction_result["raw_extraction"]["total"])
        self.assertEqual(receipt.extraction_result["applied_payload"]["total"]["value"], "1249.00")
        self.assertTrue(receipt.extraction_result["applied_payload"]["total"]["derived_from_items"])
        self.assertEqual(review.overall_confidence, DERIVED_TOTAL_CONFIDENCE)
        self.assertEqual(len(review.issues), 1)
        self.assertEqual(review.issues[0]["code"], "total_derived_from_items")
        self.assertIsNone(review.raw_extraction["total"])

    def test_validation_exception_falls_back_to_needs_review(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = self.create_pending_receipt()

        with patch("receipt.extraction_review.validate_receipt_extraction", side_effect=RuntimeError("validator failed")):
            result = apply_extraction_result(str(receipt.receipt_id), self.valid_payload(), self.enriched_items())

        receipt.refresh_from_db()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(receipt.status, "needs_review")
        self.assertEqual(review.issues[0]["code"], "validation_error")


class ReceiptReviewCorrectionTests(TestCase):
    def setUp(self):
        self.generate_embedding_patcher = patch(
            "extract_info.services.generate_embedding",
            return_value=[0.1] * 1536,
        )
        self.generate_embedding_patcher.start()
        self.addCleanup(self.generate_embedding_patcher.stop)

    def create_review_receipt(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="correction-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["items"][0]["line_total"]["confidence"] = 0.62
        apply_extraction_result(
            str(receipt.receipt_id),
            payload,
            [
                ReceiptItemData(
                    name="AMZN MX MARKETPLACE",
                    unit_price=1249.00,
                    line_total=1249.00,
                    quantity=1,
                    category="electronics",
                )
            ],
        )
        return Receipt.objects.get(receipt_id=receipt.receipt_id)

    def post_data(self, *, total="1249.00", price="1249.00"):
        return {
            "store_name": "amazon",
            "total_amount": total,
            "subtotal_amount": "",
            "discount_amount": "",
            "item_count": "1",
            "item_0_delete": "0",
            "item_0_name": "AMZN MX MARKETPLACE",
            "item_0_unit_price": price,
            "item_0_line_total": price,
            "item_0_quantity": "1",
            "item_0_category": "electronics",
        }

    def test_approval_is_blocked_while_issues_remain(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()

        result = approve_review(
            str(receipt.receipt_id),
            self.post_data(price="12490.00"),
            user="admin",
        )

        receipt.refresh_from_db()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        self.assertFalse(result.approved)
        self.assertEqual(receipt.status, "needs_review")
        self.assertEqual(review.status, "needs_review")
        self.assertEqual(review.corrected_payload["items"][0]["line_total"]["value"], "12490.00")
        self.assertTrue(result.validation.requires_review)

    def test_approval_completes_receipt_after_valid_correction(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()

        result = approve_review(
            str(receipt.receipt_id),
            self.post_data(price="1249.00"),
            user="admin",
        )

        receipt.refresh_from_db()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        self.assertTrue(result.approved)
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.total_amount, Decimal("1249.00"))
        self.assertEqual(review.status, "approved")
        self.assertEqual(review.approved_by, "admin")
        self.assertIsNotNone(review.approved_at)

    def test_approval_stores_embedding_for_corrected_item_category_memory(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        data = self.post_data(price="1249.00")
        data["item_0_name"] = "Corrected Keyboard"
        data["item_0_category"] = "electronics"
        embedding = [0.1] * 1536

        with patch(
            "extract_info.services.generate_embedding",
            return_value=embedding,
        ) as generate_embedding:
            result = approve_review(str(receipt.receipt_id), data, user="admin")

        self.assertTrue(result.approved)
        item = ReceiptItem.objects.get(receipt=receipt)
        self.assertEqual(item.name, "Corrected Keyboard")
        self.assertEqual(item.category, "electronics")
        self.assertEqual(list(item.embedding), embedding)
        generate_embedding.assert_called_once_with("Corrected Keyboard")

    def test_approval_succeeds_when_corrected_item_embedding_fails(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        data = self.post_data(price="1249.00")
        data["item_0_name"] = "Corrected Keyboard"

        with self.assertLogs("receipt.extraction_review", level="WARNING"):
            with patch(
                "extract_info.services.generate_embedding",
                side_effect=RuntimeError("embedding failed"),
            ):
                result = approve_review(str(receipt.receipt_id), data, user="admin")

        self.assertTrue(result.approved)
        item = ReceiptItem.objects.get(receipt=receipt)
        self.assertEqual(item.name, "Corrected Keyboard")
        self.assertIsNone(item.embedding)

    def test_blocked_approval_does_not_store_corrected_item_embedding(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        data = self.post_data(total="0.00", price="0.00")
        data["item_0_name"] = "Corrected Keyboard"

        with patch("extract_info.services.generate_embedding") as generate_embedding:
            result = approve_review(str(receipt.receipt_id), data, user="admin")

        self.assertFalse(result.approved)
        generate_embedding.assert_not_called()
        item = ReceiptItem.objects.get(receipt=receipt)
        self.assertEqual(item.name, "Corrected Keyboard")
        self.assertIsNone(item.embedding)

    def test_approval_allows_corrected_amount_when_original_evidence_was_wrong(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        review.raw_extraction["items"][0]["line_total"]["source_text"] = "AMZN MX MARKETPLACE 12,490.00"
        review.raw_extraction["total"]["source_text"] = "TOTAL 12,490.00"
        review.save(update_fields=["raw_extraction"])

        result = approve_review(
            str(receipt.receipt_id),
            self.post_data(price="1249.00"),
            user="admin",
        )

        receipt.refresh_from_db()
        self.assertTrue(result.approved)
        self.assertEqual(receipt.status, "completed")

    def test_approval_can_add_and_remove_item_rows(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        data = self.post_data(total="1249.00")
        data.update({
            "item_count": "3",
            "item_0_delete": "1",
            "item_1_delete": "0",
            "item_1_name": "Keyboard",
            "item_1_unit_price": "600.00",
            "item_1_line_total": "600.00",
            "item_1_quantity": "1",
            "item_1_category": "electronics",
            "item_2_delete": "0",
            "item_2_name": "Mouse",
            "item_2_unit_price": "649.00",
            "item_2_line_total": "649.00",
            "item_2_quantity": "1",
            "item_2_category": "electronics",
        })

        result = approve_review(str(receipt.receipt_id), data, user="admin")

        receipt.refresh_from_db()
        self.assertTrue(result.approved)
        self.assertEqual(receipt.items.count(), 2)
        self.assertEqual(
            list(receipt.items.order_by("id").values_list("name", flat=True)),
            ["Keyboard", "Mouse"],
        )

    def test_approval_preserves_existing_purchase_date(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        original_purchase_date = timezone.now() - timezone.timedelta(days=3)
        receipt.purchase_date = original_purchase_date
        receipt.save(update_fields=["purchase_date"])

        result = approve_review(str(receipt.receipt_id), self.post_data(), user="admin")

        receipt.refresh_from_db()
        self.assertTrue(result.approved)
        self.assertEqual(receipt.purchase_date, original_purchase_date)

    def test_approval_allows_decimal_quantity(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        data = self.post_data(total="150.00", price="150.00")
        data["item_0_quantity"] = "1.5"
        data["item_0_unit_price"] = "100.00"

        result = approve_review(str(receipt.receipt_id), data, user="admin")

        receipt.refresh_from_db()
        self.assertTrue(result.approved)
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.items.get().quantity, Decimal("1.500"))

    def test_approval_blocks_zero_numeric_defaults(self):
        from receipt.extraction_review import approve_review

        receipt = self.create_review_receipt()
        data = self.post_data(total="0.00", price="0.00")

        result = approve_review(str(receipt.receipt_id), data, user="admin")

        receipt.refresh_from_db()
        self.assertFalse(result.approved)
        self.assertEqual(receipt.status, "needs_review")
        self.assertEqual(result.validation.issues[0]["code"], "invalid_amount")


class ReceiptReviewViewTests(TestCase):
    def setUp(self):
        self.generate_embedding_patcher = patch(
            "extract_info.services.generate_embedding",
            return_value=[0.1] * 1536,
        )
        self.generate_embedding_patcher.start()
        self.addCleanup(self.generate_embedding_patcher.stop)

    def create_staff_user(self):
        return get_user_model().objects.create_user(
            username="staff",
            password="password",
            is_staff=True,
        )

    def create_regular_user(self):
        return get_user_model().objects.create_user(
            username="regular",
            password="password",
            is_staff=False,
        )

    def create_review_receipt(self):
        return ReceiptReviewCorrectionTests().create_review_receipt()

    def post_data(self):
        return {
            **ReceiptReviewCorrectionTests().post_data(price="1249.00"),
            "action": "approve",
        }

    def test_queue_requires_login(self):
        response = self.client.get(reverse("receipt-review:queue"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_queue_requires_staff(self):
        self.client.force_login(self.create_regular_user())

        response = self.client.get(reverse("receipt-review:queue"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_staff_can_load_review_queue(self):
        self.create_review_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:queue"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Receipt reviews")
        self.assertContains(response, "AMZN MX MARKETPLACE")

    def test_review_queue_hides_inactive_receipts(self):
        receipt = self.create_review_receipt()
        receipt.is_active = False
        receipt.save(update_fields=["is_active"])
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:queue"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, str(receipt.receipt_id))

    def test_detail_exposes_item_add_remove_controls(self):
        receipt = self.create_review_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-add-item')
        self.assertContains(response, 'name="item_0_delete"')
        self.assertContains(response, 'data-remove-item')

    def test_detail_uses_staff_source_url_for_image(self):
        receipt = self.create_review_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertContains(response, reverse("receipt-review:source", args=[receipt.receipt_id]))

    def test_source_image_requires_staff(self):
        receipt = self.create_review_receipt()
        self.client.force_login(self.create_regular_user())

        response = self.client.get(reverse("receipt-review:source", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_staff_can_load_local_source_image(self):
        receipt = self.create_review_receipt()
        source_path = settings.MEDIA_ROOT / "uploads" / "review-source.jpg"
        os.makedirs(source_path.parent, exist_ok=True)
        with open(source_path, "wb") as source_file:
            source_file.write(b"jpeg-bytes")
        self.addCleanup(lambda: source_path.exists() and source_path.unlink())
        receipt.image_url = "media/uploads/review-source.jpg"
        receipt.save(update_fields=["image_url"])
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:source", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"jpeg-bytes")
        self.assertEqual(response["Content-Type"], "image/jpeg")

    def test_detail_renders_field_level_issue_badges(self):
        receipt = self.create_review_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertContains(response, 'data-field-issues="items[0].line_total"')
        self.assertContains(response, "low_confidence")

    def test_detail_separates_non_blocking_category_warning_from_blocking_issues(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="category-warning-review-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["items"][0]["line_total"]["confidence"] = 0.55
        payload["items"][0]["category"]["confidence"] = 0.40
        apply_extraction_result(str(receipt.receipt_id), payload, items=None)
        self.client.force_login(self.create_staff_user())

        queue_response = self.client.get(reverse("receipt-review:queue"))
        self.assertEqual(queue_response.status_code, 200)
        self.assertContains(queue_response, '<span class="issue-pill">1</span>', html=True)

        detail_response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))
        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, "items[0].line_total · low_confidence")
        self.assertNotContains(detail_response, "items[0].category · low_confidence")
        self.assertContains(detail_response, 'data-field-issues="items[0].category"')
        self.assertContains(detail_response, "field-issue-warning")

    def test_detail_renders_item_sum_mismatch_compared_values_only_in_blocking_issues(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="mismatch-review-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["total"]["value"] = "1300.00"
        payload["total"]["source_text"] = "TOTAL 1300.00"
        apply_extraction_result(str(receipt.receipt_id), payload, items=None)
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-issue-details="blocking:item_sum_mismatch"')
        self.assertNotContains(response, 'data-issue-details="field:total:item_sum_mismatch"')
        self.assertContains(response, 'data-field-issues="total"')
        self.assertContains(response, "item_sum_mismatch")
        self.assertContains(response, "Total")
        self.assertContains(response, "$1300.00", count=1)
        self.assertContains(response, "Item lines")
        self.assertContains(response, "$1249.00", count=1)
        self.assertContains(response, "Difference")
        self.assertContains(response, "$51.00", count=1)
        self.assertContains(response, "Tolerance")
        self.assertContains(response, "$1.00", count=1)

    def test_detail_renders_discount_adjusted_item_sum_mismatch_values(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="discount-mismatch-review-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["total"]["value"] = "200.00"
        payload["total"]["source_text"] = "TOTAL 200.00"
        payload["discount"] = {
            "value": "10.00",
            "source_text": "DISCOUNT 10.00",
            "confidence": 0.93,
        }
        payload["items"][0]["unit_price"]["value"] = "220.00"
        payload["items"][0]["unit_price"]["source_text"] = "ITEM 220.00"
        payload["items"][0]["line_total"]["value"] = "220.00"
        payload["items"][0]["line_total"]["source_text"] = "ITEM 220.00"
        apply_extraction_result(str(receipt.receipt_id), payload, items=None)
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-issue-details="blocking:item_sum_mismatch"')
        self.assertContains(response, "Discount")
        self.assertContains(response, "$10.00", count=2)
        self.assertContains(response, "Adjusted item total")
        self.assertContains(response, "$210.00", count=1)

    def test_detail_renders_item_line_total_mismatch_details(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="line-math-mismatch-review-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["total"]["value"] = "32.50"
        payload["total"]["source_text"] = "TOTAL 32.50"
        payload["items"][0]["quantity"]["value"] = "2"
        payload["items"][0]["quantity"]["source_text"] = "CANT 2"
        payload["items"][0]["unit_price"]["value"] = "32.50"
        payload["items"][0]["unit_price"]["source_text"] = "PRECIO NORMAL 32.50"
        payload["items"][0]["line_total"]["value"] = "32.50"
        payload["items"][0]["line_total"]["source_text"] = "TOTAL 32.50"
        apply_extraction_result(str(receipt.receipt_id), payload, items=None)
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-issue-details="blocking:item_line_total_mismatch"')
        self.assertContains(response, "Expected line total")
        self.assertContains(response, "$65.00")

    def test_detail_preserves_missing_numeric_extraction_values_as_blank(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="missing-numeric-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["total"]["value"] = None
        payload["items"][0]["line_total"]["value"] = None
        apply_extraction_result(str(receipt.receipt_id), payload, items=None)
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="total_amount" type="number" step="0.01" value=""')
        self.assertContains(response, 'name="item_0_line_total" type="number" step="0.01" value=""')

    def test_detail_prepopulates_derived_total_and_allows_approval(self):
        from receipt.extraction_review import apply_extraction_result

        receipt = Receipt.objects.create(
            user_id="derived-total-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            image_url="receipt.jpg",
            status="processing",
        )
        payload = ReceiptExtractionValidationTests().valid_payload()
        payload["total"] = None
        apply_extraction_result(str(receipt.receipt_id), payload, items=None)
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:detail", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="total_amount" type="number" step="0.01" value="1249.00"')
        self.assertContains(response, 'data-issue-details="blocking:total_derived_from_items"')
        self.assertContains(response, "Prepopulated total")
        self.assertContains(response, "0.50")
        self.assertContains(response, "total_derived_from_items")

        approve_response = self.client.post(
            reverse("receipt-review:detail", args=[receipt.receipt_id]),
            self.post_data(),
        )
        receipt.refresh_from_db()
        review = ReceiptExtractionReview.objects.get(receipt=receipt)
        self.assertEqual(approve_response.status_code, 302)
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(review.status, "approved")

    def test_staff_can_approve_corrected_receipt(self):
        receipt = self.create_review_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.post(
            reverse("receipt-review:detail", args=[receipt.receipt_id]),
            self.post_data(),
        )

        receipt.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(receipt.status, "completed")


class ReceiptManualUploadViewTests(TestCase):
    def create_staff_user(self):
        return get_user_model().objects.create_user(
            username="staff-uploader",
            password="password",
            is_staff=True,
        )

    def create_regular_user(self):
        return get_user_model().objects.create_user(
            username="regular-uploader",
            password="password",
            is_staff=False,
        )

    def upload_url(self):
        return reverse("receipt-review:upload")

    def service_result(self, *, file_type="image", action="created", should_enqueue=True, status="pending"):
        from receipt.dataclasses import ReceiptUploadResult

        return ReceiptUploadResult(
            receipt_id="00000000-0000-0000-0000-000000000001",
            user_id="staff-uploader",
            image_url="media/uploads/source.jpg" if file_type == "image" else "media/uploads/source.pdf",
            status=status,
            action=action,
            file_hash="a" * 64,
            file_type=file_type,
            should_enqueue=should_enqueue,
        )

    def test_upload_page_requires_staff(self):
        self.client.force_login(self.create_regular_user())

        response = self.client.get(self.upload_url())

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    @patch("receipt.views.process_file_task.delay")
    @patch("receipt.views.receipt_services.prepare_receipt_upload")
    def test_staff_image_upload_enqueues_processing(self, prepare_receipt_upload, delay):
        prepare_receipt_upload.return_value = self.service_result(file_type="image")
        self.client.force_login(self.create_staff_user())
        uploaded_file = SimpleUploadedFile("receipt.jpg", b"receipt bytes", content_type="image/jpeg")

        response = self.client.post(self.upload_url(), {"document": uploaded_file})

        self.assertRedirects(response, self.upload_url())
        request = prepare_receipt_upload.call_args.args[0]
        self.assertEqual(request.user_id, "staff-uploader")
        self.assertEqual(request.original_filename, "receipt.jpg")
        self.assertEqual(request.file_type, "image")
        self.assertEqual(request.source_type, "manual_upload")
        self.assertEqual(request.source_metadata, {})
        delay.assert_called_once_with(
            receipt_id="00000000-0000-0000-0000-000000000001",
            file_path="media/uploads/source.jpg",
            file_type="image",
        )

    @patch("receipt.views.process_file_task.delay")
    @patch("receipt.views.receipt_services.prepare_receipt_upload")
    def test_staff_pdf_upload_enqueues_pdf_processing(self, prepare_receipt_upload, delay):
        prepare_receipt_upload.return_value = self.service_result(file_type="pdf")
        self.client.force_login(self.create_staff_user())
        uploaded_file = SimpleUploadedFile("statement.pdf", b"%PDF-1.4", content_type="application/pdf")

        response = self.client.post(self.upload_url(), {"document": uploaded_file})

        self.assertRedirects(response, self.upload_url())
        request = prepare_receipt_upload.call_args.args[0]
        self.assertEqual(request.original_filename, "statement.pdf")
        self.assertEqual(request.file_type, "pdf")
        self.assertEqual(request.source_type, "manual_upload")
        self.assertEqual(request.source_metadata, {})
        delay.assert_called_once_with(
            receipt_id="00000000-0000-0000-0000-000000000001",
            file_path="media/uploads/source.pdf",
            file_type="pdf",
        )

    @patch("receipt.views.process_file_task.delay")
    @patch("receipt.views.receipt_services.prepare_receipt_upload")
    def test_completed_duplicate_upload_does_not_enqueue_processing(self, prepare_receipt_upload, delay):
        prepare_receipt_upload.return_value = self.service_result(
            action="skip_completed",
            should_enqueue=False,
            status="completed",
        )
        self.client.force_login(self.create_staff_user())
        uploaded_file = SimpleUploadedFile("receipt.jpg", b"receipt bytes", content_type="image/jpeg")

        response = self.client.post(self.upload_url(), {"document": uploaded_file}, follow=True)

        self.assertEqual(response.status_code, 200)
        delay.assert_not_called()
        self.assertContains(response, "already exists")

    def test_invalid_upload_type_renders_form_error(self):
        self.client.force_login(self.create_staff_user())
        uploaded_file = SimpleUploadedFile("notes.txt", b"not a receipt", content_type="text/plain")

        response = self.client.post(self.upload_url(), {"document": uploaded_file})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Upload a receipt image or PDF bank statement.")


class ReceiptManagementServiceTests(TestCase):
    def create_completed_receipt(self, *, image_url="media/uploads/source.jpg"):
        receipt = Receipt.objects.create(
            user_id="manager-user",
            purchase_date=timezone.now() - timezone.timedelta(days=2),
            total_amount=Decimal("125.50"),
            subtotal_amount=Decimal("140.00"),
            discount_amount=Decimal("14.50"),
            store_name="chedraui",
            image_url=image_url,
            file_hash="f" * 64,
            source_type="manual_upload",
            source_metadata={"origin": "test"},
            status="completed",
            extracted_text="old text",
            extraction_result={"old": "payload"},
        )
        ReceiptItem.objects.create(
            receipt=receipt,
            name="Milk",
            unit_price=Decimal("50.00"),
            line_total=Decimal("100.00"),
            quantity=2,
            category="dairy",
        )
        ReceiptExtractionReview.objects.create(
            receipt=receipt,
            status="needs_review",
            overall_confidence=0.4,
            issues=[{"code": "old"}],
            raw_extraction={"old": "raw"},
        )
        return receipt

    def test_reset_receipt_for_reprocessing_clears_extracted_state_and_items(self):
        receipt = self.create_completed_receipt()

        reset = receipt_services.reset_receipt_for_reprocessing(str(receipt.receipt_id))

        receipt.refresh_from_db()
        self.assertEqual(reset.receipt_id, receipt.receipt_id)
        self.assertEqual(receipt.status, "pending")
        self.assertEqual(receipt.total_amount, Decimal("0.00"))
        self.assertIsNone(receipt.subtotal_amount)
        self.assertIsNone(receipt.discount_amount)
        self.assertIsNone(receipt.store_name)
        self.assertIsNone(receipt.extracted_text)
        self.assertIsNone(receipt.extraction_result)
        self.assertEqual(receipt.items.count(), 0)
        self.assertFalse(ReceiptExtractionReview.objects.filter(receipt=receipt).exists())

    def test_reset_receipt_for_reprocessing_preserves_source_identity(self):
        receipt = self.create_completed_receipt()

        receipt_services.reset_receipt_for_reprocessing(str(receipt.receipt_id))

        receipt.refresh_from_db()
        self.assertEqual(receipt.user_id, "manager-user")
        self.assertEqual(receipt.file_hash, "f" * 64)
        self.assertEqual(receipt.image_url, "media/uploads/source.jpg")
        self.assertEqual(receipt.source_type, "manual_upload")
        self.assertEqual(receipt.source_metadata, {"origin": "test"})
        self.assertTrue(receipt.is_active)

    def test_deactivate_receipt_sets_is_active_false(self):
        receipt = self.create_completed_receipt()

        receipt_services.deactivate_receipt(str(receipt.receipt_id))

        receipt.refresh_from_db()
        self.assertFalse(receipt.is_active)
        self.assertEqual(receipt.items.count(), 1)

    def test_infer_receipt_file_type_uses_pdf_extension(self):
        self.assertEqual(receipt_services.infer_receipt_file_type("media/uploads/source.pdf"), "pdf")
        self.assertEqual(receipt_services.infer_receipt_file_type("media/uploads/source.JPG"), "image")


class ReceiptManagementViewTests(TestCase):
    def create_staff_user(self):
        return get_user_model().objects.create_user(
            username="manager",
            password="password",
            is_staff=True,
        )

    def create_regular_user(self):
        return get_user_model().objects.create_user(
            username="viewer",
            password="password",
            is_staff=False,
        )

    def create_receipt(self, *, is_active=True, status="completed", image_url="media/uploads/source.jpg"):
        receipt = Receipt.objects.create(
            user_id="manager-user",
            purchase_date=timezone.now(),
            total_amount=Decimal("75.25"),
            store_name="soriana",
            image_url=image_url,
            status=status,
            is_active=is_active,
        )
        ReceiptItem.objects.create(
            receipt=receipt,
            name="Apples",
            unit_price=Decimal("25.00"),
            line_total=Decimal("75.00"),
            quantity=3,
            category="fruits",
        )
        return receipt

    def test_receipt_list_requires_staff(self):
        self.client.force_login(self.create_regular_user())

        response = self.client.get(reverse("receipt-review:list"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_staff_receipt_list_shows_active_receipts_and_hides_inactive(self):
        active = self.create_receipt(is_active=True)
        inactive = self.create_receipt(is_active=False)
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(active.receipt_id))
        self.assertNotContains(response, str(inactive.receipt_id))
        self.assertContains(response, "soriana")
        self.assertContains(response, "$75.25")
        self.assertContains(response, "1")
        self.assertContains(response, "Reprocess")
        self.assertContains(response, "Delete")

    def test_staff_receipt_list_shows_uncertain_category_badge_for_completed_receipt(self):
        receipt = self.create_receipt(is_active=True)
        item = receipt.items.get()
        item.category_confidence = 0.45
        item.save(update_fields=["category_confidence"])
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "1 uncertain category")
        self.assertContains(response, f"{reverse('reports:receipt-items')}?uncertain_category=1")

    @patch("receipt.views.process_file_task.delay")
    def test_reprocess_action_resets_receipt_and_enqueues_processing(self, delay):
        receipt = self.create_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.post(reverse("receipt-review:reprocess", args=[receipt.receipt_id]))

        receipt.refresh_from_db()
        self.assertRedirects(response, reverse("receipt-review:list"))
        self.assertEqual(receipt.status, "pending")
        self.assertEqual(receipt.items.count(), 0)
        delay.assert_called_once_with(
            receipt_id=str(receipt.receipt_id),
            file_path="media/uploads/source.jpg",
            file_type="image",
        )

    @patch("receipt.views.process_file_task.delay")
    def test_reprocess_action_refuses_missing_source_path(self, delay):
        receipt = self.create_receipt(image_url="")
        self.client.force_login(self.create_staff_user())

        response = self.client.post(reverse("receipt-review:reprocess", args=[receipt.receipt_id]))

        receipt.refresh_from_db()
        self.assertRedirects(response, reverse("receipt-review:list"))
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.items.count(), 1)
        delay.assert_not_called()

    def test_delete_action_requires_staff(self):
        receipt = self.create_receipt()
        self.client.force_login(self.create_regular_user())

        response = self.client.post(reverse("receipt-review:delete", args=[receipt.receipt_id]))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_delete_action_deactivates_and_hides_receipt(self):
        receipt = self.create_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.post(reverse("receipt-review:delete", args=[receipt.receipt_id]), follow=True)

        receipt.refresh_from_db()
        self.assertFalse(receipt.is_active)
        self.assertNotContains(response, str(receipt.receipt_id))

    def test_receipt_list_search_matches_id_store_item_amount_and_source(self):
        import uuid
        from datetime import datetime
        from receipt.models import ReceiptSource

        first = Receipt.objects.create(
            receipt_id=uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"),
            user_id="alice",
            purchase_date=timezone.make_aware(datetime(2026, 3, 10, 12, 0)),
            total_amount=Decimal("1250.50"),
            subtotal_amount=Decimal("1300.50"),
            discount_amount=Decimal("50.00"),
            store_name="Costco Wholesale",
            source_type=ReceiptSource.MANUAL_UPLOAD,
            image_url="media/uploads/costco.jpg",
            status="completed",
            is_active=True,
        )
        ReceiptItem.objects.create(
            receipt=first,
            name="Olive Oil",
            unit_price=Decimal("250.50"),
            line_total=Decimal("250.50"),
            quantity=1,
            category="groceries",
        )
        ReceiptItem.objects.create(
            receipt=first,
            name="Coffee Beans",
            unit_price=Decimal("1000.00"),
            line_total=Decimal("1000.00"),
            quantity=1,
            category="beverages",
        )
        second = Receipt.objects.create(
            receipt_id=uuid.UUID("11111111-2222-4333-8555-666666666666"),
            user_id="bob",
            purchase_date=timezone.make_aware(datetime(2026, 3, 20, 12, 0)),
            total_amount=Decimal("42.00"),
            store_name="Oxxo",
            source_type=ReceiptSource.TELEGRAM,
            image_url="media/uploads/oxxo.jpg",
            status="needs_review",
            is_active=True,
        )
        ReceiptItem.objects.create(
            receipt=second,
            name="Sparkling Water",
            unit_price=Decimal("42.00"),
            line_total=Decimal("42.00"),
            quantity=1,
            category="beverages",
        )
        self.client.force_login(self.create_staff_user())

        # Partial UUID
        partial_id = str(first.receipt_id)[:8]
        response = self.client.get(reverse("receipt-review:list"), {"q": partial_id})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(first.receipt_id))
        self.assertNotContains(response, str(second.receipt_id))

        # Undashed UUID
        response = self.client.get(reverse("receipt-review:list"), {"q": first.receipt_id.hex})
        self.assertContains(response, str(first.receipt_id))
        self.assertNotContains(response, str(second.receipt_id))

        # Store name (case-insensitive)
        response = self.client.get(reverse("receipt-review:list"), {"q": "costco"})
        self.assertContains(response, str(first.receipt_id))
        self.assertNotContains(response, str(second.receipt_id))

        # Item name (preserves accurate item_count = 2)
        response = self.client.get(reverse("receipt-review:list"), {"q": "olive oil"})
        self.assertContains(response, str(first.receipt_id))
        self.assertNotContains(response, str(second.receipt_id))
        matched_receipts = list(response.context["receipts"])
        self.assertEqual(len(matched_receipts), 1)
        self.assertEqual(matched_receipts[0].item_count, 2)

        # Formatted amount with $ and comma
        response = self.client.get(reverse("receipt-review:list"), {"q": "$1,250.50"})
        self.assertContains(response, str(first.receipt_id))
        self.assertNotContains(response, str(second.receipt_id))

        # Partial amount
        response = self.client.get(reverse("receipt-review:list"), {"q": "42"})
        self.assertContains(response, str(second.receipt_id))
        self.assertNotContains(response, str(first.receipt_id))

        # Source display label
        response = self.client.get(reverse("receipt-review:list"), {"q": "manual upload"})
        self.assertContains(response, str(first.receipt_id))
        self.assertNotContains(response, str(second.receipt_id))

    def test_receipt_list_filters_by_status_and_date_range(self):
        from datetime import datetime

        march_completed = Receipt.objects.create(
            user_id="u1",
            purchase_date=timezone.make_aware(datetime(2026, 3, 5, 10, 0)),
            total_amount=Decimal("100.00"),
            store_name="Soriana",
            status="completed",
            is_active=True,
        )
        march_review = Receipt.objects.create(
            user_id="u1",
            purchase_date=timezone.make_aware(datetime(2026, 3, 15, 10, 0)),
            total_amount=Decimal("200.00"),
            store_name="Soriana",
            status="needs_review",
            is_active=True,
        )
        april_completed = Receipt.objects.create(
            user_id="u1",
            purchase_date=timezone.make_aware(datetime(2026, 4, 2, 10, 0)),
            total_amount=Decimal("300.00"),
            store_name="HEB",
            status="completed",
            is_active=True,
        )
        self.client.force_login(self.create_staff_user())

        # Status filter only
        response = self.client.get(reverse("receipt-review:list"), {"status": "needs_review"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(march_review.receipt_id))
        self.assertNotContains(response, str(march_completed.receipt_id))
        self.assertNotContains(response, str(april_completed.receipt_id))

        # Date range filter (both start and end)
        response = self.client.get(
            reverse("receipt-review:list"),
            {"start_date": "2026-03-01", "end_date": "2026-03-31"},
        )
        self.assertContains(response, str(march_completed.receipt_id))
        self.assertContains(response, str(march_review.receipt_id))
        self.assertNotContains(response, str(april_completed.receipt_id))

        # Start date only
        response = self.client.get(reverse("receipt-review:list"), {"start_date": "2026-03-10"})
        self.assertNotContains(response, str(march_completed.receipt_id))
        self.assertContains(response, str(march_review.receipt_id))
        self.assertContains(response, str(april_completed.receipt_id))

        # End date only
        response = self.client.get(reverse("receipt-review:list"), {"end_date": "2026-03-10"})
        self.assertContains(response, str(march_completed.receipt_id))
        self.assertNotContains(response, str(march_review.receipt_id))
        self.assertNotContains(response, str(april_completed.receipt_id))

        # Combined search + status + date range
        response = self.client.get(
            reverse("receipt-review:list"),
            {
                "q": "soriana",
                "status": "completed",
                "start_date": "2026-03-01",
                "end_date": "2026-03-31",
            },
        )
        self.assertContains(response, str(march_completed.receipt_id))
        self.assertNotContains(response, str(march_review.receipt_id))
        self.assertNotContains(response, str(april_completed.receipt_id))

    def test_receipt_list_handles_invalid_date_range_and_status(self):
        receipt = self.create_receipt()
        self.client.force_login(self.create_staff_user())

        response = self.client.get(
            reverse("receipt-review:list"),
            {"start_date": "2026-04-10", "end_date": "2026-04-01"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The start date must be before or equal to the end date.")
        self.assertNotContains(response, str(receipt.receipt_id))

        response = self.client.get(reverse("receipt-review:list"), {"start_date": "not-a-date"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid start and end date.")
        self.assertNotContains(response, str(receipt.receipt_id))

        response = self.client.get(reverse("receipt-review:list"), {"status": "invalid_status"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose a valid status.")
        self.assertContains(response, str(receipt.receipt_id))

    def test_receipt_list_shows_review_link_only_for_needs_review_receipts(self):
        needs_review = self.create_receipt(status="needs_review")
        completed = self.create_receipt(status="completed")
        self.client.force_login(self.create_staff_user())

        response = self.client.get(reverse("receipt-review:list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'href="{reverse("receipt-review:detail", args=[needs_review.receipt_id])}"',
        )
        self.assertNotContains(
            response,
            f'href="{reverse("receipt-review:detail", args=[completed.receipt_id])}"',
        )


class ReceiptReviewReportExclusionTests(TestCase):
    def create_receipt_with_item(self, *, status: str, price: float):
        receipt = Receipt.objects.create(
            user_id=f"report-{status}",
            purchase_date=timezone.now(),
            total_amount=Decimal(str(price)),
            image_url=f"{status}.jpg",
            status=status,
            store_name="amazon",
        )
        ReceiptItem.objects.create(
            receipt=receipt,
            name=f"{status} item",
            unit_price=Decimal(str(price)),
            line_total=Decimal(str(price)),
            quantity=1,
            category="electronics",
        )
        return receipt

    def test_reports_exclude_needs_review_receipts(self):
        from reports.services import CategorySpendingService, ReceiptItemsService

        self.create_receipt_with_item(status="completed", price=10.00)
        self.create_receipt_with_item(status="needs_review", price=99.00)

        item_report = ReceiptItemsService.build_report({})
        category_report = CategorySpendingService.build_report({})

        self.assertEqual(item_report.item_count, 1)
        self.assertEqual(item_report.total_amount, Decimal("10.00"))
        self.assertEqual(category_report.grand_total, Decimal("10.00"))

    def test_reports_exclude_inactive_completed_receipts(self):
        active = self.create_receipt_with_item(status="completed", price=10.00)
        inactive = self.create_receipt_with_item(status="completed", price=99.00)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])

        from reports.services import CategorySpendingService, ReceiptItemsService

        item_report = ReceiptItemsService.build_report({})
        category_report = CategorySpendingService.build_report({})

        self.assertEqual(item_report.item_count, 1)
        self.assertEqual(item_report.rows[0].receipt_id, str(active.receipt_id))
        self.assertEqual(category_report.grand_total, Decimal("10.00"))


class ReceiptConfidenceAnalysisTests(TestCase):
    def raw_payload(self):
        return {
            "store_name": {"value": "OXXO", "source_text": "OXXO", "confidence": 0.95},
            "subtotal": {"value": "", "source_text": "", "confidence": 0.40},
            "discount": {"value": "", "source_text": "", "confidence": 0.30},
            "total": {"value": "100.00", "source_text": "TOTAL 100.00", "confidence": 0.91},
            "items": [
                {
                    "name": {"value": "LECHE", "source_text": "LECHE", "confidence": 0.70},
                    "unit_price": {"value": "90.00", "source_text": "90.00", "confidence": 0.88},
                    "line_total": {"value": "90.00", "source_text": "90.00", "confidence": 0.85},
                    "quantity": {"value": "1.000", "source_text": "1", "confidence": 0.60},
                    "category": {"value": "dairy", "source_text": "LECHE", "confidence": 0.82},
                }
            ],
        }

    def corrected_payload(self):
        return {
            "store_name": {"value": "oxxo", "reviewed": True},
            "subtotal": {"value": "", "reviewed": True},
            "discount": {"value": "", "reviewed": True},
            "total": {"value": "110.00", "reviewed": True},
            "items": [
                {
                    "name": {"value": "leche", "reviewed": True},
                    "unit_price": {"value": "90", "reviewed": True},
                    "line_total": {"value": "90", "reviewed": True},
                    "quantity": {"value": "1", "reviewed": True},
                    "category": {"value": "groceries", "reviewed": True},
                }
            ],
        }

    def create_review(self, *, status, raw_extraction=None, corrected_payload=None):
        receipt = Receipt.objects.create(
            user_id=f"confidence-{status}",
            purchase_date=timezone.now(),
            total_amount=Decimal("110.00"),
            image_url=f"{status}.jpg",
            status="completed" if status == "approved" else "needs_review",
        )
        return ReceiptExtractionReview.objects.create(
            receipt=receipt,
            status=status,
            overall_confidence=0.5,
            issues=[],
            raw_extraction=raw_extraction or self.raw_payload(),
            corrected_payload=corrected_payload or self.corrected_payload(),
        )

    def test_summarizes_threshold_quality_and_field_error_clusters(self):
        from receipt.confidence_analysis import analyze_payload_pair, summarize_outcomes

        outcomes = analyze_payload_pair(
            review_id=1,
            receipt_id="receipt-1",
            raw_extraction=self.raw_payload(),
            corrected_payload=self.corrected_payload(),
        )

        summary = summarize_outcomes(outcomes, review_count=1, threshold=0.80)

        self.assertEqual(summary.review_count, 1)
        self.assertEqual(summary.field_count, 7)
        self.assertEqual(summary.wrong_count, 2)
        self.assertEqual(summary.high_confidence_total, 5)
        self.assertEqual(summary.high_confidence_wrong, 2)
        self.assertEqual(summary.high_confidence_wrong_pct, Decimal("40.00"))
        self.assertEqual(summary.low_confidence_total, 2)
        self.assertEqual(summary.low_confidence_correct, 2)
        self.assertEqual(summary.low_confidence_correct_pct, Decimal("100.00"))
        self.assertEqual(summary.by_field["total"].wrong_count, 1)
        self.assertEqual(summary.by_field["items.category"].wrong_count, 1)
        self.assertEqual(summary.by_field["items.name"].correct_count, 1)

    def test_added_corrected_item_fields_are_wrong_without_model_confidence(self):
        from receipt.confidence_analysis import analyze_payload_pair, summarize_outcomes

        raw = {**self.raw_payload(), "items": []}
        corrected = self.corrected_payload()

        outcomes = analyze_payload_pair(
            review_id=1,
            receipt_id="receipt-1",
            raw_extraction=raw,
            corrected_payload=corrected,
        )
        item_outcomes = [
            outcome for outcome in outcomes if outcome.field_path.startswith("items[0].")
        ]
        summary = summarize_outcomes(outcomes, review_count=1, threshold=0.80)

        self.assertEqual(len(item_outcomes), 5)
        self.assertTrue(all(not outcome.is_correct for outcome in item_outcomes))
        self.assertTrue(all(outcome.confidence is None for outcome in item_outcomes))
        self.assertEqual(summary.missing_confidence_total, 5)

    def test_management_command_uses_only_approved_reviews_and_writes_csv(self):
        self.create_review(status="approved")
        self.create_review(status="needs_review")
        stdout = StringIO()

        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as csv_file:
            csv_path = csv_file.name
        self.addCleanup(lambda: os.path.exists(csv_path) and os.unlink(csv_path))

        call_command("analyze_receipt_confidence", csv=csv_path, stdout=stdout)

        output = stdout.getvalue()
        self.assertIn("Approved reviews analyzed: 1", output)
        self.assertIn("confidence >= 0.80: 5 fields, 2 wrong (40.00%)", output)
        self.assertIn("confidence < 0.80: 2 fields, 2 correct (100.00%)", output)
        csv_contents = Path(csv_path).read_text()
        self.assertIn(
            "review_id,receipt_id,field_path,field_name,confidence,is_correct,raw_value,corrected_value",
            csv_contents,
        )
        self.assertIn(
            "items[0].category,items.category,0.82,False,dairy,groceries",
            csv_contents,
        )
