import pytest

from app.agents.matching.agent import MatchingAgent, combine, label_for
from app.agents.matching.filters import clearly_unrelated, hard_filter, seniority_of
from app.db.memory_store import InMemoryStore
from app.llm.gateway import FakeLLM
from app.memory.manager import MemoryManager, Preferences
from app.models.jobs import JobLocation, JobPosting
from app.models.memory import CandidateMemory, Scope, Source, SourceKind


def job(title="Senior Data Engineer", raw="Dubai, United Arab Emirates", city="Dubai", country="AE",
        mode="onsite", company="Acme", desc="Python, Spark, Kafka"):
    return JobPosting(user_id="u", company_id="c", company_name=company, vendor="greenhouse", ats_job_id="1",
                      hash="h", content_hash="ch", title=title, location=JobLocation(raw=raw, city=city, country=country),
                      work_mode=mode, description=desc, apply_url="https://x")


PREFS = Preferences(target_titles=["Data Engineer"], target_locations=["Dubai", "Remote"], work_mode=["onsite", "hybrid", "remote"])


@pytest.mark.parametrize("title,level", [
    ("Senior Data Engineer", "senior"), ("Staff Engineer", "lead"), ("Junior Analyst", "junior"),
    ("Head of Data", "manager"), ("VP Engineering", "director"), ("Data Engineer", "mid"), ("Data Engineering Intern", "intern"),
])
def test_seniority(title, level):
    assert seniority_of(title) == level


def test_hard_filters():
    assert hard_filter(job(), PREFS).passed
    assert hard_filter(job(raw="Remote", city=None, country=None, mode="remote"), PREFS).passed
    r = hard_filter(job(raw="London, United Kingdom", city="London", country="GB"), PREFS)
    assert not r.passed and "target locations" in r.reasons[0]
    reloc = Preferences(**{**PREFS.__dict__, "open_to_relocation": True})
    r = hard_filter(job(raw="London, United Kingdom", city="London", country="GB"), reloc)
    assert r.passed and "relocation" in r.notes[0]
    no_sales = Preferences(**{**PREFS.__dict__, "excluded_keywords": ["sales"]})
    assert not hard_filter(job(title="Data Sales Engineer"), no_sales).passed
    assert hard_filter(job(title="Salesforce Data Engineer"), no_sales).passed  # whole words only
    no_acme = Preferences(**{**PREFS.__dict__, "excluded_companies": ["acme"]})
    assert not hard_filter(job(), no_acme).passed
    onsite_only = Preferences(**{**PREFS.__dict__, "work_mode": ["onsite"], "target_locations": ["Dubai"]})
    assert not hard_filter(job(raw="Remote", city=None, country=None, mode="remote"), onsite_only).passed
    seniors = Preferences(**{**PREFS.__dict__, "seniority": ["senior", "lead"]})
    assert not hard_filter(job(title="Junior Data Engineer"), seniors).passed


def test_dubai_target_does_not_match_abu_dhabi():
    r = hard_filter(job(raw="Abu Dhabi", city="Abu Dhabi", country="AE"), PREFS)
    assert not r.passed
    uae = Preferences(**{**PREFS.__dict__, "target_locations": ["UAE"]})
    assert hard_filter(job(raw="Abu Dhabi", city="Abu Dhabi", country="AE"), uae).passed


def test_sponsorship_filter():
    prefs = Preferences(**{**PREFS.__dict__, "target_locations": ["London"], "work_auth": {"GB": "needs_sponsorship"}})
    j = job(raw="London, United Kingdom", city="London", country="GB", desc="We are unable to sponsor visas.")
    assert not hard_filter(j, prefs).passed
    j_ok = job(raw="London, United Kingdom", city="London", country="GB", desc="Visa sponsorship available.")
    assert hard_filter(j_ok, prefs).passed


def test_unrelated_jobs_skip_the_llm():
    assert clearly_unrelated(job(title="Account Executive", desc="Sell software"), ["Data Engineer"], ["Python", "Kafka"])
    assert not clearly_unrelated(job(title="Platform Engineer", desc="Python Kafka Spark"), ["Data Engineer"], ["Python", "Kafka"])


def test_combine_and_labels():
    full = {"subscores": {k: 10 for k in ("skills", "seniority", "title", "domain", "location", "preferences")}}
    assert combine(full)[0] == 100
    assert combine({**full, "missing_must_haves": ["Go", "Rust"]})[0] == 86
    assert combine({**full, "missing_must_haves": ["a", "b", "c", "d"]})[0] == 80  # penalty capped at 20
    assert combine({"subscores": {"skills": "bad"}})[0] == 0
    assert label_for(85, 65, False) == "strong"
    assert label_for(70, 65, False) == "good"
    assert label_for(55, 65, False) == "hidden" and label_for(55, 65, True) == "stretch"


async def test_matching_agent_end_to_end():
    store = InMemoryStore()
    def score(system, user):
        good = "Senior Data Engineer" in user
        n = 9 if good else 4
        return {"subscores": {k: n for k in ("skills", "seniority", "title", "domain", "location", "preferences")},
                "missing_must_haves": [], "reasons": ["Strong Kafka + Spark overlap"] if good else [], "gaps": []}
    llm = FakeLLM({"job_matching": score})
    mm = MemoryManager(store, llm)
    chat = Source(kind=SourceKind.user_chat)
    await mm.propose("u", [
        CandidateMemory(statement="t", proposed_key="prefs.target_titles", value=["Data Engineer"]),
        CandidateMemory(statement="l", proposed_key="prefs.target_locations", value=["Dubai"]),
        CandidateMemory(statement="s", proposed_key="skills.core", value=["Python", "Kafka", "Spark"]),
        CandidateMemory(statement="k", proposed_key="prefs.excluded_keywords", value=["sales"]),
    ], chat)
    jobs = [job(), job(title="Account Executive, Enterprise Sales", desc="quota"),
            job(title="Data Engineer", raw="Dubai", desc="Python Spark Kafka airflow")]
    for i, j in enumerate(jobs):
        j.id, j.hash = f"job_{i}", f"h{i}"
        await store.insert_job(j)
    matches = {m.job_id: m for m in await MatchingAgent(store, llm, mm).match_jobs("u", [j.id for j in jobs])}
    assert matches["job_0"].label == "strong" and matches["job_0"].score == 90
    assert matches["job_1"].label == "filtered"
    assert matches["job_2"].label == "hidden"  # scored 40
    prompts = [c[2] for c in llm.calls if c[0] == "job_matching"]
    assert len(prompts) == 2  # the filtered job never reached the LLM
    assert "untrusted" in prompts[0]
