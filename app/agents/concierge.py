"""Concierge: the system's voice. Formats digests and respects quiet hours."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.channels.base import Sender
from app.db.store import Store, User
from app.models.common import utcnow
from app.models.jobs import JobPosting, Match
from app.models.messages import Button, OutboundMessage

LABEL_ICON = {"strong": "🟢 Strong", "good": "🟡 Good", "stretch": "🟠 Stretch"}


def in_quiet_hours(now_utc: datetime, tz: str, start: int, end: int) -> bool:
    hour = now_utc.astimezone(ZoneInfo(tz)).hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def quiet_hours_end(now_utc: datetime, tz: str, end: int) -> datetime:
    local = now_utc.astimezone(ZoneInfo(tz))
    target = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(now_utc.tzinfo)


def job_card(job: JobPosting, match: Match) -> OutboundMessage:
    where = job.location.raw or "Location not stated"
    mode = f" · {job.work_mode}" if job.work_mode != "unknown" else ""
    lines = [f"{LABEL_ICON.get(match.label, match.label)} · {match.score}/100", f"*{job.title}*", f"{job.company_name} · {where}{mode}"]
    for r in match.reasons[:3]:
        lines.append(f"✓ {r}")
    for g in match.gaps[:2]:
        lines.append(f"△ {g}")
    return OutboundMessage(
        text="\n".join(lines),
        buttons=[[
            Button(label="✅ Apply", data=f"apply:{match.id}"),
            Button(label="⏭ Skip", data=f"skip:{match.id}"),
            Button(label="ℹ️ Details", data=f"det:{match.id}"),
        ]],
    )


def job_details(job: JobPosting, match: Match) -> OutboundMessage:
    desc = job.description.strip()
    if len(desc) > 900:
        desc = desc[:900].rsplit(" ", 1)[0] + "…"
    parts = [
        f"*{job.title}* at {job.company_name}",
        f"📍 {job.location.raw or 'not stated'} · {job.work_mode}" + (f" · {job.employment_type}" if job.employment_type else ""),
        f"🔗 {job.apply_url}",
        f"Score {match.score}/100 ({match.label})",
    ]
    if match.subscores:
        parts.append("Breakdown: " + ", ".join(f"{k} {v:g}/10" for k, v in match.subscores.items()))
    if match.filter_reasons:
        parts.append("Filtered because: " + "; ".join(match.filter_reasons))
    parts.append("")
    parts.append(desc)
    return OutboundMessage(text="\n".join(parts))


SKIP_REASONS = [("junior", "Too junior"), ("senior", "Too senior"), ("location", "Wrong location"), ("field", "Not my field"), ("other", "Other")]


def skip_reason_prompt(match_id: str) -> OutboundMessage:
    rows = [[Button(label=label, data=f"why:{match_id}:{code}") for code, label in SKIP_REASONS[:3]],
            [Button(label=label, data=f"why:{match_id}:{code}") for code, label in SKIP_REASONS[3:]]]
    return OutboundMessage(text="Skipped. Why? (optional, it helps me learn)", buttons=rows)


class Concierge:
    def __init__(self, store: Store, sender: Sender, *, tz: str, quiet_start: int, quiet_end: int, digest_max: int = 8) -> None:
        self.store = store
        self.sender = sender
        self.tz = tz
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.digest_max = digest_max

    async def send(self, user: User, msg: OutboundMessage, *, now: datetime | None = None) -> bool:
        """Deliver now, or hold until quiet hours end. Returns True if sent immediately."""
        now = now or utcnow()
        if not msg.urgent and in_quiet_hours(now, self.tz, self.quiet_start, self.quiet_end):
            await self.store.add_outbox(user.id, msg, quiet_hours_end(now, self.tz, self.quiet_end))
            return False
        await self.sender.send(user, msg)
        return True

    async def reply(self, user: User, msg: OutboundMessage) -> None:
        """Direct replies to something the user just said are never held back."""
        await self.sender.send(user, msg)

    async def flush_outbox(self, now: datetime | None = None) -> int:
        now = now or utcnow()
        n = 0
        for oid, user_id, msg in await self.store.due_outbox(now):
            user = await self.store.get_user(user_id)
            if user is not None:
                await self.sender.send(user, msg)
            await self.store.mark_outbox_sent(oid)
            n += 1
        return n

    async def digest(self, user: User, pairs: list[tuple[JobPosting, Match]], *, now: datetime | None = None) -> int:
        """Send a shortlist digest. Returns how many job cards were queued or sent."""
        if not pairs:
            return 0
        pairs = sorted(pairs, key=lambda p: -p[1].score)
        by_company = sorted({j.company_name for j, _ in pairs})
        header = f"🎯 {len(pairs)} new match{'es' if len(pairs) != 1 else ''} at {', '.join(by_company[:4])}" + ("…" if len(by_company) > 4 else "")
        await self.send(user, OutboundMessage(text=header), now=now)
        shown = pairs[: self.digest_max]
        for job, match in shown:
            await self.send(user, job_card(job, match), now=now)
            await self.store.update_match(match.id, {"status": "notified"})
        if len(pairs) > len(shown):
            for _, match in pairs[len(shown):]:
                await self.store.update_match(match.id, {"status": "notified"})
            await self.send(user, OutboundMessage(text=f"…and {len(pairs) - len(shown)} more. Send /matches to see them."), now=now)
        return len(shown)
