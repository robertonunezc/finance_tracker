from copy import deepcopy
from decimal import Decimal
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openai import OpenAI

from bank_statement.dataclasses import statement_to_payload
from bank_statement.tests.fixtures import CARD_TEXT, card_statement
from bank_statement.tests.pdf_fixtures import add_raster_image, write_pdf
from extract_info.bank_statement import (
    APIExtractionError, IncompleteResponseError, InvalidResponseError,
    RefusalError, UnsupportedPDFError, extract_bank_statement,
)
from extract_info.bank_statement.pdf import read_pdf_source


def wire_payloads():
    statement, _ = card_statement()
    payload = statement_to_payload(statement)
    header = {name: {"value": payload[name]["value"], "evidence": payload[name]["evidence"]}
              for name in ("bank_name", "account_type", "account_identifier", "currency", "period_start", "period_end", "opening_balance", "closing_balance", "total_increases", "total_decreases", "no_activity")}
    header.update(account_count=1, balance_basis="credit_posted_balance", transaction_order="unknown")
    rows = []
    for original in payload["transactions"]:
        row = {name: {"value": original[name]["value"], "evidence": original[name]["evidence"]}
               for name in ("date", "posting_date", "description", "amount", "effect", "running_balance", "reference")}
        row.update(source=original["source"], entry_type="posted")
        rows.append(row)
    return header, {"page_number": 1, "rows": rows}


def completion(content=None, *, refusal=None, finish_reason="stop"):
    return {"id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": finish_reason,
                         "message": {"role": "assistant", "content": json.dumps(content) if content is not None else None, "refusal": refusal}}]}


class BankStatementExtractionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "statement.pdf"
        write_pdf(self.path, [CARD_TEXT])
        self.requests = []

    def client(self, handler=None):
        header, rows = wire_payloads()

        def transport(request):
            payload = json.loads(request.content)
            self.requests.append(payload)
            if handler:
                response = handler(payload, len(self.requests))
                if response is not None:
                    return response
            schema = payload["response_format"]["json_schema"]["name"]
            result = header if schema == "StatementHeader" else rows
            return httpx.Response(200, json=completion(result))

        http = httpx.Client(transport=httpx.MockTransport(transport))
        client = OpenAI(api_key="test-key", http_client=http)
        self.addCleanup(client.close)
        return client

    def test_pdf_and_structured_output_become_provider_independent_data(self):
        result = extract_bank_statement(str(self.path), client=self.client())
        self.assertEqual(result.statement.transactions[0].amount.value, Decimal("2000.00"))
        self.assertEqual(result.statement.period_start.value.isoformat(), "2026-10-01")
        self.assertIn("TIENDA CARGO 2000.00", result.source.pages[0].text)
        self.assertEqual(result.statement.processed_pages, (1,))
        self.assertEqual(len(result.raw_extraction["pages"]), 1)

    def test_response_with_extra_or_missing_fields_fails_once_without_schema_repair(self):
        def malformed(payload, count):
            return httpx.Response(200, json=completion({"unexpected": "field"}))
        with self.assertRaises(InvalidResponseError):
            extract_bank_statement(str(self.path), client=self.client(malformed))
        self.assertEqual(len(self.requests), 1)

    def test_refusal_is_not_retried_or_converted_into_empty_transactions(self):
        with self.assertRaises(RefusalError):
            extract_bank_statement(str(self.path), client=self.client(lambda *_: httpx.Response(200, json=completion(refusal="refused"))))
        self.assertEqual(len(self.requests), 1)

    def test_truncated_output_is_not_accepted(self):
        with self.assertRaises(IncompleteResponseError):
            extract_bank_statement(str(self.path), client=self.client(lambda *_: httpx.Response(200, json=completion({}, finish_reason="length"))))
        self.assertEqual(len(self.requests), 1)

    @patch("openai._base_client.time.sleep")
    def test_transient_errors_get_three_retries_then_fail(self, sleep):
        with self.assertRaises(APIExtractionError):
            extract_bank_statement(str(self.path), client=self.client(lambda *_: httpx.Response(503, json={"error": {"message": "temporary"}})))
        self.assertEqual(len(self.requests), 4)

    @patch("openai._base_client.time.sleep")
    def test_a_transient_error_can_recover_within_the_same_retry_budget(self, sleep):
        def transient(payload, count):
            if count <= 3:
                return httpx.Response(429, json={"error": {"message": "rate limit"}})
        result = extract_bank_statement(str(self.path), client=self.client(transient))
        self.assertEqual(len(result.statement.transactions), 2)
        self.assertEqual(len(self.requests), 5)  # Four header attempts, then one page.

    def test_authentication_errors_are_not_retried(self):
        with self.assertRaises(APIExtractionError):
            extract_bank_statement(str(self.path), client=self.client(lambda *_: httpx.Response(401, json={"error": {"message": "invalid key"}})))
        self.assertEqual(len(self.requests), 1)

    def test_all_pages_are_extracted_and_adjacent_context_is_not_imported_twice(self):
        write_pdf(self.path, [CARD_TEXT, "INFORMACION ADICIONAL"])
        def second_page(payload, count):
            if "TARGET_PAGE=2" in payload["messages"][-1]["content"]:
                return httpx.Response(200, json=completion({"page_number": 2, "rows": []}))
        result = extract_bank_statement(str(self.path), client=self.client(second_page))
        self.assertEqual(result.statement.processed_pages, (1, 2))
        self.assertEqual(len(result.statement.transactions), 2)
        self.assertEqual(len(self.requests), 3)

    def test_a_response_for_the_wrong_page_fails_the_whole_extraction(self):
        _, rows = wire_payloads()
        rows["page_number"] = 2
        def wrong_page(payload, count):
            if count > 1:
                return httpx.Response(200, json=completion(rows))
        with self.assertRaises(InvalidResponseError):
            extract_bank_statement(str(self.path), client=self.client(wrong_page))

    def test_future_installments_are_retained_in_raw_output_but_not_imported(self):
        _, rows = wire_payloads()
        future = deepcopy(rows["rows"][0])
        future["entry_type"] = "future_installment"
        rows["rows"].append(future)
        def installments(payload, count):
            if count > 1:
                return httpx.Response(200, json=completion(rows))
        result = extract_bank_statement(str(self.path), client=self.client(installments))
        self.assertEqual(len(result.statement.transactions), 2)
        self.assertEqual(len(result.raw_extraction["pages"][0]["rows"]), 3)

    def test_unreadable_or_encrypted_pages_fail_before_openai(self):
        for pages, password in [([""], None), ([CARD_TEXT, ""], None), ([CARD_TEXT], "secret")]:
            with self.subTest(pages=pages, password=password):
                write_pdf(self.path, pages, password=password)
                with self.assertRaises(UnsupportedPDFError):
                    extract_bank_statement(str(self.path), client=self.client())
        self.assertEqual(self.requests, [])

    def test_pdf_limits_reject_instead_of_silently_truncating(self):
        for limits in [{"max_file_bytes": 10}, {"max_pages": 0}, {"max_characters": 10}]:
            with self.subTest(limits=limits), self.assertRaises(UnsupportedPDFError):
                read_pdf_source(str(self.path), **limits)

    def test_transaction_limit_fails_clearly_instead_of_truncating_rows(self):
        with patch.dict(os.environ, {"BANK_STATEMENT_MAX_TRANSACTIONS": "1"}):
            with self.assertRaises(UnsupportedPDFError):
                extract_bank_statement(str(self.path), client=self.client())

    def test_large_scan_with_only_selectable_page_number_is_rejected(self):
        write_pdf(self.path, ["Page 2 of 2"])
        add_raster_image(self.path)
        with self.assertRaises(UnsupportedPDFError):
            read_pdf_source(str(self.path))

    def test_large_scan_nested_inside_a_form_is_also_rejected(self):
        write_pdf(self.path, ["Page 2 of 2"])
        add_raster_image(self.path, wrap_in_form=True)
        with self.assertRaises(UnsupportedPDFError):
            read_pdf_source(str(self.path))

    def test_small_bank_logo_does_not_reject_readable_transaction_text(self):
        add_raster_image(self.path, box=(500, 745, 60, 30))
        self.assertIn("TIENDA CARGO 2000.00", read_pdf_source(str(self.path)).pages[0].text)

    def test_background_image_with_a_readable_text_layer_is_supported(self):
        add_raster_image(self.path, box=(20, 100, 560, 680))
        self.assertIn("TIENDA CARGO 2000.00", read_pdf_source(str(self.path)).pages[0].text)
