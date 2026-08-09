import csv
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


MISSING = object()
PERCENT_QUANTUM = Decimal("0.01")
CONFIDENCE_QUANTUM = Decimal("0.0001")

RECEIPT_FIELDS = {
    "store_name": "text",
    "subtotal": "amount",
    "discount": "amount",
    "total": "amount",
}
ITEM_FIELDS = {
    "name": "text",
    "unit_price": "amount",
    "line_total": "amount",
    "quantity": "quantity",
    "category": "text",
}
OPTIONAL_BLANK_FIELDS = {"subtotal", "discount", "items.unit_price"}


@dataclass(frozen=True)
class FieldOutcome:
    review_id: int
    receipt_id: str
    field_path: str
    field_name: str
    confidence: Decimal | None
    is_correct: bool
    raw_value: Any
    corrected_value: Any


@dataclass
class FieldStats:
    total_count: int = 0
    correct_count: int = 0
    wrong_count: int = 0

    @property
    def wrong_pct(self) -> Decimal:
        return percentage(self.wrong_count, self.total_count)

    def record(self, outcome: FieldOutcome) -> None:
        self.total_count += 1
        if outcome.is_correct:
            self.correct_count += 1
        else:
            self.wrong_count += 1


@dataclass(frozen=True)
class ConfidenceSummary:
    review_count: int
    field_count: int
    correct_count: int
    wrong_count: int
    high_confidence_total: int
    high_confidence_wrong: int
    low_confidence_total: int
    low_confidence_correct: int
    missing_confidence_total: int
    by_field: dict[str, FieldStats]

    @property
    def high_confidence_wrong_pct(self) -> Decimal:
        return percentage(self.high_confidence_wrong, self.high_confidence_total)

    @property
    def low_confidence_correct_pct(self) -> Decimal:
        return percentage(self.low_confidence_correct, self.low_confidence_total)


def analyze_reviews(reviews: Iterable[Any]) -> tuple[list[FieldOutcome], int]:
    outcomes: list[FieldOutcome] = []
    review_count = 0
    for review in reviews:
        review_count += 1
        outcomes.extend(
            analyze_payload_pair(
                review_id=review.id,
                receipt_id=str(review.receipt.receipt_id),
                raw_extraction=review.raw_extraction or {},
                corrected_payload=review.corrected_payload or {},
            )
        )
    return outcomes, review_count


def analyze_payload_pair(
    *,
    review_id: int,
    receipt_id: str,
    raw_extraction: Mapping[str, Any],
    corrected_payload: Mapping[str, Any],
) -> list[FieldOutcome]:
    outcomes: list[FieldOutcome] = []

    for field_name, comparison_type in RECEIPT_FIELDS.items():
        outcomes.extend(
            _compare_field(
                review_id=review_id,
                receipt_id=receipt_id,
                field_path=field_name,
                field_name=field_name,
                comparison_type=comparison_type,
                raw_field=raw_extraction.get(field_name, MISSING),
                corrected_field=corrected_payload.get(field_name, MISSING),
            )
        )

    raw_items = _payload_items(raw_extraction)
    corrected_items = _payload_items(corrected_payload)
    for index in range(max(len(raw_items), len(corrected_items))):
        raw_item = raw_items[index] if index < len(raw_items) else {}
        corrected_item = corrected_items[index] if index < len(corrected_items) else {}
        for field_name, comparison_type in ITEM_FIELDS.items():
            grouped_field_name = f"items.{field_name}"
            outcomes.extend(
                _compare_field(
                    review_id=review_id,
                    receipt_id=receipt_id,
                    field_path=f"items[{index}].{field_name}",
                    field_name=grouped_field_name,
                    comparison_type=comparison_type,
                    raw_field=_item_field(raw_item, field_name),
                    corrected_field=_item_field(corrected_item, field_name),
                )
            )

    return outcomes


def summarize_outcomes(
    outcomes: Iterable[FieldOutcome],
    *,
    review_count: int,
    threshold: Decimal | float | str,
) -> ConfidenceSummary:
    threshold_value = _decimal_confidence(threshold) or Decimal("0.80")
    materialized_outcomes = list(outcomes)
    by_field: dict[str, FieldStats] = defaultdict(FieldStats)

    high_confidence_total = 0
    high_confidence_wrong = 0
    low_confidence_total = 0
    low_confidence_correct = 0
    missing_confidence_total = 0

    for outcome in materialized_outcomes:
        by_field[outcome.field_name].record(outcome)
        if outcome.confidence is None:
            missing_confidence_total += 1
        elif outcome.confidence >= threshold_value:
            high_confidence_total += 1
            if not outcome.is_correct:
                high_confidence_wrong += 1
        else:
            low_confidence_total += 1
            if outcome.is_correct:
                low_confidence_correct += 1

    correct_count = sum(1 for outcome in materialized_outcomes if outcome.is_correct)
    wrong_count = len(materialized_outcomes) - correct_count
    return ConfidenceSummary(
        review_count=review_count,
        field_count=len(materialized_outcomes),
        correct_count=correct_count,
        wrong_count=wrong_count,
        high_confidence_total=high_confidence_total,
        high_confidence_wrong=high_confidence_wrong,
        low_confidence_total=low_confidence_total,
        low_confidence_correct=low_confidence_correct,
        missing_confidence_total=missing_confidence_total,
        by_field=dict(by_field),
    )


def write_outcomes_csv(outcomes: Iterable[FieldOutcome], path: str) -> None:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "review_id",
        "receipt_id",
        "field_path",
        "field_name",
        "confidence",
        "is_correct",
        "raw_value",
        "corrected_value",
    ]
    with output_path.open("w", newline="") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        writer.writeheader()
        for outcome in outcomes:
            writer.writerow({
                "review_id": outcome.review_id,
                "receipt_id": outcome.receipt_id,
                "field_path": outcome.field_path,
                "field_name": outcome.field_name,
                "confidence": format_confidence(outcome.confidence),
                "is_correct": outcome.is_correct,
                "raw_value": format_value(outcome.raw_value),
                "corrected_value": format_value(outcome.corrected_value),
            })


def percentage(numerator: int, denominator: int) -> Decimal:
    if denominator == 0:
        return Decimal("0.00")
    return (Decimal(numerator) * Decimal("100") / Decimal(denominator)).quantize(PERCENT_QUANTUM)


def format_confidence(confidence: Decimal | None) -> str:
    if confidence is None:
        return ""
    return str(confidence.normalize())


def format_value(value: Any) -> str:
    if value is MISSING or value is None:
        return ""
    return str(value)


def _compare_field(
    *,
    review_id: int,
    receipt_id: str,
    field_path: str,
    field_name: str,
    comparison_type: str,
    raw_field: Any,
    corrected_field: Any,
) -> list[FieldOutcome]:
    if not _should_compare(field_name, raw_field, corrected_field):
        return []

    raw_value = _field_value(raw_field)
    corrected_value = _field_value(corrected_field)
    return [
        FieldOutcome(
            review_id=review_id,
            receipt_id=receipt_id,
            field_path=field_path,
            field_name=field_name,
            confidence=_field_confidence(raw_field),
            is_correct=(
                _normalized_value(raw_value, comparison_type)
                == _normalized_value(corrected_value, comparison_type)
            ),
            raw_value=raw_value,
            corrected_value=corrected_value,
        )
    ]


def _should_compare(field_name: str, raw_field: Any, corrected_field: Any) -> bool:
    if raw_field is MISSING and corrected_field is MISSING:
        return False
    if (
        field_name in OPTIONAL_BLANK_FIELDS
        and _value_is_blank(_field_value(raw_field))
        and _value_is_blank(_field_value(corrected_field))
    ):
        return False
    return True


def _payload_items(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = payload.get("items") or []
    return [item if isinstance(item, Mapping) else {} for item in items]


def _item_field(item: Mapping[str, Any], field_name: str) -> Any:
    if field_name == "line_total":
        return item.get("line_total", item.get("price", MISSING))
    return item.get(field_name, MISSING)


def _field_value(field: Any) -> Any:
    if field is MISSING:
        return MISSING
    if isinstance(field, Mapping):
        return field.get("value")
    return field


def _field_confidence(field: Any) -> Decimal | None:
    if not isinstance(field, Mapping):
        return None
    return _decimal_confidence(field.get("confidence"))


def _decimal_confidence(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        confidence = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return (
        min(max(confidence, Decimal("0")), Decimal("1"))
        .quantize(CONFIDENCE_QUANTUM)
        .normalize()
    )


def _normalized_value(value: Any, comparison_type: str) -> Any:
    if comparison_type == "amount":
        return _normalized_decimal(value, Decimal("0.01"))
    if comparison_type == "quantity":
        return _normalized_decimal(value, Decimal("0.001"))
    return _normalized_text(value)


def _normalized_decimal(value: Any, quantum: Decimal) -> Decimal | str | None:
    if _value_is_blank(value):
        return None
    try:
        return Decimal(str(value).replace("$", "").replace(",", "").strip()).quantize(quantum)
    except (InvalidOperation, ValueError):
        return f"invalid:{_normalized_text(value)}"


def _normalized_text(value: Any) -> str | None:
    if _value_is_blank(value):
        return None
    return " ".join(str(value).strip().split()).casefold()


def _value_is_blank(value: Any) -> bool:
    return value is MISSING or value is None or str(value).strip() == ""
