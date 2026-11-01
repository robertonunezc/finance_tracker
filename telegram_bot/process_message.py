import os
import sys
import logging
import io
import tempfile
import json
import re
import asyncio
import django
from pathlib import Path

from telegram import Update
from extract_info.ocr.tesseract_ocr import extract_text_from_receipt
from extract_info.services import  extract_receipt_text
from extract_info.tasks import process_file_task
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes, CallbackQueryHandler
from asgiref.sync import sync_to_async
from django.conf import settings
from handle_files.services.upload import UploadServiceFactory
from receipt.models import STATUS_CHOICES, Receipt, ReceiptItem, Category
from receipt import services as receipt_services
from bank_statement import services as statement_services
from bank_statement.notifications import review_url
from receipt.dataclasses import ReceiptData, ReceiptItem as ReceiptItemData, ReceiptUploadRequest
from jose import jwt
from datetime import datetime, timedelta
from decimal import Decimal

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)


# Initialize the services
upload_service = UploadServiceFactory.create('local')  # Use local volume uploads
ALLOWED_USERS = [int(user_id) for user_id in os.environ.get("ALLOWED_USERS").split(",")]
BANNED_FILE_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "banned.txt"))
_auth_lock = asyncio.Lock()


def get_receipt_user(update: Update) -> str:
    if update.message:
        return (
            update.message.from_user.username or
            update.message.from_user.first_name or
            f"user_{update.message.from_user.id}"
        )
    return 'anonymous'


async def reply_for_existing_receipt(update: Update, receipt_id: str, status: str, action: str) -> None:
    if action == "skip_completed":
        await update.message.reply_text(
            f"♻️ This receipt was already uploaded.\n\n"
            f"Receipt ID: `{receipt_id}`\n"
            f"Status: completed",
            parse_mode="Markdown"
        )
        return

    if action == "skip_needs_review":
        await update.message.reply_text(
            f"⚠️ This receipt is already waiting for manual review.\n\n"
            f"Receipt ID: `{receipt_id}`\n"
            f"Status: needs_review",
            parse_mode="Markdown"
        )
        return

    await update.message.reply_text(
        f"⏳ This receipt is already queued for processing.\n\n"
        f"Receipt ID: `{receipt_id}`\n"
        f"Status: {status}",
        parse_mode="Markdown"
    )

async def authenticate_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user_id = update.effective_user.id
    async with _auth_lock:
        banned_ids = _load_banned_ids()
        if user_id in banned_ids:
            await update.message.reply_text("User banned.")
            return False

        if user_id not in ALLOWED_USERS:
            # Permanently ban and notify
            _append_banned_id(user_id)
            await update.message.reply_text("User not authorized. You have been banned.")
            return False

        return True
  # Authenticate the user (permanent ban list stored in banned.txt)
def _load_banned_ids() -> set[int]:
    if not os.path.exists(BANNED_FILE_PATH):
        return set()
    with open(BANNED_FILE_PATH, "r", encoding="utf-8") as fh:
        return {int(line.strip()) for line in fh if line.strip().isdigit()}


def _append_banned_id(user_id: int) -> None:
    # Append once per new ban; caller ensures it is needed.
    with open(BANNED_FILE_PATH, "a", encoding="utf-8") as fh:
        fh.write(f"{user_id}\n")

  
    
async def process_receipt_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Process receipt image upload with shared receipt upload orchestration."""
    if not await authenticate_user(update, context):
        await update.message.reply_text("⛔You are not authorized to use this bot.")
        return

    receipt_id = None
    temp_file_path = None

    try:
        document_file, original_filename, file_suffix = await _telegram_receipt_file(update, context)
        if document_file is None:
            await update.message.reply_text("❌ No file found in the message.")
            return

        file_data = io.BytesIO()
        await document_file.download_to_memory(out=file_data)
        file_data.seek(0)

        with tempfile.NamedTemporaryFile(delete=False, suffix=file_suffix) as temp_file:
            temp_file.write(file_data.read())
            temp_file_path = temp_file.name

        chat_id = update.effective_chat.id if update.effective_chat else update.message.chat_id
        # TODO: Consider classify the receipt type (ticket vs statement) here before upload,
        # or let the user choose via inline keyboard
        result = await sync_to_async(receipt_services.prepare_receipt_upload)(
            ReceiptUploadRequest(
                user_id=get_receipt_user(update),
                source_file_path=temp_file_path,
                original_filename=original_filename,
                file_type="image",
                source_type="telegram",
                source_metadata={"chat_id": chat_id},
            )
        )
        receipt_id = result.receipt_id

        if not result.should_enqueue:
            await reply_for_existing_receipt(update, result.receipt_id, result.status, result.action)
            return

        await update.message.reply_text(
            f"✅ Receipt uploaded successfully!\n\n"
            f"Receipt ID: `{result.receipt_id}`\n"
            f"Status: {result.status}\n\n"
            f"Processing receipt data...",
            parse_mode="Markdown"
        )

        process_file_task.delay(
            receipt_id=result.receipt_id,
            file_path=result.image_url,
            file_type=result.file_type
        )
        logger.info(f"Handed off receipt {result.receipt_id} processing to Celery.")
    except Exception as e:
        logger.error(f"Error processing receipt: {e}", exc_info=True)
        if receipt_id:
            try:
                await sync_to_async(receipt_services.update_receipt)(receipt_id, status='failed')
            except Exception as update_error:
                logger.error(f"Failed to update receipt status: {update_error}")

        await update.message.reply_text(
            f"❌ Error initiating receipt processing: {str(e)}\n\n"
            f"Receipt ID: `{receipt_id if receipt_id else 'N/A'}`\n"
            f"Status: failed",
            parse_mode="Markdown"
        )
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except OSError as cleanup_error:
                logger.error(f"Failed to cleanup temp file {temp_file_path}: {cleanup_error}")


async def _telegram_receipt_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if message.photo:
        photo = message.photo[-1]
        return (
            await context.bot.get_file(photo.file_id),
            f"{photo.file_id}.jpg",
            ".jpg",
        )

    if message.document:
        document = message.document
        original_filename = document.file_name or f"{document.file_id}{_telegram_document_suffix(document)}"
        return (
            await context.bot.get_file(document.file_id),
            original_filename,
            Path(original_filename).suffix or _telegram_document_suffix(document),
        )

    return None, "", ".jpg"


def _telegram_document_suffix(document) -> str:
    mime_type = getattr(document, "mime_type", "")
    if mime_type == "image/png":
        return ".png"
    if mime_type == "image/jpeg":
        return ".jpg"
    suffix = Path(getattr(document, "file_name", "") or "").suffix
    return suffix or ".jpg"



async def process_voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Processing your voice message... 🎙️")
    # get audio file from telegram
    document = update.message.audio or update.message.voice
    if not document:
        await update.message.reply_text("❌ No file found in the message.")
        return
    
    document_file = await context.bot.get_file(document.file_id)
    file_data = io.BytesIO()
    await document_file.download_to_memory(out=file_data)
    file_data.seek(0)
    # upload to locally now 
    file_name = f"{document.file_id}.{document.mime_type.split('/')[-1]}"
    with tempfile.NamedTemporaryFile(delete=False, suffix=f".{document.mime_type.split('/')[-1]}") as temp_file:
        temp_file.write(file_data.read())
        temp_file_path = temp_file.name
    
    url = upload_service.upload_file(temp_file_path, file_name)
    logger.info(f"Voice message uploaded: {url}")
    
    # create receipt in db with status pending
    receipt_data = ReceiptData(
        user_id=update.effective_user.id,
        image_url=url,
        status='pending',
        source_type="telegram",
        source_metadata={"chat_id": update.effective_chat.id if update.effective_chat else update.message.chat_id},
    )
    created_receipt = await sync_to_async(receipt_services.create_receipt)(receipt_data)
    receipt_id = getattr(created_receipt, 'receipt_id', None)
    logger.info(f"Receipt {receipt_id} created with PENDING status")
    await update.message.reply_text(
        f"✅ Receipt uploaded successfully!\n\n"
        f"Receipt ID: `{receipt_id}`\n"
        f"Status: pending\n\n"
        f"Processing receipt data...",
        parse_mode="Markdown"
    )
    process_file_task.delay(
        receipt_id=receipt_id,
        file_path=url,
        file_type='audio'
    )
    logger.info(f"Handed off receipt {receipt_id} processing to Celery.")



async def process_bank_statement(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authenticate_user(update, context):
        return
    document = update.message.document
    if document is None:
        await update.message.reply_text("Send a PDF bank statement with selectable text.")
        return
    limit = getattr(settings, "BANK_STATEMENT_MAX_FILE_BYTES", 20 * 1024 * 1024)
    if getattr(document, "file_size", None) and document.file_size > limit:
        await update.message.reply_text("The PDF exceeds the statement upload limit.")
        return
    temp_path = None
    try:
        remote_file = await context.bot.get_file(document.file_id)
        with io.BytesIO() as content:
            await remote_file.download_to_memory(out=content)
            if content.getbuffer().nbytes > limit:
                raise ValueError("The PDF exceeds the statement upload limit.")
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as handle:
                temp_path = handle.name
                handle.write(content.getvalue())
        chat_id = update.effective_chat.id if update.effective_chat else update.message.chat_id
        result = await sync_to_async(statement_services.prepare_bank_statement_upload)(
            temp_path, document.file_name or f"{document.file_id}.pdf", "telegram",
            {"chat_id": chat_id, "uploader_id": update.effective_user.id},
        )
        if result.should_enqueue:
            text = f"Bank statement queued for processing.\nStatement ID: {result.statement_id}\nEvery extraction requires manual review."
        else:
            text = f"This bank statement already exists.\nStatement ID: {result.statement_id}\nStatus: {result.status.replace('_', ' ')}"
        link = review_url(result.statement_id)
        if link:
            text += f"\nReview: {link}"
        await update.message.reply_text(text)
    except (ValueError, statement_services.StatementDispatchError) as exc:
        await update.message.reply_text(f"Could not process the bank statement: {exc}")
    except Exception as exc:
        logger.error("Telegram statement upload failed (%s)", type(exc).__name__)
        await update.message.reply_text("Could not upload the bank statement. Please try again.")
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove a temporary statement download.")
