import asyncio
import logging
import os

from telegram import Bot

from receipt.formatting import format_quantity
from receipt.models import ReceiptExtractionReview

logger = logging.getLogger(__name__)


def send_receipt_processed_notification(receipt) -> bool:
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = (receipt.source_metadata or {}).get("chat_id")
    if not bot_token or chat_id in (None, ""):
        logger.warning("Skipping Telegram notification for receipt %s: missing token or chat_id", receipt.receipt_id)
        return False

    bot = Bot(token=bot_token)
    asyncio.run(
        bot.send_message(
            chat_id=chat_id,
            text=build_receipt_processed_message(receipt),
        )
    )
    return True


def build_receipt_processed_message(receipt) -> str:
    if receipt.status == "failed":
        return f"❌ Failed to process receipt {receipt.receipt_id}. Please try again."

    total_amount = float(receipt.total_amount or 0)
    items = list(receipt.items.all())
    if receipt.status == "needs_review":
        message_text = (
            f"⚠️ Receipt {receipt.receipt_id} needs manual review.\n"
            f"Total: ${total_amount:,.2f}\n"
            f"Issues: {_receipt_issue_count(receipt)}\n"
            f"Items Extracted: {len(items)}\n\nItems:\n"
        )
    else:
        message_text = (
            f"✅ Receipt {receipt.receipt_id} processed successfully!\n"
            f"Total: ${total_amount:,.2f}\n"
            f"Items Extracted: {len(items)}\n\nItems:\n"
        )

    for item in items:
        message_text += f"- {item.name} (x{format_quantity(item.quantity)}): ${item.line_total:,.2f}\n"
    return message_text


def _receipt_issue_count(receipt) -> int:
    try:
        return len(receipt.extraction_review.issues or [])
    except ReceiptExtractionReview.DoesNotExist:
        return 0


def build_bank_statement_processed_message(statement) -> str:
    from bank_statement.notifications import review_url

    if statement.status == "failed":
        text = "Failed to process bank statement."
        if statement.error_code == "invalid_response":
            text += "\nOpenAI returned an invalid response format."
        elif statement.error_message:
            text += f"\n{statement.error_message}"
    else:
        text = "Bank statement needs review." if statement.status == "needs_review" else "Bank statement approved."
        text += f"\nBank: {statement.bank_name[:120]}\nTransactions: {statement.transactions.count()}"
        text += f"\nFindings: {len(statement.validation_result.get('issues', []))}"
    text += f"\nStatement ID: {statement.pk}"
    link = review_url(statement.pk)
    text += f"\nReview: {link}" if link else "\nOpen Bank statements in the web app to review."
    return text


def send_bank_statement_processed_notification(statement) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = (statement.source_metadata or {}).get("chat_id")
    if not token or chat_id in (None, ""):
        logger.warning("Skipping Telegram notification for statement %s: missing token or chat", statement.pk)
        return False
    bot = Bot(token=token)
    asyncio.run(bot.send_message(chat_id=chat_id, text=build_bank_statement_processed_message(statement)))
    return True
