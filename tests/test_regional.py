from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from carodi.config import Config
from carodi.models import Kind, Opportunity, Remote
from carodi.pipeline import geo
from carodi.pipeline.rules import Rules
from carodi.sources import regional
from carodi.sources.gov import Himalayas

SOON = (date.today() + timedelta(days=30)).isoformat()


@pytest.fixture(scope="module")
def rules():
    return Rules(Config.load(Path(__file__).resolve().parent.parent / "config").profile)


def serve(monkeypatch, source, props):
    page = f'<script id="__NEXT_DATA__">{json.dumps({"props": {"pageProps": props}})}</script>'
    monkeypatch.setattr(source, "_page", lambda url: page)
    return source


@pytest.mark.parametrize("place", ["İstanbul", "İSTANBUL(Asya) / Türkiye", "Istanbul", "İzmir"])
def test_turkish_capitals_are_understood(place):
    assert geo.detect_countries(place) == ["TR"]


def test_for9a(monkeypatch, rules):
    row = {"id": "1", "url": "https://e.com/a", "title": "Fully Funded Master&#8217;s Scholarship",
           "deadline": SOON, "closed": False, "no_deadline": False,
           "country": {"place": {"name": "Qatar"}}, "organization": {"name": "Qatar University"}}
    src = serve(monkeypatch, regional.For9a(), {
        "data": [{"items": [row, {**row, "id": "2", "closed": True}]}],
        "latestOpportunities": [row], "periodicOpportunities": None})
    [o] = src.fetch()  # listed twice, and the closed one dropped
    geo.annotate(o)
    assert (o.kind, o.org, o.countries) == (Kind.SCHOLARSHIP, "Qatar University", ["QA"])
    assert o.deadline.isoformat() == SOON
    assert rules.evaluate(o).held is None


def test_techcareer_matches_on_the_english_role(monkeypatch, rules):
    src = serve(monkeypatch, regional.Techcareer(), {
        "initialJobList": {"jobListItems": [
            {"title": "Uzman", "jobTitleEn": "Software Developer", "slug": "x-1",
             "workPlaces": ["Hibrit"], "location": "İstanbul(Asya) / Türkiye",
             "owner": {"name": "Acme"}}]},
        "jobDetail": {"head": {"yearsOfExperiences": ["Deneyim: 2-4 Yıl"]},
                      "content": {"description": "<p>Python</p>"}}})
    [o] = src.fetch()
    geo.annotate(o)
    assert o.remote is Remote.HYBRID
    assert rules.reject(o) is None
    assert src.read(o) == "Deneyim: 2-4 Yıl Python"


CARD = """<a href="/tr/Acme/yazilim_1/" class="x"><div class="jobs-cover"><img></div>
<img class="jobs-content-logo" alt="Acme&#x20;AŞ logo" /><h5>Yazılım Stajyeri</h5>
<div class="jobs-tag"><i></i> Stajyer</div><div class="jobs-tag"><i></i> 18.01.2027</div>
<div class="jobs-tag"><i></i> İstanbul</div></a>"""


def test_youthall(monkeypatch, rules):
    src = regional.Youthall(pages=2)
    monkeypatch.setattr(src, "_page", lambda url: CARD if url.endswith("=1") else "")
    [o] = src.fetch()
    assert (o.title, o.org, o.kind) == ("Yazılım Stajyeri", "Acme AŞ", Kind.INTERNSHIP)
    assert (str(o.url), o.deadline) == (
        "https://www.youthall.com/tr/Acme/yazilim_1/", date(2027, 1, 18))
    geo.annotate(o)
    assert rules.reject(o) is None


@pytest.mark.parametrize("source", [regional.Youthall(), regional.For9a()])
def test_a_redesigned_page_is_an_error_not_a_quiet_day(monkeypatch, source):
    monkeypatch.setattr(source, "_page", lambda url: "<html>new look</html>")
    with pytest.raises(ValueError):
        list(source.fetch())


@pytest.mark.parametrize("title,held", [
    ("Bachelor's, Master's and PhD Scholarships", False), ("Bachelor's Scholarships", True)])
def test_a_scholarship_for_every_level_includes_yours(rules, title, held):
    o = Opportunity(source="t", org="X", url="https://e.com", title=title, kind=Kind.SCHOLARSHIP,
                    deadline=SOON, enrichment={"open_call": True})
    assert bool(rules.hold(o)) is held


def test_himalayas_shortens_a_hundred_countries():
    names = ["Turkey", "Jordan", "Germany", "France", "Spain", "Italy", "Poland"]
    o = Himalayas()._to_opportunity({"title": "Dev", "applicationLink": "https://e.com",
                                     "locationRestrictions": names})
    assert o.location_raw == "Remote, open to 7 countries"
    geo.annotate(o)
    assert {"TR", "JO"} <= set(o.countries) and "unknown_place" not in o.enrichment


@pytest.mark.parametrize("title", [
    "Full-Stack Engineer (Internal Tools)", "Back-End Engineer", "Front-end Engineer",
    "Database Reliability Engineer Intern", "Yazılımcı Yetiştirme Programı"])
def test_spellings_that_used_to_be_missed(rules, title):
    o = Opportunity(source="t", org="X", url="https://e.com", title=title, countries=["AE"])
    assert rules.reject(o) is None


def test_a_rate_limit_is_waited_out_once(monkeypatch):
    import httpx

    from carodi.sources import base

    naps, src = [], regional.For9a()
    monkeypatch.setattr(base.time, "sleep", naps.append)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(429, headers={"retry-after": "900"}))
    monkeypatch.setattr(src, "_client", lambda: httpx.Client(transport=transport))
    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError):
            src._get_json("https://e.com")
    assert naps == [30]


@pytest.mark.parametrize("title", [
    "Backend Software Engineer - Saudi National", "Software Engineer (Tamheer Program)"])
def test_jobs_reserved_for_citizens_are_dropped(rules, title):
    o = Opportunity(source="t", org="X", url="https://e.com", title=title, countries=["SA"])
    assert "excluded phrase" in rules.reject(o)
