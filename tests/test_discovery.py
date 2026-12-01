import copy

import pytest

from app.agents.discovery.agent import DiscoveryAgent
from app.agents.discovery.ats import detect, domain_of
from app.agents.discovery.http import FakeHttp, HttpError
from app.agents.discovery.providers import (
    ashby_url, greenhouse_url, lever_url, parse_ashby, parse_greenhouse, parse_lever, split_location,
)
from app.db.memory_store import InMemoryStore
from app.models.jobs import Company


@pytest.mark.parametrize("url,vendor,token", [
    ("https://boards.greenhouse.io/acme", "greenhouse", "acme"),
    ("https://job-boards.greenhouse.io/acme/jobs/123", "greenhouse", "acme"),
    ("https://boards.greenhouse.io/embed/job_board?for=acme", "greenhouse", "acme"),
    ("https://jobs.lever.co/beta", "lever", "beta"),
    ("https://jobs.eu.lever.co/beta/abc", "lever", "beta"),
    ("https://jobs.ashbyhq.com/gamma", "ashby", "gamma"),
    ("https://acme.wd3.myworkdayjobs.com/en-US/careers", "workday", "acme"),
    ("https://apply.workable.com/delta/", "workable", "delta"),
    ("https://careers.example.com", "unknown", None),
])
def test_detect_from_url(url, vendor, token):
    ats = detect(url)
    assert ats.vendor == vendor and ats.board_token == token


def test_detect_embedded_board_in_html():
    page = '<html><script src="https://boards.greenhouse.io/embed/job_board/js?for=careem"></script></html>'
    assert detect(page).board_token == "careem"


def test_domain_key_dedups_shared_ats_hosts():
    assert domain_of("https://jobs.lever.co/beta") == "lever:beta"
    assert domain_of("https://jobs.lever.co/other") == "lever:other"
    assert domain_of("https://www.careem.com/careers/") == "careem.com"


def test_parsers(fixture):
    gh = parse_greenhouse(fixture("greenhouse.json"))
    assert len(gh) == 3 and gh[0].title == "Senior Data Engineer"
    assert "• Python and Spark" in gh[0].description and "&lt;" not in gh[0].description
    lv = parse_lever(fixture("lever.json"))
    assert lv[0].work_mode == "hybrid" and "4+ years Python" in lv[0].description and lv[0].country_hint == "AE"
    ab = parse_ashby(fixture("ashby.json"))
    assert [j.title for j in ab] == ["Staff Data Engineer"]  # unlisted job skipped
    assert ab[0].work_mode == "onsite"


@pytest.mark.parametrize("raw,hint,city,country", [
    ("Dubai, United Arab Emirates", None, "Dubai", "AE"),
    ("Abu Dhabi", "AE", "Abu Dhabi", "AE"),
    ("London, United Kingdom", None, "London", "GB"),
    ("Remote", None, None, None),
    ("Remote - UAE", None, None, "AE"),
])
def test_split_location(raw, hint, city, country):
    assert split_location(raw, hint) == (city, country)


async def _company(store, url, name="Acme"):
    c = Company(user_id="u1", name=name, careers_url=url, domain=domain_of(url), ats=detect(url))
    await store.upsert_company(c)
    return c


async def test_discovery_new_changed_closed(fixture):
    store = InMemoryStore()
    data = fixture("greenhouse.json")
    http = FakeHttp({greenhouse_url("acme"): data})
    agent = DiscoveryAgent(store, http)
    c = await _company(store, "https://boards.greenhouse.io/acme")

    r1 = await agent.discover(c.id)
    assert r1.status == "ok" and len(r1.new_job_ids) == 3 and r1.total_open == 3

    r2 = await agent.discover(c.id)  # unchanged → nothing new
    assert r2.new_job_ids == [] and r2.changed_job_ids == []

    changed = copy.deepcopy(data)
    changed["jobs"][0]["content"] += "&lt;p&gt;Now with Flink.&lt;/p&gt;"
    del changed["jobs"][2]
    http.routes[greenhouse_url("acme")] = changed
    r3 = await agent.discover(c.id)
    assert len(r3.changed_job_ids) == 1 and r3.closed == 1 and r3.total_open == 2
    job = await store.get_job(r3.changed_job_ids[0])
    assert "Flink" in job.description and job.location.country == "AE"


async def test_discovery_finds_board_inside_custom_careers_page(fixture):
    store = InMemoryStore()
    http = FakeHttp({
        "https://www.careem.com/careers": '<div><iframe src="https://boards.greenhouse.io/embed/job_board?for=careem"></iframe></div>',
        greenhouse_url("careem"): fixture("greenhouse.json"),
    })
    c = await _company(store, "https://www.careem.com/careers", "Careem")
    r = await DiscoveryAgent(store, http).discover(c.id)
    assert r.status == "ok" and r.total_open == 3
    assert (await store.get_company(c.id)).ats.vendor == "greenhouse"


async def test_lever_and_ashby(fixture):
    store = InMemoryStore()
    http = FakeHttp({lever_url("beta"): fixture("lever.json"), ashby_url("gamma"): fixture("ashby.json")})
    agent = DiscoveryAgent(store, http)
    lv = await _company(store, "https://jobs.lever.co/beta", "Beta")
    ab = await _company(store, "https://jobs.ashbyhq.com/gamma", "Gamma")
    assert (await agent.discover(lv.id)).total_open == 2
    assert (await agent.discover(ab.id)).total_open == 1


async def test_unsupported_and_failures_are_reported():
    store = InMemoryStore()
    http = FakeHttp({"https://jobs.example.com": "<html>no board here</html>",
                     greenhouse_url("down"): HttpError(503, "HTTP 503")})
    agent = DiscoveryAgent(store, http)
    wd = await _company(store, "https://acme.wd3.myworkdayjobs.com/careers", "WD")
    r = await agent.discover(wd.id)
    assert r.status == "unsupported" and "Workday" in r.message
    custom = await _company(store, "https://jobs.example.com", "Custom")
    r = await agent.discover(custom.id)
    assert r.status == "failed" and "no AI model" in r.message
    down = await _company(store, "https://boards.greenhouse.io/down", "Down")
    r = await agent.discover(down.id)
    assert r.status == "failed" and (await store.get_company(down.id)).scan_status == "failed"


async def test_greenhouse_eu_board(fixture):
    store = InMemoryStore()
    http = FakeHttp({greenhouse_url("ziina", eu=True): fixture("greenhouse.json")})
    agent = DiscoveryAgent(store, http)
    eu = await _company(store, "https://job-boards.eu.greenhouse.io/ziina", "Ziina")
    assert (await agent.discover(eu.id)).total_open == 3
    assert http.calls[0].startswith("https://boards-api.eu.")
    # a non-EU link to an EU-only board still works via fallback
    store2 = InMemoryStore()
    agent2 = DiscoveryAgent(store2, http)
    us = await _company(store2, "https://job-boards.greenhouse.io/ziina", "Ziina")
    assert (await agent2.discover(us.id)).total_open == 3


@pytest.mark.parametrize("text,shown", [
    ("Salary: AED 25,000 - 30,000 per month", "AED 25,000–30,000 / month"),
    ("We pay $120k – $150k a year", "USD 120,000–150,000 / year"),
    ("Range €85.000 to €95.000 annually", "EUR 85,000–95,000 / year"),
    ("15,000-20,000 AED monthly", "AED 15,000–20,000 / month"),
    ("Founded 2015 - 2020", None),
    ("A $5 - 10 million fund", None),
    ("Competitive salary", None),
])
def test_salary_from_text(text, shown):
    from app.agents.discovery.providers import salary_from_text
    r = salary_from_text(text)
    assert (r.display() if r else None) == shown


def test_structured_salary_from_lever_and_ashby(fixture):
    lv = fixture("lever.json")
    lv[0]["salaryRange"] = {"min": 300000, "max": 360000, "currency": "AED", "interval": "per-year-salary"}
    lv[1]["salaryDescriptionPlain"] = "Competitive, based on experience"
    a, b = parse_lever(lv)
    assert a.salary.display() == "AED 300,000–360,000 / year"
    assert b.salary.display() == "Competitive, based on experience"
    ab = fixture("ashby.json")
    ab["jobs"][0]["compensation"] = {"summaryComponents": [
        {"compensationType": "EquityPercentage", "interval": "NONE", "currencyCode": None, "minValue": 0.1, "maxValue": 0.5},
        {"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "USD", "minValue": 81000, "maxValue": 87000}]}
    assert parse_ashby(ab)[0].salary.display() == "USD 81,000–87,000 / year"
    assert ashby_url("gamma").endswith("?includeCompensation=true")
    gh = fixture("greenhouse.json")
    gh["jobs"][0]["content"] += "&lt;p&gt;Pay: AED 30,000 - 38,000 per month&lt;/p&gt;"
    assert parse_greenhouse(gh)[0].salary.display() == "AED 30,000–38,000 / month"
    assert parse_greenhouse(gh)[1].salary is None


async def test_greenhouse_unreachable_eu_host_still_tries_us_and_reports_clearly(fixture):
    # EU host can't be reached, but the board exists on the US instance.
    store = InMemoryStore()
    http = FakeHttp({greenhouse_url("guidde", eu=True): HttpError(None, "could not reach boards-api.eu.greenhouse.io (address not found)"),
                     greenhouse_url("guidde"): fixture("greenhouse.json")})
    c = await _company(store, "https://job-boards.eu.greenhouse.io/guidde", "Guidde")
    assert (await DiscoveryAgent(store, http).discover(c.id)).total_open == 3

    # US says 404 and EU can't be reached: say the board name wasn't found, not a raw network error.
    store2 = InMemoryStore()
    http2 = FakeHttp({greenhouse_url("fal", eu=True): HttpError(None, "could not reach boards-api.eu.greenhouse.io (address not found)")})
    c2 = await _company(store2, "https://job-boards.greenhouse.io/fal", "fal")
    r = await DiscoveryAgent(store2, http2).discover(c2.id)
    assert r.status == "failed" and "No Greenhouse job board named 'fal'" in r.message
