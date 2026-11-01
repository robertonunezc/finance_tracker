# Bank statement extraction

Bank statements have their own extraction, validation, persistence, and staff review flow. See the [architecture diagram](architecture/bank-statement-extraction.md) and [approved design](superpowers/specs/2026-10-31-bank-statement-extraction-design.md).

## Setup

With the project's virtual environment active and PostgreSQL available:

```sh
python -m pip install -r requirements.txt
python manage.py migrate
celery -A finance_tracker worker --loglevel=info
```

Start the existing Django server and Telegram bot as usual. The existing OPENAI_API_KEY, TELEGRAM_BOT_TOKEN, and ALLOWED_USERS configuration is reused; no credentials are stored in this document.

Optional environment variables:

| Variable | Default / purpose |
|---|---|
| BANK_STATEMENT_OPENAI_MODEL | gpt-6-luna; independent of the receipt model |
| APPLICATION_BASE_URL | Public application URL used in Telegram review links |
| BANK_STATEMENT_FINANCE_OWNER | personal; shared ownership across browser and Telegram |
| BANK_STATEMENT_MAX_FILE_BYTES | 20971520 (20 MB) |
| BANK_STATEMENT_MAX_PAGES | 50 |
| BANK_STATEMENT_MAX_CHARACTERS | 150000 extracted characters |
| BANK_STATEMENT_MAX_TRANSACTIONS | 1000; extraction and review share this limit |
| BANK_STATEMENT_PROCESSING_TIMEOUT | 900 seconds before an abandoned attempt may be replaced on reupload |
| DATA_UPLOAD_MAX_NUMBER_FIELDS | Automatically sized for the transaction limit; override only with a compatible request-field budget |

The new migration creates statement/account/transaction tables. It does not migrate historical PDF Receipt records or change receipt reports.

## Upload and review

- Staff can upload at /bank-statements/upload/. PDFs submitted through the existing receipt upload page also enter statement ingestion; images retain the receipt workflow.
- Allowed Telegram users can send a PDF. They receive a statement ID and processing acknowledgement, then a review/failure notification.
- Use selectable-text MXN PDFs with one credit-card or debit account per file. Password-protected, unreadable, mixed scanned, and explicitly foreign-currency ledgers fail clearly. Small logos and readable text layers are supported. Raster-region detection is conservative and is not OCR.
- Exact-file duplicates reuse the statement across both channels. Failed or expired processing may be retried by reuploading. Approved statements are immutable.
- Every usable extraction enters needs_review. Select or create the account, inspect source evidence, correct missing/spurious rows, save a draft, and approve explicitly. The original PDF can be opened or downloaded if the browser cannot display its inline preview.

## Validation and corrections

Pydantic handles the response structure. The pure validate_bank_statement(statement, source) function checks required values, money/dates/currency, source evidence, page/row coverage, comparable balances, aggregate totals, and explicitly ordered running balances. It performs no network, file, or database operations.

Missing comparable balance information is a visible warning. Actual mismatches and missing required transaction data block approval. Current-period installment charges are included; future schedules and informational original-purchase summaries are excluded from imported movements.

Stable transaction identities preserve model provenance even when source anchors are missing. Saving or approving an unchanged row never makes it manually verified. To explicitly confirm a row against the PDF, select Verified against PDF and supply a reason; required data and arithmetic checks still apply.

Removing a grounded balance/total/running balance, or disabling an established balance check, requires an audited reason. Original operands, evidence, and prior mismatch findings remain visible. The review page also distinguishes manually corrected values and shows correction history.

OpenAI's SDK gets one retry budget of three retries after the initial request for eligible transient failures. Malformed structured responses, refusals, and incomplete outputs fail without automatic schema repair. Invalid response format has a specific Telegram alert. Validation findings do not cause automatic extraction retries, and notification failures do not rerun extraction.

## Verification

```sh
python -m unittest bank_statement.tests.test_validation bank_statement.tests.test_extraction
python manage.py test --noinput
python manage.py check
python manage.py makemigrations --check --dry-run
```

Tests use synthetic PDFs and a mocked HTTP transport for OpenAI. They cover card/debit arithmetic, evidence and missing pages, mixed scans and logos, repeated purchases, retries, duplicate/stale tasks, audited corrections, approval, UI routing, and independent Telegram notifications. Real-bank extraction accuracy and live provider access have not been measured by this test suite; manual review remains mandatory.
