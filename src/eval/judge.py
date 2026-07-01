"""LLM-as-judge: qualitative scoring of drafted appeals.

A separate, non-gating eval track invoked only via ``evaluate.py --judge``. It never
touches the agent's runtime path (``src/agent.py``) — the five scenarios in
``tests/scenarios.json`` run identically whether or not the judge is enabled.

Mirrors the ``DenialAgent`` wiring in ``src/llm/client.py`` (one PydanticAI v2
``Agent``, structured ``output_type``, ``ModelSettings``, tenacity retry) but is a
fully independent agent instance — no shared state with the agent under test, so a
judge call can never influence the run it is grading.
"""

from __future__ import annotations

import os
from typing import List, Optional

from pydantic_ai import Agent, ModelSettings
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from config.settings import Settings
from src.domain.models import AppealQualityScore
from src.llm.client import RETRYABLE, _extract_usage_tokens
from src.prompts.judge import JUDGE_SYSTEM_PROMPT, build_judge_prompt


class LLMJudge:
    """Wraps a single PydanticAI agent that grades a drafted appeal against a fixed rubric."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.last_usage_tokens: Optional[int] = None

        self._agent: Agent[None, AppealQualityScore] = Agent(
            settings.judge_model,
            output_type=AppealQualityScore,
            instructions=JUDGE_SYSTEM_PROMPT,
            model_settings=ModelSettings(
                temperature=settings.judge_temperature,
                max_tokens=settings.max_output_tokens,
                timeout=settings.llm_timeout_s,
            ),
            name="appeal_quality_judge",
        )

        self._retry = retry(
            wait=wait_exponential_jitter(initial=1, max=10),
            stop=stop_after_attempt(settings.max_retries),
            retry=retry_if_exception_type(RETRYABLE),
            reraise=True,
        )

    def judge_appeal(
        self,
        *,
        raw_reason_text: str,
        carc_code: str,
        canonical_code_meaning: Optional[str],
        category: str,
        should_appeal: bool,
        required_evidence: List[str],
        draft_appeal_summary: str,
    ) -> AppealQualityScore:
        """Grade one drafted appeal. ``canonical_code_meaning`` should come from the
        same ``data/carc_rarc.json`` lookup the agent itself is grounded in
        (``src.domain.codes.lookup``), so the judge never substitutes its own recall.
        """
        prompt = build_judge_prompt(
            raw_reason_text=raw_reason_text,
            carc_code=carc_code,
            canonical_code_meaning=canonical_code_meaning or "(code not found in canonical table)",
            category=category,
            should_appeal=should_appeal,
            required_evidence=required_evidence,
            draft_appeal_summary=draft_appeal_summary,
        )
        result = self._retry(self._agent.run_sync)(prompt)
        self.last_usage_tokens = _extract_usage_tokens(result)
        return result.output


def build_judge(settings: Settings) -> LLMJudge:
    """Construct the judge. Bridges the .env API key to the provider SDK env (same as build_agent)."""
    if settings.anthropic_api_key and "ANTHROPIC_API_KEY" not in os.environ:
        os.environ["ANTHROPIC_API_KEY"] = settings.anthropic_api_key
    return LLMJudge(settings)
