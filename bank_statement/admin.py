from django.contrib import admin

from bank_statement.models import BankAccount, BankStatement


@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = ("label", "bank_name", "account_type", "masked_identifier", "currency")
    search_fields = ("label", "bank_name", "masked_identifier")


@admin.register(BankStatement)
class BankStatementAdmin(admin.ModelAdmin):
    list_display = ("statement_id", "bank_name", "account_identifier", "period_end", "status")
    list_filter = ("status", "account_type", "source_type")
    readonly_fields = tuple(field.name for field in BankStatement._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
