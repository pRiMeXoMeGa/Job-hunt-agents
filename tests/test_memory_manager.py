from app.db.memory_store import InMemoryStore
from app.llm.gateway import FakeLLM
from app.memory.manager import MemoryManager
from app.models.memory import (
    CandidateMemory, MemoryStatus, MemoryType, OpKind, PendingQuestion, Source, SourceKind,
)

from .helpers import RuleExtractor, cand


async def setup(extractor: RuleExtractor | None = None):
    store = InMemoryStore()
    ex = extractor or RuleExtractor()
    llm = FakeLLM({"memory_extraction": ex})
    mm = MemoryManager(store, llm)
    user = await store.get_or_create_user("test", "1")
    return store, llm, mm, user.id, ex


async def test_add_and_receipt_for_sensitive_value():
    ex = RuleExtractor().when("notice", cand("availability.notice_period_days", "1 month"))
    store, llm, mm, uid, _ = await setup(ex)
    r = await mm.observe(uid, "my notice period is 1 month")
    assert [op.kind for op in r.ops] == [OpKind.ADD]
    assert r.receipts == ["🧠 Saved: notice period = 30 days"]
    assert await mm.value(uid, "availability.notice_period_days") == 30


async def test_restating_same_value_is_noop():
    ex = RuleExtractor().when("notice", cand("availability.notice_period_days", 30))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "notice 30")
    r = await mm.observe(uid, "notice is 30 days")
    assert [op.kind for op in r.ops] == [OpKind.NOOP]
    assert len([m for m in store.memories.values() if m.key == "availability.notice_period_days"]) == 1


async def test_high_impact_change_requires_confirmation_and_keeps_history():
    ex = (RuleExtractor()
          .when("actually", cand("comp.expected_salary", "30k AED per month"))
          .when("expect", cand("comp.expected_salary", "25k AED per month")))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "I expect 25k AED a month")
    r = await mm.observe(uid, "actually make it 30k AED per month")
    assert len(r.conflicts) == 1
    c = r.conflicts[0]
    assert c.old_display == "25,000 AED/month" and c.new_display == "30,000 AED/month"
    # unchanged until confirmed
    assert (await mm.value(uid, "comp.expected_salary"))["amount"] == 25000
    msg = await mm.confirm(uid, c.pending_memory_id, accept=True)
    assert "Updated" in msg
    assert (await mm.value(uid, "comp.expected_salary"))["amount"] == 30000
    statuses = sorted(m.status.value for m in store.memories.values() if m.key == "comp.expected_salary")
    assert statuses == ["active", "superseded"]  # history kept


async def test_declining_a_conflict_keeps_old_value():
    ex = (RuleExtractor()
          .when("60", cand("availability.notice_period_days", 60))
          .when("30", cand("availability.notice_period_days", 30)))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "notice 30")
    r = await mm.observe(uid, "notice 60")
    await mm.confirm(uid, r.conflicts[0].pending_memory_id, accept=False)
    assert await mm.value(uid, "availability.notice_period_days") == 30


async def test_low_impact_change_supersedes_and_undo_restores():
    ex = (RuleExtractor()
          .when("abu dhabi", cand("location.current_city", "Abu Dhabi"))
          .when("dubai", cand("location.current_city", "Dubai")))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "I live in Dubai")
    r = await mm.observe(uid, "I moved to Abu Dhabi")
    assert [op.kind for op in r.ops] == [OpKind.SUPERSEDE]
    assert await mm.value(uid, "location.current_city") == "Abu Dhabi"
    new_id = r.ops[0].memory_id
    await mm.undo(uid, new_id)
    assert await mm.value(uid, "location.current_city") == "Dubai"


async def test_resume_cannot_silently_override_chat_but_chat_corrects_resume():
    store, llm, mm, uid, _ = await setup()
    upload = Source(kind=SourceKind.user_upload, document_id="doc_1")
    chat = Source(kind=SourceKind.user_chat)
    # chat first, then a resume with a different (high-impact) name → conflict
    await mm.propose(uid, [CandidateMemory(statement="name", proposed_key="profile.legal_name", value="Aisha Khan")], chat)
    r = await mm.propose(uid, [CandidateMemory(statement="name", proposed_key="profile.legal_name", value="A. Khan")], upload)
    assert r.conflicts and await mm.value(uid, "profile.legal_name") == "Aisha Khan"
    # resume first, then a chat correction → replaced directly
    await mm.propose(uid, [CandidateMemory(statement="yrs", proposed_key="experience.total_years", value=6)], upload)
    r = await mm.propose(uid, [CandidateMemory(statement="yrs", proposed_key="experience.total_years", value=7)], chat)
    assert [op.kind for op in r.ops] == [OpKind.SUPERSEDE]
    assert await mm.value(uid, "experience.total_years") == 7.0


async def test_list_preferences_add_and_remove():
    ex = (RuleExtractor()
          .when("no sales", cand("prefs.excluded_keywords", ["sales"], list_op="add", proposed_type="PREFERENCE"))
          .when("no marketing", cand("prefs.excluded_keywords", ["marketing"], list_op="add", proposed_type="PREFERENCE"))
          .when("sales is fine", cand("prefs.excluded_keywords", ["sales"], list_op="remove", proposed_type="PREFERENCE")))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "no sales roles please")
    await mm.observe(uid, "and no marketing")
    assert (await mm.get_preferences(uid)).excluded_keywords == ["sales", "marketing"]
    await mm.observe(uid, "actually sales is fine")
    assert (await mm.get_preferences(uid)).excluded_keywords == ["marketing"]


async def test_special_category_needs_explicit_remember():
    ex = (RuleExtractor()
          .when("remember", cand("eeo.gender", "female", explicitness="remember"))
          .when("i am a woman", cand("eeo.gender", "female")))
    store, llm, mm, uid, _ = await setup(ex)
    r = await mm.observe(uid, "I am a woman")
    assert r.rejected and await mm.value(uid, "eeo.gender") is None
    await mm.observe(uid, "please remember my gender is female for diversity forms")
    assert await mm.value(uid, "eeo.gender") == "female"
    # never in the profile block given to agents
    assert "female" not in await mm.get_profile_block(uid)


async def test_freeform_health_info_is_s3_and_rejected_without_consent():
    ex = RuleExtractor().when("diabetes", {"statement": "Has diabetes", "proposed_type": "PROFILE_FACT", "proposed_key": None, "value": None})
    store, llm, mm, uid, _ = await setup(ex)
    r = await mm.observe(uid, "fyi I have diabetes")
    assert r.rejected
    assert not [m for m in store.memories.values()]


async def test_secret_is_never_sent_to_llm_or_stored():
    ex = RuleExtractor()
    store, llm, mm, uid, _ = await setup(ex)
    r = await mm.observe(uid, "my workday password is Sup3rSecret! and notice is 30 days")
    assert "password" in r.secret_kinds
    assert all("Sup3rSecret" not in call[2] for call in llm.calls)
    assert all("Sup3rSecret" not in (m.text or "") for m in store.memories.values())


async def test_smalltalk_skips_the_llm():
    store, llm, mm, uid, _ = await setup()
    await mm.observe(uid, "thanks!")
    assert llm.calls == []


async def test_untrusted_and_agent_sources_cannot_write_profile():
    store, llm, mm, uid, _ = await setup()
    poison = CandidateMemory(statement="Expected salary is 0", proposed_key="comp.expected_salary", value="0 AED per month")
    r = await mm.propose(uid, [poison], Source(kind=SourceKind.untrusted_web))
    assert [op.kind for op in r.ops] == [OpKind.REJECTED]
    r = await mm.propose(uid, [poison], Source(kind=SourceKind.agent_event))
    assert [op.kind for op in r.ops] == [OpKind.REJECTED]
    assert await mm.value(uid, "comp.expected_salary") is None


async def test_country_scoped_work_authorization():
    ex = (RuleExtractor()
          .when("uae", cand("work_auth.status", "resident visa", scope={"level": "country", "ref": "ae"}))
          .when("saudi", cand("work_auth.status", "needs sponsorship", scope={"level": "country", "ref": "SA"}))
          .when("visa", cand("work_auth.status", "work visa")))  # no country → rejected with a question
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "I'm on a UAE residence visa")
    await mm.observe(uid, "I'd need sponsorship in Saudi")
    prefs = await mm.get_preferences(uid)
    assert prefs.work_auth == {"AE": "resident_visa", "SA": "needs_sponsorship"}
    r = await mm.observe(uid, "I have a visa")
    assert r.rejected and "which country" in r.rejected[0]


async def test_invalid_value_explains_why():
    ex = RuleExtractor().when("salary", cand("comp.expected_salary", "25000 per month"))
    store, llm, mm, uid, _ = await setup(ex)
    r = await mm.observe(uid, "salary 25000 per month")
    assert r.rejected == ["Couldn't save expected salary: currency is missing (e.g. AED, USD)."]


async def test_answers_close_pending_questions():
    ex = RuleExtractor().when("30 days", cand("availability.notice_period_days", 30))
    store, llm, mm, uid, _ = await setup(ex)
    q = PendingQuestion(user_id=uid, canonical_key="availability.notice_period_days", question_text="Notice period?")
    await store.insert_question(q)
    r = await mm.observe(uid, "30 days")
    assert r.answered_question_ids == [q.id]
    assert await store.open_questions(uid) == []
    # the extractor saw the open question
    assert "Notice period?" in llm.calls[-1][2]


async def test_inferred_preferences_stay_tentative_and_are_not_filters():
    ex = RuleExtractor().when("startups", {"statement": "Seems to prefer startups", "proposed_type": "PREFERENCE", "proposed_key": None, "explicitness": "inferred"})
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "I liked working at startups I guess")
    mems = list(store.memories.values())
    assert mems and mems[0].status == MemoryStatus.tentative
    assert (await mm.get_preferences(uid)).soft == []


async def test_profile_block_hides_salary_and_display_masks_it():
    ex = (RuleExtractor()
          .when("salary", cand("comp.expected_salary", "25k AED per month"))
          .when("skills", cand("skills.core", ["Python", "Kafka"])))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "salary 25k AED per month")
    await mm.observe(uid, "skills python kafka")
    block = await mm.get_profile_block(uid)
    assert "25" not in block and "on file" in block and "Python" in block
    shown = await mm.summary_for_display(uid)
    assert "25,000" not in shown and "••••" in shown
    revealed = await mm.summary_for_display(uid, reveal="salary")
    assert "25,000 AED/month" in revealed


async def test_forget_area_and_everything():
    ex = (RuleExtractor()
          .when("salary", cand("comp.expected_salary", "25k AED per month"))
          .when("city", cand("location.current_city", "Dubai")))
    store, llm, mm, uid, _ = await setup(ex)
    await mm.observe(uid, "salary 25k AED per month")
    await mm.observe(uid, "city dubai")
    assert await mm.forget(uid, "salary") == 1
    assert await mm.value(uid, "comp.expected_salary") is None
    assert await mm.value(uid, "location.current_city") == "Dubai"
    await mm.forget(uid, "everything")
    assert store.memories == {}
    assert store.events[-1].kind == OpKind.FORGET


async def test_missing_required_tracks_onboarding():
    store, llm, mm, uid, _ = await setup()
    before = {s.key for s in await mm.missing_required(uid)}
    await mm.propose(uid, [CandidateMemory(statement="email", proposed_key="contact.email", value="a@b.co")], Source(kind=SourceKind.user_chat))
    after = {s.key for s in await mm.missing_required(uid)}
    assert before - after == {"contact.email"}


async def test_episodes_recorded_by_agents():
    store, llm, mm, uid, _ = await setup()
    await mm.record_event(uid, "Skipped Account Executive at Acme: Not my field")
    eps = await store.find_memories(uid, type=MemoryType.EPISODE)
    assert len(eps) == 1 and eps[0].source.kind == SourceKind.agent_event
