# ecommerce-content-engine

**Blog, email and social drafts for an online store that only use real products and real reviews, and get checked before anyone has to read them.**

AI can draft content fast. For an online store, that speed only helps if a draft doesn't invent a product URL, misquote a customer or promise free shipping you don't offer. This engine is built around that. Every draft is grounded in the store's catalog and reviews, checked by a deterministic QA gate, and queued for a person to approve. Nothing publishes itself.

I built and ran the original as the content pipeline for an e-commerce store's content calendar. This version is generic: point it at any product catalog and review export.

![The QA gate on two sample drafts: one fails with six errors (free shipping, invented quote, unknown link...), one passes](docs/qa-gate.png)

*The QA gate on the sample drafts, run offline with no API key.*

## What it does

| Step | What happens |
|---|---|
| **Brief** | A task on the content calendar (ClickUp, or any markdown file) names the channel, the angle and the featured products |
| **Ground** | The engine pulls those products (live ones only) and the best real reviews of them, 4 stars and up |
| **Draft** | One prompt per channel: a blog post built for search and AI answers, an email in two A/B versions, or three social captions |
| **QA gate** | Deterministic checks, no model involved: invented links, made-up quotes, forbidden claims, leftover placeholders, format and SEO |
| **Repair** | If QA finds errors, the model gets one chance to fix them. If they're still there, the draft is marked failed instead of retrying forever |
| **Review** | The draft waits in a review queue. Approve it, or reject it with a reason; a rejection creates a replacement brief that tells the next draft what to change |

## How it works

```mermaid
flowchart TD
    T[Task moves to Writing<br/>ClickUp + n8n] --> G[Ground<br/>real products + reviews]
    G --> D[Draft<br/>Claude]
    D --> Q{QA gate}
    Q -->|errors| R[One repair pass]
    R --> Q2{QA gate}
    Q2 -->|still failing| NF[Needs fix<br/>with the reasons]
    Q -->|pass| IR[In review<br/>draft on the task + Slack]
    Q2 -->|pass| IR
    IR --> H{Reviewer}
    H -->|approve| A[Approved + logged]
    H -->|reject + reason| X[REDO task<br/>brief carries the reason]
    X --> G
```

The engine is plain Python with one dependency (the Anthropic SDK). [`n8n/content-dispatcher.json`](n8n/content-dispatcher.json) is the orchestration layer: a ClickUp status change triggers a draft, the result goes back to the task as a comment, and Slack pings the reviewer. The team never leaves the task board. Swap n8n for Make or Zapier: the engine only needs two HTTP calls.

## The decisions that matter

- **The model writes; code checks.** Every rule that can be checked deterministically is checked in code, so the same draft always gets the same verdict and the reviewer's time goes on taste, not fact-checking.
- **Quotes are copied, never written.** Every testimonial is matched word for word against the review export: any double- or curly-quoted span of 25+ characters, and any shorter one (straight single quotes too) that is attributed before or after (`"Love it" — Maya`, `Maya wrote, "Love it."`, `"Love it," she said.`) or set as a blockquote. Apostrophes are not mistaken for quotes. A paraphrased testimonial fails the gate just like an invented one.
- **Links come from the catalog.** Every destination (bare URLs, Markdown links, reference links, HTML `href`/`src`, quoted or not) is resolved against the store and must be a listed product or the store itself. Relative paths to unlisted pages, `mailto:`, `javascript:` and `//other-host` links all block the draft. An invented product URL is a 404 in a live email.
- **Claims are config, not code.** The promises a store can't make (free shipping it doesn't offer, a guarantee longer than its policy, unverifiable superlatives) live in [`config.example.toml`](config.example.toml) as rules with a reason the writer sees.
- **Refuse before spending.** A brief whose products aren't in the catalog is refused before the model is called; it would fail the gate anyway. So is a brief with a Featured Products section the parser can't read: guessing products would produce a well-grounded draft about the wrong thing. Briefs parse the same from Markdown or from a task board's plain-text export.
- **Pay once per request.** Each `/draft` call carries an event ID (the dispatcher sends one per status change); without one, the request is keyed on the task plus everything that shapes the draft (title, tags, the parsed brief), so an edited task is new work. The engine reserves the request in a small SQLite table before calling the model, under an owner token: a retried webhook gets the draft it already paid for, a duplicate that arrives mid-draft gets `409`, and a run that saved its draft but crashed before recording it is recovered rather than paid for twice. A reservation older than 15 minutes can be taken over. A draft is written to a private staging folder and moved into the review queue only while the worker still holds its reservation, in the same database transaction that records it as the request's (and the task's) draft, so a worker that lost its reservation discards its copy instead of publishing a second one. `/decide` acts on that recorded draft, never on the newest file. When a task is edited mid-draft, the newer revision's draft stays the task's draft even if the older request finishes last, and a `/decide` call that names a `draft_file` is refused if a newer draft replaced it. Upgrading from a version without the task table rebuilds it from finished requests. Each draft gets its own file, claimed atomically, and decisions on one draft are serialized, so concurrent requests never overwrite each other.
- **One repair, then a person.** One automatic fix is cheaper than a rejection. A second would mostly burn tokens on a draft that needs a human.
- **Rejections teach the next draft.** Reasons are a fixed list (`too-salesy`, `wrong-tone`, `too-generic`...), so the replacement prompt can say exactly what to do differently, and `decisions.jsonl` shows which problems keep coming back.
- **Built for AI search too.** Blog drafts need an FAQ where every answer starts with a direct sentence under 40 words, the format answer engines quote. The engine outputs `BlogPosting` and `FAQPage` JSON-LD to match.

## Try it without an API key

```bash
# What the model would be given for a brief: the products and quotes it may use
python3 -m engine prompt sample/briefs/blog-weekend-packing.md

# Run the QA gate on the example drafts
python3 -m engine check sample/drafts/blog-weekend-packing.md --brief sample/briefs/blog-weekend-packing.md
python3 -m engine check sample/drafts/email-rain-ready.fails-qa.md --brief sample/briefs/email-rain-ready.md

# Article + FAQ schema for a blog draft
python3 -m engine schema sample/drafts/blog-weekend-packing.md
```

The bad example shows what the gate is for:

```
QA FAIL: 6 error(s), 4 warning(s)
  ERROR free-shipping: Shipping is a flat rate on every order; there is no free shipping. [free shipping]
  ERROR unverifiable-superlative: Superlatives nobody can verify read as hype and invite complaints. [best rain jacket on the market]
  ERROR transactional-closer: Close on what the customer gets out of it, not on the sale. [Thanks for your business]
  WARN  generic-opener: Generic opener: start with something only this store would say. [as the seasons change]
  WARN  generic-opener: Generic opener: start with something only this store would say. [look no further]
  ERROR placeholder: Template placeholder left in the draft. [<headline>]
  ERROR unknown-link: Link is not a listed product URL or the store. [https://example-store.com/products/rain-pants]
  ERROR invented-quote: Quote does not appear in any review. [This jacket kept me dry through a hurricane, I'll never buy another b…]
  WARN  length: Version A is 67 words; aim for 120-300.
  WARN  length: Version B is 5 words; aim for 120-300.
```

The drafts in [`sample/drafts/`](sample/drafts) are hand-written examples of the output format for a fictional store; the catalog and reviews in [`sample/`](sample) are fictional too.

## Run it for a store

```bash
pip install anthropic
cp config.example.toml config.toml        # store name, voice, forbidden claims
export ANTHROPIC_API_KEY=...

python3 -m engine --products my-products.csv --reviews my-reviews.csv draft my-brief.md
python3 -m engine decide review/<draft>.md approve
python3 -m engine decide review/<draft>.md reject --reason too-salesy --note "reads like an ad"
```

Products and reviews are CSV exports (column names in [`sample/`](sample)). Drafts, briefs, schema and the decision log go to `review/`.

**With n8n:** run `CONTENT_ENGINE_SECRET=$(openssl rand -hex 32) python3 -m engine serve --host 0.0.0.0`, import the workflow, and follow the setup note pinned inside it: three credentials, your ClickUp team id and the engine URL.

## Code map

| Path | What |
|---|---|
| `engine/brief.py` | Parses briefs from task descriptions; picks the products and reviews to ground on |
| `engine/prompts.py` | Voice, per-channel format and the rules every draft follows |
| `engine/qa.py` | The QA gate: claims, links, quotes, placeholders, channel format |
| `engine/seo.py` | Title, meta, keyword placement, answer-first FAQ, JSON-LD |
| `engine/pipeline.py` | Ground → draft → QA → one repair |
| `engine/review_queue.py` | Staging and fenced publication, request reservations, approve/reject, replacement briefs, decision log |
| `engine/server.py`, `engine/service.py` | `/draft` and `/decide` for automation tools: shared-secret header checked before the body is read, strict `Content-Length` (ASCII digits only), read timeout, one paid draft per event ID |
| `n8n/content-dispatcher.json` | ClickUp → engine → comment, status and Slack; rejections become REDO tasks |

## Tests

```bash
python3 -m unittest discover -s tests -v   # offline: a fake model stands in for the API
```

## License

[MIT](LICENSE)
