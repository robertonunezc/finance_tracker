"""OpenAI response contracts. Workflow and financial checks live elsewhere."""

from datetime import date
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class ResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceEvidence(ResponseModel):
    page: int = Field(ge=1)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    text: str


class ValueField(ResponseModel, Generic[T]):
    value: T | None
    evidence: SourceEvidence | None


class StatementHeader(ResponseModel):
    bank_name: ValueField[str]
    account_type: ValueField[Literal["credit_card", "debit"]]
    account_identifier: ValueField[str]
    currency: ValueField[str]
    period_start: ValueField[date]
    period_end: ValueField[date]
    opening_balance: ValueField[str]
    closing_balance: ValueField[str]
    total_increases: ValueField[str]
    total_decreases: ValueField[str]
    no_activity: ValueField[bool]
    balance_basis: Literal["credit_posted_balance", "debit_funds", "unknown"]
    transaction_order: Literal["ascending", "descending", "unknown"]
    account_count: int = Field(ge=1)


class TransactionRow(ResponseModel):
    date: ValueField[date]
    posting_date: ValueField[date]
    description: ValueField[str]
    amount: ValueField[str]
    effect: ValueField[Literal["increase", "decrease"]]
    running_balance: ValueField[str]
    reference: ValueField[str]
    source: SourceEvidence | None
    entry_type: Literal["posted", "future_installment", "informational"]


class TransactionPage(ResponseModel):
    page_number: int = Field(ge=1)
    rows: list[TransactionRow]
