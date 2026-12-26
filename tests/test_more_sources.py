"""The wider net: more hiring systems, and things that are not jobs."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from carodi.config import Config
from carodi.models import Kind, Opportunity, Remote
from carodi.picks import select_picks
from carodi.pipeline import Funnel, geo
from carodi.pipeline.dedupe import same_call
from carodi.pipeline.rules import Rules
from carodi.sources import boards, open_calls
from carodi.sources.base import MultiSource
from carodi.sources.deadlines import Deadlines
from carodi.store import Store

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SOON = date.today() + timedelta(days=30)


@pytest.fixture(scope="module")
def rules():
    return Rules(Config.load(CONFIG_DIR).profile)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as s:
        yield s


def job(title="Software Engineer", **kw) -> Opportunity:
    return Opportunity(title=title, **{**dict(
        source="t", org="Acme", url="https://e.com/1", location_raw="Berlin"), **kw})


def call(title, kind=None, **kw) -> Opportunity:
    enrichment = {"open_call": True, **kw.pop("enrichment", {})}
    o = Opportunity(title=title, kind=kind or open_calls.call_kind(title), **{**dict(
        source="opportunities", org="Blog", url="https://e.com/2", deadline=SOON), **kw},
        enrichment=enrichment)
    geo.annotate(o)
    return o


# -- places ----------------------------------------------------------------


@pytest.mark.parametrize("text,codes", [
    ("Cambridge, MA", ["US"]), ("Cambridge, UK", ["GB"]), ("Cambridge", ["GB"]),
    ("London, Ontario", ["CA"]), ("London, ON, Canada", ["CA"]), ("Vancouver, WA", ["US"]),
    ("Dublin, CA 94568", ["US"]), ("Dublin, IE", ["IE"]), ("Paris, TX, US", ["US"]),
    ("US - Cambridge Kendall SQ - MA", ["US"]), ("Menlo Park, CA", ["US"]),
    ("Washington DC", ["US"]), ("Toronto, CA", ["CA"]), ("Toronto, ON, CA", ["CA"]),
    ("Berlin, DE", ["DE"]), ("Wuerselen, DE", ["DE"]), ("Tel Aviv, IL", ["IL"]),
    ("Sydney, New South Wales", ["AU"]), ("Albuquerque, New Mexico", ["US"]),
    ("London, UK; New York, NY", ["GB", "US"]), ("Remote - US", ["US"]),
    ("Kyiv, Ukraine", ["UA"]), ("Nowhereville", []),
])
def test_where_a_location_is(text, codes):
    assert geo.detect_countries(text) == codes


def test_the_location_is_believed_over_the_title():
    o = job("Engineer, London Markets", location_raw="New York, NY")
    geo.annotate(o)
    assert o.countries == ["US"]


@pytest.mark.parametrize("place,held", [
    ("Remote", None), ("Fully remote, anywhere", None), ("Remote - Europe", None),
    ("Remote, Springfield", "unclear where it is (Remote, Springfield)"),
])
def test_remote_somewhere_unknown_is_held_not_assumed_worldwide(rules, place, held):
    o = job(location_raw=place, remote=Remote.REMOTE)
    geo.annotate(o)
    assert rules.reject(o) is None
    assert rules.hold(o) == held


def test_remote_in_another_region_is_rejected(rules):
    o = job(location_raw="Remote - LATAM", remote=Remote.REMOTE)
    geo.annotate(o)
    assert "restricted" in rules.reject(o)


# -- adapters --------------------------------------------------------------


def test_smartrecruiters_lists_then_reads(monkeypatch):
    row = {"id": "7", "name": "Graduate Software Engineer", "company":
           {"identifier": "Acme1", "name": "Acme"}, "releasedDate": "2026-12-01T00:00:00.000Z",
           "location": {"fullLocation": "Leeds, UK", "country": "gb", "hybrid": True}}
    detail = {"jobAd": {"sections": {"jobDescription": {"text": "<p>Build</p>"},
                                     "qualifications": {"text": "a degree"}}}}
    src = boards.SmartRecruiters(["Acme1"], queries=["software", "graduate"])
    monkeypatch.setattr(src, "_get_json", lambda url, **kw: detail if url.endswith("/7")
                        else {"content": [row]})
    [o] = src.fetch()  # found by both queries, listed once
    assert (o.org, o.countries, o.remote) == ("Acme", ["GB"], Remote.HYBRID)
    assert src.read(o) == "Build a degree"


@pytest.mark.parametrize("text,path,place", [
    ("Germany, Munich", "/job/x/y", "Germany, Munich"),
    ("3 Locations", "/job/Poland-Gdansk/Intern_1", "Poland Gdansk"),
    ("2 Locations", "/job/Intern_1", ""),
])
def test_workday_location(text, path, place):
    assert boards.Workday._location(text, path) == place


def test_simplify_keeps_open_roles_outside_the_us(monkeypatch):
    def row(title, places, active=True):
        return {"title": title, "company_name": "Acme", "url": "https://e.com/x",
                "locations": places, "active": active, "is_visible": True,
                "date_posted": datetime.now().timestamp()}

    src = boards.Simplify("https://e.com")
    monkeypatch.setattr(src, "_get_json", lambda url: [
        row("Engineer A", ["New York, NY", "London, UK"]),
        row("Engineer B", ["Cambridge, MA"]), row("Engineer C", ["Berlin"], active=False)])
    [o] = src.fetch()
    assert (o.title, o.location_raw) == ("Engineer A", "London, UK")


def test_an_early_career_list_settles_the_level(rules):
    o = job(enrichment={"early_career": True})
    geo.annotate(o)
    assert rules.hold(o, expect_facts=True) is None
    assert rules.hold(job(), expect_facts=True) == "not read yet"


def test_one_failing_board_keeps_the_others_and_the_order():
    class Boards(MultiSource):
        name = "x"

        def targets(self):
            return ["a", "bad", "c"]

        def fetch_one(self, target):
            yield job(target)
            if target == "bad":
                raise ValueError("boom")

    src = Boards()
    assert [o.title for o in src.fetch()] == ["a", "bad", "c"]
    assert src.failures == ["bad"]


# -- reading postings listed without text ----------------------------------


def test_text_is_read_once_and_can_rule_a_role_out(store, monkeypatch):
    config = Config.load(CONFIG_DIR)
    config.settings["llm"] = {"enabled": False}
    config.registers = []
    reads = []

    def read(o):
        reads.append(o.title)
        return "Security clearance required" if "Defence" in o.title else "Python " * 5

    def run():
        f = Funnel(config, store)
        f.readers = {"t": read}
        monkeypatch.setattr(f, "collect", lambda result: [
            job("Junior Software Engineer", url="https://e.com/1"),
            job("Junior Software Engineer, Defence", url="https://e.com/2"),
            job("Accountant", url="https://e.com/3")])
        return f.run()

    assert [o.title for o in run().new] == ["Junior Software Engineer"]
    assert sorted(reads) == ["Junior Software Engineer", "Junior Software Engineer, Defence"]
    run()
    assert len(reads) == 2


# -- deadlines -------------------------------------------------------------


@pytest.mark.parametrize("text,found", [
    ("Deadline: The last date to apply is 31st January, 2027.", date(2027, 1, 31)),
    ("Deadline December 30, 2026 Apply Now", date(2026, 12, 30)),
    ("Before the deadline, prepare. Application deadline: 8 January 2027 at 17:00",
     date(2027, 1, 8)),
    ("Posted 3 May 2026. No date given.", None),
    ("Deadline: 31 February 2027", None),
])
def test_find_deadline(text, found):
    assert open_calls.find_deadline(text) == found


@pytest.mark.parametrize("period,ends", [
    ("Nov 11, 2026 - Jan 11, 2027", date(2027, 1, 11)),
    ("Dec 21 - 27, 2026", date(2026, 12, 27)), ("", None),
])
def test_hackathon_end(period, ends):
    assert open_calls.Devpost._ends(period) == ends


@pytest.mark.parametrize("days,alert", [(1, 1), (2, 3), (3, 3), (26, 30), (30, 30), (31, 60)])
def test_the_nearest_alert_fires_even_for_a_late_entry(tmp_path, days, alert):
    due = date.today() + timedelta(days=days)
    path = tmp_path / "d.yaml"
    path.write_text(f"- {{name: X, url: 'https://e.com', deadline: {due}, recurring: false}}")
    [o] = Deadlines(file=str(path), alerts=[60, 30, 3, 1], window=30).fetch()
    assert f"{alert}d warning" in o.title


# -- judging open calls ----------------------------------------------------


def judge(rules, o):
    v = rules.evaluate(o, enrich=lambda _: pytest.fail("the LLM only reads jobs"))
    return v.rejected_by or v.held


@pytest.mark.parametrize("title,why", [
    ("MATS Summer 2027 Fellowship in USA (Fully Funded)", None),
    ("Global Peace Summit London 2027 (Fully Funded)", None),
    ("Imperial Inspires Scholarship 2027 in UK", None),
    ("Top 10 Scholarships in Denmark for International Students", "an article"),
    ("AI Fellowship 2027 for African Professionals (Funded)", "limited to others"),
    ("Online MBA Diversity Scholarships 2027 in UK", "not your level"),
    ("Physical AI Fellowship 2027 for Startups", "doesn't say it is funded"),
])
def test_what_is_worth_showing(rules, title, why):
    got = judge(rules, call(title))
    assert got is None if why is None else why in got


def test_closing_dates_decide(rules):
    title = "AI Fellowship 2027 (Fully Funded)"
    assert judge(rules, call(title, deadline=date.today() - timedelta(1))) == "deadline passed"
    assert judge(rules, call(title, deadline=date.today() + timedelta(1))) == "closes too soon"


def test_hackathons_need_a_prize_and_a_place_you_can_be(rules):
    def hack(prize="$500", **kw):
        return call("Hack", Kind.HACKATHON, enrichment={"prize": prize},
                    **{"remote": Remote.REMOTE, "location_raw": "Online", **kw})

    assert judge(rules, hack()) is None
    assert judge(rules, hack(prize="")) == "no cash prize"
    assert "in person" in judge(rules, hack(remote=Remote.ONSITE, location_raw="Hanoi"))
    assert judge(rules, hack(remote=Remote.ONSITE, location_raw="Berlin")) is None


@pytest.mark.parametrize("a,b,same", [
    ("NUS IRIS Internship 2027 in Singapore (Fully Funded)",
     "NUS IRIS Research Internship in Singapore 2027 | Paid", True),
    ("MATS Summer 2027 Fellowship in USA", "MATS Summer 2027 Fellowship – Fully Funded AI", True),
    ("NUS IRIS Internship 2027", "NUS IRIS Internship 2028", False),
    ("Aalto University Excellence Scholarship 2027", "University of Pecs Scholarship 2027", False),
    ("Yale University Summer Research Program 2027", "Columbia University Essay Contest 2027",
     False),
])
def test_the_same_call_on_two_blogs(a, b, same):
    assert same_call(a, b) is same


# -- delivery --------------------------------------------------------------


def test_extras_have_their_own_places():
    items = [job(f"J{i}", org=f"O{i}", score=5) for i in range(9)]
    items += [call(f"C{i}", org=f"B{i}", score=20) for i in range(9)]
    got = select_picks(items, limit=5, extras=2)
    assert [o.is_open_call for o in got] == [False] * 5 + [True] * 2


def test_a_call_outlives_its_days_on_the_feed_but_a_job_does_not(store):
    store.upsert(job())
    store.upsert(call("Dated"))
    store.upsert(call("Undated", deadline=None))

    def titles(age):
        seen = (datetime.now() - timedelta(days=age)).isoformat(timespec="seconds")
        store.conn.execute("UPDATE opportunities SET last_seen = ?", (seen,))
        return {o.title for o in store.undelivered(5, 5)}

    assert titles(0) == {"Software Engineer", "Dated", "Undated"}
    assert titles(5) == {"Dated", "Undated"}
    assert titles(20) == {"Dated"}


# -- Workday's rate limit --------------------------------------------------


@pytest.fixture
def workday(monkeypatch):
    """Workday against a fake clock and a server that allows `allowed` requests."""
    clock = {"now": 1000.0, "allowed": 99, "asked": []}
    monkeypatch.setattr(boards.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(boards.time, "sleep",
                        lambda s: clock.__setitem__("now", clock["now"] + s))

    def answer(request):
        clock["asked"].append(request.url.host.split(".")[0])
        if len(clock["asked"]) > clock["allowed"]:
            return httpx.Response(429)
        return httpx.Response(200, json={
            "jobPostings": [{"title": "Intern", "externalPath": "/job/Munich/x"}],
            "jobPostingInfo": {"jobDescription": "<p>Hi</p>"}})

    src = boards.Workday({f"t{i}.wd1/s": f"Org {i}" for i in range(10)}, pause=10, minutes=1)
    monkeypatch.setattr(src, "_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(answer)))
    return src, clock


def test_workday_takes_turns_and_keeps_to_its_time(workday):
    src, clock = workday
    assert len(list(src.fetch())) == 5
    assert clock["now"] <= 1000 + 60
    first = src._todays_boards(date(2026, 12, 27))
    second = src._todays_boards(date(2026, 12, 28))
    assert set(first) | set(second) == set(src.boards)


def test_the_shipped_workday_list_is_seen_every_two_days():
    entry = next(e for e in Config.load(CONFIG_DIR).sources if e["type"] == "workday")
    params = entry["params"]
    assert len(params["boards"]) <= 2 * params["per_day"]


def test_workday_gives_up_politely_and_keeps_what_it_has(workday):
    src, clock = workday
    src.minutes, src.per_day = 60, 10
    clock["allowed"] = 4
    assert len(list(src.fetch())) == 4
    assert len(clock["asked"]) == 7  # three refusals, then no more
    assert src.failures == []


def test_workday_refused_outright_is_reported(workday):
    src, clock = workday
    clock["allowed"] = 0
    with pytest.raises(RuntimeError):
        list(src.fetch())


def test_workday_reads_text_after_listing(workday):
    src, _ = workday
    [first, *_] = src.fetch()
    assert src.read(first) == "Hi"
