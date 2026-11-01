import uuid

from django.db import models


ACCOUNT_TYPES = [("credit_card", "Credit card"), ("debit", "Debit account")]
STATUSES = [(value, label) for value, label in [
    ("pending", "Pending"), ("processing", "Processing"),
    ("needs_review", "Needs review"), ("approved", "Approved"), ("failed", "Failed"),
]]


class BankAccount(models.Model):
    account_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner_key = models.CharField(max_length=255, default="personal")
    label = models.CharField(max_length=128)
    bank_name = models.CharField(max_length=255)
    account_type = models.CharField(max_length=16, choices=ACCOUNT_TYPES)
    currency = models.CharField(max_length=3, default="MXN")
    masked_identifier = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ["label"]
        constraints = [models.UniqueConstraint(fields=["owner_key", "label"], name="unique_bank_account_label_per_owner")]

    def __str__(self):
        return f"{self.label} ({self.bank_name}, {self.masked_identifier or self.account_type})"


class BankStatement(models.Model):
    statement_id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner_key = models.CharField(max_length=255, default="personal")
    account = models.ForeignKey(BankAccount, null=True, blank=True, on_delete=models.PROTECT, related_name="statements")
    file_hash = models.CharField(max_length=64)
    source_key = models.CharField(max_length=255)
    original_filename = models.CharField(max_length=255)
    source_type = models.CharField(max_length=32)
    source_metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=STATUSES, default="pending", db_index=True)
    attempt_id = models.UUIDField(default=uuid.uuid4)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=0)
    bank_name = models.TextField(blank=True)
    account_type = models.CharField(max_length=16, blank=True)
    account_identifier = models.CharField(max_length=64, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    opening_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    closing_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    source_pages = models.JSONField(default=list, blank=True)
    raw_extraction = models.JSONField(default=dict, blank=True)
    extraction_payload = models.JSONField(default=dict, blank=True)
    corrected_payload = models.JSONField(null=True, blank=True)
    initial_validation = models.JSONField(default=dict, blank=True)
    validation_result = models.JSONField(default=dict, blank=True)
    invalidated_operands = models.JSONField(default=dict, blank=True)
    review_history = models.JSONField(default=list, blank=True)
    error_code = models.CharField(max_length=64, blank=True)
    error_message = models.TextField(blank=True)
    approved_by = models.CharField(max_length=255, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [models.UniqueConstraint(fields=["owner_key", "file_hash"], name="unique_statement_hash_per_owner")]

    def __str__(self):
        return f"{self.bank_name or 'Statement'} {self.statement_id}"


class BankTransaction(models.Model):
    statement = models.ForeignKey(BankStatement, on_delete=models.CASCADE, related_name="transactions")
    position = models.PositiveIntegerField()
    transaction_date = models.DateField(null=True, blank=True)
    posting_date = models.DateField(null=True, blank=True)
    description = models.TextField(blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    effect = models.CharField(max_length=8, blank=True, choices=[("increase", "Increase"), ("decrease", "Decrease")])
    running_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    reference = models.TextField(blank=True)
    source = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["position"]
        constraints = [models.UniqueConstraint(fields=["statement", "position"], name="unique_statement_row_position")]
