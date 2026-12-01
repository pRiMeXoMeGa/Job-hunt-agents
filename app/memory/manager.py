"""The Memory Manager: the only component that writes long-term memory about the user.

Write path:  source gate → pre-filter → extract → classify/normalize → score → reconcile → commit
Read path:   profile block, preferences, current values (scope precedence), display/export
See docs/04-memory-manager.md.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from app.db.store import Store
from app.llm.gateway import LLM
from app.models.common import utcnow
from app.models.memory import (
    CandidateMemory,
    Explicitness,
    Memory,
    MemoryOp,
    MemoryStatus,
    MemoryType,
    OpKind,
    Scope,
    Sensitivity,
    Source,
    SourceKind,
)

from . import policy
from .extractor import extract
from .normalize import normalize
from .prefilter import prefilter
from .relevance import order_by_relevance, top_relevant
from .reconcile import Decision, decide_freeform, decide_keyed, similarity, SIMILAR
from .registry import KeySpec, Registry

log = logging.getLogger(__name__)

LIVE = (MemoryStatus.active, MemoryStatus.tentative)


@dataclass
class Conflict:
    pending_memory_id: str
    key: str
    label: str
    old_display: str
    new_display: str


@dataclass
class WriteResult:
    ops: list[MemoryOp] = field(default_factory=list)
    receipts: list[str] = field(default_factory=list)
    receipt_memory_ids: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    secret_kinds: list[str] = field(default_factory=list)
    answered_question_ids: list[str] = field(default_factory=list)

    def extend(self, other: "WriteResult") -> None:
        for name in self.__dataclass_fields__:
            getattr(self, name).extend(getattr(other, name))


@dataclass
class Preferences:
    target_titles: list[str] = field(default_factory=list)
    target_locations: list[str] = field(default_factory=list)
    work_mode: list[str] = field(default_factory=list)
    seniority: list[str] = field(default_factory=list)
    excluded_companies: list[str] = field(default_factory=list)
    excluded_keywords: list[str] = field(default_factory=list)
    excluded_locations: list[str] = field(default_factory=list)
    industries: list[str] = field(default_factory=list)
    min_salary: dict[str, Any] | None = None
    open_to_relocation: bool | None = None
    work_auth: dict[str, str] = field(default_factory=dict)  # country -> status
    soft: list[str] = field(default_factory=list)  # free-form preferences (rubric hints only)


def label_for(key: str, spec: KeySpec | None = None) -> str:
    if spec is not None and spec.aliases:
        return spec.aliases[0]
    name = key.split(".", 1)[-1]
    for suffix in ("_days",):
        name = name.removesuffix(suffix)
    return name.replace("_", " ")


def display_value(spec: KeySpec | None, value: Any) -> str:
    if value is None:
        return "—"
    vt = spec.value_type if spec else None
    if vt == "money" and isinstance(value, dict):
        return f"{value['amount']:,.0f} {value['currency']}/{value['period']}"
    if spec is not None and spec.key.endswith("_days"):
        return "immediately" if value == 0 else f"{value} days"
    if isinstance(value, list):
        if value and isinstance(value[0], dict):
            return f"{len(value)} entries"
        return ", ".join(str(v) for v in value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value).replace("_", " ") if vt == "enum" else str(value)


class MemoryManager:
    def __init__(self, store: Store, llm: LLM, registry: Registry | None = None) -> None:
        self.store = store
        self.llm = llm
        self.registry = registry or Registry.load()

    def _label(self, key: str | None) -> str:
        if not key:
            return "memory"
        return label_for(key, self.registry.get(key))

    # ------------------------------------------------------------------ write path
    async def observe(
        self,
        user_id: str,
        text: str,
        *,
        message_id: str | None = None,
        channel: str | None = None,
        recent_turns: list[str] | None = None,
    ) -> WriteResult:
        """Process one chat message from the user (trusted source)."""
        pre = prefilter(text)
        result = WriteResult(secret_kinds=list(pre.secret_kinds))
        if pre.is_smalltalk or not pre.text.strip():
            return result
        questions = await self.store.open_questions(user_id)
        candidates = await extract(self.llm, self.registry, pre.text, recent_turns or [], questions, utcnow())
        source = Source(kind=SourceKind.user_chat, message_id=message_id, channel=channel)
        result.extend(await self.propose(user_id, candidates, source))
        return result

    async def propose(self, user_id: str, candidates: list[CandidateMemory], source: Source) -> WriteResult:
        result = WriteResult()
        open_qs = await self.store.open_questions(user_id)
        for c in candidates:
            sub = await self._process(user_id, c, source)
            result.extend(sub)
            if any(op.kind not in (OpKind.REJECTED, OpKind.DROPPED) for op in sub.ops):
                for q in open_qs:
                    hit = q.id == c.answers_question_id or (q.canonical_key and q.canonical_key == c.proposed_key)
                    if hit and q.id not in result.answered_question_ids:
                        await self.store.update_question(q.id, {"status": "answered"})
                        result.answered_question_ids.append(q.id)
        if result.ops:
            await self.rebuild_snapshot(user_id)
        return result

    async def _process(self, user_id: str, c: CandidateMemory, source: Source) -> WriteResult:
        res = WriteResult()
        spec = self.registry.get(c.proposed_key)
        if c.proposed_key and spec is None:
            c = c.model_copy(update={"proposed_key": None})  # unknown key: treat as free-form
        mtype = spec.memory_type if spec else c.proposed_type

        # 1. source gate
        if not policy.source_allows(source.kind, mtype):
            res.ops.append(await self._event(user_id, OpKind.REJECTED, key=c.proposed_key, reason=f"{source.kind.value} may not write {mtype.value}"))
            return res

        # 2. never store secrets that slipped through
        if prefilter(c.statement).has_secret or (isinstance(c.value, str) and prefilter(c.value).has_secret):
            res.ops.append(await self._event(user_id, OpKind.REJECTED, key=c.proposed_key, reason="contains a secret"))
            return res

        # 3. classify + normalize
        sensitivity = policy.classify_sensitivity(c, spec)
        if sensitivity == Sensitivity.S4:
            res.ops.append(await self._event(user_id, OpKind.REJECTED, key=c.proposed_key, reason="secret"))
            return res
        if sensitivity == Sensitivity.S3 and c.explicitness != Explicitness.remember:
            res.ops.append(await self._event(user_id, OpKind.REJECTED, key=c.proposed_key, reason="special category without explicit consent"))
            res.rejected.append(
                "I didn't save that: I only keep diversity or health-related details if you say \"remember this\"."
            )
            return res

        value = c.value
        if spec is not None:
            if spec.scope == "country" and (c.scope.level != "country" or not c.scope.ref):
                res.rejected.append(f"Couldn't save {self._label(spec.key)}: which country does it apply to?")
                res.ops.append(await self._event(user_id, OpKind.REJECTED, key=spec.key, reason="missing country scope"))
                return res
            try:
                value = normalize(spec, c.value if c.value is not None else c.statement)
            except ValueError as exc:
                res.rejected.append(f"Couldn't save {self._label(spec.key)}: {exc}.")
                res.ops.append(await self._event(user_id, OpKind.REJECTED, key=spec.key, reason=str(exc)))
                return res
            if spec.scope == "country":
                c = c.model_copy(update={"scope": Scope(level="country", ref=c.scope.ref.upper())})

        durability = policy.default_durability(c, spec)
        score = policy.importance(c, mtype, spec, durability)
        if spec is not None or c.explicitness == Explicitness.remember or score >= policy.STORE_THRESHOLD:
            status = MemoryStatus.active
        elif score >= policy.TENTATIVE_THRESHOLD:
            status = MemoryStatus.tentative
        else:
            res.ops.append(await self._event(user_id, OpKind.DROPPED, key=c.proposed_key, reason=f"importance {score}"))
            return res
        if mtype == MemoryType.PREFERENCE and c.explicitness == Explicitness.inferred:
            status = MemoryStatus.tentative  # inferred preferences are proposals until confirmed

        # 4. reconcile
        if spec is not None:
            current = await self._current_memory(user_id, spec.key, c.scope)
            decision = decide_keyed(spec, value, c.list_op, source.kind, current)
        else:
            same = [
                m for m in await self.store.find_memories(user_id, type=mtype, statuses=LIVE, scope_key=c.scope.key())
                if m.key is None
            ]
            decision = decide_freeform(c.statement, same)
            decision.value = value

        # 5. commit
        op, memory = await self._commit(user_id, c, spec, mtype, sensitivity, durability, score, status, source, decision)
        res.ops.append(op)
        if op.kind == OpKind.CONFLICT and memory is not None and decision.previous is not None:
            res.conflicts.append(Conflict(
                pending_memory_id=memory.id, key=spec.key if spec else "",
                label=self._label(spec.key) if spec else "memory",
                old_display=display_value(spec, decision.previous.value),
                new_display=display_value(spec, memory.value),
            ))
        elif op.acknowledge and memory is not None:
            res.receipts.append(f"🧠 Saved: {self._label(spec.key) if spec else 'note'} = {display_value(spec, memory.value) if spec else memory.text}")
            res.receipt_memory_ids.append(memory.id)
        return res

    async def _commit(
        self, user_id: str, c: CandidateMemory, spec: KeySpec | None, mtype: MemoryType,
        sensitivity: Sensitivity, durability, score: float, status: MemoryStatus,
        source: Source, d: Decision,
    ) -> tuple[MemoryOp, Memory | None]:
        now = utcnow()
        if d.kind == OpKind.NOOP:
            if d.previous is not None:
                await self.store.update_memory(d.previous.id, {"last_confirmed_at": now})
            op = MemoryOp(user_id=user_id, kind=OpKind.NOOP, memory_id=d.previous.id if d.previous else None, key=c.proposed_key, reason=d.reason)
            await self.store.append_event(op)
            return op, d.previous

        memory = Memory(
            user_id=user_id, type=mtype, key=spec.key if spec else None, value=d.value,
            text=c.statement, scope=c.scope, sensitivity=sensitivity, durability=durability,
            status=MemoryStatus.pending_confirmation if d.kind == OpKind.CONFLICT else status,
            confidence=c.confidence, importance=score, source=source,
            valid_to=c.valid_to, last_confirmed_at=now,
            supersedes=d.previous.id if d.previous else None,
            version=(d.previous.version + 1) if d.previous else 1,
        )
        await self.store.insert_memory(memory)
        if d.kind == OpKind.SUPERSEDE and d.previous is not None:
            await self.store.update_memory(d.previous.id, {
                "status": MemoryStatus.superseded, "valid_to": now, "superseded_by": memory.id,
            })
        acknowledge = d.kind in (OpKind.ADD, OpKind.SUPERSEDE) and memory.status == MemoryStatus.active and (
            sensitivity.rank >= 2 or c.explicitness == Explicitness.remember
        )
        op = MemoryOp(
            user_id=user_id, kind=d.kind, memory_id=memory.id,
            previous_id=d.previous.id if d.previous else None, key=memory.key, reason=d.reason,
            acknowledge=acknowledge,
        )
        await self.store.append_event(op)
        return op, memory

    async def _event(self, user_id: str, kind: OpKind, *, key: str | None = None, reason: str = "") -> MemoryOp:
        op = MemoryOp(user_id=user_id, kind=kind, key=key, reason=reason)
        await self.store.append_event(op)
        return op

    async def record_event(self, user_id: str, text: str) -> Memory:
        """Agents record things that happened (applied, skipped because..., scan failed)."""
        memory = Memory(
            user_id=user_id, type=MemoryType.EPISODE, text=text, sensitivity=Sensitivity.S1,
            source=Source(kind=SourceKind.agent_event), importance=0.5,
        )
        await self.store.insert_memory(memory)
        await self.store.append_event(MemoryOp(user_id=user_id, kind=OpKind.ADD, memory_id=memory.id, reason="episode"))
        return memory

    # ------------------------------------------------------------------ user controls
    async def confirm(self, user_id: str, memory_id: str, accept: bool) -> str:
        m = await self.store.get_memory(memory_id)
        if m is None or m.user_id != user_id or m.status != MemoryStatus.pending_confirmation:
            return "That change is no longer pending."
        spec = self.registry.get(m.key)
        now = utcnow()
        if accept:
            current = await self._current_memory(user_id, m.key, m.scope) if m.key else None
            await self.store.update_memory(m.id, {"status": MemoryStatus.active, "valid_from": now, "last_confirmed_at": now})
            if current is not None:
                await self.store.update_memory(current.id, {"status": MemoryStatus.superseded, "valid_to": now, "superseded_by": m.id})
            await self.store.append_event(MemoryOp(user_id=user_id, kind=OpKind.CONFIRM, memory_id=m.id, previous_id=current.id if current else None, key=m.key))
            msg = f"✅ Updated {self._label(m.key or 'memory')} to {display_value(spec, m.value)}."
        else:
            await self.store.update_memory(m.id, {"status": MemoryStatus.superseded, "valid_to": now})
            await self.store.append_event(MemoryOp(user_id=user_id, kind=OpKind.CONFIRM, memory_id=m.id, key=m.key, reason="declined"))
            msg = f"👍 Kept the previous {self._label(m.key or 'memory')}."
        await self.rebuild_snapshot(user_id)
        return msg

    async def undo(self, user_id: str, memory_id: str) -> str:
        m = await self.store.get_memory(memory_id)
        if m is None or m.user_id != user_id or m.status != MemoryStatus.active:
            return "Nothing to undo."
        now = utcnow()
        await self.store.update_memory(m.id, {"status": MemoryStatus.superseded, "valid_to": now})
        if m.supersedes:
            await self.store.update_memory(m.supersedes, {"status": MemoryStatus.active, "valid_to": None, "superseded_by": None})
        await self.store.append_event(MemoryOp(user_id=user_id, kind=OpKind.UNDO, memory_id=m.id, previous_id=m.supersedes, key=m.key))
        await self.rebuild_snapshot(user_id)
        return f"↩️ Undone: {self._label(m.key) if m.key else 'note'}."

    def _keys_matching(self, query: str) -> list[str]:
        q = query.strip().lower()
        keys = []
        for spec in self.registry.specs.values():
            names = [spec.key.lower(), self._label(spec.key).lower(), *(a.lower() for a in spec.aliases)]
            if any(q == n or q in n or n in q for n in names if len(n) > 2):
                keys.append(spec.key)
        return keys

    async def forget(self, user_id: str, query: str) -> int:
        """Hard delete (all versions). ``query`` is a key/area name, free text, or 'everything'."""
        all_mems = await self.store.find_memories(user_id)
        if query.strip().lower() in ("everything", "all", "all memory"):
            targets = all_mems
        else:
            keys = set(self._keys_matching(query))
            targets = [m for m in all_mems if (m.key in keys) or (m.key is None and similarity(query, m.text) >= SIMILAR)]
        n = await self.store.delete_memories([m.id for m in targets])
        await self.store.append_event(MemoryOp(user_id=user_id, kind=OpKind.FORGET, reason=f"{n} item(s), query={query[:40]!r}"))
        await self.rebuild_snapshot(user_id)
        return n

    async def forget_company_history(self, user_id: str, company_name: str) -> int:
        """Hard-delete episodes about a company's jobs ('Skipped X at <company>: ...', 'Shortlisted X at <company>')."""
        suffix = f" at {company_name}".lower()
        targets = [
            m.id for m in await self.store.find_memories(user_id, type=MemoryType.EPISODE)
            if suffix + ":" in m.text.lower() or m.text.lower().endswith(suffix)
        ]
        n = await self.store.delete_memories(targets)
        if n:
            await self.store.append_event(MemoryOp(user_id=user_id, kind=OpKind.FORGET, reason=f"{n} episode(s) for a forgotten company"))
        return n

    async def export(self, user_id: str) -> list[dict[str, Any]]:
        return [m.model_dump(mode="json") for m in await self.store.find_memories(user_id)]

    # ------------------------------------------------------------------ read path
    async def _current_memory(self, user_id: str, key: str, scope: Scope) -> Memory | None:
        mems = [m for m in await self.store.find_memories(user_id, key=key, statuses=LIVE, scope_key=scope.key()) if m.is_current()]
        return mems[-1] if mems else None

    async def get(self, user_id: str, key: str, *, country: str | None = None, company_id: str | None = None, job_id: str | None = None) -> Memory | None:
        """Current value with scope precedence job → company → country → global."""
        scopes = []
        if job_id:
            scopes.append(Scope(level="job", ref=job_id))
        if company_id:
            scopes.append(Scope(level="company", ref=company_id))
        if country:
            scopes.append(Scope(level="country", ref=country.upper()))
        scopes.append(Scope())
        for s in scopes:
            m = await self._current_memory(user_id, key, s)
            if m is not None and m.status == MemoryStatus.active:
                return m
        return None

    async def value(self, user_id: str, key: str, **scope: Any) -> Any:
        m = await self.get(user_id, key, **scope)
        return m.value if m else None

    async def rebuild_snapshot(self, user_id: str) -> dict[str, Any]:
        facts: dict[str, dict[str, Any]] = {}
        for m in await self.store.find_memories(user_id, statuses=(MemoryStatus.active,)):
            if m.key is None or not m.is_current():
                continue
            facts.setdefault(m.key, {})[m.scope.key()] = {
                "value": m.value, "memory_id": m.id, "sensitivity": m.sensitivity.value,
                "confirmed_at": (m.last_confirmed_at or m.recorded_at).isoformat(),
            }
        snapshot = {"facts": facts, "updated_at": utcnow().isoformat()}
        await self.store.put_snapshot(user_id, snapshot)
        return snapshot

    async def missing_required(self, user_id: str) -> list[KeySpec]:
        facts = (await self.store.get_snapshot(user_id)).get("facts", {})
        return [s for s in self.registry.required() if not facts.get(s.key)]

    async def get_preferences(self, user_id: str) -> Preferences:
        """Confirmed preferences only (tentative ones never become filters)."""
        facts = (await self.store.get_snapshot(user_id)).get("facts", {})

        def g(key: str) -> Any:
            entry = facts.get(key, {}).get("global")
            return entry["value"] if entry else None

        prefs = Preferences(
            target_titles=g("prefs.target_titles") or [],
            target_locations=g("prefs.target_locations") or [],
            work_mode=g("prefs.work_mode") or [],
            seniority=g("prefs.seniority") or [],
            excluded_companies=g("prefs.excluded_companies") or [],
            excluded_keywords=g("prefs.excluded_keywords") or [],
            excluded_locations=g("prefs.excluded_locations") or [],
            industries=g("prefs.industries") or [],
            min_salary=g("prefs.min_salary"),
            open_to_relocation=g("prefs.open_to_relocation"),
            work_auth={sk.split(":", 1)[1]: e["value"] for sk, e in facts.get("work_auth.status", {}).items() if ":" in sk},
        )
        for m in await self.store.find_memories(user_id, type=MemoryType.PREFERENCE, statuses=(MemoryStatus.active,)):
            if m.key is None and m.is_current():
                prefs.soft.append(m.text)
        return prefs

    async def get_profile_block(self, user_id: str, *, focus: str | None = None, focus_title: str = "") -> str:
        """Compact profile for agent prompts. S2 values summarized, S3 never included.

        With ``focus`` (a job's text), each role shows the achievements most relevant to that
        job, projects are ranked by relevance and matching skills are listed first."""
        facts = (await self.store.get_snapshot(user_id)).get("facts", {})

        def g(key: str) -> Any:
            e = facts.get(key, {}).get("global")
            return e["value"] if e else None

        lines = []
        if g("profile.headline"):
            lines.append(f"Headline: {g('profile.headline')}")
        if g("experience.total_years") is not None:
            lines.append(f"Total experience: {g('experience.total_years')} years")
        loc = ", ".join(x for x in [g("location.current_city"), g("location.current_country")] if x)
        if loc:
            lines.append(f"Based in: {loc}")
        roles = g("experience.history") or []
        if roles:
            lines.append("Recent roles:")
            for r in roles[:5]:
                span = f"{r.get('start') or '?'} – {r.get('end') or 'present'}"
                lines.append(f"- {r.get('title')} at {r.get('company')} ({span})")
                bullets = [h for h in (r.get("highlights") or []) if isinstance(h, str)]
                chosen = top_relevant(bullets, focus, focus_title, 3) if focus else bullets[:2]
                for h in chosen:
                    lines.append(f"    • {h}")
        projects = g("experience.projects") or []
        if projects:
            if focus:
                texts = [f"{p.get('name')} {p.get('summary') or ''} {' '.join(p.get('tech') or [])}" for p in projects]
                order = order_by_relevance(texts, focus, focus_title)
                projects = [projects[texts.index(t)] for t in order]
            lines.append("Projects:")
            for pr in projects[:3]:
                tech = f" [{', '.join((pr.get('tech') or [])[:6])}]" if pr.get("tech") else ""
                lines.append(f"- {pr.get('name')}: {pr.get('summary') or ''}{tech}".rstrip())
        skills = list(g("skills.core") or [])
        if skills:
            if focus:
                skills = order_by_relevance(skills, focus, focus_title)
            lines.append("Skills: " + ", ".join(skills[:30]))
        certs = g("education.certifications") or []
        if certs:
            lines.append("Certifications: " + "; ".join(
                f"{c.get('name')}" + (f" ({c.get('issuer')}" + (f", {c.get('year')}" if c.get("year") else "") + ")" if c.get("issuer") else "")
                for c in certs[:8]))
        edu = g("education.history") or []
        if edu:
            lines.append("Education: " + "; ".join(f"{e.get('degree')} – {e.get('institution')}" for e in edu[:3]))
        if g("skills.languages"):
            lines.append("Languages: " + ", ".join(g("skills.languages")))
        if g("profile.summary"):
            lines.append(f"Summary: {g('profile.summary')}")
        prefs = await self.get_preferences(user_id)
        if prefs.target_titles:
            lines.append("Targets: " + ", ".join(prefs.target_titles))
        if prefs.target_locations:
            lines.append("Wants to work in: " + ", ".join(prefs.target_locations))
        if prefs.work_mode:
            lines.append("Work modes OK: " + ", ".join(prefs.work_mode))
        if prefs.work_auth:
            lines.append("Work authorization: " + "; ".join(f"{c}: {s.replace('_', ' ')}" for c, s in prefs.work_auth.items()))
        if facts.get("comp.expected_salary"):
            lines.append("Salary expectation: on file (not shown)")
        for s in prefs.soft[:5]:
            lines.append(f"Preference: {s}")
        return "\n".join(lines) if lines else "(profile is empty)"

    async def summary_for_display(self, user_id: str, reveal: str | None = None) -> str:
        """What the bot knows, grouped. S2/S3 masked unless that area is explicitly revealed."""
        facts = (await self.store.get_snapshot(user_id)).get("facts", {})
        reveal_keys = set(self._keys_matching(reveal)) if reveal else set()
        groups: dict[str, list[str]] = {"About you": [], "Preferences": [], "Sensitive": []}
        for key, scopes in sorted(facts.items()):
            spec = self.registry.get(key)
            for scope_key, entry in scopes.items():
                sens = Sensitivity(entry["sensitivity"])
                scope_txt = f" ({scope_key.split(':', 1)[1]})" if ":" in scope_key else ""
                shown = display_value(spec, entry["value"])
                if sens.rank >= 2 and key not in reveal_keys:
                    shown = "•••• (say \"/memory show " + self._label(key) + "\")"
                if len(shown) > 120:
                    shown = shown[:117] + "..."
                line = f"• {self._label(key)}{scope_txt}: {shown}"
                if sens.rank >= 2:
                    groups["Sensitive"].append(line)
                elif spec and spec.memory_type == MemoryType.PREFERENCE:
                    groups["Preferences"].append(line)
                else:
                    groups["About you"].append(line)
        notes = [
            m for m in await self.store.find_memories(user_id, statuses=LIVE)
            if m.key is None and m.type in (MemoryType.PREFERENCE, MemoryType.ANSWER)
        ]
        if notes:
            groups["Notes"] = [f"• {m.text}" + (" (unconfirmed)" if m.status == MemoryStatus.tentative else "") for m in notes[-10:]]
        parts = [f"*{name}*\n" + "\n".join(lines) for name, lines in groups.items() if lines]
        return "\n\n".join(parts) if parts else "I don't know anything about you yet. Send me your resume to start."
