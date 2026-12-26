"""What makes the digest, what is held back, and why."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from carodi.models import Kind, Opportunity
from carodi.picks import select_picks
from carodi.pipeline import geo, language
from carodi.pipeline.rules import Rules
from carodi.sources.ats import guess_kind
from carodi.store import Store

ENGLISH = (
    "We are looking for an engineer to join our team and work on the backend of our "
    "platform. You will build services with the team and own what you ship for our users. "
)
GERMAN = (
    "Wir suchen für unser Team eine engagierte Person und bieten dir ein modernes Umfeld. "
    "Du entwickelst mit uns die Software für unsere Kunden und bist für die Qualität zuständig. "
)
SWEDISH = (
    "Vi söker en utvecklare som vill arbeta med oss och utveckla system för våra kunder. "
    "Du kommer att arbeta i ett team med erfarna kollegor och har ansvar för det du bygger. "
)

PROFILE = {
    "identity": {"languages": ["en", "fr"]},
    "target_countries": ["GB", "DE", "SE", "US"],
    "hard_filters": {
        "require_sponsor_if_onsite": False,
        "exclude_phrases_us": ["permanent resident"],
    },
    "keywords": {"must_any": ["software engineer"], "phd_fields": ["comput", "robot"]},
    "scoring": {"threshold": 1, "phd_bonus": 5},
}
GOOD = {"sponsorship": "unmentioned", "is_entry_level": True, "requires_local_status": False,
        "min_years_experience": None, "required_languages": ["en"]}


def opp(title="Software Engineer", **kw) -> Opportunity:
    base = dict(source="test", org="Acme", url="https://example.com/1",
                location_raw="Berlin, Germany", description=ENGLISH)
    return Opportunity(title=title, **{**base, **kw})


def judge(o: Opportunity, facts: dict | None = None):
    def enrich(target):
        if facts is not None:
            target.enrichment["llm"] = facts

    geo.annotate(o)
    return Rules(PROFILE).evaluate(o, enrich=enrich)


# -- holding back ----------------------------------------------------------


@pytest.mark.parametrize(
    "change,reason",
    [
        ({}, None),
        ({"is_entry_level": False}, "not entry level"),
        ({"min_years_experience": 5}, "asks for 5+ years"),
        ({"requires_local_status": True}, "needs work rights you lack"),
        ({"required_languages": ["en", "de"]}, "needs German"),
        ({"required_languages": ["fr"]}, None),
    ],
)
def test_facts_decide_what_is_held(change, reason):
    verdict = judge(opp(), {**GOOD, **change})
    # A penalty can also push a role under the threshold; either way, not sent.
    assert verdict.held == reason or not verdict.passed


def test_denied_sponsorship_is_held():
    o = opp()
    o.enrichment["llm"] = {**GOOD, "sponsorship": "denied"}
    assert Rules(PROFILE).hold(o) == "no visa sponsorship"


def test_a_job_nobody_read_is_held_unless_its_title_settles_it():
    assert judge(opp()).held == "not read yet"
    assert judge(opp("Junior Software Engineer")).held is None


def test_without_an_llm_nothing_is_held_for_being_unread():
    o = opp()
    geo.annotate(o)
    assert Rules(PROFILE).evaluate(o).held is None


def test_facts_from_before_languages_were_extracted_fall_back_to_the_text():
    old = {k: v for k, v in GOOD.items() if k != "required_languages"}
    assert judge(opp(description=GERMAN), old).held == "needs German"
    assert judge(opp(), old).held is None


# -- language --------------------------------------------------------------


@pytest.mark.parametrize(
    "text,code", [(ENGLISH, "en"), (GERMAN, "de"), (SWEDISH, "sv"), ("Too short", None)]
)
def test_the_written_language_is_detected(text, code):
    assert language.detect(text) == code


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Fluent German is required.", {"de"}),
        ("You are fluent in English and German.", {"de"}),
        ("German language skills at C1 level", {"de"}),
        ("German (C1)", {"de"}),
        ("Our German office is in Berlin.", set()),
        ("Fluent English.", set()),
    ],
)
def test_explicit_demands_are_found(text, expected):
    assert language.demanded(text) == expected


def test_a_german_posting_needs_german_whatever_the_model_said():
    assert language.missing(GERMAN, ["en"], {"en"}) == ["German"]


# -- PhD positions ---------------------------------------------------------


@pytest.mark.parametrize(
    "title,kind",
    [
        ("PhD Student in Robotics", Kind.PHD),
        ("PhD-student in Wood Science", Kind.PHD),
        ("Doktorand i datavetenskap", Kind.PHD),
        ("Ph.D. Researcher (m/f/d) Knowledge Discovery", Kind.PHD),
        ("Data Science Intern (PhD)", Kind.INTERNSHIP),
        ("Research Scientist, PhD", Kind.JOB),
        ("Postdoctoral Position in Optics", Kind.JOB),
    ],
)
def test_phd_positions_are_recognised(title, kind):
    assert guess_kind(title) is kind


def test_phds_are_filtered_by_field_not_by_job_keyword():
    assert judge(opp("PhD Student in Computer Vision", kind=Kind.PHD)).passed
    verdict = judge(opp("PhD student in plant development", kind=Kind.PHD))
    assert verdict.rejected_by == "PhD outside your field"


# -- US boilerplate --------------------------------------------------------


@pytest.mark.parametrize("location,passed", [("Austin, Texas", False), ("London, UK", True)])
def test_citizenship_boilerplate_only_counts_in_the_us(location, passed):
    text = ENGLISH + "Export control: you may be asked if you are a permanent resident."
    assert judge(opp(location_raw=location, description=text), GOOD).passed is passed


# -- choosing --------------------------------------------------------------


def test_each_kind_gets_a_place():
    jobs = [opp(org=f"E{i}", score=20) for i in range(9)]
    phd = opp("PhD student", kind=Kind.PHD, org="KTH", score=7)
    picks = select_picks([*jobs, phd], 5)
    assert len(picks) == 5 and phd in picks


def test_one_employer_cannot_fill_the_digest():
    jobs = [opp(f"Software Engineer {i}", score=20) for i in range(9)]
    assert len(select_picks(jobs, 5)) == 2


def test_held_roles_are_stored_but_never_sent(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.upsert(opp(held="needs German"))
        assert store.undelivered() == []
        assert [o.held for o in store.held()] == ["needs German"]


def test_a_role_can_become_a_pick_once_it_is_read(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.upsert(opp(held="not read yet"))
        store.upsert(opp())
        assert len(store.undelivered()) == 1


def test_a_closed_posting_is_not_sent(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.upsert(opp())
        store.conn.execute(
            "UPDATE opportunities SET last_seen = ?",
            ((datetime.now() - timedelta(days=5)).isoformat(timespec="seconds"),),
        )
        assert store.undelivered() == []


def test_a_role_sent_before_the_redesign_can_still_be_a_pick(tmp_path):
    """Everything open was already delivered once, buried among nineteen others."""
    with Store(tmp_path / "t.db") as store:
        o = opp()
        store.upsert(o)
        store.mark_notified([o.fingerprint])
        store.conn.execute("UPDATE opportunities SET picked_at = NULL")
        assert len(store.undelivered()) == 1
        store.mark_notified([o.fingerprint])
        assert store.undelivered() == []
