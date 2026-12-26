"""How one opportunity looks in Telegram, and the buttons that act on it.

Shared by the digest, which sends cards, and the bot, which edits them in place.
Every button carries the fingerprint, never a position, so an old message can
only ever act on the job it shows.
"""

from __future__ import annotations

import html
from datetime import date

from carodi.models import Kind, Opportunity
from carodi.sinks.base import location_line, source_label

# Telegram caps callback data at 64 bytes; "r|<16 hex>|language" is well inside.
CB_APPLIED = "a"
CB_SAVED = "v"
CB_SKIPPED = "s"
CB_REASON = "r"
CB_UNDO = "u"
CB_PICKS = "picks"
CB_SHOW_SAVED = "saved"

ICONS = {Kind.INTERNSHIP: "🧪", Kind.PHD: "🔬", Kind.JOB: "💼",
         Kind.HACKATHON: "🏆", Kind.PROGRAM: "🌍"}
DONE = {"applied": "✅ Applied", "saved": "⭐ Saved", "skipped": "👎 Not for me"}
REASONS = {
    "senior": "Too senior",
    "language": "Language",
    "location": "Location",
    "field": "Not my field",
    "company": "Never this employer",
}


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def link(opp: Opportunity) -> str:
    return f'<a href="{html.escape(str(opp.url))}">{esc(opp.title)}</a>'


def closes(deadline: date) -> str:
    days = (deadline - date.today()).days
    when = {0: "today", 1: "tomorrow"}.get(days, f"in {days} days")
    return f"⏳ closes {when} ({deadline:%-d %b %Y})"


def evidence(opp: Opportunity) -> tuple[list[str], list[str]]:
    """(what speaks for it, what to check before spending an evening on it)."""
    facts = opp.enrichment.get("llm")
    facts = facts if isinstance(facts, dict) else {}
    good, check = [], []

    if opp.is_open_call:
        if prize := opp.enrichment.get("prize"):
            good.append(f"{prize} in prizes")
        if opp.enrichment.get("fully_funded"):
            good.append("fully funded")
        if not opp.deadline:
            check.append("no deadline found, check the page")
        if opp.kind is not Kind.HACKATHON:
            check.append("check you are eligible")
        return good, check

    if facts.get("sponsorship") == "offered":
        good.append("offers visa or relocation support")
    if uncertain := opp.enrichment.get("sponsor_uncertain"):
        check.append(f"visa sponsor, if this is the right company: {'; '.join(uncertain)}")
    elif sponsors := opp.enrichment.get("sponsor_relevant"):
        good.append(f"licensed visa sponsor ({', '.join(sponsors)})")
    elif facts and facts.get("sponsorship") == "unmentioned":
        check.append("visa sponsorship isn't mentioned")

    if facts.get("is_entry_level"):
        good.append("entry level")
    if years := facts.get("min_years_experience"):
        check.append(f"asks for {years} year{'s' if years != 1 else ''} of experience")
    if not facts:
        check.append("only the title was read")
    return good, check


def render(opp: Opportunity) -> dict:
    """Message text and keyboard for an undecided opportunity."""
    lines = [f"{ICONS.get(opp.kind, '🎓')} <b>{link(opp)}</b>",
             f"{esc(opp.org)} · {esc(location_line(opp))}"]
    facts = opp.enrichment.get("llm")
    if isinstance(facts, dict) and facts.get("summary"):
        lines += ["", esc(facts["summary"])]
    good, check = evidence(opp)
    lines.append("")
    if good:
        lines.append(f"✓ {esc(' · '.join(good))}")
    if check:
        lines.append(f"⚠️ {esc(' · '.join(check))}")
    if opp.deadline:
        lines.append(closes(opp.deadline))
    lines.append(f"<i>via {esc(source_label(opp))}</i>")

    fp = opp.fingerprint
    return message("\n".join(lines), [
        [{"text": "🔗 Open", "url": str(opp.url)}],
        [
            {"text": "✅ Applied", "callback_data": f"{CB_APPLIED}|{fp}"},
            {"text": "⭐ Save", "callback_data": f"{CB_SAVED}|{fp}"},
            {"text": "👎 No", "callback_data": f"{CB_SKIPPED}|{fp}"},
        ],
    ])


def render_decided(opp: Opportunity, status: str, ask_why: bool = False) -> dict:
    """The card after a tap: one line, out of the way, still reversible."""
    fp = opp.fingerprint
    keyboard = []
    if ask_why:
        buttons = [
            {"text": label, "callback_data": f"{CB_REASON}|{fp}|{key}"}
            for key, label in REASONS.items()
        ]
        keyboard = [buttons[:2], buttons[2:4], buttons[4:]]
    if status == "saved":
        keyboard.append([
            {"text": "✅ Applied", "callback_data": f"{CB_APPLIED}|{fp}"},
            {"text": "👎 No", "callback_data": f"{CB_SKIPPED}|{fp}"},
        ])
    keyboard.append([{"text": "↩️ Undo", "callback_data": f"{CB_UNDO}|{fp}"}])
    question = "\nWhy? (optional)" if ask_why else ""
    return message(f"{DONE[status]} · {link(opp)} — {esc(opp.org)}{question}", keyboard)


def message(text: str, keyboard: list) -> dict:
    return {
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {"inline_keyboard": keyboard},
    }
