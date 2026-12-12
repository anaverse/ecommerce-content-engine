"""Prompt assembly: one voice, three channel formats, and the facts the draft may use."""
from __future__ import annotations

from .brief import REJECTION_REASONS, Brief
from .config import Config
from .data import Product, Review

FORMATS = {
    "email": """Write TWO versions of the email with meaningfully different angles (headline, hook and framing), not word swaps.

Return markdown in exactly this shape:

━━━ VERSION A ━━━
## <headline: the benefit, not the setup>
### <one supporting line>
<1-2 sentence hook>
**Featured:**
- [<exact product title>](<exact product URL>): <one benefit>
**Why now:**
- <reason>
> "<quote copied word for word from a review below>" (<author>, <location>)
**<call-to-action text>**

━━━ VERSION B ━━━
<same shape, different angle>

120-300 words per version. Scannable: bold, bullets, white space, no dense paragraphs.""",

    "blog": """Write one article that ranks in search and answers well in AI search.

Return markdown in exactly this shape:

# <title, 60 characters or fewer, containing the target keyword>
**Meta Description:** <120-160 characters, containing the target keyword>
**Author:** {author}

<intro: 2 short paragraphs; use the target keyword in the first 100 words>

## <section>
...at least three sections. Short paragraphs (2-3 sentences), tables and lists over walls of text.
Link at least two products inline as [<exact title>](<exact URL>).

## FAQ
### <a question people actually search>?
<Answer in the first sentence, 40 words or fewer. Then one or two supporting lines.>
...at least three questions.""",

    "social": """Write three captions for one post, each a different hook (question, bold claim, mini story).

Return markdown in exactly this shape:

## Option 1
<hook line>
<2-4 short lines>
<call to action>
<3-5 hashtags>

## Option 2
...

## Option 3
...

Under 150 words per option. Name products by their exact titles; no links in captions.""",
}

RULES = """RULES
- Use ONLY the products listed, with their exact titles and URLs. Never invent a product, price or URL.
- Quote ONLY the reviews listed, word for word. Never invent or paraphrase a testimonial.
- No generic openers ("In today's fast-paced world", "Look no further"...).
- No promises about shipping, returns or guarantees unless they appear in the brief.
- Proofread last: product names exactly as listed, no truncated or merged words, every link complete."""


def system_prompt(cfg: Config, channel: str) -> str:
    fmt = FORMATS[channel].replace("{author}", cfg.author)
    return (
        f"You write {channel} content for {cfg.name}, {cfg.description}.\n"
        f"Voice: {cfg.voice}\n\n{fmt}\n\n{RULES}\n\nReturn only the markdown, no preamble."
    )


def user_prompt(brief: Brief, products: list[Product], reviews: list[Review], store_url: str) -> str:
    lines = [f"BRIEF: {brief.title}"]
    for label, value in (("Target keyword", brief.keyword), ("Subject line", brief.subject_line),
                         ("Angle", brief.angle), ("Hook", brief.hook)):
        if value:
            lines.append(f"{label}: {value}")

    if products:
        lines.append("\nPRODUCTS (the only ones you may mention):")
        for p in products:
            lines.append(f"- {p.title} | {p.url} | {p.price} | {p.description[:200]}")
    else:
        lines.append(f"\nNo products for this brief: give useful advice and link only to {store_url}.")

    if reviews:
        lines.append("\nREVIEWS (the only quotes you may use):")
        for r in reviews:
            who = f"{r.author}, {r.location}" if r.location else r.author
            lines.append(f'- "{r.body}" ({who}, about {r.product})')

    if brief.rejection:
        how = REJECTION_REASONS.get(brief.rejection, "Take a fundamentally different approach.")
        lines.append(
            f"\nREPLACEMENT DRAFT: an earlier draft was rejected as '{brief.rejection}'. {how}\n"
            "Do not reuse the obvious first-draft headline, structure or angle."
        )
    return "\n".join(lines)


def build(cfg: Config, brief: Brief, products: list[Product], reviews: list[Review]) -> tuple[str, str]:
    return system_prompt(cfg, brief.channel), user_prompt(brief, products, reviews, cfg.url)
