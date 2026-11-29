#!/usr/bin/env python3
"""scripts/check_model.py

For each model in the LeaseLens model chain, try:
  1. A text prompt
  2. A small synthetic image prompt
  3. A JSON prompt

Prints OK or FAIL for each check. Never prints the API key.

Usage:
    python scripts/check_model.py
"""

from __future__ import annotations

import os
import sys

# Allow running from the repo root or from scripts/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _make_tiny_png() -> bytes:
    """Return a minimal valid PNG (1x1 red pixel)."""
    import base64
    # 1x1 red pixel PNG, base64-encoded
    RED_PNG_B64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
        "z8BQDwADhQGAWjR9awAAAABJRU5ErkJggg=="
    )
    return base64.b64decode(RED_PNG_B64)


def _check_text(client, model_name: str) -> tuple[bool, str]:
    try:
        from google.genai import types as genai_types
        parts = [genai_types.Part.from_text(text="Reply with the single word: hello")]
        config = genai_types.GenerateContentConfig(temperature=0.0)
        response = client.models.generate_content(
            model=model_name, contents=parts, config=config
        )
        text = (response.text or "").strip().lower()
        if "hello" in text:
            return True, "text OK"
        return True, f"text OK (reply: {text[:40]!r})"
    except Exception as exc:
        return False, f"text FAIL: {exc}"


def _check_image(client, model_name: str) -> tuple[bool, str]:
    try:
        from google.genai import types as genai_types
        png = _make_tiny_png()
        parts = [
            genai_types.Part.from_text(text="What colour is this image? Reply in one word."),
            genai_types.Part.from_bytes(data=png, mime_type="image/png"),
        ]
        config = genai_types.GenerateContentConfig(temperature=0.0)
        response = client.models.generate_content(
            model=model_name, contents=parts, config=config
        )
        text = (response.text or "").strip()
        return True, f"image OK (reply: {text[:40]!r})"
    except Exception as exc:
        return False, f"image FAIL: {exc}"


def _check_json(client, model_name: str) -> tuple[bool, str]:
    try:
        from google.genai import types as genai_types
        schema = {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
        }
        parts = [genai_types.Part.from_text(
            text='Reply with JSON: {"answer": "yes"}'
        )]
        config = genai_types.GenerateContentConfig(
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=schema,
        )
        response = client.models.generate_content(
            model=model_name, contents=parts, config=config
        )
        text = (response.text or "").strip()
        import json
        parsed = json.loads(text)
        return True, f"JSON OK (answer={parsed.get('answer')!r})"
    except Exception as exc:
        return False, f"JSON FAIL: {exc}"


def main() -> None:
    try:
        from google import genai
    except ImportError:
        print("ERROR: google-genai is not installed. Run: pip install google-genai")
        sys.exit(1)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        try:
            import streamlit as st
            api_key = st.secrets.get("GEMINI_API_KEY", "").strip()
        except Exception:
            pass

    if not api_key:
        print("ERROR: GEMINI_API_KEY not set. Export it as an environment variable.")
        sys.exit(1)

    client = genai.Client(api_key=api_key)

    # Read model chain from environment (same logic as core.gemma)
    env_models = os.environ.get("LEASELENS_MODELS", "").strip()
    if env_models:
        models = [m.strip() for m in env_models.split(",") if m.strip()]
    else:
        from core.gemma import DEFAULT_MODELS
        models = list(DEFAULT_MODELS)

    any_fail = False
    for model_name in models:
        print(f"\n=== {model_name} ===")
        for label, check_fn in [
            ("text", _check_text),
            ("image", _check_image),
            ("json", _check_json),
        ]:
            ok, detail = check_fn(client, model_name)
            status = "OK  " if ok else "FAIL"
            if not ok:
                any_fail = True
            print(f"  [{status}] {label}: {detail}")

    print()
    if any_fail:
        print("Some checks failed. See details above.")
        sys.exit(1)
    else:
        print("All checks passed.")


if __name__ == "__main__":
    main()
