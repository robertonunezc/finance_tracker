import logging
import mimetypes
import os
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Count
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from extract_info.tasks import process_file_task
from receipt import extraction_review
from receipt import services as receipt_services
from receipt.dataclasses import ReceiptUploadRequest
from receipt.formatting import format_quantity
from receipt.forms import ReceiptUploadForm
from receipt.models import Category, Receipt, ReceiptExtractionReview
from bank_statement import services as statement_services

logger = logging.getLogger(__name__)


@staff_member_required
def receipt_list(request):
    receipts = (
        Receipt.objects.filter(is_active=True)
        .annotate(item_count=Count("items"))
        .order_by("-updated_at", "-created_at")
    )
    return render(request, "receipt/list.html", {"receipts": receipts})


@staff_member_required
@require_POST
def reprocess_receipt(request, receipt_id):
    receipt = get_object_or_404(Receipt, receipt_id=receipt_id, is_active=True)
    if not receipt.image_url:
        messages.error(request, "Receipt cannot be reprocessed because it has no source file.")
        return redirect(reverse("receipt-review:list"))

    receipt = receipt_services.reset_receipt_for_reprocessing(str(receipt.receipt_id))
    file_type = receipt_services.infer_receipt_file_type(receipt.image_url)
    try:
        process_file_task.delay(
            receipt_id=str(receipt.receipt_id),
            file_path=receipt.image_url,
            file_type=file_type,
        )
    except Exception:
        logger.exception("Failed to enqueue receipt reprocessing for %s", receipt.receipt_id)
        messages.error(request, "Receipt was reset but could not be queued for reprocessing.")
    else:
        messages.success(request, f"Receipt {receipt.receipt_id} queued for reprocessing.")
    return redirect(reverse("receipt-review:list"))


@staff_member_required
@require_POST
def delete_receipt(request, receipt_id):
    receipt = get_object_or_404(Receipt, receipt_id=receipt_id, is_active=True)
    receipt_services.deactivate_receipt(str(receipt.receipt_id))
    messages.success(request, "Receipt deleted.")
    return redirect(reverse("receipt-review:list"))


@staff_member_required
def upload(request):
    if request.method == "POST":
        form = ReceiptUploadForm(request.POST, request.FILES)
        if form.is_valid():
            temp_file_path = None
            uploaded_file = form.cleaned_data["document"]
            try:
                temp_file_path = _write_uploaded_receipt_file(uploaded_file)
                if form.cleaned_data["file_type"] == "pdf":
                    statement_result = statement_services.prepare_bank_statement_upload(
                        temp_file_path, uploaded_file.name, "manual_upload", {},
                    )
                    messages.success(request, "Bank statement queued for processing." if statement_result.should_enqueue else f"Bank statement already exists with status {statement_result.status}.")
                    return redirect("bank-statements:detail", statement_id=statement_result.statement_id)
                result = receipt_services.prepare_receipt_upload(
                    ReceiptUploadRequest(
                        user_id=_receipt_upload_user_id(request.user),
                        source_file_path=temp_file_path,
                        original_filename=uploaded_file.name,
                        file_type=form.cleaned_data["file_type"],
                        source_type="manual_upload",
                        source_metadata={},
                    )
                )
                if result.should_enqueue:
                    process_file_task.delay(
                        receipt_id=result.receipt_id,
                        file_path=result.image_url,
                        file_type=result.file_type,
                    )
                    messages.success(
                        request,
                        f"Receipt {result.receipt_id} uploaded successfully and queued for processing.",
                    )
                else:
                    messages.info(
                        request,
                        f"Receipt {result.receipt_id} already exists with status {result.status}.",
                    )
                return redirect(reverse("receipt-review:upload"))
            except Exception:
                logger.exception("Manual receipt upload failed")
                form.add_error("document", "Could not upload the file. Please try again.")
            finally:
                if temp_file_path and os.path.exists(temp_file_path):
                    try:
                        os.unlink(temp_file_path)
                    except OSError:
                        logger.warning("Failed to remove temporary upload file %s", temp_file_path)
    else:
        form = ReceiptUploadForm()

    return render(request, "receipt/upload.html", {"form": form})


def _write_uploaded_receipt_file(uploaded_file):
    suffix = Path(uploaded_file.name or "").suffix.lower()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
        for chunk in uploaded_file.chunks():
            temp_file.write(chunk)
        return temp_file.name


def _receipt_upload_user_id(user):
    return user.get_username() or str(user.pk)


@staff_member_required
def review_queue(request):
    reviews = (
        ReceiptExtractionReview.objects.select_related("receipt")
        .prefetch_related("receipt__items")
        .filter(status="needs_review", receipt__status="needs_review", receipt__is_active=True)
        .annotate(item_count=Count("receipt__items"))
        .order_by("-updated_at")
    )
    rows = [
        {
            "review": review,
            "receipt": review.receipt,
            "first_item": review.receipt.items.first(),
            "issue_count": len(review.issues or []),
        }
        for review in reviews
    ]
    return render(
        request,
        "receipt/review_queue.html",
        {
            "rows": rows,
        },
    )


@staff_member_required
def review_detail(request, receipt_id):
    receipt = get_object_or_404(
        Receipt.objects.prefetch_related("items"),
        receipt_id=receipt_id,
        is_active=True,
    )
    review = get_object_or_404(ReceiptExtractionReview, receipt=receipt)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "approve":
            result = extraction_review.approve_review(
                str(receipt.receipt_id),
                request.POST,
                request.user,
            )
            if result.approved:
                messages.success(request, "Receipt approved.")
                return redirect(reverse("receipt-review:queue"))
            messages.error(request, "Approval blocked. Resolve the remaining issues.")
        else:
            extraction_review.save_review_corrections(str(receipt.receipt_id), request.POST)
            messages.success(request, "Corrections saved.")
        return redirect(reverse("receipt-review:detail", args=[receipt.receipt_id]))

    issue_map = _group_issues_by_path(review.issues or [])
    display_payload = _review_display_payload(receipt, review)
    item_rows = _build_item_rows(receipt, display_payload, issue_map)
    return render(
        request,
        "receipt/review_detail.html",
        {
            "receipt": receipt,
            "source_image_url": _source_image_url(receipt),
            "receipt_field_values": _receipt_field_values(display_payload),
            "review": review,
            "item_rows": item_rows,
            "category_options": Category.choices,
            "receipt_field_issues": {
                "store_name": issue_map.get("store_name", []),
                "total": issue_map.get("total", []),
                "subtotal": issue_map.get("subtotal", []),
                "discount": issue_map.get("discount", []),
                "items": issue_map.get("items", []),
            },
        },
    )


@staff_member_required
def review_source(request, receipt_id):
    receipt = get_object_or_404(Receipt, receipt_id=receipt_id, is_active=True)
    image_url = receipt.image_url or ""
    if image_url.startswith(("http://", "https://")):
        return redirect(image_url)

    source_path = _local_source_path(image_url)
    if not source_path or not source_path.is_file():
        raise Http404("Receipt source image not found.")

    content_type, _ = mimetypes.guess_type(source_path.name)
    return FileResponse(open(source_path, "rb"), content_type=content_type or "application/octet-stream")


def _group_issues_by_path(issues):
    grouped = {}
    for issue in issues:
        grouped.setdefault(issue.get("path", ""), []).append(issue)
    return grouped


def _review_display_payload(receipt, review):
    if review.corrected_payload:
        return review.corrected_payload
    extraction_result = receipt.extraction_result or {}
    return extraction_result.get("applied_payload") or review.raw_extraction or {}


def _receipt_field_values(payload):
    return {
        "store_name": _field_display(payload.get("store_name")),
        "total": _field_display(payload.get("total")),
        "subtotal": _field_display(payload.get("subtotal")),
        "discount": _field_display(payload.get("discount")),
    }


def _build_item_rows(receipt, payload, issue_map):
    payload_items = payload.get("items") or []
    if payload_items:
        rows = [
            {
                "index": index,
                "item": {
                    "name": _field_display(item.get("name")),
                    "quantity": format_quantity(_field_display(item.get("quantity"), default="1")),
                    "unit_price": _field_display(item.get("unit_price")),
                    "line_total": _field_display(item.get("line_total") or item.get("price")),
                    "category": _field_display(item.get("category"), default=Category.OTHER),
                },
            }
            for index, item in enumerate(payload_items)
        ]
    else:
        rows = [
            {
                "index": index,
                "item": {
                    "name": item.name,
                    "quantity": format_quantity(item.quantity),
                    "unit_price": f"{item.unit_price:.2f}" if item.unit_price is not None else "",
                    "line_total": f"{item.line_total:.2f}",
                    "category": item.category,
                },
            }
            for index, item in enumerate(receipt.items.all())
        ]

    for row in rows:
        index = row["index"]
        row["issues"] = {
            "name": issue_map.get(f"items[{index}].name", []),
            "quantity": issue_map.get(f"items[{index}].quantity", []),
            "unit_price": issue_map.get(f"items[{index}].unit_price", []),
            "line_total": issue_map.get(f"items[{index}].line_total", []),
            "category": issue_map.get(f"items[{index}].category", []),
        }
    return rows


def _field_display(field, *, default=""):
    value = extraction_review.field_value(field)
    if value in (None, ""):
        return default
    return str(value)


def _source_image_url(receipt):
    if not receipt.image_url:
        return ""
    return reverse("receipt-review:source", args=[receipt.receipt_id])


def _local_source_path(image_url):
    parsed = urlparse(image_url)
    if parsed.scheme or parsed.netloc:
        return None

    relative_path = unquote(parsed.path).lstrip("/")
    media_prefix = str(settings.MEDIA_URL).strip("/")
    if media_prefix and relative_path.startswith(f"{media_prefix}/"):
        relative_path = relative_path[len(media_prefix) + 1:]

    media_root = Path(settings.MEDIA_ROOT).resolve()
    candidate = (media_root / relative_path).resolve()
    try:
        candidate.relative_to(media_root)
    except ValueError:
        return None
    return candidate
