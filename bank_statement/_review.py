"""Private correction/approval implementation for bank_statement.services."""

from copy import deepcopy
from decimal import InvalidOperation

from django.db import transaction
from django.utils import timezone

from bank_statement.dataclasses import source_from_payload, statement_from_payload
from bank_statement.models import BankAccount, BankStatement
from bank_statement.validation import validate_bank_statement
from ._persistence import contextual_validation, save_candidate_rows

OPERANDS = ("opening_balance", "closing_balance", "total_increases", "total_decreases")
HEADER_FIELDS = ("bank_name", "account_type", "account_identifier", "currency", "period_start", "period_end", *OPERANDS, "no_activity")
ROW_FIELDS = ("date", "posting_date", "description", "amount", "effect", "running_balance", "reference")


class ReviewConflict(ValueError):
    pass


class InvalidCorrectionError(ValueError):
    pass


def _field(old, submitted, reason):
    result = deepcopy(old or {"value": None, "evidence": None, "origin": "model", "correction_note": ""})
    new_value = (submitted or {}).get("value")
    if not old or new_value != old.get("value"):
        result.update(value=new_value, origin="manual", correction_note=reason)
    return result


def _anchor(row):
    evidence = row.get("source") or {}
    return evidence.get("page"), evidence.get("start_line"), evidence.get("end_line")


def _corrected_payload(current, submitted, reason):
    payload = deepcopy(current)
    for name in HEADER_FIELDS:
        payload[name] = _field(current.get(name), submitted.get(name), reason)
    payload["balance_basis"] = submitted.get("balance_basis", current.get("balance_basis", "unknown"))
    payload["transaction_order"] = submitted.get("transaction_order", current.get("transaction_order", "unknown"))
    if payload["balance_basis"] not in {"credit_posted_balance", "debit_funds", "unknown"}:
        raise InvalidCorrectionError("Choose a recognized balance basis.")
    if payload["transaction_order"] not in {"ascending", "descending", "unknown"}:
        raise InvalidCorrectionError("Choose a recognized transaction order.")
    existing = {_anchor(row): row for row in current.get("transactions", []) if row.get("source")}
    rows = []
    for submitted_row in submitted.get("transactions", []):
        old = existing.get(_anchor(submitted_row))
        # Rows added manually have no model evidence; origin is assigned here,
        # never trusted from posted client JSON.
        row = {name: _field(old.get(name) if old else None, submitted_row.get(name), reason) for name in ROW_FIELDS}
        row.update(source=deepcopy(old.get("source") if old else submitted_row.get("source")), entry_type="posted")
        rows.append(row)
    payload["transactions"] = rows
    return payload


def _invalidation(record, payload, reason, reviewer):
    invalidated = deepcopy(record.invalidated_operands)
    unsupported = {item["path"] for item in record.initial_validation.get("issues", [])
                   if item["code"] in {"missing_evidence", "evidence_not_found", "amount_not_in_source", "invalid_amount"}}
    changed = []
    for name in OPERANDS:
        original = record.extraction_payload.get(name) or {}
        if (original.get("value") is not None and original.get("evidence") and name not in unsupported
                and payload[name]["value"] is None):
            changed.append(name)
    original_basis = record.extraction_payload.get("balance_basis", "unknown")
    if original_basis != "unknown" and payload["balance_basis"] != original_basis:
        changed.append("balance_basis")
    for name in changed:
        if name in invalidated:
            continue
        if not reason.strip():
            raise InvalidCorrectionError("Explain why a grounded balance, activity total, or balance basis is inapplicable before removing it.")
        invalidated[name] = {"reason": reason.strip(), "reviewer": reviewer, "at": timezone.now().isoformat(),
                             "original": deepcopy(record.extraction_payload.get(name))}
    return invalidated


def _review(statement_id, submitted, *, version, reviewer, account_id, invalidation_reason="", approve=False):
    with transaction.atomic():
        record = BankStatement.objects.select_for_update().get(pk=statement_id)
        if record.status != "needs_review" or record.version != version:
            raise ReviewConflict("This statement changed or is already approved. Reload before editing.")
        current = record.corrected_payload or record.extraction_payload
        try:
            payload = _corrected_payload(current, submitted, invalidation_reason)
            statement = statement_from_payload(payload)
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise InvalidCorrectionError("The corrected statement contains an invalid date, amount, or field.") from exc
        record.invalidated_operands = _invalidation(record, payload, invalidation_reason, reviewer)
        account = None
        if account_id:
            try:
                account = BankAccount.objects.get(pk=account_id, owner_key=record.owner_key)
            except (BankAccount.DoesNotExist, ValueError) as exc:
                raise InvalidCorrectionError("Choose an account belonging to this finance owner.") from exc
        validation = validate_bank_statement(statement, source_from_payload(record.source_pages))
        validation = contextual_validation(record, statement, validation, account=account, require_account=approve)
        approved = approve and not validation.has_blocking_issues
        record.account = account
        record.corrected_payload = payload
        record.validation_result = validation.to_payload()
        record.review_history = [*record.review_history, {
            "reviewer": reviewer, "at": timezone.now().isoformat(), "action": "approve" if approve else "save",
            "approved": approved, "before": current, "after": payload, "invalidation_reason": invalidation_reason,
        }]
        save_candidate_rows(record, statement, validation)
        record.status = "approved" if approved else "needs_review"
        if approved:
            record.approved_by, record.approved_at = reviewer, timezone.now()
        record.version += 1
        record.save()
        return validation


def save_corrections(statement_id, payload, *, version, reviewer, account_id=None, invalidation_reason=""):
    return _review(statement_id, payload, version=version, reviewer=reviewer, account_id=account_id, invalidation_reason=invalidation_reason)


def approve_bank_statement(statement_id, payload, *, version, reviewer, account_id=None, invalidation_reason=""):
    return _review(statement_id, payload, version=version, reviewer=reviewer, account_id=account_id, invalidation_reason=invalidation_reason, approve=True)
