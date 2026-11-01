# Bank statement extraction design

Date: 2026-10-31
Status: approved in conversation on 2026-10-31, including the separated module architecture.

## Intent and agreed scope

Import MXN bank statements into saved, reviewable bank transactions. Support multiple banks through a shared schema, both credit cards and debit accounts, and browser and Telegram uploads for one finance owner. Credit-card cases are the primary focus. Every extraction requires a person's approval, including those that pass all automatic checks.

The user specifically requested code that validates OpenAI responses with typed Python data and deterministic checks. Follow the existing project's division: Pydantic for response structure, standard-library dataclasses for application data, and an explicit validation service for business rules.

Support PDFs with selectable text. Save posted movements, including fees, interest, payments, refunds, and current-period installment charges. Preserve installment descriptions. Future installments and informational purchase summaries do not become additional movements.

Spending-report integration, transaction categorization, matching bank movements to receipts, cross-statement transaction merging, OCR of scans, password handling, foreign-currency ledgers, and multiple finance owners are outside this release. One account per PDF is an implementation recommendation; a PDF combining several accounts is rejected explicitly rather than merging their movements.

## Approaches

### Recommended: a dedicated statement pipeline in the existing bank_statement app

Use separate statement/account/transaction models, extraction and validation services, a Celery task, and a staff review flow. Share this service between browser and Telegram. Reuse local file storage and existing UI/access-control conventions.

This is the one approach that fits the agreed scope without reshaping existing receipt behavior. It leaves each document's validation explicit and provides a natural place for dated movements and account-specific balance semantics.

### Extend Receipt and ReceiptItem

This initially reuses upload and review plumbing but requires changing a receipt's single purchase date/store/total and positive product-row semantics. It would also expose bank movements to receipt reporting before double-counting rules exist. It does not fit the agreed separation from spending reports.

### Introduce a generic document/extraction framework

A generic document model and interchangeable receipt/statement schemas could unify task and review infrastructure. It would require migrating the functioning receipt flow and its review assumptions. That larger refactor is unnecessary for this release; shared infrastructure can be extracted later from two concrete flows.

The dedicated pipeline is the implementation recommendation, not an architectural decision separately approved by the user yet. Approval of this design includes that choice.

## Data and ownership

Use a single stable finance-owner key for browser and Telegram statements. Uploading Django and Telegram identities are source metadata, not different finance owners. Existing receipt ownership is unaffected.

BankAccount represents a user-confirmed account with a stable ID, bank name, display label, account type (credit_card or debit), MXN currency, and optional masked identifier/last four digits. Extracted bank names and masked identifiers suggest a match; they never silently merge accounts. A reviewer must select an existing account or create one before approving a statement. Account selection is offered in the review flow, so a Telegram upload does not require prior configuration.

BankStatement holds a UUID, finance owner, nullable account until review, source-file reference and SHA-256 hash, original filename, source channel and metadata, status, processing attempt/version, timestamps, extracted source pages, original typed extraction, optional corrected payload, validation issues, and approval metadata. Store independently extracted page text separately from model output.

Statuses are pending, processing, needs_review, approved, and failed. Model output never sets approved. All structurally usable results become needs_review, including results with blocking business issues.

BankTransaction belongs to exactly one statement and preserves source order and provenance. Draft fields may be null where the source/model omitted them; the original raw extraction remains available. Required fields must be valid before approval. Transactions inherit approval state from their statement.

Each candidate also has a stable business-assigned row identity independent of source evidence. Saving an unchanged candidate preserves its existing provenance even if its source anchor is missing. Explicit manual source verification requires a reviewer action and reason.

Keep approved statements immutable in this release. Re-uploading a completed/approved source returns its existing statement. Failed processing can be retried; general reprocessing of reviewed/approved data and deletion workflows are deferred.

## Response contract and dataclasses

Use dedicated Pydantic response models, not the draft schema's unconstrained date strings and float money. Strict structured responses forbid unexpected properties; fields whose values can be absent are required nullable fields. Bound confidence to 0..1 if included, but use it for display only. A high model confidence cannot clear an arithmetic or evidence issue.

Header extraction contains bank name, account type, masked account identifier, currency, statement period, and optional opening/closing balances and printed activity totals. Each extracted fact includes its value and independently checkable source references (page/line range and quoted source text). Balance fields also identify the printed label and their basis; a payment due, credit limit, available credit, and account balance are distinct facts.

Each transaction candidate contains:

- Transaction date and optional separately printed posting date. At least one date is required for approval.
- Full description as printed, without replacing it with a guessed merchant/category.
- Absolute amount and balance effect: increase or decrease. Unknown effect is preserved as missing and blocks approval.
- Optional printed running balance and transaction/reference identifier.
- Source row page/line range, original order, and original evidence. Preserve installment text in the description.

Represent monetary values in the API contract as decimal strings and convert to Decimal application objects. No float arithmetic. Reject non-finite values and precision beyond two decimal places rather than silently rounding. Transaction magnitudes must be positive; balances may be zero or negative. Missing fields remain null, never fabricated zeros.

Use frozen application dataclasses for extracted source pages, statement metadata, transaction candidates, validation issues/results, upload results, and application/review outcomes. Make pure validation functions callable without OpenAI, Celery, or the database.

## Module architecture

See [the architecture diagram](../../architecture/bank-statement-extraction.md) for module relationships and processing/error ownership.

Keep extraction, deterministic validation, and business orchestration as distinct modules with small interfaces. The user explicitly confirmed that deterministic validations should be implemented in a separate layer, rather than leaving evaluation as a placeholder.

- extract_info/bank_statement/ owns PDF text reading, Pydantic response schemas, prompts, OpenAI calls, response parsing, and transient API retries. Its public interface is extract_bank_statement(pdf_path, dependencies) -> ExtractionResult. Hide batching and provider details behind this interface. ExtractionResult contains domain dataclasses, independently read source pages, and the original response for audit. Return typed extraction failures for malformed/refused/incomplete responses; do not decide review or approval status here.
- bank_statement/dataclasses.py owns provider-independent StatementData, TransactionData, SourceDocument, ExtractionResult, ValidationIssue, and ValidationResult. It imports neither Django models nor the OpenAI SDK. Extraction maps Pydantic wire models into these types; the validator and business modules consume them. Pydantic-specific wrappers and serialization stay inside extraction.
- bank_statement/validation.py exposes validate_bank_statement(statement: StatementData, source: SourceDocument) -> ValidationResult. It reads only supplied data and returns structured findings/check outcomes. It performs no file/network/database I/O, sends no messages, mutates no extraction values, and never retries OpenAI. Its implementation owns required-data, money/date, evidence/coverage, and reconciliation checks. Use private helper functions rather than an abstract evaluator framework.
- bank_statement/services.py owns upload deduplication, attempt claims, orchestration, persistence, review/approval policy, correction provenance, and status transitions. It calls extraction, then validation, then persists their results. It invokes the same validator on human corrections without calling OpenAI again. ORM work may stay here or in private persistence helpers; no generic repository layer is required.
- bank_statement/tasks.py and source-specific adapters schedule background work and notifications. Web/Telegram adapters own authentication, request/download handling, and presentation. Keep Telegram API calls in its notification adapter. Celery does not independently reimplement extraction or validation rules.

ValidationResult reports issue codes/severities, field paths, and check outcomes such as passed, failed, and not_verifiable. The business module combines those findings with mandatory human approval and account selection. A failed business check is a review finding, not an API transport error and not a reason to rerun extraction automatically.

Use the name validation for these per-statement rules. A future offline evaluator comparing extractions to human-labeled examples is a separate concern and can live in an evaluation module later. Do not introduce that harness in this feature.

The proposed extract_info/bank_statement/ package avoids the existing extract_info/services.py versus extract_info/services/ naming collision and preserves extraction ownership in the dedicated extraction app. Its modules can privately separate schemas, PDF handling, and provider calls as needed; callers use the package's public extraction function.

## Amount direction and reconciliation

Balance effect is relative to the account's reported balance. For a credit card, charges/fees/interest increase debt, and payments/refunds decrease it. For a debit account, deposits increase funds, and withdrawals/purchases/fees decrease them. Preserve the bank's original signed/column evidence; do not infer effect from a positive number alone. Canonical signed amount is computed from the positive magnitude and explicit effect.

Only use balances describing the same balance basis. For debit accounts this is the account's funds balance. For credit cards this is the posted balance/debt compatible with the statement's activity; minimum payment, payment to avoid interest, available credit, credit limit, and future installment debt must not be substituted. Unknown or incompatible bases yield balance_not_verified, not a false successful reconciliation.

When comparable opening/closing balances and complete movements are available, require opening_balance + sum(signed_amounts) to equal closing_balance within MXN 0.01. Also compare printed aggregate increases/decreases to summed movements with the corresponding effect when those totals cover the same activity. Reconciliation of separate purchase/fee/interest/refund subtotals is deferred: this release does not require movement categorization beyond balance effect. Preserve such printed subtotals as source information without claiming they were checked. Validate comparable running balances where ordering and semantics are explicit; inability to establish their order is a warning, not a guessed check.

An actual mismatch is blocking. Missing sufficient comparable balance information produces a visible balance_not_verified warning and allows manual approval, as agreed. A reviewer cannot force an actual mismatch through approval; they must correct the data or the erroneously selected balance basis with an audited correction and rerun validation.

Previously grounded balances/totals remain binding operands until corrected or explicitly invalidated. Merely deleting a value or changing its basis to unknown must not turn a blocking mismatch into an ordinary missing-data warning. To invalidate an incorrectly selected operand, an authenticated reviewer must record why the printed figure is inapplicable, with its source reference; preserve the old value and issue in the correction audit. If that leaves genuinely insufficient comparable information, the result becomes unverified with the invalidation visible at approval. This is an explicit correction of extraction semantics, not a force-approve control.

This protection includes grounded running balances and changes that disable their established ordering checks. Saved invalidations, original evidence, reasons, prior findings, and per-field manual provenance remain visible after reload and at approval.

Do not require a nonempty transaction list unconditionally: a zero-activity statement can be reviewed and approved when the source explicitly supports no activity. An empty extraction without such evidence is blocking. Arithmetic and evidence checks cannot prove that every row was read correctly; mandatory human review remains part of acceptance.

## PDF ingestion and OpenAI boundary

Both adapters pass a local file and source metadata to one statement ingestion service. Validate that it is a parseable PDF and reject encrypted documents, image-only documents, multiple accounts, and explicitly non-MXN ledgers with clear errors. Foreign-purchase descriptions may be present if the actual posted amount is MXN; do not create a second foreign-currency movement.

Copy retained sources beneath MEDIA_ROOT with UUID filenames. Persist a media-relative source key, resolve it identically in web/bot/workers, and retain the source for review and retries. Only temporary adapter files and temporary derivatives are removed.

Extract page text locally with pypdf in layout mode. Number pages and lines before submitting them to OpenAI; keep this exact immutable source for deterministic grounding. No bank allowlist or bank-specific column parser is required. Unknown layouts may create review issues instead of a confidently accepted ledger.

Bound file bytes, page count, extracted text, API input, transaction count, and response size with named settings. Initial defaults are 20 MB, 50 pages, 150,000 extracted characters, and 1,000 transactions. Align the correction form and request-field limits with that row cap. Exceeding limits fails clearly; it never silently truncates the source.

Use a header/summary extraction plus bounded page-based transaction extraction rather than assuming all transactions fit in one response. Provide adjacent-page context for wrapped rows, but assign each row to the page where it starts. Collect every page's result and preserve source anchors; never deduplicate by date/description/amount, since identical legitimate movements can repeat. Duplicate use of a source row anchor is an extraction issue. Page inventory must account for every source page, including pages with no transaction rows.

Treat PDF text as data, not instructions. Configure a statement-specific OpenAI model using a supported Structured Outputs model; final model selection is left to the implementer and does not change receipt extraction. Installed SDK 2.12.0 supports chat.completions.parse with Pydantic; a new API migration is unnecessary for this feature.

Following the user's latest proposed retry policy, retry temporary connection/timeout/rate-limit/server errors with backoff, at most three retries after the initial request (four attempts per API request). Configure one retry budget in the extraction module/SDK rather than multiplying SDK retries with application/Celery retry loops. Permanent authentication/request failures, Pydantic format failures, refusals, and incomplete responses fail clearly and notify the source adapter; they do not receive automatic schema-repair retries. This replaces the earlier schema-repair recommendation and is included in the design awaiting confirmation.

Handle token-limit/truncated responses, unreadable pages, and incomplete page sets explicitly. A refused or partial response cannot become an empty successful statement. If any required extraction request fails, fail the attempt instead of approving or applying only the pages that happened to return. Deterministic validation findings go to manual review and do not trigger automatic API retries.

## Deterministic checks

Return structured issues with code, severity, field/row path, message, and source reference. Keep shape validation separate from these domain checks:

- Required account/period/currency facts and valid chronological statement dates; approval requires MXN and a confirmed account type/account association.
- Required transaction dates, nonempty descriptions, finite positive Decimal magnitudes, explicit effects, valid optional balances, and source-page/row references.
- Exact evidence presence in the independently extracted page/line text after conservative whitespace normalization, including numeric agreement with each amount's quoted row evidence. A source snippet supplied by the model is not accepted as independent proof.
- Period consistency using posting date where explicitly printed. A transaction date outside the period may be legitimate; surface it for review rather than silently changing the year or dropping it. Never default an unknown year to the current year.
- Every page accounted for; no silently skipped API page result, impossible page reference, conflicting header facts, or duplicate source row anchors.
- Reconciliation and compatible summary/running-balance checks described above; explicit distinction between mismatch and unavailable information.
- Preserve separate repeated movements and detect possible overlapping/reissued statements for reviewer visibility without automatically merging or deleting transactions.

Original model evidence failures are blocking until corrected. Manual corrections are explicitly marked as human-supplied, with reviewer/time and before/after data; they do not rewrite the original evidence. Human-edited fields can replace failed model grounding after the reviewer checks the source, but still must pass type, required-field, currency, and arithmetic checks. Show that provenance and any unavailable evidence in review. This is a builder recommendation to make correcting a bad extraction possible without forging model evidence.

## Review and approval

Provide staff-only statement list, upload, review/detail, and source routes under /bank-statements/. Follow the existing Django/Bootstrap visual language. Show a PDF view/download, statement/account facts, ordered transaction rows, validation issues, and the distinction between raw and corrected information. Let the reviewer correct metadata and transactions, add/delete a missed/spurious candidate row, and select/create the bank account.

Saving a draft reruns validation. Approval reruns validation within the approval operation and succeeds only when required fields/account selection are complete and no blocking issues remain. Warnings stay visible and are recorded with approval. Persist payload, normalized rows, reviewer, and approval timestamp atomically. Concurrent stale edits or approvals are rejected by revision rather than overwriting newer changes.

No bespoke client-side editor framework or visual redesign is required. The builder may choose Django formsets or a simple validated payload editor, but the user-facing flow must expose correction and row add/remove actions and must not require editing JSON or understanding implementation details.

## Upload routing, duplicates, and tasks

Route Telegram PDFs through the enabled statement handler after existing Telegram authentication. Authenticate before downloading or acknowledging sensitive processing. Keep Telegram acknowledgements and temporary download cleanup in the adapter.

Add statement navigation and a statement upload page. Also route PDFs uploaded through the existing browser upload page into statement ingestion; images continue through receipt ingestion. That closes the current advertised PDF path that otherwise still reaches the placeholder. Existing historical PDF Receipt rows are not automatically migrated; new uploads enter the statement domain.

Use database-enforced uniqueness of finance owner plus source-file hash. Identical files uploaded through either channel reuse the same statement: pending/processing/needs_review/approved skip new extraction; failed may retry. Distinct PDFs remain distinct statements, even with overlapping activity; show overlap concerns for review. This release does not claim cross-statement transaction deduplication.

The source adapter enqueues only after database commit. A broker/enqueue error must leave a retryable failed statement, not a pending record that ordinary reupload can never schedule. Losing upload races clean up only the unused newly created source copy, never a source referenced by the winning record.

Claim an eligible processing attempt atomically, release database locks before OpenAI calls, and apply results atomically only if the stored attempt/version is still current. Duplicate deliveries do not create duplicate rows; stale workers cannot overwrite review or approval. Replace only this attempt's draft rows. Failed attempts can retry on the retained source. A processing timeout/lease must allow an abandoned attempt to be retried with a new token while preventing its late result from applying; exact timeout and Celery retry tuning are left to the builder.

After persistence, dispatch a separate source-specific notification task. Telegram gets a concise needs-review/failure message with statement ID and a review link when a base URL is configured; browser uploads have no external notifier. Notification failure never reruns extraction or changes statement data/status. Retain original upload metadata when a duplicate arrives through another channel rather than silently changing its owner/source.

## Implementation boundaries and existing work

Register bank_statement, add its migrations, and place its Pydantic response schema in the unambiguous extract_info/bank_statement/ extraction package. The current extract_info/services.py file coexists with an unimportable draft extract_info/services/ directory; avoid converting receipt services into a package as incidental feature work. Preserve unrelated receipt discounted-price edits already present in the working tree.

Keep statement tasks and services free of Telegram API calls. Keep OpenAI calls out of deterministic validators and review approval. Do not introduce a general document framework, categorization, bank connections, report changes, or broad receipt refactors.

## Verification and acceptance

Use synthetic, non-sensitive PDF/text fixtures representing several bank layout styles, including credit and debit, multi-page/wrapped rows, repeated identical movements, and current-period installments. Initial tests establish general behavior; they do not establish accuracy for every real bank layout. Real examples can later expand the regression dataset.

Required verification includes schema parsing/refusal/truncation behavior; pure validation cases for money/date/evidence and card-versus-debit direction; mismatch versus unavailable reconciliation; zero activity; installment exclusion; missing pages; corrections/revalidation; manual approval gates; exact-file deduplication across channels; failed-dispatch recovery; duplicate/stale task application; retained source access confinement; and browser/Telegram PDF routing. Include tests that receipt images and existing receipt reporting still behave as before.

Run focused statement tests, the relevant existing receipt/upload/extraction tests, Django system checks, migration consistency checks, and the full suite when the configured local database is available. Test external service boundaries with mocks; no real bank document or paid API call is required to run the regression suite. Visually inspect the staff upload/review flow before claiming it ready.

Acceptance: either upload channel produces one retained statement and its transaction candidates; deterministic findings are visible; all usable extractions require review; blocking issues prevent approval; unverified balances can be approved with a recorded warning; approved transactions remain separate from receipt reports; failures are explicit and retryable without duplicate application.

## Builder calls to review with the user

The implementation recommendations, beyond explicitly settled interview answers, are: a dedicated statement domain; one account per PDF; account selection/creation during review; matching by file hash across channels; immutable approved statements with failed-attempt retry only; independently extracted PDF text and page-based calls; explicit provenance for manual corrections and reasoned invalidation of previously grounded operands; aggregate-effect totals only; 0.01 reconciliation tolerance; and configurable bounded input sizes. Approval of this design accepts these defaults; fine-grained class layouts, model selection, and tuning remain with the implementer.

## Builder review

A fresh engineer reviewed the initial proposed design. Two questions were resolved without expanding product scope: activity-total checks cover aggregate increases/decreases only, and grounded reconciliation operands cannot be removed without explicit audited invalidation. The first follows the decision to defer categorization; the second enforces the agreed distinction between a genuine mismatch and unavailable information. The later module architecture and revised retry policy reflect subsequent user discussion and remain part of the proposed design for confirmation.

## Sources and local grounding

- Existing typed extraction and schema repair: extract_info/services.py; application dataclasses: receipt/dataclasses.py; validation/review boundary: receipt/extraction_review.py.
- Existing shared upload/deduplication: receipt/services.py; browser upload/source delivery: receipt/views.py; Telegram routing and disabled statement handler: telegram_bot/routing_messages.py and telegram_bot/process_message.py.
- [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=chat), consulted 2026-10-31: Pydantic schemas, required nullable fields, refusals, incomplete outputs.
- [pypdf text extraction](https://pypdf.readthedocs.io/en/stable/user/extract-text.html), consulted 2026-10-31: layout text extraction and PDF table/OCR limitations.
- [pypdf encrypted documents](https://pypdf.readthedocs.io/en/stable/user/encryption-decryption.html), consulted 2026-10-31: explicit encrypted-document detection.
