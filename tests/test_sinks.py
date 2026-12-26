from __future__ import annotations

from datetime import date, timedelta

import pytest

from carodi import telegram
from carodi.models import Kind, Opportunity
from carodi.sinks import ConsoleSink
from carodi.sinks.base import source_label, sponsor_badge
from carodi.sinks.telegram import LIMIT, TelegramSink


def opp(**kw) -> Opportunity:
    base = dict(
        source="test", title="Backend Engineer", org="Monzo",
        url="https://example.com/job/1", location_raw="London, UK",
    )
    return Opportunity(**{**base, **kw})


def alert(**kw) -> Opportunity:
    return opp(kind=Kind.SCHOLARSHIP, title="Chevening", curated=True,
               deadline=date.today() + timedelta(days=14), **kw)


STATS = {"days": 30, "delivered": 62, "applied": 3, "saved": 0}


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram, "call", lambda token, method, payload: calls.append(payload))
    return calls


def sink() -> TelegramSink:
    return TelegramSink(token="t", chat_id="c")


def test_sink_refuses_to_construct_without_credentials():
    with pytest.raises(ValueError, match="bot token"):
        TelegramSink(token="", chat_id="c")


def test_digest_is_a_summary_then_one_card_per_pick(sent):
    done = []
    sink().deliver([alert(), opp(), opp(org="Wise")], STATS, {}, on_sent=done.extend)
    assert len(sent) == 3
    assert "2 worth a look" in sent[0]["text"]
    assert "Chevening" in sent[0]["text"] and "closes in 14 days" in sent[0]["text"]
    assert "3 applied" in sent[0]["text"]
    assert "Monzo" in sent[1]["text"] and "Wise" in sent[2]["text"]
    assert len(done) == 3


def test_only_the_summary_makes_a_sound(sent):
    sink().deliver([opp(), opp(org="Wise")], STATS, {})
    assert [m["disable_notification"] for m in sent] == [False, True, True]


def test_an_empty_day_is_silent_and_says_so(sent):
    sink().deliver([], STATS, {})
    [only] = sent
    assert "Nothing worth applying to" in only["text"]
    assert only["disable_notification"] is True


def test_a_deadline_still_makes_a_sound_on_a_day_without_picks(sent):
    sink().deliver([alert()], STATS, {})
    assert sent[0]["disable_notification"] is False


def test_cards_already_sent_are_recorded_when_a_later_one_fails(monkeypatch):
    done, calls = [], []

    def call(token, method, payload):
        calls.append(payload)
        if len(calls) == 3:
            raise telegram.TelegramError(method, 500)

    monkeypatch.setattr(telegram, "call", call)
    first, second = opp(), opp(org="Wise")
    with pytest.raises(telegram.TelegramError):
        sink().deliver([first, second], STATS, {}, on_sent=done.extend)
    assert done == [first.fingerprint]


def test_failed_sources_are_named_with_the_reason(sent):
    sink().deliver([], STATS, {"lever": "no response from plaid"})
    assert "lever: no response from plaid" in sent[0]["text"]


def test_saved_jobs_are_one_tap_away(sent):
    sink().deliver([], {**STATS, "saved": 2}, {})
    [[button]] = sent[0]["reply_markup"]["inline_keyboard"]
    assert button == {"text": "⭐ Saved (2)", "callback_data": "saved"}


def test_long_summaries_are_chunked_without_losing_anything():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
    chunks = sink()._chunks(text)
    assert len(chunks) > 1 and all(len(c) <= LIMIT for c in chunks)
    assert "\n".join(chunks) == text


def test_console_sink_prints_and_reports(capsys):
    done = []
    ConsoleSink().deliver([opp(), opp(kind=Kind.PHD, title="PhD student")], STATS, {}, done.extend)
    out = capsys.readouterr().out
    assert "Backend Engineer" in out and "PhD student" in out
    assert len(done) == 2


def test_sponsor_badge_distinguishes_certain_from_uncertain():
    o = opp()
    o.enrichment = {"sponsor_relevant": ["GB"], "sponsor_uncertain": []}
    assert sponsor_badge(o) == "✅ sponsor: GB"
    o.enrichment["sponsor_uncertain"] = ["GB≈Wise Payments Ltd (90%)"]
    assert sponsor_badge(o).startswith("⚠️ sponsor?")


def test_ats_sources_show_the_provider_not_the_board():
    assert source_label(opp(source="greenhouse:monzo")) == "greenhouse"
    assert source_label(opp(source="eures")) == "eures"
