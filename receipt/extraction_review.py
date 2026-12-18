import logging
import re
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from django.db import transaction
from django.utils import timezone

from extract_info import services as extract_info_service
from receipt.dataclasses import ReceiptItem as ReceiptItemData
from receipt.models import Category, Receipt, ReceiptExtractionReview, ReceiptItem


CONFIDENCE_THRESHOLD = 0.80
DERIVED_TOTAL_CONFIDENCE = 0.50
ITEM_TOTAL_TOLERANCE = Decimal("1.00")
ITEM_LINE_MATH_TOLERANCE = Decimal("0.05")
OPTIONAL_CONFIDENCE_PATHS = {"subtotal", "discount"}
_GENERIC_SUMMARY_DISCOUNT_RE = re.compile(
    r"^(?:desc\.?|descuento(?:s)?|discount(?:s)?)"
    r"(?:\s*(?:global|total|general|\(\s*(?:desc\.?|descuento(?:s)?|discount(?:s)?)\s*\)))*$",
    re.IGNORECASE,
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ValidationResult:
    overall_confidence: float
    issues: list[dict[str, Any]]

    @property
    def blocking_issues(self) -> list[dict[str, Any]]:
        return [issue for issue in self.issues if is_blocking_issue(issue)]

    @property
    def warning_issues(self) -> list[dict[str, Any]]:
        return [issue for issue in self.issues if not is_blocking_issue(issue)]

    @property
    def requires_review(self) -> bool:
        return bool(self.blocking_issues)


def is_blocking_issue(issue: Mapping[str, Any]) -> bool:
    return issue.get("severity", "blocking") == "blocking"


def category_needs_review(confidence: float | None) -> bool:
    return confidence is not None and confidence < CONFIDENCE_THRESHOLD


@dataclass(frozen=True)
class ExtractionApplicationResult:
    status: str
    total_amount: Decimal
    item_count: int
    validation: ValidationResult


@dataclass(frozen=True)
class ReviewActionResult:
    status: str
    approved: bool
    validation: ValidationResult


def parse_amounts_from_source_text(source_text: str) -> list[Decimal]:
    if not source_text:
        return []

    amounts = []
    # Matches standard amounts ("$1,249.00", "-32.00") as well as Mexican receipt
    # trailing-minus discount formats ("118.00-", "2.71 -", "89.26-A", "45.54-K").
    amount_pattern = (
        r"(?<![\w.])(-?)\$?\s*"
        r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)"
        r"(?:(-(?![\d])|\s+-(?=\s*(?:[A-Za-z](?![A-Za-z0-9])|$)))(?:\s*[A-Za-z](?![A-Za-z0-9]))?|(?![\w.]))"
    )
    for leading_minus, raw_number, trailing_minus in re.findall(amount_pattern, source_text):
        normalized = raw_number.replace(",", "").replace(" ", "")
        if leading_minus or trailing_minus:
            normalized = f"-{normalized}"
        try:
            amounts.append(Decimal(normalized).quantize(Decimal("0.01")))
        except InvalidOperation:
            continue
    return amounts


def validate_receipt_extraction(payload: Mapping[str, Any]) -> ValidationResult:
    payload = _normalize_payload_item_amounts(
        _json_safe(payload),
        derive_single_quantity_unit_price=True,
    )
    _normalize_payload_discounts(payload)
    _fill_missing_total_from_items(payload)
    issues: list[dict[str, Any]] = []
    confidences: list[float] = []

    _validate_required_receipt_fields(payload, issues)
    _validate_items_present(payload, issues)
    _collect_confidence_issues(payload, issues, confidences)
    _validate_source_amount("total", payload.get("total"), issues)

    for index, item in enumerate(payload.get("items") or []):
        _validate_required_item_fields(index, item, issues)
        _validate_source_amount(
            f"items[{index}].line_total",
            item.get("line_total"),
            issues,
            allow_unsigned_match=_item_is_discount(item),
        )
        _validate_item_unit_price(index, item, issues)
        _validate_item_line_total_math(index, item, issues)

    _validate_item_sum(payload, issues)

    overall_confidence = min(confidences) if confidences else 0.0
    blocking_issues = [issue for issue in issues if is_blocking_issue(issue)]
    if blocking_issues:
        overall_confidence = min(overall_confidence, CONFIDENCE_THRESHOLD - 0.01)
    if _has_derived_total_issue(issues):
        overall_confidence = min(overall_confidence, DERIVED_TOTAL_CONFIDENCE)
    return ValidationResult(
        overall_confidence=max(0.0, round(float(overall_confidence), 4)),
        issues=issues,
    )


def build_extraction_payload(
    ticket: Any,
    items: list[ReceiptItemData] | None = None,
    *,
    derive_single_quantity_unit_price: bool = False,
    derive_missing_total_from_items: bool = False,
    normalize_discounts: bool = True,
) -> dict[str, Any]:
    if isinstance(ticket, Mapping):
        payload = _normalize_payload_item_amounts(_json_safe(ticket))
    elif hasattr(ticket, "model_dump"):
        payload = _normalize_payload_item_amounts(ticket.model_dump(mode="json"))
    else:
        payload = {
            "store_name": _coerce_field(getattr(ticket, "store_name", None)),
            "subtotal": _coerce_field(getattr(ticket, "subtotal", None)),
            "discount": _coerce_field(getattr(ticket, "discount", None)),
            "total": _coerce_field(getattr(ticket, "total", None)),
            "items": [
                {
                    "name": _coerce_field(getattr(item, "name", None)),
                    "is_discount": bool(getattr(item, "is_discount", False)),
                    "unit_price": _coerce_field(getattr(item, "unit_price", None)),
                    "line_total": _coerce_field(_object_item_line_total(item)),
                    "quantity": _coerce_field(getattr(item, "quantity", 1)),
                    "category": _coerce_field(getattr(item, "category", Category.OTHER)),
                }
                for item in getattr(ticket, "items", []) or []
            ],
        }

    if items:
        payload_items = payload.setdefault("items", [])
        for index, item in enumerate(items):
            if index >= len(payload_items):
                payload_items.append({})
            payload_items[index].setdefault("name", _coerce_field(item.name))
            payload_items[index].setdefault("unit_price", _coerce_field(item.unit_price))
            if "line_total" in payload_items[index]:
                existing_line_total = _field_decimal(payload_items[index].get("line_total"))
                item_line_total = _field_decimal(item.line_total)
                if item_line_total is not None and existing_line_total != item_line_total:
                    updated_line_total = _merge_field_value(
                        payload_items[index].get("line_total"),
                        item_line_total,
                    )
                    updated_line_total["reconciled"] = True
                    payload_items[index]["line_total"] = updated_line_total
            else:
                payload_items[index]["line_total"] = _coerce_field(item.line_total)
            payload_items[index].setdefault("quantity", _coerce_field(item.quantity or 1))
            payload_items[index]["category"] = _merge_field_value(
                payload_items[index].get("category"),
                item.category or Category.OTHER,
            )
            if item.category_confidence is not None:
                payload_items[index]["category"]["confidence"] = _clamp_confidence(item.category_confidence)

    payload = _normalize_payload_item_amounts(
        payload,
        derive_single_quantity_unit_price=derive_single_quantity_unit_price,
    )
    if normalize_discounts:
        _normalize_payload_discounts(payload, items)
    if derive_missing_total_from_items:
        _fill_missing_total_from_items(payload)
    return payload


def apply_extraction_result(
    receipt_id: str,
    ticket: Any,
    items: list[ReceiptItemData] | None,
) -> ExtractionApplicationResult:
    raw_payload = build_extraction_payload(ticket, normalize_discounts=False)
    filtered_items = list(items) if items is not None else None
    payload = build_extraction_payload(
        raw_payload,
        filtered_items,
        derive_single_quantity_unit_price=True,
        derive_missing_total_from_items=True,
        normalize_discounts=True,
    )
    try:
        validation = validate_receipt_extraction(payload)
    except Exception as exc:
        logger.error("Receipt extraction validation failed for %s: %s", receipt_id, exc)
        validation = ValidationResult(
            overall_confidence=0.0,
            issues=[
                _issue(
                    path="extraction",
                    code="validation_error",
                    message="Validation failed unexpectedly and requires manual review.",
                    extracted_value=exc,
                    source_text="",
                )
            ],
        )
    status = "needs_review" if validation.requires_review else "completed"
    total_amount = _field_decimal(payload.get("total")) or Decimal("0.00")

    with transaction.atomic():
        receipt = Receipt.objects.select_for_update().get(receipt_id=receipt_id)
        _save_receipt_values(receipt, raw_payload, payload, status, validation)
        _replace_receipt_items(receipt, payload, filtered_items)

        if validation.requires_review:
            ReceiptExtractionReview.objects.update_or_create(
                receipt=receipt,
                defaults={
                    "status": "needs_review",
                    "overall_confidence": validation.overall_confidence,
                    "issues": validation.issues,
                    "raw_extraction": raw_payload,
                    "approved_by": None,
                    "approved_at": None,
                },
            )
        else:
            ReceiptExtractionReview.objects.filter(receipt=receipt).delete()

    return ExtractionApplicationResult(
        status=status,
        total_amount=total_amount,
        item_count=len(filtered_items if filtered_items is not None else (payload.get("items") or [])),
        validation=validation,
    )


def save_review_corrections(receipt_id: str, form_data: Mapping[str, Any]) -> ReviewActionResult:
    return _apply_review_action(receipt_id, form_data, approve=False, user=None)


def approve_review(
    receipt_id: str,
    form_data: Mapping[str, Any],
    user: Any,
) -> ReviewActionResult:
    return _apply_review_action(receipt_id, form_data, approve=True, user=user)


def field_value(field: Any) -> Any:
    return _field_raw_value(field)


def payload_discount_value(payload: Mapping[str, Any]) -> Decimal | None:
    discount = _field_decimal(payload.get("discount"))
    if discount is not None:
        return discount
    summary_total = _summary_discounts_total(payload)
    if summary_total <= Decimal("0.00"):
        return None
    inline_discounts = Decimal("0.00")
    for item in payload.get("items") or []:
        if not isinstance(item, Mapping):
            continue
        line_total = _field_decimal(item.get("line_total"))
        if line_total is not None and (_item_is_discount(item) or line_total < Decimal("0.00")):
            inline_discounts += abs(line_total)
    if (
        inline_discounts > Decimal("0.00")
        and abs(summary_total - inline_discounts) <= ITEM_LINE_MATH_TOLERANCE
    ):
        return None
    return summary_total


def _normalize_payload_item_amounts(
    payload: dict[str, Any],
    *,
    derive_single_quantity_unit_price: bool = False,
) -> dict[str, Any]:
    for item in payload.get("items") or []:
        if not isinstance(item, MutableMapping):
            continue
        if "line_total" not in item and "price" in item:
            item["line_total"] = item["price"]
        item.pop("price", None)
        if derive_single_quantity_unit_price:
            _fill_single_quantity_unit_price(item)
    return payload


def _object_item_line_total(item: Any) -> Any:
    line_total = getattr(item, "line_total", None)
    if line_total is not None:
        return line_total
    return getattr(item, "price", None)


def _validate_required_receipt_fields(payload: Mapping[str, Any], issues: list[dict[str, Any]]) -> None:
    total = payload.get("total")
    total_amount = _field_decimal(total)
    if _is_derived_total(total) and total_amount is not None:
        issue = _issue(
            path="total",
            code="total_derived_from_items",
            message="Receipt total was missing and was prepopulated from the sum of extracted items.",
            extracted_value=str(total_amount),
            source_text=_field_source(total),
        )
        issue["details"] = {
            "derived_total": str(total_amount),
            "item_line_total_sum": str(total_amount),
            "item_count": int(total.get("derived_item_count") or 0),
        }
        issues.append(issue)
        return

    if total_amount is None:
        issues.append(_issue(
            path="total",
            code="missing_required_value",
            message="Receipt total is required.",
            extracted_value=_field_raw_value(total),
            source_text=_field_source(total),
        ))
    elif total_amount <= Decimal("0.00"):
        issues.append(_issue(
            path="total",
            code="invalid_amount",
            message="Receipt total must be greater than zero.",
            extracted_value=_field_raw_value(total),
            source_text=_field_source(total),
        ))


def _validate_items_present(payload: Mapping[str, Any], issues: list[dict[str, Any]]) -> None:
    if payload.get("items"):
        return

    issues.append(_issue(
        path="items",
        code="missing_items",
        message="At least one receipt item is required.",
        extracted_value="",
        source_text="",
    ))


def _validate_required_item_fields(index: int, item: Mapping[str, Any], issues: list[dict[str, Any]]) -> None:
    name = item.get("name")
    line_total = item.get("line_total")
    quantity = item.get("quantity")
    category = item.get("category")

    if not str(_field_raw_value(name) or "").strip():
        issues.append(_issue(
            path=f"items[{index}].name",
            code="missing_required_value",
            message="Item name is required.",
            extracted_value=_field_raw_value(name),
            source_text=_field_source(name),
        ))

    is_discount = _item_is_discount(item)
    line_total_amount = _field_decimal(line_total)
    if line_total_amount is None:
        issues.append(_issue(
            path=f"items[{index}].line_total",
            code="missing_required_value",
            message="Item line total is required.",
            extracted_value=_field_raw_value(line_total),
            source_text=_field_source(line_total),
        ))
    elif is_discount:
        if line_total_amount >= Decimal("0.00"):
            issues.append(_issue(
                path=f"items[{index}].line_total",
                code="invalid_amount",
                message="Discount line total must be less than zero.",
                extracted_value=_field_raw_value(line_total),
                source_text=_field_source(line_total),
            ))
    elif line_total_amount <= Decimal("0.00"):
        issues.append(_issue(
            path=f"items[{index}].line_total",
            code="invalid_amount",
            message="Item line total must be greater than zero.",
            extracted_value=_field_raw_value(line_total),
            source_text=_field_source(line_total),
        ))

    if _field_positive_quantity(quantity) is None:
        issues.append(_issue(
            path=f"items[{index}].quantity",
            code="invalid_quantity",
            message="Item quantity must be a positive number.",
            extracted_value=_field_raw_value(quantity),
            source_text=_field_source(quantity),
        ))

    category_value = str(_field_raw_value(category) or "").strip()
    if category_value not in Category.values:
        issues.append(_issue(
            path=f"items[{index}].category",
            code="missing_required_value",
            message="Item category must be a valid category.",
            extracted_value=category_value,
            source_text=_field_source(category),
        ))


def _collect_confidence_issues(
    payload: Mapping[str, Any],
    issues: list[dict[str, Any]],
    confidences: list[float],
) -> None:
    for field_name in ("total", "subtotal", "discount"):
        _collect_field_confidence(field_name, payload.get(field_name), issues, confidences)
    _collect_non_blocking_field_confidence(
        "store_name",
        payload.get("store_name"),
        issues,
        field_label="Store name",
    )

    for index, item in enumerate(payload.get("items") or []):
        for field_name in ("unit_price", "line_total"):
            if field_name == "unit_price" and _field_is_blank(item.get(field_name)):
                continue
            _collect_field_confidence(
                f"items[{index}].{field_name}",
                item.get(field_name),
                issues,
                confidences,
            )
        _collect_non_blocking_field_confidence(
            f"items[{index}].name",
            item.get("name"),
            issues,
            field_label="Item name",
        )
        _collect_non_blocking_field_confidence(
            f"items[{index}].quantity",
            item.get("quantity"),
            issues,
            field_label="Item quantity",
        )
        _collect_non_blocking_field_confidence(
            f"items[{index}].category",
            item.get("category"),
            issues,
            field_label="Item category",
        )


def _collect_non_blocking_field_confidence(
    path: str,
    field: Any,
    issues: list[dict[str, Any]],
    *,
    field_label: str,
) -> None:
    if not isinstance(field, Mapping):
        issues.append(_issue(
            path=path,
            code="missing_confidence",
            severity="warning",
            message=f"{field_label} confidence metadata is missing.",
            extracted_value=_field_raw_value(field),
            source_text=_field_source(field),
        ))
        return

    confidence = field.get("confidence")
    if confidence is None:
        issues.append(_issue(
            path=path,
            code="missing_confidence",
            severity="warning",
            message=f"{field_label} confidence metadata is missing.",
            extracted_value=_field_raw_value(field),
            source_text=_field_source(field),
        ))
        return

    confidence_value = _clamp_confidence(confidence)
    if confidence_value < CONFIDENCE_THRESHOLD:
        issue = _issue(
            path=path,
            code="low_confidence",
            severity="warning",
            message=f"{field_label} confidence is below the review threshold.",
            extracted_value=_field_raw_value(field),
            source_text=_field_source(field),
        )
        issue["details"] = {"confidence": round(confidence_value, 4)}
        issues.append(issue)


def _collect_field_confidence(
    path: str,
    field: Any,
    issues: list[dict[str, Any]],
    confidences: list[float],
) -> None:
    if path in OPTIONAL_CONFIDENCE_PATHS and _field_is_blank(field):
        return

    if path == "total" and _is_derived_total(field):
        confidences.append(DERIVED_TOTAL_CONFIDENCE)
        return

    if not isinstance(field, Mapping):
        _add_missing_confidence_issue(path, field, issues, confidences)
        return

    confidence = field.get("confidence")
    if confidence is None:
        _add_missing_confidence_issue(path, field, issues, confidences)
        return

    try:
        confidence_value = float(confidence)
    except (TypeError, ValueError):
        confidence_value = 0.0

    confidence_value = min(max(confidence_value, 0.0), 1.0)
    confidences.append(confidence_value)
    if confidence_value < CONFIDENCE_THRESHOLD:
        issues.append(_issue(
            path=path,
            code="low_confidence",
            message="Field confidence is below the review threshold.",
            extracted_value=_field_raw_value(field),
            source_text=_field_source(field),
        ))


def _add_missing_confidence_issue(
    path: str,
    field: Any,
    issues: list[dict[str, Any]],
    confidences: list[float],
) -> None:
    confidences.append(0.0)
    issues.append(_issue(
        path=path,
        code="missing_confidence",
        message="Field confidence metadata is missing.",
        extracted_value=_field_raw_value(field),
        source_text=_field_source(field),
    ))


def _validate_source_amount(
    path: str,
    field: Any,
    issues: list[dict[str, Any]],
    *,
    allow_unsigned_match: bool = False,
) -> None:
    extracted_amount = _field_decimal(field)
    if extracted_amount is None:
        return
    if isinstance(field, Mapping) and (
        field.get("reviewed") or field.get("reconciled") or field.get("derived_from_items")
    ):
        return

    source_text = _field_source(field)
    source_amounts = parse_amounts_from_source_text(source_text)
    if not source_amounts:
        issues.append(_issue(
            path=path,
            code="missing_source_evidence",
            message="Amount source evidence is missing or does not contain a parseable amount.",
            extracted_value=str(extracted_amount),
            source_text=source_text,
        ))
        return

    matched = extracted_amount in source_amounts
    if not matched and allow_unsigned_match:
        matched = abs(extracted_amount) in {abs(amount) for amount in source_amounts}

    if not matched:
        issues.append(_issue(
            path=path,
            code="source_amount_mismatch",
            message="Extracted amount differs from source evidence.",
            extracted_value=str(extracted_amount),
            source_text=source_text,
        ))


def _validate_item_unit_price(index: int, item: Mapping[str, Any], issues: list[dict[str, Any]]) -> None:
    unit_price = item.get("unit_price")
    quantity = _field_positive_quantity(item.get("quantity"))
    line_total = _field_decimal(item.get("line_total"))
    unit_price_amount = _field_decimal(unit_price)

    if unit_price_amount is not None:
        if _unit_price_source_is_line_total(item, unit_price_amount, quantity, line_total):
            issues.append(_missing_source_evidence_issue(f"items[{index}].unit_price", unit_price))
            return
        _validate_source_amount(f"items[{index}].unit_price", unit_price, issues)
        return

    if quantity is None or quantity <= Decimal("1.000") or line_total is None or line_total <= Decimal("0.00"):
        return

    issues.append(_missing_source_evidence_issue(f"items[{index}].unit_price", unit_price))


def _unit_price_source_is_line_total(
    item: Mapping[str, Any],
    unit_price_amount: Decimal,
    quantity: Decimal | None,
    line_total: Decimal | None,
) -> bool:
    if quantity is None or quantity <= Decimal("1.000"):
        return False
    if line_total is None or line_total <= Decimal("0.00") or unit_price_amount != line_total:
        return False

    unit_price_source = _field_source(item.get("unit_price")).strip()
    return _source_text_looks_like_line_total(unit_price_source)


def _source_text_looks_like_line_total(source_text: str) -> bool:
    if not source_text:
        return False
    lower_source = source_text.lower()
    has_line_total_label = bool(re.search(r"\b(total|importe)\b", lower_source))
    has_unit_price_label = bool(
        re.search(r"\b(precio|price|unit price|p\.?\s*u\.?)\b", lower_source)
    )
    return has_line_total_label and not has_unit_price_label


def _validate_item_line_total_math(
    index: int,
    item: Mapping[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    if _item_is_discount(item):
        return

    unit_price_amount = _field_decimal(item.get("unit_price"))
    if unit_price_amount is None:
        return

    quantity = _field_positive_quantity(item.get("quantity"))
    line_total_amount = _field_decimal(item.get("line_total"))
    if quantity is None or line_total_amount is None or line_total_amount <= Decimal("0.00"):
        return

    expected_line_total = (quantity * unit_price_amount).quantize(Decimal("0.01"))
    difference = abs(expected_line_total - line_total_amount)
    if difference <= ITEM_LINE_MATH_TOLERANCE:
        return

    issue = _issue(
        path=f"items[{index}].line_total",
        code="item_line_total_mismatch",
        message="Item line total differs from quantity multiplied by unit price.",
        extracted_value=str(line_total_amount),
        source_text=_field_source(item.get("line_total")),
    )
    issue["details"] = {
        "quantity": str(quantity),
        "unit_price": str(unit_price_amount),
        "expected_line_total": str(expected_line_total),
        "line_total": str(line_total_amount),
        "difference": str(difference.quantize(Decimal("0.01"))),
        "tolerance": str(ITEM_LINE_MATH_TOLERANCE),
    }
    issues.append(issue)


def _item_is_discount(item: Mapping[str, Any]) -> bool:
    value = _field_raw_value(item.get("is_discount"))
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _is_generic_summary_discount_name(name: str) -> bool:
    cleaned = re.sub(r"\s+", " ", (name or "").strip())
    if not cleaned:
        return False
    return bool(_GENERIC_SUMMARY_DISCOUNT_RE.match(cleaned))


def _normalize_payload_discounts(
    payload: MutableMapping[str, Any],
    items: list[ReceiptItemData] | None = None,
) -> None:
    _promote_summary_discount_items(payload, items)
    _sync_summary_discounts_to_discount(payload)


def _promote_summary_discount_items(
    payload: MutableMapping[str, Any],
    items: list[ReceiptItemData] | None = None,
) -> None:
    if _summary_discounts_total(payload) > Decimal("0.00"):
        return

    payload_items = payload.get("items")
    if not isinstance(payload_items, list) or len(payload_items) < 2:
        return

    subtotal = _field_decimal(payload.get("subtotal"))
    total = _field_decimal(payload.get("total"))
    if (
        subtotal is None
        or total is None
        or subtotal <= Decimal("0.00")
        or total <= Decimal("0.00")
        or subtotal <= total
    ):
        return

    candidate_idx = len(payload_items) - 1
    candidate = payload_items[candidate_idx]
    if not isinstance(candidate, Mapping):
        return

    candidate_amount = _field_decimal(candidate.get("line_total"))
    if candidate_amount is None or candidate_amount == Decimal("0.00"):
        return
    if not (_item_is_discount(candidate) or candidate_amount < Decimal("0.00")):
        return

    candidate_name = str(_field_raw_value(candidate.get("name")) or "")
    if not _is_generic_summary_discount_name(candidate_name):
        return

    positive_sum = Decimal("0.00")
    other_inline_discounts = Decimal("0.00")
    for item in payload_items[:candidate_idx]:
        if not isinstance(item, Mapping):
            continue
        line_total = _field_decimal(item.get("line_total"))
        if line_total is None or line_total == Decimal("0.00"):
            continue
        if _item_is_discount(item) or line_total < Decimal("0.00"):
            other_inline_discounts += abs(line_total)
        else:
            positive_sum += line_total

    if positive_sum <= Decimal("0.00"):
        return

    if abs((positive_sum - other_inline_discounts) - subtotal) > ITEM_LINE_MATH_TOLERANCE:
        return

    discount_value = abs(candidate_amount).quantize(Decimal("0.01"))
    if abs((subtotal - discount_value) - total) > ITEM_LINE_MATH_TOLERANCE:
        return

    payload_items.pop(candidate_idx)
    if items is not None and candidate_idx < len(items):
        items.pop(candidate_idx)

    line_total_field = candidate.get("line_total")
    confidence = (
        _clamp_confidence(line_total_field.get("confidence"))
        if isinstance(line_total_field, Mapping) and line_total_field.get("confidence") is not None
        else 1.0
    )
    summary_discounts = payload.get("summary_discounts")
    if not isinstance(summary_discounts, list):
        summary_discounts = []
        payload["summary_discounts"] = summary_discounts
    summary_discounts.append(
        {
            "description": _coerce_field(candidate.get("name")),
            "amount": {
                "value": str(discount_value),
                "source_text": _field_source(line_total_field) or _field_source(candidate.get("name")),
                "confidence": confidence,
            },
        }
    )


def _sync_summary_discounts_to_discount(payload: MutableMapping[str, Any]) -> None:
    if _field_decimal(payload.get("discount")) is not None:
        return

    summary_discounts = payload.get("summary_discounts") or payload.get("ticket_discounts") or []
    if not summary_discounts:
        return

    summary_total = Decimal("0.00")
    sources: list[str] = []
    confidences: list[float] = []
    for entry in summary_discounts:
        if not isinstance(entry, Mapping):
            continue
        amount_field = entry.get("amount")
        amount = _field_decimal(amount_field)
        if amount is None or amount == Decimal("0.00"):
            continue
        summary_total += abs(amount)
        source_text = _field_source(amount_field) or _field_source(entry.get("description"))
        if source_text:
            sources.append(source_text)
        if isinstance(amount_field, Mapping) and amount_field.get("confidence") is not None:
            confidences.append(_clamp_confidence(amount_field.get("confidence")))

    summary_total = summary_total.quantize(Decimal("0.01"))
    if summary_total <= Decimal("0.00"):
        return

    inline_discounts = Decimal("0.00")
    for item in payload.get("items") or []:
        if not isinstance(item, Mapping):
            continue
        line_total = _field_decimal(item.get("line_total"))
        if line_total is not None and (_item_is_discount(item) or line_total < Decimal("0.00")):
            inline_discounts += abs(line_total)

    if (
        inline_discounts > Decimal("0.00")
        and abs(summary_total - inline_discounts) <= ITEM_LINE_MATH_TOLERANCE
    ):
        return

    payload["discount"] = {
        "value": str(summary_total),
        "source_text": " | ".join(sources),
        "confidence": min(confidences) if confidences else 1.0,
    }


def _summary_discounts_total(payload: Mapping[str, Any]) -> Decimal:
    summary_discounts = payload.get("summary_discounts") or payload.get("ticket_discounts") or []
    if summary_discounts:
        total = Decimal("0.00")
        for entry in summary_discounts:
            if not isinstance(entry, Mapping):
                continue
            amount = _field_decimal(entry.get("amount"))
            if amount is not None:
                total += abs(amount)
        return total.quantize(Decimal("0.01"))
    discount = _field_decimal(payload.get("discount"))
    return abs(discount).quantize(Decimal("0.01")) if discount is not None else Decimal("0.00")


def _validate_item_sum(payload: Mapping[str, Any], issues: list[dict[str, Any]]) -> None:
    total = _field_decimal(payload.get("total"))
    if total is None or total <= Decimal("0.00"):
        return

    items_total = Decimal("0.00")
    inline_discounts = Decimal("0.00")
    saw_item_total = False
    for item in payload.get("items") or []:
        line_total = _field_decimal(item.get("line_total"))
        if line_total is None:
            continue
        if _item_is_discount(item) or line_total < Decimal("0.00"):
            inline_discounts += abs(line_total)
            continue
        if line_total <= Decimal("0.00"):
            continue
        saw_item_total = True
        items_total += line_total

    if not saw_item_total:
        return

    summary_discounts = _summary_discounts_total(payload)
    if (
        inline_discounts > Decimal("0.00")
        and summary_discounts > Decimal("0.00")
        and abs(summary_discounts - inline_discounts) <= ITEM_LINE_MATH_TOLERANCE
    ):
        discount = inline_discounts
    else:
        discount = (inline_discounts + summary_discounts).quantize(Decimal("0.01"))

    adjusted_item_total = items_total - discount
    raw_difference = abs(items_total - total)
    adjusted_difference = abs(adjusted_item_total - total)
    if raw_difference <= ITEM_TOTAL_TOLERANCE or adjusted_difference <= ITEM_TOTAL_TOLERANCE:
        return

    difference = min(raw_difference, adjusted_difference)
    if difference > ITEM_TOTAL_TOLERANCE:
        issue = _issue(
            path="total",
            code="item_sum_mismatch",
            message="Receipt total differs from the sum of item line totals.",
            extracted_value=str(total),
            source_text=_field_source(payload.get("total")),
        )
        issue["details"] = {
            "receipt_total": str(total),
            "item_line_total_sum": str(items_total.quantize(Decimal("0.01"))),
            "discount": str(discount.quantize(Decimal("0.01"))),
            "adjusted_item_total": str(adjusted_item_total.quantize(Decimal("0.01"))),
            "difference": str(difference.quantize(Decimal("0.01"))),
            "tolerance": str(ITEM_TOTAL_TOLERANCE),
        }
        issues.append(issue)


def _field_raw_value(field: Any) -> Any:
    if isinstance(field, Mapping):
        return field.get("value")
    if hasattr(field, "value"):
        return getattr(field, "value")
    return field


def _field_source(field: Any) -> str:
    if isinstance(field, Mapping):
        return str(field.get("source_text") or "")
    if hasattr(field, "source_text"):
        return str(getattr(field, "source_text") or "")
    return ""


def _field_decimal(field: Any) -> Decimal | None:
    value = _field_raw_value(field)
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(",", "")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _optional_float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _field_positive_quantity(field: Any) -> Decimal | None:
    return _positive_quantity_value(_field_raw_value(field))


def _positive_quantity_value(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        quantity = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if quantity <= Decimal("0.000"):
        return None
    return quantity.quantize(Decimal("0.001"))


def _field_is_blank(field: Any) -> bool:
    return str(_field_raw_value(field) or "").strip() == ""


def _fill_missing_total_from_items(payload: MutableMapping[str, Any]) -> None:
    total = payload.get("total")
    if isinstance(total, Mapping) and (total.get("reviewed") or total.get("derived_from_items")):
        return
    if _field_decimal(total) is not None:
        return

    items_total, valid_item_count = _sum_extracted_item_line_totals(payload)
    if valid_item_count == 0 or items_total <= Decimal("0.00"):
        return

    payload["total"] = {
        "value": str(items_total),
        "source_text": _field_source(total),
        "confidence": DERIVED_TOTAL_CONFIDENCE,
        "derived_from_items": True,
        "derived_item_count": valid_item_count,
    }


def _sum_extracted_item_line_totals(payload: Mapping[str, Any]) -> tuple[Decimal, int]:
    items_total = Decimal("0.00")
    valid_item_count = 0
    for item in payload.get("items") or []:
        if not isinstance(item, Mapping):
            continue
        line_total = _field_decimal(item.get("line_total"))
        if line_total is None or line_total == Decimal("0.00"):
            continue
        if _item_is_discount(item) or line_total < Decimal("0.00"):
            items_total -= abs(line_total)
            continue
        items_total += line_total
        valid_item_count += 1
    return items_total.quantize(Decimal("0.01")), valid_item_count


def _is_derived_total(field: Any) -> bool:
    return isinstance(field, Mapping) and bool(field.get("derived_from_items"))


def _has_derived_total_issue(issues: list[dict[str, Any]]) -> bool:
    return any(issue.get("code") == "total_derived_from_items" for issue in issues)


def _fill_single_quantity_unit_price(item: MutableMapping[str, Any]) -> None:
    quantity = _field_positive_quantity(item.get("quantity"))
    if quantity != Decimal("1.000"):
        return

    line_total = item.get("line_total")
    line_total_amount = _field_decimal(line_total)
    if line_total_amount is None or line_total_amount <= Decimal("0.00"):
        return

    unit_price = item.get("unit_price")
    if not _needs_single_quantity_unit_price_fallback(unit_price, line_total_amount):
        return

    item["unit_price"] = _field_with_amount_value(line_total, line_total_amount)


def _needs_single_quantity_unit_price_fallback(unit_price: Any, line_total_amount: Decimal) -> bool:
    if isinstance(unit_price, Mapping) and unit_price.get("reviewed"):
        return False
    unit_price_amount = _field_decimal(unit_price)
    if unit_price_amount is None:
        return True
    if unit_price_amount != line_total_amount:
        return False
    return not parse_amounts_from_source_text(_field_source(unit_price))


def _field_with_amount_value(field: Any, amount: Decimal) -> dict[str, Any]:
    updated = _coerce_field(field)
    updated["value"] = str(amount)
    return updated


def _missing_source_evidence_issue(path: str, field: Any) -> dict[str, Any]:
    return _issue(
        path=path,
        code="missing_source_evidence",
        message="Amount source evidence is missing or does not contain a parseable amount.",
        extracted_value=_field_raw_value(field),
        source_text=_field_source(field),
    )


def _issue(
    *,
    path: str,
    code: str,
    message: str,
    extracted_value: Any,
    source_text: str,
    severity: str = "blocking",
) -> dict[str, Any]:
    return {
        "path": path,
        "code": code,
        "severity": severity,
        "message": message,
        "extracted_value": "" if extracted_value is None else str(extracted_value),
        "source_text": source_text,
    }


def _save_receipt_values(
    receipt: Receipt,
    raw_payload: Mapping[str, Any],
    payload: Mapping[str, Any],
    status: str,
    validation: ValidationResult,
) -> None:
    receipt.total_amount = _field_decimal(payload.get("total")) or Decimal("0.00")
    receipt.subtotal_amount = _field_decimal(payload.get("subtotal"))
    receipt.discount_amount = _field_decimal(payload.get("discount"))
    receipt.store_name = _field_raw_value(payload.get("store_name")) or None
    receipt.status = status
    receipt.extraction_result = {
        "raw_extraction": raw_payload,
        "applied_payload": payload,
        "validation": {
            "overall_confidence": validation.overall_confidence,
            "requires_review": validation.requires_review,
            "issues": validation.issues,
        },
    }
    receipt.save(
        update_fields=[
            "total_amount",
            "subtotal_amount",
            "discount_amount",
            "store_name",
            "status",
            "extraction_result",
            "updated_at",
        ]
    )


def _replace_receipt_items(
    receipt: Receipt,
    payload: Mapping[str, Any],
    items: list[ReceiptItemData] | None,
    *,
    item_embedding_fn: Callable[[str], list[float]] | None = None,
) -> None:
    receipt.items.all().delete()
    payload_items = payload.get("items") or []
    if items is None:
        items = [
            _payload_item_to_dataclass(item, item_embedding_fn=item_embedding_fn)
            for item in payload_items
        ]

    for index, item in enumerate(items):
        payload_item = payload_items[index] if index < len(payload_items) else None
        category_confidence = _item_category_confidence_for_storage(item, payload_item)
        ReceiptItem.objects.create(
            receipt=receipt,
            name=item.name,
            unit_price=_item_unit_price_for_storage(item),
            line_total=item.line_total,
            quantity=_positive_quantity_value(item.quantity) or Decimal("1.000"),
            category=item.category or Category.OTHER,
            category_confidence=category_confidence,
            embedding=item.embedding,
        )


def _payload_item_to_dataclass(
    item: Mapping[str, Any],
    *,
    item_embedding_fn: Callable[[str], list[float]] | None = None,
) -> ReceiptItemData:
    name = str(_field_raw_value(item.get("name")) or "")
    embedding = _item_embedding(name, item_embedding_fn)
    line_total = _field_decimal(item.get("line_total")) or Decimal("0.00")
    quantity = _field_positive_quantity(item.get("quantity")) or Decimal("1.000")
    return ReceiptItemData(
        name=name,
        unit_price=_optional_float(_payload_item_unit_price(item, line_total, quantity)),
        line_total=float(line_total),
        quantity=quantity,
        category=str(_field_raw_value(item.get("category")) or Category.OTHER),
        category_confidence=_field_confidence_or_none(item.get("category")),
        embedding=embedding,
    )


def _item_category_confidence_for_storage(
    item: ReceiptItemData,
    payload_item: Mapping[str, Any] | None,
) -> float | None:
    if item.category_confidence is not None:
        return _clamp_confidence(item.category_confidence)
    if isinstance(payload_item, Mapping):
        return _field_confidence_or_none(payload_item.get("category"))
    return None


def _field_confidence_or_none(field: Any) -> float | None:
    if isinstance(field, Mapping):
        value = field.get("confidence")
    else:
        value = getattr(field, "confidence", None)
    if value is None:
        return None
    return _clamp_confidence(value)


def _payload_item_unit_price(item: Mapping[str, Any], line_total: Decimal, quantity: Decimal) -> Decimal | None:
    unit_price = _field_decimal(item.get("unit_price"))
    if unit_price is not None:
        return unit_price
    if quantity == Decimal("1.000") and line_total > Decimal("0.00"):
        return line_total
    return None


def _item_unit_price_for_storage(item: ReceiptItemData) -> Decimal | None:
    unit_price = _field_decimal(item.unit_price)
    if unit_price is not None:
        return unit_price

    quantity = _positive_quantity_value(item.quantity) or Decimal("1.000")
    line_total = _field_decimal(item.line_total)
    if quantity == Decimal("1.000") and line_total is not None and line_total > Decimal("0.00"):
        return line_total
    return None


def _item_embedding(
    name: str,
    item_embedding_fn: Callable[[str], list[float]] | None,
) -> list[float] | None:
    if not item_embedding_fn or not name:
        return None
    try:
        return item_embedding_fn(name)
    except Exception:
        logger.warning("Failed to generate corrected item embedding for %s", name, exc_info=True)
        return None


def _coerce_field(value: Any, confidence: float = 1.0) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return _json_safe(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "value"):
        return {
            "value": _json_safe(getattr(value, "value")),
            "source_text": str(getattr(value, "source_text", "") or ""),
            "confidence": _clamp_confidence(getattr(value, "confidence", confidence)),
        }
    return {
        "value": _json_safe(value),
        "source_text": "" if value is None else str(value),
        "confidence": _clamp_confidence(confidence),
    }


def _merge_field_value(field: Any, value: Any) -> dict[str, Any]:
    merged = _coerce_field(field)
    merged["value"] = _json_safe(value)
    return merged


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {key: _json_safe(inner_value) for key, inner_value in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def _clamp_confidence(value: Any) -> float:
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        confidence = 0.0
    return min(max(confidence, 0.0), 1.0)


def _apply_review_action(
    receipt_id: str,
    form_data: Mapping[str, Any],
    *,
    approve: bool,
    user: Any,
    item_embedding_fn: Callable[[str], list[float]] | None = None,
) -> ReviewActionResult:
    with transaction.atomic():
        receipt = Receipt.objects.select_for_update().get(receipt_id=receipt_id)
        review = ReceiptExtractionReview.objects.select_for_update().get(receipt=receipt)
        corrected_payload = _build_corrected_payload(form_data, review.raw_extraction)
        validation = validate_receipt_extraction(corrected_payload)
        approved = approve and not validation.requires_review
        receipt_status = "completed" if approved else "needs_review"
        if approved and item_embedding_fn is None:
            item_embedding_fn = extract_info_service.generate_embedding
        if not approved:
            item_embedding_fn = None

        _save_receipt_values(receipt, review.raw_extraction, corrected_payload, receipt_status, validation)
        _replace_receipt_items(receipt, corrected_payload, items=None, item_embedding_fn=item_embedding_fn)

        review.corrected_payload = corrected_payload
        review.overall_confidence = validation.overall_confidence
        review.issues = validation.issues
        if approved:
            review.status = "approved"
            review.approved_by = _user_label(user)
            review.approved_at = timezone.now()
        else:
            review.status = "needs_review"
            review.approved_by = None
            review.approved_at = None
        review.save(
            update_fields=[
                "corrected_payload",
                "overall_confidence",
                "issues",
                "status",
                "approved_by",
                "approved_at",
                "updated_at",
            ]
        )

    return ReviewActionResult(
        status=receipt_status,
        approved=approved,
        validation=validation,
    )


def _build_corrected_payload(
    form_data: Mapping[str, Any],
    raw_extraction: Mapping[str, Any],
) -> dict[str, Any]:
    items = []
    for index in range(_form_int(form_data.get("item_count"), default=0)):
        if _form_truthy(form_data.get(f"item_{index}_delete")):
            continue
        items.append(_corrected_item(form_data, raw_extraction, index))

    return {
        "store_name": _corrected_field(
            form_data.get("store_name"),
            raw_extraction.get("store_name"),
        ),
        "subtotal": _corrected_field(
            form_data.get("subtotal_amount"),
            raw_extraction.get("subtotal"),
        ),
        "discount": _corrected_field(
            form_data.get("discount_amount"),
            raw_extraction.get("discount"),
        ),
        "total": _corrected_field(
            form_data.get("total_amount"),
            raw_extraction.get("total"),
        ),
        "items": items,
    }


def _corrected_item(
    form_data: Mapping[str, Any],
    raw_extraction: Mapping[str, Any],
    index: int,
) -> dict[str, Any]:
    raw_items = raw_extraction.get("items") or []
    raw_item = raw_items[index] if index < len(raw_items) else {}
    raw_line_total = raw_item.get("line_total") or raw_item.get("price")
    line_total_value = form_data.get(f"item_{index}_line_total")
    if line_total_value is None:
        line_total_value = form_data.get(f"item_{index}_price")
    return {
        "name": _corrected_field(form_data.get(f"item_{index}_name"), raw_item.get("name")),
        "is_discount": _item_is_discount(raw_item),
        "unit_price": _corrected_field(form_data.get(f"item_{index}_unit_price"), raw_item.get("unit_price")),
        "line_total": _corrected_field(line_total_value, raw_line_total),
        "quantity": _corrected_field(form_data.get(f"item_{index}_quantity") or "1", raw_item.get("quantity")),
        "category": _corrected_field(form_data.get(f"item_{index}_category"), raw_item.get("category")),
    }


def _corrected_field(value: Any, raw_field: Any) -> dict[str, Any]:
    return {
        "value": "" if value is None else str(value).strip(),
        "source_text": _field_source(raw_field),
        "confidence": 1.0,
        "reviewed": True,
    }


def _form_int(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _form_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _user_label(user: Any) -> str:
    if hasattr(user, "get_username"):
        username = user.get_username()
        if username:
            return username
    if hasattr(user, "username") and user.username:
        return str(user.username)
    return str(user)
