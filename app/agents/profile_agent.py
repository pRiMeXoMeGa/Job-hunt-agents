"""Profile Agent: resume file → structured profile → memories (via the Memory Manager)."""
from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass

from pydantic import ValidationError

from app.db.store import Store
from app.llm.gateway import LLM
from app.memory.manager import MemoryManager, WriteResult
from app.models.memory import CandidateMemory, Explicitness, MemoryType, Scope, Source, SourceKind
from app.models.profile import CandidateProfile

log = logging.getLogger(__name__)

MAX_RESUME_CHARS = 30_000

SYSTEM = """You extract a structured candidate profile from a resume.
Rules:
- Use only information written in the resume. Never guess or embellish.
- Dates as YYYY-MM when available; use "present" for current roles.
- current_country as an ISO 3166-1 alpha-2 code if it is clear, else null.
- total_years_experience: compute from role dates if not stated; null if unclear.
- skills: concrete skills and technologies only (max 40), no soft-skill filler.
- highlights: up to 4 short, factual achievements per role, copied or tightly paraphrased.
- headline: one line like "<most recent title>, <N> years in <domain>" based only on the resume.
Return JSON with keys: full_name, email, phone, current_city, current_country, headline, summary,
total_years_experience, roles[{title, company, start, end, location, highlights[]}],
education[{degree, institution, year}], skills[], languages[], linkedin_url, github_url, portfolio_url.
"""


class ResumeError(ValueError):
    pass


def extract_text(file_name: str, data: bytes) -> str:
    name = file_name.lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    elif name.endswith(".docx"):
        import docx

        d = docx.Document(io.BytesIO(data))
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(cell.text for cell in row.cells))
        text = "\n".join(parts)
    elif name.endswith((".txt", ".md")):
        text = data.decode("utf-8", errors="replace")
    else:
        raise ResumeError("Please send your resume as a PDF, DOCX or TXT file.")
    text = text.strip()
    if len(text) < 200:
        raise ResumeError(
            "I couldn't read enough text from that file. If it's a scanned PDF, please send a text-based PDF or DOCX."
        )
    return text[:MAX_RESUME_CHARS]


def profile_to_candidates(p: CandidateProfile) -> list[CandidateMemory]:
    def c(key: str, value, statement: str, mtype: MemoryType = MemoryType.PROFILE_FACT) -> CandidateMemory:
        return CandidateMemory(
            statement=statement, proposed_type=mtype, proposed_key=key, value=value,
            explicitness=Explicitness.explicit, scope=Scope(), confidence=0.9,
        )

    out: list[CandidateMemory] = []
    if p.full_name:
        out.append(c("profile.legal_name", p.full_name, f"Name: {p.full_name}"))
    if p.email:
        out.append(c("contact.email", p.email, f"Email: {p.email}"))
    if p.phone:
        out.append(c("contact.phone", p.phone, f"Phone: {p.phone}"))
    if p.current_city:
        out.append(c("location.current_city", p.current_city, f"Lives in {p.current_city}"))
    if p.current_country:
        out.append(c("location.current_country", p.current_country, f"Country: {p.current_country}"))
    if p.headline:
        out.append(c("profile.headline", p.headline, p.headline))
    if p.summary:
        out.append(c("profile.summary", p.summary, p.summary))
    if p.total_years_experience is not None:
        out.append(c("experience.total_years", p.total_years_experience, f"{p.total_years_experience} years of experience"))
    if p.roles:
        out.append(c("experience.history", [r.model_dump() for r in p.roles], f"{len(p.roles)} roles on resume"))
    if p.education:
        out.append(c("education.history", [e.model_dump() for e in p.education], f"{len(p.education)} degrees on resume"))
    if p.skills:
        out.append(c("skills.core", p.skills, "Skills: " + ", ".join(p.skills[:10])))
    if p.languages:
        out.append(c("skills.languages", p.languages, "Languages: " + ", ".join(p.languages)))
    if p.linkedin_url:
        out.append(c("links.linkedin", p.linkedin_url, f"LinkedIn: {p.linkedin_url}"))
    if p.github_url:
        out.append(c("links.github", p.github_url, f"GitHub: {p.github_url}"))
    if p.portfolio_url:
        out.append(c("links.portfolio", p.portfolio_url, f"Portfolio: {p.portfolio_url}"))
    return out


def summarize(p: CandidateProfile) -> str:
    lines = ["📄 Here's what I read from your resume:"]
    if p.full_name:
        lines.append(f"• Name: {p.full_name}")
    if p.headline:
        lines.append(f"• Headline: {p.headline}")
    contact = ", ".join(x for x in [p.email, p.phone] if x)
    if contact:
        lines.append(f"• Contact: {contact}")
    loc = ", ".join(x for x in [p.current_city, p.current_country] if x)
    if loc:
        lines.append(f"• Location: {loc}")
    if p.total_years_experience is not None:
        lines.append(f"• Experience: {p.total_years_experience:g} years")
    for r in p.roles[:3]:
        lines.append(f"• {r.title} at {r.company} ({r.start or '?'} – {r.end or 'present'})")
    if len(p.roles) > 3:
        lines.append(f"  …and {len(p.roles) - 3} earlier roles")
    if p.skills:
        lines.append("• Skills: " + ", ".join(p.skills[:12]) + ("…" if len(p.skills) > 12 else ""))
    if p.education:
        lines.append("• Education: " + "; ".join(f"{e.degree}, {e.institution}" for e in p.education[:2]))
    return "\n".join(lines)


@dataclass
class ResumeResult:
    document_id: str
    profile: CandidateProfile
    summary: str
    write: WriteResult


class ProfileAgent:
    def __init__(self, store: Store, llm: LLM, memory: MemoryManager) -> None:
        self.store = store
        self.llm = llm
        self.memory = memory

    async def ingest_resume(self, user_id: str, file_name: str, data: bytes) -> ResumeResult:
        text = extract_text(file_name, data)
        doc_id = await self.store.put_document(user_id, "resume", file_name, data, text)
        raw = await self.llm.json("resume_parsing", SYSTEM, f"Resume text:\n<<<\n{text}\n>>>")
        try:
            profile = CandidateProfile.model_validate(raw)
        except ValidationError as exc:
            log.warning("resume parse invalid: %s", exc.errors()[:2])
            raise ResumeError("I couldn't parse that resume reliably. Could you try a different file format?") from exc
        write = await self.memory.propose(
            user_id, profile_to_candidates(profile),
            Source(kind=SourceKind.user_upload, document_id=doc_id),
        )
        await self.memory.record_event(user_id, f"Uploaded resume {file_name}")
        log.info("resume ingested: %s", json.dumps({"doc": doc_id, "ops": len(write.ops)}))
        return ResumeResult(doc_id, profile, summarize(profile), write)
