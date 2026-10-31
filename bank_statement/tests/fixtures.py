from datetime import date
from decimal import Decimal

from bank_statement.dataclasses import (
    Evidence,
    ExtractedValue,
    SourceDocument,
    SourcePage,
    StatementData,
    TransactionData,
)


CARD_TEXT = "\n".join([
    "BANCO EJEMPLO TARJETA DE CREDITO ****1234 MXN",
    "PERIODO 2026-10-01 A 2026-10-31",
    "SALDO ANTERIOR 10000.00",
    "2026-10-05 TIENDA CARGO 2000.00",
    "2026-10-10 PAGO ABONO 3000.00",
    "SALDO AL CORTE 9000.00",
    "TOTAL CARGOS 2000.00 ABONOS 3000.00",
])


def evidence(line, *, text=None, page=1, source_text=CARD_TEXT):
    return Evidence(page, line, line, text or source_text.splitlines()[line - 1])


def value(item, line, *, source_text=CARD_TEXT):
    return ExtractedValue(item, evidence(line, source_text=source_text))


def card_statement():
    source = SourceDocument((SourcePage(1, CARD_TEXT),))
    statement = StatementData(
        bank_name=value("BANCO EJEMPLO", 1),
        account_type=value("credit_card", 1),
        account_identifier=value("****1234", 1),
        currency=value("MXN", 1),
        period_start=value(date(2026, 10, 1), 2),
        period_end=value(date(2026, 10, 31), 2),
        opening_balance=value(Decimal("10000.00"), 3),
        closing_balance=value(Decimal("9000.00"), 6),
        total_increases=value(Decimal("2000.00"), 7),
        total_decreases=value(Decimal("3000.00"), 7),
        balance_basis="credit_posted_balance",
        processed_pages=(1,),
        transactions=(
            TransactionData(
                date=value(date(2026, 10, 5), 4),
                description=value("TIENDA", 4),
                amount=value(Decimal("2000.00"), 4),
                effect=value("increase", 4),
                source=evidence(4),
            ),
            TransactionData(
                date=value(date(2026, 10, 10), 5),
                description=value("PAGO", 5),
                amount=value(Decimal("3000.00"), 5),
                effect=value("decrease", 5),
                source=evidence(5),
            ),
        ),
    )
    return statement, source
