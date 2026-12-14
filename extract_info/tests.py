from decimal import Decimal
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from pydantic import ValidationError

from extract_info.services import (
    AmountExtractionField,
    CategoryExtractionField,
    Item,
    QuantityExtractionField,
    TextExtractionField,
    Ticket,
    normalize_store_name,
    normalize_category_key,
)
from receipt.dataclasses import ReceiptItem as ReceiptItemData


class NormalizeStoreNameTests(TestCase):
    def test_removes_legal_suffixes_and_generic_prefixes(self):
        self.assertEqual(normalize_store_name("TIENDAS CHEDRAUI SA DE CV"), "chedraui")
        self.assertEqual(normalize_store_name("Chedraui"), "chedraui")
        self.assertEqual(normalize_store_name("Soriana S.A. de C.V."), "soriana")

    def test_returns_none_for_empty_values(self):
        self.assertIsNone(normalize_store_name(""))
        self.assertIsNone(normalize_store_name(None))


class NormalizeCategoryKeyTests(TestCase):
    def test_accepts_category_keys_labels_and_key_label_output(self):
        self.assertEqual(normalize_category_key("dairy"), "dairy")
        self.assertEqual(normalize_category_key("Lácteos"), "dairy")
        self.assertEqual(normalize_category_key("dairy (Lácteos)"), "dairy")
        self.assertEqual(normalize_category_key('"other"'), "other")

    def test_rejects_unknown_category_values(self):
        self.assertIsNone(normalize_category_key("not a category"))
        self.assertIsNone(normalize_category_key(""))


class TicketLineTotalSchemaTests(TestCase):
    def test_item_schema_separates_unit_price_from_line_total(self):
        ticket = Ticket(
            items=[
                Item(
                    name=TextExtractionField(value="LECHE", source_text="LECHE", confidence=0.95),
                    unit_price=AmountExtractionField(value=10.00, source_text="PRECIO 10.00", confidence=0.94),
                    line_total=AmountExtractionField(value=20.00, source_text="TOTAL 20.00", confidence=0.96),
                    quantity=QuantityExtractionField(value=2, source_text="CANT 2", confidence=0.95),
                    category=CategoryExtractionField(value="dairy", source_text="LECHE", confidence=0.8),
                )
            ],
            total=AmountExtractionField(value=20.00, source_text="TOTAL 20.00", confidence=0.95),
        )

        self.assertEqual(ticket.items[0].unit_price.value, 10.00)
        self.assertEqual(ticket.items[0].line_total.value, 20.00)

    def test_item_schema_accepts_decimal_quantity_from_cant_column(self):
        ticket = Ticket(
            items=[
                {
                    "name": {"value": "AGUACATE KG", "source_text": "AGUACATE KG", "confidence": 0.95},
                    "unit_price": {"value": 39.80, "source_text": "PRECIO 39.80", "confidence": 0.94},
                    "line_total": {"value": 21.69, "source_text": "TOTAL 21.69", "confidence": 0.96},
                    "quantity": {"value": 0.545, "source_text": "CANT 0.545", "confidence": 0.95},
                    "category": {"value": "produce", "source_text": "AGUACATE KG", "confidence": 0.8},
                }
            ],
            total=AmountExtractionField(value=21.69, source_text="TOTAL 21.69", confidence=0.95),
        )

        self.assertEqual(ticket.items[0].quantity.value, 0.545)
        self.assertEqual(ticket.items[0].category.value, "produce")

    def test_item_category_schema_rejects_unknown_values(self):
        with self.assertRaises(ValidationError):
            CategoryExtractionField(value="OTROS", source_text="LECHE", confidence=0.8)

    def _item(
        self,
        name: str,
        *,
        qty: float = 1.0,
        unit_price: float | None = None,
        line_total: float = 10.0,
        is_discount: bool = False,
        category: str = "groceries",
    ) -> Item:
        return Item(
            name=TextExtractionField(value=name, source_text=name, confidence=0.95),
            is_discount=is_discount,
            unit_price=(
                AmountExtractionField(value=unit_price, source_text=str(unit_price), confidence=0.95)
                if unit_price is not None
                else None
            ),
            line_total=AmountExtractionField(value=line_total, source_text=str(line_total), confidence=0.95),
            quantity=QuantityExtractionField(value=qty, source_text=str(qty), confidence=0.95),
            category=CategoryExtractionField(value=category, source_text=name, confidence=0.9),
        )

    def test_row_math_mismatch_raises_validation_error(self):
        with self.assertRaises(ValidationError) as ctx:
            Ticket(
                items=[
                    self._item("Chorizo Chata Cerd", qty=1.0, unit_price=15.50, line_total=15.60),
                ],
                total=AmountExtractionField(value=15.60, source_text="15.60", confidence=0.95),
            )
        msg = str(ctx.exception)
        self.assertIn("Chorizo Chata Cerd", msg)
        self.assertIn("15.50", msg)
        self.assertIn("15.60", msg)

    def test_receipt_total_mismatch_raises_validation_error_even_without_unit_price(self):
        with self.assertRaises(ValidationError) as ctx:
            Ticket(
                items=[
                    self._item("COSTCO ITEM A", qty=1.0, unit_price=None, line_total=100.10),
                    self._item("COSTCO ITEM B", qty=1.0, unit_price=None, line_total=50.00),
                ],
                total=AmountExtractionField(value=150.00, source_text="TOTAL 150.00", confidence=0.95),
            )
        msg = str(ctx.exception)
        self.assertIn("150.10", msg)
        self.assertIn("150.00", msg)

    def test_math_validator_handles_discounts_tax_and_none_total(self):
        from extract_info.data_models import DiscountLine

        # 1. Chedraui rollup discount: inline negative row AND matching summary_discounts (not double-subtracted)
        chedraui = Ticket(
            items=[
                self._item("Cereal Cheerios", qty=4.0, unit_price=59.0, line_total=236.0),
                self._item("4x2 - En Cereales", qty=1.0, unit_price=None, line_total=-118.0, is_discount=True, category="other"),
            ],
            summary_discounts=[
                DiscountLine(
                    description=TextExtractionField(value="DESCUENTO", source_text="DESCUENTO", confidence=0.95),
                    amount=AmountExtractionField(value=118.0, source_text="118.00", confidence=0.95),
                )
            ],
            total=AmountExtractionField(value=118.0, source_text="118.00", confidence=0.95),
        )
        self.assertEqual(chedraui.total.value, 118.0)

        # 2. Mexican tax-inclusive receipt (Costco with inline coupon + summary discount + informational tax)
        costco = Ticket(
            items=[
                self._item("ITEMS GROSS", qty=1.0, unit_price=None, line_total=2695.25),
                self._item("COUPON INLINE", qty=1.0, unit_price=None, line_total=-518.37, is_discount=True, category="other"),
            ],
            tax=AmountExtractionField(value=109.01, source_text="IVA 109.01", confidence=0.95),
            summary_discounts=[
                DiscountLine(
                    description=TextExtractionField(value="DESCUENTO", source_text="DESCUENTO", confidence=0.95),
                    amount=AmountExtractionField(value=48.93, source_text="48.93", confidence=0.95),
                )
            ],
            total=AmountExtractionField(value=2127.95, source_text="2127.95", confidence=0.95),
        )
        self.assertEqual(costco.total.value, 2127.95)

        # 3. Tax-exclusive receipt (sum_items - discount + tax == total)
        tax_excl = Ticket(
            items=[
                self._item("WIDGET", qty=2.0, unit_price=50.0, line_total=100.0),
            ],
            tax=AmountExtractionField(value=8.0, source_text="TAX 8.00", confidence=0.95),
            total=AmountExtractionField(value=108.0, source_text="TOTAL 108.00", confidence=0.95),
        )
        self.assertEqual(tax_excl.total.value, 108.0)

        # 4. Cropped receipt (total=None): skips receipt-level check, still enforces row-level check
        cropped_ok = Ticket(
            items=[self._item("Chorizo Chata Cerd", qty=1.0, unit_price=15.50, line_total=15.50)],
            total=None,
        )
        self.assertIsNone(cropped_ok.total)
        with self.assertRaises(ValidationError):
            Ticket(
                items=[self._item("Chorizo Chata Cerd", qty=1.0, unit_price=15.50, line_total=15.60)],
                total=None,
            )


class TicketExtractionRetryTests(TestCase):
    def validation_error(self):
        try:
            Ticket.model_validate(
                {
                    "items": [
                        {
                            "name": {
                                "value": "LECHE",
                                "source_text": "LECHE",
                                "confidence": 1.2,
                            }
                        }
                    ]
                }
            )
        except ValidationError as exc:
            return exc
        self.fail("Expected invalid ticket payload to raise ValidationError")

    def ticket(self):
        return Ticket(
            items=[
                Item(
                    name=TextExtractionField(value="LECHE", source_text="LECHE", confidence=0.95),
                    unit_price=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
                    line_total=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
                    quantity=QuantityExtractionField(value=1, source_text="1", confidence=0.95),
                    category=CategoryExtractionField(value="groceries", source_text="LECHE", confidence=0.8),
                )
            ],
            total=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
        )

    def response(self, ticket=None, refusal=None):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        parsed=ticket,
                        refusal=refusal,
                    )
                )
            ]
        )

    @patch("extract_info.services.client.chat.completions.parse")
    def test_extract_receipt_text_retries_validation_error_with_repair_instruction(self, parse):
        from extract_info.services import extract_receipt_text

        parsed_ticket = self.ticket()
        parse.side_effect = [self.validation_error(), self.response(parsed_ticket)]

        with tempfile.NamedTemporaryFile(suffix=".jpg") as image_file:
            image_file.write(b"receipt image bytes")
            image_file.flush()

            result = extract_receipt_text(image_file.name)

        self.assertEqual(result, parsed_ticket)
        self.assertEqual(parse.call_count, 2)
        first_messages = parse.call_args_list[0].kwargs["messages"]
        retry_messages = parse.call_args_list[1].kwargs["messages"]
        self.assertEqual(len(retry_messages), len(first_messages) + 1)
        self.assertIn(
            "Previous response failed schema validation",
            retry_messages[-1]["content"][0]["text"],
        )

    @patch("extract_info.services.client.chat.completions.parse")
    def test_extract_ticket_retries_math_validation_error_with_exact_discrepancy(self, parse):
        from extract_info.services import extract_ticket_from_messages

        try:
            Ticket.model_validate(
                {
                    "items": [
                        {
                            "name": {"value": "Chorizo Chata Cerd", "source_text": "Chorizo Chata Cerd", "confidence": 0.95},
                            "unit_price": {"value": 15.50, "source_text": "15.50", "confidence": 0.95},
                            "line_total": {"value": 15.60, "source_text": "15.60", "confidence": 0.95},
                            "quantity": {"value": 1.0, "source_text": "1.0", "confidence": 0.95},
                            "category": {"value": "groceries", "source_text": "Chorizo Chata Cerd", "confidence": 0.9},
                        }
                    ],
                    "total": {"value": 15.50, "source_text": "15.50", "confidence": 0.95},
                }
            )
            self.fail("Expected math mismatch to raise ValidationError")
        except ValidationError as exc:
            math_error = exc

        parsed_ticket = self.ticket()
        parse.side_effect = [math_error, self.response(parsed_ticket)]

        result = extract_ticket_from_messages([{"role": "user", "content": [{"type": "text", "text": "extract"}]}])

        self.assertEqual(result, parsed_ticket)
        self.assertEqual(parse.call_count, 2)
        retry_text = parse.call_args_list[1].kwargs["messages"][-1]["content"][0]["text"]
        self.assertIn("Chorizo Chata Cerd", retry_text)
        self.assertIn("15.50", retry_text)
        self.assertIn("15.60", retry_text)

    @patch("extract_info.services.client.chat.completions.parse")
    def test_escalates_across_model_tiers_on_math_validation_failure(self, parse):
        from extract_info.services import (
            ExtractionModelTier,
            extract_ticket_from_messages,
        )

        try:
            Ticket.model_validate(
                {
                    "items": [
                        {
                            "name": {"value": "Chorizo Chata Cerd", "source_text": "Chorizo", "confidence": 0.95},
                            "unit_price": {"value": 15.50, "source_text": "15.50", "confidence": 0.95},
                            "line_total": {"value": 15.60, "source_text": "15.60", "confidence": 0.95},
                            "quantity": {"value": 1.0, "source_text": "1.0", "confidence": 0.95},
                            "category": {"value": "groceries", "source_text": "Chorizo", "confidence": 0.9},
                        }
                    ],
                    "total": {"value": 15.50, "source_text": "15.50", "confidence": 0.95},
                }
            )
            self.fail("Expected math mismatch to raise ValidationError")
        except ValidationError as exc:
            math_error = exc

        parsed_ticket = self.ticket()
        tiers = (
            ExtractionModelTier("gpt-4o-mini", max_attempts=1),
            ExtractionModelTier("gpt-5.2", max_attempts=1),
            ExtractionModelTier("gpt-6-luna", max_attempts=2),
        )
        # Tier 1 fails -> escalates to Tier 2 -> Tier 2 fails -> escalates to Tier 3 -> succeeds
        parse.side_effect = [math_error, math_error, self.response(parsed_ticket)]

        result = extract_ticket_from_messages(
            [{"role": "user", "content": [{"type": "text", "text": "extract"}]}],
            tiers=tiers,
        )

        self.assertEqual(result, parsed_ticket)
        self.assertEqual(
            [call.kwargs["model"] for call in parse.call_args_list],
            ["gpt-4o-mini", "gpt-5.2", "gpt-6-luna"],
        )
        self.assertEqual(result.extraction_metadata["resolved_model"], "gpt-6-luna")
        self.assertEqual(result.extraction_metadata["resolved_tier"], 3)
        self.assertEqual(result.extraction_metadata["attempts"], 3)
        self.assertTrue(result.extraction_metadata["escalated"])
        self.assertFalse(result.extraction_metadata["used_fallback"])

    @patch("extract_info.services.client.chat.completions.parse")
    def test_fallback_return_unvalidated_recovers_ticket_when_all_tiers_fail_math(self, parse):
        from extract_info.services import (
            ExtractionFallbackConfig,
            ExtractionModelTier,
            extract_ticket_from_messages,
        )

        try:
            Ticket.model_validate(
                {
                    "items": [
                        {
                            "name": {"value": "Chorizo Chata Cerd", "source_text": "Chorizo", "confidence": 0.95},
                            "unit_price": {"value": 15.50, "source_text": "15.50", "confidence": 0.95},
                            "line_total": {"value": 15.60, "source_text": "15.60", "confidence": 0.95},
                            "quantity": {"value": 1.0, "source_text": "1.0", "confidence": 0.95},
                            "category": {"value": "groceries", "source_text": "Chorizo", "confidence": 0.9},
                        }
                    ],
                    "total": {"value": 15.50, "source_text": "15.50", "confidence": 0.95},
                }
            )
            self.fail("Expected math mismatch to raise ValidationError")
        except ValidationError as exc:
            math_error = exc

        tiers = (
            ExtractionModelTier("gpt-4o-mini", max_attempts=1),
            ExtractionModelTier("gpt-6-luna", max_attempts=1),
        )
        parse.side_effect = [math_error, math_error]

        result = extract_ticket_from_messages(
            [{"role": "user", "content": [{"type": "text", "text": "extract"}]}],
            tiers=tiers,
            fallback=ExtractionFallbackConfig(on_exhausted="return_unvalidated"),
        )

        self.assertEqual(result.items[0].name.value, "Chorizo Chata Cerd")
        self.assertEqual(result.items[0].line_total.value, 15.60)
        self.assertTrue(result.extraction_metadata["used_fallback"])
        self.assertEqual(result.extraction_metadata["resolved_model"], "gpt-6-luna")
        self.assertEqual(result.extraction_metadata["attempts"], 2)

    @patch("extract_info.services.client.chat.completions.parse")
    def test_escalates_on_low_confidence_when_configured(self, parse):
        from extract_info.services import (
            ExtractionFallbackConfig,
            ExtractionModelTier,
            extract_ticket_from_messages,
        )

        low_conf_ticket = Ticket(
            items=[
                Item(
                    name=TextExtractionField(value="LECHE", source_text="LECHE", confidence=0.55),
                    unit_price=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
                    line_total=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
                    quantity=QuantityExtractionField(value=1, source_text="1", confidence=0.95),
                    category=CategoryExtractionField(value="groceries", source_text="LECHE", confidence=0.8),
                )
            ],
            total=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
        )
        high_conf_ticket = self.ticket()
        tiers = (
            ExtractionModelTier("gpt-4o-mini", max_attempts=1),
            ExtractionModelTier("gpt-6-luna", max_attempts=1),
        )
        parse.side_effect = [self.response(low_conf_ticket), self.response(high_conf_ticket)]

        result = extract_ticket_from_messages(
            [{"role": "user", "content": [{"type": "text", "text": "extract"}]}],
            tiers=tiers,
            fallback=ExtractionFallbackConfig(escalate_on_low_confidence=True, min_confidence=0.80),
        )

        self.assertEqual(result, high_conf_ticket)
        self.assertEqual(result.extraction_metadata["resolved_model"], "gpt-6-luna")
        self.assertEqual(result.extraction_metadata["escalations"][0]["reason"], "low_confidence:0.55")

    @patch("extract_info.services.client.chat.completions.parse")
    def test_does_not_escalate_when_only_category_confidence_is_low(self, parse):
        from extract_info.services import (
            ExtractionFallbackConfig,
            ExtractionModelTier,
            extract_ticket_from_messages,
        )

        low_cat_ticket = Ticket(
            items=[
                Item(
                    name=TextExtractionField(value="LECHE", source_text="LECHE", confidence=0.95),
                    unit_price=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
                    line_total=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
                    quantity=QuantityExtractionField(value=1, source_text="1", confidence=0.95),
                    category=CategoryExtractionField(value="other", source_text="LECHE", confidence=0.35),
                )
            ],
            total=AmountExtractionField(value=42.5, source_text="$42.50", confidence=0.95),
        )
        tiers = (
            ExtractionModelTier("gpt-4o-mini", max_attempts=1),
            ExtractionModelTier("gpt-6-luna", max_attempts=1),
        )
        parse.return_value = self.response(low_cat_ticket)

        result = extract_ticket_from_messages(
            [{"role": "user", "content": [{"type": "text", "text": "extract"}]}],
            tiers=tiers,
            fallback=ExtractionFallbackConfig(escalate_on_low_confidence=True, min_confidence=0.80),
        )

        self.assertEqual(result, low_cat_ticket)
        self.assertEqual(result.extraction_metadata["resolved_model"], "gpt-4o-mini")
        self.assertEqual(result.extraction_metadata["escalations"], [])
        self.assertEqual(parse.call_count, 1)

    @patch("extract_info.services.client.chat.completions.parse")
    def test_extraction_logs_and_tracks_tokens_cost_and_attempt_history(self, parse):
        from extract_info.services import (
            ExtractionModelTier,
            extract_ticket_from_messages,
        )

        parsed_ticket = self.ticket()
        response_with_usage = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(parsed=parsed_ticket, refusal=None)
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=2000,
                completion_tokens=500,
                total_tokens=2500,
                prompt_tokens_details=SimpleNamespace(cached_tokens=100),
            ),
        )
        parse.return_value = response_with_usage

        with self.assertLogs("extract_info.services", level="INFO") as cm:
            result = extract_ticket_from_messages(
                [{"role": "user", "content": [{"type": "text", "text": "extract"}]}],
                tiers=(ExtractionModelTier("gpt-4o-mini", max_attempts=1),),
            )

        meta = result.extraction_metadata
        self.assertEqual(meta["prompt_tokens"], 2000)
        self.assertEqual(meta["completion_tokens"], 500)
        self.assertEqual(meta["total_tokens"], 2500)
        self.assertEqual(meta["cached_tokens"], 100)
        # gpt-4o-mini: 2000/1M * 0.15 + 500/1M * 0.60 = 0.0003 + 0.0003 = 0.0006
        self.assertAlmostEqual(meta["estimated_cost_usd"], 0.0006, places=6)
        self.assertEqual(len(meta["attempt_history"]), 1)
        self.assertEqual(meta["attempt_history"][0]["outcome"], "ok")
        joined_logs = "\n".join(cm.output)
        self.assertIn("Ticket extraction attempt 1 | tier=1/1 | model=gpt-4o-mini", joined_logs)
        self.assertIn("Ticket extraction complete | model=gpt-4o-mini", joined_logs)
        self.assertIn("tokens=2500 (in=2000, out=500)", joined_logs)
        self.assertIn("est_cost=$0.000600", joined_logs)

    @patch("extract_info.services.client.chat.completions.parse")
    def test_extract_receipt_text_does_not_retry_model_refusal(self, parse):
        from extract_info.services import extract_receipt_text

        parse.return_value = self.response(ticket=None, refusal="cannot process image")

        with tempfile.NamedTemporaryFile(suffix=".jpg") as image_file:
            image_file.write(b"receipt image bytes")
            image_file.flush()

            with self.assertRaises(ValueError):
                extract_receipt_text(image_file.name)

        self.assertEqual(parse.call_count, 1)


class ReceiptTaskFailureTests(TestCase):
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_mark_receipt_failed_uses_valid_failed_status(self, update_receipt):
        from extract_info.tasks import mark_receipt_failed

        mark_receipt_failed("receipt-id")

        update_receipt.assert_called_once_with("receipt-id", status="failed")


class ProcessFileTaskReviewIntegrationTests(TestCase):
    def ticket(self, *, category=None):
        item = SimpleNamespace(
            name={
                "value": "AMZN MX MARKETPLACE",
                "source_text": "AMZN MX MARKETPLACE 1,249.00",
                "confidence": 0.91,
            },
            unit_price={
                "value": 1249.00,
                "source_text": "AMZN MX MARKETPLACE 1,249.00",
                "confidence": 0.93,
            },
            line_total={
                "value": 1249.00,
                "source_text": "AMZN MX MARKETPLACE 1,249.00",
                "confidence": 0.93,
            },
            quantity={
                "value": 1,
                "source_text": "AMZN MX MARKETPLACE 1,249.00",
                "confidence": 0.95,
            },
        )
        if category is not None:
            item.category = {
                "value": category,
                "source_text": "AMZN MX MARKETPLACE",
                "confidence": 0.88,
            }
        return SimpleNamespace(items=[item])

    def application_result(self, status):
        return SimpleNamespace(
            status=status,
            total_amount=Decimal("1249.00"),
            validation=SimpleNamespace(issues=[{"code": "low_confidence"}] if status == "needs_review" else []),
        )

    def test_process_file_task_module_does_not_import_telegram_client(self):
        from extract_info import tasks

        self.assertFalse(hasattr(tasks, "Bot"))

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_applies_completed_extraction_and_schedules_notification(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = self.ticket()
        find_nearest_category.return_value = ("electronics", [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("completed")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        update_receipt.assert_called_once_with("receipt-id", status="processing")
        apply_extraction_result.assert_called_once()
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["receipt_id"], "receipt-id")
        self.assertEqual(kwargs["ticket"], extract_receipt_text.return_value)
        self.assertEqual(
            kwargs["items"],
            [
                ReceiptItemData(
                    name="AMZN MX MARKETPLACE",
                    unit_price=1249.00,
                    line_total=1249.00,
                    quantity=1,
                    category="electronics",
                    embedding=[0.1, 0.2],
                )
            ],
        )
        notify_delay.assert_called_once_with("receipt-id")

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_preserves_decimal_quantity_from_cant_column(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = SimpleNamespace(
            items=[
                SimpleNamespace(
                    name={
                        "value": "AGUACATE KG",
                        "source_text": "AGUACATE KG",
                        "confidence": 0.91,
                    },
                    unit_price={
                        "value": 39.80,
                        "source_text": "PRECIO 39.80",
                        "confidence": 0.93,
                    },
                    line_total={
                        "value": 21.69,
                        "source_text": "TOTAL 21.69",
                        "confidence": 0.93,
                    },
                    quantity={
                        "value": 0.545,
                        "source_text": "CANT 0.545",
                        "confidence": 0.95,
                    },
                    category={
                        "value": "produce",
                        "source_text": "AGUACATE KG",
                        "confidence": 0.90,
                    },
                )
            ]
        )
        find_nearest_category.return_value = ("produce", [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("completed")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["items"][0].quantity, Decimal("0.545"))
        self.assertEqual(kwargs["items"][0].line_total, 21.69)
        notify_delay.assert_called_once_with("receipt-id")

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_schedules_needs_review_notification(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = self.ticket()
        find_nearest_category.return_value = ("electronics", [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("needs_review")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        notify_delay.assert_called_once_with("receipt-id")

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category", side_effect=RuntimeError("embedding failed"))
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_routes_enrichment_failure_to_review(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = self.ticket(category="electronics")
        apply_extraction_result.return_value = self.application_result("needs_review")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        apply_extraction_result.assert_called_once()
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["ticket"], extract_receipt_text.return_value)
        self.assertEqual(kwargs["items"][0].category, "electronics")
        self.assertEqual(kwargs["items"][0].category_confidence, 0.88)
        notify_delay.assert_called_once_with("receipt-id")

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.categorize_item")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_does_not_let_historical_other_override_extracted_category(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        categorize_item,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = self.ticket(category="dairy")
        find_nearest_category.return_value = ("other", [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("completed")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        categorize_item.assert_not_called()
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["items"][0].category, "dairy")
        self.assertEqual(kwargs["items"][0].category_confidence, 0.88)
        self.assertEqual(kwargs["items"][0].embedding, [0.1, 0.2])
        notify_delay.assert_called_once_with("receipt-id")

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_assigns_calibrated_confidence_on_pgvector_match(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        ticket = self.ticket(category="other")
        ticket.items[0].category["confidence"] = 0.40
        extract_receipt_text.return_value = ticket
        find_nearest_category.return_value = ("dairy", [0.1, 0.2], 0.08)
        apply_extraction_result.return_value = self.application_result("completed")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["items"][0].category, "dairy")
        self.assertEqual(kwargs["items"][0].category_confidence, 0.92)
        self.assertEqual(kwargs["items"][0].embedding, [0.1, 0.2])

    @patch("extract_info.services.receipt_services.get_closest_match_receipt_item")
    @patch("extract_info.services.generate_embedding", return_value=[0.1, 0.2])
    def test_find_nearest_category_returns_distance_for_matches_and_none_for_misses(
        self,
        generate_embedding,
        get_closest_match,
    ):
        from extract_info.services import find_nearest_category

        get_closest_match.return_value = SimpleNamespace(
            category="dairy",
            name="LECHE",
            distance=0.12,
        )
        category, vector, distance = find_nearest_category("LECHE ENTERA")
        self.assertEqual(category, "dairy")
        self.assertEqual(vector, [0.1, 0.2])
        self.assertEqual(distance, 0.12)

        get_closest_match.return_value = SimpleNamespace(
            category="dairy",
            name="LECHE",
            distance=0.50,
        )
        category, vector, distance = find_nearest_category("CABLE USB")
        self.assertIsNone(category)
        self.assertEqual(vector, [0.1, 0.2])
        self.assertIsNone(distance)

    def test_cleanup_policy_preserves_local_uploads(self):
        from extract_info.tasks import should_cleanup_processed_file

        self.assertFalse(should_cleanup_processed_file("media/uploads/receipt.jpg"))

    def test_cleanup_policy_allows_temp_files(self):
        from extract_info.tasks import should_cleanup_processed_file

        self.assertTrue(should_cleanup_processed_file(os.path.join(tempfile.gettempdir(), "receipt.jpg")))

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.os.unlink")
    @patch("extract_info.tasks.os.path.exists", return_value=True)
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_preserves_local_upload_after_review_routing(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        path_exists,
        unlink,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = self.ticket()
        find_nearest_category.return_value = ("electronics", [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("needs_review")

        result = process_file_task.run("receipt-id", "media/uploads/receipt.jpg", "image")

        self.assertTrue(result)
        unlink.assert_not_called()
        notify_delay.assert_called_once_with("receipt-id")

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text", side_effect=RuntimeError("extract failed"))
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_failure_marks_receipt_failed_and_schedules_notification_without_task_retry(
        self,
        update_receipt,
        extract_receipt_text,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        with self.assertRaises(RuntimeError):
            process_file_task.run("receipt-id", "missing.jpg", "image")

        update_receipt.assert_any_call("receipt-id", status="processing")
        update_receipt.assert_any_call("receipt-id", status="failed")
        notify_delay.assert_called_once_with("receipt-id")
        self.assertEqual(getattr(process_file_task, "autoretry_for", ()), ())

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_reconciles_clipped_line_totals_before_applying(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = SimpleNamespace(
            total={"value": 71.28, "source_text": "CREDITO BANAMEX 71.28", "confidence": 0.95},
            items=[
                SimpleNamespace(
                    name={"value": "QUESO", "source_text": "QUESO", "confidence": 0.95},
                    unit_price={"value": 71.28, "source_text": "PRECIO 71.28", "confidence": 0.95},
                    line_total={"value": 71.20, "source_text": "71.2", "confidence": 0.90},
                    quantity={"value": 1, "source_text": "1", "confidence": 0.95},
                    category={"value": "dairy", "source_text": "QUESO", "confidence": 0.90},
                )
            ],
        )
        find_nearest_category.return_value = ("dairy", [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("completed")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["items"][0].line_total, 71.28)

    @patch("extract_info.tasks.notify_receipt_processed_task.delay")
    @patch("extract_info.tasks.extraction_review.apply_extraction_result")
    @patch("extract_info.tasks.extract_info_service.find_nearest_category")
    @patch("extract_info.tasks.extract_info_service.extract_receipt_text")
    @patch("extract_info.tasks.receipt_services.update_receipt")
    def test_process_file_task_preserves_negative_inline_discount_item_total(
        self,
        update_receipt,
        extract_receipt_text,
        find_nearest_category,
        apply_extraction_result,
        notify_delay,
    ):
        from extract_info.tasks import process_file_task

        extract_receipt_text.return_value = SimpleNamespace(
            total={"value": 114.31, "source_text": "TOTAL 114.31", "confidence": 0.95},
            items=[
                SimpleNamespace(
                    name={"value": "MANTEQUILLA", "source_text": "MANTEQUILLA 203.57 A", "confidence": 0.99},
                    is_discount=False,
                    unit_price={"value": 203.57, "source_text": "203.57 A", "confidence": 0.95},
                    line_total={"value": 203.57, "source_text": "203.57 A", "confidence": 0.99},
                    quantity={"value": 1, "source_text": "1", "confidence": 0.95},
                    category={"value": "dairy", "source_text": "MANTEQUILLA", "confidence": 0.95},
                ),
                SimpleNamespace(
                    name={"value": "CUPON DE DESCUENTO", "source_text": "CUPON DE DESCUENTO 89.26-A", "confidence": 0.99},
                    is_discount=True,
                    unit_price=None,
                    line_total={"value": -89.26, "source_text": "89.26-A", "confidence": 0.99},
                    quantity={"value": 1, "source_text": "CUPON DE DESCUENTO 89.26-A", "confidence": 0.85},
                    category={"value": "other", "source_text": "CUPON DE DESCUENTO", "confidence": 1.0},
                ),
            ],
        )
        find_nearest_category.return_value = (None, [0.1, 0.2])
        apply_extraction_result.return_value = self.application_result("completed")

        result = process_file_task.run("receipt-id", "missing.jpg", "image")

        self.assertTrue(result)
        _, kwargs = apply_extraction_result.call_args
        self.assertEqual(kwargs["items"][0].line_total, 203.57)
        self.assertFalse(kwargs["items"][0].is_discount)
        self.assertEqual(kwargs["items"][1].line_total, -89.26)
        self.assertTrue(kwargs["items"][1].is_discount)


class ReconcileClippedLineTotalsTests(TestCase):
    def test_keeps_printed_totals_when_printed_sum_balances_ticket_total(self):
        from extract_info.tasks import reconcile_clipped_line_totals

        items = [
            ReceiptItemData(name="ITEM A", unit_price=10.00, line_total=9.50, quantity=Decimal("1.000")),
            ReceiptItemData(name="ITEM B", unit_price=20.00, line_total=20.00, quantity=Decimal("1.000")),
        ]

        reconcile_clipped_line_totals(items, Decimal("29.50"))

        self.assertEqual([item.line_total for item in items], [9.50, 20.00])

    def test_adopts_computed_totals_when_computed_sum_matches_ticket_total(self):
        from extract_info.tasks import reconcile_clipped_line_totals

        items = [
            ReceiptItemData(name="ITEM A", unit_price=32.50, line_total=32.50, quantity=Decimal("2.000")),
            ReceiptItemData(name="COSTCO ROW", unit_price=None, line_total=100.00, quantity=Decimal("1.000")),
        ]

        reconcile_clipped_line_totals(items, Decimal("165.00"))

        self.assertEqual(items[0].line_total, 65.00)
        self.assertEqual(items[1].line_total, 100.00)

    def test_fixes_clipped_tenths_even_when_ticket_total_is_also_clipped(self):
        from extract_info.tasks import reconcile_clipped_line_totals

        items = [
            ReceiptItemData(name="ITEM 1", unit_price=71.28, line_total=71.20, quantity=Decimal("1.000")),
            ReceiptItemData(name="ITEM 2", unit_price=22.78, line_total=22.70, quantity=Decimal("1.000")),
            ReceiptItemData(name="ITEM 3", unit_price=23.37, line_total=23.30, quantity=Decimal("1.000")),
            ReceiptItemData(name="UNCLIPPED", unit_price=50.00, line_total=45.00, quantity=Decimal("1.000")),
        ]

        # Ticket total was clipped at margin to 162.00 instead of 162.43
        reconcile_clipped_line_totals(items, Decimal("162.00"))

        self.assertEqual(items[0].line_total, 71.28)
        self.assertEqual(items[1].line_total, 22.78)
        self.assertEqual(items[2].line_total, 23.37)
        # Large non-clipped discrepancy is not silently overwritten when total doesn't balance
        self.assertEqual(items[3].line_total, 45.00)


class InlineDiscountReviewValidationTests(TestCase):
    def test_parse_amounts_handles_trailing_minus_and_tax_code_flags(self):
        from receipt.extraction_review import parse_amounts_from_source_text

        self.assertEqual(parse_amounts_from_source_text("89.26-A"), [Decimal("-89.26")])
        self.assertEqual(parse_amounts_from_source_text("89.26 - A"), [Decimal("-89.26")])
        self.assertEqual(parse_amounts_from_source_text("CUPON DE DESCUENTO 89.26-A"), [Decimal("-89.26")])
        self.assertEqual(parse_amounts_from_source_text("45.54-K"), [Decimal("-45.54")])
        self.assertEqual(parse_amounts_from_source_text("118.00-"), [Decimal("-118.00")])
        self.assertEqual(parse_amounts_from_source_text("2.71 -"), [Decimal("-2.71")])
        self.assertEqual(parse_amounts_from_source_text("-32.00"), [Decimal("-32.00")])
        self.assertEqual(parse_amounts_from_source_text("203.57 A"), [Decimal("203.57")])
        self.assertEqual(parse_amounts_from_source_text("10.00 - Promo"), [Decimal("10.00")])

    def test_validate_discount_item_allows_unsigned_source_text_but_rejects_wrong_amount(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = {
            "store_name": {"value": "costco", "source_text": "COSTCO", "confidence": 0.99},
            "total": {"value": 114.31, "source_text": "TOTAL 114.31", "confidence": 0.99},
            "items": [
                {
                    "name": {"value": "MANTEQUILLA", "source_text": "MANTEQUILLA 203.57 A", "confidence": 0.99},
                    "is_discount": False,
                    "unit_price": {"value": 203.57, "source_text": "203.57 A", "confidence": 0.95},
                    "line_total": {"value": 203.57, "source_text": "203.57 A", "confidence": 0.99},
                    "quantity": {"value": 1, "source_text": "1", "confidence": 0.95},
                    "category": {"value": "dairy", "source_text": "MANTEQUILLA", "confidence": 0.95},
                },
                {
                    "name": {"value": "CUPON DE DESCUENTO", "source_text": "CUPON DE DESCUENTO", "confidence": 0.99},
                    "is_discount": True,
                    "unit_price": None,
                    "line_total": {"value": -89.26, "source_text": "89.26", "confidence": 0.99},
                    "quantity": {"value": 1, "source_text": "1", "confidence": 0.95},
                    "category": {"value": "other", "source_text": "CUPON DE DESCUENTO", "confidence": 1.0},
                },
            ],
        }
        result = validate_receipt_extraction(payload)
        self.assertFalse(result.requires_review, msg=f"Unexpected issues: {result.issues}")

        payload["items"][1]["line_total"]["source_text"] = "50.00"
        mismatch = validate_receipt_extraction(payload)
        self.assertTrue(any(i["code"] == "source_amount_mismatch" for i in mismatch.issues))

    def test_summary_discounts_populate_scalar_discount_and_skip_rollup_duplicates(self):
        from extract_info.data_models import DiscountLine
        from receipt.extraction_review import build_extraction_payload, validate_receipt_extraction
        from receipt.models import Category
        from receipt.views import _receipt_field_values

        costco_ticket = Ticket(
            store_name=TextExtractionField(value="costco", source_text="COSTCO", confidence=0.99),
            subtotal=AmountExtractionField(value=121.71, source_text="Sub-total 121.71", confidence=0.99),
            summary_discounts=[
                DiscountLine(
                    description=TextExtractionField(value="Descuento", source_text="Descuento", confidence=0.98),
                    amount=AmountExtractionField(value=2.71, source_text="2.71-", confidence=0.97),
                )
            ],
            total=AmountExtractionField(value=119.0, source_text="Total 119.00", confidence=0.99),
            items=[
                Item(
                    name=TextExtractionField(value="POLLO ROSTIZADO", source_text="555491 POLLO ROSTIZADO", confidence=0.99),
                    is_discount=False,
                    unit_price=AmountExtractionField(value=121.71, source_text="121.71 A", confidence=0.98),
                    line_total=AmountExtractionField(value=121.71, source_text="121.71 A", confidence=0.99),
                    quantity=QuantityExtractionField(value=1.0, source_text="1", confidence=0.95),
                    category=CategoryExtractionField(value=Category.MEAT, source_text="POLLO ROSTIZADO", confidence=0.98),
                )
            ],
        )

        payload = build_extraction_payload(costco_ticket)
        self.assertEqual(payload["discount"]["value"], "2.71")
        self.assertEqual(payload["discount"]["confidence"], 0.97)
        self.assertEqual(_receipt_field_values(payload)["discount"], "2.71")
        validation = validate_receipt_extraction(payload)
        self.assertFalse(validation.requires_review, msg=f"Unexpected issues: {validation.issues}")

        # Chedraui rollup: inline -118.00 AND matching summary_discounts 118.00 should NOT populate scalar discount
        chedraui_ticket = Ticket(
            store_name=TextExtractionField(value="chedraui", source_text="CHEDRAUI", confidence=0.99),
            summary_discounts=[
                DiscountLine(
                    description=TextExtractionField(value="DESCUENTO", source_text="DESCUENTO", confidence=0.95),
                    amount=AmountExtractionField(value=118.0, source_text="118.00", confidence=0.95),
                )
            ],
            total=AmountExtractionField(value=118.0, source_text="TOTAL 118.00", confidence=0.99),
            items=[
                Item(
                    name=TextExtractionField(value="Cereal Cheerios", source_text="4 Cereal Cheerios 236.00", confidence=0.99),
                    is_discount=False,
                    unit_price=AmountExtractionField(value=59.0, source_text="59.00", confidence=0.98),
                    line_total=AmountExtractionField(value=236.0, source_text="236.00", confidence=0.99),
                    quantity=QuantityExtractionField(value=4.0, source_text="4", confidence=0.98),
                    category=CategoryExtractionField(value=Category.GROCERIES, source_text="Cereal", confidence=0.98),
                ),
                Item(
                    name=TextExtractionField(value="4x2 - En Cereales", source_text="4x2 - En Cereales 118.00-", confidence=0.99),
                    is_discount=True,
                    unit_price=None,
                    line_total=AmountExtractionField(value=-118.0, source_text="118.00-", confidence=0.99),
                    quantity=QuantityExtractionField(value=1.0, source_text="1", confidence=0.95),
                    category=CategoryExtractionField(value=Category.OTHER, source_text="4x2", confidence=1.0),
                ),
            ],
        )
        chedraui_payload = build_extraction_payload(chedraui_ticket)
        self.assertNotIn("discount", chedraui_payload)
        self.assertEqual(_receipt_field_values(chedraui_payload)["discount"], "")

    def test_misclassified_costco_summary_discount_item_is_promoted_to_global_discount(self):
        from django.utils import timezone
        from receipt.extraction_review import apply_extraction_result
        from receipt.models import Category, Receipt

        receipt = Receipt.objects.create(
            user_id="costco-discount-promo-user",
            file_hash="costco-discount-promo-hash",
            purchase_date=timezone.now(),
            total_amount=Decimal("0.00"),
            status="processing",
        )
        ticket = SimpleNamespace(
            store_name={"value": "costco", "source_text": "COSTCO DE MEXICO", "confidence": 0.99},
            subtotal={"value": 121.71, "source_text": "Sub-total 121.71", "confidence": 0.99},
            total={"value": 119.00, "source_text": "Total 119.00", "confidence": 0.99},
            items=[
                SimpleNamespace(
                    name={"value": "POLLO ROSTIZADO", "source_text": "555491 POLLO ROSTIZADO", "confidence": 0.99},
                    is_discount=False,
                    unit_price={"value": 121.71, "source_text": "121.71 A", "confidence": 0.99},
                    line_total={"value": 121.71, "source_text": "121.71 A", "confidence": 0.99},
                    quantity={"value": 1, "source_text": "1", "confidence": 0.99},
                    category={"value": Category.MEAT, "source_text": "POLLO ROSTIZADO", "confidence": 0.99},
                ),
                SimpleNamespace(
                    name={"value": "Desc. (Descuento)", "source_text": "Descuento", "confidence": 0.95},
                    is_discount=True,
                    unit_price=None,
                    line_total={"value": -2.71, "source_text": "2.71", "confidence": 0.95},
                    quantity={"value": 1, "source_text": "1", "confidence": 0.95},
                    category={"value": Category.OTHER, "source_text": "Descuento", "confidence": 1.0},
                ),
            ],
        )
        items = [
            ReceiptItemData(
                name="POLLO ROSTIZADO",
                unit_price=121.71,
                line_total=121.71,
                quantity=Decimal("1.000"),
                category=Category.MEAT,
                category_confidence=0.99,
                is_discount=False,
            ),
            ReceiptItemData(
                name="Desc. (Descuento)",
                unit_price=None,
                line_total=-2.71,
                quantity=Decimal("1.000"),
                category=Category.OTHER,
                category_confidence=1.0,
                is_discount=True,
            ),
        ]

        result = apply_extraction_result(str(receipt.receipt_id), ticket, items)

        receipt.refresh_from_db()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.validation.issues, [])
        self.assertEqual(result.item_count, 1)
        self.assertEqual(receipt.discount_amount, Decimal("2.71"))
        self.assertEqual(receipt.items.count(), 1)
        self.assertEqual(receipt.items.first().name, "POLLO ROSTIZADO")
        applied = receipt.extraction_result["applied_payload"]
        self.assertEqual(len(applied["items"]), 1)
        self.assertEqual(applied["discount"]["value"], "2.71")

    def test_validate_receipt_extraction_accepts_costco_inline_discount_and_reconciles_sum(self):
        from receipt.extraction_review import validate_receipt_extraction

        payload = {
            "store_name": {"value": "costco", "source_text": "COSTCO", "confidence": 0.99},
            "total": {"value": 114.31, "source_text": "TOTAL 114.31", "confidence": 0.99},
            "items": [
                {
                    "name": {"value": "MANTEQUILLA", "source_text": "MANTEQUILLA 203.57 A", "confidence": 0.99},
                    "is_discount": False,
                    "unit_price": {"value": 203.57, "source_text": "203.57 A", "confidence": 0.95},
                    "line_total": {"value": 203.57, "source_text": "203.57 A", "confidence": 0.99},
                    "quantity": {"value": 1, "source_text": "1", "confidence": 0.95},
                    "category": {"value": "dairy", "source_text": "MANTEQUILLA", "confidence": 0.95},
                },
                {
                    "name": {"value": "CUPON DE DESCUENTO", "source_text": "CUPON DE DESCUENTO 89.26-A", "confidence": 0.99},
                    "is_discount": True,
                    "unit_price": None,
                    "line_total": {"value": -89.26, "source_text": "89.26-A", "confidence": 0.99},
                    "quantity": {"value": 1, "source_text": "CUPON DE DESCUENTO 89.26-A", "confidence": 0.85},
                    "category": {"value": "other", "source_text": "CUPON DE DESCUENTO", "confidence": 1.0},
                },
            ],
        }

        result = validate_receipt_extraction(payload)
        self.assertFalse(result.requires_review, msg=f"Unexpected issues: {result.issues}")
        self.assertEqual(result.issues, [])

    def test_validate_receipt_extraction_rejects_non_negative_discount_and_non_positive_regular_item(self):
        from receipt.extraction_review import validate_receipt_extraction

        bad_discount_payload = {
            "store_name": {"value": "costco", "source_text": "COSTCO", "confidence": 0.99},
            "total": {"value": 100.00, "source_text": "TOTAL 100.00", "confidence": 0.99},
            "items": [
                {
                    "name": {"value": "CUPON DE DESCUENTO", "source_text": "CUPON 0.00", "confidence": 0.99},
                    "is_discount": True,
                    "unit_price": None,
                    "line_total": {"value": 0.00, "source_text": "0.00", "confidence": 0.99},
                    "quantity": {"value": 1, "source_text": "1", "confidence": 0.95},
                    "category": {"value": "other", "source_text": "CUPON", "confidence": 1.0},
                },
            ],
        }
        res_disc = validate_receipt_extraction(bad_discount_payload)
        self.assertTrue(any(i["code"] == "invalid_amount" for i in res_disc.issues))
