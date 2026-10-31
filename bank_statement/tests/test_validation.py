from dataclasses import replace
from datetime import date
from decimal import Decimal
import unittest

from bank_statement.dataclasses import (
    ExtractedValue,
    SourceDocument,
    SourcePage,
    statement_from_payload,
    statement_to_payload,
)
from bank_statement.tests.fixtures import card_statement, evidence, value
from bank_statement.validation import validate_bank_statement


class BankStatementValidationTests(unittest.TestCase):
    def codes(self, result, severity=None):
        return {issue.code for issue in result.issues if severity is None or issue.severity == severity}

    def test_credit_card_charges_increase_debt_and_payments_decrease_it(self):
        statement, source = card_statement()
        result = validate_bank_statement(statement, source)
        self.assertFalse(result.has_blocking_issues, result.issues)
        self.assertEqual(result.checks["balance_reconciliation"], "passed")

    def test_debit_deposits_and_purchases_use_funds_balance(self):
        statement, source = card_statement()
        # These same source-supported magnitudes reconcile as 10000+2000-3000=9000
        # for funds as well; description keywords do not dictate the sign.
        statement = replace(statement, account_type=value("debit", 1), balance_basis="debit_funds")
        result = validate_bank_statement(statement, source)
        self.assertFalse(result.has_blocking_issues, result.issues)
        self.assertEqual(result.checks["balance_reconciliation"], "passed")

    def test_a_real_balance_mismatch_blocks_approval(self):
        statement, source = card_statement()
        statement = replace(statement, closing_balance=ExtractedValue(Decimal("9500.00"), origin="manual"))
        result = validate_bank_statement(statement, source)
        self.assertIn("balance_mismatch", self.codes(result, "blocking"))

    def test_missing_balances_are_unverified_rather_than_failed(self):
        statement, source = card_statement()
        statement = replace(statement, opening_balance=ExtractedValue(None), closing_balance=ExtractedValue(None))
        result = validate_bank_statement(statement, source)
        self.assertFalse(result.has_blocking_issues, result.issues)
        self.assertIn("balance_not_verified", self.codes(result, "warning"))
        self.assertEqual(result.checks["balance_reconciliation"], "not_verifiable")

    def test_credit_limit_or_unknown_basis_is_not_used_as_closing_debt(self):
        statement, source = card_statement()
        result = validate_bank_statement(replace(statement, balance_basis="unknown"), source)
        self.assertIn("balance_not_verified", self.codes(result, "warning"))
        self.assertNotIn("balance_mismatch", self.codes(result))

    def test_missing_transaction_fields_remain_missing_and_block(self):
        statement, source = card_statement()
        row = replace(statement.transactions[0], amount=ExtractedValue(None), date=ExtractedValue(None))
        result = validate_bank_statement(replace(statement, transactions=(row, statement.transactions[1])), source)
        self.assertIn("missing_amount", self.codes(result, "blocking"))
        self.assertIn("missing_date", self.codes(result, "blocking"))
        self.assertIsNone(row.amount.value)

    def test_invalid_money_is_rejected_without_crashing_or_rounding(self):
        statement, source = card_statement()
        for amount in [Decimal("NaN"), Decimal("Infinity"), Decimal("1.001"), Decimal("-1.00"), Decimal("0")]:
            with self.subTest(amount=amount):
                row = replace(statement.transactions[0], amount=ExtractedValue(amount, origin="manual"))
                result = validate_bank_statement(replace(statement, transactions=(row,)), source)
                self.assertIn("invalid_amount", self.codes(result, "blocking"))

    def test_wrong_currency_and_reversed_period_block(self):
        statement, source = card_statement()
        statement = replace(statement, currency=value("USD", 1), period_start=value(date(2026, 11, 1), 2))
        result = validate_bank_statement(statement, source)
        self.assertIn("unsupported_currency", self.codes(result, "blocking"))
        self.assertIn("invalid_period", self.codes(result, "blocking"))

    def test_out_of_period_date_warns_but_is_not_silently_changed(self):
        statement, source = card_statement()
        row = replace(statement.transactions[0], date=ExtractedValue(date(2026, 9, 30), origin="manual"))
        result = validate_bank_statement(replace(statement, transactions=(row, statement.transactions[1])), source)
        self.assertIn("date_outside_period", self.codes(result, "warning"))
        self.assertEqual(row.date.value, date(2026, 9, 30))

    def test_invented_evidence_and_unsupported_amount_block(self):
        statement, source = card_statement()
        for amount in [ExtractedValue(Decimal("2000"), replace(evidence(4), text="INVENTED 2000.00")), value(Decimal("2500"), 4)]:
            with self.subTest(amount=amount):
                row = replace(statement.transactions[0], amount=amount)
                result = validate_bank_statement(replace(statement, transactions=(row, statement.transactions[1])), source)
                self.assertTrue({"evidence_not_found", "amount_not_in_source"} & self.codes(result, "blocking"))

    def test_unprocessed_pdf_page_blocks(self):
        statement, source = card_statement()
        source = SourceDocument((*source.pages, SourcePage(2, "Informacion adicional")))
        self.assertIn("page_coverage", self.codes(validate_bank_statement(statement, source), "blocking"))

    def test_reused_source_row_blocks_even_if_values_differ(self):
        statement, source = card_statement()
        statement = replace(statement, transactions=(statement.transactions[0], statement.transactions[0]))
        self.assertIn("duplicate_source_row", self.codes(validate_bank_statement(statement, source), "blocking"))

    def test_identical_purchases_on_distinct_rows_are_retained(self):
        statement, source = card_statement()
        repeated_text = source.pages[0].text + "\n2026-10-05 TIENDA CARGO 2000.00"
        source = SourceDocument((SourcePage(1, repeated_text),))
        row = statement.transactions[0]
        duplicate = replace(row, source=evidence(8, source_text=repeated_text), date=replace(row.date, evidence=evidence(8, source_text=repeated_text)), description=replace(row.description, evidence=evidence(8, source_text=repeated_text)), amount=replace(row.amount, evidence=evidence(8, source_text=repeated_text)), effect=replace(row.effect, evidence=evidence(8, source_text=repeated_text)))
        statement = replace(statement, transactions=(row, duplicate), opening_balance=ExtractedValue(None), closing_balance=ExtractedValue(None), total_increases=ExtractedValue(None), total_decreases=ExtractedValue(None))
        result = validate_bank_statement(statement, source)
        self.assertNotIn("duplicate_source_row", self.codes(result))
        self.assertEqual(len(statement.transactions), 2)

    def test_empty_extraction_needs_explicit_no_activity_evidence(self):
        statement, source = card_statement()
        result = validate_bank_statement(replace(statement, transactions=()), source)
        self.assertIn("missing_transactions", self.codes(result, "blocking"))

    def test_printed_activity_total_must_match_the_extracted_movements(self):
        statement, source = card_statement()
        statement = replace(statement, total_increases=ExtractedValue(Decimal("2100.00"), origin="manual"))
        self.assertIn("activity_total_mismatch", self.codes(validate_bank_statement(statement, source), "blocking"))

    def test_running_balances_are_checked_when_source_order_is_explicit(self):
        statement, source = card_statement()
        row = replace(statement.transactions[0], running_balance=ExtractedValue(Decimal("11500.00"), origin="manual"))
        statement = replace(statement, transactions=(row, statement.transactions[1]), transaction_order="ascending")
        self.assertIn("running_balance_mismatch", self.codes(validate_bank_statement(statement, source), "blocking"))

    def test_invented_description_cannot_borrow_a_real_amount_row_as_evidence(self):
        statement, source = card_statement()
        row = replace(statement.transactions[0], description=value("INVENTED MERCHANT", 4))
        result = validate_bank_statement(replace(statement, transactions=(row, statement.transactions[1])), source)
        self.assertIn("text_not_in_source", self.codes(result, "blocking"))

    def test_claiming_no_activity_while_returning_transactions_blocks(self):
        statement, source = card_statement()
        statement = replace(statement, no_activity=ExtractedValue(True, origin="manual"))
        self.assertIn("no_activity_conflict", self.codes(validate_bank_statement(statement, source), "blocking"))

    def test_explicitly_supported_zero_activity_statement_can_be_reviewed(self):
        statement, source = card_statement()
        text = "\n".join([
            source.pages[0].text.splitlines()[0],
            source.pages[0].text.splitlines()[1],
            "SALDO ANTERIOR 0.00", "SIN MOVIMIENTOS", "INFORMACION",
            "SALDO AL CORTE 0.00", "TOTAL CARGOS 0.00 ABONOS 0.00",
        ])
        statement = replace(statement, transactions=(),
            opening_balance=value(Decimal("0.00"), 3, source_text=text),
            closing_balance=value(Decimal("0.00"), 6, source_text=text),
            total_increases=value(Decimal("0.00"), 7, source_text=text),
            total_decreases=value(Decimal("0.00"), 7, source_text=text),
            no_activity=value(True, 4, source_text=text))
        result = validate_bank_statement(statement, SourceDocument((SourcePage(1, text),)))
        self.assertFalse(result.has_blocking_issues, result.issues)

    def test_future_installment_rows_are_not_accepted_as_posted_movements(self):
        statement, source = card_statement()
        row = replace(statement.transactions[0], entry_type="future_installment")
        result = validate_bank_statement(replace(statement, transactions=(row, statement.transactions[1])), source)
        self.assertIn("non_posted_movement", self.codes(result, "blocking"))

    def test_domain_payload_round_trip_preserves_exact_money_dates_and_source(self):
        statement, source = card_statement()
        payload = statement_to_payload(statement)
        self.assertEqual(payload["transactions"][0]["amount"]["value"], "2000.00")
        self.assertEqual(payload["period_start"]["value"], "2026-10-01")
        self.assertEqual(statement_from_payload(payload), statement)
        self.assertEqual(source.pages[0].number, 1)
