"""Statement business workflow. Extraction and validation remain separate."""

from datetime import timedelta
from dataclasses import replace
import hashlib
import logging
from pathlib import Path
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from handle_files.services.upload import LocalUploadService
from extract_info.bank_statement import ExtractionError, extract_bank_statement
from bank_statement.dataclasses import StatementUploadResult, source_to_payload, statement_to_payload
from bank_statement.models import BankStatement
from bank_statement.validation import validate_bank_statement
from ._persistence import contextual_validation, save_candidate_rows

logger = logging.getLogger(__name__)


class StatementDispatchError(RuntimeError):
    pass


def statement_source_path(statement):
    root = Path(settings.MEDIA_ROOT).resolve()
    managed = (root / "uploads" / "bank_statements").resolve()
    key = Path(statement.source_key)
    candidate = (root / key).resolve()
    if key.is_absolute() or not candidate.is_relative_to(managed) or candidate == managed:
        raise ValueError("Invalid statement source path.")
    return candidate


def _copy_source(path):
    directory = Path(settings.MEDIA_ROOT).resolve() / "uploads" / "bank_statements"
    uploader = LocalUploadService(base_directory=str(directory))
    copied = Path(uploader.upload_file(str(path), f"{uuid.uuid4().hex}.pdf"))
    return str(copied.relative_to(Path(settings.MEDIA_ROOT).resolve()))


def _enqueue(statement_id, attempt_id):
    from bank_statement.tasks import process_bank_statement_task
    try:
        process_bank_statement_task.delay(str(statement_id), str(attempt_id))
    except Exception as exc:
        BankStatement.objects.filter(pk=statement_id, attempt_id=attempt_id, status="pending").update(
            status="failed", error_code="dispatch_failed", error_message="Could not queue processing. Reupload this file to retry.",
            version=F("version") + 1, updated_at=timezone.now(),
        )
        raise StatementDispatchError("Could not queue statement processing. Reupload this file to retry.") from exc


def _upload_result(record, action, enqueue, should_enqueue):
    if enqueue and should_enqueue:
        transaction.on_commit(lambda: _enqueue(record.pk, record.attempt_id))
    return StatementUploadResult(str(record.pk), record.status, action, should_enqueue, str(record.attempt_id))


def _reuse_upload(record_id, path, *, enqueue):
    with transaction.atomic():
        record = BankStatement.objects.select_for_update().get(pk=record_id)
        timeout = timedelta(seconds=getattr(settings, "BANK_STATEMENT_PROCESSING_TIMEOUT", 900))
        started = record.processing_started_at or record.updated_at
        expired = record.status in {"pending", "processing"} and started < timezone.now() - timeout
        if record.status != "failed" and not expired:
            return _upload_result(record, f"skip_{record.status}", enqueue, False)
        if not statement_source_path(record).is_file():
            record.source_key = _copy_source(path)
        record.status = "pending"
        record.attempt_id = uuid.uuid4()
        record.processing_started_at = None
        record.error_code = record.error_message = ""
        record.version += 1
        record.save()
        return _upload_result(record, "retry", enqueue, True)


def prepare_bank_statement_upload(path, filename, source_type, source_metadata, *, enqueue=True):
    path = Path(path)
    if path.stat().st_size > getattr(settings, "BANK_STATEMENT_MAX_FILE_BYTES", 20 * 1024 * 1024):
        raise ValueError("The PDF exceeds the statement upload limit.")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        first = handle.read(1024)
        if b"%PDF-" not in first:
            raise ValueError("Upload a valid PDF bank statement.")
        digest.update(first)
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    owner = getattr(settings, "BANK_STATEMENT_FINANCE_OWNER", "personal")
    file_hash = digest.hexdigest()
    existing = BankStatement.objects.filter(owner_key=owner, file_hash=file_hash).first()
    if existing:
        return _reuse_upload(existing.pk, path, enqueue=enqueue)
    source_key = _copy_source(path)
    try:
        with transaction.atomic():
            record = BankStatement.objects.create(
                owner_key=owner, file_hash=file_hash, source_key=source_key,
                original_filename=Path(filename or "statement.pdf").name[:255],
                source_type=source_type, source_metadata=source_metadata or {},
            )
            return _upload_result(record, "created", enqueue, True)
    except IntegrityError:
        # This newly generated UUID copy is not referenced by the winning row.
        unused = Path(settings.MEDIA_ROOT) / source_key
        unused.unlink(missing_ok=True)
        winner = BankStatement.objects.get(owner_key=owner, file_hash=file_hash)
        return _reuse_upload(winner.pk, path, enqueue=enqueue)


def _schedule_notification(statement_id):
    def send():
        from bank_statement.tasks import notify_bank_statement_task
        try:
            notify_bank_statement_task.delay(str(statement_id))
        except Exception as exc:
            logger.error("Statement notification enqueue failed for %s (%s)", statement_id, type(exc).__name__)
    transaction.on_commit(send)


def process_bank_statement(statement_id, attempt_id):
    with transaction.atomic():
        record = BankStatement.objects.select_for_update().get(pk=statement_id)
        if record.status != "pending" or str(record.attempt_id) != str(attempt_id):
            return False
        record.status = "processing"
        record.processing_started_at = timezone.now()
        record.version += 1
        record.save()
    try:
        extraction = extract_bank_statement(str(statement_source_path(record)))
        statement = replace(extraction.statement, transactions=tuple(
            replace(row, row_id=uuid.uuid4().hex) for row in extraction.statement.transactions
        ))
        validation = validate_bank_statement(statement, extraction.source)
        with transaction.atomic():
            record = BankStatement.objects.select_for_update().get(pk=statement_id)
            if record.status != "processing" or str(record.attempt_id) != str(attempt_id):
                return False
            validation = contextual_validation(record, statement, validation)
            record.raw_extraction = extraction.raw_extraction
            record.extraction_payload = statement_to_payload(statement)
            record.corrected_payload = None
            record.source_pages = source_to_payload(extraction.source)
            record.initial_validation = record.validation_result = validation.to_payload()
            save_candidate_rows(record, statement, validation)
            record.status = "needs_review"
            record.processing_started_at = None
            record.error_code = record.error_message = ""
            record.version += 1
            record.save()
            _schedule_notification(record.pk)
        return True
    except Exception as exc:
        code = exc.code if isinstance(exc, ExtractionError) else "processing_error"
        message = str(exc) if isinstance(exc, ExtractionError) else "Statement processing failed. Reupload the file to retry."
        logger.error("Statement processing failed for %s (%s)", statement_id, code)
        with transaction.atomic():
            record = BankStatement.objects.select_for_update().get(pk=statement_id)
            if record.status != "processing" or str(record.attempt_id) != str(attempt_id):
                return False
            record.status = "failed"
            record.error_code, record.error_message = code, message
            record.processing_started_at = None
            record.version += 1
            record.save()
            _schedule_notification(record.pk)
        return False


# Public business operations; their private implementation avoids a sprawling
# workflow file while keeping callers at the same business-module interface.
from ._review import InvalidCorrectionError, ReviewConflict, approve_bank_statement, save_corrections  # noqa: E402
