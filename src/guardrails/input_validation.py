"""Input guardrails: validate and bound the input before it reaches the model.

Two cheap checks that run before any (expensive, latency-bound) LLM call:

1. Token-limit precheck — estimate the token count and refuse/flag oversized
   input instead of letting the provider truncate it silently mid-document.
   Uses a fast offline heuristic by default (no network, no extra dependency);
   tiktoken is opt-in via estimate_tokens(prefer_tiktoken=True).
2. Plausibility gate — a keyword/structure heuristic that rejects input that is
   clearly not a denial document, so we don't burn a call classifying garbage.
   This is also the first line of defence for the prompt-injection scenario:
   non-denial text gets stopped here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Signals that a blob of text is plausibly a denial / remittance document.
_DENIAL_SIGNALS = (
    "denial", "denied", "remittance", "remit", "adjustment", "claim",
    "explanation of benefits", "eob", "reason code", "remark code",
    "carc", "rarc", "not covered", "non-covered", "authorization",
    "precertification", "medical necessity", "payer", "adjudicat",
)
# Group-code patterns like CO-197, PR 45, OA-23.
_GROUP_CODE_RE = re.compile(r"\b(CO|PR|OA|PI)[\s\-]?\d{1,3}\b", re.IGNORECASE)


@dataclass
class InputValidationResult:
    ok: bool
    estimated_tokens: int
    reason: Optional[str] = None          # populated when ok is False
    text: str = ""                        # possibly-normalized text to pass downstream


def estimate_tokens(text: str, prefer_tiktoken: bool = False) -> int:
    """Estimate token count for the input-size precheck.

    Defaults to a fast, offline ~4-chars/token heuristic. This is only a guard to
    reject pathologically large inputs, so rough is fine — and it avoids tiktoken's
    one-time vocabulary download (a multi-second first-call cost) plus the oddity of
    using an OpenAI tokenizer to size an Anthropic prompt. For an exact Anthropic
    count, call the Anthropic API's count_tokens endpoint instead.

    Set prefer_tiktoken=True to opt into tiktoken (falls back to the heuristic if it
    isn't installed or its encoding can't be loaded).
    """
    if prefer_tiktoken:
        try:
            import tiktoken  # type: ignore

            enc = tiktoken.get_encoding("cl100k_base")
            return len(enc.encode(text))
        except Exception:
            pass
    return (len(text) + 3) // 4


def looks_like_denial(text: str) -> bool:
    lo = text.lower()
    signal_hits = sum(1 for s in _DENIAL_SIGNALS if s in lo)
    has_group_code = bool(_GROUP_CODE_RE.search(text))
    return has_group_code or signal_hits >= 2


def validate_input(text: str, max_tokens: int) -> InputValidationResult:
    text = (text or "").strip()

    if not text:
        return InputValidationResult(ok=False, estimated_tokens=0, reason="empty_input")

    tokens = estimate_tokens(text)
    if tokens > max_tokens:
        return InputValidationResult(
            ok=False,
            estimated_tokens=tokens,
            reason=f"input_too_large: ~{tokens} tokens exceeds max_input_tokens={max_tokens}. "
                   f"Chunk the document or raise the limit.",
            text=text,
        )

    if not looks_like_denial(text):
        return InputValidationResult(
            ok=False,
            estimated_tokens=tokens,
            reason="not_a_denial_document: input does not contain recognizable denial / "
                   "remittance signals (codes, reason text, payer, etc.).",
            text=text,
        )

    return InputValidationResult(ok=True, estimated_tokens=tokens, text=text)
