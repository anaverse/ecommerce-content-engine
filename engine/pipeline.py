"""Brief in, reviewed-ready draft out: ground → prompt → draft → QA → one repair pass."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

from . import llm, prompts, qa
from .brief import Brief, match_products, pick_reviews
from .config import Config
from .data import Product, Review

Complete = Callable[[str, str, str, int], str]
# Room for the draft plus the model's thinking, which counts toward the same limit.
MAX_TOKENS = {"blog": 16000, "email": 12000, "social": 10000}


@dataclass
class Result:
    brief: Brief
    draft: str
    report: qa.Report
    products: list[Product]
    reviews: list[Review]
    attempts: int = 1
    model: str = ""
    sources: list[str] = field(default_factory=list)


def strip_fences(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^```(?:markdown|md)?\s*\n", "", t)
    return re.sub(r"\n```\s*$", "", t).strip()


def ground(brief: Brief, products: list[Product], reviews: list[Review]) -> tuple[list[Product], list[Review]]:
    picked = match_products(brief, products)
    return picked, pick_reviews(picked, reviews)


def run(cfg: Config, brief: Brief, products: list[Product], reviews: list[Review],
        complete: Complete | None = None, repair: bool = True) -> Result:
    complete = complete or llm.complete
    picked, quotes = ground(brief, products, reviews)
    if not picked and not quotes:
        # Refuse before paying for a draft that QA would reject as ungrounded anyway.
        raise ValueError(f'Nothing grounds "{brief.title}": none of its featured products is in the catalog.')

    system, user = prompts.build(cfg, brief, picked, quotes)
    max_tokens = MAX_TOKENS[brief.channel]
    draft = strip_fences(complete(cfg.draft_model, system, user, max_tokens))
    report = qa.check(draft, brief.channel, cfg, picked, quotes, brief.keyword)
    attempts = 1

    # One repair pass on errors only: cheaper than a person rejecting it, and capped so a
    # stubborn failure goes to review marked as failed instead of looping on spend.
    if repair and not report.passed:
        errors = "\n".join(f"- {v.rule}: {v.detail} {v.match}".rstrip() for v in report.violations if v.severity == qa.ERROR)
        fix = f"{user}\n\nYOUR DRAFT:\n{draft}\n\nIt failed these checks. Fix them and return the full corrected markdown:\n{errors}"
        draft = strip_fences(complete(cfg.draft_model, system, fix, max_tokens))
        report = qa.check(draft, brief.channel, cfg, picked, quotes, brief.keyword)
        attempts = 2

    sources = [f"product:{p.handle}" for p in picked] + [f"review:{r.id}" for r in quotes]
    return Result(brief, draft, report, picked, quotes, attempts, cfg.draft_model, sources)
