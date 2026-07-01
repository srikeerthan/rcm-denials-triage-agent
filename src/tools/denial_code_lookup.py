"""The agent's primary tool: a deterministic CARC/RARC code lookup.

This is intentionally NOT an LLM call. CARC/RARC codes are a finite, authoritative
set, so the correct engineering choice is a table lookup, not model recall. Letting
the model "remember" code meanings invites confident hallucination of codes that
don't exist or that mean something subtly different. Grounding every classification
in this tool is the core safety decision of the system (see README section 3).

When wired into PydanticAI this function is registered with ``@agent.tool`` so the
model can call it during the reasoning loop; the return value is fed back as the
tool observation.
"""

from __future__ import annotations

from typing import Optional

from src.domain.codes import load_code_table, lookup


def lookup_denial_code(code: str, code_table_path: str) -> dict:
    """Look up a CARC or RARC code in the canonical table.

    Returns a dict the agent can reason over:
        {"found": bool, "code": str, "type": str, "description": str,
         "category": str | None, "typical_resolution": str | None}

    A ``found: False`` result is a meaningful signal — the agent must treat the
    code as unknown (category='unknown', confidence='low', escalate) rather than
    inventing a meaning.
    """
    table = load_code_table(code_table_path)
    meaning: Optional[dict] = lookup(code, table)
    if meaning is None:
        return {"found": False, "code": code.strip().upper()}
    return {
        "found": True,
        "code": meaning.get("code"),
        "type": meaning.get("type"),
        "description": meaning.get("description"),
        "category": meaning.get("category"),
        "typical_resolution": meaning.get("typical_resolution"),
    }
