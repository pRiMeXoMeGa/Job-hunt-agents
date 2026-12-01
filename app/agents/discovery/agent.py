"""Discovery Agent: company careers URL → fresh, de-duplicated list of open jobs."""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from app.db.store import Store
from app.models.common import utcnow
from app.models.jobs import AtsInfo, Company, JobLocation, JobPosting

from . import providers
from .ats import SUPPORTED, detect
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


def _hash(*parts: str) -> str:
    return hashlib.sha256("␟".join(parts).encode()).hexdigest()[:24]


class DiscoveryAgent:
    def __init__(self, store: Store, http: Http) -> None:
        self.store = store
        self.http = http

    async def _resolve_ats(self, company: Company) -> AtsInfo:
        if company.ats.vendor != "unknown":
            return company.ats
        ats = detect(company.careers_url)
        if ats.vendor == "unknown":
            # Look inside the careers page for an embedded job board.
            page = await self.http.get_text(company.careers_url)
            ats = detect(page)
        if ats.vendor != "unknown":
            await self.store.update_company(company.id, {"ats": ats.model_dump()})
        return ats

    async def _fetch(self, ats: AtsInfo, careers_url: str) -> list[providers.RawPosting]:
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
        raise ValueError(f"unsupported vendor {ats.vendor}")

    async def discover(
        self, company_id: str, *, max_age_days: int | None = None, keep_full: frozenset[str] | set[str] = frozenset()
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

        if ats.vendor not in SUPPORTED:
            vendor = ats.vendor if ats.vendor != "unknown" else "a custom careers site"
            note = f"{company.name} uses {vendor}; reading it arrives in Phase 3."
            await self.store.update_company(company.id, {"scan_status": "unsupported", "scan_note": note, "last_scan_at": now})
            return DiscoveryResult(company.id, "unsupported", note)

        try:
            raw = await self._fetch(ats, company.careers_url)
        except (HttpError, ValueError, KeyError) as exc:
            await self.store.update_company(company.id, {"scan_status": "failed", "scan_note": str(exc), "last_scan_at": now})
            return DiscoveryResult(company.id, "failed", f"Couldn't read jobs for {company.name}: {exc}")

        result = DiscoveryResult(company.id, "ok", "")
        seen: set[str] = set()
        cutoff = now - timedelta(days=max_age_days) if max_age_days else None
        for r in raw:
            if not r.title or not r.apply_url:
                continue
            job_hash = _hash(ats.vendor, (ats.board_token or "").lower(), r.ats_job_id)
            content_hash = _hash(r.title, r.location_raw, r.description[:20000])
            seen.add(job_hash)
            existing = await self.store.get_job_by_hash(company.user_id, job_hash)
            city, country = providers.split_location(r.location_raw, r.country_hint)
            fields = dict(
                title=r.title, department=r.department,
                location=JobLocation(raw=r.location_raw, city=city, country=country),
                work_mode=r.work_mode, employment_type=r.employment_type,
                description=r.description, apply_url=r.apply_url, posted_at=r.posted_at,
                salary=r.salary,
            )
            recent = cutoff is None or r.posted_at is None or r.posted_at >= cutoff
            if existing is None:
                job = JobPosting(
                    user_id=company.user_id, company_id=company.id, company_name=company.name,
                    vendor=ats.vendor, ats_job_id=r.ats_job_id, hash=job_hash, content_hash=content_hash,
                    first_seen_at=now, last_seen_at=now, **fields,
                )
                if not recent:
                    job.description, job.slim = "", True
                await self.store.insert_job(job)
                result.new_job_ids.append(job.id)
            else:
                full = recent or existing.id in keep_full
                update: dict = {"last_seen_at": now, "status": "open"}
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
        await self.store.update_company(company.id, {"scan_status": "ok", "scan_note": result.message, "last_scan_at": now})
        log.info(result.message)
        return result
