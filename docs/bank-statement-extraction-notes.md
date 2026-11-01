# Bank statement extraction: design interview notes

Status: design and module architecture approved in conversation; implementation is complete and verified. These notes retain the design interview history.

## Confirmed decisions

- The first release saves bank transactions and lets a person review them. Spending-report integration and matching transactions to receipts are deferred.
- Support multiple banks through a shared statement schema rather than targeting one bank. Currency is MXN. Both credit-card and debit-account statements are in scope, with credit cards as the primary use case.
- Input remains PDFs with selectable text; scans and password-protected PDFs are outside the initial recommendation.
- Support both browser uploads and Telegram through the same statement processing service.
- Use OpenAI for extraction.
- Follow the existing typed-layer pattern: Pydantic response schemas, application dataclasses, and explicit deterministic business validations. Standard-library dataclasses alone do not perform runtime response validation.
- Every extracted statement requires manual approval in the first release, even if its deterministic checks pass. Preserve the original extraction alongside corrections.
- One finance owner is shared across browser and Telegram uploads, with separate bank accounts. This is not a multi-owner feature.
- Allow manual approval with a visible unverified-balance warning when the statement lacks sufficient comparable balance information. Missing required transaction data and actual reconciliation mismatches block approval until corrected.
- Import only installment charges actually posted in the statement period; preserve installment descriptions without creating future transactions or importing an informational original purchase a second time.

## Existing implementation facts

- Browser uploads currently accept PDFs but create a Receipt and enqueue the receipt processing task.
- Telegram routes PDF documents to a disabled statement handler.
- The PDF extraction function is a placeholder.
- The bank_statement app and a draft transaction response schema exist as unfinished scaffolding in the working tree.
- Receipt reports aggregate completed active receipt items. Importing bank movements into those reports would require rules for receipt versus bank-transaction double counting.
- Existing receipt extraction uses structured response models and a separate deterministic validation/review stage.
- Browser, bot, and workers share the local media volume. Retain statement sources for review and retries; remove only temporary upload/download files.
- The existing browser upload advertises PDFs, so its PDF branch must also enter statement ingestion; adding a separate statement upload page alone would leave the old PDF path calling the placeholder.
- Current receipt processing does not guard against duplicate task execution or stale results. The statement service needs an atomic processing claim and an attempt/version guard before applying extraction results or approval, without holding a database lock during API calls.
- Treat enqueue failure as retryable rather than leaving a permanently skipped pending statement. Persist extraction results before scheduling source-specific notification; notification failure must not rerun extraction.

## Design tree

- Release outcome: saved, reviewable bank transactions (settled).
  - Statement/account metadata and transaction fields (implemented and verified).
  - Mandatory manual approval and correction of blocking issues; missing reconciliation information is a warning (settled).
  - Bank transaction persistence, duplicate handling, and failed-attempt retry (implemented and verified).
- Supported input: multiple banks, MXN, selectable-text PDFs (settled).
  - Both credit cards and debit accounts; credit cards are primary (settled).
  - Missing evidence, unsupported documents, and validation failures (implemented and verified).
- Entry points: browser and Telegram (settled).
  - One finance owner shared across sources, separate bank accounts (settled).
  - Account identification and upload routing (implemented and verified).
- Extraction: OpenAI plus typed response validation and deterministic checks (settled).
  - Pydantic response schemas and application dataclasses (settled).
  - Required fields, monetary direction, and reconciliation checks (implemented and verified).
  - PDF-to-API approach and incomplete-result handling (implemented and verified).

## Implementation status

The pure data/validation layer, PDF/OpenAI extraction, persistence/approval workflow, staff UI, and Telegram integration have been implemented and verified. Pre-existing unrelated working-tree changes remain preserved.

## Technical findings

- Installed libraries: OpenAI Python SDK 2.12.0, Pydantic 2.12.5, Django 6.0.
- The installed SDK supports chat.completions.parse with Pydantic response models. Its strict schema conversion requires object properties and disallows additional object properties.
- OpenAI's [Structured Outputs guide](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=chat), checked 2026-10-31, documents required nullable fields and separate handling for refusals and incomplete responses. These conditions must not be treated as a successful empty statement.
- The [pypdf text-extraction documentation](https://pypdf.readthedocs.io/en/stable/user/extract-text.html), checked 2026-10-31, provides a layout extraction mode for selectable-text PDFs. It is not OCR, and extracted text does not inherently identify table rows or summary semantics. Preserve source pages and treat layout/evidence problems as validation issues rather than assuming every bank's tables have the same columns.

## Recommendations pending the final design

- Use BankStatement and BankTransaction persistence in the existing bank_statement app, with a dedicated processing and review service. Receipt persistence assumes one purchase and positive item amounts, so reusing it for statement movements would distort its existing meaning and validation.
- Read PDF text locally with page identity before calling OpenAI. Preserve that independently read source text so evidence checks can compare the model's response to the actual input, rather than trusting evidence generated by the model itself.
- Use Decimal arithmetic for money; missing information remains missing rather than becoming zero. Reconciliation must use the statement's explicit balance and movement semantics; credit-card debt and debit-account funds must not share an assumed sign convention.
- Preserve incomplete candidates and structured validation issues for review; require correction and revalidation of blocking issues before approval. A model refusal, unusable response, or unreadable document is a processing failure.
- Reuse the same statement for an identical source-file upload across either channel. Do not silently merge or delete transactions from distinct statements; transaction matching is deferred with reporting.

## Resolved interview round

- Q8: Both credit cards and debit accounts, with separate balance rules and credit-card cases as the primary testing focus (accepted).
- Q9: Approval with an explicit unverified-balance warning; missing required transaction data and actual balance mismatches block approval (accepted).
- Q10: Import charges actually posted in this period, preserve installment descriptions, and do not create future installment transactions (accepted).

The approved design is captured in docs/superpowers/specs/2026-10-31-bank-statement-extraction-design.md. The user confirmed the module separation before implementation began.

## Builder review resolutions

- Check only printed aggregate increases/decreases, not category-level purchases/fees/interest/refund subtotals; categorization is deferred.
- Preserve grounded reconciliation operands as binding until corrected or explicitly invalidated by a reviewer with a source reference and reason. Removing a balance cannot silently turn a mismatch into an unavailable-data warning.
- These clarifications enforce already agreed scope and validation behavior. These recommendations were included in the subsequently approved design.

## Subsequent extraction and architecture clarification

The user asked whether the first implementation consists of Pydantic extraction schemas, Telegram PDF extraction, passing the schema into the OpenAI SDK, validating the returned structure, retrying non-format errors, alerting on a malformed response, and leaving deterministic evaluation as a placeholder.

After discussing the concrete checks, the user confirmed implementing deterministic validations in a separate layer. The placeholder-only proposal is superseded. Pydantic validates structure and types, not the factual accuracy of extracted transactions.

The architecture proposal keeps PDF/OpenAI/Pydantic concerns in extract_info/bank_statement/, provider-independent dataclasses in bank_statement/dataclasses.py, pure checks in bank_statement/validation.py, and orchestration/lifecycle/persistence in bank_statement/services.py. Validation returns structured results and is reused on manual corrections without re-extracting. Business-check failures do not cause model retries.

The approved design incorporates the user's proposed non-format retry policy: retry temporary network/rate-limit/server failures, not permanent request/authentication or format failures; format failures alert and stop. Three retries means up to four total attempts per API request, without stacking SDK and application retry loops.

## Final verification — 2026-11-01

- Full Django suite: 210 tests passed; system checks and migration consistency checks passed.
- Pure validation imports without Django or OpenAI.
- Fresh final review identified four approval/coverage gaps; each was reproduced with a failing test and fixed in one pass. Stable row identity preserves model evidence, running-balance/order invalidation is audited, large unreadable raster regions are rejected, and saved provenance is visible in review.
- Browser QA used a disposable database and synthetic statement. Draft saving, row addition, mismatch blocking, corrected approval, read-only approved rows, and the staff upload page were checked. PDF downloads are available for browsers without an inline PDF viewer.
- Source-specific notification failures leave saved extraction unchanged. No live bank document or paid OpenAI extraction was used for the new tests.
- Approved statements remain outside receipt reports; categorization, cross-statement merging, OCR, and measured real-bank extraction accuracy remain deferred as agreed.
- Setup and configuration are documented in docs/bank-statement-extraction.md.
