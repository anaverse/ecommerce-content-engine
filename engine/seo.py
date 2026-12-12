"""Blog checks for classic search (title, meta, keyword placement) and AI search
(answer-first FAQ), plus the JSON-LD that makes both machine-readable."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .data import Product
    from .qa import Report


def parts(md: str) -> dict:
    title = re.search(r"^#\s+(.+)$", md, re.M)
    meta = re.search(r"^\*\*Meta Description:\*\*\s*(.+)$", md, re.M)
    author = re.search(r"^\*\*Author:\*\*\s*(.+)$", md, re.M)
    sections = re.findall(r"^##\s+(.+)$", md, re.M)
    faq = []
    m = re.search(r"^##\s+(FAQ|Frequently asked questions)\s*$(.*?)(?=^##\s|\Z)", md, re.M | re.S | re.I)
    if m:
        for q, a in re.findall(r"^###\s+(.+?\?)\s*$\n+(.+?)(?=^###\s|\Z)", m.group(2), re.M | re.S):
            faq.append((q.strip(), a.strip()))
    # Intro = text between the front lines and the first H2.
    body = re.split(r"^##\s", md, maxsplit=1, flags=re.M)[0]
    body = re.sub(r"^(#\s.*|\*\*(Meta Description|Author):\*\*.*)$", "", body, flags=re.M)
    return {
        "title": title.group(1).strip() if title else None,
        "meta": meta.group(1).strip() if meta else None,
        "author": author.group(1).strip() if author else None,
        "sections": [s for s in sections if not re.match(r"(FAQ|Frequently asked)", s, re.I)],
        "faq": faq,
        "intro": body.strip(),
    }


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0]


def check(md: str, keyword: str | None, products: list["Product"], r: "Report") -> None:
    from .qa import ERROR, WARN

    p = parts(md)
    kw = (keyword or "").lower()

    if not p["title"]:
        r.add("title", ERROR, "No H1 title.")
    else:
        if len(p["title"]) > 60:
            r.add("title-length", WARN, f'Title is {len(p["title"])} characters; search results cut off around 60.')
        if kw and kw not in p["title"].lower():
            r.add("keyword-title", WARN, f'Target keyword "{keyword}" is not in the title.')

    if not p["meta"]:
        r.add("meta", ERROR, "No **Meta Description:** line.")
    else:
        n = len(p["meta"])
        if not 120 <= n <= 160:
            r.add("meta-length", WARN, f"Meta description is {n} characters; aim for 120-160.")
        if kw and kw not in p["meta"].lower():
            r.add("keyword-meta", WARN, f'Target keyword "{keyword}" is not in the meta description.')

    if kw and kw not in " ".join(p["intro"].split()[:100]).lower():
        r.add("keyword-intro", WARN, f'Target keyword "{keyword}" is not in the first 100 words.')

    if len(p["sections"]) < 3:
        r.add("sections", WARN, f'{len(p["sections"])} section(s); three or more help both readers and search.')

    linked = {u.rstrip("/") for u in re.findall(r"\]\((https?://[^)]+)\)", md)}
    n_products = sum(1 for pr in products if pr.url.rstrip("/") in linked)
    if products and n_products < min(2, len(products)):
        r.add("product-links", WARN, f"{n_products} product link(s); link at least two so readers can act.")

    # AI search lifts direct answers. An answer that buries the point rarely gets cited.
    if len(p["faq"]) < 3:
        r.add("faq", WARN, f'{len(p["faq"])} FAQ question(s); three or more give AI search something to cite.')
    for q, a in p["faq"]:
        n = len(_first_sentence(a).split())
        if n > 40:
            r.add("answer-first", WARN, f"The answer's first sentence is {n} words; lead with a direct answer under 40.", q)


def schema(md: str, url: str | None = None) -> list[dict]:
    """JSON-LD for the article and its FAQ, ready for a <script type="application/ld+json"> tag."""
    p = parts(md)
    out = [{
        "@context": "https://schema.org",
        "@type": "BlogPosting",
        "headline": p["title"],
        "description": p["meta"],
        "author": {"@type": "Organization" if p["author"] and " team" in p["author"].lower() else "Person",
                   "name": p["author"]},
        **({"mainEntityOfPage": url} if url else {}),
    }]
    if p["faq"]:
        out.append({
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {"@type": "Question", "name": q,
                 "acceptedAnswer": {"@type": "Answer", "text": re.sub(r"\s+", " ", re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", a))}}
                for q, a in p["faq"]
            ],
        })
    return out


def schema_json(md: str, url: str | None = None) -> str:
    return json.dumps(schema(md, url), indent=2, ensure_ascii=False)
