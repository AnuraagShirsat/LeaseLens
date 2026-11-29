"""Tests for core.gemma — fully mocked, no Gemini API key required.

Covers:
  - Fallback order across the model chain
  - 429/quota retry with delay then fallback
  - JSON-mode learning (a model that rejects JSON mode is not asked again)
  - GemmaError wrapping for all failures
  - ask_text temperature and image passthrough
  - ask_json retries on bad output, success on second attempt
  - Code-fence stripping
"""

from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock, patch, call

import pytest

from core import gemma
from core.gemma import GemmaError
from core.schema import AgreementExtract, Clause


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _make_response(text: str):
    """Return a mock Gemini response object."""
    mock = MagicMock()
    mock.text = text
    return mock


def _clause_payload(**overrides):
    base = {
        "clause_id": "C1",
        "heading": "Security Deposit",
        "text": "Tenant shall pay a deposit of INR 100,000.",
        "page": 2,
        "read_confidence": "high",
        "read_note": None,
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture(autouse=True)
def reset_json_rejected():
    """Clear JSON-rejection memory between tests."""
    with gemma._json_rejected_lock:
        gemma._json_rejected.clear()
    yield
    with gemma._json_rejected_lock:
        gemma._json_rejected.clear()


@pytest.fixture(autouse=True)
def mock_api_key(monkeypatch):
    """Provide a fake API key so _get_api_key() doesn't fail."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")


# --------------------------------------------------------------------------- #
# ask_text — happy path
# --------------------------------------------------------------------------- #

def test_ask_text_returns_string():
    with patch("core.gemma._call_model", return_value="hello") as m:
        result = gemma.ask_text("hi")
    assert result == "hello"
    m.assert_called_once()
    _, kwargs = m.call_args
    assert kwargs.get("temperature") == gemma.TEXT_TEMPERATURE


def test_ask_text_with_images_passes_them_through():
    png = b"\x89PNG\r\n\x1a\n"
    with patch("core.gemma._call_model", return_value="ok") as m:
        gemma.ask_text("describe", images=[png])
    _, kwargs = m.call_args
    assert kwargs.get("images") == [png]


# --------------------------------------------------------------------------- #
# ask_json — happy path
# --------------------------------------------------------------------------- #

def test_ask_json_success_returns_pydantic_object():
    payload = json.dumps(_clause_payload())
    with patch("core.gemma._call_model", return_value=payload):
        result = gemma.ask_json("Extract.", Clause)
    assert isinstance(result, Clause)
    assert result.clause_id == "C1"
    assert result.read_confidence == "high"


def test_ask_json_strips_markdown_code_fences():
    fenced = "```json\n" + json.dumps(_clause_payload()) + "\n```"
    with patch("core.gemma._call_model", return_value=fenced):
        result = gemma.ask_json("Extract.", Clause)
    assert result.clause_id == "C1"


def test_ask_json_passes_schema_to_call_model():
    payload = json.dumps(_clause_payload())
    with patch("core.gemma._call_model", return_value=payload) as m:
        gemma.ask_json("Extract.", Clause, temperature=0.0)
    _, kwargs = m.call_args
    assert kwargs.get("response_schema") == Clause.model_json_schema()
    assert kwargs.get("temperature") == 0.0


def test_ask_json_with_images_passes_them_through():
    png = b"\x89PNG\r\n\x1a\n"
    payload = json.dumps(_clause_payload())
    with patch("core.gemma._call_model", return_value=payload) as m:
        gemma.ask_json("Extract.", Clause, images=[png])
    _, kwargs = m.call_args
    assert kwargs.get("images") == [png]


def test_ask_json_works_with_nested_schema():
    payload = {
        "clauses": [_clause_payload()],
        "key_terms": {"monthly_rent": 50000},
        "full_text": "…",
        "page_count": 10,
    }
    with patch("core.gemma._call_model", return_value=json.dumps(payload)):
        result = gemma.ask_json("Extract.", AgreementExtract)
    assert isinstance(result, AgreementExtract)
    assert result.clauses[0].clause_id == "C1"


# --------------------------------------------------------------------------- #
# ask_json — retry on bad output
# --------------------------------------------------------------------------- #

def test_ask_json_retries_on_invalid_then_succeeds():
    good = json.dumps(_clause_payload(clause_id="C2"))
    responses = iter(["not json", good])
    with patch("core.gemma._call_model", side_effect=lambda *a, **kw: next(responses)) as m:
        result = gemma.ask_json("Extract.", Clause)
    assert result.clause_id == "C2"
    assert m.call_count == 2


def test_ask_json_retries_on_schema_violation():
    bad = json.dumps(_clause_payload(read_confidence="VERY_HIGH"))
    good = json.dumps(_clause_payload(read_confidence="low"))
    responses = iter([bad, good])
    with patch("core.gemma._call_model", side_effect=lambda *a, **kw: next(responses)):
        result = gemma.ask_json("Extract.", Clause)
    assert result.read_confidence == "low"


def test_ask_json_gives_up_after_retries():
    with patch("core.gemma._call_model", return_value="still bad") as m:
        with pytest.raises(GemmaError, match="invalid output"):
            gemma.ask_json("Extract.", Clause, retries=1)
    assert m.call_count == 2  # initial + 1 retry


# --------------------------------------------------------------------------- #
# ask_json — error paths
# --------------------------------------------------------------------------- #

def test_ask_json_propagates_gemma_error():
    with patch("core.gemma._call_model", side_effect=GemmaError("busy")):
        with pytest.raises(GemmaError, match="busy"):
            gemma.ask_json("Extract.", Clause)


# --------------------------------------------------------------------------- #
# _call_model — fallback order
# --------------------------------------------------------------------------- #

def _make_genai_client_mock(responses_by_model: dict):
    """
    Build a mock client where client.models.generate_content raises or returns
    based on the model name.
    """
    client = MagicMock()

    def _generate(model, contents, config):
        resp_or_exc = responses_by_model.get(model, Exception(f"model {model} unknown"))
        if isinstance(resp_or_exc, BaseException):
            raise resp_or_exc
        return resp_or_exc

    client.models.generate_content.side_effect = _generate
    return client


def test_call_model_falls_back_to_second_model_on_error():
    """If the first model fails (non-quota), try the second."""
    model_chain = ["model-a", "model-b"]
    responses = {
        "model-a": RuntimeError("first model failed"),
        "model-b": _make_response("ok from b"),
    }
    client = _make_genai_client_mock(responses)

    with patch("core.gemma._model_chain", return_value=model_chain), \
         patch("core.gemma._get_client", return_value=client), \
         patch("core.gemma._build_parts", return_value=[]):
        from google.genai import types as genai_types
        with patch.object(genai_types, "GenerateContentConfig", return_value=MagicMock()):
            result = gemma._call_model("hello")

    assert result == "ok from b"


def test_call_model_fallback_order_is_chain_order():
    """Model fallback follows the chain in order."""
    called = []

    def _generate(model, contents, config):
        called.append(model)
        if model != "model-c":
            raise RuntimeError("fail")
        return _make_response("ok")

    client = MagicMock()
    client.models.generate_content.side_effect = _generate

    model_chain = ["model-a", "model-b", "model-c"]
    with patch("core.gemma._model_chain", return_value=model_chain), \
         patch("core.gemma._get_client", return_value=client), \
         patch("core.gemma._build_parts", return_value=[]):
        from google.genai import types as genai_types
        with patch.object(genai_types, "GenerateContentConfig", return_value=MagicMock()):
            result = gemma._call_model("hello")

    assert result == "ok"
    assert called == ["model-a", "model-b", "model-c"]


def test_call_model_raises_gemma_error_when_all_models_fail():
    """When every model fails, GemmaError is raised."""
    client = MagicMock()
    client.models.generate_content.side_effect = RuntimeError("all fail")

    with patch("core.gemma._model_chain", return_value=["model-x", "model-y"]), \
         patch("core.gemma._get_client", return_value=client), \
         patch("core.gemma._build_parts", return_value=[]):
        from google.genai import types as genai_types
        with patch.object(genai_types, "GenerateContentConfig", return_value=MagicMock()):
            with pytest.raises(GemmaError, match="busy"):
                gemma._call_model("hello")


# --------------------------------------------------------------------------- #
# _call_model — 429 / quota retry
# --------------------------------------------------------------------------- #

def test_call_model_retries_quota_errors_with_delay():
    """Quota errors trigger a sleep + retry on the same model."""
    call_count = [0]

    def _generate(model, contents, config):
        call_count[0] += 1
        if call_count[0] < 3:
            raise Exception("429 quota exceeded")
        return _make_response("ok after retry")

    client = MagicMock()
    client.models.generate_content.side_effect = _generate

    with patch("core.gemma._model_chain", return_value=["model-a"]), \
         patch("core.gemma._get_client", return_value=client), \
         patch("core.gemma._build_parts", return_value=[]), \
         patch("core.gemma.time.sleep") as mock_sleep:
        from google.genai import types as genai_types
        with patch.object(genai_types, "GenerateContentConfig", return_value=MagicMock()):
            result = gemma._call_model("hello")

    assert result == "ok after retry"
    assert mock_sleep.call_count >= 2


# --------------------------------------------------------------------------- #
# JSON-mode learning
# --------------------------------------------------------------------------- #

def test_json_mode_learning_stops_requesting_json_for_rejected_model():
    """After a model rejects JSON mode, it is not requested again."""
    call_configs = []
    call_count = [0]

    def _generate(model, contents, config):
        call_count[0] += 1
        call_configs.append(config)
        if call_count[0] == 1:
            # Simulate JSON-mode rejection
            raise Exception("invalid schema json mime unsupported")
        # Second call: plain text that happens to be valid JSON
        return _make_response(json.dumps(_clause_payload()))

    client = MagicMock()
    client.models.generate_content.side_effect = _generate

    with patch("core.gemma._model_chain", return_value=["model-json-test"]), \
         patch("core.gemma._get_client", return_value=client), \
         patch("core.gemma._build_parts", return_value=[]):
        from google.genai import types as genai_types
        with patch.object(genai_types, "GenerateContentConfig", return_value=MagicMock()):
            result = gemma._call_model(
                "prompt", response_schema={"type": "object"}
            )

    # Model is now marked as JSON-rejected
    assert gemma._is_json_rejected("model-json-test")


def test_json_rejected_flag_is_per_model():
    """Rejecting JSON mode for one model does not affect other models."""
    gemma._mark_json_rejected("model-bad")
    assert gemma._is_json_rejected("model-bad")
    assert not gemma._is_json_rejected("model-good")


def test_json_rejected_flag_is_thread_safe():
    """Concurrent writes to the rejection set do not corrupt state."""
    errors = []

    def _mark(model_name):
        try:
            gemma._mark_json_rejected(model_name)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_mark, args=(f"model-{i}",)) for i in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    with gemma._json_rejected_lock:
        assert len(gemma._json_rejected) == 50


# --------------------------------------------------------------------------- #
# is_available
# --------------------------------------------------------------------------- #

def test_is_available_true_when_key_set(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "some-key")
    assert gemma.is_available() is True


def test_is_available_false_when_no_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    # Also mock streamlit so it doesn't interfere
    with patch("core.gemma._get_api_key", side_effect=GemmaError("no key")):
        assert gemma.is_available() is False


# --------------------------------------------------------------------------- #
# _strip_code_fences
# --------------------------------------------------------------------------- #

def test_strip_code_fences_plain():
    assert gemma._strip_code_fences('{"a":1}') == '{"a":1}'


def test_strip_code_fences_json_block():
    result = gemma._strip_code_fences('```json\n{"a":1}\n```')
    assert result == '{"a":1}'


def test_strip_code_fences_plain_block():
    result = gemma._strip_code_fences('```\n{"a":1}\n```')
    assert result == '{"a":1}'
