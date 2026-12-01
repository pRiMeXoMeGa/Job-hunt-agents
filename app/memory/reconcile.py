"""Decide how a new memory relates to what is already stored (docs/04 §3.6)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.models.memory import ListOp, Memory, OpKind, SourceKind

from .registry import KeySpec

_STOP = set("a an the i im i'm my me is am are was be to of for in on at and or with that this it as".split())


def similarity(a: str, b: str) -> float:
    """Token-set Jaccard similarity: cheap and deterministic. Embeddings can replace it later."""
    ta = {w for w in re.findall(r"[a-z0-9]+", a.lower()) if w not in _STOP}
    tb = {w for w in re.findall(r"[a-z0-9]+", b.lower()) if w not in _STOP}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


SIMILAR = 0.6


def _norm_list(xs: list[Any]) -> list[str]:
    return [str(x).strip() for x in xs]


def merge_list(old: list[Any] | None, new: list[Any], op: ListOp) -> list[str]:
    old_l = _norm_list(old or [])
    new_l = _norm_list(new)
    if op == ListOp.replace:
        return new_l
    lower_old = [o.lower() for o in old_l]
    if op == ListOp.add:
        return old_l + [n for n in new_l if n.lower() not in lower_old]
    removing = {n.lower() for n in new_l}
    return [o for o in old_l if o.lower() not in removing]


def values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return sorted(str(x).lower() for x in a) == sorted(str(x).lower() for x in b)
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().lower() == b.strip().lower()
    return a == b


@dataclass
class Decision:
    kind: OpKind
    previous: Memory | None = None
    value: Any = None
    reason: str = ""


def decide_keyed(
    spec: KeySpec,
    value: Any,
    list_op: ListOp,
    source: SourceKind,
    current: Memory | None,
) -> Decision:
    if spec.is_list:
        value = merge_list(current.value if current else None, value, list_op)
    if current is None:
        if spec.is_list and not value:
            return Decision(OpKind.NOOP, reason="nothing to remove")
        return Decision(OpKind.ADD, value=value)
    if values_equal(current.value, value):
        return Decision(OpKind.NOOP, previous=current, value=value, reason="same value re-stated")
    # A resume must not silently overwrite something you told the bot directly.
    if source == SourceKind.user_upload and current.source.kind == SourceKind.user_chat:
        if spec.high_impact:
            return Decision(OpKind.CONFLICT, previous=current, value=value, reason="resume differs from what you told me")
        return Decision(OpKind.NOOP, previous=current, value=value, reason="value you stated in chat takes precedence")
    # Your own words beat a resume extraction: correct it without a confirmation round-trip.
    if source == SourceKind.user_chat and current.source.kind == SourceKind.user_upload:
        return Decision(OpKind.SUPERSEDE, previous=current, value=value, reason="you corrected the resume value")
    if spec.high_impact:
        return Decision(OpKind.CONFLICT, previous=current, value=value, reason="high-impact value changed")
    return Decision(OpKind.SUPERSEDE, previous=current, value=value)


def decide_freeform(statement: str, existing: list[Memory]) -> Decision:
    best, best_sim = None, 0.0
    for m in existing:
        s = similarity(statement, m.text)
        if s > best_sim:
            best, best_sim = m, s
    if best is None or best_sim < SIMILAR:
        return Decision(OpKind.ADD)
    if best.text.strip().lower() == statement.strip().lower():
        return Decision(OpKind.NOOP, previous=best, reason="already known")
    return Decision(OpKind.SUPERSEDE, previous=best, reason=f"refines an earlier memory (similarity {best_sim:.2f})")
