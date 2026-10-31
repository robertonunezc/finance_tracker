"""Deterministic statement checks. No provider, Django, file, or network I/O."""

from datetime import date
from decimal import Decimal
import re

from bank_statement.dataclasses import (
    Evidence,
    ExtractedValue,
    SourceDocument,
    StatementData,
    ValidationIssue,
    ValidationResult,
)

TOLERANCE = Decimal("0.01")
BALANCE_BASES = {"credit_card": "credit_posted_balance", "debit": "debit_funds"}


def _normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


def _valid_money(value, *, positive=False):
    return (
        isinstance(value, Decimal)
        and value.is_finite()
        and value.as_tuple().exponent >= -2
        and abs(value) < Decimal("10000000000000000")
        and (not positive or value > 0)
    )


def _source_slice(evidence: Evidence, pages):
    page = pages.get(evidence.page)
    if page is None:
        return None
    lines = page.text.splitlines()
    if not 1 <= evidence.start_line <= evidence.end_line <= len(lines):
        return None
    return "\n".join(lines[evidence.start_line - 1:evidence.end_line])


def _source_amounts(text):
    # Numeric signs are retained for balances. Transaction magnitudes are
    # compared absolutely because the bank's debit/credit column supplies effect.
    pattern = r"(?<![\w.])\(?[-−]?\s*\$?\s*\d+(?:,\d{3})*(?:\.\d{1,2})?\)?-?(?![\w.])"
    for token in re.findall(pattern, text):
        negative = "(" in token or "-" in token or "−" in token
        digits = re.sub(r"[^\d.]", "", token)
        if digits:
            yield Decimal(digits) * (-1 if negative else 1)


def validate_bank_statement(statement: StatementData, source: SourceDocument) -> ValidationResult:
    issues = []
    checks = {}
    pages = {page.number: page for page in source.pages}

    def issue(code, path, message, severity="blocking", evidence=None):
        issues.append(ValidationIssue(code, severity, path, message, evidence))

    def check_value(path, extracted, *, required=False, money=False, positive=False):
        item = extracted.value
        if item is None or (isinstance(item, str) and not item.strip()):
            if required:
                issue("missing_" + path.rsplit(".", 1)[-1], path, "This value is required.")
            return False
        if money and not _valid_money(item, positive=positive):
            issue("invalid_amount", path, "Use a finite amount with at most two decimal places and a valid magnitude.")
            return False
        if extracted.origin == "manual":
            return True
        evidence = extracted.evidence
        if not evidence or not evidence.text.strip():
            issue("missing_evidence", path, "The extracted value needs source evidence.")
            return True
        actual = _source_slice(evidence, pages)
        if actual is None or _normalize(evidence.text) not in _normalize(actual):
            issue("evidence_not_found", path, "Quoted evidence is absent from the referenced PDF lines.", evidence=evidence)
        elif money:
            candidates = tuple(_source_amounts(evidence.text))
            supported = any((abs(amount) == item if positive else amount == item) for amount in candidates)
            if not supported:
                issue("amount_not_in_source", path, "The amount does not match its source evidence.", evidence=evidence)
        elif path == "bank_name" or path.endswith(".description"):
            if not isinstance(item, str) or _normalize(item) not in _normalize(evidence.text):
                issue("text_not_in_source", path, "The extracted text does not occur in its source evidence.", evidence=evidence)
        return True

    check_value("bank_name", statement.bank_name, required=True)
    check_value("account_type", statement.account_type, required=True)
    check_value("currency", statement.currency, required=True)
    if statement.account_type.value not in BALANCE_BASES:
        issue("unsupported_account_type", "account_type", "Choose credit_card or debit.")
    if statement.currency.value != "MXN":
        issue("unsupported_currency", "currency", "Only an MXN ledger is supported.")
    if statement.account_count != 1:
        issue("multiple_accounts", "account_count", "Upload one account per PDF.")
    for name in ("account_identifier", "no_activity"):
        check_value(name, getattr(statement, name))
    for name in ("period_start", "period_end"):
        extracted = getattr(statement, name)
        if check_value(name, extracted, required=True) and not isinstance(extracted.value, date):
            issue("invalid_date", name, "Use a valid calendar date.")
    valid_period = isinstance(statement.period_start.value, date) and isinstance(statement.period_end.value, date)
    if valid_period and statement.period_start.value > statement.period_end.value:
        issue("invalid_period", "period_start", "Statement start must not follow its end.")
        valid_period = False

    page_numbers = [page.number for page in source.pages]
    if (not pages or len(pages) != len(page_numbers)
            or len(set(statement.processed_pages)) != len(statement.processed_pages)
            or set(statement.processed_pages) != set(pages)):
        issue("page_coverage", "processed_pages", "Every source page must be processed exactly once.")
    checks["page_coverage"] = "failed" if any(item.code == "page_coverage" for item in issues) else "passed"

    for name in ("opening_balance", "closing_balance", "total_increases", "total_decreases"):
        check_value(name, getattr(statement, name), money=True)

    if not statement.transactions and statement.no_activity.value is not True:
        issue("missing_transactions", "transactions", "No transactions were extracted and the source does not confirm no activity.")
    if statement.transactions and statement.no_activity.value is True:
        issue("no_activity_conflict", "no_activity", "A no-activity statement cannot contain posted movements.")

    anchors = set()
    increases = Decimal("0.00")
    decreases = Decimal("0.00")
    movements_complete = True
    signed_rows = []
    for index, row in enumerate(statement.transactions):
        path = f"transactions[{index}]"
        if row.entry_type != "posted":
            issue("non_posted_movement", path, "Future installments and informational summaries are not posted movements.")
        if row.source:
            anchor = (row.source.page, row.source.start_line, row.source.end_line)
            if anchor in anchors:
                issue("duplicate_source_row", path, "The same source row was extracted more than once.")
            anchors.add(anchor)
            actual = _source_slice(row.source, pages)
            if actual is None or not row.source.text.strip() or _normalize(row.source.text) not in _normalize(actual):
                issue("evidence_not_found", path + ".source", "Transaction source row is not present in the PDF.")
        elif not all(getattr(row, name).origin == "manual" for name in ("description", "amount", "effect")):
            issue("missing_evidence", path + ".source", "The transaction needs a source row.")
        else:
            issue("manual_transaction", path, "This row was added by the reviewer.", "warning")

        if row.date.value is None and row.posting_date.value is None:
            issue("missing_date", path + ".date", "A transaction or posting date is required.")
        for name in ("date", "posting_date"):
            extracted = getattr(row, name)
            if check_value(path + "." + name, extracted) and not isinstance(extracted.value, date):
                issue("invalid_date", path + "." + name, "Use a valid calendar date.")
        effective_date = row.posting_date.value or row.date.value
        if valid_period and isinstance(effective_date, date) and not statement.period_start.value <= effective_date <= statement.period_end.value:
            issue("date_outside_period", path + ".date", "Review this date outside the statement period.", "warning")
        check_value(path + ".description", row.description, required=True)
        amount_valid = check_value(path + ".amount", row.amount, required=True, money=True, positive=True)
        check_value(path + ".effect", row.effect, required=True)
        check_value(path + ".running_balance", row.running_balance, money=True)
        check_value(path + ".reference", row.reference)
        if row.effect.value not in {"increase", "decrease"}:
            issue("invalid_effect", path + ".effect", "Indicate whether the movement increases or decreases the balance.")
        if amount_valid and row.effect.value in {"increase", "decrease"}:
            signed = row.amount.value if row.effect.value == "increase" else -row.amount.value
            signed_rows.append((index, row, signed))
            if signed > 0:
                increases += signed
            else:
                decreases -= signed
        else:
            movements_complete = False

    if not statement.transactions and statement.no_activity.value is True:
        # A no-activity flag must have evidence; it cannot be inferred from an
        # accidentally empty list. Grounding above records any missing evidence.
        if not statement.no_activity.evidence and statement.no_activity.origin != "manual":
            movements_complete = False

    basis_valid = statement.balance_basis == BALANCE_BASES.get(statement.account_type.value)
    can_reconcile = (
        basis_valid and movements_complete
        and _valid_money(statement.opening_balance.value)
        and _valid_money(statement.closing_balance.value)
    )
    if can_reconcile:
        expected = statement.opening_balance.value + increases - decreases
        if abs(expected - statement.closing_balance.value) > TOLERANCE:
            issue("balance_mismatch", "closing_balance", f"Movements imply {expected:.2f}; closing balance is {statement.closing_balance.value:.2f}.")
            checks["balance_reconciliation"] = "failed"
        else:
            checks["balance_reconciliation"] = "passed"
    else:
        issue("balance_not_verified", "closing_balance", "There is insufficient comparable information to verify the closing balance.", "warning")
        checks["balance_reconciliation"] = "not_verifiable"

    for name, expected in (("total_increases", increases), ("total_decreases", decreases)):
        printed = getattr(statement, name).value
        if movements_complete and _valid_money(printed):
            if abs(printed - expected) > TOLERANCE:
                issue("activity_total_mismatch", name, f"Movements total {expected:.2f}; the printed total is {printed:.2f}.")
            checks[name] = "failed" if abs(printed - expected) > TOLERANCE else "passed"
        else:
            checks[name] = "not_verifiable"

    if any(row.running_balance.value is not None for row in statement.transactions):
        if can_reconcile and statement.transaction_order in {"ascending", "descending"}:
            ordered = signed_rows if statement.transaction_order == "ascending" else reversed(signed_rows)
            running = statement.opening_balance.value
            for index, row, signed in ordered:
                running += signed
                if _valid_money(row.running_balance.value) and abs(running - row.running_balance.value) > TOLERANCE:
                    issue("running_balance_mismatch", f"transactions[{index}].running_balance", f"Expected running balance {running:.2f}.")
            checks["running_balances"] = "failed" if any(item.code == "running_balance_mismatch" for item in issues) else "passed"
        else:
            issue("running_balance_not_verified", "transactions", "Running-balance ordering or basis is not established.", "warning")
            checks["running_balances"] = "not_verifiable"

    checks["required_data"] = "failed" if any(item.severity == "blocking" for item in issues) else "passed"
    return ValidationResult(tuple(issues), checks)
