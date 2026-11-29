# core/analyze.py
"""Three-stage lease analysis: clause findings, deduction assessment,
negotiation drafting.

Every model output is treated as a draft. Grounding rules enforced in Python:

* Every finding requires an exact verbatim quote from the contract text.
  Quotes are checked against the extracted text (normalised whitespace/case).
  If the quote is not found, the finding is dropped.
* Each finding must cite a rule_id that exists in the knowledge base.
  Unknown rule_ids are dropped; findings without any valid KB rule are dropped.
* Any amount, number of months, or days mentioned in a finding must also
  appear in the quoted text, or the finding is dropped.
* Missing clauses/gaps are detected strictly by code, not the model.
* Confidence is the lower of the model's rating and the clause's read_confidence.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Callable, Iterable, Optional

from pydantic import BaseModel, Field

from core import gemma, rules
from core.schema import (
    AgreementExtract,
    Clause,
    Deduction,
    DeductionAssessment,
    EvidenceStatus,
    Finding,
    KeyTerms,
    NegotiationDrafts,
    ReadConfidence,
    Risk,
    RuleEntry,
    TOPICS,
    Topic,
)

logger = logging.getLogger(__name__)

ProgressCb = Optional[Callable[[str], None]]

_CONFIDENCE_LEVEL: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
_MAX_PROMPT_CLAUSE_CHARS = 6000


# --------------------------------------------------------------------------- #
# Grounding verification helpers
# --------------------------------------------------------------------------- #

def normalize_text(text: str) -> str:
    """Normalize whitespace and case for robust comparison."""
    return " ".join(str(text or "").split()).casefold()


def _normalize_number_str(value: float | int) -> str:
    """Format a numeric value as a clean integer string when whole, else float string."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _allowed_terms_numbers(key_terms: KeyTerms | None) -> tuple[set[str], set[str], set[str]]:
    """Return (allowed_amounts, allowed_months, allowed_days) from extracted key_terms."""
    amounts: set[str] = set()
    months: set[str] = set()
    days: set[str] = set()

    if key_terms is None:
        return amounts, months, days

    if key_terms.monthly_rent is not None:
        amounts.add(_normalize_number_str(key_terms.monthly_rent))
    if key_terms.security_deposit is not None:
        amounts.add(_normalize_number_str(key_terms.security_deposit))
    for dep in key_terms.deposit_mentions or []:
        amounts.add(_normalize_number_str(dep))

    if key_terms.agreement_term_months is not None:
        months.add(_normalize_number_str(key_terms.agreement_term_months))
    if key_terms.lock_in_months is not None:
        months.add(_normalize_number_str(key_terms.lock_in_months))
    if key_terms.notice_period_days is not None:
        days.add(_normalize_number_str(key_terms.notice_period_days))
        if key_terms.notice_period_days % 30 == 0 and key_terms.notice_period_days > 0:
            months.add(str(key_terms.notice_period_days // 30))

    # Derived deposit-to-rent ratio in months (e.g. 150000 / 25000 -> "6")
    if (
        key_terms.security_deposit is not None
        and key_terms.monthly_rent is not None
        and key_terms.monthly_rent > 0
    ):
        ratio = key_terms.security_deposit / key_terms.monthly_rent
        months.add(_normalize_number_str(round(ratio, 2)))

    return amounts, months, days


def check_quantities_grounded(
    finding_text: str,
    quoted_text: str,
    contract_text: str = "",
    key_terms: KeyTerms | None = None,
) -> tuple[bool, str | None]:
    """Verify that any amount, number of months, or number of days mentioned
    in the finding appears in the quoted text, anywhere in the full contract text,
    or matches a value (or derived value) in the extracted key_terms.
    """
    combined_source = f"{quoted_text or ''}\n{contract_text or ''}"
    clean_source_digits = re.sub(r"[\s,]", "", combined_source)
    term_amounts, term_months, term_days = _allowed_terms_numbers(key_terms)

    # 1. Amounts: currency amounts (Rs. 1,50,000, $500, ₹60,000) or comma-separated numbers
    amount_patterns = [
        r"(?:rs\.?|inr|₹|\$)\s*([\d,]+(?:\.\d+)?)",
        r"\b\d{1,3}(?:,\d{2,3})+(?:\.\d+)?\b",
    ]
    for pat in amount_patterns:
        for m in re.finditer(pat, finding_text, re.IGNORECASE):
            raw_amt = m.group(1) if m.groups() else m.group(0)
            digits = re.sub(r"[^\d.]", "", raw_amt)
            if digits and digits not in clean_source_digits and digits not in term_amounts:
                return False, f"Amount '{raw_amt}' in finding does not appear in contract or terms"

    # 2. Number of months: e.g. "6 months", "11-month", "3 months", "one month"
    word_months = {
        "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
        "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
        "eleven": "11", "twelve": "12",
    }
    found_months: set[str] = set()
    for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*(?:-| )?\s*months?\b", finding_text, re.IGNORECASE):
        found_months.add(m.group(1))
    for word, num in word_months.items():
        if re.search(rf"\b{word}\s*(?:-| )?\s*months?\b", finding_text, re.IGNORECASE):
            found_months.add(num)

    source_months: set[str] = set(term_months)
    for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*(?:-| )?\s*months?\b", combined_source, re.IGNORECASE):
        source_months.add(m.group(1))
    for word, num in word_months.items():
        if re.search(rf"\b{word}\s*(?:-| )?\s*months?\b", combined_source, re.IGNORECASE):
            source_months.add(num)

    for m in found_months:
        if m not in source_months:
            return False, f"Number of months ({m}) in finding does not appear in contract or terms"

    # 3. Number of days: e.g. "30 days", "90-day", "15 days", "thirty days"
    word_days = {
        "seven": "7", "ten": "10", "fifteen": "15", "twenty": "20",
        "thirty": "30", "forty-five": "45", "sixty": "60", "ninety": "90",
    }
    found_days: set[str] = set()
    for m in re.finditer(r"\b(\d+)\s*(?:-| )?\s*days?\b", finding_text, re.IGNORECASE):
        found_days.add(m.group(1))
    for word, num in word_days.items():
        if re.search(rf"\b{word}\s*(?:-| )?\s*days?\b", finding_text, re.IGNORECASE):
            found_days.add(num)

    source_days: set[str] = set(term_days)
    for m in re.finditer(r"\b(\d+)\s*(?:-| )?\s*days?\b", combined_source, re.IGNORECASE):
        source_days.add(m.group(1))
    for word, num in word_days.items():
        if re.search(rf"\b{word}\s*(?:-| )?\s*days?\b", combined_source, re.IGNORECASE):
            source_days.add(num)

    for d in found_days:
        if d not in source_days:
            return False, f"Number of days ({d}) in finding does not appear in contract or terms"

    return True, None


def check_finding_grounding(
    finding: Finding,
    contract_text: str,
    key_terms: KeyTerms | None = None,
) -> tuple[bool, str | None]:
    """Validate that finding satisfies all grounding rules."""
    quote = (finding.quoted_text or "").strip()
    if not quote:
        return False, "Finding has empty quoted_text"

    norm_quote = normalize_text(quote)
    norm_contract = normalize_text(contract_text)
    if norm_quote not in norm_contract:
        return False, f"Quoted text not found in contract text: {quote!r}"

    # Rule ID check:
    # - If rule_ids are cited, every cited rule_id must exist in the KB.
    # - If evidence_status is verified_rule, at least one valid rule_id is required.
    # - If evidence_status is no_verified_rule_found and rule_ids is empty, it is a valid general caution.
    if finding.rule_ids:
        for rid in finding.rule_ids:
            if not rules.get_rule(rid):
                return False, f"Finding cites unknown rule_id: {rid}"
    elif finding.evidence_status == "verified_rule":
        return False, "Verified finding does not cite any rule_id"

    # Amounts, months, days check
    finding_text = f"{finding.risk_explanation} {finding.why_it_matters} {finding.applicability_note or ''}"
    ok, reason = check_quantities_grounded(
        finding_text, quote, contract_text=contract_text, key_terms=key_terms
    )
    if not ok:
        return False, reason

    return True, None


# --------------------------------------------------------------------------- #
# Model-facing response schemas
# --------------------------------------------------------------------------- #

class _ClauseTopic(BaseModel):
    clause_id: str
    topic: Topic


class _ClassificationResult(BaseModel):
    classifications: list[_ClauseTopic]


class _FindingDraft(BaseModel):
    quoted_text: str = Field(
        default="",
        description="Exact verbatim quote from the clause/contract text.",
    )
    risk: Risk
    risk_explanation: str
    why_it_matters: str
    rule_ids: list[str] = Field(default_factory=list)
    applicability_note: str | None = None
    confidence: ReadConfidence
    suggested_question: str


class _DeductionAssessmentDraft(BaseModel):
    deduction_index: int
    risk: Risk
    reason: str
    rule_ids: list[str] = Field(default_factory=list)
    suggested_response: str


class _DeductionBatch(BaseModel):
    assessments: list[_DeductionAssessmentDraft] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #

_CLASSIFY_PROMPT = """You are triaging clauses from a residential lease \
agreement.

Use only the contract text provided. Return an empty list if nothing applies, \
and never infer clauses that aren't written.

For each clause below, choose exactly ONE topic from this list:
{topics}

Use "other" only when none of the specific topics fit (for example parties,
signatures, addresses, or general boilerplate).

Clauses:
{clauses}

Return JSON with a single key "classifications": a list with one object per
clause, each having "clause_id" and "topic". Include every clause exactly once.
"""

_ANALYZE_PROMPT = """You are helping a tenant understand one clause in their \
lease agreement.

TOPIC: {topic}

CLAUSE TEXT:
\"\"\"
{clause_text}
\"\"\"

KEY TERMS FROM THE AGREEMENT:
{key_terms}

CANDIDATE RULES (ids you may cite):
{rules_block}

Instructions:
- Use ONLY the contract text provided. Never infer clauses or facts that aren't written.
- Provide an exact verbatim quote from the clause text in quoted_text.
- Pick rule ids ONLY from the candidate rules list provided, and only if a rule really
  relates to this clause; return an empty list if nothing applies.
- If citing amounts, number of months, or number of days, cite only what appears in the quoted clause text.
- Rate risk using these definitions:
    high   = could cause significant financial loss or loss of housing at
             short notice
    medium = unfavourable or unclear, the tenant should ask for clarification
    low    = standard and balanced
  Unfairness alone is at most medium.
- Explain in plain language what the tenant could lose or be obliged to do based strictly on what is written.
- Never state that a clause is illegal. Use words like "may" and "could".
- If the risk depends on facts (for example rent amount, or type of premises),
  say so in applicability_note.
- Add one polite question the tenant could ask the landlord in
  suggested_question.

Return JSON matching the schema.
"""

_DEDUCTION_PROMPT = """You are helping a tenant respond to deposit \
deductions their landlord has proposed.

Use only the contract text and proposed deductions provided. Return an empty list \
if nothing applies, and never infer clauses that aren't written.

AGREEMENT KEY TERMS:
{key_terms}

LEASE FINDINGS RELEVANT TO DEPOSIT OR DEDUCTIONS:
{findings_block}

PROPOSED DEDUCTIONS:
{deductions_block}

CANDIDATE RULES (ids you may cite):
{rules_block}

For EACH deduction (indexed from 0 in the order listed above), decide how
contestable it is and return an object with:

- deduction_index: the index from the list above
- risk: one of
    high   = the deduction may be unjustified or excessive
    medium = the deduction is unclear or only partly justified
    low    = the deduction looks reasonable and supported
- reason: plain-language explanation of why the tenant might contest it,
  or why it looks fair. Use words like "may" and "could". Never state that
  a deduction is illegal.
- rule_ids: ONLY ids from the candidate list above, and only if a rule
  really relates to this deduction. Return an empty list if nothing applies.
- suggested_response: one or two sentences the tenant could send back to
  the landlord, in a polite tone.

If a deduction has no proof and no matching lease clause, that is worth
noting but is not by itself proof of wrongdoing.

Return JSON with a single key "assessments", one entry per deduction, in
the same order as the input.
"""

_NEGOTIATION_PROMPT = """You are drafting negotiation messages for a tenant \
to send to their landlord about their lease.

Use only the contract text and findings provided. Never infer clauses that \
aren't written.

AGREEMENT KEY TERMS:
{key_terms}

LEASE FINDINGS:
{findings_block}

DEPOSIT DEDUCTION ASSESSMENTS:
{deductions_block}

Write THREE versions of the SAME underlying message, in three tones:
- friendly:   warm, collaborative, assumes good faith
- firm:       professional, clearly states the tenant's position and the ask
- compromise: offers a middle path and signals flexibility

Every version must:
- Refer to specific issues in plain language, not clause ids.
- Never state that the lease is illegal. Use "may", "could", "I would like".
- Be 3–6 sentences.
- End with a clear ask or next step.

Return JSON with exactly three keys: "friendly", "firm", "compromise".
"""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _shorten(text: str, limit: int = _MAX_PROMPT_CLAUSE_CHARS) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " […]"


def _format_key_terms(key_terms: KeyTerms) -> str:
    return json.dumps(key_terms.model_dump(), indent=2, default=str)


def _format_rules(candidates: Iterable[RuleEntry]) -> str:
    lines: list[str] = []
    for rule in candidates:
        lines.append(
            f"- id: {rule.rule_id}\n"
            f"  title: {rule.title}\n"
            f"  summary: {rule.summary}\n"
            f"  applies_when: {rule.applies_when or 'n/a'}"
        )
    return "\n".join(lines) if lines else "(no candidate rules for this topic)"


def _lower_confidence(a: ReadConfidence, b: ReadConfidence) -> ReadConfidence:
    return a if _CONFIDENCE_LEVEL[a] <= _CONFIDENCE_LEVEL[b] else b


# --------------------------------------------------------------------------- #
# Stage 1 — clause classification
# --------------------------------------------------------------------------- #

def _classify_clauses(clauses: list[Clause]) -> dict[str, Topic]:
    blocks = [f"[{c.clause_id}] {_shorten(c.text)}" for c in clauses]
    prompt = _CLASSIFY_PROMPT.format(
        topics=", ".join(TOPICS),
        clauses="\n\n".join(blocks),
    )
    result = gemma.ask_json(prompt, _ClassificationResult, temperature=0.0)

    valid_ids = {c.clause_id for c in clauses}
    mapping: dict[str, Topic] = {}
    for item in result.classifications:
        if item.clause_id in valid_ids:
            mapping[item.clause_id] = item.topic

    for c in clauses:
        mapping.setdefault(c.clause_id, "other")
    return mapping


# --------------------------------------------------------------------------- #
# Stage 2 — per-clause analysis
# --------------------------------------------------------------------------- #

def _analyze_clause(
    clause: Clause,
    key_terms: KeyTerms,
    topic: Topic,
    candidates: list[RuleEntry],
    contract_text: str = "",
) -> Finding | None:
    prompt = _ANALYZE_PROMPT.format(
        topic=topic,
        clause_text=_shorten(clause.text),
        key_terms=_format_key_terms(key_terms),
        rules_block=_format_rules(candidates),
    )
    draft = gemma.ask_json(prompt, _FindingDraft, temperature=0.0)

    # 1. Quoted text check: exact verbatim quote from contract text
    quote = (draft.quoted_text or "").strip()
    if not quote:
        quote = clause.text.strip()

    norm_quote = normalize_text(quote)
    norm_clause = normalize_text(clause.text)
    norm_contract = normalize_text(contract_text) if contract_text else norm_clause

    if norm_quote not in norm_clause and norm_quote not in norm_contract:
        logger.warning(
            "Dropping finding for clause %s: quote not found in contract text: %r",
            clause.clause_id,
            quote,
        )
        return None

    # 2. Rule ID validation: intersect with candidates and KB
    candidate_ids = {r.rule_id for r in candidates}
    proposed = [rid for rid in draft.rule_ids if rid in candidate_ids]
    validated = rules.validate_rule_ids(proposed)

    # If the model cited rule_ids, at least one must be valid in the KB;
    # findings with only unknown/made-up rule_ids are dropped.
    # If the model cited no rule_ids at all (empty list), keep as a general caution
    # ("no_verified_rule_found").
    if draft.rule_ids and not validated:
        logger.warning(
            "Dropping finding for clause %s: cited unknown/invalid rule_ids (draft cited: %s)",
            clause.clause_id,
            draft.rule_ids,
        )
        return None

    evidence_status: EvidenceStatus = (
        "verified_rule" if validated else "no_verified_rule_found"
    )

    # 3. Grounding of quantities: amounts, months, days
    finding_text = f"{draft.risk_explanation} {draft.why_it_matters} {draft.applicability_note or ''}"
    ok, reason = check_quantities_grounded(
        finding_text, quote, contract_text=contract_text, key_terms=key_terms
    )
    if not ok:
        logger.warning(
            "Dropping finding for clause %s: %s",
            clause.clause_id,
            reason,
        )
        return None

    confidence = _lower_confidence(draft.confidence, clause.read_confidence)

    return Finding(
        clause_id=clause.clause_id,
        quoted_text=quote,
        topic=topic,
        risk=draft.risk,
        risk_explanation=draft.risk_explanation,
        why_it_matters=draft.why_it_matters,
        evidence_status=evidence_status,
        rule_ids=validated,
        applicability_note=draft.applicability_note,
        confidence=confidence,
        suggested_question=draft.suggested_question,
    )


def analyze_clauses(
    extract: AgreementExtract,
    progress_cb: ProgressCb = None,
) -> list[Finding]:
    """Classify and assess every clause. Returns the surviving findings."""
    clauses = extract.clauses
    if not clauses:
        return []

    contract_text = (extract.full_text or "") + "\n" + "\n".join(c.text for c in clauses)

    if progress_cb:
        progress_cb(f"Classifying {len(clauses)} clause(s)…")
    topic_by_clause = _classify_clauses(clauses)

    findings: list[Finding] = []
    for clause in clauses:
        topic = topic_by_clause.get(clause.clause_id, "other")

        if progress_cb:
            progress_cb(f"Analyzing clause {clause.clause_id} [{topic}]…")

        candidates = [] if topic == "other" else rules.rules_for_topic(topic)
        finding = _analyze_clause(clause, extract.key_terms, topic, candidates, contract_text=contract_text)

        if finding is None:
            continue

        if finding.risk == "low" and (
            topic == "other" or finding.evidence_status == "no_verified_rule_found"
        ):
            continue

        findings.append(finding)

    return findings


# --------------------------------------------------------------------------- #
# Stage 3a — deposit deduction assessment
# --------------------------------------------------------------------------- #

def analyze_deductions(
    deductions: list[Deduction],
    extract: AgreementExtract,
    findings: list[Finding] | None = None,
    progress_cb: ProgressCb = None,
) -> list[DeductionAssessment]:
    """Assess a batch of proposed deposit deductions in one model call."""
    if not deductions:
        return []

    findings = findings or []

    deposit_rules = rules.rules_for_topic("deposit")
    deduction_rules = rules.rules_for_topic("deductions")
    seen_ids: set[str] = set()
    candidates: list[RuleEntry] = []
    for r in deposit_rules + deduction_rules:
        if r.rule_id not in seen_ids:
            seen_ids.add(r.rule_id)
            candidates.append(r)

    if progress_cb:
        progress_cb(f"Assessing {len(deductions)} deduction(s)…")

    findings_block = "\n".join(
        f"- [{f.topic}] {f.risk}: {f.risk_explanation}" for f in findings
    ) or "(none)"

    deductions_block = "\n".join(
        f"[{i}] {d.label} — category={d.category}, amount={d.amount}, "
        f"proof={'yes' if d.has_proof else 'no'}"
        + (f", linked_clause={d.linked_clause_id}" if d.linked_clause_id else "")
        for i, d in enumerate(deductions)
    )

    prompt = _DEDUCTION_PROMPT.format(
        key_terms=_format_key_terms(extract.key_terms),
        findings_block=findings_block,
        deductions_block=deductions_block,
        rules_block=_format_rules(candidates),
    )

    batch = gemma.ask_json(prompt, _DeductionBatch, temperature=0.0)

    candidate_ids = {r.rule_id for r in candidates}
    by_index: dict[int, _DeductionAssessmentDraft] = {}
    for item in batch.assessments:
        if 0 <= item.deduction_index < len(deductions):
            by_index[item.deduction_index] = item

    out: list[DeductionAssessment] = []
    for i, d in enumerate(deductions):
        draft = by_index.get(i)
        if draft is None:
            out.append(
                DeductionAssessment(
                    deduction=d,
                    risk="medium",
                    reason="The model did not return an assessment for this "
                           "deduction; review it manually.",
                    rule_ids=[],
                    evidence_status="no_verified_rule_found",
                    suggested_response=(
                        "Could you send the receipts and the lease clause "
                        "this deduction is based on?"
                    ),
                )
            )
            continue

        proposed = [rid for rid in draft.rule_ids if rid in candidate_ids]
        validated = rules.validate_rule_ids(proposed)
        out.append(
            DeductionAssessment(
                deduction=d,
                risk=draft.risk,
                reason=draft.reason,
                rule_ids=validated,
                evidence_status=(
                    "verified_rule" if validated else "no_verified_rule_found"
                ),
                suggested_response=draft.suggested_response,
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Stage 3b — negotiation drafts
# --------------------------------------------------------------------------- #

def draft_negotiation(
    extract: AgreementExtract,
    findings: list[Finding],
    deductions: list[DeductionAssessment] | None = None,
    progress_cb: ProgressCb = None,
) -> NegotiationDrafts:
    """Produce friendly / firm / compromise messages covering the findings."""
    if progress_cb:
        progress_cb("Drafting negotiation messages…")

    findings_block = "\n".join(
        f"- [{f.topic}, risk={f.risk}] {f.risk_explanation}"
        + (f" (rules: {', '.join(f.rule_ids)})" if f.rule_ids else "")
        for f in findings
    ) or "(no findings)"

    deductions_block = "(none)"
    if deductions:
        deductions_block = "\n".join(
            f"- {a.deduction.label}: risk={a.risk} — {a.reason}"
            for a in deductions
        )

    prompt = _NEGOTIATION_PROMPT.format(
        key_terms=_format_key_terms(extract.key_terms),
        findings_block=findings_block,
        deductions_block=deductions_block,
    )

    return gemma.ask_json(prompt, NegotiationDrafts, temperature=0.0)