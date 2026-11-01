"""Source-specific notification dispatch, independent from extraction."""

from django.conf import settings
from django.urls import reverse

from bank_statement.models import BankStatement


def review_url(statement_id):
    base = getattr(settings, "APPLICATION_BASE_URL", "").rstrip("/")
    return base + reverse("bank-statements:detail", args=[statement_id]) if base else ""


def notify_bank_statement(statement_id):
    statement = BankStatement.objects.filter(pk=statement_id).first()
    if statement is None or statement.source_type != "telegram" or statement.status not in {"needs_review", "failed", "approved"}:
        return False
    from telegram_bot.notifications import send_bank_statement_processed_notification
    return send_bank_statement_processed_notification(statement)
