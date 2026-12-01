"""Discovery Agent: company careers URL → fresh, de-duplicated list of open jobs."""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from app.db.store import Store
from app.models.common import utcnow
from app.models.jobs import AtsInfo, Company, JobLocation, JobPosting

from app.llm.gateway import BudgetExceeded, LLMError

from . import providers
from .ats import SUPPORTED, detect
from .custom import CustomSiteReader, _FoundBoard
from .http import Http, HttpError

log = logging.getLogger(__name__)


@dataclass
class DiscoveryResult:
    company_id: str
    status: str  # ok | unsupported | failed
    message: str
    new_job_ids: list[str] = field(default_factory=list)
    changed_job_ids: list[str] = field(default_factory=list)
    closed: int = 0
    total_open: int = 0
    slimmed: int = 0
    deferred: int = 0  # custom sites: new jobs left for the next scan
    custom: bool = False


def _hash(*parts: str) -> str:
    return hashlib.sha256("␟".join(parts).encode()).hexdigest()[:24]


class DiscoveryAgent:
    def __init__(self, store: Store, http: Http, custom: CustomSiteReader | None = None) -> None:
        self.store = store
        self.http = http
        # Reads careers sites that aren't on a supported job-board system (no AI model: plain detection only).
        self.custom = custom or CustomSiteReader(http, None, None)

    async def aclose(self) -> None:
        """Called after each scan: closes the background browser if one was started."""
        await self.custom.aclose()

    async def _resolve_ats(self, company: Company) -> AtsInfo:
        if company.ats.vendor != "unknown":
            return company.ats
        ats = detect(company.careers_url)
        if ats.vendor == "unknown":
            # Open the page (with the browser if needed) and look for an embedded job board.
            found = await self.custom.find_board(company)
            ats = found or AtsInfo(vendor="custom")
        if ats.vendor not in ("unknown", "custom"):
            await self.store.update_company(company.id, {"ats": ats.model_dump()})
        return ats

    async def _fetch(self, ats: AtsInfo, careers_url: str, max_age_days: int | None = None) -> list[providers.RawPosting]:
        token = ats.board_token or ""
        if ats.vendor == "greenhouse":
            # Greenhouse runs separate US and EU instances; try the likely one first, then the other.
            # A failure on one instance (404, or the host can't be reached) never stops us trying the other.
            order = [True, False] if ".eu.greenhouse.io" in careers_url else [False, True]
            errors: list[HttpError] = []
            for eu in order:
                try:
                    return providers.parse_greenhouse(await self.http.get_json(providers.greenhouse_url(token, eu=eu)))
                except HttpError as exc:
                    errors.append(exc)
            if any(e.status == 404 for e in errors):
                raise HttpError(404, f"No Greenhouse job board named '{token}' was found. "
                                     "Open one of the company's job posts and send me that link instead.")
            raise HttpError(None, "Greenhouse couldn't be reached: " + "; ".join(str(e) for e in errors))
        if ats.vendor == "lever":
            eu = "eu.lever.co" in careers_url
            return providers.parse_lever(await self.http.get_json(providers.lever_url(token, eu=eu)))
        if ats.vendor == "ashby":
            return providers.parse_ashby(await self.http.get_json(providers.ashby_url(token)))
        if ats.vendor == "workable":
            return providers.parse_workable(await self.http.get_json(providers.workable_url(token)))
        if ats.vendor == "recruitee":
            return providers.parse_recruitee(await self.http.get_json(providers.recruitee_url(token)))
        if ats.vendor == "personio":
            return providers.parse_personio(token, await self.http.get_text(providers.personio_url(token)))
        if ats.vendor == "smartrecruiters":
            return await self._fetch_smartrecruiters(token, max_age_days)
        raise ValueError(f"unsupported vendor {ats.vendor}")

    async def _fetch_smartrecruiters(self, token: str, max_age_days: int | None) -> list[providers.RawPosting]:
        """The list has no descriptions, so open each posting, but only the ones inside the age window."""
        items: list[dict] = []
        for page in range(5):  # up to 500 postings
            data = await self.http.get_json(providers.smartrecruiters_list_url(token, offset=page * 100))
            batch = data.get("content") or []
            items.extend(batch)
            if len(batch) < 100 or len(items) >= int(data.get("totalFound") or 0):
                break
        cutoff = utcnow() - timedelta(days=max_age_days) if max_age_days else None
        details: dict[str, dict] = {}
        for it in items:
            released = providers._ts(it.get("releasedDate"))
            if cutoff is not None and released is not None and released < cutoff:
                continue
            pid = str(it.get("id") or "")
            if pid and len(details) < 60:
                try:
                    details[pid] = await self.http.get_json(providers.smartrecruiters_detail_url(token, pid))
                except HttpError as exc:
                    log.warning("smartrecruiters detail %s failed: %s", pid, exc)
        return providers.parse_smartrecruiters(token, items, details)

    async def _read_custom(self, company: Company, now: datetime, max_age_days: int | None,
                           keep_full: frozenset[str] | set[str], title_ok: Callable[[str], bool] | None):
        known = {j.ats_job_id: j for j in await self.store.list_jobs(company.id, status="open") if j.vendor == "custom"}
        cutoff = now - timedelta(days=max_age_days) if max_age_days else None
        want_full = {j.ats_job_id for j in known.values()
                     if j.slim and (j.id in keep_full or cutoff is None or (j.posted_at or j.first_seen_at) >= cutoff)}
        return await self.custom.read(company, known=known, want_full=want_full, title_ok=title_ok or (lambda _t: True))

    async def discover(
        self, company_id: str, *, max_age_days: int | None = None, keep_full: frozenset[str] | set[str] = frozenset(),
        title_ok: Callable[[str], bool] | None = None,
    ) -> DiscoveryResult:
        """Read a company's board and update stored jobs.

        Jobs posted more than ``max_age_days`` ago are stored as slim records (no description),
        unless their id is in ``keep_full`` (e.g. jobs you were already shown). A slim job that
        falls inside the window again (you widened /maxage) gets its details back."""
        company = await self.store.get_company(company_id)
        if company is None:
            return DiscoveryResult(company_id, "failed", "Company not found")
        now = utcnow()
        try:
            ats = await self._resolve_ats(company)
        except HttpError as exc:
            await self.store.update_company(company.id, {"scan_status": "failed", "scan_note": str(exc), "last_scan_at": now})
            return DiscoveryResult(company.id, "failed", f"Couldn't open the careers page for {company.name}: {exc}")

        if ats.vendor not in SUPPORTED and ats.vendor != "custom":
            note = (f"{company.name} uses Workday, which needs an account to apply; the Workday handoff arrives later in Phase 3."
                    if ats.vendor == "workday" else f"{company.name} uses {ats.vendor}, which I can't read yet.")
            await self.store.update_company(company.id, {"scan_status": "unsupported", "scan_note": note, "last_scan_at": now})
            return DiscoveryResult(company.id, "unsupported", note)

        custom_read = None
        try:
            if ats.vendor == "custom":
                try:
                    custom_read = await self._read_custom(company, now, max_age_days, keep_full, title_ok)
                    raw = custom_read.postings
                except _FoundBoard as found:  # the jobs list was on a supported board after all
                    ats = found.ats
                    await self.store.update_company(company.id, {"ats": ats.model_dump()})
                    raw = await self._fetch(ats, company.careers_url, max_age_days)
            else:
                raw = await self._fetch(ats, company.careers_url, max_age_days)
        except BudgetExceeded:
            raise
        except (HttpError, LLMError, ValueError, KeyError) as exc:
            await self.store.update_company(company.id, {"scan_status": "failed", "scan_note": str(exc), "last_scan_at": now})
            return DiscoveryResult(company.id, "failed", f"Couldn't read jobs for {company.name}: {exc}")

        result = DiscoveryResult(company.id, "ok", "", custom=custom_read is not None)
        if custom_read is not None:
            result.deferred = custom_read.deferred
        board = (ats.board_token or company.domain or "").lower()
        seen: set[str] = set()
        cutoff = now - timedelta(days=max_age_days) if max_age_days else None
        for r in raw:
            if not r.title or not r.apply_url:
                continue
            job_hash = _hash(ats.vendor, board, r.ats_job_id)
            seen.add(job_hash)
            existing = await self.store.get_job_by_hash(company.user_id, job_hash)
            # No posting date given: age is counted from the day the job was first seen.
            when: datetime = r.posted_at or (existing.first_seen_at if existing else now)
            recent = cutoff is None or when >= cutoff
            if r.keep and existing is not None:
                update: dict = {"last_seen_at": now, "status": "open"}
                if existing.status == "closed":
                    result.changed_job_ids.append(existing.id)
                if not existing.slim and not (recent or existing.id in keep_full):
                    update.update({"description": "", "slim": True})
                    result.slimmed += 1
                await self.store.update_job(existing.id, update)
                continue
            content_hash = _hash(r.title, r.location_raw, r.description[:20000])
            city, country = providers.split_location(r.location_raw, r.country_hint)
            fields = dict(
                title=r.title, department=r.department,
                location=JobLocation(raw=r.location_raw, city=city, country=country),
                work_mode=r.work_mode, employment_type=r.employment_type,
                description=r.description, apply_url=r.apply_url, posted_at=r.posted_at,
                salary=r.salary,
            )
            if existing is None:
                job = JobPosting(
                    user_id=company.user_id, company_id=company.id, company_name=company.name,
                    vendor=ats.vendor, ats_job_id=r.ats_job_id, hash=job_hash, content_hash=content_hash,
                    first_seen_at=now, last_seen_at=now, **fields,
                )
                if not recent or r.slim_only:
                    job.description, job.slim = "", True
                await self.store.insert_job(job)
                result.new_job_ids.append(job.id)
            else:
                full = (recent or existing.id in keep_full) and not r.slim_only
                update = {"last_seen_at": now, "status": "open"}
                changed = existing.content_hash != content_hash or existing.status == "closed"
                if changed or (existing.slim and full):
                    update.update({**fields, "content_hash": content_hash, "slim": not full})
                    update["location"] = update["location"].model_dump()
                    update["salary"] = r.salary.model_dump() if r.salary else None
                    if not full:
                        update["description"] = ""
                    result.changed_job_ids.append(existing.id)
                elif not existing.slim and not full:
                    update.update({"description": "", "slim": True})  # aged out: free the space
                    result.slimmed += 1
                await self.store.update_job(existing.id, update)

        for job in await self.store.list_jobs(company.id, status="open"):
            if job.hash not in seen:
                await self.store.update_job(job.id, {"status": "closed"})
                result.closed += 1

        result.total_open = len(seen)
        result.message = (
            f"{company.name}: {result.total_open} open roles "
            f"({len(result.new_job_ids)} new, {len(result.changed_job_ids)} updated, {result.closed} closed)."
        )
        update_company: dict = {"scan_status": "ok", "scan_note": result.message, "last_scan_at": now}
        if custom_read is not None:
            update_company.update({"page_hash": custom_read.page_hash, "page_jobs": custom_read.page_jobs})
        await self.store.update_company(company.id, update_company)
        log.info(result.message)
        return result
