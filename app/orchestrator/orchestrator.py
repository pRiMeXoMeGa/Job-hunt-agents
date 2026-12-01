"""Orchestrator: entry point for every message and button tap.

Phase 1 routes with deterministic rules (commands, buttons, attachments, URLs);
everything else goes through the Memory Manager. LangGraph arrives in Phase 2,
where the application workflow needs pause/resume for approvals.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import timedelta

from app.agents.concierge import Concierge, job_details, skip_reason_prompt, SKIP_REASONS
from app.agents.discovery.agent import DiscoveryAgent
from app.agents.discovery.ats import detect, domain_of
from app.agents.matching.agent import MatchingAgent
from app.agents.matching.filters import title_relevant
from app.agents.profile_agent import ProfileAgent, ResumeError
from app.db.store import Store, User
from app.llm.gateway import BudgetExceeded, LLMError
from app.memory.manager import MemoryManager, WriteResult
from app.models.common import utcnow
from app.models.jobs import Company
from app.models.memory import PendingQuestion
from app.models.messages import Button, InboundMessage, OutboundMessage

from app.llm.usage import cost_report, run_line, summarize, track_run

from .companies import looks_like_careers_url, parse_company_lines

log = logging.getLogger(__name__)

QUESTIONS_PER_BATCH = 4

HELP = """Here's what I can do:

📄 Send your resume (PDF/DOCX) and I'll build your profile.
🏢 Send companies, one per line: Careem - https://careers.careem.com
   (or /add followed by the list)
🎯 I scan each company every 24 h and send you new roles (posted in the last few days) that fit.

Commands
/profile: what I know about your background
/memory: everything I remember (sensitive values hidden)
/memory show salary: reveal one area
/forget <thing>: delete something I remember
/export: download all your memory as JSON
/companies: tracked companies
/forgetcompany <name>: stop tracking a company and delete all its jobs and history
/forgetcompanies: do that for every company
/scan: re-scan all companies now
/matches: recent matches · /shortlist: roles you marked Apply
/maxage 3: only show roles posted in the last 3 days
/cost: AI spend today and this month
/pause · /resume: stop or restart scanning and notifications
/help: this message

Just chat normally to tell me things ("my notice period is 30 days", "no sales roles")."""


@dataclass
class Turns:
    by_user: dict[str, deque[str]] = field(default_factory=lambda: defaultdict(lambda: deque(maxlen=8)))

    def add(self, user_id: str, who: str, text: str) -> None:
        self.by_user[user_id].append(f"{who}: {text[:500]}")

    def get(self, user_id: str) -> list[str]:
        return list(self.by_user[user_id])


class Orchestrator:
    def __init__(
        self,
        store: Store,
        memory: MemoryManager,
        concierge: Concierge,
        profile_agent: ProfileAgent,
        discovery: DiscoveryAgent,
        matching: MatchingAgent,
        *,
        rescan_hours: int = 24,
        max_job_age_days: int = 3,
        monthly_budget_usd: float = 30.0,
        show_run_cost: bool = True,
    ) -> None:
        self.store = store
        self.memory = memory
        self.concierge = concierge
        self.profile_agent = profile_agent
        self.discovery = discovery
        self.matching = matching
        self.rescan_hours = rescan_hours
        self.max_job_age_days = max_job_age_days
        self.monthly_budget_usd = monthly_budget_usd
        self.show_run_cost = show_run_cost
        self.turns = Turns()
        self._background: set[asyncio.Task] = set()
        self._scan_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ------------------------------------------------------------------ helpers
    async def _say(self, user: User, text: str, buttons: list[list[Button]] | None = None) -> None:
        self.turns.add(user.id, "assistant", text)
        await self.concierge.reply(user, OutboundMessage(text=text, buttons=buttons or []))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)

        def done(t: asyncio.Task) -> None:
            self._background.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("background task failed", exc_info=t.exception())

        task.add_done_callback(done)
        return task

    async def wait_background(self) -> None:
        """Tests: wait for spawned work (scans) to finish."""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)

    # ------------------------------------------------------------------ entry point
    async def handle(self, msg: InboundMessage) -> None:
        user = await self.store.get_or_create_user(msg.channel, msg.external_user_id)
        try:
            if msg.callback_data:
                await self._on_button(user, msg.callback_data)
            elif msg.attachments:
                await self._on_file(user, msg)
            elif msg.text.strip().startswith("/"):
                await self._on_command(user, msg)
            else:
                await self._on_text(user, msg)
        except BudgetExceeded as exc:
            await self._say(user, f"⚠️ {exc} I've paused AI features until next month or until you raise LLM_MONTHLY_BUDGET_USD.")
        except LLMError:
            log.exception("LLM failure")
            await self._say(user, "⚠️ The AI model didn't respond properly. Please try again in a minute.")

    # ------------------------------------------------------------------ files
    async def _on_file(self, user: User, msg: InboundMessage) -> None:
        att = msg.attachments[0]
        await self._say(user, "📄 Reading your resume…")
        with track_run() as run:
            try:
                res = await self.profile_agent.ingest_resume(user.id, att.file_name, att.data)
            except ResumeError as exc:
                await self._say(user, f"⚠️ {exc}")
                return
        await self.store.update_user(user.id, {"onboarding": "confirm_resume"})
        text = res.summary + "\n\nDid I get that right?"
        if self.show_run_cost:
            text += "\n\n" + run_line(run, "resume")
        await self._say(user, text, [[Button(label="✅ Looks right", data="res_ok"), Button(label="✏️ Fix something", data="res_fix")]])
        await self._report_write(user, res.write, quiet_receipts=True)

    # ------------------------------------------------------------------ text
    async def _on_text(self, user: User, msg: InboundMessage) -> None:
        text = msg.text.strip()
        self.turns.add(user.id, "user", text)
        lines = parse_company_lines(text)
        if lines and all(looks_like_careers_url(l.url) for l in lines):
            await self._add_companies(user, lines)
            return
        result = await self.memory.observe(
            user.id, text, message_id=msg.message_id, channel=msg.channel, recent_turns=self.turns.get(user.id)[:-1],
        )
        handled = await self._report_write(user, result)
        if user.get("onboarding") in ("questions", "confirm_resume"):
            await self._continue_onboarding(user, just_answered=bool(result.answered_question_ids or result.receipts or result.ops))
        elif not handled:
            if user.get("onboarding") in ("new", None):
                await self._welcome(user)
            else:
                await self._say(user, "Noted 👍 (send /help to see what I can do)")

    async def _report_write(self, user: User, result: WriteResult, *, quiet_receipts: bool = False) -> bool:
        """Tell the user what happened to their information. Returns True if anything was said."""
        said = False
        if result.secret_kinds:
            await self._say(user, "🔒 That looked like a password or code. I did not save it, and it was removed before any AI model saw it. "
                                  "Never send passwords here; logins for job sites will get a secure vault in Phase 2.")
            said = True
        for c in result.conflicts:
            await self._say(
                user,
                f"You previously told me {c.label} = {c.old_display}. Update it to {c.new_display}?",
                [[Button(label="✅ Yes, update", data=f"cfm:y:{c.pending_memory_id}"), Button(label="❌ No, keep old", data=f"cfm:n:{c.pending_memory_id}")]],
            )
            said = True
        for r in result.rejected:
            await self._say(user, f"⚠️ {r}")
            said = True
        if not quiet_receipts:
            for text, mem_id in zip(result.receipts, result.receipt_memory_ids):
                await self._say(user, text, [[Button(label="↩️ Undo", data=f"undo:{mem_id}")]])
                said = True
        return said

    # ------------------------------------------------------------------ onboarding
    async def _welcome(self, user: User) -> None:
        await self.store.update_user(user.id, {"onboarding": "awaiting_resume"})
        await self._say(user, "👋 Hi! I'm your job-hunt assistant.\n\nStep 1: send me your resume as a PDF or DOCX file. "
                              "I'll read it, then ask a few quick questions (notice period, salary expectations, target roles…).\n\n"
                              "Send /help any time.")

    async def _continue_onboarding(self, user: User, *, just_answered: bool = False) -> None:
        missing = await self.memory.missing_required(user.id)
        if not missing:
            if user.get("onboarding") != "done":
                await self.store.update_user(user.id, {"onboarding": "done"})
                user["onboarding"] = "done"
                waiting = [c.id for c in await self.store.list_companies(user.id) if c.last_scan_at is None]
                if waiting:
                    await self._say(user, f"✅ Your profile is ready! Scanning the {len(waiting)} companies you sent earlier…")
                    self._spawn(self.scan_companies(user, waiting))
                else:
                    await self._say(user, "✅ Your profile is ready!\n\nNow send me companies you're interested in, one per line, e.g.\n"
                                          "Careem - https://careers.careem.com\nStripe - https://stripe.com/jobs")
            return
        await self.store.update_user(user.id, {"onboarding": "questions"})
        open_qs = await self.store.open_questions(user.id)
        open_keys = {q.canonical_key for q in open_qs}
        batch = [s for s in missing if s.key not in open_keys][: max(0, QUESTIONS_PER_BATCH - len(open_qs))]
        for spec in batch:
            await self.store.insert_question(PendingQuestion(user_id=user.id, canonical_key=spec.key, question_text=spec.question or spec.description))
        open_qs = await self.store.open_questions(user.id)
        if not open_qs:
            return
        if just_answered and len(open_qs) and not batch:
            # Still waiting on earlier questions: gently re-ask only those.
            lead = "Thanks! Still need:"
        else:
            lead = "A few quick questions (answer in one message or several):"
        numbered = "\n".join(f"{i}. {q.question_text}" for i, q in enumerate(open_qs, 1))
        await self._say(user, f"{lead}\n{numbered}")

    # ------------------------------------------------------------------ buttons
    async def _on_button(self, user: User, data: str) -> None:
        parts = data.split(":")
        kind = parts[0]
        if kind == "res_ok":
            await self._continue_onboarding(user)
        elif kind == "res_fix":
            await self.store.update_user(user.id, {"onboarding": "questions"})
            await self._say(user, "Sure, tell me what to fix, e.g. \"my name is spelled Muhammad\" or \"I have 8 years of experience\".")
        elif kind == "cfm" and len(parts) == 3:
            await self._say(user, await self.memory.confirm(user.id, parts[2], parts[1] == "y"))
        elif kind == "undo" and len(parts) == 2:
            await self._say(user, await self.memory.undo(user.id, parts[1]))
        elif kind == "fco" and len(parts) == 3 and parts[1] in ("y", "ask"):
            company = await self.store.get_company(parts[2])
            if company is None or company.user_id != user.id:
                await self._say(user, "That company is already gone.")
            elif parts[1] == "ask":
                await self._confirm_forget_company(user, company)
            else:
                n = await self.forget_company(user, company)
                await self._say(user, f"🗑 Forgot {company.name}: {n['jobs']} job(s), {n['matches']} match(es), "
                                      f"{n['cards']} pending card(s) and {n['history']} history item(s) deleted.")
        elif kind == "fcall" and len(parts) == 2 and parts[1] == "y":
            companies = await self.store.list_companies(user.id)
            totals = {"jobs": 0, "matches": 0, "cards": 0, "history": 0}
            for company in companies:
                for k, v in (await self.forget_company(user, company)).items():
                    totals[k] += v
            await self._say(user, f"🗑 Forgot all {len(companies)} companies: {totals['jobs']} job(s), "
                                  f"{totals['matches']} match(es), {totals['cards']} pending card(s) and "
                                  f"{totals['history']} history item(s) deleted. Your profile is unchanged.")
        elif kind in ("fco", "fcall"):
            await self._say(user, "Cancelled, nothing deleted.")
        elif kind in ("apply", "skip", "det", "why"):
            await self._on_match_button(user, kind, parts)
        elif kind == "forget_all" and len(parts) == 2 and parts[1] == "y":
            n = await self.memory.forget(user.id, "everything")
            await self.store.update_user(user.id, {"onboarding": "awaiting_resume"})
            await self._say(user, f"🗑 Deleted {n} memories. Send your resume to start again.")
        elif kind == "forget_all":
            await self._say(user, "Kept everything.")
        else:
            await self._say(user, "That button has expired.")

    async def _find_match(self, user: User, match_id: str):
        for m in await self.store.list_matches(user.id, ("new", "notified", "skipped", "shortlisted")):
            if m.id == match_id:
                return m
        return None

    async def _on_match_button(self, user: User, kind: str, parts: list[str]) -> None:
        match = await self._find_match(user, parts[1]) if len(parts) > 1 else None
        if match is None:
            await self._say(user, "I couldn't find that job any more.")
            return
        job = await self.store.get_job(match.job_id)
        if job is None:
            await self._say(user, "I couldn't find that job any more.")
            return
        if kind == "det":
            await self.concierge.reply(user, job_details(job, match, tz=self.concierge.tz))
        elif kind == "apply":
            await self.store.update_match(match.id, {"status": "shortlisted"})
            await self.memory.record_event(user.id, f"Shortlisted {job.title} at {job.company_name}")
            await self._say(user, f"⭐ Saved {job.title} at {job.company_name} to your shortlist.\n"
                                  f"Automatic applying arrives in Phase 2. For now you can apply here: {job.apply_url}")
        elif kind == "skip":
            await self.store.update_match(match.id, {"status": "skipped"})
            await self.concierge.reply(user, skip_reason_prompt(match.id))
        elif kind == "why" and len(parts) == 3:
            reason = dict(SKIP_REASONS).get(parts[2], "Other")
            await self.memory.record_event(user.id, f"Skipped {job.title} at {job.company_name}: {reason}")
            await self._say(user, "Thanks, noted. I'll use this to suggest better filters later.")

    # ------------------------------------------------------------------ commands
    async def _on_command(self, user: User, msg: InboundMessage) -> None:
        cmd, _, arg = msg.text.strip().partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd == "/start":
            if user.get("onboarding") == "done":
                await self._say(user, "Welcome back! Send /help to see what I can do.")
            else:
                await self._welcome(user)
        elif cmd == "/help":
            await self._say(user, HELP)
        elif cmd == "/profile":
            await self._say(user, "👤 *Your profile*\n" + await self.memory.get_profile_block(user.id))
        elif cmd == "/memory":
            reveal = arg[5:].strip() if arg.lower().startswith("show ") else None
            await self._say(user, await self.memory.summary_for_display(user.id, reveal=reveal))
        elif cmd == "/forget":
            await self._forget(user, arg)
        elif cmd == "/export":
            data = await self.memory.export(user.id)
            text = json.dumps(data, indent=1, ensure_ascii=False, default=str)
            await self._say(user, f"📦 {len(data)} memories:\n{text[:3500]}" + ("\n…(truncated)" if len(text) > 3500 else ""))
        elif cmd == "/add":
            lines = parse_company_lines(arg)
            if not lines:
                await self._say(user, "Send /add followed by one company per line, e.g.\n/add Careem - https://careers.careem.com")
            else:
                await self._add_companies(user, lines)
        elif cmd == "/companies":
            await self._list_companies(user)
        elif cmd in ("/forgetcompany", "/remove"):
            await self._ask_forget_company(user, arg)
        elif cmd == "/forgetcompanies":
            companies = await self.store.list_companies(user.id)
            if not companies:
                await self._say(user, "You aren't tracking any companies.")
            else:
                await self._say(
                    user,
                    f"This stops tracking all {len(companies)} companies and permanently deletes their saved jobs, "
                    "match scores, pending job cards and your skip/shortlist history for them. "
                    "Your profile and preferences stay. Are you sure?",
                    [[Button(label="🗑 Yes, delete all", data="fcall:y"), Button(label="Cancel", data="fcall:n")]],
                )
        elif cmd == "/scan":
            companies = await self.store.list_companies(user.id)
            if not companies:
                await self._say(user, "No companies yet. Send me some careers links first.")
            else:
                await self._say(user, f"🔎 Scanning {len(companies)} companies…")
                self._spawn(self.scan_companies(user, [c.id for c in companies]))
        elif cmd == "/matches":
            await self._list_matches(user, ("new", "notified"), "Recent matches")
        elif cmd == "/shortlist":
            await self._list_matches(user, ("shortlisted",), "Your shortlist")
        elif cmd == "/pause":
            await self.store.update_user(user.id, {"paused": True})
            await self._say(user, "⏸ Paused. I won't scan or send matches until you send /resume.")
        elif cmd == "/resume":
            await self.store.update_user(user.id, {"paused": False})
            await self._say(user, "▶️ Resumed.")
        elif cmd == "/cost":
            now = utcnow()
            from zoneinfo import ZoneInfo
            local = now.astimezone(ZoneInfo(self.concierge.tz))
            day_start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(now.tzinfo)
            month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            month = summarize(await self.store.llm_usage_since(month_start))
            today = summarize(await self.store.llm_usage_since(day_start))
            await self._say(user, cost_report(today, month, self.monthly_budget_usd, local))
        elif cmd == "/maxage":
            if arg.isdigit() and 1 <= int(arg) <= 60:
                old, new = self._max_age(user), int(arg)
                await self.store.update_user(user.id, {"max_job_age_days": new})
                user["max_job_age_days"] = new
                companies = await self.store.list_companies(user.id)
                if new > old and companies and user.get("onboarding") == "done":
                    await self._say(user, f"✅ I'll now show roles posted in the last {new} days. "
                                          f"Re-checking your {len(companies)} companies for roles from the extra days…")
                    self._spawn(self.scan_companies(user, [c.id for c in companies]))
                else:
                    await self._say(user, f"✅ I'll only show roles posted in the last {new} days.")
            else:
                await self._say(user, f"Right now I only show roles posted in the last {self._max_age(user)} days. "
                                      "Change it with e.g. /maxage 7 (1–60 days).")
        elif cmd == "/mode":
            await self._say(user, "Review mode is the only mode for now: applying arrives in Phase 2 and auto mode in Phase 4.")
        else:
            await self._say(user, "I don't know that command. Send /help.")

    async def _forget(self, user: User, arg: str) -> None:
        if not arg:
            await self._say(user, "What should I forget? e.g. /forget salary, or /forget everything")
            return
        if arg.lower() in ("everything", "all"):
            await self._say(user, "This deletes everything I remember about you. Are you sure?",
                            [[Button(label="🗑 Yes, delete all", data="forget_all:y"), Button(label="Cancel", data="forget_all:n")]])
            return
        n = await self.memory.forget(user.id, arg)
        await self._say(user, f"🗑 Deleted {n} item(s) matching \"{arg}\"." if n else f"I don't have anything matching \"{arg}\".")

    # ------------------------------------------------------------------ companies
    async def _add_companies(self, user: User, lines) -> None:
        added, existing = [], []
        for line in lines:
            company = Company(user_id=user.id, name=line.name, careers_url=line.url, domain=domain_of(line.url), ats=detect(line.url))
            saved, created = await self.store.upsert_company(company)
            (added if created else existing).append(saved)
        parts = []
        if added:
            parts.append("🏢 Added: " + ", ".join(c.name for c in added))
        if existing:
            parts.append("Already tracking: " + ", ".join(c.name for c in existing))
        if user.get("onboarding") != "done":
            parts.append("I'll scan them once your profile is complete, so matching is accurate.")
            await self._say(user, "\n".join(parts))
            return
        if added:
            parts.append("Scanning now, I'll send matches when I'm done.")
        await self._say(user, "\n".join(parts))
        if added:
            self._spawn(self.scan_companies(user, [c.id for c in added]))

    async def _list_companies(self, user: User) -> None:
        companies = await self.store.list_companies(user.id)
        if not companies:
            await self._say(user, "No companies yet. Send careers links, one per line.")
            return
        icon = {"ok": "✅", "unsupported": "⏳", "failed": "⚠️", "never": "🕓"}
        lines = [f"{icon.get(c.scan_status, '•')} {c.name}: {c.scan_note or 'not scanned yet'}" for c in companies]
        await self._say(user, "🏢 *Tracked companies*\n" + "\n".join(lines))

    async def _ask_forget_company(self, user: User, name: str) -> None:
        companies = await self.store.list_companies(user.id)
        if not name:
            listing = ", ".join(c.name for c in companies) or "none yet"
            await self._say(user, f"Which company? e.g. /forgetcompany Ziina\nTracked: {listing}")
            return
        exact = [c for c in companies if c.name.lower() == name.lower()]
        found = exact or [c for c in companies if name.lower() in c.name.lower()]
        if not found:
            await self._say(user, f"I'm not tracking a company called \"{name}\". Send /companies to see the list.")
            return
        if len(found) > 1:
            await self._say(user, "More than one company matches. Which one?",
                            [[Button(label=c.name, data=f"fco:ask:{c.id}")] for c in found[:6]])
            return
        await self._confirm_forget_company(user, found[0])

    async def _confirm_forget_company(self, user: User, company: Company) -> None:
        jobs = len(await self.store.list_jobs(company.id, status=None))
        await self._say(
            user,
            f"Stop tracking {company.name} and permanently delete its {jobs} saved job(s), match scores, "
            "pending job cards and your skip/shortlist history for it?",
            [[Button(label="🗑 Yes, delete", data=f"fco:y:{company.id}"), Button(label="Cancel", data="fco:n")]],
        )

    async def forget_company(self, user: User, company: Company) -> dict[str, int]:
        """Delete a company and everything derived from it. Returns counts for the receipt."""
        async with self._scan_locks[user.id]:  # never race a scan that could re-insert jobs
            job_ids = await self.store.delete_jobs_for_company(company.id)
            match_ids = await self.store.delete_matches_for_jobs(user.id, job_ids)
            cards = await self.store.delete_outbox_for_matches(user.id, match_ids)
            history = await self.memory.forget_company_history(user.id, company.name)
            await self.store.delete_company(company.id)
        return {"jobs": len(job_ids), "matches": len(match_ids), "cards": cards, "history": history}

    async def _list_matches(self, user: User, statuses: tuple[str, ...], title: str) -> None:
        matches = [m for m in await self.store.list_matches(user.id, statuses) if m.label in ("strong", "good", "stretch")]
        if not matches:
            await self._say(user, "Nothing here yet.")
            return
        matches.sort(key=lambda m: -m.score)
        lines = []
        for m in matches[:15]:
            job = await self.store.get_job(m.job_id)
            if job:
                lines.append(f"• {m.score} · {job.title} at {job.company_name}\n  {job.apply_url}")
        await self._say(user, f"🎯 *{title}*\n" + "\n".join(lines))

    # ------------------------------------------------------------------ scanning pipeline
    async def scan_companies(self, user: User, company_ids: list[str], *, notify_empty: bool = True) -> None:
        with track_run() as run:
            try:
                said = await self._scan_companies(user, company_ids, notify_empty=notify_empty)
            except BudgetExceeded as exc:
                await self.concierge.send(user, OutboundMessage(text=f"⚠️ Scan stopped: {exc}", urgent=True))
                said = True
        if self.show_run_cost and (said or run.calls):
            await self.concierge.send(user, OutboundMessage(text=run_line(run, "scan")))

    async def _scan_companies(self, user: User, company_ids: list[str], *, notify_empty: bool) -> bool:
        """Returns True if anything was sent to the user."""
        async with self._scan_locks[user.id]:
            all_pairs = []
            notes = []
            lines = []
            days = self._max_age(user)
            all_matches = await self.store.list_matches(user.id, ("new", "notified", "skipped", "shortlisted"))
            scored = {m.job_id for m in all_matches}
            shown = {m.job_id for m in all_matches if m.label in ("strong", "good", "stretch")}  # keep their details
            prefs = await self.memory.get_preferences(user.id)
            skills = await self.memory.value(user.id, "skills.core") or []

            def title_ok(title: str) -> bool:
                return title_relevant(title, prefs.target_titles, skills)

            try:
                await self._scan_each(user, company_ids, days, shown, scored, title_ok, notes, lines, all_pairs)
            finally:
                await self.discovery.aclose()  # closes the background browser, if one was started
            fresh_user = await self.store.get_user(user.id) or user
            said = False
            if all_pairs:
                await self.concierge.digest(fresh_user, all_pairs)
                said = True
            if notify_empty or all_pairs:
                head = "🔎 Scan finished" + ("" if all_pairs else ": no new matching roles this time") + "."
                await self.concierge.send(fresh_user, OutboundMessage(text=head + "\n" + "\n".join(lines)))
                said = True
            if notes:
                await self.concierge.send(fresh_user, OutboundMessage(text="Some companies couldn't be read yet:\n" + "\n".join(notes)))
                said = True
            return said

    async def _scan_each(self, user: User, company_ids: list[str], days: int, shown: set[str], scored: set[str],
                         title_ok: Callable[[str], bool], notes: list[str], lines: list[str], all_pairs: list) -> None:
        for cid in company_ids:
            company = await self.store.get_company(cid)
            name = company.name if company else cid
            result = await self.discovery.discover(cid, max_age_days=days, keep_full=shown, title_ok=title_ok)
            if result.status != "ok":
                notes.append(f"• {result.message}")
                lines.append(f"• {name}: couldn't read ⚠️")
                continue
            # New or edited jobs, plus stored jobs that were never scored (e.g. after widening /maxage).
            candidates = list(dict.fromkeys(
                result.new_job_ids + result.changed_job_ids
                + [j.id for j in await self.store.list_jobs(cid, status="open") if j.id not in scored and not j.slim]
            ))
            candidates = [jid for jid in candidates if jid not in scored or jid in result.changed_job_ids]
            job_ids, _too_old = await self._recent_only(user, candidates)
            matches = await self.matching.match_jobs(user.id, job_ids) if job_ids else []
            good = 0
            for m in matches:
                if m.status == "new" and m.label in ("strong", "good", "stretch"):
                    job = await self.store.get_job(m.job_id)
                    if job:
                        all_pairs.append((job, m))
                        good += 1
            line = self._summary_line(name, result.total_open, len(job_ids), matches, good, days)
            if result.deferred:
                line += f" · {result.deferred} more to read next scan"
            lines.append(line)

    @staticmethod
    def _summary_line(name: str, total: int, recent: int, matches: list, good: int, days: int) -> str:
        if total == 0:
            return f"• {name}: no open jobs"
        part = f"• {name}: {total} open, {recent} new in last {days} day{'s' if days != 1 else ''}"
        if recent == 0:
            return part
        filtered = sum(1 for m in matches if m.label == "filtered")
        low = sum(1 for m in matches if m.label == "hidden")
        why = []
        if filtered:
            why.append(f"{filtered} outside your filters")
        if low:
            why.append(f"{low} low fit")
        return part + f" → {good} match{'es' if good != 1 else ''}" + (f" ({', '.join(why)})" if why else "")

    def _max_age(self, user: User) -> int:
        return int(user.get("max_job_age_days") or self.max_job_age_days)

    async def _recent_only(self, user: User, job_ids: list[str]) -> tuple[list[str], int]:
        """Keep jobs posted within the last N days (or, without a posting date, first seen within them)."""
        cutoff = utcnow() - timedelta(days=self._max_age(user))
        keep, too_old = [], 0
        for jid in job_ids:
            job = await self.store.get_job(jid)
            if job is None or job.slim:  # slim: unrelated title or too old, details not kept
                continue
            # No posting date given: count from the day the job was first seen.
            if (job.posted_at or job.first_seen_at) < cutoff:
                too_old += 1
                continue
            keep.append(jid)
        return keep, too_old

    async def due_scans(self) -> None:
        """Called by the scheduler: re-scan companies whose last scan is older than rescan_hours."""
        cutoff = utcnow() - timedelta(hours=self.rescan_hours)
        for user in await self.store.list_users():
            if user.get("paused") or user.get("onboarding") != "done":
                continue
            due = [c.id for c in await self.store.list_companies(user.id) if c.last_scan_at is None or c.last_scan_at < cutoff]
            if due:
                await self.scan_companies(user, due, notify_empty=False)
