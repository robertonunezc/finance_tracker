# Bank Statement Extraction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extract uploaded MXN bank-statement PDFs into independently validated, saved transactions that require human approval.

**Architecture:** Extraction owns PDF/OpenAI/Pydantic operations. Provider-independent dataclasses cross into a pure deterministic validator; business services own persistence and approval. Browser and Telegram share ingestion and processing.

**Tech Stack:** Python 3.13, Django 6.0, PostgreSQL/pgvector, Celery, Pydantic 2, OpenAI SDK 2.12, pypdf 6.21.4.

**Spec:** docs/superpowers/specs/2026-10-31-bank-statement-extraction-design.md

## Global Constraints

- Multiple banks; MXN; credit-card and debit-account statements; one finance owner across channels.
- Selectable-text PDFs; one account per PDF; no scans, encrypted PDFs, or foreign-currency ledgers.
- Every usable extraction requires manual approval. Actual mismatches block; unavailable reconciliation permits approval with a warning.
- Decimal money, MXN 0.01 tolerance, no invented zero values, no future installment movements.
- Retain independent source pages and original extraction; audit manual changes; approved statements are immutable.
- Input limits: 20 MB, 50 pages, 150,000 extracted characters. Never silently truncate.
- Three transient API retries after the initial call; no automatic schema repair; no nested retry budgets.
- Preserve pre-existing receipt discounted-price changes and the unused draft extract_info/services directory.
- Work in feat/bank-statement-extraction, preserving existing unstaged changes. Use native execution and one fresh final review; the approved feature scope is already authorized.

## Review Focus

- Missing or mixed text pages must never silently produce a complete extraction (Task 2).
- Repeated identical purchases on separate source rows must survive, while reused row anchors are flagged (Task 1).
- Changing a grounded balance to null/unknown must not silently clear a mismatch (Task 3).
- Broker failure or an expired processing claim must be recoverable without stale workers applying (Task 3).
- Both existing browser PDF uploads and Telegram PDFs must enter statement ingestion while images remain receipts (Tasks 4–5).

---

### Task 1: Typed domain data and pure statement validation

**Files:** Create bank_statement/dataclasses.py, bank_statement/validation.py, bank_statement/tests/{__init__,fixtures,test_validation}.py; replace empty bank_statement/tests.py with the test package.

**Interfaces:**
- Produces immutable Evidence(page, start_line, end_line, text), SourcePage(number, text), SourceDocument(pages), ExtractedValue(value, evidence, origin, correction_note), TransactionData, StatementData, ExtractionResult(statement, source, raw_extraction), ValidationIssue(code, severity, path, message), ValidationResult(issues, checks).
- StatementData includes bank/account/currency/period fields, comparable balances and aggregate increases/decreases, balance_basis, transaction tuple, processed_pages, and source-supported no_activity.
- Produces validate_bank_statement(statement: StatementData, source: SourceDocument) -> ValidationResult; statement_to_payload and statement_from_payload for JSON persistence without provider imports.

- [ ] Write tests asserting: card debt 10000+2000-3000=9000 passes; debit funds 1000+500-200=1300 passes; mismatch 500 is blocking; missing balances yields balance_not_verified warning; missing required movement data blocks; invalid/nonfinite/overprecision money blocks; period/currency errors block or warn as specified; source amount missing/unsupported blocks; missing pages and duplicate anchors block; repeated movements on different rows survive; zero-activity requires evidence.
- [ ] Run `.venv/bin/python -m unittest bank_statement.tests.test_validation -v`; expected RED because the new interface does not exist.
- [ ] Implement the dataclasses, JSON conversion, and pure validation through that interface. Validation never imports Django/OpenAI or changes the payload.
- [ ] Run the same command; expected all cases PASS.
- [ ] Commit only Task 1 feature files; leave unrelated existing modifications unstaged.

### Task 2: PDF and OpenAI extraction module

**Files:** Create extract_info/bank_statement/{__init__,schemas,pdf,extraction}.py; create bank_statement/tests/test_extraction.py; modify requirements.txt.

**Interfaces:**
- Consumes Task 1 dataclasses/JSON conversion.
- Produces extract_bank_statement(pdf_path: str, *, client=None, model=None) -> ExtractionResult.
- Raises typed ExtractionError subclasses for invalid/unsupported PDF, invalid response, refusal, incomplete response, and API failure.
- Public extraction package hides schema/PDF/batching internals. Pydantic StatementHeader and TransactionPage contracts map to the domain types.

- [ ] Write tests using generated selectable-text PDFs and fake OpenAI transport responses: typed values and source pages returned; extra/malformed fields fail; refusals and token truncation fail; encrypted/image-only/partially unreadable/oversized PDFs fail; all pages are requested; adjacent-page rows are assigned once; future installment schedules are excluded by the extraction contract and tested candidate fixtures.
- [ ] Run `.venv/bin/python -m unittest bank_statement.tests.test_extraction -v`; expected RED.
- [ ] Implement pypdf layout reading with numbered source lines; header extraction and bounded per-page row extraction with adjacent-page context. Configure SDK max_retries=3 once; do not retry schema errors. Treat PDF instructions as untrusted data. Select a configurable supported Structured Outputs model without changing receipt extraction.
- [ ] Run Tasks 1–2 pure tests; expected PASS.
- [ ] Commit the extraction module, its tests, and dependency declaration.

### Task 3: Account/statement persistence and business lifecycle

**Files:** Modify bank_statement/models.py, services.py, admin.py; create bank_statement/tasks.py, migrations/0001_initial.py, tests/test_services.py; register app/configuration in finance_tracker/settings.py.

**Interfaces:**
- Consumes extract_bank_statement and validate_bank_statement.
- Produces prepare_bank_statement_upload(path, filename, source_type, source_metadata, *, enqueue=True) -> StatementUploadResult, process_bank_statement(statement_id, attempt_id) -> bool, save_corrections(statement_id, payload, *, version, reviewer, account_id, invalidation_reason=''), approve_bank_statement(same arguments) -> ValidationResult.
- Produces BankAccount, BankStatement, BankTransaction; statuses pending/processing/needs_review/approved/failed; source confinement via statement_source_path(statement).
- Celery process_bank_statement_task(statement_id, attempt_id) delegates to the business service; notify_bank_statement_task(statement_id) dispatches after persistence.

- [ ] Write Django tests for atomic saved draft rows; mandatory approval; correction/revalidation and audit; immutable approved rows; emptying grounded operands requires a reason; exact-file dedupe across channels; failed-dispatch retry; expired claim recovery and stale results; duplicate deliveries; original source retained; account selection/currency mismatch blocks; unsafe source paths rejected; overlap warnings without merging.
- [ ] Run `.venv/bin/python manage.py test bank_statement.tests.test_services --noinput`; expected RED.
- [ ] Implement models/migration and services with short database locks, attempt/version guards, retained UUID source keys, on-commit dispatch, explicit failure codes, and audited corrections. No network inside database locks. Persist validator findings before scheduling notifications.
- [ ] Run Task 3 tests and `manage.py makemigrations --check --dry-run`; expected PASS and no missing migrations.
- [ ] Commit only Task 3 feature files.

### Task 4: Staff upload, correction, approval and source UI

**Files:** Create bank_statement/{forms,views,urls}.py, templates/bank_statement/{list,upload,detail}.html, tests/test_views.py; modify finance_tracker/urls.py, templates/base.html, receipt/views.py and the PDF-specific tests in receipt/tests.py.

**Interfaces:**
- Consumes Task 3 ingestion/correction/approval/source services.
- Produces bank-statements:list/upload/detail/source routes and staff forms for header/rows, account selection/creation, and draft-save/approve actions. Source download uses staff access and MEDIA_ROOT confinement.

- [ ] Write tests for staff access; PDF upload ingestion; existing receipt-upload PDF branch goes to statements; receipt images keep existing behavior; editable rows can be added/deleted; blocking checks prevent approval; unavailable balance warning survives approval; stale version rejected; source served as PDF only from managed storage.
- [ ] Run `.venv/bin/python manage.py test bank_statement.tests.test_views receipt.tests.ReceiptManualUploadViewTests --noinput`; expected RED on new behavior.
- [ ] Implement the existing Bootstrap style with PDF preview/download, visible issues and raw provenance, forms/formsets, and explicit manual approval. Keep JSON out of the product workflow.
- [ ] Run that command and the statement service tests; expected PASS.
- [ ] Commit the UI/integration files and tests.

### Task 5: Telegram ingestion and independent notifications

**Files:** Modify telegram_bot/process_message.py, telegram_bot/notifications.py; create bank_statement/notifications.py and tests/test_telegram.py; finish notification dispatch in bank_statement/tasks.py.

**Interfaces:**
- Consumes shared ingestion and status data; existing PDF router already calls process_bank_statement.
- Produces authenticated PDF download/ingestion with statement-specific acknowledgements and a concise result/failure notifier. Optional APPLICATION_BASE_URL builds staff review links.

- [ ] Write tests for unauthorized uploads (no download); valid PDF creates one statement; duplicates report the existing statement; enqueue/format failures produce an alert; Telegram notification failure leaves saved extraction unchanged; browser notifications are skipped; original receipt notification tests remain green.
- [ ] Run `.venv/bin/python manage.py test bank_statement.tests.test_telegram receipt.tests.TelegramReceiptUploadDelegationTests receipt.tests.ReceiptNotificationTaskTests --noinput`; expected RED on missing statement behavior.
- [ ] Implement adapters only: source acquisition/presentation in Telegram, workflow in services, retries in extraction/notification transport, and pure validation unchanged.
- [ ] Run that command and all bank_statement tests; expected PASS.
- [ ] Commit Task 5 feature files.

### Task 6: Full verification, visual QA and final review

**Files:** Update implementation notes and this plan's checkboxes; retain task evidence in the plan-specific ignored ledger.

**Interfaces:** Consumes the completed feature and approved spec; produces verified behavior and a fresh whole-change review.

- [ ] Run full Django tests, `manage.py check`, `manage.py makemigrations --check --dry-run`, pure tests without Django settings, and diff whitespace checks. Expected all PASS; record environment limitations precisely if any.
- [ ] Open the staff UI against synthetic test data and inspect upload, review, PDF source, draft corrections, and approval. Remove temporary QA data afterwards.
- [ ] Request one fresh code review of all feature commits against the plan/spec, including the five Review Focus conditions. Fix Important/Critical findings with a reproducing failing test, then rerun relevant/full tests.
- [ ] Leave unrelated user edits intact, document setup/configuration and verification, and report the feature's location and any genuine remaining limitations. Do not merge/push without user instruction.
