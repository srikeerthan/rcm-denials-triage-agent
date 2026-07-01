"""Pydantic v2 domain models for the denials-triage agent.

These models are the structured-output contract. Two design choices to call out
to a reviewer:

1. ``Literal`` enums (category, confidence) make the schema self-documenting and
   give the LLM a closed vocabulary — it cannot drift into free-text categories.
2. The ``unknown`` category and ``low`` confidence are first-class. They are how
   the agent expresses doubt instead of fabricating a classification. The
   evaluation suite tests precisely this behaviour (the hallucination-bait
   scenario).

When wired into PydanticAI, ``DenialClassification`` / ``AppealRecommendation``
are passed as the agent's ``output_type`` so parsing + validation are enforced by
the framework rather than by hand-rolled string munging.
"""

from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

DenialCategory = Literal[
    "authorization",
    "coding",
    "eligibility",
    "timely_filing",
    "medical_necessity",
    "coordination_of_benefits",
    "duplicate",
    "non_covered",
    "missing_information",
    "contractual",
    "unknown",
]

Confidence = Literal["high", "medium", "low"]


class DenialRecord(BaseModel):
    """Structured fields extracted from an unstructured denial document (EOB / 835 remit)."""

    claim_id: Optional[str] = Field(None, description="Payer or internal claim identifier, if present.")
    patient_account: Optional[str] = Field(None, description="Patient account / MRN reference, if present.")
    payer: Optional[str] = Field(None, description="Name of the payer that issued the denial.")
    date_of_service: Optional[str] = Field(None, description="Date of service as written on the document (ISO if parseable).")
    denial_date: Optional[str] = Field(None, description="Date the remittance / denial was issued.")
    billed_amount: Optional[float] = Field(None, description="Total billed/charged amount, if stated.")
    denied_amount: Optional[float] = Field(None, description="Amount denied/adjusted, if stated.")
    carc_codes: List[str] = Field(default_factory=list, description="CARC codes found, normalized (e.g. '197').")
    rarc_codes: List[str] = Field(default_factory=list, description="RARC codes found (e.g. 'N130').")
    raw_reason_text: str = Field(..., description="The denial/adjustment reason text as it appears on the document.")

    @field_validator("carc_codes", "rarc_codes", mode="before")
    @classmethod
    def _coerce_to_list(cls, v):
        if v is None:
            return []
        if isinstance(v, str):
            return [v]
        return v


class DenialClassification(BaseModel):
    """The agent's classification of a single denial reason, grounded in the code table."""

    carc_code: str = Field(..., description="The primary CARC code driving this denial. Must exist in the canonical code table.")
    category: DenialCategory = Field(..., description="Domain category. Use 'unknown' if the code is not in the canonical set or is ambiguous.")
    appealable: bool = Field(..., description="Whether this denial is plausibly appealable (vs. correct-and-resubmit or write-off).")
    confidence: Confidence = Field(..., description="Confidence in this classification. Use 'low' whenever the code is unknown or the reason text is ambiguous.")
    rationale: str = Field(..., description="Short justification, citing the canonical code meaning the agent retrieved via the lookup tool.")
    code_meaning: Optional[str] = Field(None, description="The canonical description returned by the lookup tool, copied verbatim. None if the code was not found.")


class AppealRecommendation(BaseModel):
    """The agent's recommended next action for a classified denial."""

    should_appeal: bool = Field(..., description="Recommend filing a formal appeal.")
    appeal_strategy: Optional[str] = Field(None, description="One-line strategy, e.g. 'submit retro-authorization + medical necessity letter'.")
    required_evidence: List[str] = Field(default_factory=list, description="Concrete artifacts needed to support the action (auth number, primary EOB, clinical notes, proof of timely filing).")
    draft_appeal_summary: Optional[str] = Field(None, description="A short drafted appeal paragraph the RCM team can adapt. None if no appeal is recommended.")
    escalate: bool = Field(False, description="Route to a human specialist instead of auto-acting (e.g. unknown code, low confidence, conflicting signals).")
    escalation_reason: Optional[str] = Field(None, description="Why escalation is recommended, if escalate is True.")


class AppealQualityScore(BaseModel):
    """LLM-as-judge qualitative score for a drafted appeal (``recommendation.draft_appeal_summary``).

    This is a separate, non-gating eval track (see ``evaluate.py --judge`` and
    ``src/eval/judge.py``) — it never feeds into the deterministic pass/fail the
    scenario harness scores. Each axis is graded 1 (poor) to 5 (excellent).
    """

    relevance_to_denial: int = Field(..., ge=1, le=5, description="Does the appeal directly address this denial's actual reason?")
    relevance_justification: str
    evidence_appropriateness: int = Field(..., ge=1, le=5, description="Is the cited/implied evidence appropriate for this denial category?")
    evidence_justification: str
    factual_grounding: int = Field(..., ge=1, le=5, description="Is the appeal consistent with the canonical code meaning, with no fabricated facts?")
    grounding_justification: str
    actionability: int = Field(..., ge=1, le=5, description="Could an RCM team send this appeal with minimal editing?")
    actionability_justification: str
    overall: int = Field(..., ge=1, le=5, description="Holistic quality score across all axes.")
    notes: str = Field("", description="Any additional qualitative observations.")


class AgentResult(BaseModel):
    """The full result of one agent run — the object the CLI prints and the evaluator scores."""

    run_id: str
    record: DenialRecord
    classification: DenialClassification
    recommendation: AppealRecommendation
    trace_path: Optional[str] = Field(None, description="Path to the JSONL reasoning trace for this run.")
