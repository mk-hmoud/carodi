from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from test_bot import FakeBot, buttons, say, tap

from carodi import settings_menu as menu
from carodi.cli import main
from carodi.config import Config
from carodi.models import Kind, Opportunity
from carodi.pipeline import Funnel, geo
from carodi.pipeline.rules import Rules
from carodi.settings import KIND_GROUPS, effective
from carodi.store import Store

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = str(ROOT / "config")


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db") as s:
        yield s


@pytest.fixture
def config():
    return Config.load(CONFIG_DIR)


def opp(title="Software Engineer", **kw) -> Opportunity:
    base = dict(source="test", org="Acme", url="https://example.com/1", countries=["DE"],
                location_raw="Berlin", description="python")
    return Opportunity(title=title, **{**base, **kw})


def reject(config, store, o):
    geo.annotate(o)
    return Rules(effective(config, store).profile).reject(o)


def test_nothing_changed_means_the_config_as_written(config, store):
    assert effective(config, store) is config


def test_changes_do_not_leak_into_the_loaded_config(config, store):
    before = list(config.profile["target_countries"])
    menu.tap(config, store, "set|country|DE")
    effective(config, store)
    assert config.profile["target_countries"] == before


def test_a_country_can_be_switched_off_and_on(config, store):
    assert reject(config, store, opp()) is None
    menu.tap(config, store, "set|country|DE")
    assert "not a target country" in reject(config, store, opp())
    menu.tap(config, store, "set|country|DE")
    assert reject(config, store, opp()) is None


def test_a_kind_can_be_switched_off_including_its_deadline_alerts(config, store):
    scholarship = opp("Chevening", kind=Kind.SCHOLARSHIP, curated=True)
    assert reject(config, store, scholarship) is None
    menu.tap(config, store, "set|kind|scholarship")
    assert "switched off" in reject(config, store, scholarship)


def test_languages_start_from_the_profile(config, store):
    menu.tap(config, store, "set|lang|de")
    got = effective(config, store).profile["identity"]["languages"]
    assert got == [*config.profile["identity"]["languages"], "de"]


def test_picks_per_day_stays_in_range(config, store):
    for _ in range(20):
        _, notice = menu.tap(config, store, "set|limit|up")
    assert effective(config, store).digest_limit == 10
    assert notice == "Between 1 and 10"
    for _ in range(20):
        menu.tap(config, store, "set|limit|down")
    assert effective(config, store).digest_limit == 1


@pytest.mark.parametrize("page,values", [("kind", list(KIND_GROUPS)), ("lang", ["en", "fr"])])
def test_the_last_option_cannot_be_switched_off(config, store, page, values):
    if page == "lang":
        store.set_setting("languages", values)
    notices = [menu.tap(config, store, f"set|{page}|{v}")[1] for v in values]
    assert notices[-1] == "Keep at least one"


def test_keywords_added_by_command_work_and_can_be_removed(config, store):
    bot = FakeBot()
    bot.config_dir = CONFIG_DIR
    say(bot, store, "/exclude Consultant")
    say(bot, store, "/include@carodi_bot Game Designer")
    assert "consultant" in reject(config, store, opp("Software Engineer Consultant"))
    assert reject(config, store, opp("Game Designer")) is None

    page = menu.screen(config, store, "words")
    for data in buttons(page):
        menu.tap(config, store, data)
    assert reject(config, store, opp("Game Designer")) == "no required keyword"


@pytest.mark.parametrize("text", ["/exclude", "/exclude x", "/include " + "y" * 60])
def test_unusable_keywords_are_refused_with_a_reason(store, text):
    bot = FakeBot()
    say(bot, store, text)
    assert store.settings() == {}
    assert len(bot.of("sendMessage")) == 1


def test_keyword_text_is_escaped(store):
    bot = FakeBot()
    say(bot, store, "/exclude <b>x")
    assert "<b>x" not in bot.of("sendMessage")[0]["text"]


def test_a_ruled_out_employer_can_be_allowed_again(config, store):
    o = opp(org="Acme Ltd")
    store.upsert(o)
    store.set_status(o.fingerprint, "skipped", skip_reason="company")
    [data, _back] = buttons(menu.screen(config, store, "blocked"))
    _, notice = menu.tap(config, store, data)
    assert "Acme Ltd" in notice
    assert store.blocked_orgs() == set()


def test_reset_asks_first_and_keeps_ruled_out_employers(config, store):
    o = opp()
    store.upsert(o)
    store.set_status(o.fingerprint, "skipped", skip_reason="company")
    menu.tap(config, store, "set|country|DE")
    menu.tap(config, store, "set|reset")
    assert store.settings()
    menu.tap(config, store, "set|reset|yes")
    assert store.settings() == {}
    assert store.blocked_orgs()


def test_every_screen_fits_telegram(config, store):
    for i in range(50):
        store.set_setting("include", [f"keyword {i}" * 3 for i in range(50)])
    for page in ("", "lang", "country", "kind", "words", "blocked", "reset"):
        message = menu.screen(config, store, page)
        data = buttons(message)
        assert len(message["text"]) < 4096 and len(data) <= 100
        assert all(len(d.encode()) <= 64 for d in data)
        for d in data:
            assert d.startswith("set")


def test_settings_open_and_change_in_place_from_the_chat(store):
    bot = FakeBot()
    bot.config_dir = CONFIG_DIR
    say(bot, store, "/settings")
    assert "Picks per day" in bot.of("sendMessage")[0]["text"]
    tap(bot, store, "set|limit|up")
    assert "<b>6</b>" in bot.of("editMessageText")[0]["text"]


def test_a_stored_pick_is_withdrawn_when_you_exclude_it(config, store, monkeypatch):
    config.settings["llm"] = {"enabled": False}
    config.registers = []

    def run():
        f = Funnel(effective(config, store), store)
        monkeypatch.setattr(f, "collect", lambda result: [opp(tags=["junior"])])
        f.run()

    run()
    assert len(store.undelivered()) == 1
    menu.tap(config, store, "set|country|DE")
    run()
    assert store.undelivered() == []


def test_validate_accepts_the_shipped_config_and_rejects_a_broken_one(tmp_path, capsys):
    assert main(["-c", CONFIG_DIR, "validate"]) == 0
    for name in ("profile.yaml", "sources.yaml"):
        (tmp_path / name).write_text((ROOT / "config" / name).read_text())
    (tmp_path / "sources.yaml").write_text("sources:\n  - {type: nonsense}\n")
    assert main(["-c", str(tmp_path), "validate"]) == 1
    (tmp_path / "sources.yaml").write_text("sources: [\n")
    assert main(["-c", str(tmp_path), "validate"]) == 1
    assert "Traceback" not in capsys.readouterr().err


# -- update script ---------------------------------------------------------


def git(cwd, *args) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A clone with a stub docker that logs its calls and fails on request."""
    origin, clone, bin_ = tmp_path / "origin", tmp_path / "clone", tmp_path / "bin"
    (origin / "deploy/docker").mkdir(parents=True)
    script = origin / "deploy/docker/update.sh"
    script.write_text((ROOT / "deploy/docker/update.sh").read_text())
    script.chmod(0o755)
    git(origin, "init", "-q", "-b", "main")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(origin), str(clone))

    bin_.mkdir()
    log = tmp_path / "log"
    for tool in ("docker", "systemctl"):
        path = bin_ / tool
        path.write_text(
            f'#!/bin/sh\necho "{tool} $*" >> {log}\n'
            f'case "$*" in *"$(cat {tmp_path}/fail 2>/dev/null || echo NEVER)"*) exit 1;; esac\n'
        )
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")

    class Server:
        def push(self):
            (origin / "new").write_text("x")
            git(origin, "add", ".")
            git(origin, "commit", "-qm", "two")
            return git(origin, "rev-parse", "HEAD")

        def fail_on(self, text):
            (tmp_path / "fail").write_text(text)

        def update(self) -> str:
            log.write_text("")
            subprocess.run([str(clone / "deploy/docker/update.sh")], check=True,
                           capture_output=True)
            return log.read_text()

        def head(self):
            return git(clone, "rev-parse", "HEAD")

    s = Server()
    s.clone = clone
    return s


def test_update_applies_a_good_push_and_restarts_the_bot(server):
    new = server.push()
    calls = server.update()
    assert server.head() == new
    assert "restart" in calls and "notify" not in calls


def test_update_without_changes_leaves_the_bot_alone(server):
    assert "systemctl" not in server.update()


@pytest.mark.parametrize("step", ["compose build", "carodi validate"])
def test_a_bad_push_is_rolled_back_and_reported_once(server, step):
    old = server.head()
    server.push()
    server.fail_on(step)
    calls = server.update()
    assert server.head() == old
    assert "tag carodi:previous carodi:local" in calls
    assert "notify" in calls and "restart" not in calls
    assert "notify" not in server.update()


def test_edits_made_on_the_server_survive(server):
    (server.clone / "new").write_text("mine")
    old = server.head()
    server.push()
    calls = server.update()
    assert server.head() == old
    assert (server.clone / "new").read_text() == "mine"
    assert "notify" in calls
