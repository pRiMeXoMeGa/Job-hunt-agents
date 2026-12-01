"""Trust gate, sensitivity classification and importance scoring."""
from __future__ import annotations

import re

from app.models.memory import (
    CandidateMemory,
    Durability,
    Explicitness,
    MemoryType,
    Scope,
    Sensitivity,
    SourceKind,
)

from .registry import KeySpec

# Which memory types each source may create (docs/04 §3.1).
ALLOWED_TYPES: dict[SourceKind, set[MemoryType]] = {
    SourceKind.user_chat: {MemoryType.PROFILE_FACT, MemoryType.PREFERENCE, MemoryType.ANSWER, MemoryType.EPISODE},
    SourceKind.user_upload: {MemoryType.PROFILE_FACT, MemoryType.ANSWER},
    SourceKind.agent_event: {MemoryType.EPISODE, MemoryType.PROCEDURE},
    SourceKind.untrusted_web: set(),  # never writes memory about the user
}


def source_allows(source: SourceKind, mtype: MemoryType) -> bool:
    return mtype in ALLOWED_TYPES.get(source, set())


_S3_WORDS = re.compile(
    r"\b(gender|male|female|non-binary|ethnic\w*|race|racial|religio\w*|muslim|christian|hindu|jewish|"
    r"disab\w*|pregnan\w*|health|medical|diagnos\w*|sexual|orientation|lgbt\w*|veteran|marital|married|"
    r"divorced|caste|criminal record|conviction|illness|diabetes|cancer|depression|anxiety|"
    r"adhd|autism|hiv|therapy|medication)\b",
    re.I,
)
_S2_WORDS = re.compile(
    r"\b(salary|salaries|ctc|compensation|pay|paid|bonus|visa|sponsorship|nationality|citizenship|"
    r"notice period|fired|terminated|laid off|reason for leaving)\b",
    re.I,
)


def classify_sensitivity(c: CandidateMemory, spec: KeySpec | None) -> Sensitivity:
    """Registry wins for keyed facts. Free-form text: rules + hint, take the higher tier."""
    if spec is not None:
        return spec.sensitivity
    levels = [Sensitivity.S1]
    if c.sensitivity_hint is not None:
        levels.append(c.sensitivity_hint)
    if _S2_WORDS.search(c.statement):
        levels.append(Sensitivity.S2)
    if _S3_WORDS.search(c.statement):
        levels.append(Sensitivity.S3)
    return Sensitivity.max(*levels)


def default_durability(c: CandidateMemory, spec: KeySpec | None) -> Durability:
    if c.scope.level == "job":
        return Durability.one_off
    if c.valid_to is not None:
        return Durability.temporary
    if c.durability is not None:
        return c.durability
    if spec is not None:
        return spec.durability
    return Durability.stable


_EXPLICIT_W = {Explicitness.remember: 1.0, Explicitness.explicit: 0.7, Explicitness.inferred: 0.3}
_DURABILITY_W = {Durability.permanent: 1.0, Durability.stable: 0.8, Durability.temporary: 0.5, Durability.one_off: 0.3}


def reusability(mtype: MemoryType, spec: KeySpec | None, scope: Scope) -> float:
    if spec is not None:
        return 1.0
    if mtype == MemoryType.PREFERENCE:
        return 0.9
    if mtype == MemoryType.ANSWER:
        return 0.8 if scope.level in ("global", "country") else 0.5
    if mtype == MemoryType.EPISODE:
        return 0.5
    return 0.3


def specificity(c: CandidateMemory) -> float:
    if c.value not in (None, "", [], {}):
        return 1.0
    words = len(c.statement.split())
    return 0.8 if words >= 6 else 0.5


def importance(c: CandidateMemory, mtype: MemoryType, spec: KeySpec | None, durability: Durability) -> float:
    score = (
        0.35 * reusability(mtype, spec, c.scope)
        + 0.25 * _EXPLICIT_W[c.explicitness]
        + 0.20 * specificity(c)
        + 0.20 * _DURABILITY_W[durability]
    )
    return round(score, 3)


STORE_THRESHOLD = 0.6
TENTATIVE_THRESHOLD = 0.4
