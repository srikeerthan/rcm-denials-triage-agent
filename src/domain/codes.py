"""Canonical CARC/RARC code-table loader and lookup helpers.

This module is the *domain interpretation layer* that sits over the authoritative
JSON in ``data/carc_rarc.json``. The agent calls into here (via the tool in
``src/tools/denial_code_lookup.py``) instead of recalling code meanings from the
model. Keeping the table in data + the mapping logic in code makes the core
anti-hallucination decision auditable: a reviewer can see exactly what is
ground-truthed and what is interpreted.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional, TypedDict


class CodeMeaning(TypedDict, total=False):
    code: str
    type: str            # "CARC" | "RARC"
    description: str
    category: str        # only present for CARC
    typical_resolution: str


# The set of domain categories the agent is allowed to emit. Mirrors the
# Literal in src/domain/models.py — keep the two in sync.
KNOWN_CATEGORIES = {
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
}


@lru_cache(maxsize=4)
def load_code_table(path: str) -> dict:
    """Load and cache the canonical code table from disk."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "carc" not in data or "rarc" not in data:
        raise ValueError(f"Code table at {path} is missing 'carc'/'rarc' sections")
    return data


def _normalize(code: str) -> str:
    """Strip group prefixes (CO/PR/OA/PI) and whitespace so 'CO-197' -> '197'."""
    c = code.strip().upper().replace(" ", "")
    for prefix in ("CO-", "PR-", "OA-", "PI-", "CO", "PR", "OA", "PI"):
        if c.startswith(prefix) and c[len(prefix):].isdigit():
            return c[len(prefix):]
    return c


def lookup(code: str, table: dict) -> Optional[CodeMeaning]:
    """Return the canonical meaning for a CARC or RARC code, or None if unknown."""
    raw = code.strip().upper()
    norm = _normalize(code)
    carc, rarc = table["carc"], table["rarc"]
    if norm in carc:
        return {"code": norm, **carc[norm]}
    if raw in rarc:
        return {"code": raw, **rarc[raw]}
    return None


def category_for(code: str, table: dict) -> str:
    """Return the canonical category for a CARC code, or 'unknown'."""
    meaning = lookup(code, table)
    if meaning and meaning.get("category") in KNOWN_CATEGORIES:
        return meaning["category"]  # type: ignore[return-value]
    return "unknown"


def exists(code: str, table: dict) -> bool:
    """True iff the code is in the canonical set (after prefix normalization)."""
    return lookup(code, table) is not None
