# Finance Tracker

A Django 6.0 personal finance and expense-tracking application built for **Mexican market receipts (Spanish, MXN)**. Users submit receipts via a **Telegram bot** (photos, image files, or voice notes) or a **web upload interface**, and an asynchronous Celery + OpenAI pipeline extracts structured line items, enriches categories via `pgvector` semantic similarity, validates totals/grounding, routes low-confidence extractions to a human-in-the-loop review queue, and powers spending reports.

---

## Core Capabilities

- **Multi-Channel Receipt Ingestion**
  - **Telegram Bot**: Accepts receipt photos, JPEG/PNG documents, and Spanish voice/audio notes (transcribed with OpenAI Whisper). PDF bank statements are routed to a placeholder handler.
  - **Web Manual Upload**: Staff-authenticated upload form at `/receipts/upload/`.
  - **Duplicate Detection**: Active receipts are deduplicated per user using a SHA-256 `file_hash` (`unique_active_receipt_file_hash_per_user`).
- **Structured LLM Extraction (`extract_info`)**
  - Uses OpenAI `gpt-4o-mini` with Pydantic structured outputs (`Ticket`, `Item`, `DiscountLine`, and field-level `*ExtractionField` wrappers carrying `value`, `source_text`, and `confidence`).
  - Deterministic inference (`temperature=0.0`, `seed=0`) with targeted retry + repair instructions (up to 3 attempts on Pydantic `ValidationError` or JSON parse failures; no retry on refusals).
  - Supports Mexican receipt conventions: decimal weights (`CANT` / `CANTIDAD`), unit prices vs. line totals, inline item discounts (`line_discount`, `gross_total`), bottom summary discounts (`ticket_discounts`), taxes (`IVA`/`IEPS`), and store name normalization (stripping legal suffixes like `S.A. de C.V.`).
  - Audio notes are transcribed with `whisper-1` (`language="es"`) before running the same structured `Ticket` extraction.
- **Semantic Category Enrichment (`pgvector`)**
  - Generates 1536-dimensional embeddings (`text-embedding-3-small`) for each extracted item name.
  - Queries PostgreSQL (`pgvector`) for the nearest historical `ReceiptItem` (distance `< 0.35`); falls back to the model's extracted category or a dedicated `gpt-4o-mini` categorization call across **32 Mexican retail/grocery categories**.
- **Automated Validation & Human-in-the-Loop Review (`receipt`)**
  - Every extraction is validated (`receipt/extraction_review.py`) for required fields, field confidence (`CONFIDENCE_THRESHOLD = 0.80`), source-text amount grounding (extracted numbers must appear in `source_text`), unit-price consistency, and item-sum vs. receipt-total reconciliation (`±1.00` MXN tolerance, accounting for discounts).
  - Receipts with blocking issues are marked `needs_review` and queued at `/receipts/` for staff inspection, inline editing, approval, reprocessing, or soft-deletion (`is_active=False`).
  - Approved human edits are stored in `ReceiptExtractionReview.corrected_payload`, creating a labeled dataset alongside `raw_extraction`.
- **Decoupled Notifications**
  - Extraction tasks are source-agnostic. After persisting results, `receipt.tasks.notify_receipt_processed_task` dispatches notifications based on `Receipt.source_type` (Telegram users receive an itemized summary or review alert; manual web uploads skip external notifications).
- **Spending Reports (`reports`)**
  - Category spending summary with chart data (`/reports/` and `/reports/categories/`).
  - Filterable line-item explorer (`/reports/items/`) with authenticated receipt image viewing (`/reports/items/<uuid>/ticket-image/`).
- **Confidence Analysis & Evaluation Tooling**
  - Django management command `python manage.py analyze_receipt_confidence` compares LLM self-reported confidence against human-approved corrections and optionally exports field-level CSV metrics.
  - Includes a sample receipt evaluation image set in `eval_set/` and an evaluation roadmap in `docs/llm-eval-roadmap.md`.

---

## System Architecture

### Runtime Services (`docker-compose.yml`)

| Service | Technology | Role |
|---|---|---|
| `web` | Django 6.0 + Gunicorn | Web UI, review queue, reports, Django Admin (`port 8000`) |
| `bot` | `python-telegram-bot` (polling) | Standalone Telegram bot entrypoint (`python -m telegram_bot.main`) |
| `celery` | Celery 5.4 worker | Async receipt extraction, embedding lookup, validation, and notifications |
| `postgres` | `pgvector/pgvector:pg16` | Primary relational database + 1536-dim vector similarity search |
| `redis` | `redis:7-alpine` | Celery message broker and result backend |

### Receipt Processing Pipeline

```text
[Telegram Bot / Web Upload]
        │
        ▼
1. Ingest & Deduplicate (receipt.services.prepare_receipt_upload)
   - Saves file via UploadServiceFactory (local media volume or AWS S3)
   - Creates/reuses Receipt (status="pending", source_type, source_metadata, file_hash)
        │
        ▼
2. Async Extraction (extract_info.tasks.process_file_task)
   - Marks Receipt status="processing"
   - Image -> GPT-4o-mini Vision (Pydantic Ticket)
   - Audio -> Whisper-1 (Spanish) -> GPT-4o-mini (Pydantic Ticket)
   - Item categories -> pgvector nearest neighbor -> extracted category -> GPT fallback
        │
        ▼
3. Validate & Persist (receipt.extraction_review.apply_extraction_result)
   - Grounding, confidence, and total-reconciliation checks
   - Saves Receipt + ReceiptItems + ReceiptExtractionReview
   - Sets status="completed" or "needs_review" (or "failed" on error)
        │
        ▼
4. Notify (receipt.tasks.notify_receipt_processed_task)
   - Dispatches source-specific notification (Telegram message or no-op for manual upload)
```

---

## Repository Structure

```text
finance_tracker/
├── finance_tracker/       # Django project settings, root URLs, Celery app, WSGI/ASGI
├── receipt/               # Core domain: models, services, dataclasses, review queue, upload/reprocess views, confidence analysis
├── extract_info/          # OpenAI Vision/Whisper extraction, Pydantic schemas, embeddings, Celery extraction task, Tesseract OCR experiments
├── telegram_bot/          # Standalone Telegram bot, message router, user whitelist/ban list, outbound notifications
├── reports/               # Category spending and line-item reporting views/services + ticket image proxy
├── handle_files/          # Storage abstraction (UploadService ABC + AwsUploadService / LocalUploadService + Factory)
├── bank_statement/        # Placeholder app for future PDF bank statement ingestion
├── user/ & auth/          # Placeholder Django apps (currently using Django auth + Telegram whitelist)
├── templates/ & static/   # Shared base templates and CSS
├── eval_set/              # Sample Mexican grocery receipt images for extraction testing
├── docs/                  # LLM evaluation roadmap and feature design specs/plans (docs/superpowers/)
├── doc/                   # Notes on structured LLM responses with Pydantic
├── Dockerfile             # Python 3.12-slim image with Tesseract (eng/spa) and Postgres client
├── docker-compose.yml     # Full stack (web, bot, celery, postgres+pgvector, redis)
├── docker-compose.dev.yml # Local dev dependencies (postgres+pgvector, redis)
├── entrypoint.sh          # Container startup: waits for DB, migrates, collectstatic, launches Gunicorn
└── Makefile               # Common dev shortcuts (install, migrate, runserver, test, run_bot, celery, format, lint)
```

---

## Data Model Overview

Defined in `receipt/models.py`:

- **`Receipt`**: UUID (`receipt_id`), `user_id`, `file_hash`, `purchase_date`, `total_amount`, `subtotal_amount`, `discount_amount`, `store_name`, `image_url`, `source_type` (`telegram`, `manual_upload`, `unknown`), `source_metadata` (JSON, e.g. Telegram `chat_id`), `status` (`pending`, `processing`, `needs_review`, `completed`, `failed`), `extracted_text`, `extraction_result` (JSON), `is_active` (soft-delete flag).
- **`ReceiptItem`**: ForeignKey to `Receipt` (`related_name="items"`), `name`, `unit_price`, `line_total`, `quantity` (3 decimal places for weighted items), `category` (32 `Category` choices with Spanish labels such as `groceries`/`Abarrotes`, `dairy`/`Lácteos`, `produce`/`Productos Frescos`, `meat`/`Carnes y Proteínas`, `bakery`/`Panadería`, `gas`/`Gasolina`, etc.), and `embedding` (`VectorField(dimensions=1536)`).
- **`ReceiptExtractionReview`**: OneToOne with `Receipt`, `status` (`needs_review`, `approved`), `overall_confidence`, `issues` (JSON list), `raw_extraction` (JSON), `corrected_payload` (JSON), `approved_by`, `approved_at`.

---

## Web Routes & Bot Interface

### Django URLs

| Path | Auth | Description |
|---|---|---|
| `/` | Public | Home page |
| `/admin/` | Staff | Django Admin |
| `/receipts/` | Staff | Extraction review queue (`needs_review`) |
| `/receipts/all/` | Staff | List all active receipts |
| `/receipts/upload/` | Staff | Manual receipt upload form |
| `/receipts/review/<uuid>/` | Staff | Review, edit, and approve a receipt extraction |
| `/receipts/review/<uuid>/source/` | Staff | View receipt source image/file |
| `/receipts/<uuid>/reprocess/` | Staff (`POST`) | Reset and re-enqueue receipt extraction |
| `/receipts/<uuid>/delete/` | Staff (`POST`) | Soft-delete receipt (`is_active=False`) |
| `/reports/` & `/reports/categories/` | Public | Spending breakdown by category (with chart data) |
| `/reports/items/` | Login required | Filterable receipt line-items table |
| `/reports/items/<uuid>/ticket-image/` | Login required | Proxy/stream receipt image for completed receipts |

### Telegram Bot

- **Commands**: `/start`, `/help`
- **Media Handlers**: Photos, image documents (`image/jpeg`, `image/png`), voice/audio messages, and PDF documents (bank statement stub).
- **Access Control**: Whitelist via `ALLOWED_USERS` environment variable (comma-separated Telegram user IDs). Unauthorized users are recorded in `banned.txt`.

---

## Tech Stack

- **Backend**: Python 3.12+, Django 6.0, Gunicorn, Celery 5.4
- **Database & Vector Search**: PostgreSQL 16 with `pgvector` (`pgvector==0.4.2`, `psycopg`, `psycopg2-binary`)
- **Broker / Cache**: Redis 7 (`redis`, `django-redis`)
- **AI / Extraction**: OpenAI API (`gpt-4o-mini` Vision + structured outputs, `whisper-1` transcription, `text-embedding-3-small` embeddings), Pydantic
- **Bot**: `python-telegram-bot`
- **Storage**: Local filesystem (`media/uploads`) or AWS S3 (`boto3`) via `UploadServiceFactory`
- **Timezone & Locale**: `America/Mexico_City`, Spanish receipt prompts/categories, MXN amounts

---

## Configuration (Environment Variables)

Create a `.env` file in the project root:

| Variable | Required | Description |
|---|---|---|
| `SECRET_KEY` | Prod | Django secret key |
| `DEBUG` | No | `True` / `False` (default `True` locally, `False` in `docker-compose.yml`) |
| `ALLOWED_HOSTS` | Prod | Comma-separated allowed hostnames |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Yes | PostgreSQL credentials |
| `POSTGRES_HOST`, `POSTGRES_PORT` | Yes | PostgreSQL host/port (Docker compose uses `postgres:5432`) |
| `DJANGO_DB_HOST`, `DJANGO_DB_PORT` | No | Optional overrides for Django DB connection |
| `REDIS_PASSWORD` | Yes | Redis password |
| `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` | Yes | Redis URLs for Celery (e.g. `redis://:<password>@localhost:6379/0`) |
| `OPENAI_API_KEY` | Yes | OpenAI API key (Vision, Whisper, Embeddings) |
| `TELEGRAM_BOT_TOKEN` | Yes (for bot) | Bot token from BotFather |
| `ALLOWED_USERS` | Yes (for bot) | Comma-separated Telegram numeric user IDs |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `AWS_BUCKET_NAME` | Only if using S3 | Required when using `AwsUploadService` (`uploads/tickets/<file>`) |
| `JWT_SECRET` | Optional | Used by commented-out `/generate_token` helper in `telegram_bot/main.py` |
| `WEB_PORT`, `GUNICORN_WORKERS` | No | Production Docker Compose web port (default `8000`) and Gunicorn workers (default `3`) |

---

## Getting Started

### Option 1: Local Development (Postgres + Redis in Docker)

```bash
# 1. Start PostgreSQL (with pgvector) and Redis
docker compose -f docker-compose.dev.yml up -d

# 2. Install Python dependencies
make install

# 3. Run database migrations and create an admin user
make migrate
python manage.py createsuperuser

# 4. Run the web server (http://localhost:8003)
make runserver

# 5. In separate terminals, start the Celery worker and Telegram bot
make celery
make run_bot
```

### Option 2: Full Docker Stack

```bash
docker compose up --build -d
```

### Testing & Management Commands

```bash
# Run Django test suite
make test

# Analyze LLM confidence calibration against human-approved reviews
python manage.py analyze_receipt_confidence --threshold 0.80 --csv confidence_outcomes.csv

# Code formatting & linting
make format
make lint
```

---

## Current Status & Roadmap

- **Implemented**: End-to-end receipt ingestion (Telegram + web upload), deduplication, deterministic GPT-4o-mini structured extraction with schema-repair retries, Whisper voice-note extraction, `pgvector` category enrichment, grounded validation & staff review UI, receipt reprocessing & soft-delete, category & item spending reports, and confidence calibration analysis.
- **In Progress / Planned**:
  - **LLM Evaluation Harness**: Automated golden-dataset evaluation (`evaluate` management command, precision/recall/F1 per sub-problem, LLM-as-judge, regression tracking) — documented in `docs/llm-eval-roadmap.md`.
  - **Bank Statement Parsing**: `bank_statement` app and `extract_bank_statement_text` are currently stubs.
  - **Custom User/Auth Apps**: `user` and `auth` apps are placeholders; authentication currently uses Django's built-in auth for web views and `ALLOWED_USERS` + `banned.txt` for Telegram.
- **Design Documentation**: Detailed feature design specs and implementation plans live in `docs/superpowers/specs/` and `docs/superpowers/plans/`.
