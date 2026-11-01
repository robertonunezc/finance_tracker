from copy import deepcopy
from datetime import date
from decimal import Decimal
from pathlib import Path

from django import forms
from django.conf import settings
from django.forms import formset_factory

from bank_statement.models import BankAccount


def _style(form):
    for field in form.fields.values():
        if isinstance(field.widget, forms.HiddenInput):
            continue
        field.widget.attrs.setdefault("class", "form-select" if isinstance(field.widget, forms.Select) else "form-check-input" if isinstance(field.widget, forms.CheckboxInput) else "form-control")


class StatementUploadForm(forms.Form):
    document = forms.FileField(widget=forms.ClearableFileInput(attrs={"accept": "application/pdf", "class": "form-control"}))

    def clean_document(self):
        document = self.cleaned_data["document"]
        if Path(document.name).suffix.lower() != ".pdf" and document.content_type != "application/pdf":
            raise forms.ValidationError("Upload a PDF bank statement with selectable text.")
        return document


class StatementReviewForm(forms.Form):
    version = forms.IntegerField(widget=forms.HiddenInput)
    bank_name = forms.CharField(required=False, max_length=255)
    account_type = forms.ChoiceField(required=False, choices=[("", "Choose account type"), ("credit_card", "Credit card"), ("debit", "Debit account")])
    account_identifier = forms.CharField(required=False, max_length=64, label="Masked account identifier")
    currency = forms.ChoiceField(required=False, choices=[("", "Confirm currency"), ("MXN", "MXN")])
    period_start = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    period_end = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    opening_balance = forms.DecimalField(required=False, max_digits=18, decimal_places=2)
    closing_balance = forms.DecimalField(required=False, max_digits=18, decimal_places=2)
    total_increases = forms.DecimalField(required=False, max_digits=18, decimal_places=2)
    total_decreases = forms.DecimalField(required=False, max_digits=18, decimal_places=2)
    balance_basis = forms.ChoiceField(choices=[("unknown", "Not established"), ("credit_posted_balance", "Credit-card posted debt"), ("debit_funds", "Debit-account funds")])
    transaction_order = forms.ChoiceField(choices=[("unknown", "Not established"), ("ascending", "Oldest to newest"), ("descending", "Newest to oldest")])
    no_activity = forms.BooleanField(required=False, label="I confirm this statement reports no activity")
    account = forms.ModelChoiceField(queryset=BankAccount.objects.none(), required=False, label="Confirmed bank account")
    new_account_label = forms.CharField(required=False, max_length=128, label="Or create an account with this name")
    invalidation_reason = forms.CharField(required=False, max_length=2000, widget=forms.Textarea(attrs={"rows": 2}),
                                         label="Reason for a source correction or disabling a printed balance check")

    def __init__(self, *args, owner_key, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = BankAccount.objects.filter(owner_key=owner_key)
        _style(self)

    def clean(self):
        cleaned = super().clean()
        label = cleaned.get("new_account_label")
        if label:
            if cleaned.get("account"):
                self.add_error("new_account_label", "Select an existing account or create a new one.")
            if not all(cleaned.get(name) for name in ("bank_name", "account_type", "currency")):
                self.add_error("new_account_label", "Confirm the bank, account type, and currency first.")
            if self.fields["account"].queryset.filter(label=label).exists():
                self.add_error("new_account_label", "An account with that name already exists.")
        return cleaned


class TransactionReviewForm(forms.Form):
    row_key = forms.CharField(required=False, widget=forms.HiddenInput)
    date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    posting_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))
    amount = forms.DecimalField(required=False, max_digits=18, decimal_places=2)
    effect = forms.ChoiceField(required=False, choices=[("", "Choose effect"), ("increase", "Increase balance / debt"), ("decrease", "Decrease balance / debt")])
    running_balance = forms.DecimalField(required=False, max_digits=18, decimal_places=2)
    reference = forms.CharField(required=False)
    verify_source = forms.BooleanField(required=False, label="I verified this row against the PDF")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)


_max_rows = getattr(settings, "BANK_STATEMENT_MAX_TRANSACTIONS", 1000)
TransactionFormSet = formset_factory(TransactionReviewForm, extra=1, can_delete=True, max_num=_max_rows, absolute_max=_max_rows, validate_max=True)


def header_initial(record, payload):
    result = {name: item.get("value") for name, item in payload.items() if isinstance(item, dict) and "value" in item}
    result.update(version=record.version, account=record.account_id, balance_basis=payload.get("balance_basis", "unknown"),
                  transaction_order=payload.get("transaction_order", "unknown"))
    return result


def rows_initial(payload):
    return [{"row_key": str(index), **{name: item.get("value") for name, item in row.items() if isinstance(item, dict) and "value" in item}}
            for index, row in enumerate(payload.get("transactions", []))]


def _serialize(value):
    if isinstance(value, (date, Decimal)):
        return value.isoformat() if isinstance(value, date) else str(value)
    return None if value == "" else value


def corrected_payload(current, header, row_forms):
    payload = deepcopy(current)
    for name in ("bank_name", "account_type", "account_identifier", "currency", "period_start", "period_end", "opening_balance", "closing_balance", "total_increases", "total_decreases", "no_activity"):
        payload.setdefault(name, {"value": None, "evidence": None})
        value = header[name]
        if name == "no_activity" and not value and payload[name].get("value") is None:
            value = None
        payload[name]["value"] = _serialize(value)
    payload["balance_basis"] = header["balance_basis"]
    payload["transaction_order"] = header["transaction_order"]
    rows = []
    for form in row_forms:
        item = form.cleaned_data
        if not item or item.get("DELETE"):
            continue
        key = item.get("row_key")
        if key:
            try:
                row = deepcopy(current["transactions"][int(key)])
            except (IndexError, ValueError):
                raise forms.ValidationError("A transaction row changed. Reload before editing.")
        else:
            row = {"source": None, "entry_type": "posted"}
        for name in ("date", "posting_date", "description", "amount", "effect", "running_balance", "reference"):
            row.setdefault(name, {"value": None, "evidence": None})
            row[name]["value"] = _serialize(item.get(name))
        row["verify_source"] = bool(item.get("verify_source"))
        rows.append(row)
    payload["transactions"] = rows
    return payload
