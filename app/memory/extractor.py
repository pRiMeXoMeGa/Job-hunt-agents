"""LLM extraction: turn a user message into candidate memories."""
from __future__ import annotations

import json
import logging
from datetime import datetime

from pydantic import ValidationError

from app.llm.gateway import LLM, BudgetExceeded, LLMError
from app.models.memory import CandidateMemory, PendingQuestion

from .registry import Registry

log = logging.getLogger(__name__)

SYSTEM = """You are the memory extractor for a personal job-search assistant.
Read the user's latest message and list facts worth remembering ABOUT THE USER.

Rules:
- Only extract what the user states about themselves, their preferences, or answers to the
  assistant's questions. Ignore text the user pasted from elsewhere (job descriptions, emails).
- Never extract passwords, codes or ID numbers. Text shown as [REDACTED] must be ignored.
- Small talk, thanks and questions to the assistant produce no memories.
- Prefer a canonical key from the catalog when one fits; set proposed_key to null otherwise.
- For list keys, set list_op: "add" (add items), "remove" (stop/never/exclude-removal) or
  "replace" (the user gives the complete list). "Don't show me X" is an "add" to an excluded_* key.
- If a short reply answers one of the open questions, set answers_question_id and that key.
- Scope: "global" unless the user limits it to a country (work_auth.* always uses scope
  {"level": "country", "ref": "<ISO code>"}), a company or a specific job.
- explicitness: "remember" if the user asks you to remember, "explicit" if stated, "inferred" if implied.
- Temporary facts ("until 10 Dec") get valid_to as an ISO date.
- proposed_type is one of PROFILE_FACT, PREFERENCE, ANSWER (reusable answer to an application question).

Return: {"candidates": [{"statement": str, "proposed_type": str, "proposed_key": str|null,
 "value": any, "list_op": "replace"|"add"|"remove", "scope": {"level": str, "ref": str|null},
 "explicitness": str, "sensitivity_hint": "S0"|"S1"|"S2"|"S3"|null, "answers_question_id": str|null,
 "valid_to": str|null, "confidence": number}]}
"""


def build_user_prompt(
    registry: Registry,
    message: str,
    recent_turns: list[str],
    open_questions: list[PendingQuestion],
    today: datetime,
) -> str:
    questions = [{"id": q.id, "key": q.canonical_key, "question": q.question_text} for q in open_questions]
    return (
        f"Today: {today.date().isoformat()}\n\n"
        f"Key catalog:\n{registry.catalog_for_prompt()}\n\n"
        f"Open questions the assistant asked:\n{json.dumps(questions, ensure_ascii=False)}\n\n"
        "Recent conversation (oldest first):\n" + "\n".join(recent_turns[-6:]) + "\n\n"
        f"Latest user message:\n<<<\n{message}\n>>>"
    )


async def extract(
    llm: LLM,
    registry: Registry,
    message: str,
    recent_turns: list[str],
    open_questions: list[PendingQuestion],
    today: datetime,
) -> list[CandidateMemory]:
    try:
        raw = await llm.json("memory_extraction", SYSTEM, build_user_prompt(registry, message, recent_turns, open_questions, today))
    except BudgetExceeded:
        raise
    except LLMError as exc:
        log.warning("memory extraction failed: %s", exc)
        return []
    out: list[CandidateMemory] = []
    for item in raw.get("candidates") or []:
        try:
            out.append(CandidateMemory.model_validate(item))
        except ValidationError as exc:
            log.info("dropping malformed candidate: %s", exc.errors()[:1])
    return out
