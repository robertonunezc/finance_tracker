"""Provider-independent data passed between extraction, validation and workflow."""

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class Evidence:
    page: int
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True)
class SourcePage:
    number: int
    text: str


@dataclass(frozen=True)
class SourceDocument:
    pages: tuple[SourcePage, ...]


@dataclass(frozen=True)
class ExtractedValue(Generic[T]):
    value: T | None = None
    evidence: Evidence | None = None
    origin: str = "model"
    correction_note: str = ""


@dataclass(frozen=True)
class TransactionData:
    date: ExtractedValue[date] = field(default_factory=ExtractedValue)
    posting_date: ExtractedValue[date] = field(default_factory=ExtractedValue)
    description: ExtractedValue[str] = field(default_factory=ExtractedValue)
    amount: ExtractedValue[Decimal] = field(default_factory=ExtractedValue)
    effect: ExtractedValue[str] = field(default_factory=ExtractedValue)
    running_balance: ExtractedValue[Decimal] = field(default_factory=ExtractedValue)
    reference: ExtractedValue[str] = field(default_factory=ExtractedValue)
    source: Evidence | None = None
    entry_type: str = "posted"
    row_id: str = ""


@dataclass(frozen=True)
class StatementData:
    bank_name: ExtractedValue[str] = field(default_factory=ExtractedValue)
    account_type: ExtractedValue[str] = field(default_factory=ExtractedValue)
    account_identifier: ExtractedValue[str] = field(default_factory=ExtractedValue)
    currency: ExtractedValue[str] = field(default_factory=ExtractedValue)
    period_start: ExtractedValue[date] = field(default_factory=ExtractedValue)
    period_end: ExtractedValue[date] = field(default_factory=ExtractedValue)
    opening_balance: ExtractedValue[Decimal] = field(default_factory=ExtractedValue)
    closing_balance: ExtractedValue[Decimal] = field(default_factory=ExtractedValue)
    total_increases: ExtractedValue[Decimal] = field(default_factory=ExtractedValue)
    total_decreases: ExtractedValue[Decimal] = field(default_factory=ExtractedValue)
    no_activity: ExtractedValue[bool] = field(default_factory=ExtractedValue)
    balance_basis: str = "unknown"
    transaction_order: str = "unknown"
    account_count: int = 1
    transactions: tuple[TransactionData, ...] = ()
    processed_pages: tuple[int, ...] = ()


@dataclass(frozen=True)
class ExtractionResult:
    statement: StatementData
    source: SourceDocument
    raw_extraction: dict[str, Any]


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    severity: str
    path: str
    message: str
    source: Evidence | None = None


@dataclass(frozen=True)
class ValidationResult:
    issues: tuple[ValidationIssue, ...]
    checks: dict[str, str]

    @property
    def has_blocking_issues(self) -> bool:
        return any(issue.severity == "blocking" for issue in self.issues)

    def to_payload(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


@dataclass(frozen=True)
class StatementUploadResult:
    statement_id: str
    status: str
    action: str
    should_enqueue: bool
    attempt_id: str


def _json_safe(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_safe(item) for item in value]
    return value


def statement_to_payload(statement: StatementData) -> dict[str, Any]:
    return _json_safe(asdict(statement))


def _read_value(payload, converter=None):
    payload = payload or {}
    item = payload.get("value")
    if item is not None and converter:
        item = converter(item)
    raw_evidence = payload.get("evidence")
    return ExtractedValue(
        item,
        Evidence(**raw_evidence) if raw_evidence else None,
        payload.get("origin", "model"),
        payload.get("correction_note", ""),
    )


def statement_from_payload(payload: dict[str, Any]) -> StatementData:
    fields = {}
    for name in ("bank_name", "account_type", "account_identifier", "currency", "no_activity"):
        fields[name] = _read_value(payload.get(name))
    for name in ("period_start", "period_end"):
        fields[name] = _read_value(payload.get(name), date.fromisoformat)
    for name in ("opening_balance", "closing_balance", "total_increases", "total_decreases"):
        fields[name] = _read_value(payload.get(name), Decimal)
    rows = []
    for raw in payload.get("transactions", []):
        row = {name: _read_value(raw.get(name)) for name in ("description", "effect", "reference")}
        for name in ("date", "posting_date"):
            row[name] = _read_value(raw.get(name), date.fromisoformat)
        for name in ("amount", "running_balance"):
            row[name] = _read_value(raw.get(name), Decimal)
        rows.append(TransactionData(
            **row,
            source=Evidence(**raw["source"]) if raw.get("source") else None,
            entry_type=raw.get("entry_type", "posted"),
            row_id=raw.get("row_id", ""),
        ))
    return StatementData(
        **fields,
        balance_basis=payload.get("balance_basis", "unknown"),
        transaction_order=payload.get("transaction_order", "unknown"),
        account_count=payload.get("account_count", 1),
        transactions=tuple(rows),
        processed_pages=tuple(payload.get("processed_pages", ())),
    )


def source_to_payload(source: SourceDocument) -> list[dict[str, Any]]:
    return [asdict(page) for page in source.pages]


def source_from_payload(payload: list[dict[str, Any]]) -> SourceDocument:
    return SourceDocument(tuple(SourcePage(**page) for page in payload))
