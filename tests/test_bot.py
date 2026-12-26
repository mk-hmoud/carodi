from __future__ import annotations

from datetime import date, timedelta

import pytest

from carodi.bot import Bot
from carodi.models import Kind, Opportunity
from carodi.sinks import cards
from carodi.store import Store
from carodi.telegram import TelegramError


def opp(**kw) -> Opportunity:
    base = dict(
        source="test", title="Backend Engineer", org="Monzo",
        url="https://example.com/job/1", location_raw="London, UK",
    )
    return Opportunity(**{**base, **kw})


class FakeBot(Bot):
    """Records API calls instead of making them."""

    def __init__(self, db_path="unused"):
        super().__init__(token="t", chat_id="42", db_path=str(db_path))
        self.calls: list[tuple[str, dict]] = []
        self.updates: list[dict] = []

    def _call(self, method, payload=None, http_timeout=30.0):
        self.calls.append((method, payload or {}))
        return {"result": self.updates if method == "getUpdates" else []}

    def of(self, method: str) -> list[dict]:
        return [p for m, p in self.calls if m == method]


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as s:
        yield s


def add(store: Store, *opps: Opportunity) -> None:
    for o in opps:
        store.upsert(o)
    store.commit()


def tap(bot: Bot, store: Store, data: str, chat: int = 42) -> None:
    bot.handle_callback(
        {"id": "q", "data": data, "message": {"message_id": 7, "chat": {"id": chat}}}, store
    )


def say(bot: Bot, store: Store, text: str, chat: int = 42) -> None:
    bot.handle_message({"text": text, "chat": {"id": chat}}, store)


def buttons(message: dict) -> list[str]:
    rows = message["reply_markup"]["inline_keyboard"]
    return [b["callback_data"] for row in rows for b in row if "callback_data" in b]


def status(store: Store, o: Opportunity):
    return store.conn.execute(
        "SELECT status, skip_reason, decided_at FROM opportunities WHERE fingerprint = ?",
        (o.fingerprint,),
    ).fetchone()


def test_constructor_refuses_without_credentials():
    with pytest.raises(ValueError, match="bot token"):
        Bot(token="", chat_id="c", db_path="x")


# -- cards -----------------------------------------------------------------


def test_a_card_says_what_the_job_is_and_what_to_check():
    o = opp(deadline=date.today() + timedelta(days=3))
    o.enrichment = {
        "sponsor_relevant": ["GB"],
        "llm": {"summary": "Build payment APIs in Go.", "sponsorship": "unmentioned",
                "is_entry_level": True, "min_years_experience": 1},
    }
    text = cards.render(o)["text"]
    assert "Build payment APIs in Go." in text
    assert "licensed visa sponsor (GB)" in text and "entry level" in text
    assert "asks for 1 year of experience" in text
    assert "closes in 3 days" in text
    assert "isn't mentioned" not in text  # a licensed sponsor answers that


def test_an_uncertain_sponsor_match_is_something_to_check():
    o = opp()
    o.enrichment = {"sponsor_relevant": ["GB"], "sponsor_uncertain": ["GB≈Monzo Ltd (90%)"]}
    good, check = cards.evidence(o)
    assert good == []
    assert "Monzo Ltd" in check[0]


def test_card_escapes_html():
    text = cards.render(opp(title="C++ & <script>", org="A<b>"))["text"]
    assert "<script>" not in text and "A<b>" not in text


def test_callback_data_fits_telegrams_limit():
    o = opp()
    messages = [cards.render(o), cards.render_decided(o, "skipped", ask_why=True)]
    assert all(len(d.encode()) <= 64 for m in messages for d in buttons(m))


# -- buttons ---------------------------------------------------------------


@pytest.mark.parametrize("action,expected", [("a", "applied"), ("v", "saved"), ("s", "skipped")])
def test_a_tap_records_the_decision_and_collapses_the_card(store, action, expected):
    o = opp()
    add(store, o)
    bot = FakeBot()
    tap(bot, store, f"{action}|{o.fingerprint}")
    assert status(store, o)["status"] == expected
    assert status(store, o)["decided_at"]
    [edit] = bot.of("editMessageText")
    assert edit["message_id"] == 7
    assert cards.DONE[expected] in edit["text"]
    assert len(bot.of("answerCallbackQuery")) == 1


def test_a_reason_is_optional_and_recorded_when_given(store):
    o = opp()
    add(store, o)
    bot = FakeBot()
    tap(bot, store, f"s|{o.fingerprint}")
    assert f"r|{o.fingerprint}|senior" in buttons(bot.of("editMessageText")[0])
    tap(bot, store, f"r|{o.fingerprint}|senior")
    assert status(store, o)["skip_reason"] == "senior"
    assert store.skip_reasons() == {"senior": 1}


def test_ruling_out_an_employer_is_remembered_across_legal_names(store):
    o = opp(org="Monzo Ltd")
    add(store, o)
    tap(FakeBot(), store, f"r|{o.fingerprint}|company")
    assert opp(org="Monzo").org_key in store.blocked_orgs()


def test_undo_restores_the_card_and_unblocks_the_employer(store):
    o = opp()
    add(store, o)
    bot = FakeBot()
    tap(bot, store, f"r|{o.fingerprint}|company")
    tap(bot, store, f"u|{o.fingerprint}")
    assert status(store, o)["status"] == "notified"
    assert store.blocked_orgs() == set()
    assert f"a|{o.fingerprint}" in buttons(bot.of("editMessageText")[-1])


def test_buttons_on_digests_sent_before_the_redesign_still_work(store):
    o = opp()
    add(store, o)
    bot = FakeBot()
    tap(bot, store, "tri")
    assert "Backend Engineer" in bot.of("sendMessage")[0]["text"]
    tap(bot, store, f"a|{o.fingerprint}|0")
    assert status(store, o)["status"] == "applied"


@pytest.mark.parametrize("data", ["nonsense", "", "a|0000000000000000", "x"])
def test_an_unusable_button_is_still_answered(store, data):
    bot = FakeBot()
    tap(bot, store, data)
    assert len(bot.of("answerCallbackQuery")) == 1
    assert bot.of("editMessageText") == []


# -- commands --------------------------------------------------------------


def test_picks_moves_on_instead_of_repeating(store):
    items = [opp(org=f"Employer {i}", score=i) for i in range(7)]
    add(store, *items)
    bot = FakeBot()
    say(bot, store, "/picks")
    first = [m["text"] for m in bot.of("sendMessage")]
    assert "Employer 6" in first[0] and "2 more" in first[-1]
    bot.calls.clear()
    say(bot, store, "/picks@carodi_bot")
    second = [m["text"] for m in bot.of("sendMessage")]
    assert len(second) == 2 and "Employer 1" in second[0]


def test_held_lists_the_reason(store):
    add(store, opp(held="needs German"))
    bot = FakeBot()
    say(bot, store, "/held")
    assert "needs German" in bot.of("sendMessage")[0]["text"]


def test_saved_lists_saved_jobs(store):
    o = opp()
    add(store, o)
    store.set_status(o.fingerprint, "saved")
    bot = FakeBot()
    say(bot, store, "/saved")
    assert "Backend Engineer" in bot.of("sendMessage")[0]["text"]


@pytest.mark.parametrize("command", ["/picks", "/saved", "/held", "/stats", "/start", "hi"])
def test_every_command_answers_on_an_empty_database(store, command):
    bot = FakeBot()
    say(bot, store, command)
    assert len(bot.of("sendMessage")) == 1


def test_strangers_get_nothing(store):
    o = opp()
    add(store, o)
    bot = FakeBot()
    say(bot, store, "/picks", chat=99)
    tap(bot, store, f"a|{o.fingerprint}", chat=99)
    assert bot.of("sendMessage") == []
    assert status(store, o)["status"] == "new"


# -- loop ------------------------------------------------------------------


def test_one_bad_update_does_not_stop_the_rest(store, monkeypatch):
    add(store, opp())
    bot = FakeBot()
    bot.updates = [
        {"update_id": 1, "message": {"text": "/stats", "chat": {"id": 42}}},
        {"update_id": 2, "message": {"text": "/picks", "chat": {"id": 42}}},
    ]
    monkeypatch.setattr(bot, "show_stats", lambda s: 1 / 0)
    assert bot.poll_once(store) == 2
    assert len(bot.of("sendMessage")) == 1
    bot.poll_once(store)
    assert bot.of("getUpdates")[1]["offset"] == 3


def test_a_rejected_poll_backs_off(tmp_path, monkeypatch):
    """Regression: a 401 returned at once and the loop retried thousands of
    times a second."""
    naps = []

    def nap(seconds):
        naps.append(seconds)
        raise KeyboardInterrupt

    class Rejected(FakeBot):
        def _call(self, method, payload=None, http_timeout=30.0):
            raise TelegramError(method, 401)

    monkeypatch.setattr("carodi.bot.time.sleep", nap)
    with pytest.raises(KeyboardInterrupt):
        Rejected(tmp_path / "t.db").run_forever()
    assert naps == [15]


def test_kind_icons_cover_what_can_be_picked():
    for kind in Kind:
        assert cards.render(opp(kind=kind))["text"]
