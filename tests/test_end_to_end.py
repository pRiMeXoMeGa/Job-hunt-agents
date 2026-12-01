"""Full chat flow with fakes for the AI model, the database and the job sites."""
from datetime import datetime, timezone

from app.agents.discovery.providers import greenhouse_url
from app.models.messages import Attachment, InboundMessage

from .conftest import load_fixture
from .helpers import build_system, cand

RESUME_PROFILE = {
    "full_name": "Aisha Khan", "email": "aisha.khan@example.com", "phone": "+971 50 123 4567",
    "current_city": "Dubai", "current_country": "AE",
    "headline": "Senior Data Engineer, 7 years in fintech", "total_years_experience": 7,
    "roles": [{"title": "Senior Data Engineer", "company": "Example Pay", "start": "2022-03", "end": "present",
               "highlights": ["Built a Kafka + Spark streaming pipeline"]}],
    "education": [{"degree": "B.Tech Computer Science", "institution": "NIT", "year": "2017"}],
    "skills": ["Python", "SQL", "Spark", "Kafka", "Airflow"],
    "linkedin_url": "linkedin.com/in/aisha-khan-example",
}


def match_scorer(system, user):
    strong = "Title: Senior Data Engineer" in user
    n = 9 if strong else 3
    return {"subscores": {k: n for k in ("skills", "seniority", "title", "domain", "location", "preferences")},
            "missing_must_haves": [], "reasons": ["7 years of Spark/Kafka matches the role"] if strong else [], "gaps": []}


def msg(text="", **kw):
    return InboundMessage(channel="test", external_user_id="42", text=text, **kw)


def tap(data):
    return InboundMessage(channel="test", external_user_id="42", callback_data=data)


async def test_full_phase1_flow():
    s = build_system({greenhouse_url("acme"): load_fixture("greenhouse.json")})
    s.llm.on("resume_parsing", lambda sys_, user: RESUME_PROFILE).on("job_matching", match_scorer)
    s.extractor.when(
        "residence",
        cand("work_auth.status", "resident visa", scope={"level": "country", "ref": "AE"}),
        cand("availability.notice_period_days", "1 month"),
        cand("comp.expected_salary", "30k AED per month"),
        cand("prefs.target_titles", ["Data Engineer", "Senior Data Engineer"], proposed_type="PREFERENCE"),
    ).when(
        "dubai or remote",
        cand("prefs.target_locations", ["Dubai", "Remote"], proposed_type="PREFERENCE"),
        cand("prefs.work_mode", ["onsite", "hybrid", "remote"], proposed_type="PREFERENCE"),
    )
    o, sent = s.orchestrator, s.sender

    # 1. greeting → asks for resume
    await o.handle(msg("hello"))
    assert "send me your resume" in sent.texts()[-1]

    # 2. resume upload → summary + confirm buttons
    sent.clear()
    resume = load_fixture("resume.txt").encode()
    await o.handle(msg(attachments=[Attachment(file_name="aisha.txt", data=resume)]))
    summary = sent.sent[-1][1]
    assert "Aisha Khan" in summary.text and summary.buttons[0][0].data == "res_ok"
    assert await s.memory.value((await s.store.list_users())[0].id, "contact.email") == "aisha.khan@example.com"

    # 3. confirm → first batch of onboarding questions (resume already covered name/email/phone/city/linkedin)
    sent.clear()
    await o.handle(tap("res_ok"))
    questions = sent.texts()[-1]
    assert "work authorization" in questions and "notice period" in questions and "expected salary" in questions
    assert "LinkedIn" not in questions and "email" not in questions

    # 4. answer in one message → receipts for sensitive values, then the remaining questions
    sent.clear()
    await o.handle(msg("UAE residence visa, notice 1 month, expect 30k AED per month, Data Engineer roles"))
    texts = sent.texts()
    assert any("Saved: expected salary = 30,000 AED/month" in t for t in texts)
    assert "Where do you want to work" in texts[-1] and "work modes" in texts[-1]

    # 5. last answers → profile complete
    sent.clear()
    await o.handle(msg("Dubai or remote, any work mode is fine"))
    assert "profile is ready" in sent.texts()[-1]
    uid = (await s.store.list_users())[0].id
    assert await s.memory.missing_required(uid) == []

    # 6. add a company → scan → digest with only the real match
    sent.clear()
    await o.handle(msg("Acme - https://boards.greenhouse.io/acme"))
    await o.wait_background()
    texts = sent.texts()
    assert "Added: Acme" in texts[0]
    assert any(t.startswith("🎯 1 new match at Acme") for t in texts)
    card = next(m for _, m in sent.sent if "Senior Data Engineer" in m.text and m.buttons)
    assert "90/100" in card.text and "Spark/Kafka" in card.text
    assert not any("Account Executive" in t for t in texts)  # filtered by relevance
    assert not any("London" in t for t in texts)  # filtered by location

    # 7. skip with a reason → episode stored
    apply_btn, skip_btn, det_btn = card.buttons[0]
    sent.clear()
    await o.handle(tap(det_btn.data))
    assert "Build our data platform" in sent.texts()[-1]
    await o.handle(tap(skip_btn.data))
    why = sent.sent[-1][1].buttons[0][0].data
    await o.handle(tap(why))
    episodes = [m.text for m in s.store.memories.values() if m.type.value == "EPISODE"]
    assert any(e.startswith("Skipped Senior Data Engineer at Acme: Too junior") for e in episodes)

    # 8. rescan finds nothing new → no duplicate notifications
    sent.clear()
    await o.handle(msg("/scan"))
    await o.wait_background()
    assert "no new matching roles" in sent.texts()[-2]
    assert sent.texts()[-1] == "💸 No AI used for this scan (nothing new to score)."

    # 9. /memory hides salary, /memory show salary reveals it
    sent.clear()
    await o.handle(msg("/memory"))
    assert "30,000" not in sent.texts()[-1] and "Aisha Khan" in sent.texts()[-1]
    await o.handle(msg("/memory show salary"))
    assert "30,000 AED/month" in sent.texts()[-1]

    # 10. a password typed in chat is refused and never reaches the model
    sent.clear()
    await o.handle(msg("my workday password is Hunter22!"))
    assert "did not save it" in sent.texts()[0]
    assert all("Hunter22" not in call[2] for call in s.llm.calls)


async def test_company_links_before_onboarding_wait_for_profile():
    s = build_system()
    await s.orchestrator.handle(msg("/start"))
    s.sender.clear()
    await s.orchestrator.handle(msg("Beta - https://jobs.lever.co/beta"))
    assert "once your profile is complete" in s.sender.texts()[-1]
    assert s.http.calls == []  # not scanned yet


async def test_personal_links_are_not_treated_as_companies():
    s = build_system()
    s.extractor.when("linkedin", cand("links.linkedin", "https://linkedin.com/in/me"))
    await s.orchestrator.handle(msg("/start"))
    await s.orchestrator.handle(msg("my linkedin is https://linkedin.com/in/me"))
    assert await s.store.list_companies((await s.store.list_users())[0].id) == []


async def test_quiet_hours_hold_digests_but_not_replies():
    s = build_system(quiet_start=22, quiet_end=8)
    user = await s.store.get_or_create_user("test", "42")
    from app.models.messages import OutboundMessage
    late = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)  # 00:00 in Dubai
    sent_now = await s.concierge.send(user, OutboundMessage(text="digest"), now=late)
    assert not sent_now and s.sender.sent == []
    await s.concierge.reply(user, OutboundMessage(text="direct reply"))
    assert s.sender.texts() == ["direct reply"]
    assert await s.concierge.flush_outbox(now=late) == 0
    morning = datetime(2026, 12, 2, 4, 1, tzinfo=timezone.utc)  # 08:01 Dubai
    assert await s.concierge.flush_outbox(now=morning) == 1
    assert s.sender.texts()[-1] == "digest"


async def test_forget_everything_requires_confirmation():
    s = build_system()
    s.extractor.when("city", cand("location.current_city", "Dubai"))
    await s.orchestrator.handle(msg("/start"))
    await s.orchestrator.handle(msg("my city is Dubai"))
    await s.orchestrator.handle(msg("/forget everything"))
    assert s.sender.sent[-1][1].buttons  # asks first
    assert s.store.memories
    await s.orchestrator.handle(tap("forget_all:y"))
    assert not [m for m in s.store.memories.values()]


async def test_budget_limit_is_reported_not_swallowed():
    from app.llm.gateway import BudgetExceeded

    s = build_system()

    def over_budget(system, user):
        raise BudgetExceeded("Monthly LLM budget of $30.00 reached ($30.10).")

    s.llm.on("memory_extraction", over_budget)
    await s.orchestrator.handle(msg("/start"))
    await s.orchestrator.handle(msg("my notice period is 30 days"))
    assert "budget" in s.sender.texts()[-1]


async def test_only_recent_roles_are_matched():
    import copy
    from datetime import timedelta
    from app.models.common import utcnow

    data = copy.deepcopy(load_fixture("greenhouse.json"))
    now = utcnow()
    data["jobs"][0]["first_published"] = (now - timedelta(days=1)).isoformat()   # Senior Data Engineer: fresh
    data["jobs"][1]["first_published"] = (now - timedelta(days=10)).isoformat()  # old
    data["jobs"][2]["first_published"] = (now - timedelta(days=30)).isoformat()  # old
    s = build_system({greenhouse_url("acme"): data}, max_job_age_days=3)
    s.llm.on("job_matching", match_scorer)
    user = await s.store.get_or_create_user("test", "42")
    await s.store.update_user(user.id, {"onboarding": "done"})
    await s.orchestrator.handle(msg("Acme - https://boards.greenhouse.io/acme"))
    await s.orchestrator.wait_background()
    scored = [c for c in s.llm.calls if c[0] == "job_matching"]
    assert len(scored) == 1 and "Senior Data Engineer" in scored[0][2]  # old roles never reached the AI

    s.sender.clear()
    await s.orchestrator.handle(msg("/maxage 7"))
    assert "last 7 days" in s.sender.texts()[-1]
    assert (await s.store.get_user(user.id))["max_job_age_days"] == 7
    await s.orchestrator.handle(msg("/maxage"))
    assert "last 7 days" in s.sender.texts()[-1]


def test_job_card_shows_posted_date_and_salary():
    from datetime import timedelta
    from app.agents.concierge import job_card, job_details, posted_label
    from app.models.jobs import JobLocation, JobPosting, Match, SalaryRange

    now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    job = JobPosting(user_id="u", company_id="c", company_name="Ziina", vendor="greenhouse", ats_job_id="1", hash="h",
                     content_hash="c", title="Senior Backend Engineer", location=JobLocation(raw="Dubai, UAE"),
                     work_mode="hybrid", apply_url="https://x", posted_at=now - timedelta(days=2),
                     salary=SalaryRange(min=25000, max=30000, currency="AED", period="month"))
    m = Match(user_id="u", job_id=job.id, score=86, label="strong", reasons=["Python match"])
    card = job_card(job, m, now).text
    assert "🗓 Posted 2 days ago" in card and "💰 AED 25,000–30,000 / month" in card
    assert "🗓 Posted 2 days ago" in job_details(job, m, now).text
    no_info = job.model_copy(update={"salary": None, "posted_at": None})
    card2 = job_card(no_info, m, now).text
    assert "First seen today (no date on the site)" in card2 and "💰" not in card2
    assert posted_label(now - timedelta(hours=1), now) == "Posted today"
    assert posted_label(datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc), now) == "Posted today"  # 01:00 Dubai, Dec 1
    assert posted_label(now - timedelta(days=1), now) == "Posted yesterday"
    assert posted_label(datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc), now) == "Posted on 20 Nov 2026"


async def test_forget_company_and_all_companies():
    from app.agents.discovery.providers import lever_url
    from app.models.messages import Button, OutboundMessage

    s = build_system({greenhouse_url("acme"): load_fixture("greenhouse.json"), lever_url("beta"): load_fixture("lever.json")})
    s.llm.on("job_matching", match_scorer)
    user = await s.store.get_or_create_user("test", "42")
    await s.store.update_user(user.id, {"onboarding": "done"})
    await s.orchestrator.handle(msg("Acme - https://boards.greenhouse.io/acme\nBeta - https://jobs.lever.co/beta"))
    await s.orchestrator.wait_background()
    acme = next(c for c in await s.store.list_companies(user.id) if c.name == "Acme")
    acme_jobs = {j.id for j in await s.store.list_jobs(acme.id, status=None)}
    m = next(m for m in s.store.matches.values() if m.job_id in acme_jobs)
    await s.memory.record_event(user.id, "Skipped Account Executive at Acme: Not my field")
    await s.memory.record_event(user.id, "Skipped Data Engineer at Beta: Too junior")
    from datetime import timedelta
    from app.models.common import utcnow
    await s.store.add_outbox(user.id, OutboundMessage(text="card", buttons=[[Button(label="Apply", data=f"apply:{m.id}")]]),
                             utcnow() + timedelta(hours=8))

    # asks before deleting
    s.sender.clear()
    await s.orchestrator.handle(msg("/forgetcompany acme"))
    confirm = s.sender.sent[-1][1]
    assert "permanently delete" in confirm.text and confirm.buttons[0][0].data.startswith("fco:y:")
    assert acme_jobs <= set(s.store.jobs)  # nothing deleted yet
    await s.orchestrator.handle(tap(confirm.buttons[0][0].data))
    receipt = s.sender.texts()[-1]
    assert receipt.startswith("🗑 Forgot Acme: 3 job(s)") and "1 pending card(s)" in receipt and "1 history item(s)" in receipt
    assert not acme_jobs & set(s.store.jobs)
    assert all(m.job_id not in acme_jobs for m in s.store.matches.values())
    assert not [o for o in s.store.outbox.values() if not o["sent"]]
    eps = [x.text for x in s.store.memories.values() if x.type.value == "EPISODE"]
    assert not any("at Acme" in e for e in eps) and any("at Beta" in e for e in eps)
    assert [c.name for c in await s.store.list_companies(user.id)] == ["Beta"]

    # cancel keeps everything
    await s.orchestrator.handle(msg("/forgetcompanies"))
    await s.orchestrator.handle(tap("fcall:n"))
    assert "nothing deleted" in s.sender.texts()[-1] and s.store.companies

    # forget all
    await s.orchestrator.handle(msg("/forgetcompanies"))
    await s.orchestrator.handle(tap("fcall:y"))
    assert s.store.companies == {} and s.store.jobs == {} and s.store.matches == {}
    assert "Forgot all 1 companies" in s.sender.texts()[-1]
    assert not any("at Beta" in x.text for x in s.store.memories.values())

    # unknown name
    await s.orchestrator.handle(msg("/forgetcompany nobody"))
    assert "not tracking" in s.sender.texts()[-1]


async def test_run_cost_lines_and_cost_command():
    from app.agents.matching.agent import MatchingAgent

    s = build_system({greenhouse_url("acme"): load_fixture("greenhouse.json")})
    # a fake model that "costs" $0.002 and 1,500 tokens per call, recorded like the real gateway
    s.llm.store, s.llm.usd_per_call, s.llm.tokens_per_call = s.store, 0.002, (1200, 300)
    s.llm.on("resume_parsing", lambda a, b: RESUME_PROFILE).on("job_matching", match_scorer)
    user = await s.store.get_or_create_user("test", "42")

    await s.orchestrator.handle(msg(attachments=[Attachment(file_name="cv.txt", data=load_fixture("resume.txt").encode())]))
    assert "💸 AI cost for this resume: $0.0020 · 1 call · 1.5k tokens" in s.sender.texts()[-1]

    await s.store.update_user(user.id, {"onboarding": "done"})
    s.sender.clear()
    await s.orchestrator.handle(msg("Acme - https://boards.greenhouse.io/acme"))
    await s.orchestrator.wait_background()
    # 3 jobs: 1 scored by AI (title/skill overlap), the sales role skipped as unrelated, London filtered? (no prefs) → check calls
    scored = len([c for c in s.llm.calls if c[0] == "job_matching"])
    last = s.sender.texts()[-1]
    assert last.startswith(f"💸 AI cost for this scan: ${0.002 * scored:.4f} · {scored} call")

    s.sender.clear()
    await s.orchestrator.handle(msg("/cost"))
    report = s.sender.texts()[-1]
    total = 1 + scored
    assert f"Today: ${0.002 * total:.4f} · {total} calls" in report
    assert "of $30.00 budget" in report and "Scoring jobs" in report and "Reading resumes" in report


def test_cost_report_flags_unpriced_models():
    from datetime import datetime, timezone
    from app.llm.usage import cost_report, env_prices, run_line, summarize

    entries = [{"task": "job_matching", "model": "gemini/gemini-flash-latest", "usd": 0.0, "priced": False,
                "tokens_in": 2000, "tokens_out": 500}]
    run = summarize(entries)
    assert "price unknown for gemini/gemini-flash-latest" in run_line(run, "scan")
    rep = cost_report(run, run, 30, datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert "LLM_PRICE_INPUT_PER_1M" in rep
    assert env_prices({"LLM_PRICE_INPUT_PER_1M": "0.3", "LLM_PRICE_OUTPUT_PER_1M": "2.5"}) == (0.3, 2.5)
    assert env_prices({}) is None


def _dated_board(days_ago: list[int]):
    import copy
    from datetime import timedelta
    from app.models.common import utcnow

    data = copy.deepcopy(load_fixture("greenhouse.json"))
    for job, d in zip(data["jobs"], days_ago):
        job["first_published"] = (utcnow() - timedelta(days=d)).isoformat()
    return data


async def test_old_jobs_are_stored_slim_and_come_back_when_window_widens():
    # Senior Data Engineer is 10 days old, the other two are 1 and 40 days old
    s = build_system({greenhouse_url("acme"): _dated_board([10, 1, 40])}, max_job_age_days=3)
    s.llm.on("job_matching", match_scorer)
    user = await s.store.get_or_create_user("test", "42")
    await s.store.update_user(user.id, {"onboarding": "done"})
    await s.orchestrator.handle(msg("Acme - https://boards.greenhouse.io/acme"))
    await s.orchestrator.wait_background()

    jobs = {j.title: j for j in s.store.jobs.values()}
    assert jobs["Senior Data Engineer"].slim and jobs["Senior Data Engineer"].description == ""
    assert jobs["Machine Learning Engineer"].slim  # 40 days old
    assert not jobs["Account Executive, Enterprise Sales"].slim and jobs["Account Executive, Enterprise Sales"].description
    assert jobs["Senior Data Engineer"].title and jobs["Senior Data Engineer"].apply_url  # still knows the job
    assert not any("Senior Data Engineer" in t for t in s.sender.texts())

    # widen to 14 days: the 10-day-old job is re-filled, scored and sent; the 40-day-old one stays slim
    s.sender.clear()
    await s.orchestrator.handle(msg("/maxage 14"))
    await s.orchestrator.wait_background()
    assert "Re-checking your 1 companies" in s.sender.texts()[0]
    jobs = {j.title: j for j in s.store.jobs.values()}
    assert not jobs["Senior Data Engineer"].slim and "Build our data platform" in jobs["Senior Data Engineer"].description
    assert jobs["Machine Learning Engineer"].slim
    assert any("Senior Data Engineer" in m.text and m.buttons for _, m in s.sender.sent)

    # narrowing doesn't rescan
    s.sender.clear()
    await s.orchestrator.handle(msg("/maxage 2"))
    assert s.sender.texts() == ["✅ I'll only show roles posted in the last 2 days."]


async def test_jobs_you_were_shown_keep_their_details_when_they_age():
    s = build_system({greenhouse_url("acme"): _dated_board([1, 1, 1])}, max_job_age_days=3)
    s.llm.on("job_matching", match_scorer)
    user = await s.store.get_or_create_user("test", "42")
    await s.store.update_user(user.id, {"onboarding": "done"})
    await s.orchestrator.handle(msg("Acme - https://boards.greenhouse.io/acme"))
    await s.orchestrator.wait_background()
    shown = next(j for j in s.store.jobs.values() if j.title == "Senior Data Engineer")
    unshown = next(j for j in s.store.jobs.values() if j.title == "Account Executive, Enterprise Sales")
    assert await s.store.get_match_for_job(user.id, shown.id)

    # a week later everything is older than 3 days
    s.http.routes[greenhouse_url("acme")] = _dated_board([8, 8, 8])
    s.llm.calls.clear()
    await s.orchestrator.scan_companies(await s.store.get_user(user.id), [shown.company_id], notify_empty=False)
    assert not s.store.jobs[shown.id].slim and s.store.jobs[shown.id].description  # Details still work
    assert s.store.jobs[unshown.id].slim and s.store.jobs[unshown.id].description == ""
    assert not [c for c in s.llm.calls if c[0] == "job_matching"]  # nothing re-scored


async def test_scan_summary_lists_every_company():
    import copy
    from datetime import timedelta
    from app.models.common import utcnow

    data = copy.deepcopy(load_fixture("greenhouse.json"))
    now = utcnow()
    data["jobs"][0]["first_published"] = (now - timedelta(days=1)).isoformat()
    for j in data["jobs"][1:]:
        j["first_published"] = (now - timedelta(days=20)).isoformat()
    old = copy.deepcopy(data)
    for j in old["jobs"]:
        j["first_published"] = (now - timedelta(days=20)).isoformat()
    s = build_system({greenhouse_url("acme"): data, greenhouse_url("oldco"): old}, max_job_age_days=3)
    s.llm.on("job_matching", match_scorer)
    user = await s.store.get_or_create_user("test", "42")
    await s.store.update_user(user.id, {"onboarding": "done"})
    await s.orchestrator.handle(msg("Acme - https://boards.greenhouse.io/acme\nOldCo - https://boards.greenhouse.io/oldco"))
    await s.orchestrator.wait_background()
    summary = next(t for t in s.sender.texts() if t.startswith("🔎 Scan finished"))
    assert "• Acme: 3 open, 1 new in last 3 days → 1 match" in summary
    assert "• OldCo: 3 open, 0 new in last 3 days" in summary
