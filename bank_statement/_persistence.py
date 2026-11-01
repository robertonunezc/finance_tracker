"""Private database projection and context checks for the business module."""

from dataclasses import asdict
import re

from bank_statement.dataclasses import ValidationIssue, ValidationResult
from bank_statement.models import BankStatement, BankTransaction


def masked_identifier(value):
    digits = re.sub(r"\D", "", value or "")
    return f"****{digits[-4:]}" if digits else (value or "")[:64]


def save_candidate_rows(record, statement, validation):
    invalid = {issue.path for issue in validation.issues if issue.code in {"invalid_amount", "invalid_date"}}
    record.bank_name = statement.bank_name.value or ""
    record.account_type = statement.account_type.value or ""
    record.account_identifier = masked_identifier(statement.account_identifier.value)
    record.currency = statement.currency.value or ""
    record.period_start = statement.period_start.value if "period_start" not in invalid else None
    record.period_end = statement.period_end.value if "period_end" not in invalid else None
    for name in ("opening_balance", "closing_balance"):
        setattr(record, name, getattr(statement, name).value if name not in invalid else None)
    record.transactions.all().delete()
    rows = []
    for index, row in enumerate(statement.transactions):
        prefix = f"transactions[{index}]"
        rows.append(BankTransaction(
            statement=record, position=index,
            transaction_date=row.date.value if prefix + ".date" not in invalid else None,
            posting_date=row.posting_date.value if prefix + ".posting_date" not in invalid else None,
            description=row.description.value or "",
            amount=row.amount.value if prefix + ".amount" not in invalid else None,
            effect=row.effect.value or "",
            running_balance=row.running_balance.value if prefix + ".running_balance" not in invalid else None,
            reference=row.reference.value or "",
            source=asdict(row.source) if row.source else None,
        ))
    BankTransaction.objects.bulk_create(rows)


def contextual_validation(record, statement, validation, *, account=None, require_account=False):
    issues = list(validation.issues)
    if require_account and account is None:
        issues.append(ValidationIssue("account_required", "blocking", "account", "Select or create the account before approval."))
    if account:
        extracted_digits = re.sub(r"\D", "", statement.account_identifier.value or "")[-4:]
        account_digits = re.sub(r"\D", "", account.masked_identifier or "")[-4:]
        if (account.owner_key != record.owner_key or account.currency != statement.currency.value
                or account.account_type != statement.account_type.value
                or (extracted_digits and account_digits and extracted_digits != account_digits)):
            issues.append(ValidationIssue("account_mismatch", "blocking", "account", "Selected account does not match the statement type, currency, or identifier."))
    if statement.period_start.value and statement.period_end.value:
        others = BankStatement.objects.filter(
            owner_key=record.owner_key, period_start__lte=statement.period_end.value,
            period_end__gte=statement.period_start.value,
            status__in=["needs_review", "approved"],
        ).exclude(pk=record.pk)
        if account:
            others = others.filter(account=account)
        elif statement.bank_name.value and statement.account_identifier.value:
            others = others.filter(bank_name__iexact=statement.bank_name.value, account_type=statement.account_type.value,
                                   account_identifier=masked_identifier(statement.account_identifier.value))
        else:
            others = others.none()
        if others.exists():
            issues.append(ValidationIssue("overlapping_statement", "warning", "period_start", "Another statement for this account overlaps this period. Transactions have not been merged."))
    return ValidationResult(tuple(issues), dict(validation.checks))
