"""The QA gate: deterministic checks every draft must pass before a person reviews it.

Errors block approval (invented facts, forbidden claims, broken format). Warnings
are shown to the reviewer but don't block (a long title, a weak FAQ answer).
No network and no model: the same draft always gets the same verdict.
"""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit
from dataclasses import dataclass, field

from .config import Config
from .data import Product, Review
from . import seo

ERROR, WARN = "error", "warn"

URL = re.compile(r"https?://[^\s)\]>\"']+")
LINK = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")
REF_DEF = re.compile(r"^[ \t]{0,3}\[([^\]]+)\]:[ \t]*(\S*)", re.M)   # [1]: https://...
# Quoted or unquoted attribute values: href="/x", href='/x' and href=/x all count.
HREF = re.compile(r"""\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.I)
# Quoted spans. Double and curly single quotes: long ones are testimonials by default; short
# ones count when they carry an attribution ("Love it" — Maya) or sit in a blockquote. Straight
# single quotes double as apostrophes, so those count only when attributed or in a blockquote.
# A closing ’ followed by a letter is an apostrophe (it’s), not the end of the quote.
QUOTES = [
    (re.compile(r"[\"“]([^\"”\n]+)[\"”]"), True),
    (re.compile(r"‘([^‘\n]+?)’(?![A-Za-z])"), True),
    # An apostrophe between two letters (It's) stays inside the quote instead of ending it.
    (re.compile(r"(?<![\w'])'((?:[^'\n]|(?<=[A-Za-z])'(?=[A-Za-z])){2,}?)'(?![A-Za-z])"), False),
]
SPEECH = r"(?:says|said|writes|wrote|adds|added|tells\s+us|told\s+us|explains|explained)"
# Attribution after the quote ("Love it" — Maya / "Love it," she said / "Love it," says Maya)
# or before it (Maya wrote, "Love it." / according to Maya: "Love it").
ATTRIBUTED = re.compile(r"\A[ \t]*(?:[—–-]{1,2}|\()[ \t]*[A-Z]"
                        r"|\A[,.!?]?[ \t]*(?:(?:she|he|they|[A-Z][\w'’.-]*(?:[ \t]+[A-Z][\w'’.-]*)?)[ \t]+)?"
                        + SPEECH + r"\b", re.I)
ATTRIBUTED_BEFORE = re.compile(r"\b(?:says|said|writes|wrote|adds|added|explains|according\s+to\s+\S+|puts\s+it)[ \t]*[,:]?[ \t]*\Z", re.I)
LONG_QUOTE = 25
PLACEHOLDER = re.compile(r"<(headline|title|section|hook|reason|author|location|product|call-to-action)[^>]*>|\[product name\]|\bTODO\b|lorem ipsum", re.I)


@dataclass
class Violation:
    rule: str
    severity: str
    detail: str
    match: str = ""


@dataclass
class Report:
    violations: list[Violation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not any(v.severity == ERROR for v in self.violations)

    def add(self, rule: str, severity: str, detail: str, match: str = "") -> None:
        self.violations.append(Violation(rule, severity, detail, match))

    def as_dict(self) -> dict:
        return {"passed": self.passed, "violations": [v.__dict__ for v in self.violations]}

    def text(self) -> str:
        head = "PASS" if self.passed else "FAIL"
        errors = sum(v.severity == ERROR for v in self.violations)
        warns = len(self.violations) - errors
        lines = [f"QA {head}: {errors} error(s), {warns} warning(s)"]
        for v in self.violations:
            short = v.match if len(v.match) <= 70 else v.match[:69] + "…"
            m = f" [{short}]" if v.match else ""
            lines.append(f"  {v.severity.upper():5} {v.rule}: {v.detail}{m}")
        return "\n".join(lines)


def _norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip().lower()


def _dest(raw: str) -> str:
    """A Markdown destination without its optional <...> wrapper and "title"."""
    d = raw.strip()
    if d.startswith("<") and ">" in d:
        return d[1:d.index(">")].strip()
    return d.split()[0] if d else ""


def _url_key(url: str) -> str:
    """Compare URLs by scheme, host and path: host case, a trailing slash and a #fragment don't matter."""
    p = urlsplit(url.strip())
    path = p.path.rstrip("/")
    return f"{p.scheme.lower()}://{p.netloc.lower()}{path}" + (f"?{p.query}" if p.query else "")


def _resolve(dest: str, base: str) -> str:
    """Resolve a destination against the store URL. Anything that isn't http(s) afterwards can't match."""
    full = urljoin(base.rstrip("/") + "/", dest)
    if urlsplit(full).scheme.lower() not in ("http", "https"):
        return f"unsupported:{dest}"
    return _url_key(full)


def check(draft: str, channel: str, cfg: Config, products: list[Product], reviews: list[Review],
          keyword: str | None = None) -> Report:
    r = Report()
    low = draft.lower()

    if not products and not reviews:
        r.add("no-sources", ERROR, "Nothing grounds this draft: no products and no reviews. That is commodity content.")

    for rule in cfg.forbidden:
        m = rule.pattern.search(draft)
        if m:
            r.add(rule.id, ERROR, rule.why, m.group(0))

    for opener in cfg.generic_openers:
        if opener in low:
            r.add("generic-opener", WARN, "Generic opener: start with something only this store would say.", opener)

    m = PLACEHOLDER.search(draft)
    if m:
        r.add("placeholder", ERROR, "Template placeholder left in the draft.", m.group(0))

    # Links: every destination must be a listed product or the store itself, whatever form it
    # takes: a bare URL, a Markdown link, a reference definition or an HTML href. Relative paths
    # are resolved against the store; other schemes (mailto:, javascript:, //host) are refused.
    # An invented URL is a 404 in a live email.
    allowed = {_url_key(p.url) for p in products} | {_url_key(cfg.url)}
    destinations = [(u.rstrip(".,"), u) for u in URL.findall(draft)]
    destinations += [(_dest(url), text) for text, url in LINK.findall(draft)]
    destinations += [(_dest(url), f"[{ref}]") for ref, url in REF_DEF.findall(draft)]
    destinations += [("".join(g).strip(), "".join(g)) for g in HREF.findall(draft)]
    seen: set[str] = set()
    for dest, shown in destinations:
        if not dest:
            r.add("broken-link", ERROR, "Link with no URL.", shown)
            continue
        key = _resolve(dest, cfg.url)
        if key in seen:
            continue
        seen.add(key)
        if key not in allowed:
            r.add("unknown-link", ERROR, "Link is not a listed product URL or the store.", dest)
    for text, url in LINK.findall(draft):
        key = _resolve(_dest(url), cfg.url) if url.strip() else ""
        product = next((p for p in products if _url_key(p.url) == key), None)
        if product and _norm(text) != _norm(product.title):
            r.add("product-name", WARN, f'Link text should be the exact title "{product.title}".', text)

    # Quotes: every testimonial must be copied from a real review, word for word. Long quoted
    # spans always count; short ones count once they are attributed or in a blockquote.
    bodies = [_norm(rv.body) for rv in reviews]
    for pattern, long_counts in QUOTES:
        for m in pattern.finditer(draft):
            q = m.group(1)
            line_start = draft.rfind("\n", 0, m.start()) + 1
            testimonial = ((long_counts and len(q) >= LONG_QUOTE) or ATTRIBUTED.search(draft[m.end():m.end() + 40])
                           or ATTRIBUTED_BEFORE.search(draft[max(line_start, m.start() - 40):m.start()])
                           or draft[line_start:m.start()].lstrip().startswith(">"))
            if testimonial and not any(_norm(q).strip(" .!,") in b for b in bodies):
                r.add("invented-quote", ERROR, "Quote does not appear in any review.", q)

    if products and not any(p.title.lower() in low for p in products):
        r.add("no-products", ERROR, "None of the brief's products is named.")

    if channel == "email":
        _email(draft, r)
    elif channel == "social":
        _social(draft, r)
    elif channel == "blog":
        seo.check(draft, keyword, products, r)
    return r


def _words(s: str) -> int:
    return len(re.findall(r"[A-Za-z0-9'’-]+", s))


def _email(draft: str, r: Report) -> None:
    parts = re.split(r"━+\s*VERSION\s+[AB]\s*━+", draft)
    if len(parts) != 3:
        r.add("ab-versions", ERROR, "Email needs exactly two versions, VERSION A and VERSION B.")
        return
    for label, body in zip("AB", parts[1:]):
        n = _words(body)
        if not 100 <= n <= 320:
            r.add("length", WARN, f"Version {label} is {n} words; aim for 120-300.")


def _social(draft: str, r: Report) -> None:
    options = re.split(r"^##\s+Option\s+\d+\s*$", draft, flags=re.M)[1:]
    if len(options) != 3:
        r.add("options", ERROR, f"Social needs three caption options, found {len(options)}.")
    for i, body in enumerate(options, 1):
        if _words(body) > 150:
            r.add("length", WARN, f"Option {i} is {_words(body)} words; keep captions under 150.")
        if URL.search(body):
            r.add("caption-link", WARN, f"Option {i} has a link; links in captions aren't clickable on most platforms.")
