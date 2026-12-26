"""Settings you change from Telegram, layered over the config files.

The files stay the base and are never written to. What you change lives in the
database as a small set of differences, so resetting means deleting them, and an
edit pushed to profile.yaml still takes effect for everything you did not touch.
"""

from __future__ import annotations

import copy
from dataclasses import replace

from carodi.config import Config
from carodi.models import Kind
from carodi.pipeline.matching import normalize_text
from carodi.store import Store

LIMIT_RANGE = (1, 10)
MAX_WORDS = 50

#: What you can switch off, and which kinds each switch covers.
KIND_GROUPS: dict[str, tuple[str, tuple[Kind, ...]]] = {
    "job": ("Jobs", (Kind.JOB,)),
    "internship": ("Internships", (Kind.INTERNSHIP,)),
    "phd": ("PhDs", (Kind.PHD,)),
    "scholarship": ("Scholarships", (Kind.SCHOLARSHIP, Kind.FELLOWSHIP)),
    "hackathon": ("Hackathons", (Kind.HACKATHON,)),
    "program": ("Programmes", (Kind.PROGRAM,)),
}


def effective(config: Config, store: Store) -> Config:
    """The config with your changes applied. The original is left untouched."""
    changes = store.settings()
    if not changes:
        return config

    profile = copy.deepcopy(config.profile)
    settings = dict(config.settings)
    if "digest_limit" in changes:
        settings["digest_limit"] = changes["digest_limit"]
    if "languages" in changes:
        profile.setdefault("identity", {})["languages"] = changes["languages"]
    if off := set(changes.get("countries_off", [])):
        profile["target_countries"] = [
            c for c in profile.get("target_countries", []) if c not in off
        ]
    profile["kinds_off"] = [
        str(kind) for group in changes.get("kinds_off", []) if group in KIND_GROUPS
        for kind in KIND_GROUPS[group][1]
    ]
    hard = profile.setdefault("hard_filters", {})
    hard["exclude_titles"] = [*hard.get("exclude_titles", []), *changes.get("exclude", [])]
    keywords = profile.setdefault("keywords", {})
    # An empty must_any means "no keyword filter". Adding to it would switch the
    # filter on and discard everything else.
    if keywords.get("must_any"):
        keywords["must_any"] = [*keywords["must_any"], *changes.get("include", [])]
    return replace(config, profile=profile, settings=settings)


def toggle(store: Store, key: str, value: str, default: list[str] | None = None) -> list[str]:
    """Add `value` to a list setting, or remove it if it is already there."""
    current = list(store.settings().get(key, default or []))
    if value in current:
        current.remove(value)
    else:
        current.append(value)
    store.set_setting(key, current)
    return current


def add_word(store: Store, key: str, raw: str) -> tuple[str | None, str]:
    """Add a title keyword. Returns (the word added, or None; what to tell you)."""
    word = normalize_text(raw)
    current = store.settings().get(key, [])
    if not 2 <= len(word) <= 40:
        return None, "That needs to be between 2 and 40 characters."
    if word in current:
        return None, f"“{word}” is already on the list."
    if len(current) >= MAX_WORDS:
        return None, f"That list is full ({MAX_WORDS}). Remove one first."
    store.set_setting(key, [*current, word])
    return word, ""
