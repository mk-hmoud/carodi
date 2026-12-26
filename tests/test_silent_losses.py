"""Regressions for ways the funnel used to lose things without saying so."""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from carodi.cli import _setup_logging
from carodi.config import Config
from carodi.models import Kind, Opportunity
from carodi.pipeline import Funnel, geo
from carodi.pipeline.dedupe import dedupe
from carodi.pipeline.rules import Rules
from carodi.sinks import TelegramSink
from carodi.sources.deadlines import Deadlines
from carodi.store import Store

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

PROFILE = {
    "target_countries": ["GB", "DE"],
    "hard_filters": {"require_sponsor_if_onsite": False, "exclude_titles": ["senior"]},
    "keywords": {"must_any": ["software engineer"], "boost": {"python": 3}},
    "scoring": {"threshold": 3},
}


def opp(title="Software Engineer", location="London, UK", **kw) -> Opportunity:
    base = dict(source="test", org="Acme", url="https://example.com/1")
    return Opportunity(title=title, location_raw=location, **{**base, **kw})


def funnel(store, items, monkeypatch) -> Funnel:
    config = Config(root=Path("."), profile=PROFILE, sources=[], registers=[], settings={})
    f = Funnel(config, store)
    monkeypatch.setattr(f, "collect", lambda result: items)
    return f


# -- dedupe ----------------------------------------------------------------


@pytest.mark.parametrize(
    "a,b",
    [
        (("Senior Software Engineer", "London, UK"), ("Software Engineer", "London, UK")),
        (("Software Engineer I", "London, UK"), ("Software Engineer II", "London, UK")),
        (("Software Engineer", "Berlin, Germany"), ("Software Engineer", "London, UK")),
        (("Software Engineer", "Leeds, UK"), ("Software Engineer", "London, UK")),
        (("Software Engineer", "London, UK"), ("Software Engineer, Payments", "London, UK")),
        (("Software Engineer Intern 2026", "London"), ("Software Engineer Intern 2027", "London")),
        (
            ("Software Engineer Intern - London, UK", "In-Office"),
            ("Software Engineer Intern - Austin, TX", "In-Office"),
        ),
    ],
)
def test_different_roles_are_not_merged(a, b):
    items = [opp(*a), opp(*b)]
    for o in items:
        geo.annotate(o)
    assert len(dedupe(items)) == 2


@pytest.mark.parametrize(
    "a,b",
    [
        (("Software Engineer", "London"), ("Software Engineer", "London, United Kingdom")),
        (("Software Engineer", "London, UK"), ("Software Engineer (London)", "London, UK")),
        (("Software Engineer", "SE"), ("Software Engineer", "Örebro, Sweden")),
        (("Sr. Software Engineer", "Berlin"), ("Senior Software Engineer", "Berlin, Germany")),
    ],
)
def test_the_same_role_still_merges(a, b):
    items = [opp(*a), opp(*b)]
    if a[1] == "SE":
        items[0].countries = ["SE"]  # EURES states the code itself
    for o in items:
        geo.annotate(o)
    assert len(dedupe(items)) == 1


def test_an_ineligible_role_cannot_absorb_an_eligible_one(tmp_path, monkeypatch):
    items = [
        opp("Senior Software Engineer", "San Francisco"),
        opp("Software Engineer", "Bengaluru, India"),
        opp("Software Engineer", "London, UK"),
    ]
    with Store(tmp_path / "t.db") as store:
        result = funnel(store, items, monkeypatch).run()
        assert [o.location_raw for o in result.new] == ["London, UK"]
        assert sum(result.rejections.values()) == 2


# -- calendar --------------------------------------------------------------


def test_a_recurring_deadline_alerts_every_year(tmp_path):
    path = tmp_path / "d.yaml"
    path.write_text("- {name: DAAD, url: 'https://example.com', deadline: 2026-10-30}\n")
    cal = Deadlines(file=str(path), alerts=[30])
    [first] = cal.fetch(today=date(2026, 9, 30))
    [second] = cal.fetch(today=date(2027, 9, 30))
    assert first.fingerprint != second.fingerprint


def test_every_shipped_calendar_entry_passes_the_shipped_profile():
    """The hiring-season reminders are internships, so the keyword rule ate them."""
    rules = Rules(Config.load(CONFIG_DIR).profile)
    cal = Deadlines(file=str(CONFIG_DIR / "deadlines.yaml"), alerts=[30], window=30)
    start, seen = date(2026, 8, 8), set()
    for day in range(0, 380, 29):  # a 30-day window, so every entry is hit
        for o in cal.fetch(today=start + timedelta(days=day)):
            geo.annotate(o)
            assert rules.evaluate(o).passed, o.title
            seen.add(o.kind)
    assert Kind.INTERNSHIP in seen


def test_a_scraped_fellowship_is_filtered_like_anything_else():
    o = opp("Research Fellow, Nursing", kind=Kind.FELLOWSHIP)
    geo.annotate(o)
    assert Rules(PROFILE).reject(o) == "no required keyword"


def test_deadline_alerts_are_not_crowded_out_by_jobs(tmp_path):
    with Store(tmp_path / "t.db") as store:
        for i in range(5):
            store.upsert(opp(org=f"Employer {i}", score=20))
        store.upsert(opp("Eiffel", curated=True, deadline=date.today(), score=1))
        got = store.undelivered(limit=3)
        assert len(got) == 4
        assert got[0].title == "Eiffel" and got[0].curated


def test_an_expired_deadline_is_not_delivered(tmp_path):
    with Store(tmp_path / "t.db") as store:
        store.upsert(opp(deadline=date.today() - timedelta(days=1)))
        assert store.undelivered() == []


def test_a_database_without_the_curated_column_is_migrated(tmp_path):
    path = tmp_path / "t.db"
    with Store(path) as store:
        store.upsert(opp())
        store.commit()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE opportunities DROP COLUMN curated")
    raw.commit()
    raw.close()
    with Store(path) as store:
        [o] = store.undelivered()
        assert o.curated is False


# -- database lock ---------------------------------------------------------


def test_a_tap_succeeds_while_the_llm_stage_is_running(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    old = opp("Old role")
    taps = []

    with Store(path) as run_store, Store(path) as bot_store:
        bot_store.conn.execute("PRAGMA busy_timeout = 50")
        run_store.upsert(old)
        run_store.commit()

        def enrich(o):
            taps.append(bot_store.set_status(old.fingerprint, "applied"))
            run_store.record_extraction(o.fingerprint, "m", {})

        items = [opp(org=f"Employer {i}") for i in range(3)]
        f = funnel(run_store, items, monkeypatch)
        f.llm = SimpleNamespace(enrich=enrich, stats=dict)
        f.run()
    assert taps == [True, True, True]


def test_the_bot_can_open_the_database_mid_write(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    connect = sqlite3.connect
    with Store(path) as writer:
        writer.upsert(opp())  # uncommitted, so the write lock is held
        monkeypatch.setattr(sqlite3, "connect", lambda p, **kw: connect(p, timeout=0.05))
        with Store(path) as other:
            assert other.undelivered() == []


def test_a_dry_run_keeps_the_extractions_it_paid_for(tmp_path):
    path = tmp_path / "t.db"
    with Store(path) as store:
        store.record_extraction("f", "m", {"x": 1})
    with Store(path) as store:
        assert store.count_extractions() == 1


# -- token leak ------------------------------------------------------------


@pytest.mark.parametrize("verbose", [False, True])
def test_the_bot_token_never_reaches_logs_or_errors(monkeypatch, caplog, verbose):
    real = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"ok": False}))
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=transport, **kw))

    _setup_logging(verbose)
    caplog.set_level(logging.DEBUG)  # root only; the httpx override must hold
    with pytest.raises(RuntimeError) as err:
        TelegramSink("SECRET", "1").deliver([], {}, {})
    assert "401" in str(err.value)
    assert "SECRET" not in str(err.value)
    assert "SECRET" not in caplog.text
