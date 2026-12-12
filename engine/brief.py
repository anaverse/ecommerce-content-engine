"""Content briefs: parse them from a task description, then ground them in real data.

A brief is the description of a task on the content calendar (ClickUp, Asana, a
markdown file). Labelled fields keep it readable for people and parseable here:

    **Channel:** blog
    **Target Keyword:** weekend packing list
    **Content Angle:** ...
    **Featured Products:**
    - Everyday Backpack
    ---
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .data import Product, Review

CHANNELS = ("blog", "email", "social")

# Reasons a reviewer can give when rejecting a draft. The replacement brief carries
# the reason so the next draft takes a different approach instead of a reworded copy.
REJECTION_REASONS = {
    "wrong-tone": "Use a clearly different tone and voice.",
    "too-salesy": "Be purely useful: zero promotional language.",
    "wrong-products": "Feature only the products listed in this brief.",
    "too-long": "Be much more concise.",
    "too-short": "Go deeper: more detail and more practical help.",
    "wrong-timing": "Match the current season and moment exactly.",
    "needs-personality": "Add more personality and warmth.",
    "too-generic": "Say something only this store could say, backed by its reviews and products.",
}


@dataclass
class Brief:
    title: str
    channel: str
    keyword: str | None = None
    subject_line: str | None = None
    angle: str | None = None
    hook: str | None = None
    featured: list[str] = field(default_factory=list)
    rejection: str | None = None   # reason code from a rejected earlier draft


# A label with or without Markdown bold: "**Channel:** blog", "**Channel**: blog" or, when a
# task board hands over plain text, "Channel: blog".
def _label(label: str) -> str:
    return rf"^[ \t]*(?:\*\*)?{label}(?:\*\*)?:(?:\*\*)?"


def _field(text: str, label: str) -> str | None:
    m = re.search(_label(label) + r"[ \t]*(\S.*)", text, re.I | re.M)
    return m.group(1).strip() if m else None


ANY_LABEL = re.compile(_label(r"[A-Z][A-Za-z ]{1,40}"), re.M)
BULLET = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])[ \t]+")


def featured_products(description: str) -> list[str] | None:
    """The product names under "Featured Products". None when the brief has no such section.

    Accepts Markdown bullets and the plain-text form a task board's text export produces
    (bullets dropped, one name per line). The list ends at a blank line, a "---" rule or the
    next labelled field.
    """
    m = re.search(_label("Featured Products") + r"[ \t]*(.*)$", description, re.I | re.M)
    if not m:
        return None
    names: list[str] = []
    inline = m.group(1).strip()
    if inline:  # "Featured Products: Everyday Backpack, Rain Shell"
        names = [n.strip() for n in inline.split(",") if n.strip()]
    for line in description[m.end():].splitlines()[1:]:
        if not line.strip() or re.match(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$", line) or ANY_LABEL.match(line):
            break
        name = BULLET.sub("", line).strip()
        if name:
            names.append(name)
    return names


def parse(description: str, name: str | None = None, tags: list[str] | None = None) -> Brief:
    """Parse a task description. The channel comes from the field or, failing that, a task tag."""
    title = name
    if title is None:
        m = re.search(r"^#\s+(.+)$", description, re.M)
        title = m.group(1).strip() if m else "Untitled"

    channel = (_field(description, "Channel") or "").lower()
    if not channel:
        channel = next((t.lower() for t in tags or [] if t.lower() in CHANNELS), "")
    if channel not in CHANNELS:
        # Fail loudly: a brief without a channel would get the wrong format and waste a review.
        raise ValueError(f'Brief "{title}" has no channel. Add **Channel:** blog|email|social or a channel tag.')

    featured = featured_products(description)
    if featured == []:
        # A product section that parses to nothing must not fall back to "any active product":
        # the draft would be about the wrong products and still look grounded.
        raise ValueError(f'Brief "{title}" has a Featured Products section but no product names could be read from it.')
    featured = featured or []

    rejection = _field(description, "Rejection Context")
    if rejection:
        rejection = rejection.split()[0].strip(".,;").lower()

    return Brief(
        title=title, channel=channel,
        keyword=_field(description, "Target Keyword"),
        subject_line=_field(description, "Subject Line"),
        angle=_field(description, "Content Angle"),
        hook=_field(description, "Seasonal Hook") or _field(description, "Hook"),
        featured=featured, rejection=rejection,
    )


def load(path: str | Path) -> Brief:
    return parse(Path(path).read_text())


def match_products(brief: Brief, products: list[Product], limit: int = 10) -> list[Product]:
    """One product per featured name. With no featured names, the first active products."""
    active = [p for p in products if p.active]
    if not brief.featured:
        return active[:limit]
    picked: list[Product] = []
    for name in brief.featured:
        hits = [p for p in active if name.lower() in p.title.lower() and p not in picked]
        if hits:
            # The shortest matching title is usually the base product, not a bundle or variant.
            picked.append(min(hits, key=lambda p: len(p.title)))
    return picked


def pick_reviews(products: list[Product], reviews: list[Review], n: int = 3) -> list[Review]:
    """The best real reviews of the featured products. Deterministic, so a re-run gets the same grounding."""
    titles = {p.title.lower() for p in products}
    good = [r for r in reviews if r.rating >= 4 and r.product.lower() in titles and len(r.body) > 20]
    good.sort(key=lambda r: (-r.rating, -len(r.body), r.id))
    # Spread quotes across products before doubling up on one.
    out, seen = [], set()
    for r in good:
        if r.product not in seen:
            out.append(r)
            seen.add(r.product)
    out += [r for r in good if r not in out]
    return out[:n]
