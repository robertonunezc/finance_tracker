from pathlib import Path
import tempfile

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django import forms as django_forms

from bank_statement import services
from bank_statement.forms import StatementReviewForm, StatementUploadForm, TransactionFormSet, corrected_payload, header_initial, rows_initial
from bank_statement.models import BankAccount, BankStatement
from ._persistence import masked_identifier
from ._presentation import review_presentation


def _owner():
    return getattr(settings, "BANK_STATEMENT_FINANCE_OWNER", "personal")


def _statement(statement_id):
    return get_object_or_404(BankStatement.objects.select_related("account").prefetch_related("transactions"), pk=statement_id, owner_key=_owner())


@staff_member_required
def statement_list(request):
    statements = BankStatement.objects.filter(owner_key=_owner()).annotate(transaction_count=Count("transactions"))
    return render(request, "bank_statement/list.html", {"statements": statements})


@staff_member_required
def upload(request):
    form = StatementUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        document = form.cleaned_data["document"]
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as handle:
                temp_path = handle.name
                for chunk in document.chunks():
                    handle.write(chunk)
            result = services.prepare_bank_statement_upload(temp_path, document.name, "manual_upload", {})
            messages.success(request, "Statement queued for processing." if result.should_enqueue else f"This statement already exists with status {result.status}.")
            return redirect("bank-statements:detail", statement_id=result.statement_id)
        except (ValueError, services.StatementDispatchError) as exc:
            form.add_error("document", str(exc))
        except Exception:
            form.add_error("document", "Could not upload the statement. Please try again.")
        finally:
            if temp_path:
                Path(temp_path).unlink(missing_ok=True)
    return render(request, "bank_statement/upload.html", {"form": form})


@staff_member_required
def detail(request, statement_id):
    record = _statement(statement_id)
    payload = record.corrected_payload or record.extraction_payload
    editable = record.status == "needs_review"
    header = StatementReviewForm(request.POST if request.method == "POST" else None, initial=header_initial(record, payload), owner_key=record.owner_key)
    rows = TransactionFormSet(request.POST if request.method == "POST" else None, initial=rows_initial(payload), prefix="rows")
    status = 200
    if request.method == "POST":
        if not editable:
            return render(request, "bank_statement/detail.html", {"statement": record, "editable": False, "issues": record.validation_result.get("issues", []), "conflict": "This statement is not editable."}, status=409)
        if header.is_valid() and rows.is_valid():
            try:
                submitted = corrected_payload(payload, header.cleaned_data, rows.forms)
                with transaction.atomic():
                    account = header.cleaned_data["account"]
                    if header.cleaned_data["new_account_label"]:
                        account = BankAccount.objects.create(
                            owner_key=record.owner_key, label=header.cleaned_data["new_account_label"],
                            bank_name=header.cleaned_data["bank_name"], account_type=header.cleaned_data["account_type"],
                            currency=header.cleaned_data["currency"], masked_identifier=masked_identifier(header.cleaned_data["account_identifier"]),
                        )
                    action = services.approve_bank_statement if request.POST.get("action") == "approve" else services.save_corrections
                    result = action(str(record.pk), submitted, version=header.cleaned_data["version"], reviewer=request.user.get_username(),
                                    account_id=account.pk if account else None, invalidation_reason=header.cleaned_data["invalidation_reason"])
                if request.POST.get("action") == "approve":
                    if result.has_blocking_issues:
                        messages.error(request, "Approval is blocked. Correct the findings below.")
                    else:
                        messages.success(request, "Statement approved.")
                else:
                    messages.success(request, "Draft saved and validation updated.")
                return redirect("bank-statements:detail", statement_id=record.pk)
            except services.ReviewConflict as exc:
                header.add_error(None, str(exc))
                status = 409
            except (services.InvalidCorrectionError, django_forms.ValidationError) as exc:
                header.add_error(None, str(exc))
            except IntegrityError:
                header.add_error("new_account_label", "This account name already exists. Select it instead.")
    current_rows = payload.get("transactions", [])
    for index, row in enumerate(rows.forms):
        source = (current_rows[index].get("source") or {}) if index < len(current_rows) else {}
        row.source_text = source.get("text", "")
        row.source_page = source.get("page")
    presentation = review_presentation(record, payload, header, rows.forms)
    return render(request, "bank_statement/detail.html", {
        "statement": record, "editable": editable, "header_form": header, "row_forms": rows,
        "issues": record.validation_result.get("issues", []),
        **presentation,
    }, status=status)


@staff_member_required
@xframe_options_sameorigin
def source(request, statement_id):
    record = _statement(statement_id)
    try:
        path = services.statement_source_path(record)
    except ValueError:
        raise Http404("Statement source is not available.")
    if not path.is_file():
        raise Http404("Statement source is not available.")
    return FileResponse(path.open("rb"), content_type="application/pdf", filename="statement.pdf", as_attachment=request.GET.get("download") == "1")
