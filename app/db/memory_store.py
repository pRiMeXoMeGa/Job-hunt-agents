"""In-memory Store used by tests and dry runs. Mirrors MongoStore semantics."""
from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

from app.models.common import new_id
from app.models.jobs import Company, JobPosting, Match
from app.models.memory import Memory, MemoryOp, MemoryStatus, MemoryType, PendingQuestion
from app.models.messages import OutboundMessage

from .store import User


def _merge(model, fields: dict[str, Any]):
    """Apply a partial update and re-validate, like a database round-trip would."""
    data = model.model_dump()
    data.update(copy.deepcopy(fields))
    return type(model).model_validate(data)


class InMemoryStore:
    def __init__(self) -> None:
        self.users: dict[str, User] = {}
        self.memories: dict[str, Memory] = {}
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.events: list[MemoryOp] = []
        self.questions: dict[str, PendingQuestion] = {}
        self.documents: dict[str, dict[str, Any]] = {}
        self.companies: dict[str, Company] = {}
        self.jobs: dict[str, JobPosting] = {}
        self.matches: dict[str, Match] = {}
        self.outbox: dict[str, dict[str, Any]] = {}
        self.llm_usage: list[dict[str, Any]] = []

    # users -------------------------------------------------------------
    async def get_or_create_user(self, channel: str, external_id: str) -> User:
        for u in self.users.values():
            if u["channel"] == channel and u["external_id"] == external_id:
                return User(copy.deepcopy(u))
        user = User(
            id=new_id("usr"), channel=channel, external_id=external_id,
            onboarding="new", mode="review", paused=False,
        )
        self.users[user.id] = user
        return User(copy.deepcopy(user))

    async def get_user(self, user_id: str) -> User | None:
        u = self.users.get(user_id)
        return User(copy.deepcopy(u)) if u else None

    async def update_user(self, user_id: str, fields: dict[str, Any]) -> None:
        self.users[user_id].update(copy.deepcopy(fields))

    async def list_users(self) -> list[User]:
        return [User(copy.deepcopy(u)) for u in self.users.values()]

    # memories ----------------------------------------------------------
    async def insert_memory(self, memory: Memory) -> None:
        self.memories[memory.id] = memory.model_copy(deep=True)

    async def update_memory(self, memory_id: str, fields: dict[str, Any]) -> None:
        self.memories[memory_id] = _merge(self.memories[memory_id], fields)

    async def get_memory(self, memory_id: str) -> Memory | None:
        m = self.memories.get(memory_id)
        return m.model_copy(deep=True) if m else None

    async def find_memories(
        self,
        user_id: str,
        *,
        key: str | None = None,
        type: MemoryType | None = None,
        statuses: tuple[MemoryStatus, ...] | None = None,
        scope_key: str | None = None,
    ) -> list[Memory]:
        out = []
        for m in self.memories.values():
            if m.user_id != user_id:
                continue
            if key is not None and m.key != key:
                continue
            if type is not None and m.type != type:
                continue
            if statuses is not None and m.status not in statuses:
                continue
            if scope_key is not None and m.scope.key() != scope_key:
                continue
            out.append(m.model_copy(deep=True))
        return sorted(out, key=lambda m: m.recorded_at)

    async def delete_memories(self, memory_ids: list[str]) -> int:
        n = 0
        for mid in memory_ids:
            if self.memories.pop(mid, None) is not None:
                n += 1
        return n

    async def get_snapshot(self, user_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.snapshots.get(user_id, {}))

    async def put_snapshot(self, user_id: str, snapshot: dict[str, Any]) -> None:
        self.snapshots[user_id] = copy.deepcopy(snapshot)

    async def append_event(self, op: MemoryOp) -> None:
        self.events.append(op.model_copy(deep=True))

    async def list_events(self, user_id: str, limit: int = 50) -> list[MemoryOp]:
        return [e for e in self.events if e.user_id == user_id][-limit:]

    # pending questions -------------------------------------------------
    async def insert_question(self, q: PendingQuestion) -> None:
        self.questions[q.id] = q.model_copy(deep=True)

    async def update_question(self, qid: str, fields: dict[str, Any]) -> None:
        self.questions[qid] = _merge(self.questions[qid], fields)

    async def open_questions(self, user_id: str) -> list[PendingQuestion]:
        return [q.model_copy() for q in self.questions.values() if q.user_id == user_id and q.status == "open"]

    # documents ---------------------------------------------------------
    async def put_document(self, user_id: str, kind: str, name: str, data: bytes, text: str) -> str:
        doc_id = new_id("doc")
        self.documents[doc_id] = {"id": doc_id, "user_id": user_id, "kind": kind, "name": name, "data": data, "text": text}
        return doc_id

    async def get_document(self, doc_id: str) -> dict[str, Any] | None:
        return copy.deepcopy(self.documents.get(doc_id))

    # companies / jobs / matches ---------------------------------------
    async def upsert_company(self, company: Company) -> tuple[Company, bool]:
        for c in self.companies.values():
            if c.user_id == company.user_id and c.domain == company.domain:
                return c.model_copy(deep=True), False
        self.companies[company.id] = company.model_copy(deep=True)
        return company, True

    async def update_company(self, company_id: str, fields: dict[str, Any]) -> None:
        self.companies[company_id] = _merge(self.companies[company_id], fields)

    async def get_company(self, company_id: str) -> Company | None:
        c = self.companies.get(company_id)
        return c.model_copy(deep=True) if c else None

    async def list_companies(self, user_id: str) -> list[Company]:
        return [c.model_copy(deep=True) for c in self.companies.values() if c.user_id == user_id]

    async def delete_company(self, company_id: str) -> None:
        self.companies.pop(company_id, None)

    async def delete_jobs_for_company(self, company_id: str) -> list[str]:
        ids = [jid for jid, j in self.jobs.items() if j.company_id == company_id]
        for jid in ids:
            del self.jobs[jid]
        return ids

    async def delete_matches_for_jobs(self, user_id: str, job_ids: list[str]) -> list[str]:
        wanted = set(job_ids)
        ids = [mid for mid, m in self.matches.items() if m.user_id == user_id and m.job_id in wanted]
        for mid in ids:
            del self.matches[mid]
        return ids

    async def delete_outbox_for_matches(self, user_id: str, match_ids: list[str]) -> int:
        wanted = set(match_ids)
        doomed = [
            oid for oid, o in self.outbox.items()
            if o["user_id"] == user_id and not o["sent"]
            and any(b.data.split(":")[-1] in wanted for row in o["msg"].buttons for b in row)
        ]
        for oid in doomed:
            del self.outbox[oid]
        return len(doomed)

    async def get_job_by_hash(self, user_id: str, job_hash: str) -> JobPosting | None:
        for j in self.jobs.values():
            if j.user_id == user_id and j.hash == job_hash:
                return j.model_copy(deep=True)
        return None

    async def insert_job(self, job: JobPosting) -> None:
        self.jobs[job.id] = job.model_copy(deep=True)

    async def update_job(self, job_id: str, fields: dict[str, Any]) -> None:
        self.jobs[job_id] = _merge(self.jobs[job_id], fields)

    async def get_job(self, job_id: str) -> JobPosting | None:
        j = self.jobs.get(job_id)
        return j.model_copy(deep=True) if j else None

    async def list_jobs(self, company_id: str, status: str | None = "open") -> list[JobPosting]:
        return [
            j.model_copy(deep=True) for j in self.jobs.values()
            if j.company_id == company_id and (status is None or j.status == status)
        ]

    async def upsert_match(self, match: Match) -> None:
        for mid, m in list(self.matches.items()):
            if m.user_id == match.user_id and m.job_id == match.job_id:
                self.matches[mid] = match.model_copy(update={"id": mid})
                return
        self.matches[match.id] = match.model_copy(deep=True)

    async def get_match_for_job(self, user_id: str, job_id: str) -> Match | None:
        for m in self.matches.values():
            if m.user_id == user_id and m.job_id == job_id:
                return m.model_copy(deep=True)
        return None

    async def update_match(self, match_id: str, fields: dict[str, Any]) -> None:
        self.matches[match_id] = _merge(self.matches[match_id], fields)

    async def list_matches(self, user_id: str, statuses: tuple[str, ...]) -> list[Match]:
        return [m.model_copy(deep=True) for m in self.matches.values() if m.user_id == user_id and m.status in statuses]

    # outbox ------------------------------------------------------------
    async def add_outbox(self, user_id: str, msg: OutboundMessage, send_after: datetime) -> None:
        oid = new_id("out")
        self.outbox[oid] = {"id": oid, "user_id": user_id, "msg": msg.model_copy(deep=True), "send_after": send_after, "sent": False}

    async def due_outbox(self, now: datetime) -> list[tuple[str, str, OutboundMessage]]:
        due = [o for o in self.outbox.values() if not o["sent"] and o["send_after"] <= now]
        due.sort(key=lambda o: o["send_after"])
        return [(o["id"], o["user_id"], o["msg"]) for o in due]

    async def mark_outbox_sent(self, outbox_id: str) -> None:
        self.outbox[outbox_id]["sent"] = True

    # llm usage ---------------------------------------------------------
    async def record_llm_usage(self, entry: dict[str, Any]) -> None:
        self.llm_usage.append(dict(entry))

    async def llm_spend_since(self, since: datetime) -> float:
        return sum(e.get("usd", 0.0) for e in self.llm_usage if e["at"] >= since)

    async def llm_usage_since(self, since: datetime) -> list[dict[str, Any]]:
        return [dict(e) for e in self.llm_usage if e["at"] >= since]
