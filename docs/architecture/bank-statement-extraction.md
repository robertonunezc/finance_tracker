# Bank statement extraction architecture

The business module coordinates extraction, validation, persistence, and approval. The extraction and validation modules do not decide workflow status.

```mermaid
flowchart TD
    Telegram["Telegram adapter"] --> Business["bank_statement.services<br/>Upload, processing, corrections, approval"]
    Browser["Browser and staff review"] --> Business
    Worker["Celery task"] --> Business

    Business <-->|"Extract / ExtractionResult"| Extraction["extract_info.bank_statement<br/>PDF text, OpenAI, Pydantic, API retries"]
    Business <-->|"Validate / ValidationResult"| Validation["bank_statement.validation<br/>Pure deterministic checks; no I/O"]

    Extraction -.->|"returns domain data"| Types["bank_statement.dataclasses<br/>StatementData, SourceDocument, result types"]
    Validation -.->|"accepts domain data"| Types

    Business -->|"Atomic persistence"| Database[("PostgreSQL<br/>Statements, transactions, original data, audit")]
    Business -->|"After commit"| Notification["Notification task<br/>Telegram delivery adapter"]
```

## Processing sequence

1. The upload adapter authenticates and supplies a local PDF and source metadata.
2. The business module stores the retained source, detects identical-file duplicates, and queues a processing attempt.
3. The Celery task calls the business module, which claims the attempt before calling extraction.
4. Extraction independently reads numbered PDF pages, calls OpenAI with Pydantic schemas, and returns an ExtractionResult containing typed statement data, source pages, and raw extraction.
5. The business module passes statement data and independent source pages to validate_bank_statement. The validator returns structured findings without performing I/O or changing values.
6. The business module saves candidate transactions and findings as needs_review. It schedules source-specific notification only after persistence.
7. Staff corrections pass through the same validator. Approval requires a confirmed account and no blocking findings. This path does not call OpenAI again.

## Failure ownership

| Condition | Owning module | Outcome |
|---|---|---|
| Temporary API/network failure | Extraction | Up to three retries after the initial request |
| Malformed response, refusal, incomplete output | Extraction reports; business records failure | Failed statement and source-specific alert |
| Missing required transaction data or arithmetic mismatch | Validation reports; business enforces | Remains in review; approval blocked |
| Missing sufficient comparable balances | Validation reports; business enforces | Visible unverified-balance warning; manual approval allowed |
| Notification delivery failure | Notification adapter/task | Retry delivery; saved extraction remains unchanged |

The DTO module imports neither Django models nor the OpenAI SDK. The validator imports only domain types and the Python standard library. API retries belong exclusively to extraction; validation findings never cause automatic model retries.
