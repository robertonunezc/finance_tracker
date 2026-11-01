"""Human-readable provenance for review; never changes validation or data."""

from datetime import datetime
import re

HEADER_FIELDS = ("bank_name", "account_type", "account_identifier", "currency", "period_start", "period_end", "opening_balance", "closing_balance", "total_increases", "total_decreases", "no_activity")
ROW_FIELDS = ("date", "posting_date", "description", "amount", "effect", "running_balance", "reference")


def _display(value):
    if value is None or value == "":
        return "not provided"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _value(data, name):
    return (data.get(name) or {}).get("value")


def _key(row, index):
    return row.get("row_id") or f"legacy-{index}"


def _changes(before, after):
    changes = []
    for name in (*HEADER_FIELDS, "balance_basis", "transaction_order"):
        old, new = before.get(name), after.get(name)
        old_value = old.get("value") if isinstance(old, dict) else old
        new_value = new.get("value") if isinstance(new, dict) else new
        if old_value != new_value:
            changes.append(f"{name.replace('_', ' ').capitalize()}: {_display(old_value)} → {_display(new_value)}")
    old_rows = {_key(row, index): row for index, row in enumerate(before.get("transactions", []))}
    new_rows = {_key(row, index): row for index, row in enumerate(after.get("transactions", []))}
    for index, row in enumerate(after.get("transactions", []), 1):
        old = old_rows.get(_key(row, index - 1))
        if old is None:
            changes.append(f"Added transaction {index}: {_display(_value(row, 'description'))}")
            continue
        for name in ROW_FIELDS:
            if _value(old, name) != _value(row, name):
                changes.append(f"Transaction {index} {name.replace('_', ' ')}: {_display(_value(old, name))} → {_display(_value(row, name))}")
            elif (old.get(name) or {}).get("origin") != (row.get(name) or {}).get("origin"):
                changes.append(f"Transaction {index} {name.replace('_', ' ')}: verified manually")
    for key, row in old_rows.items():
        if key not in new_rows:
            changes.append(f"Removed transaction: {_display(_value(row, 'description'))}")
    return changes


def review_presentation(record, payload, header, forms):
    original = record.extraction_payload
    manual_fields = []

    def provenance(path, current, initial, field=None):
        if current.get("origin") != "manual":
            return
        text = f"Corrected manually. Original extracted value: {_display(initial.get('value'))}"
        if current.get("value") == initial.get("value"):
            text = f"Verified manually against PDF. Original extracted value: {_display(initial.get('value'))}"
        if field:
            field.help_text = text
        manual_fields.append({"label": path, "value": _display(current.get("value")), "original": _display(initial.get("value")), "note": current.get("correction_note", "")})

    for name in HEADER_FIELDS:
        provenance(name.replace("_", " ").capitalize(), payload.get(name) or {}, original.get(name) or {}, header.fields.get(name))
    originals = {_key(row, index): row for index, row in enumerate(original.get("transactions", []))}
    for index, row in enumerate(payload.get("transactions", [])):
        old = originals.get(_key(row, index), {})
        for name in ROW_FIELDS:
            field = forms[index].fields.get(name) if index < len(forms) else None
            provenance(f"Transaction {index + 1} {name.replace('_', ' ')}", row.get(name) or {}, old.get(name) or {}, field)

    row_numbers = {row.get("row_id"): index + 1 for index, row in enumerate(original.get("transactions", [])) if row.get("row_id")}
    invalidations = []
    for path, item in record.invalidated_operands.items():
        operand = item.get("original")
        value = operand.get("value") if isinstance(operand, dict) else operand
        label = path.replace("_", " ").capitalize()
        match = re.fullmatch(r"transactions\.([^.]+)\.running_balance", path)
        if match:
            label = f"Transaction {row_numbers.get(match.group(1), '')} running balance".replace("  ", " ")
        evidence = []
        if isinstance(operand, dict):
            if operand.get("evidence"):
                evidence.append(operand["evidence"])
            evidence.extend(field["evidence"] for field in operand.get("running_balance_evidence", []) if field.get("evidence"))
        invalidations.append({**item, "label": label, "original_value": _display(value), "evidence": evidence})
    history = []
    for item in record.review_history:
        when = item.get("at", "")
        try:
            when = datetime.fromisoformat(when)
        except ValueError:
            pass
        history.append({**item, "when": when, "changes": _changes(item.get("before") or {}, item.get("after") or {})})
    return {"invalidations": invalidations, "history": history, "manual_fields": manual_fields}
