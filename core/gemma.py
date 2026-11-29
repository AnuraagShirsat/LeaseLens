# core/gemma.py
"""Thread-safe Google Gemini API client for LeaseLens.

Reads GEMINI_API_KEY from the environment or Streamlit secrets.

Default model chain (overridable with LEASELENS_MODELS env var, comma-separated):
  "gemma-4-31b-it"  ->  "gemma-4-26b-a4b-it"  ->  "gemini-3.5-flash-lite"

Falls back to the next model on any error.
Retries 429/quota errors with short delays.
Supports text, image and JSON output.
If a model rejects JSON mode, remembers that and stops requesting it for that model.
Wraps all failures in a user-friendly GemmaError.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from typing import Any, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

DEFAULT_MODELS = [
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
    "gemini-3.5-flash-lite",
]

TEMPERATURE = 0.0          # deterministic/factual for legal text
TEXT_TEMPERATURE = 0.3     # slightly warmer for free-form text

_RETRY_DELAYS = [2, 5, 10]   # seconds between 429 retries


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class GemmaError(Exception):
    """User-friendly error raised for any Gemini/model failure."""


# --------------------------------------------------------------------------- #
# Key resolution
# --------------------------------------------------------------------------- #

def _get_api_key() -> str:
    """Return the Gemini API key from the environment or Streamlit secrets.

    Never prints or logs the key.
    Raises GemmaError if no key is found.
    """
    # 1. Environment variable
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key

    # 2. Streamlit secrets (only if streamlit is importable)
    try:
        import streamlit as st
        key = st.secrets.get("GEMINI_API_KEY", "").strip()
        if key:
            return key
    except Exception:
        pass

    raise GemmaError(
        "No Gemini API key found. "
        "Set the GEMINI_API_KEY environment variable or add it to "
        ".streamlit/secrets.toml."
    )


# --------------------------------------------------------------------------- #
# Model chain
# --------------------------------------------------------------------------- #

def _model_chain() -> list[str]:
    """Return the list of models to try, in order."""
    env = os.environ.get("LEASELENS_MODELS", "").strip()
    if env:
        return [m.strip() for m in env.split(",") if m.strip()]
    return list(DEFAULT_MODELS)


# --------------------------------------------------------------------------- #
# Per-model memory: which models have rejected JSON mode
# --------------------------------------------------------------------------- #

_json_rejected_lock = threading.Lock()
_json_rejected: set[str] = set()


def _mark_json_rejected(model: str) -> None:
    with _json_rejected_lock:
        _json_rejected.add(model)


def _is_json_rejected(model: str) -> bool:
    with _json_rejected_lock:
        return model in _json_rejected


# --------------------------------------------------------------------------- #
# Google Generative AI helpers
# --------------------------------------------------------------------------- #

def _get_client():
    """Return a configured google-genai Client."""
    try:
        from google import genai  # type: ignore[import]
        from google.genai import types as genai_types  # noqa: F401
    except ImportError as exc:
        raise GemmaError(
            "The google-genai package is not installed. "
            "Run: pip install google-genai"
        ) from exc

    api_key = _get_api_key()
    return genai.Client(api_key=api_key)


def _build_parts(prompt: str, images: Optional[list[bytes]]) -> list[Any]:
    """Build the content parts list for a generate call."""
    try:
        from google.genai import types as genai_types  # type: ignore[import]
    except ImportError:
        return [{"text": prompt}]

    parts: list[Any] = [genai_types.Part.from_text(text=prompt)]
    if images:
        for img_bytes in images:
            # Detect MIME type from magic bytes
            mime = "image/jpeg"
            if img_bytes[:4] == b"\x89PNG":
                mime = "image/png"
            elif img_bytes[:3] in (b"GIF", ):
                mime = "image/gif"
            b64 = base64.b64encode(img_bytes).decode("ascii")
            parts.append(
                genai_types.Part.from_bytes(data=base64.b64decode(b64), mime_type=mime)
            )
    return parts


def _is_quota_error(exc: Exception) -> bool:
    """Return True if the exception looks like a 429 / quota error."""
    msg = str(exc).lower()
    return any(k in msg for k in ("429", "quota", "resource_exhausted", "rate limit"))


def _strip_code_fences(text: str) -> str:
    """Remove ```json ... ``` fences that some models emit around JSON."""
    cleaned = text.strip()
    if not cleaned.startswith("```"):
        return cleaned
    cleaned = cleaned.split("```", 1)[1]
    if "\n" in cleaned:
        first_line, rest = cleaned.split("\n", 1)
        if first_line.strip().lower() in {"json", "json5", "jsonc"}:
            cleaned = rest
    if "```" in cleaned:
        cleaned = cleaned.split("```", 1)[0]
    return cleaned.strip()


# --------------------------------------------------------------------------- #
# Core call with model fallback and retry
# --------------------------------------------------------------------------- #

def _call_model(
    prompt: str,
    images: Optional[list[bytes]] = None,
    temperature: float = TEMPERATURE,
    response_schema: Optional[dict] = None,
    response_model: Optional[type] = None,
) -> str:
    """Try each model in the chain. Return raw text content.

    - Retries quota/429 errors with short delays.
    - Falls back to the next model on other errors.
    - Skips JSON mode for models that have previously rejected it.
    """
    try:
        from google import genai  # type: ignore[import]
        from google.genai import types as genai_types  # type: ignore[import]
    except ImportError as exc:
        raise GemmaError(
            "The google-genai package is not installed. "
            "Run: pip install google-genai"
        ) from exc

    client = _get_client()
    models = _model_chain()
    if not models:
        raise GemmaError("No models configured. Check LEASELENS_MODELS.")

    last_error: Optional[Exception] = None

    for model_name in models:
        # Decide whether to use JSON mode for this model
        use_json = (response_schema is not None) and not _is_json_rejected(model_name)

        # Build generation config
        config_kwargs: dict[str, Any] = {"temperature": temperature}
        if use_json and response_schema is not None:
            try:
                config_kwargs["response_mime_type"] = "application/json"
                config_kwargs["response_schema"] = response_schema
            except Exception:
                use_json = False

        for attempt, delay in enumerate([0] + _RETRY_DELAYS):
            if delay > 0:
                logger.info("Quota error; waiting %ds before retry on %s", delay, model_name)
                time.sleep(delay)
            try:
                parts = _build_parts(prompt, images)
                gen_config = genai_types.GenerateContentConfig(
                    **{k: v for k, v in config_kwargs.items()}
                )
                response = client.models.generate_content(
                    model=model_name,
                    contents=parts,
                    config=gen_config,
                )
                text = response.text
                if text is None:
                    raise ValueError("Model returned empty response")
                return text

            except Exception as exc:
                if _is_quota_error(exc):
                    last_error = exc
                    if attempt < len(_RETRY_DELAYS):
                        continue   # retry with next delay
                    # All retries exhausted for this model, fall through to next
                    logger.warning("Quota exhausted on %s, trying next model", model_name)
                    break

                # Check if this was a JSON-mode rejection
                msg = str(exc).lower()
                if use_json and any(k in msg for k in (
                    "json", "schema", "mime", "unsupported", "invalid"
                )):
                    logger.warning(
                        "Model %s rejected JSON mode; will not request it again. Error: %s",
                        model_name, exc,
                    )
                    _mark_json_rejected(model_name)
                    # Retry without JSON mode on same model
                    use_json = False
                    config_kwargs.pop("response_mime_type", None)
                    config_kwargs.pop("response_schema", None)
                    last_error = exc
                    continue

                # Any other error: try next model
                logger.warning("Model %s failed (%s), trying next model", model_name, exc)
                last_error = exc
                break

    # All models failed
    raise GemmaError(
        "The AI service is busy right now. Please try again in a minute."
    ) from last_error


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def ask_text(prompt: str, images: Optional[list[bytes]] = None) -> str:
    """Return a free-form text response from the configured model chain."""
    try:
        return _call_model(prompt, images=images, temperature=TEXT_TEMPERATURE)
    except GemmaError:
        raise
    except Exception as exc:
        raise GemmaError(
            "The AI service is busy right now. Please try again in a minute."
        ) from exc


def ask_json(
    prompt: str,
    response_model: Type[T],
    images: Optional[list[bytes]] = None,
    retries: int = 2,
    temperature: float = TEMPERATURE,
) -> T:
    """Ask the model and parse+validate the reply into ``response_model``.

    Falls back gracefully if the model rejects JSON mode: parses the
    plain-text response as JSON instead.
    """
    schema = response_model.model_json_schema()
    last_error: Optional[Exception] = None

    for attempt in range(retries + 1):
        effective_prompt = prompt
        if attempt > 0:
            effective_prompt = (
                f"{prompt}\n\n"
                "Return ONLY valid JSON that conforms exactly to the schema. "
                "No prose, no markdown, no code fences."
            )

        try:
            raw = _call_model(
                effective_prompt,
                images=images,
                temperature=temperature,
                response_schema=schema,
                response_model=response_model,
            )
        except GemmaError:
            raise
        except Exception as exc:
            last_error = exc
            continue

        try:
            cleaned = _strip_code_fences(raw)
            return response_model.model_validate_json(cleaned)
        except (ValidationError, json.JSONDecodeError, ValueError) as exc:
            last_error = exc
            continue

    raise GemmaError(
        f"The model returned invalid output after {retries + 1} attempt(s). "
        f"Last error: {last_error}"
    )


# --------------------------------------------------------------------------- #
# Legacy compatibility shim (kept for any code that checks availability)
# --------------------------------------------------------------------------- #

def is_available() -> bool:
    """Return True if a Gemini API key is configured."""
    try:
        _get_api_key()
        return True
    except GemmaError:
        return False
