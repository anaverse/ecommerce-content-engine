"""CLI: python -m engine <command>.

  prompt  <brief>                 show the grounded prompt (no API call)
  draft   <brief>                 draft, QA, and queue for review (needs ANTHROPIC_API_KEY)
  check   <draft> --brief <brief> run the QA gate on any draft (no API call)
  schema  <blog draft>            print the article + FAQ JSON-LD
  decide  <draft> approve|reject  record a review decision
  serve                           HTTP endpoint (/draft, /decide) for n8n or any automation tool
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import brief as briefs
from . import config, pipeline, prompts, qa, review_queue, seo
from .data import load_products, load_reviews

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="engine", description="Grounded e-commerce content drafts with a QA gate.")
    ap.add_argument("--config")
    ap.add_argument("--products", default=str(ROOT / "sample/products.csv"))
    ap.add_argument("--reviews", default=str(ROOT / "sample/reviews.csv"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prompt"); p.add_argument("brief")
    p = sub.add_parser("draft"); p.add_argument("brief"); p.add_argument("--out", default="review")
    p.add_argument("--no-repair", action="store_true")
    p = sub.add_parser("check"); p.add_argument("draft"); p.add_argument("--brief", required=True)
    p = sub.add_parser("schema"); p.add_argument("draft"); p.add_argument("--url")
    p = sub.add_parser("decide"); p.add_argument("draft"); p.add_argument("decision", choices=["approve", "reject"])
    p.add_argument("--reason", choices=list(briefs.REJECTION_REASONS)); p.add_argument("--note", default="")
    p = sub.add_parser("serve"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8787)
    p.add_argument("--out", default="review")

    a = ap.parse_args(argv)
    cfg = config.load(a.config)
    products, reviews = load_products(a.products), load_reviews(a.reviews)

    if a.cmd == "prompt":
        b = briefs.load(a.brief)
        picked, quotes = pipeline.ground(b, products, reviews)
        system, user = prompts.build(cfg, b, picked, quotes)
        print(f"=== SYSTEM ===\n{system}\n\n=== USER ===\n{user}")

    elif a.cmd == "draft":
        b = briefs.load(a.brief)
        result = pipeline.run(cfg, b, products, reviews, repair=not a.no_repair)
        path = review_queue.save(result, Path(a.brief).read_text(), a.out)
        print(result.report.text())
        print(f"Queued for review: {path}")

    elif a.cmd == "check":
        b = briefs.load(a.brief)
        picked, quotes = pipeline.ground(b, products, reviews)
        _, text = review_queue.read(a.draft)
        report = qa.check(text, b.channel, cfg, picked, quotes, b.keyword)
        print(report.text())
        return 0 if report.passed else 1

    elif a.cmd == "schema":
        _, text = review_queue.read(a.draft)
        print(seo.schema_json(text, a.url))

    elif a.cmd == "decide":
        if a.decision == "reject" and not a.reason:
            ap.error("reject needs --reason")
        replacement = review_queue.decide(a.draft, a.decision, a.reason, a.note)
        print(f"{'approved' if a.decision == 'approve' else 'rejected'}: {a.draft}")
        if replacement:
            print(f"Replacement brief: {replacement}\nDraft it with: python -m engine draft {replacement}")

    elif a.cmd == "serve":
        from .server import serve
        from .service import handlers

        serve(handlers(cfg, products, reviews, a.out), a.host, a.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
