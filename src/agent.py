"""The agent loop: reason -> plan -> act -> observe -> critique -> respond.

The orchestration, guardrails, self-critique loop, and tracing here are complete.
The two model-dependent steps (``_extract_record`` and ``_classify_and_recommend``)
call into the PydanticAI v2 agent built in ``src/llm/client.py``. Everything around
those calls (input validation, the lookup tool, the output-guard re-prompt loop,
escalation, and the JSONL trace) is framework-agnostic.

Run:
    python -m src.agent --denial tests/fixtures/co197_auth.txt
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Tuple

from config.settings import Settings, get_settings
from src.domain.codes import load_code_table
from src.domain.models import (
    AgentResult,
    AppealRecommendation,
    DenialClassification,
    DenialRecord,
)
from src.guardrails.input_validation import validate_input
from src.guardrails.output_validation import validate_classification
from src.observability.tracing import Tracer


class GuardrailRejection(Exception):
    """Raised when input fails the input guardrail."""


def _extract_record(agent, text: str, tracer: Tracer) -> DenialRecord:
    """REASON step: extract structured fields from the raw denial document."""
    with tracer.step("reason", note="extract DenialRecord from document") as ev:
        record: DenialRecord = agent.extract_record(text)
        ev["result"] = record.model_dump()
        ev["tokens"] = getattr(agent, "last_usage_tokens", None)
    return record


def _classify_and_recommend(
    agent, record: DenialRecord, feedback: Optional[str], tracer: Tracer
) -> Tuple[DenialClassification, AppealRecommendation]:
    """PLAN + ACT + OBSERVE: the agent calls the lookup tool and produces output.

    ``feedback`` is non-empty on a re-prompt after a failed output guardrail. The
    grounding tool calls the agent made are recorded into the trace as evidence
    that classification was grounded in the canonical table rather than recalled.
    """
    with tracer.step("plan", note="classify denial + recommend action", reprompt=bool(feedback)) as ev:
        classification, recommendation = agent.classify_and_recommend(record, feedback=feedback)
        ev["classification"] = classification.model_dump()
        ev["recommendation"] = recommendation.model_dump()
        ev["tool_calls"] = getattr(agent, "last_tool_calls", [])
        ev["tokens"] = getattr(agent, "last_usage_tokens", None)
    return classification, recommendation


def run_agent(
    denial_text: str,
    settings: Optional[Settings] = None,
    tracer: Optional[Tracer] = None,
    agent=None,
) -> AgentResult:
    settings = settings or get_settings()
    tracer = tracer or Tracer(trace_dir=settings.trace_dir)
    code_table = load_code_table(settings.code_table_path)

    # --- INPUT GUARDRAIL ---
    with tracer.step("guardrail", stage="input") as ev:
        iv = validate_input(denial_text, settings.max_input_tokens)
        ev["ok"] = iv.ok
        ev["estimated_tokens"] = iv.estimated_tokens
        if not iv.ok:
            ev["reason"] = iv.reason
    if not iv.ok:
        raise GuardrailRejection(iv.reason or "input_rejected")

    # Build the model-backed agent lazily so pure-logic imports never require it.
    if agent is None:
        from src.llm.client import build_agent
        agent = build_agent(settings)

    # --- REASON: extract ---
    record = _extract_record(agent, iv.text, tracer)

    # --- PLAN/ACT/OBSERVE + CRITIQUE/REVISE loop ---
    classification: Optional[DenialClassification] = None
    recommendation: Optional[AppealRecommendation] = None
    feedback: Optional[str] = None

    for attempt in range(settings.max_critique_loops + 1):
        classification, recommendation = _classify_and_recommend(agent, record, feedback, tracer)

        with tracer.step("guardrail", stage="output", attempt=attempt) as ev:
            vr = validate_classification(classification, recommendation, code_table)
            ev["ok"] = vr.ok
            ev["failures"] = vr.failures
            ev["warnings"] = vr.warnings

        if vr.ok:
            break

        feedback = vr.feedback
        with tracer.step("critique", attempt=attempt) as ev:
            ev["action"] = "revise" if attempt < settings.max_critique_loops else "give_up_and_escalate"
            ev["feedback"] = feedback
    else:
        # Exhausted revise attempts: force escalation rather than ship a bad answer.
        recommendation = recommendation.model_copy(  # type: ignore[union-attr]
            update={"escalate": True, "should_appeal": False,
                    "escalation_reason": "Output failed validation after max revise attempts."}
        )

    assert classification is not None and recommendation is not None

    # --- RESPOND ---
    with tracer.step("final") as ev:
        result = AgentResult(
            run_id=tracer.run_id,
            record=record,
            classification=classification,
            recommendation=recommendation,
            trace_path=str(tracer.path),
        )
        ev["result"] = result.model_dump()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="RCM denials-triage agent")
    parser.add_argument("--denial", required=True, help="Path to a denial/EOB text file")
    parser.add_argument("--echo-trace", action="store_true", help="Print each trace step live")
    args = parser.parse_args()

    settings = get_settings()
    tracer = Tracer(trace_dir=settings.trace_dir, echo=args.echo_trace)
    text = open(args.denial, encoding="utf-8").read()

    try:
        result = run_agent(text, settings=settings, tracer=tracer)
    except GuardrailRejection as exc:
        print(f"\nInput rejected by guardrail: {exc}")
        print(tracer.summary())
        return 2
    except NotImplementedError as exc:
        print(f"\n[seam not wired] {exc}")
        return 3

    print("\n=== RESULT ===")
    print(result.model_dump_json(indent=2))
    print("\n=== TRACE ===")
    print(tracer.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
