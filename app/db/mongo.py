"""MongoDB Atlas implementation of the Store (PyMongo's native async client).

Sensitive memory values (S2/S3) are encrypted before they leave the process,
in both the ``memories`` and ``profile_snapshot`` collections.
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from app.models.common import new_id
from app.models.jobs import Company, JobPosting, Match
from app.models.memory import Memory, MemoryOp, MemoryStatus, MemoryType, PendingQuestion
from app.models.messages import OutboundMessage

from .crypto import FieldCipher
from .store import User

SENSITIVE = {"S2", "S3"}
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024


def _plain(value: Any) -> Any:
    """Convert enums (recursively) to their values so BSON can store them."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _doc(model) -> dict[str, Any]:
    d = _plain(model.model_dump(mode="python"))
    d["_id"] = d.pop("id")
    return d


def _model(cls, doc: dict[str, Any] | None):
    if doc is None:
        return None
    d = dict(doc)
    d["id"] = d.pop("_id")
    return cls.model_validate(d)


class MongoStore:
    def __init__(self, uri: str, db_name: str, cipher: FieldCipher) -> None:
        from pymongo import AsyncMongoClient  # lazy import

        self.client = AsyncMongoClient(uri, tz_aware=True)
        self.db = self.client[db_name]
        self.cipher = cipher

    async def init_indexes(self) -> None:
        db = self.db
        await db.users.create_index([("channel", 1), ("external_id", 1)], unique=True)
        await db.memories.create_index([("user_id", 1), ("key", 1), ("status", 1)])
        await db.memories.create_index([("user_id", 1), ("type", 1), ("status", 1)])
        await db.memory_events.create_index([("user_id", 1), ("at", -1)])
        await db.pending_questions.create_index([("user_id", 1), ("status", 1)])
        await db.companies.create_index([("user_id", 1), ("domain", 1)], unique=True)
        await db.jobs.create_index([("user_id", 1), ("hash", 1)], unique=True)
        await db.jobs.create_index([("company_id", 1), ("status", 1)])
        await db.matches.create_index([("user_id", 1), ("job_id", 1)], unique=True)
        await db.matches.create_index([("user_id", 1), ("status", 1)])
        await db.outbox.create_index([("sent", 1), ("send_after", 1)])
        await db.llm_usage.create_index([("at", -1)])

    async def ping(self) -> None:
        await self.client.admin.command("ping")

    # encryption helpers --------------------------------------------------
    def _enc_memory(self, d: dict[str, Any]) -> dict[str, Any]:
        if d.get("sensitivity") in SENSITIVE:
            d["value"] = self.cipher.encrypt(d.get("value"))
            d["text"] = self.cipher.encrypt(d.get("text"))
        return d

    def _dec_memory(self, d: dict[str, Any] | None) -> dict[str, Any] | None:
        if d is not None and d.get("sensitivity") in SENSITIVE:
            d["value"] = self.cipher.decrypt(d.get("value"))
            d["text"] = self.cipher.decrypt(d.get("text"))
        return d

    # users -----------------------------------------------------------------
    async def get_or_create_user(self, channel: str, external_id: str) -> User:
        doc = await self.db.users.find_one({"channel": channel, "external_id": external_id})
        if doc is None:
            doc = {"_id": new_id("usr"), "channel": channel, "external_id": external_id,
                   "onboarding": "new", "mode": "review", "paused": False}
            await self.db.users.insert_one(doc)
        return self._user(doc)

    @staticmethod
    def _user(doc: dict[str, Any]) -> User:
        d = dict(doc)
        d["id"] = d.pop("_id")
        return User(d)

    async def get_user(self, user_id: str) -> User | None:
        doc = await self.db.users.find_one({"_id": user_id})
        return self._user(doc) if doc else None

    async def update_user(self, user_id: str, fields: dict[str, Any]) -> None:
        await self.db.users.update_one({"_id": user_id}, {"$set": _plain(fields)})

    async def list_users(self) -> list[User]:
        return [self._user(d) async for d in self.db.users.find({})]

    # memories --------------------------------------------------------------
    async def insert_memory(self, memory: Memory) -> None:
        await self.db.memories.insert_one(self._enc_memory(_doc(memory)))

    async def update_memory(self, memory_id: str, fields: dict[str, Any]) -> None:
        fields = _plain(fields)
        if "value" in fields or "text" in fields:
            current = await self.db.memories.find_one({"_id": memory_id}, {"sensitivity": 1})
            if current and current.get("sensitivity") in SENSITIVE:
                for f in ("value", "text"):
                    if f in fields:
                        fields[f] = self.cipher.encrypt(fields[f])
        await self.db.memories.update_one({"_id": memory_id}, {"$set": fields})

    async def get_memory(self, memory_id: str) -> Memory | None:
        return _model(Memory, self._dec_memory(await self.db.memories.find_one({"_id": memory_id})))

    async def find_memories(self, user_id, *, key=None, type=None, statuses=None, scope_key=None) -> list[Memory]:
        q: dict[str, Any] = {"user_id": user_id}
        if key is not None:
            q["key"] = key
        if type is not None:
            q["type"] = MemoryType(type).value
        if statuses is not None:
            q["status"] = {"$in": [MemoryStatus(s).value for s in statuses]}
        out = []
        async for d in self.db.memories.find(q).sort("recorded_at", 1):
            m = _model(Memory, self._dec_memory(d))
            if scope_key is None or m.scope.key() == scope_key:
                out.append(m)
        return out

    async def delete_memories(self, memory_ids: list[str]) -> int:
        if not memory_ids:
            return 0
        res = await self.db.memories.delete_many({"_id": {"$in": memory_ids}})
        return res.deleted_count

    async def get_snapshot(self, user_id: str) -> dict[str, Any]:
        doc = await self.db.profile_snapshot.find_one({"_id": user_id})
        if not doc:
            return {}
        doc["facts"] = {k.replace(":", "."): v for k, v in doc.get("facts", {}).items()}
        for scopes in doc.get("facts", {}).values():
            for entry in scopes.values():
                if entry.get("sensitivity") in SENSITIVE:
                    entry["value"] = self.cipher.decrypt(entry["value"])
        doc.pop("_id", None)
        return doc

    async def put_snapshot(self, user_id: str, snapshot: dict[str, Any]) -> None:
        import copy

        snap = copy.deepcopy(snapshot)
        for scopes in snap.get("facts", {}).values():
            for entry in scopes.values():
                if entry.get("sensitivity") in SENSITIVE:
                    entry["value"] = self.cipher.encrypt(entry["value"])
        # dotted keys are not allowed in Mongo field names; store keys with ":" instead of "."
        snap["facts"] = {k.replace(".", ":"): v for k, v in snap.get("facts", {}).items()}
        await self.db.profile_snapshot.replace_one({"_id": user_id}, snap, upsert=True)

    async def append_event(self, op: MemoryOp) -> None:
        await self.db.memory_events.insert_one(_doc(op))

    async def list_events(self, user_id: str, limit: int = 50) -> list[MemoryOp]:
        docs = [d async for d in self.db.memory_events.find({"user_id": user_id}).sort("at", -1).limit(limit)]
        return [_model(MemoryOp, d) for d in reversed(docs)]

    # pending questions --------------------------------------------------------
    async def insert_question(self, q: PendingQuestion) -> None:
        await self.db.pending_questions.insert_one(_doc(q))

    async def update_question(self, qid: str, fields: dict[str, Any]) -> None:
        await self.db.pending_questions.update_one({"_id": qid}, {"$set": _plain(fields)})

    async def open_questions(self, user_id: str) -> list[PendingQuestion]:
        return [_model(PendingQuestion, d) async for d in self.db.pending_questions.find({"user_id": user_id, "status": "open"})]

    # documents ----------------------------------------------------------------
    async def put_document(self, user_id: str, kind: str, name: str, data: bytes, text: str) -> str:
        if len(data) > MAX_DOCUMENT_BYTES:
            raise ValueError("File is larger than 10 MB")
        doc_id = new_id("doc")
        await self.db.documents.insert_one({"_id": doc_id, "user_id": user_id, "kind": kind, "name": name, "data": data, "text": text})
        return doc_id

    async def get_document(self, doc_id: str) -> dict[str, Any] | None:
        d = await self.db.documents.find_one({"_id": doc_id})
        if d:
            d["id"] = d.pop("_id")
        return d

    # companies / jobs / matches ---------------------------------------------------
    async def upsert_company(self, company: Company) -> tuple[Company, bool]:
        existing = await self.db.companies.find_one({"user_id": company.user_id, "domain": company.domain})
        if existing:
            return _model(Company, existing), False
        await self.db.companies.insert_one(_doc(company))
        return company, True

    async def update_company(self, company_id: str, fields: dict[str, Any]) -> None:
        await self.db.companies.update_one({"_id": company_id}, {"$set": _plain(fields)})

    async def get_company(self, company_id: str) -> Company | None:
        return _model(Company, await self.db.companies.find_one({"_id": company_id}))

    async def list_companies(self, user_id: str) -> list[Company]:
        return [_model(Company, d) async for d in self.db.companies.find({"user_id": user_id})]

    async def delete_company(self, company_id: str) -> None:
        await self.db.companies.delete_one({"_id": company_id})

    async def delete_jobs_for_company(self, company_id: str) -> list[str]:
        ids = [d["_id"] async for d in self.db.jobs.find({"company_id": company_id}, {"_id": 1})]
        if ids:
            await self.db.jobs.delete_many({"_id": {"$in": ids}})
        return ids

    async def delete_matches_for_jobs(self, user_id: str, job_ids: list[str]) -> list[str]:
        if not job_ids:
            return []
        q = {"user_id": user_id, "job_id": {"$in": job_ids}}
        ids = [d["_id"] async for d in self.db.matches.find(q, {"_id": 1})]
        await self.db.matches.delete_many(q)
        return ids

    async def delete_outbox_for_matches(self, user_id: str, match_ids: list[str]) -> int:
        if not match_ids:
            return 0
        wanted = set(match_ids)
        doomed = []
        async for d in self.db.outbox.find({"user_id": user_id, "sent": False}):
            buttons = [b for row in d.get("msg", {}).get("buttons", []) for b in row]
            if any(str(b.get("data", "")).split(":")[-1] in wanted for b in buttons):
                doomed.append(d["_id"])
        if doomed:
            await self.db.outbox.delete_many({"_id": {"$in": doomed}})
        return len(doomed)

    async def get_job_by_hash(self, user_id: str, job_hash: str) -> JobPosting | None:
        return _model(JobPosting, await self.db.jobs.find_one({"user_id": user_id, "hash": job_hash}))

    async def insert_job(self, job: JobPosting) -> None:
        await self.db.jobs.insert_one(_doc(job))

    async def update_job(self, job_id: str, fields: dict[str, Any]) -> None:
        await self.db.jobs.update_one({"_id": job_id}, {"$set": _plain(fields)})

    async def get_job(self, job_id: str) -> JobPosting | None:
        return _model(JobPosting, await self.db.jobs.find_one({"_id": job_id}))

    async def list_jobs(self, company_id: str, status: str | None = "open") -> list[JobPosting]:
        q: dict[str, Any] = {"company_id": company_id}
        if status is not None:
            q["status"] = status
        return [_model(JobPosting, d) async for d in self.db.jobs.find(q)]

    async def upsert_match(self, match: Match) -> None:
        d = _doc(match)
        _id = d.pop("_id")
        await self.db.matches.update_one(
            {"user_id": match.user_id, "job_id": match.job_id},
            {"$set": d, "$setOnInsert": {"_id": _id}},
            upsert=True,
        )

    async def get_match_for_job(self, user_id: str, job_id: str) -> Match | None:
        return _model(Match, await self.db.matches.find_one({"user_id": user_id, "job_id": job_id}))

    async def update_match(self, match_id: str, fields: dict[str, Any]) -> None:
        await self.db.matches.update_one({"_id": match_id}, {"$set": _plain(fields)})

    async def list_matches(self, user_id: str, statuses: tuple[str, ...]) -> list[Match]:
        return [_model(Match, d) async for d in self.db.matches.find({"user_id": user_id, "status": {"$in": list(statuses)}})]

    # outbox ------------------------------------------------------------------
    async def add_outbox(self, user_id: str, msg: OutboundMessage, send_after: datetime) -> None:
        await self.db.outbox.insert_one({"_id": new_id("out"), "user_id": user_id, "msg": msg.model_dump(mode="json"), "send_after": send_after, "sent": False})

    async def due_outbox(self, now: datetime) -> list[tuple[str, str, OutboundMessage]]:
        cur = self.db.outbox.find({"sent": False, "send_after": {"$lte": now}}).sort("send_after", 1)
        return [(d["_id"], d["user_id"], OutboundMessage.model_validate(d["msg"])) async for d in cur]

    async def mark_outbox_sent(self, outbox_id: str) -> None:
        await self.db.outbox.update_one({"_id": outbox_id}, {"$set": {"sent": True}})

    # llm usage ------------------------------------------------------------------
    async def record_llm_usage(self, entry: dict[str, Any]) -> None:
        await self.db.llm_usage.insert_one(dict(entry))

    async def llm_usage_since(self, since: datetime) -> list[dict[str, Any]]:
        cur = self.db.llm_usage.find({"at": {"$gte": since}}, {"_id": 0})
        return [d async for d in cur]

    async def llm_spend_since(self, since: datetime) -> float:
        pipeline = [{"$match": {"at": {"$gte": since}}}, {"$group": {"_id": None, "usd": {"$sum": "$usd"}}}]
        async for row in await self.db.llm_usage.aggregate(pipeline):
            return float(row["usd"])
        return 0.0
