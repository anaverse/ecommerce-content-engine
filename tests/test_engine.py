"""Offline tests: no API key, no network. A fake model stands in for the LLM."""
from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from engine import brief as briefs
from engine import config, llm, pipeline, prompts, qa, review_queue, seo
from engine.data import load_products, load_reviews
from engine import server
from engine.server import authorize, handle
from engine.service import handlers

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample"
CFG = config.load(ROOT / "config.example.toml")
PRODUCTS = load_products(SAMPLE / "products.csv")
REVIEWS = load_reviews(SAMPLE / "reviews.csv")


def grounded(name: str):
    b = briefs.load(SAMPLE / "briefs" / f"{name}.md")
    return (b, *pipeline.ground(b, PRODUCTS, REVIEWS))


def check_sample(draft: str, brief: str) -> qa.Report:
    b, products, reviews = grounded(brief)
    return qa.check((SAMPLE / "drafts" / f"{draft}.md").read_text(), b.channel, CFG, products, reviews, b.keyword)


class BriefTests(unittest.TestCase):
    def test_parse_fields(self):
        b = briefs.load(SAMPLE / "briefs/blog-weekend-packing.md")
        self.assertEqual(b.channel, "blog")
        self.assertEqual(b.keyword, "weekend packing list")
        self.assertEqual(b.featured, ["Weekender Duffel", "Packing Cubes", "Everyday Backpack"])

    def test_channel_from_tag_and_missing_channel(self):
        self.assertEqual(briefs.parse("Some brief", name="X", tags=["Email", "q4"]).channel, "email")
        with self.assertRaises(ValueError):
            briefs.parse("No channel here", name="X")

    def test_rejection_reason(self):
        b = briefs.parse("**Channel:** email\n**Rejection Context:** too-salesy (felt pushy)", name="X")
        self.assertEqual(b.rejection, "too-salesy")

    def test_grounding_skips_inactive_and_low_ratings(self):
        b = briefs.parse("**Channel:** blog\n**Featured Products:**\n- Merino Crew Socks\n- Insulated Bottle\n", name="X")
        products = briefs.match_products(b, PRODUCTS)
        self.assertEqual([p.title for p in products], ["Insulated Bottle 20oz"])   # socks are a draft product
        reviews = briefs.pick_reviews(products, REVIEWS)
        self.assertEqual([r.id for r in reviews], ["R108"])                       # the 2-star review is left out


class FeaturedProductsTests(unittest.TestCase):
    def test_markdown_and_plain_text_give_the_same_products(self):
        md = "# T\n**Channel:** blog\n**Featured Products:**\n- Everyday Backpack\n- Desk Lamp\n---\nNotes"
        plain = "T\nChannel: blog\nFeatured Products:\nEveryday Backpack\nDesk Lamp\n\nTarget Keyword: desk"
        self.assertEqual(briefs.parse(md).featured, ["Everyday Backpack", "Desk Lamp"])
        self.assertEqual(briefs.parse(plain).featured, ["Everyday Backpack", "Desk Lamp"])
        self.assertEqual((briefs.parse(plain).channel, briefs.parse(plain).keyword), ("blog", "desk"))

    def test_unreadable_product_section_is_refused_not_guessed(self):
        with self.assertRaises(ValueError):
            briefs.parse("**Channel:** blog\n**Featured Products:**\n\nsee the attached doc", name="X")

    def test_no_section_still_falls_back_to_the_catalog(self):
        self.assertEqual(briefs.parse("**Channel:** email", name="X").featured, [])


class PromptTests(unittest.TestCase):
    def test_prompt_lists_only_grounding(self):
        b, products, reviews = grounded("email-rain-ready")
        system, user = prompts.build(CFG, b, products, reviews)
        self.assertIn("VERSION A", system)
        self.assertIn("https://example-store.com/products/rain-jacket", user)
        self.assertNotIn("desk-lamp", user)
        self.assertIn("Hana O.", user)

    def test_replacement_prompt_carries_reason(self):
        b, products, reviews = grounded("email-rain-ready")
        b.rejection = "too-salesy"
        _, user = prompts.build(CFG, b, products, reviews)
        self.assertIn("rejected as 'too-salesy'", user)
        self.assertIn("zero promotional language", user)


class QATests(unittest.TestCase):
    def test_sample_drafts_pass(self):
        for name in ("blog-weekend-packing", "email-rain-ready", "social-desk-setup"):
            report = check_sample(name, name)
            self.assertTrue(report.passed, f"{name}:\n{report.text()}")

    def test_bad_draft_is_caught(self):
        report = check_sample("email-rain-ready.fails-qa", "email-rain-ready")
        self.assertFalse(report.passed)
        rules = {v.rule for v in report.violations}
        for expected in ("free-shipping", "unverifiable-superlative", "transactional-closer", "placeholder",
                         "unknown-link", "invented-quote", "generic-opener"):
            self.assertIn(expected, rules)

    def test_quote_must_be_verbatim(self):
        b, products, reviews = grounded("social-desk-setup")
        draft = (SAMPLE / "drafts/social-desk-setup.md").read_text().replace("My neck pain is gone", "My back pain is gone")
        rules = {v.rule for v in qa.check(draft, "social", CFG, products, reviews).violations}
        self.assertIn("invented-quote", rules)

    def test_every_link_form_is_checked(self):
        b, products, reviews = grounded("social-desk-setup")
        ok_url = products[0].url
        cases = {
            "[x](/products/invented)": True,            # relative path resolved against the store
            "[x](//evil.example/p)": True,               # protocol-relative
            "[x](javascript:alert(1))": True,
            "[x](mailto:support)": True,
            "[x][1]\n\n[1]: https://evil.example/": True,  # reference definition
            '<a href="https://evil.example/">x</a>': True,
            '<a href=/pages/invented>x</a>': True,         # unquoted relative href
            "<img src=//evil.example/x.png>": True,        # unquoted src
            f"[{products[0].title}](<{ok_url}>)": False,
            f"[{products[0].title}]({ok_url.replace('example-store.com', 'Example-Store.com')}/)": False,  # host case, slash
        }
        for snippet, bad in cases.items():
            rules = {v.rule for v in qa.check(f"{products[0].title}. {snippet}", "blog", CFG, products, reviews).violations}
            self.assertEqual("unknown-link" in rules, bad, snippet)

    def test_short_attributed_quotes_are_checked(self):
        b, products, reviews = grounded("social-desk-setup")
        base = f"{products[0].title} is here. "
        for snippet in ('"Best buy ever" — Maya L.', '"Love it" (Tom R.)', '\n> "Changed my life"',
                        'Maya wrote, “Perfect fit.”', 'According to Tom: "Five stars."',
                        '“Perfect fit,” she said.', '"Great bag," says Maya.', '"So comfy," Tom R. added.',
                        '‘Perfect fit,’ she said.', "'Perfect fit,' she said.", "\n> 'Changed my life'",
                        '‘This one has lasted through a whole year of commuting’', "'It's perfect,' she said.",
                        "Maya wrote, 'It's perfect.'"):
            rules = {v.rule for v in qa.check(base + snippet, "blog", CFG, products, reviews).violations}
            self.assertIn("invented-quote", rules, snippet)
        # A short quoted word that isn't a testimonial stays allowed.
        # Neither do apostrophes, or a short single-quoted word with no attribution.
        for snippet in ('Our "everyday" range.', "It’s the team’s pick and it's ours too.",
                        "Our 'everyday' range.", "The store's 'desk' and the customers' 'office' bundles."):
            rules = {v.rule for v in qa.check(base + snippet, "blog", CFG, products, reviews).violations}
            self.assertNotIn("invented-quote", rules, snippet)

    def test_email_needs_two_versions(self):
        b, products, reviews = grounded("email-rain-ready")
        draft = (SAMPLE / "drafts/email-rain-ready.md").read_text().split("━━━ VERSION B")[0]
        self.assertIn("ab-versions", {v.rule for v in qa.check(draft, "email", CFG, products, reviews).violations})


class SeoTests(unittest.TestCase):
    def test_blog_parts(self):
        p = seo.parts((SAMPLE / "drafts/blog-weekend-packing.md").read_text())
        self.assertLessEqual(len(p["title"]), 60)
        self.assertEqual(len(p["faq"]), 3)
        self.assertGreaterEqual(len(p["sections"]), 3)

    def test_warnings_for_weak_seo(self):
        b, products, reviews = grounded("blog-weekend-packing")
        weak = "# Packing\n**Meta Description:** short\n\nHello.\n\n## One\nText.\n"
        rules = {v.rule for v in qa.check(weak, "blog", CFG, products, reviews, b.keyword).violations}
        for expected in ("keyword-title", "meta-length", "keyword-intro", "sections", "faq", "product-links"):
            self.assertIn(expected, rules)

    def test_schema(self):
        out = seo.schema((SAMPLE / "drafts/blog-weekend-packing.md").read_text(), "https://example-store.com/blogs/x")
        self.assertEqual([s["@type"] for s in out], ["BlogPosting", "FAQPage"])
        self.assertEqual(len(out[1]["mainEntity"]), 3)
        self.assertNotIn("](", json.dumps(out))   # markdown links flattened to text


class PipelineTests(unittest.TestCase):
    def test_repair_pass_fixes_a_failed_draft(self):
        b, *_ = grounded("email-rain-ready")
        bad = (SAMPLE / "drafts/email-rain-ready.fails-qa.md").read_text()
        good = (SAMPLE / "drafts/email-rain-ready.md").read_text()
        calls = []

        def fake(model, system, user, max_tokens):
            calls.append(user)
            return f"```markdown\n{bad if len(calls) == 1 else good}\n```"

        result = pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=fake)
        self.assertTrue(result.report.passed)
        self.assertEqual(result.attempts, 2)
        self.assertIn("invented-quote", calls[1])            # the repair prompt names the failures
        self.assertFalse(result.draft.startswith("```"))

    def test_refuses_ungrounded_brief(self):
        b = briefs.parse("**Channel:** blog\n**Featured Products:**\n- Snow Boots\n", name="X")
        with self.assertRaises(ValueError):
            pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=lambda *a: self.fail("model should not be called"))


# What an SDK reply looks like: a list of typed blocks, where a thinking block has no `.text`.
THINKING = SimpleNamespace(type="thinking", thinking="", signature="sig")


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def fake_anthropic(create):
    """Stand in for the SDK: `create` gets the request's keyword arguments and returns a reply."""
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    return mock.patch.dict(sys.modules, {"anthropic": SimpleNamespace(Anthropic=lambda: client)})


def reply(*blocks, stop_reason="end_turn"):
    return lambda **kw: SimpleNamespace(content=list(blocks), stop_reason=stop_reason)


def thinks_first(answer, answer_tokens, thinking_tokens=3000):
    """A model whose thinking uses up part of max_tokens before the answer starts."""
    def create(**kw):
        if kw["max_tokens"] < thinking_tokens + answer_tokens:
            return SimpleNamespace(content=[THINKING], stop_reason="max_tokens")
        return SimpleNamespace(content=[THINKING, text_block(answer)], stop_reason="end_turn")
    return create


class LlmTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test"})
        env.start()
        self.addCleanup(env.stop)

    def test_plain_reply(self):
        with fake_anthropic(reply(text_block("Hello."))):
            self.assertEqual(llm.complete("m", "s", "u"), "Hello.")

    def test_skips_thinking_and_joins_the_text_blocks(self):
        with fake_anthropic(reply(THINKING, text_block("Hello "), text_block("there."))):
            self.assertEqual(llm.complete("m", "s", "u"), "Hello there.")

    def test_cut_off_reply_names_the_limit(self):
        for blocks in ([THINKING], [THINKING, text_block("Half an ans")]):
            with self.subTest(blocks=len(blocks)), fake_anthropic(reply(*blocks, stop_reason="max_tokens")):
                with self.assertRaisesRegex(ValueError, "max_tokens"):
                    llm.complete("m", "s", "u")

    def test_refused_or_empty_reply_names_the_stop_reason(self):
        for blocks, stop in (([], "refusal"), ([text_block("I can")], "refusal"), ([THINKING], "end_turn")):
            with self.subTest(stop=stop, blocks=len(blocks)), fake_anthropic(reply(*blocks, stop_reason=stop)):
                with self.assertRaisesRegex(ValueError, stop):
                    llm.complete("m", "s", "u")

    def test_limits_leave_room_for_thinking(self):
        for name, answer_tokens in (("blog-weekend-packing", 6000), ("email-rain-ready", 3000), ("social-desk-setup", 1500)):
            good = (SAMPLE / f"drafts/{name}.md").read_text()
            with self.subTest(name), fake_anthropic(thinks_first(good, answer_tokens)):
                result = pipeline.run(CFG, grounded(name)[0], PRODUCTS, REVIEWS)
                self.assertTrue(result.report.passed)

    def test_server_reports_a_cut_off_draft(self):
        body = json.dumps({"description": (SAMPLE / "briefs/email-rain-ready.md").read_text()}).encode()
        with tempfile.TemporaryDirectory() as tmp, fake_anthropic(reply(THINKING, stop_reason="max_tokens")):
            code, payload = handle("/draft", body, "s", "s", handlers(CFG, PRODUCTS, REVIEWS, tmp))
        self.assertEqual(code, 422)
        self.assertIn("max_tokens", payload["error"])


class QueueAndServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        self.routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=lambda *a: good)
        self.brief = (SAMPLE / "briefs/social-desk-setup.md").read_text()

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, route, body, secret="s" * 32):
        return handle(route, json.dumps(body).encode(), secret, "s" * 32, self.routes)

    def test_auth(self):
        code, _ = self.call("/draft", {"description": self.brief}, secret="wrong")
        self.assertEqual(code, 401)
        code, _ = handle("/draft", b"{}", None, "s" * 32, self.routes)
        self.assertEqual(code, 401)

    def test_bad_requests(self):
        self.assertEqual(handle("/draft", b"not json", "s" * 32, "s" * 32, self.routes)[0], 400)
        self.assertEqual(self.call("/draft", {"name": "x"})[0], 400)
        self.assertEqual(self.call("/draft", {"description": "no channel"})[0], 422)
        self.assertEqual(self.call("/nope", {})[0], 404)

    def test_draft_then_reject_makes_a_replacement(self):
        code, res = self.call("/draft", {"task_id": "T1", "description": self.brief})
        self.assertEqual((code, res["status"], res["title"]), (200, "in-review", "Desk setup in three upgrades"))

        code, res = self.call("/decide", {"task_id": "T1", "decision": "reject", "reason": "too-salesy"})
        self.assertEqual((code, res["status"]), (200, "rejected"))
        self.assertIn("**Rejection Context:** too-salesy", res["replacement_brief"])
        self.assertEqual(briefs.parse(res["replacement_brief"]).rejection, "too-salesy")

        log = [json.loads(line) for line in (self.out / "decisions.jsonl").read_text().splitlines()]
        self.assertEqual(log[0]["reason"], "too-salesy")

    def test_cannot_approve_a_qa_failure(self):
        bad = (SAMPLE / "drafts/email-rain-ready.fails-qa.md").read_text()
        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=lambda *a: bad)
        brief = (SAMPLE / "briefs/email-rain-ready.md").read_text()
        code, res = handle("/draft", json.dumps({"task_id": "T2", "description": brief}).encode(), "k" * 20, "k" * 20, routes)
        self.assertEqual(res["status"], "qa-failed")
        code, res = handle("/decide", json.dumps({"task_id": "T2", "decision": "approve"}).encode(), "k" * 20, "k" * 20, routes)
        self.assertEqual(code, 422)

    def test_retried_delivery_returns_the_same_draft_without_paying_again(self):
        calls = []
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=lambda *a: calls.append(1) or good)
        body = json.dumps({"task_id": "T9", "event_id": "T9:h1", "description": self.brief}).encode()
        first = handle("/draft", body, "k" * 20, "k" * 20, routes)[1]
        again = handle("/draft", body, "k" * 20, "k" * 20, routes)[1]
        self.assertEqual(len(calls), 1)
        self.assertTrue(again["duplicate"])
        self.assertEqual(first["draft_file"], again["draft_file"])
        # A new status change is a new event and gets a fresh draft.
        handle("/draft", body.replace(b"T9:h1", b"T9:h2"), "k" * 20, "k" * 20, routes)
        self.assertEqual(len(calls), 2)

    def test_concurrent_duplicate_is_refused_while_in_progress(self):
        gate, started = threading.Event(), threading.Event()
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()

        def slow(*a):
            started.set()
            gate.wait(5)
            return good

        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=slow)
        body = json.dumps({"task_id": "T8", "event_id": "e1", "description": self.brief}).encode()
        with ThreadPoolExecutor(1) as pool:
            fut = pool.submit(handle, "/draft", body, "k" * 20, "k" * 20, routes)
            started.wait(5)
            self.assertEqual(handle("/draft", body, "k" * 20, "k" * 20, routes)[0], 409)
            gate.set()
            self.assertEqual(fut.result()[0], 200)

    def test_failed_draft_releases_the_reservation(self):
        def boom(*a):
            raise TimeoutError("model down")
        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=boom)
        body = {"task_id": "T7", "event_id": "e7", "description": self.brief}
        with self.assertRaises(TimeoutError):
            routes["/draft"](body)
        self.assertEqual(self.call("/draft", body)[0], 200)   # the retry is not stuck as "in progress"

    def test_concurrent_saves_never_share_a_file(self):
        b, *_ = grounded("social-desk-setup")
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        result = pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=lambda *a: good)
        with ThreadPoolExecutor(8) as pool:
            paths = list(pool.map(lambda i: review_queue.save(result, self.brief, self.out, task_id=f"C{i}"), range(16)))
        self.assertEqual(len(set(paths)), 16)
        self.assertEqual(sorted(review_queue.read(p)[0]["task_id"] for p in paths), sorted(f"C{i}" for i in range(16)))

    def test_headers_are_checked_before_the_body(self):
        ok, secret = "s" * 32, "s" * 32
        self.assertEqual(authorize("/draft", "wrong", secret, self.routes, "-1")[0], 401)   # auth first
        self.assertEqual(authorize("/draft", ok, secret, self.routes, None)[0], 411)
        for bad in ("-1", "abc", "1e3", ""):
            self.assertEqual(authorize("/draft", ok, secret, self.routes, bad)[0], 400, bad)
        self.assertEqual(authorize("/draft", ok, secret, self.routes, str(server.MAX_BODY + 1))[0], 413)
        self.assertEqual(authorize("/draft", ok, secret, self.routes, "12"), 12)

    def test_malformed_lengths_are_400_before_int(self):
        ok = "s" * 32
        for bad in ("١٢", "²", "9" * 40, "1 2"):   # Unicode digits isdigit() accepts, a huge number, a space
            self.assertEqual(authorize("/draft", ok, ok, self.routes, bad)[0], 400, bad)

    def test_stale_owner_cannot_complete_or_release_after_takeover(self):
        first, _ = review_queue.reserve(self.out, "k1", now=0)
        second, _ = review_queue.reserve(self.out, "k1", now=review_queue.STALE_AFTER + 1)   # takeover
        self.assertNotEqual(first, second)
        with self.assertRaises(review_queue.LostReservation):
            review_queue.complete_request(self.out, "k1", first, {"draft_file": "old.md"})
        review_queue.release(self.out, "k1", first)                 # no effect: not the owner
        with self.assertRaises(review_queue.InProgress):
            review_queue.reserve(self.out, "k1", now=review_queue.STALE_AFTER + 2)
        review_queue.complete_request(self.out, "k1", second, {"draft_file": "new.md"})
        self.assertEqual(review_queue.reserve(self.out, "k1")[1], {"draft_file": "new.md"})

    def test_saved_but_unrecorded_draft_is_returned_not_paid_for_again(self):
        calls = []
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=lambda *a: calls.append(1) or good)
        body = {"task_id": "T5", "event_id": "e5", "description": self.brief}
        first = routes["/draft"](body)
        # Simulate a crash between saving the draft and recording the response.
        db = review_queue._requests(self.out)
        db.execute("UPDATE requests SET response = NULL, started = 0")
        db.close()
        again = routes["/draft"](body)
        self.assertEqual(len(calls), 1)
        self.assertEqual((again["draft_file"], again["duplicate"]), (first["draft_file"], True))

    def test_retitled_or_retagged_task_is_a_new_request(self):
        calls = []
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=lambda *a: calls.append(1) or good)
        routes["/draft"]({"task_id": "T6", "name": "Desk setup", "description": self.brief})
        self.assertTrue(routes["/draft"]({"task_id": "T6", "name": "Desk setup", "description": self.brief})["duplicate"])
        routes["/draft"]({"task_id": "T6", "name": "Desk setup, take two", "description": self.brief})
        routes["/draft"]({"task_id": "T6", "name": "Desk setup", "tags": ["social", "q3"], "description": self.brief})
        self.assertEqual(len(calls), 3)

    def test_concurrent_decisions_on_one_draft_stay_consistent(self):
        self.call("/draft", {"task_id": "T4", "description": self.brief})
        path = review_queue.draft_for_task(self.out, "T4")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda i: review_queue.decide(path, "reject", "too-salesy", f"n{i}"), range(16)))
        meta, _ = review_queue.read(path)
        self.assertEqual(meta["status"], "rejected")
        self.assertEqual(len((self.out / "decisions.jsonl").read_text().splitlines()), 16)
        self.assertEqual(list(self.out.glob(".*.tmp")), [])

    def test_stale_worker_never_publishes_its_draft(self):
        """A worker that ran past STALE_AFTER: another took the request over and published. The
        stale worker's copy is discarded, never enters the queue, and /decide acts on the winner."""
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        b, *_ = grounded("social-desk-setup")
        result = pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=lambda *a: good)
        stale, _ = review_queue.reserve(self.out, "k9", now=0)
        stale_copy = review_queue.stage(result, self.brief, self.out, task_id="T9", request="k9")
        winner, _ = review_queue.reserve(self.out, "k9", now=review_queue.STALE_AFTER + 1)   # takeover
        won, _ = review_queue.publish(self.out, review_queue.stage(result, self.brief, self.out, task_id="T9",
                                                                   request="k9"), "k9", winner)
        with self.assertRaises(review_queue.LostReservation):
            review_queue.publish(self.out, stale_copy, "k9", stale)
        self.assertFalse(stale_copy.exists())                                     # discarded
        self.assertEqual([p.name for p in review_queue.drafts(self.out)], [won.name])   # one draft in review
        self.assertEqual(review_queue.draft_for_task(self.out, "T9"), won)
        self.assertEqual(self.call("/decide", {"task_id": "T9", "decision": "approve"})[1]["draft_file"], won.name)

    def test_decide_uses_the_recorded_draft_not_the_newest_file(self):
        self.call("/draft", {"task_id": "T8", "event_id": "e8", "description": self.brief})
        recorded = review_queue.draft_for_task(self.out, "T8")
        stray = self.out / "2999-12-31-social-stray.md"            # newer-looking file nobody recorded
        stray.write_text(recorded.read_text())
        self.assertEqual(self.call("/decide", {"task_id": "T8", "decision": "approve"})[1]["draft_file"], recorded.name)
        self.assertEqual(review_queue.read(stray)[0]["status"], "in-review")      # untouched

    def test_older_revision_finishing_last_keeps_the_newer_draft(self):
        """An edited task is a new request. If the older request finishes last, the task's draft
        stays the newer one, so a reviewer never approves copy for the superseded brief."""
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        b, *_ = grounded("social-desk-setup")
        result = pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=lambda *a: good)
        old, _ = review_queue.reserve(self.out, "old", now=100)
        new, _ = review_queue.reserve(self.out, "new", now=200)
        newer, new_reply = review_queue.publish(self.out, review_queue.stage(result, "v2", self.out, task_id="T11",
                                                                             request="new"), "new", new)
        older, old_reply = review_queue.publish(self.out, review_queue.stage(result, "v1", self.out, task_id="T11",
                                                                             request="old"), "old", old)
        self.assertNotEqual(newer, older)
        self.assertEqual(review_queue.draft_for_task(self.out, "T11"), newer)
        # The superseded completion reports the flag and no copy, so nothing stale is reposted.
        self.assertEqual(old_reply, {"task_id": "T11", "superseded": True})
        self.assertNotIn("superseded", new_reply)
        # A caller that names the draft it reviewed is told when a newer one replaced it.
        status, reply = self.call("/decide", {"task_id": "T11", "decision": "approve", "draft_file": older.name})
        self.assertEqual(status, 422)
        self.assertEqual(review_queue.read(older)[0]["status"], "in-review")
        self.assertEqual(self.call("/decide", {"task_id": "T11", "decision": "approve",
                                               "draft_file": newer.name})[1]["draft_file"], newer.name)

    def test_retried_failure_keeps_its_first_receipt_time(self):
        """A failed request is released and retried. The retry must rank by the ORIGINAL receipt
        time: without it, an old retried request outranks a newer edit of the same task."""
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        b, *_ = grounded("social-desk-setup")
        result = pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=lambda *a: good)
        first, _ = review_queue.reserve(self.out, "old", now=100)
        review_queue.release(self.out, "old", first)                # the first attempt failed
        edited, _ = review_queue.reserve(self.out, "new", now=200)  # the task was edited meanwhile
        newer, _ = review_queue.publish(self.out, review_queue.stage(result, "v2", self.out, task_id="T13",
                                                                     request="new"), "new", edited)
        retry, _ = review_queue.reserve(self.out, "old", now=300)   # the retried delivery takes over at once
        self.assertNotEqual(retry, first)
        _, old_reply = review_queue.publish(self.out, review_queue.stage(result, "v1", self.out, task_id="T13",
                                                                         request="old"), "old", retry)
        self.assertEqual(review_queue.draft_for_task(self.out, "T13"), newer)   # could not outrank the edit
        self.assertEqual(old_reply, {"task_id": "T13", "superseded": True})
        # And the recorded response stays the stub, so a redelivery reposts nothing either.
        self.assertEqual(review_queue.reserve(self.out, "old", now=400)[1]["superseded"], True)

    def test_redelivered_older_request_does_not_return_stale_copy(self):
        """The older request finished first, then a newer edit won. Redelivering the older one
        must not hand back its cached copy, or the dispatcher would repost stale text."""
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        b, *_ = grounded("social-desk-setup")
        result = pipeline.run(CFG, b, PRODUCTS, REVIEWS, complete=lambda *a: good)
        old, _ = review_queue.reserve(self.out, "old", now=100)
        _, old_reply = review_queue.publish(self.out, review_queue.stage(result, "v1", self.out, task_id="T15",
                                                                         request="old"), "old", old)
        self.assertNotIn("superseded", old_reply)
        new, _ = review_queue.reserve(self.out, "new", now=200)
        review_queue.publish(self.out, review_queue.stage(result, "v2", self.out, task_id="T15",
                                                          request="new"), "new", new)
        owner, cached = review_queue.reserve(self.out, "old", now=300)
        self.assertIsNone(owner)
        self.assertEqual(cached, {"task_id": "T15", "superseded": True})
        # The current request's own redelivery still returns its copy.
        _, current = review_queue.reserve(self.out, "new", now=300)
        self.assertNotIn("superseded", current)

    def test_superseded_completion_reports_no_copy_to_post(self):
        """Both runs of an edit race: the older one finishing last must answer with the superseded
        flag and no draft, so the dispatcher has nothing to post over the newer draft's comment."""
        good = (SAMPLE / "drafts/social-desk-setup.md").read_text()
        gate, started = threading.Event(), threading.Event()
        calls = []

        def fake(*a):
            calls.append(1)
            if len(calls) == 1:
                started.set()
                gate.wait(5)
            return good

        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=fake)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(routes["/draft"], {"task_id": "T14", "name": "Brief v1", "description": self.brief})
            started.wait(5)   # v1 is being paid for; the task is then edited, making v2 a new request
            second = routes["/draft"]({"task_id": "T14", "name": "Brief v2", "description": self.brief})
            gate.set()
            first = first.result()
        self.assertEqual(first, {"task_id": "T14", "superseded": True})   # no copy, nothing to post
        self.assertIn("draft", second)
        self.assertEqual(review_queue.draft_for_task(self.out, "T14").name, second["draft_file"])
        # A redelivered webhook of the superseded run still carries no copy.
        again = routes["/draft"]({"task_id": "T14", "name": "Brief v1", "description": self.brief})
        self.assertEqual(again, {"task_id": "T14", "superseded": True, "duplicate": True})

    def test_upgrade_rebuilds_task_drafts_from_finished_requests(self):
        self.call("/draft", {"task_id": "T12", "event_id": "e12a", "description": self.brief})
        recorded = review_queue.draft_for_task(self.out, "T12")
        import sqlite3
        db = sqlite3.connect(self.out / ".requests.db")
        db.execute("DROP TABLE task_drafts")                   # a queue from before the table existed
        db.execute("UPDATE requests SET received = NULL")      # and before the received column
        db.commit()
        db.close()
        self.assertEqual(review_queue.draft_for_task(self.out, "T12"), recorded)
        self.assertEqual(self.call("/decide", {"task_id": "T12", "decision": "approve"})[1]["draft_file"], recorded.name)

    def test_upgrade_migrates_a_task_drafts_table_without_the_revision_column(self):
        """A queue from before revisions were tracked: task_drafts already exists in the old shape.
        Opening the queue must add the column and backfill it, not fail the next publication."""
        self.call("/draft", {"task_id": "T15", "event_id": "e15", "description": self.brief})
        self.call("/draft", {"task_id": "T16", "event_id": "e16", "description": self.brief})
        rec15, rec16 = review_queue.draft_for_task(self.out, "T15"), review_queue.draft_for_task(self.out, "T16")
        import sqlite3
        db = sqlite3.connect(self.out / ".requests.db")
        db.execute("ALTER TABLE task_drafts RENAME TO with_revision")
        db.execute("CREATE TABLE task_drafts (task_id TEXT PRIMARY KEY, draft TEXT NOT NULL, "
                   "updated REAL NOT NULL)")                                     # the old shape
        db.execute("INSERT INTO task_drafts SELECT task_id, draft, updated FROM with_revision "
                   "WHERE task_id = 'T15'")                                       # T16's mapping was lost
        db.execute("DROP TABLE with_revision")
        db.commit()
        db.close()
        # Opening the queue migrates the table and backfills revisions and lost mappings.
        self.assertEqual(review_queue.draft_for_task(self.out, "T16"), rec16)
        self.assertEqual(review_queue.draft_for_task(self.out, "T15"), rec15)
        db = sqlite3.connect(self.out / ".requests.db")
        rows = dict(db.execute("SELECT task_id, revision FROM task_drafts").fetchall())
        db.close()
        self.assertEqual(set(rows), {"T15", "T16"})
        self.assertTrue(all(revision is not None for revision in rows.values()))
        # The next publication records its revision instead of failing on the missing column.
        self.call("/draft", {"task_id": "T15", "event_id": "e15b", "description": self.brief})
        code, res = self.call("/decide", {"task_id": "T15", "decision": "approve"})
        self.assertEqual(code, 200)
        self.assertNotEqual(res["draft_file"], rec15.name)   # the newer event's draft won

    def test_failed_publish_leaves_nothing_staged(self):
        def boom(*a):
            raise TimeoutError("model down")
        routes = handlers(CFG, PRODUCTS, REVIEWS, self.out, complete=boom)
        with self.assertRaises(TimeoutError):
            routes["/draft"]({"task_id": "T10", "event_id": "e10", "description": self.brief})
        self.assertEqual(list((self.out / ".staging").glob("*")) if (self.out / ".staging").exists() else [], [])

    def test_unknown_task(self):
        self.assertEqual(self.call("/decide", {"task_id": "nope", "decision": "approve"})[0], 422)


class WorkflowTests(unittest.TestCase):
    def test_n8n_connections_point_at_real_nodes(self):
        wf = json.loads((ROOT / "n8n/content-dispatcher.json").read_text())
        names = {n["name"] for n in wf["nodes"]}
        for src, outs in wf["connections"].items():
            self.assertIn(src, names)
            for branch in outs["main"]:
                for c in branch:
                    self.assertIn(c["node"], names)
        engine_calls = [n for n in wf["nodes"] if "content-engine" in n["parameters"].get("url", "")]
        self.assertEqual({n["parameters"]["url"].rsplit("/", 1)[1] for n in engine_calls}, {"draft", "decide"})
        # The engine secret lives in an n8n credential, never in the workflow file.
        self.assertNotIn("X-Webhook-Secret\": \"", json.dumps(wf))


if __name__ == "__main__":
    unittest.main()
