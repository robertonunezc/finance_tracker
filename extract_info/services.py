import base64
from dataclasses import dataclass
import json
import logging
import os
import re
import time
from typing import Any, List, Literal, Optional, Sequence

from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

from receipt import services as receipt_services
from receipt.models import Category, ReceiptItem
from extract_info.data_models import *
from extract_info.prompts import *
# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class ModelRefusalError(ValueError):
    pass


@dataclass(frozen=True)
class ExtractionModelTier:
    model: str
    max_attempts: int = 1


@dataclass(frozen=True)
class ExtractionFallbackConfig:
    """Separately configured escalation and failure-fallback policy."""

    on_exhausted: Literal["raise", "return_unvalidated"] = "raise"
    escalate_on_low_confidence: bool = False
    min_confidence: float = 0.80
    escalate_on_empty_items: bool = True


DEFAULT_EXTRACTION_TIERS: tuple[ExtractionModelTier, ...] = (
    ExtractionModelTier(model="gpt-4o-mini", max_attempts=1),
    ExtractionModelTier(model="gpt-5.2", max_attempts=2),
    ExtractionModelTier(model="gpt-6-luna", max_attempts=2),
)

DEFAULT_EXTRACTION_FALLBACK = ExtractionFallbackConfig()

# Estimated USD per 1M tokens: (input_per_1m, output_per_1m).
# Used for observability/cost-comparison logs; returns None for unlisted models.
MODEL_PRICING_PER_1M_TOKENS: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-5.2": (1.75, 14.00),
    "gpt-6-luna": (2.50, 15.00),
}


def _extract_response_usage(response: Any) -> dict[str, int | None]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return {
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "cached_tokens": None,
        }
    prompt_tokens = getattr(usage, "prompt_tokens", None)
    completion_tokens = getattr(usage, "completion_tokens", None)
    total_tokens = getattr(usage, "total_tokens", None)
    details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = getattr(details, "cached_tokens", None) if details is not None else None
    return {
        "prompt_tokens": int(prompt_tokens) if prompt_tokens is not None else None,
        "completion_tokens": int(completion_tokens) if completion_tokens is not None else None,
        "total_tokens": int(total_tokens) if total_tokens is not None else None,
        "cached_tokens": int(cached_tokens) if cached_tokens is not None else None,
    }


def estimate_call_cost_usd(
    model: str,
    prompt_tokens: int | None,
    completion_tokens: int | None,
) -> float | None:
    if prompt_tokens is None or completion_tokens is None:
        return None
    pricing = MODEL_PRICING_PER_1M_TOKENS.get(model)
    if pricing is None:
        return None
    input_rate, output_rate = pricing
    cost = (prompt_tokens / 1_000_000.0) * input_rate + (completion_tokens / 1_000_000.0) * output_rate
    return round(cost, 6)


def parse_extraction_tiers(specs: Sequence[str]) -> tuple[ExtractionModelTier, ...]:
    """Parse tier specs like ['gpt-4o-mini:1', 'gpt-5.2:2', 'gpt-6-luna:2']."""
    tiers: list[ExtractionModelTier] = []
    for raw in specs:
        token = raw.strip()
        if not token:
            continue
        if ":" in token:
            model_name, attempts_str = token.rsplit(":", 1)
            attempts = int(attempts_str)
        else:
            model_name = token
            attempts = 1
        model_name = model_name.strip()
        if not model_name:
            raise ValueError(f"Invalid extraction tier spec: {raw!r}")
        if attempts < 1:
            raise ValueError(f"Tier max_attempts must be >= 1, got {attempts} in {raw!r}")
        tiers.append(ExtractionModelTier(model=model_name, max_attempts=attempts))
    if not tiers:
        raise ValueError("At least one extraction model tier is required")
    return tuple(tiers)


client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))


def normalize_store_name(value: str | None) -> str | None:
    if not value:
        return None

    cleaned = re.sub(r"\s+", " ", value).strip().lower()
    if not cleaned:
        return None

    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"\b(?:s\.a\.?|sa|sociedad anonima|sociedad anonima|de|del|la|los|las)\b", " ", cleaned)
    cleaned = re.sub(r"\b(?:cv|c\.v\.?|s\.a\.? de c\.v\.?|sa de cv|s\.a\. de c\.v|s\.a\. de c\.v\.)\b", " ", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if not cleaned:
        return None

    aliases = {
        "tiendas chedraui": "chedraui",
        "chedraui": "chedraui",
        "soriana": "soriana",
        "walmart": "walmart",
        "bodega aurrera": "bodega aurrera",
        "superama": "superama",
        "farmacias del ahorro": "farmacias del ahorro",
    }

    return aliases.get(cleaned, cleaned)


def normalize_category_key(value: Any) -> str | None:
    if value in (None, ""):
        return None

    raw_value = str(value).strip().strip("'\"`").lower()
    if not raw_value:
        return None

    key_lookup = {category_value.lower(): category_value for category_value, _ in Category.choices}
    label_lookup = {label.lower(): category_value for category_value, label in Category.choices}
    if raw_value in key_lookup:
        return key_lookup[raw_value]
    if raw_value in label_lookup:
        return label_lookup[raw_value]

    key_prefix = re.match(r"^([a-z_]+)\s*\(", raw_value)
    if key_prefix and key_prefix.group(1) in key_lookup:
        return key_lookup[key_prefix.group(1)]

    return None


# Set your API key

# Load the image and encode it as base64
def encode_image_to_base64(image_path):
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def _min_ticket_confidence(ticket: Ticket) -> float | None:
    confidences: list[float] = []
    for field_name in ("store_name", "subtotal", "tax", "total"):
        field = getattr(ticket, field_name, None)
        if field is not None and getattr(field, "confidence", None) is not None:
            confidences.append(float(field.confidence))
    for discount in getattr(ticket, "summary_discounts", None) or []:
        for attr in ("description", "amount"):
            field = getattr(discount, attr, None)
            if field is not None and getattr(field, "confidence", None) is not None:
                confidences.append(float(field.confidence))
    for item in getattr(ticket, "items", None) or []:
        for attr in ("name", "unit_price", "line_total", "quantity"):
            field = getattr(item, attr, None)
            if field is not None and getattr(field, "confidence", None) is not None:
                confidences.append(float(field.confidence))
    return min(confidences) if confidences else None


def _try_build_unvalidated_ticket(exc: ValidationError | json.JSONDecodeError) -> Ticket | None:
    """Recover a best-effort Ticket when only the math model_validator failed."""
    if not isinstance(exc, ValidationError):
        return None
    errors = exc.errors()
    if not errors or not all(err.get("type") == "value_error" for err in errors):
        return None
    raw_input = errors[0].get("input")
    if isinstance(raw_input, Ticket):
        return raw_input
    if not isinstance(raw_input, dict):
        return None
    try:
        return Ticket.model_validate(raw_input, context={"skip_math_validation": True})
    except ValidationError:
        return None


def _attach_extraction_metadata(
    ticket: Ticket,
    *,
    resolved_model: str,
    resolved_tier: int,
    attempts: int,
    escalations: list[dict[str, Any]],
    used_fallback: bool,
    attempt_history: list[dict[str, Any]],
    total_latency_seconds: float,
) -> Ticket:
    prompt_tokens = sum(
        a["prompt_tokens"] for a in attempt_history if a.get("prompt_tokens") is not None
    )
    completion_tokens = sum(
        a["completion_tokens"] for a in attempt_history if a.get("completion_tokens") is not None
    )
    total_tokens = sum(
        a["total_tokens"] for a in attempt_history if a.get("total_tokens") is not None
    )
    cached_tokens = sum(
        a["cached_tokens"] for a in attempt_history if a.get("cached_tokens") is not None
    )
    has_usage = any(a.get("total_tokens") is not None for a in attempt_history)
    costs = [a["estimated_cost_usd"] for a in attempt_history if a.get("estimated_cost_usd") is not None]
    estimated_cost_usd = round(sum(costs), 6) if costs else None

    if hasattr(ticket, "_extraction_metadata"):
        ticket._extraction_metadata = {
            "resolved_model": resolved_model,
            "resolved_tier": resolved_tier,
            "attempts": attempts,
            "escalated": resolved_tier > 1,
            "escalations": list(escalations),
            "used_fallback": used_fallback,
            "total_latency_seconds": round(total_latency_seconds, 2),
            "prompt_tokens": prompt_tokens if has_usage else None,
            "completion_tokens": completion_tokens if has_usage else None,
            "total_tokens": total_tokens if has_usage else None,
            "cached_tokens": cached_tokens if has_usage else None,
            "estimated_cost_usd": estimated_cost_usd,
            "attempt_history": list(attempt_history),
        }
    return ticket


def _log_extraction_summary(ticket: Ticket, *, total_tiers: int) -> None:
    meta = getattr(ticket, "extraction_metadata", None) or {}
    items = getattr(ticket, "items", None) or []
    total_field = getattr(ticket, "total", None)
    total_val = getattr(total_field, "value", None) if total_field is not None else None
    min_conf = _min_ticket_confidence(ticket)
    history_str = ", ".join(
        f"{a['model']}:{a['outcome']}({a['latency_seconds']:.2f}s)"
        for a in meta.get("attempt_history") or []
    )
    tokens_str = (
        f"{meta['total_tokens']} (in={meta['prompt_tokens']}, out={meta['completion_tokens']})"
        if meta.get("total_tokens") is not None
        else "N/A"
    )
    cost_str = (
        f"${meta['estimated_cost_usd']:.6f}"
        if meta.get("estimated_cost_usd") is not None
        else "N/A"
    )
    logger.info(
        "Ticket extraction complete | model=%s (tier %s/%s) | attempts=%s | escalated=%s | "
        "fallback=%s | items=%s | total=%s | min_conf=%s | tokens=%s | est_cost=%s | "
        "latency=%.2fs | history=[%s]",
        meta.get("resolved_model"),
        meta.get("resolved_tier"),
        total_tiers,
        meta.get("attempts"),
        meta.get("escalated"),
        meta.get("used_fallback"),
        len(items),
        total_val,
        f"{min_conf:.2f}" if min_conf is not None else "N/A",
        tokens_str,
        cost_str,
        meta.get("total_latency_seconds") or 0.0,
        history_str,
    )


def extract_ticket_from_messages(
    messages: list[dict[str, Any]],
    *,
    max_attempts: int = EXTRACTION_VALIDATION_MAX_ATTEMPTS,
    model: str | None = None,
    tiers: Sequence[ExtractionModelTier] | None = None,
    fallback: ExtractionFallbackConfig | None = None,
) -> Ticket:
    if tiers is not None:
        resolved_tiers = tuple(tiers)
        if not resolved_tiers:
            raise ValueError("tiers must contain at least one ExtractionModelTier")
    elif model is not None:
        resolved_tiers = (ExtractionModelTier(model=model, max_attempts=max_attempts),)
    else:
        resolved_tiers = DEFAULT_EXTRACTION_TIERS

    fallback_cfg = fallback or DEFAULT_EXTRACTION_FALLBACK
    request_messages = messages
    total_attempts = 0
    escalations: list[dict[str, Any]] = []
    attempt_history: list[dict[str, Any]] = []
    last_exc: ValidationError | json.JSONDecodeError | None = None
    last_unvalidated_candidate: Ticket | None = None
    overall_start = time.perf_counter()

    for tier_idx, tier in enumerate(resolved_tiers, start=1):
        has_next_tier = tier_idx < len(resolved_tiers)
        for attempt in range(1, tier.max_attempts + 1):
            total_attempts += 1
            attempt_start = time.perf_counter()
            logger.info(
                "Ticket extraction attempt %s | tier=%s/%s | model=%s | tier_attempt=%s/%s",
                total_attempts,
                tier_idx,
                len(resolved_tiers),
                tier.model,
                attempt,
                tier.max_attempts,
            )
            try:
                response = client.chat.completions.parse(
                    model=tier.model,
                    seed=0,
                    messages=request_messages,
                    response_format=Ticket,
                )
                usage = _extract_response_usage(response)
                est_cost = estimate_call_cost_usd(
                    tier.model,
                    usage["prompt_tokens"],
                    usage["completion_tokens"],
                )
                ticket = _parsed_ticket_from_response(response)
            except (ValidationError, json.JSONDecodeError) as exc:
                attempt_elapsed = round(time.perf_counter() - attempt_start, 2)
                attempt_history.append(
                    {
                        "tier": tier_idx,
                        "model": tier.model,
                        "attempt": attempt,
                        "outcome": "validation_error",
                        "latency_seconds": attempt_elapsed,
                        "prompt_tokens": None,
                        "completion_tokens": None,
                        "total_tokens": None,
                        "cached_tokens": None,
                        "estimated_cost_usd": None,
                    }
                )
                last_exc = exc
                candidate = _try_build_unvalidated_ticket(exc)
                if candidate is not None:
                    last_unvalidated_candidate = candidate
                request_messages = _messages_with_repair_instruction(messages, exc)

                if attempt < tier.max_attempts:
                    logger.warning(
                        "Ticket extraction validation failed on model=%s attempt %s/%s (%.2fs); "
                        "retrying with repair instruction: %s",
                        tier.model,
                        attempt,
                        tier.max_attempts,
                        attempt_elapsed,
                        exc,
                    )
                elif has_next_tier:
                    next_model = resolved_tiers[tier_idx].model
                    logger.warning(
                        "Ticket extraction validation failed on model=%s after %s attempt(s) (%.2fs); "
                        "escalating to %s: %s",
                        tier.model,
                        tier.max_attempts,
                        attempt_elapsed,
                        next_model,
                        exc,
                    )
                    escalations.append(
                        {
                            "model": tier.model,
                            "attempts": tier.max_attempts,
                            "reason": "validation_error",
                        }
                    )
                continue

            attempt_elapsed = round(time.perf_counter() - attempt_start, 2)

            if has_next_tier and fallback_cfg.escalate_on_empty_items and not getattr(ticket, "items", None):
                next_model = resolved_tiers[tier_idx].model
                attempt_history.append(
                    {
                        "tier": tier_idx,
                        "model": tier.model,
                        "attempt": attempt,
                        "outcome": "empty_items",
                        "latency_seconds": attempt_elapsed,
                        **usage,
                        "estimated_cost_usd": est_cost,
                    }
                )
                logger.warning(
                    "Ticket extraction returned 0 items on model=%s (%.2fs, tokens=%s, est_cost=%s); escalating to %s",
                    tier.model,
                    attempt_elapsed,
                    usage["total_tokens"],
                    f"${est_cost:.6f}" if est_cost is not None else "N/A",
                    next_model,
                )
                last_unvalidated_candidate = ticket
                escalations.append(
                    {
                        "model": tier.model,
                        "attempts": attempt,
                        "reason": "empty_items",
                    }
                )
                request_messages = messages
                break

            if has_next_tier and fallback_cfg.escalate_on_low_confidence:
                min_conf = _min_ticket_confidence(ticket)
                if min_conf is not None and min_conf < fallback_cfg.min_confidence:
                    next_model = resolved_tiers[tier_idx].model
                    attempt_history.append(
                        {
                            "tier": tier_idx,
                            "model": tier.model,
                            "attempt": attempt,
                            "outcome": f"low_confidence:{min_conf:.2f}",
                            "latency_seconds": attempt_elapsed,
                            **usage,
                            "estimated_cost_usd": est_cost,
                        }
                    )
                    logger.warning(
                        "Ticket extraction low confidence (%.2f < %.2f) on model=%s (%.2fs, tokens=%s, est_cost=%s); escalating to %s",
                        min_conf,
                        fallback_cfg.min_confidence,
                        tier.model,
                        attempt_elapsed,
                        usage["total_tokens"],
                        f"${est_cost:.6f}" if est_cost is not None else "N/A",
                        next_model,
                    )
                    last_unvalidated_candidate = ticket
                    escalations.append(
                        {
                            "model": tier.model,
                            "attempts": attempt,
                            "reason": f"low_confidence:{min_conf:.2f}",
                        }
                    )
                    request_messages = messages
                    break

            attempt_history.append(
                {
                    "tier": tier_idx,
                    "model": tier.model,
                    "attempt": attempt,
                    "outcome": "ok",
                    "latency_seconds": attempt_elapsed,
                    **usage,
                    "estimated_cost_usd": est_cost,
                }
            )
            result_ticket = _attach_extraction_metadata(
                ticket,
                resolved_model=tier.model,
                resolved_tier=tier_idx,
                attempts=total_attempts,
                escalations=escalations,
                used_fallback=False,
                attempt_history=attempt_history,
                total_latency_seconds=time.perf_counter() - overall_start,
            )
            _log_extraction_summary(result_ticket, total_tiers=len(resolved_tiers))
            return result_ticket

    if fallback_cfg.on_exhausted == "return_unvalidated" and last_unvalidated_candidate is not None:
        logger.warning(
            "All extraction tiers failed strict validation after %s total attempts; "
            "returning unvalidated fallback ticket for manual review.",
            total_attempts,
        )
        fallback_ticket = _attach_extraction_metadata(
            last_unvalidated_candidate,
            resolved_model=resolved_tiers[-1].model,
            resolved_tier=len(resolved_tiers),
            attempts=total_attempts,
            escalations=escalations,
            used_fallback=True,
            attempt_history=attempt_history,
            total_latency_seconds=time.perf_counter() - overall_start,
        )
        _log_extraction_summary(fallback_ticket, total_tiers=len(resolved_tiers))
        return fallback_ticket

    if last_exc is not None:
        logger.error(
            "Ticket extraction validation failed across all %s tier(s) (%s total attempts, %.2fs): %s",
            len(resolved_tiers),
            total_attempts,
            time.perf_counter() - overall_start,
            last_exc,
        )
        raise last_exc

    raise RuntimeError("Ticket extraction retry loop exited unexpectedly")


def _parsed_ticket_from_response(response: Any) -> Ticket:
    message = response.choices[0].message
    parsed_ticket = message.parsed
    if parsed_ticket is None:
        raise ModelRefusalError(f"Model refused: {message.refusal}")
    return parsed_ticket


def _messages_with_repair_instruction(
    messages: list[dict[str, Any]],
    exc: ValidationError | json.JSONDecodeError,
) -> list[dict[str, Any]]:
    return [
        *messages,
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": _repair_instruction(exc),
                }
            ],
        },
    ]


def _repair_instruction(exc: ValidationError | json.JSONDecodeError) -> str:
    return (
        "Previous response failed schema validation for the Ticket response_format.\n"
        "Return the same receipt extraction again as valid JSON matching the Ticket schema. "
        "Fix only the fields, types, and constraints listed below. Do not include markdown.\n\n"
        f"{_format_validation_error(exc)}"
    )


def _format_validation_error(exc: ValidationError | json.JSONDecodeError) -> str:
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        lines = []
        for error in errors[:REPAIR_ERROR_LIMIT]:
            location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
            error_type = error.get("type", "validation_error")
            message = error.get("msg", str(exc))
            lines.append(f"- {location}: {message} ({error_type})")
        remaining = len(errors) - REPAIR_ERROR_LIMIT
        if remaining > 0:
            lines.append(f"- {remaining} more validation errors omitted")
        return "\n".join(lines)
    return str(exc)


# Prepare the API request
def extract_receipt_text(
    image_path: str,
    *,
    model: str | None = None,
    tiers: Sequence[ExtractionModelTier] | None = None,
    fallback: ExtractionFallbackConfig | None = None,
) -> Ticket:
    base64_image = encode_image_to_base64(image_path)
    logger.info(f"Extracting text from image: {image_path}")
    try:
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": EXTRACTION_PROMPT
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{base64_image}",
                            "detail": "high",
                        }
                    }
                ]
            }
        ]
        parsed_ticket = extract_ticket_from_messages(
            messages,
            model=model,
            tiers=tiers,
            fallback=fallback,
        )

        if getattr(parsed_ticket, "store_name", None) and parsed_ticket.store_name.value:
            parsed_ticket.store_name.value = normalize_store_name(parsed_ticket.store_name.value)
        logger.info("GPT extraction successful for %s", image_path)
        return parsed_ticket
    except (ValidationError, json.JSONDecodeError) as e:
        logger.error(f"Validation or parsing error: {e}")
        raise
    except ModelRefusalError as e:
        logger.error(f"Model refusal: {e}")
        raise
    except Exception as e:
        logger.error(f"GPT extraction failed: {str(e)}")
        raise
# Example usage

def generate_embedding(text:str):
    response = client.embeddings.create(
    input=text,
    model="text-embedding-3-small"
    )
    return response.data[0].embedding

def categorize_item(item:str)->str:
    """
    Categorize an item using OpenAI.
    """
    logger.info(f"Categorizing item: {item}")

    category_options = [f"{value} ({label})" for value, label in Category.choices]
    categories_str = ", ".join(category_options)
    category_lookup = {
        value.lower(): value
        for value, _ in Category.choices
    }
    category_lookup.update({
        label.lower(): value
        for value, label in Category.choices
    })

    response = client.chat.completions.create(
        model="gpt-6-luna",
        seed=0,
        messages=[
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": f"Categorize this item '{item}' as one of the following categories: {categories_str}. "
                    "Items will be in Spanish. "
                    "Return ONLY the exact category key, not the full label. "
                    "If you don't know the category, return 'other'."
                }
            ]
        }
    ])

    raw_category = response.choices[0].message.content.strip().strip("'\"")
    category = normalize_category_key(raw_category) or category_lookup.get(raw_category.lower(), "other")
    logger.info(f"GPT categorization successful: {category}")
    return category

def extract_bank_statement_text(pdf_path:str):
    return "Bank accounts are not implemented yet"

def transcribe_and_extract_text(audio_path:str):
    """
    Transcribe audio file and extract structured data.
    """
    logger.info(f"Starting transcription and extraction for: {audio_path}")
    
    try:
        # 1. Transcribe the audio
        logger.info("Step 1: Transcribing audio...")
        transcription = client.audio.transcriptions.create(
            model="whisper-1",
            file=open(audio_path, "rb"),
            language="es"  # Specify language for better accuracy
        )
        transcribed_text = transcription.text
        logger.info(f"Transcription complete: {transcribed_text[:100]}...")
        
        # 2. Extract structured data from transcription
        logger.info("Step 2: Extracting structured data from transcription...")

        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": EXTRACTION_PROMPT + f"\n\nTranscription:\n{transcribed_text}\n\n"
                    }
                ]
            }
        ]
        parsed_ticket = extract_ticket_from_messages(messages)

        if getattr(parsed_ticket, "store_name", None) and parsed_ticket.store_name.value:
            parsed_ticket.store_name.value = normalize_store_name(parsed_ticket.store_name.value)
        
        logger.info(f"Extraction successful: {len(parsed_ticket.items)} items found")
        return parsed_ticket
        
    except (ValidationError, json.JSONDecodeError) as e:
        logger.error(f"Validation or parsing error: {e}")
        raise
    except ModelRefusalError as e:
        logger.error(f"Model refusal: {e}")
        raise
    except Exception as e:
        logger.error(f"Transcription or extraction failed: {str(e)}")
        raise



def find_nearest_category(item_name_string: str) -> tuple[str | None, list[float], float | None]:
    # 1. Generate embedding for the newly extracted item
    new_vector = generate_embedding(item_name_string)
    # 2. Query Postgres for the closest match in your history
    closest_match = receipt_services.get_closest_match_receipt_item(item_name_string, new_vector)

    # 3. Set a strict similarity threshold (0.0 means identical, 1.0 means opposite)
    # 0.3 to 0.4 is generally a safe spot for semantic similarity
    if closest_match and closest_match.distance < 0.35:
        logger.info(f"Found similar category: {closest_match.category} with distance {closest_match.distance}")
        logger.info(f"Item name: {item_name_string}")
        logger.info(f"Closest match: {closest_match.name}")
        return closest_match.category, new_vector, float(closest_match.distance)

    return None, new_vector, None
