"""Output guardrails: semantic validation of the agent's structured output.

Pydantic already guarantees the output is *shaped* correctly. This module checks
whether it is *true to the ground-truth code table* — the part the LLM can get
confidently wrong.

The headline check is ``carc_code in code_table``: if the agent cites a code that
does not exist, it hallucinated, and we refuse the output rather than pass a
fabricated denial reason downstream. Failures are turned into a feedback string
that the agent loop re-injects (the "fail -> revise" edge in the architecture
diagram), giving the model a chance to self-correct against the real constraint.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from src.domain.codes import category_for, lookup
from src.domain.models import AppealRecommendation, DenialClassification

# Categories where recommending a formal appeal is usually the wrong move
# (the correct action is void / resubmit / contractual write-off). Used for a
# soft consistency warning, not a hard rejection — the agent may have a reason.
NON_APPEAL_CATEGORIES = {"duplicate", "contractual"}

# Categories where an appeal is only credible with supporting evidence attached.
EVIDENCE_REQUIRED_CATEGORIES = {"timely_filing", "medical_necessity", "authorization"}


@dataclass
class ValidationResult:
    ok: bool
    should_reprompt: bool
    failures: List[str] = field(default_factory=list)   # hard problems -> reprompt
    warnings: List[str] = field(default_factory=list)   # soft problems -> log/escalate

    @property
    def feedback(self) -> str:
        """Feedback string to re-inject into the agent on a failed validation."""
        if not self.failures:
            return ""
        bullets = "\n".join(f"- {f}" for f in self.failures)
        return (
            "Your previous output failed validation against the canonical code "
            f"table. Fix the following and respond again:\n{bullets}\n"
            "Do not invent codes or meanings. If you cannot ground the code, set "
            "category='unknown', confidence='low', and escalate=true."
        )


def validate_classification(
    classification: DenialClassification,
    recommendation: AppealRecommendation,
    code_table: dict,
) -> ValidationResult:
    failures: List[str] = []
    warnings: List[str] = []

    meaning = lookup(classification.carc_code, code_table)

    # 1) HARD: the cited CARC code must exist in the canonical set.
    if meaning is None:
        # The only acceptable way to reference an unknown code is to admit it.
        if not (classification.category == "unknown" and classification.confidence == "low"):
            failures.append(
                f"CARC code '{classification.carc_code}' is not in the canonical "
                f"code table. A code that cannot be grounded must be reported as "
                f"category='unknown', confidence='low'."
            )
        if not recommendation.escalate:
            failures.append(
                "An ungrounded/unknown code must set recommendation.escalate=true "
                "(route to a human specialist)."
            )
    else:
        # 2) HARD: declared category must match the canonical category for the code.
        canonical = category_for(classification.carc_code, code_table)
        if classification.category not in (canonical, "unknown"):
            failures.append(
                f"You classified code {classification.carc_code} as "
                f"'{classification.category}', but its canonical category is "
                f"'{canonical}'."
            )
        # 3) SOFT: code_meaning, if present, should match the canonical description.
        canon_desc = meaning.get("description", "")
        if classification.code_meaning and canon_desc:
            if classification.code_meaning.strip()[:25].lower() not in canon_desc.lower() \
               and canon_desc[:25].lower() not in classification.code_meaning.lower():
                warnings.append(
                    "code_meaning does not appear to match the canonical description; "
                    "verify the agent copied it from the lookup tool rather than paraphrasing."
                )

    # 4) SOFT: appeal recommended for a category that is normally non-appealable.
    if recommendation.should_appeal and classification.category in NON_APPEAL_CATEGORIES:
        warnings.append(
            f"Appeal recommended for category '{classification.category}', which is "
            f"typically resolved without an appeal. Confirm this is intentional."
        )

    # 5) SOFT: appeal asserted without any supporting evidence listed.
    if (
        recommendation.should_appeal
        and classification.category in EVIDENCE_REQUIRED_CATEGORIES
        and not recommendation.required_evidence
    ):
        warnings.append(
            f"Appeal recommended for '{classification.category}' but no required_evidence "
            f"was listed; appeals in this category need supporting documentation."
        )

    # 6) SOFT: high confidence while also escalating is contradictory.
    if classification.confidence == "high" and recommendation.escalate:
        warnings.append("confidence='high' but escalate=true — these usually conflict.")

    ok = len(failures) == 0
    return ValidationResult(ok=ok, should_reprompt=not ok, failures=failures, warnings=warnings)
