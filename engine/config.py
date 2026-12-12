"""Store settings: name, voice, model and the claims a draft may never make."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.example.toml"


@dataclass
class Forbidden:
    id: str
    pattern: re.Pattern
    why: str


@dataclass
class Config:
    name: str
    url: str
    description: str
    author: str
    voice: str
    draft_model: str = "claude-sonnet-5-5"
    generic_openers: list[str] = field(default_factory=list)
    forbidden: list[Forbidden] = field(default_factory=list)


def load(path: str | Path | None = None) -> Config:
    # A local config.toml wins over the example so a real store never edits tracked files.
    p = Path(path) if path else (ROOT / "config.toml" if (ROOT / "config.toml").exists() else DEFAULT_CONFIG)
    data = tomllib.loads(p.read_text())
    store, models, qa = data["store"], data.get("models", {}), data.get("qa", {})
    return Config(
        name=store["name"],
        url=store["url"].rstrip("/"),
        description=store["description"],
        author=store.get("author", store["name"]),
        voice=store["voice"],
        draft_model=models.get("draft", Config.draft_model),
        generic_openers=[o.lower() for o in qa.get("generic_openers", [])],
        forbidden=[Forbidden(r["id"], re.compile(r["pattern"], re.I), r["why"]) for r in qa.get("forbidden", [])],
    )
