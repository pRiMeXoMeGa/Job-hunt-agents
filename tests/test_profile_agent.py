"""Resume reading: hidden links, availability, projects."""
import io

from app.agents.profile_agent import ProfileAgent, extract_links, extract_text, fill_links_from_file
from app.db.memory_store import InMemoryStore
from app.llm.gateway import FakeLLM
from app.memory.manager import MemoryManager
from app.models.profile import CandidateProfile

from .conftest import load_fixture

BODY = load_fixture("resume.txt")


def make_pdf_with_links(urls: list[str]) -> bytes:
    """A small text PDF whose links sit behind clickable words, like most designed CVs."""
    from pypdf import PdfWriter
    from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject,
                               NameObject, TextStringObject)

    w = PdfWriter()
    page = w.add_blank_page(612, 792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): w._add_object(font)})})
    lines = BODY.splitlines() + ["LinkedIn  Github  Portfolio  Immediate Joiner"]
    ops = ["BT /F1 9 Tf 40 760 Td 11 TL"] + [f"({l.replace('(', '').replace(')', '')}) Tj T*" for l in lines] + ["ET"]
    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1", "replace"))
    page[NameObject("/Contents")] = w._add_object(stream)
    annots = ArrayObject()
    for i, url in enumerate(urls):
        annots.append(w._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject([FloatObject(40 + 60 * i), FloatObject(100), FloatObject(90 + 60 * i), FloatObject(112)]),
            NameObject("/A"): DictionaryObject({NameObject("/S"): NameObject("/URI"), NameObject("/URI"): TextStringObject(url)}),
        })))
    page[NameObject("/Annots")] = annots
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


URLS = ["mailto:a@b.co", "https://www.linkedin.com/in/aisha-example/", "https://github.com/aisha-example",
        "https://github.com/aisha-example/travel-ai", "https://aisha.dev/", "https://github.com/aisha-example"]


def test_pdf_links_are_read_and_appended_to_text():
    data = make_pdf_with_links(URLS)
    links = extract_links("cv.pdf", data)
    assert links == URLS[1:5]  # http(s) only, de-duplicated, in order
    text = extract_text("cv.pdf", data)
    assert "Links found in the file" in text and "https://www.linkedin.com/in/aisha-example/" in text


def test_docx_hyperlinks_are_read():
    import docx
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    d = docx.Document()
    for line in BODY.splitlines():
        d.add_paragraph(line)
    d.part.relate_to("https://www.linkedin.com/in/aisha-example/", RT.HYPERLINK, is_external=True)
    buf = io.BytesIO()
    d.save(buf)
    assert extract_links("cv.docx", buf.getvalue()) == ["https://www.linkedin.com/in/aisha-example/"]


def test_link_backup_picks_profiles_not_repositories():
    p = fill_links_from_file(CandidateProfile(), URLS[1:5])
    assert p.linkedin_url == "https://www.linkedin.com/in/aisha-example/"
    assert p.github_url == "https://github.com/aisha-example"
    assert p.portfolio_url is None  # left to the model, which sees the list
    kept = fill_links_from_file(CandidateProfile(linkedin_url="https://linkedin.com/in/x"), URLS[1:5])
    assert kept.linkedin_url == "https://linkedin.com/in/x"


async def test_availability_projects_and_links_are_saved():
    seen_prompts = []

    def parse(system, user):
        seen_prompts.append(user)
        return {
            "full_name": "Aisha Khan", "email": "aisha.khan@example.com", "notice_period_days": 0,
            "skills": ["Python", "Kafka"], "linkedin_url": None, "github_url": None,
            "portfolio_url": "https://aisha.dev/",
            "projects": [{"name": "Travel AI", "summary": "Multi-agent travel concierge",
                          "tech": ["LangGraph", "MCP"], "url": "https://github.com/aisha-example/travel-ai"}],
        }

    store = InMemoryStore()
    llm = FakeLLM({"resume_parsing": parse})
    mm = MemoryManager(store, llm)
    uid = (await store.get_or_create_user("test", "1")).id
    res = await ProfileAgent(store, llm, mm).ingest_resume(uid, "cv.pdf", make_pdf_with_links(URLS))

    assert "https://www.linkedin.com/in/aisha-example/" in seen_prompts[0]  # the model saw the hidden links
    assert await mm.value(uid, "links.linkedin") == "https://www.linkedin.com/in/aisha-example/"
    assert await mm.value(uid, "links.github") == "https://github.com/aisha-example"
    assert await mm.value(uid, "links.portfolio") == "https://aisha.dev/"
    assert await mm.value(uid, "availability.notice_period_days") == 0
    assert (await mm.value(uid, "experience.projects"))[0]["name"] == "Travel AI"
    block = await mm.get_profile_block(uid)
    assert "Travel AI: Multi-agent travel concierge [LangGraph, MCP]" in block
    missing = {s.key for s in await mm.missing_required(uid)}
    assert "links.linkedin" not in missing and "availability.notice_period_days" not in missing
    assert "Availability: immediately" in res.summary and "Projects: Travel AI" in res.summary
