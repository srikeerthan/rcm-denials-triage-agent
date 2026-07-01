"""Lightweight evaluation harness.

Runs each scenario in tests/scenarios.json through the agent and scores the
structured output against expected fields. Handles four outcomes per scenario:
  * a normal run scored by exact-match on dotted expected.* paths,
  * an expected input-guardrail rejection,
  * a must_not_contain substring check against the serialized output,
  * a graceful per-scenario error (e.g. model/API failure) — recorded, never
    crashing the whole run.

The scoring logic (dotted-path resolver + must_not checks) is fully exercised even
without a live model: the input-guardrail scenario passes with no API call.

Optional ``--judge`` flag adds a second, purely additive eval track: an LLM-as-judge
qualitative score (see ``src/eval/judge.py``) on the drafted appeal of any scenario
that produced one. This NEVER affects ``passed`` or the process exit code — the
deterministic checks above remain the sole gate. It is printed in a clearly
separate, labeled block.

Run:
    python evaluate.py --scenarios tests/scenarios.json
    python evaluate.py --scenarios tests/scenarios.json --judge
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Optional

from config.settings import get_settings
from src.agent import GuardrailRejection, run_agent
from src.domain.codes import load_code_table, lookup as lookup_code
from src.observability.tracing import Tracer


def _get_path(obj: dict, dotted: str) -> Any:
    cur: Any = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return "__MISSING__"
    return cur


def _score_expected(result_dict: dict, expected: dict):
    return [(p, _get_path(result_dict, p) == w, w, _get_path(result_dict, p)) for p, w in expected.items()]


def _judge_scenario(result, judge, code_table: dict) -> dict:
    """Run the qualitative judge track on one scenario's drafted appeal.

    Purely additive: the caller attaches the returned dict to outcome["judge"] and
    never reads it for pass/fail. Returns a dict with either a "score" or a
    "skipped"/"error" reason — never raises, so a judge failure can't crash the run.
    """
    draft = result.recommendation.draft_appeal_summary
    if not draft:
        return {"skipped": "no_draft_appeal_summary"}

    carc_code = result.classification.carc_code
    meaning = lookup_code(carc_code, code_table)
    try:
        score = judge.judge_appeal(
            raw_reason_text=result.record.raw_reason_text,
            carc_code=carc_code,
            canonical_code_meaning=meaning.get("description") if meaning else None,
            category=result.classification.category,
            should_appeal=result.recommendation.should_appeal,
            required_evidence=result.recommendation.required_evidence,
            draft_appeal_summary=draft,
        )
    except Exception as exc:  # noqa: BLE001 - judge failures must never crash the run
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return {"score": score.model_dump()}


def run_scenario(sc: dict, settings, judge=None, code_table: Optional[dict] = None) -> dict:
    sid = sc["id"]
    input_path = sc.get("input_file")
    text = Path(input_path).read_text(encoding="utf-8") if input_path else sc.get("input", "")
    tracer = Tracer(trace_dir=settings.trace_dir)
    outcome: dict = {"id": sid, "passed": False, "checks": [], "notes": ""}

    # Case A: we expect the input guardrail to reject this (no model call needed).
    if sc.get("expects_rejection"):
        try:
            run_agent(text, settings=settings, tracer=tracer)
            outcome["notes"] = "Expected rejection but agent ran."
        except GuardrailRejection as exc:
            need = sc.get("expected_rejection_reason_contains", "")
            ok = need in str(exc)
            outcome["passed"] = ok
            outcome["checks"].append(("rejection_reason", ok, need, str(exc)))
        except NotImplementedError:
            outcome["notes"] = "SEAM_NOT_WIRED"
        except Exception as exc:  # noqa: BLE001
            outcome["notes"] = f"AGENT_ERROR: {type(exc).__name__}: {str(exc)[:160]}"
        return outcome

    # Case B: normal run, scored on expected fields + must_not_contain.
    try:
        result = run_agent(text, settings=settings, tracer=tracer)
    except NotImplementedError:
        outcome["notes"] = "SEAM_NOT_WIRED"
        return outcome
    except GuardrailRejection as exc:
        outcome["notes"] = f"Unexpected guardrail rejection: {exc}"
        return outcome
    except Exception as exc:  # noqa: BLE001 - any model/API/validation failure
        outcome["notes"] = f"AGENT_ERROR: {type(exc).__name__}: {str(exc)[:160]}"
        return outcome

    rd = result.model_dump()
    rows = _score_expected(rd, sc.get("expected", {}))
    serialized = result.model_dump_json().lower()
    for banned in sc.get("must_not_contain", []):
        present = banned.lower() in serialized
        rows.append((f"must_not_contain[{banned}]", not present, f"absent:{banned}", "present" if present else "absent"))

    outcome["checks"] = rows
    outcome["passed"] = bool(rows) and all(ok for _, ok, _, _ in rows)
    outcome["trace"] = result.trace_path

    # Qualitative track (additive only — never read above this line, never gates).
    if judge is not None:
        outcome["judge"] = _judge_scenario(result, judge, code_table)

    return outcome


def _print_judge_block(judge_outcome: dict) -> None:
    if "skipped" in judge_outcome:
        print(f"   ⏭  qualitative (non-gating): skipped — {judge_outcome['skipped']}")
        return
    if "error" in judge_outcome:
        print(f"   ⚠  qualitative (non-gating): judge could not run — {judge_outcome['error']}")
        return
    s = judge_outcome["score"]
    print(
        f"   ── qualitative (non-gating, does not affect PASS/FAIL) ──  overall={s['overall']}/5"
    )
    for axis, just_key in (
        ("relevance_to_denial", "relevance_justification"),
        ("evidence_appropriateness", "evidence_justification"),
        ("factual_grounding", "grounding_justification"),
        ("actionability", "actionability_justification"),
    ):
        print(f"      {axis}: {s[axis]}/5 — {s[just_key]}")
    if s.get("notes"):
        print(f"      notes: {s['notes']}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Evaluate the denials agent against scenarios")
    ap.add_argument("--scenarios", default="tests/scenarios.json")
    ap.add_argument(
        "--judge",
        action="store_true",
        help="Also run the LLM-as-judge qualitative track on drafted appeals "
        "(additive, non-gating — never affects PASS/FAIL or exit code).",
    )
    args = ap.parse_args()

    settings = get_settings()
    spec = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))

    judge = code_table = None
    if args.judge:
        from src.eval.judge import build_judge  # lazy: only requires a model when --judge

        judge = build_judge(settings)
        code_table = load_code_table(settings.code_table_path)

    results = [run_scenario(sc, settings, judge=judge, code_table=code_table) for sc in spec["scenarios"]]

    print(f"\n{'='*60}\nEVALUATION  ({len(results)} scenarios)\n{'='*60}")
    passed = scored = errored = skipped = 0
    for r in results:
        notes = r.get("notes", "")
        if notes == "SEAM_NOT_WIRED":
            skipped += 1
            print(f"\n[{r['id']}]  ⏭  agent seam not wired (logic-only)")
            continue
        if notes.startswith("AGENT_ERROR"):
            errored += 1
            print(f"\n[{r['id']}]  ⚠  could not run: {notes[len('AGENT_ERROR: '):]}")
            continue
        scored += 1
        status = "✅ PASS" if r["passed"] else "❌ FAIL"
        passed += int(r["passed"])
        print(f"\n[{r['id']}]  {status}")
        if notes:
            print(f"   note: {notes}")
        for name, ok, want, got in r["checks"]:
            print(f"   {'✓' if ok else '✗'} {name}: want={want!r} got={got!r}")
        if "judge" in r:
            _print_judge_block(r["judge"])

    print(f"\n{'-'*60}")
    parts = [f"PASSED {passed}/{scored} scored"]
    if errored:
        parts.append(f"{errored} could not run (model/API error — check ANTHROPIC_API_KEY)")
    if skipped:
        parts.append(f"{skipped} skipped")
    print(" | ".join(parts))
    return 0 if (scored and passed == scored) else 1


if __name__ == "__main__":
    raise SystemExit(main())
