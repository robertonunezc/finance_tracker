from celery import shared_task


@shared_task
def process_bank_statement_task(statement_id, attempt_id):
    from bank_statement.services import process_bank_statement
    return process_bank_statement(statement_id, attempt_id)


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def notify_bank_statement_task(statement_id):
    from bank_statement.notifications import notify_bank_statement
    return notify_bank_statement(statement_id)
