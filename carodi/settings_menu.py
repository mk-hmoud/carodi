"""The /settings screens: one message that changes as you tap through it."""

from __future__ import annotations

import hashlib

from carodi.config import Config
from carodi.pipeline.language import NAMES
from carodi.settings import KIND_GROUPS, LIMIT_RANGE, effective, toggle
from carodi.sinks.cards import esc, message
from carodi.store import Store

PREFIX = "set"
BACK = [{"text": "‹ Back", "callback_data": PREFIX}]
APPLIES = "\n\n<i>Applies from the next digest.</i>"


def short(text: str) -> str:
    """A stable id for text too long for a button's 64 bytes."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def flag(code: str) -> str:
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)


def button(text: str, *path: object) -> dict:
    return {"text": text, "callback_data": "|".join([PREFIX, *map(str, path)])}


def rows(buttons: list[dict], width: int) -> list[list[dict]]:
    return [buttons[i : i + width] for i in range(0, len(buttons), width)]


def tick(on: bool) -> str:
    return "✅" if on else "▫️"


def screen(config: Config, store: Store, page: str = "") -> dict:
    changes = store.settings()
    now = effective(config, store)
    languages = now.profile.get("identity", {}).get("languages", [])
    countries = config.profile.get("target_countries", [])
    off = set(changes.get("countries_off", []))
    kinds_off = set(changes.get("kinds_off", []))

    if page == "lang":
        return message(
            "<b>Languages you can work in</b>\nJobs that need any other are held back." + APPLIES,
            [*rows([button(f"{tick(c in languages)} {name}", "lang", c)
                    for c, name in NAMES.items()], 3), BACK],
        )
    if page == "country":
        return message(
            "<b>Countries</b>\nTap to switch one on or off." + APPLIES,
            [*rows([button(f"{tick(c not in off)} {flag(c)} {c}", "country", c)
                    for c in countries], 4), BACK],
        )
    if page == "kind":
        return message(
            "<b>What to look for</b>\nScholarships covers your deadline alerts too." + APPLIES,
            [*rows([button(f"{tick(k not in kinds_off)} {label}", "kind", k)
                    for k, (label, _) in KIND_GROUPS.items()], 2), BACK],
        )
    if page == "words":
        words = [button(f"✖ look for: {w}", "word", "include", short(w))
                 for w in changes.get("include", [])]
        words += [button(f"✖ hide: {w}", "word", "exclude", short(w))
                  for w in changes.get("exclude", [])]
        return message(
            "<b>Keywords in job titles</b>\n"
            "<code>/exclude consultant</code> hides matching titles\n"
            "<code>/include game developer</code> looks for more of them\n"
            + ("\nTap one to remove it." if words else "\nYou haven't added any.") + APPLIES,
            [*rows(words, 1), BACK],
        )
    if page == "blocked":
        blocked = store.blocked_employers()
        return message(
            "<b>Employers you ruled out</b>\n"
            + ("Tap one to allow it again." if blocked else "None.") + APPLIES,
            [*rows([button(f"✖ {name[:40]}", "unblock", short(key))
                    for key, name in blocked.items()][:80], 1), BACK],
        )
    if page == "reset":
        return message(
            "Undo every change made here and go back to the config files?\n"
            "Ruled-out employers stay ruled out.",
            [[button("Yes, reset", "reset", "yes")], BACK],
        )

    spoken = ", ".join(NAMES.get(c, c) for c in languages) or "any"
    looking = ", ".join(v[0] for k, v in KIND_GROUPS.items() if k not in kinds_off) or "nothing"
    words = len(changes.get("include", [])) + len(changes.get("exclude", []))
    blocked = len(store.blocked_employers())
    limit = now.digest_limit
    text = (
        "<b>Settings</b>\n"
        f"Picks per day: <b>{limit}</b>\n"
        f"Languages: {esc(spoken)}\n"
        f"Countries: {sum(c not in off for c in countries)} of {len(countries)}\n"
        f"Looking for: {esc(looking)}\n"
        f"Your keywords: {words} · Employers ruled out: {blocked}"
    )
    keyboard = [
        [button("➖", "limit", "down"), button(f"{limit} a day", "limit"),
         button("➕", "limit", "up")],
        [button("🗣 Languages", "lang"), button("🌍 Countries", "country")],
        [button("🎯 Job types", "kind"), button("🔤 Keywords", "words")],
        [button("🚫 Ruled-out employers", "blocked")],
    ]
    if changes:
        keyboard.append([button("↩️ Reset to defaults", "reset")])
    return message(text + APPLIES, keyboard)


def tap(config: Config, store: Store, data: str) -> tuple[dict, str]:
    """Apply a button press. Returns the screen to show and a short notice."""
    _, page, value, extra = (data.split("|") + ["", "", ""])[:4]
    notice = ""

    if page == "limit" and value in ("up", "down"):
        low, high = LIMIT_RANGE
        step = 1 if value == "up" else -1
        limit = effective(config, store).digest_limit + step
        if low <= limit <= high:
            store.set_setting("digest_limit", limit)
        else:
            notice = f"Between {low} and {high}"
        page = ""
    elif page == "limit":
        page = ""
    elif page == "lang" and value in NAMES:
        base = [str(c) for c in config.profile.get("identity", {}).get("languages", [])]
        if store.settings().get("languages", base) == [value]:
            notice = "Keep at least one"
        else:
            toggle(store, "languages", value, default=base)
    elif page == "country" and value in config.profile.get("target_countries", []):
        left = set(config.profile["target_countries"]) - set(
            store.settings().get("countries_off", [])
        )
        if left == {value}:
            notice = "Keep at least one"
        else:
            toggle(store, "countries_off", value)
    elif page == "kind" and value in KIND_GROUPS:
        if set(KIND_GROUPS) - set(store.settings().get("kinds_off", [])) == {value}:
            notice = "Keep at least one"
        else:
            toggle(store, "kinds_off", value)
    elif page == "word" and value in ("include", "exclude"):
        for word in store.settings().get(value, []):
            if short(word) == extra:
                toggle(store, value, word)
                notice = f"Removed “{word}”"
        page = "words"
    elif page == "unblock":
        for key, name in store.blocked_employers().items():
            if short(key) == value:
                store.unblock(key)
                notice = f"{name} is allowed again"
        page = "blocked"
    elif page == "reset" and value == "yes":
        store.clear_settings()
        page, notice = "", "Back to defaults"

    return screen(config, store, page), notice
