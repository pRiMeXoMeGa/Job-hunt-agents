"""Pick the parts of a profile most relevant to a given job (no AI, no cost).

Used so the matching agent sees, for each role, the achievements that relate
to the job at hand (e.g. OCR work for a document-AI posting) instead of
always the first two bullets.
"""
from __future__ import annotations

import re

_STOP = set("""
a an the and or of to in on at for with by from as is are was were be been being this that these those it its
we you our your their they them he she his her i me my will would should can could may might must shall
about across after all also any into more most other over per such than then there through under up very via
using use used new team teams work working role roles job jobs experience years year strong ability skills skill
including include includes etc help helps build built building develop developed developing based within
engineer engineers engineering developer developers development senior junior staff principal lead led leading
manager managers specialist associate intern head
""".split())

_WORD = re.compile(r"[a-z0-9][a-z0-9+#./-]*[a-z0-9+#]|[a-z0-9]")


def _stem(w: str) -> str:
    """Very light stemming so 'documents'/'document' and 'pipelines'/'pipeline' match."""
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def terms(text: str) -> set[str]:
    words = {w.strip("./-") for w in _WORD.findall(text.lower())}
    return {_stem(w) for w in words if len(w) >= 2 and w not in _STOP and not w.isdigit()}


def score(text: str, job_terms: set[str], title_terms: set[str]) -> int:
    t = terms(text)
    return len(t & job_terms) + 2 * len(t & title_terms)


def top_relevant(items: list[str], focus: str, title: str, k: int) -> list[str]:
    """The k most relevant items, kept in their original order. Ties keep earlier items."""
    if k <= 0 or not items:
        return []
    job_terms, title_terms = terms(focus), terms(title)
    ranked = sorted(range(len(items)), key=lambda i: (-score(items[i], job_terms, title_terms), i))
    keep = sorted(ranked[:k])
    return [items[i] for i in keep]


def order_by_relevance(items: list[str], focus: str, title: str) -> list[str]:
    job_terms, title_terms = terms(focus), terms(title)
    return [x for _, _, x in sorted(((-score(x, job_terms, title_terms), i, x) for i, x in enumerate(items)))]
