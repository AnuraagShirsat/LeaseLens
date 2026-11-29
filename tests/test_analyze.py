# tests/test_analyze.py
"""Tests for core.analyze with a mocked gemma layer."""

from __future__ import annotations

import json
import re

import pytest

from core import analyze, rules
from core.schema import AgreementExtract, Clause, KeyTerms


@pytest.fixture
def kb(monkeypatch, tmp_path):
    payload = {
        "rules": [
            {
                "rule_id": "R-DEP-1",
                "title": "Deposit must be refundable",
                "rule_type": "legal_requirement",
                "source_name": "Test Statute",
                "summary": "Security deposits must generally be refundable.",
                "topics": ["deposit"],
                "date_checked": "2024-01-01",
            },
            {
                "rule_id": "R-DEP-2",
                "title": "Deposit cap",
                "rule_type": "legal_requirement",
                "source_name": "Test Statute",
                "summary": "Deposit amounts may be capped by law.",
                "topics": ["deposit"],
                "date_checked": "2024-01-01",
            },
        ]
    }
    path = tmp_path / "kb.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    rules.load_rules(path)
    try:
        yield rules
    finally:
        rules._reset_cache()


@pytest.fixture
def extract_two_clauses():
    clauses = [
        Clause(
            clause_id="c1",
            text="The security deposit shall be non-refundable under all circumstances.",
            page=1,
            read_confidence="high",
        ),
        Clause(
            clause_id="c2",
            text="IN WITNESS WHEREOF the parties have signed below.",
            page=2,
            read_confidence="high",
        ),
    ]
    return AgreementExtract(
        clauses=clauses,
        key_terms=KeyTerms(security_deposit=100000),
        full_text="\n".join(c.text for c in clauses),
        page_count=2,
    )


_TOPIC_RE = re.compile(r"^TOPIC:\s*(\S+)\s*$", re.MULTILINE)


def _topic_from_prompt(prompt: str) -> str | None:
    m = _TOPIC_RE.search(prompt)
    return m.group(1) if m else None


def _make_fake_ask_json(classification, *, findings_by_topic=None, finding=None):
    calls: list[str] = []

    def fake(prompt, response_model, *args, **kwargs):
        name = response_model.__name__
        calls.append(name)

        if name == "_ClassificationResult":
            return response_model(classifications=classification)

        if name == "_FindingDraft":
            if findings_by_topic is not None:
                topic = _topic_from_prompt(prompt)
                if topic is not None and topic in findings_by_topic:
                    return response_model(**findings_by_topic[topic])
                if "_default" in findings_by_topic:
                    return response_model(**findings_by_topic["_default"])
                raise AssertionError(f"no finding draft for topic {topic!r}")
            if finding is not None:
                return response_model(**finding)
            raise AssertionError("no finding payload configured")

        raise AssertionError(f"unexpected response_model: {name}")

    fake.calls = calls  # type: ignore[attr-defined]
    return fake


_DEPOSIT_DRAFT_HIGH = {
    "risk": "high",
    "risk_explanation": "You could lose the entire deposit.",
    "why_it_matters": "The deposit may never be returned.",
    "rule_ids": ["R-DEP-1"],
    "applicability_note": None,
    "confidence": "high",
    "suggested_question": "Could the deposit be made refundable?",
}

_OTHER_DRAFT_LOW = {
    "risk": "low",
    "risk_explanation": "Standard boilerplate clause.",
    "why_it_matters": "Nothing to worry about here.",
    "rule_ids": [],
    "applicability_note": None,
    "confidence": "high",
    "suggested_question": "…?",
}


def test_fake_rule_id_is_removed(monkeypatch, kb, extract_two_clauses):
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    deposit_draft = {**_DEPOSIT_DRAFT_HIGH, "rule_ids": ["R-DEP-1", "FAKE-RULE-999"]}
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"deposit": deposit_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)

    assert len(findings) == 1
    f = findings[0]
    assert f.clause_id == "c1"
    assert f.topic == "deposit"
    assert f.quoted_text == extract_two_clauses.clauses[0].text
    assert f.rule_ids == ["R-DEP-1"]
    assert f.evidence_status == "verified_rule"


def test_only_fake_rule_ids_are_dropped(monkeypatch, kb, extract_two_clauses):
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    deposit_draft = {
        **_DEPOSIT_DRAFT_HIGH,
        "risk": "medium",
        "confidence": "medium",
        "rule_ids": ["TOTALLY-FAKE", "ALSO-FAKE"],
    }
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"deposit": deposit_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    # Citing only unknown rule_ids must cause the finding to be removed
    assert len(findings) == 0


def test_rule_in_kb_but_not_in_candidates_is_dropped(monkeypatch, kb, extract_two_clauses):
    classification = [
        {"clause_id": "c1", "topic": "utilities"},
        {"clause_id": "c2", "topic": "other"},
    ]
    utilities_draft = {
        "risk": "medium",
        "risk_explanation": "…",
        "why_it_matters": "…",
        "rule_ids": ["R-DEP-1"],
        "applicability_note": None,
        "confidence": "medium",
        "suggested_question": "…?",
    }
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"utilities": utilities_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    # Rule not matching the topic candidates is dropped, leaving no valid rule -> finding dropped
    assert len(findings) == 0


def test_confidence_is_lower_of_model_and_read(monkeypatch, kb):
    clause = Clause(
        clause_id="c1",
        text="The deposit is non-refundable.",
        page=1,
        read_confidence="low",
    )
    extract = AgreementExtract(
        clauses=[clause],
        key_terms=KeyTerms(),
        full_text=clause.text,
        page_count=1,
    )
    fake = _make_fake_ask_json(
        [{"clause_id": "c1", "topic": "deposit"}],
        findings_by_topic={
            "deposit": {**_DEPOSIT_DRAFT_HIGH, "risk": "medium", "confidence": "high"},
        },
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract)
    assert len(findings) == 1
    assert findings[0].confidence == "low"
    assert findings[0].evidence_status == "verified_rule"


def test_other_topic_low_risk_is_skipped(monkeypatch, kb, extract_two_clauses):
    classification = [
        {"clause_id": "c1", "topic": "other"},
        {"clause_id": "c2", "topic": "other"},
    ]
    fake = _make_fake_ask_json(
        classification,
        finding={
            "risk": "low",
            "risk_explanation": "Standard boilerplate.",
            "why_it_matters": "Nothing to worry about.",
            "rule_ids": [],
            "applicability_note": None,
            "confidence": "high",
            "suggested_question": "…?",
        },
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    assert findings == []


def test_finding_without_rule_id_is_kept_as_general_caution(monkeypatch, kb, extract_two_clauses):
    classification = [
        {"clause_id": "c1", "topic": "other"},
        {"clause_id": "c2", "topic": "other"},
    ]
    fake = _make_fake_ask_json(
        classification,
        finding={
            "risk": "medium",
            "risk_explanation": "Unclear wording.",
            "why_it_matters": "You may want clarification.",
            "rule_ids": [],
            "applicability_note": "Depends on the premises type.",
            "confidence": "medium",
            "suggested_question": "Could you clarify this clause?",
        },
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    # Grounded findings with no matching KB rule are kept as general cautions
    assert len(findings) == 2
    for f in findings:
        assert f.evidence_status == "no_verified_rule_found"
        assert f.rule_ids == []


# --------------------------------------------------------------------------- #
# Grounding tests (Requirement 7)
# --------------------------------------------------------------------------- #

def test_clean_agreement_produces_zero_findings(monkeypatch, kb):
    """A clean, fully compliant agreement must produce zero findings."""
    clean_clauses = [
        Clause(
            clause_id="c1",
            text="The Tenant shall pay a monthly rent of Rs. 20,000 on or before the 5th of each month.",
            page=1,
            read_confidence="high",
        ),
        Clause(
            clause_id="c2",
            text="The Tenant has paid a refundable security deposit of Rs. 40,000 to be returned within 30 days of vacating.",
            page=1,
            read_confidence="high",
        ),
        Clause(
            clause_id="c3",
            text="This agreement is for a period of 11 months with a lock-in period of 1 month.",
            page=1,
            read_confidence="high",
        ),
        Clause(
            clause_id="c4",
            text="Either party may terminate this agreement by giving 30 days written notice.",
            page=2,
            read_confidence="high",
        ),
    ]
    clean_extract = AgreementExtract(
        clauses=clean_clauses,
        key_terms=KeyTerms(
            monthly_rent=20000,
            security_deposit=40000,
            agreement_term_months=11,
            lock_in_months=1,
            notice_period_days=30,
        ),
        full_text="\n".join(c.text for c in clean_clauses),
        page_count=2,
    )

    # Mock model that finds no violations on balanced clauses
    classification = [
        {"clause_id": "c1", "topic": "other"},
        {"clause_id": "c2", "topic": "deposit"},
        {"clause_id": "c3", "topic": "lock_in"},
        {"clause_id": "c4", "topic": "termination_notice"},
    ]
    clean_draft = {
        "risk": "low",
        "risk_explanation": "Standard balanced clause.",
        "why_it_matters": "Complies with standard terms.",
        "rule_ids": [],
        "applicability_note": None,
        "confidence": "high",
        "suggested_question": "",
    }
    fake = _make_fake_ask_json(classification, finding=clean_draft)
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(clean_extract)
    assert findings == []


def test_mock_model_made_up_quote_and_made_up_rule_id_are_removed(
    monkeypatch, kb, extract_two_clauses
):
    """A finding with a made-up quote and a finding with a made-up rule_id must both be removed."""
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "deposit"},
    ]
    # Draft 1 has a made-up quote not anywhere in the contract text
    made_up_quote_draft = {
        "quoted_text": "The tenant shall pay a 50% non-refundable penalty to landlord.",
        "risk": "high",
        "risk_explanation": "Severe financial penalty.",
        "why_it_matters": "Unfair penalty.",
        "rule_ids": ["R-DEP-1"],
        "confidence": "high",
        "suggested_question": "Can this be removed?",
    }
    # Draft 2 has a valid quote from c2, but cites a made-up rule_id
    made_up_rule_draft = {
        "quoted_text": "IN WITNESS WHEREOF the parties have signed below.",
        "risk": "medium",
        "risk_explanation": "Formal execution.",
        "why_it_matters": "Needs valid signature.",
        "rule_ids": ["NON-EXISTENT-RULE-9999"],
        "confidence": "high",
        "suggested_question": "Where do we sign?",
    }

    def fake_ask_json(prompt, response_model, *args, **kwargs):
        if response_model.__name__ == "_ClassificationResult":
            return response_model(classifications=classification)
        if response_model.__name__ == "_FindingDraft":
            if "c1" in prompt or "non-refundable under all" in prompt:
                return response_model(**made_up_quote_draft)
            return response_model(**made_up_rule_draft)
        raise AssertionError(f"Unexpected: {response_model}")

    monkeypatch.setattr(analyze.gemma, "ask_json", fake_ask_json)

    findings = analyze.analyze_clauses(extract_two_clauses)
    # Both the made-up quote finding and the made-up rule_id finding MUST be removed
    assert len(findings) == 0


def test_every_shown_quote_is_substring_of_source_text(
    monkeypatch, kb, extract_two_clauses
):
    """Assert that every finding that survives has a quoted_text that is a substring of source text."""
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    valid_draft = {
        "quoted_text": "security deposit shall be non-refundable",
        "risk": "high",
        "risk_explanation": "The deposit is non-refundable.",
        "why_it_matters": "Risk of deposit loss.",
        "rule_ids": ["R-DEP-1"],
        "confidence": "high",
        "suggested_question": "Could the deposit be refundable?",
    }
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"deposit": valid_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    assert len(findings) == 1

    source_norm = analyze.normalize_text(extract_two_clauses.full_text)
    for f in findings:
        assert len(f.quoted_text.strip()) > 0
        quote_norm = analyze.normalize_text(f.quoted_text)
        assert quote_norm in source_norm


def test_finding_with_ungrounded_quantities_is_dropped(monkeypatch, kb, extract_two_clauses):
    """If a finding mentions amounts, months, or days not in the quote, it must be dropped."""
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    # Clause c1 quote has no mention of '6 months' or '90 days' or 'Rs. 99,000'
    ungrounded_months_draft = {
        "quoted_text": "The security deposit shall be non-refundable under all circumstances.",
        "risk": "high",
        "risk_explanation": "The deposit is 6 months of rent which is excessive.",
        "why_it_matters": "Ties up money for 6 months.",
        "rule_ids": ["R-DEP-1"],
        "confidence": "high",
        "suggested_question": "Can this be reduced?",
    }
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"deposit": ungrounded_months_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    assert len(findings) == 0


def test_classification_called_once_and_only_one_analysis_per_clause(
    monkeypatch, kb, extract_two_clauses
):
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    fake = _make_fake_ask_json(
        classification,
        finding={
            "risk": "medium",
            "risk_explanation": "…",
            "why_it_matters": "…",
            "rule_ids": [],
            "applicability_note": None,
            "confidence": "medium",
            "suggested_question": "…?",
        },
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    analyze.analyze_clauses(extract_two_clauses)

    assert fake.calls.count("_ClassificationResult") == 1
    assert fake.calls.count("_FindingDraft") == len(extract_two_clauses.clauses)


def test_progress_cb_is_invoked(monkeypatch, kb, extract_two_clauses):
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    fake = _make_fake_ask_json(
        classification,
        finding={
            "risk": "low",
            "risk_explanation": "…",
            "why_it_matters": "…",
            "rule_ids": [],
            "applicability_note": None,
            "confidence": "high",
            "suggested_question": "…?",
        },
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    events: list[str] = []
    analyze.analyze_clauses(extract_two_clauses, progress_cb=events.append)

    assert any("Classifying" in e for e in events)
    assert any("Analyzing" in e for e in events)


def test_derived_six_months_of_rent_is_kept(monkeypatch, kb):
    """'6 months of rent' derived from monthly_rent=25000 and security_deposit=150000 is kept."""
    clause = Clause(
        clause_id="c1",
        text="The Tenant shall pay a security deposit of Rs. 1,50,000.",
        page=1,
        read_confidence="high",
    )
    extract = AgreementExtract(
        clauses=[clause],
        key_terms=KeyTerms(monthly_rent=25000, security_deposit=150000),
        full_text=clause.text,
        page_count=1,
    )
    fake = _make_fake_ask_json(
        [{"clause_id": "c1", "topic": "deposit"}],
        findings_by_topic={
            "deposit": {
                "quoted_text": clause.text,
                "risk": "medium",
                "risk_explanation": "The deposit is 6 months of rent, which is large.",
                "why_it_matters": "A large sum is tied up.",
                "rule_ids": ["R-DEP-1"],
                "confidence": "high",
                "suggested_question": "Can the deposit be reduced?",
            }
        },
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract)
    assert len(findings) == 1
    assert "6 months" in findings[0].risk_explanation


def test_invented_amount_rs_99999_is_dropped(monkeypatch, kb, extract_two_clauses):
    """An invented amount 'Rs. 99,999' appearing nowhere in contract or terms is dropped."""
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    invented_draft = {
        "quoted_text": extract_two_clauses.clauses[0].text,
        "risk": "high",
        "risk_explanation": "You could be charged Rs. 99,999 unfairly.",
        "why_it_matters": "Large loss.",
        "rule_ids": ["R-DEP-1"],
        "confidence": "high",
        "suggested_question": "Can this be capped?",
    }
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"deposit": invented_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    assert len(findings) == 0


def test_unknown_rule_id_still_dropped(monkeypatch, kb, extract_two_clauses):
    """A grounded quote citing a made-up rule_id must still be dropped."""
    classification = [
        {"clause_id": "c1", "topic": "deposit"},
        {"clause_id": "c2", "topic": "other"},
    ]
    bad_rule_draft = {
        "quoted_text": extract_two_clauses.clauses[0].text,
        "risk": "high",
        "risk_explanation": "Unfair deposit clause.",
        "why_it_matters": "Risk of deposit loss.",
        "rule_ids": ["MADE-UP-RULE-999"],
        "confidence": "high",
        "suggested_question": "Can this be changed?",
    }
    fake = _make_fake_ask_json(
        classification,
        findings_by_topic={"deposit": bad_rule_draft, "other": _OTHER_DRAFT_LOW},
    )
    monkeypatch.setattr(analyze.gemma, "ask_json", fake)

    findings = analyze.analyze_clauses(extract_two_clauses)
    assert len(findings) == 0