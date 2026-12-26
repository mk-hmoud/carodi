"""The interactive half of the digest: buttons and commands.

Every card in the digest carries its own buttons, and a tap edits that card in
place. The commands reach what the digest leaves out: more picks, what you
saved, and what was held back and why.

Long polling rather than a webhook: no inbound port, no TLS, no reverse proxy.
"""

from __future__ import annotations

import logging
import time

from carodi import settings, settings_menu, telegram
from carodi.config import Config
from carodi.sinks import cards
from carodi.sinks.cards import REASONS, esc, link
from carodi.sinks.base import accountability_line
from carodi.store import Store

log = logging.getLogger(__name__)

PAGE = 5

COMMANDS = {
    "picks": "Best open matches you haven't decided on",
    "saved": "Jobs you saved",
    "held": "What was held back, and why",
    "stats": "What you've done in the last 30 days",
    "settings": "Languages, countries, picks per day and more",
    "exclude": "Hide titles containing a word: /exclude consultant",
    "include": "Look for more titles: /include game developer",
}


class Bot:
    def __init__(self, token: str, chat_id: str, db_path: str, poll_timeout: int = 50,
                 config_dir: str = "config"):
        if not token or not chat_id:
            raise ValueError(
                "carodi bot needs both a bot token and a chat id "
                "(set CARODI_TELEGRAM_TOKEN and CARODI_TELEGRAM_CHAT_ID)"
            )
        self.token = token
        self.chat_id = str(chat_id)
        self.db_path = db_path
        self.poll_timeout = poll_timeout
        self.config_dir = config_dir
        self._offset: int | None = None

    # -- transport ------------------------------------------------------------

    def _call(self, method: str, payload: dict | None = None, http_timeout: float = 30.0) -> dict:
        return telegram.call(self.token, method, payload, http_timeout)

    def _send(self, message: dict) -> None:
        self._call(
            "sendMessage", {"chat_id": self.chat_id, "disable_notification": True, **message}
        )

    def _say(self, text: str, keyboard: list | None = None) -> None:
        self._send({
            "text": text, "parse_mode": "HTML", "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": keyboard or []},
        })

    def _edit(self, message_id: int, message: dict) -> None:
        try:
            self._call(
                "editMessageText", {"chat_id": self.chat_id, "message_id": message_id, **message}
            )
        except telegram.TelegramError as exc:
            # A double tap asks for an edit that changes nothing, which Telegram
            # reports as an error. The decision is already recorded.
            if exc.status != 400:
                raise
            log.info("edit ignored: %s", exc)

    # -- commands -------------------------------------------------------------

    def show_picks(self, store: Store) -> None:
        # No offset: deciding on a card removes it from the list, so paging by
        # position would skip some. Cards already on screen go to the back.
        everything = store.undecided(limit=500)
        shown = store.sent_as_picks()
        fresh = [o for o in everything if o.fingerprint not in shown]
        batch = (fresh or everything)[:PAGE]
        if not batch:
            self._say("No open matches right now. /held shows what was kept back.")
            return
        for opp in batch:
            self._send(cards.render(opp))
        store.mark_notified(o.fingerprint for o in batch)
        left = len(fresh) - len(batch)
        if left > 0:
            self._say(
                f"{left} more like these.",
                [[{"text": "Show 5 more", "callback_data": cards.CB_PICKS}]],
            )

    def show_saved(self, store: Store) -> None:
        saved = store.saved(limit=10)
        if not saved:
            self._say("Nothing saved yet. Tap ⭐ on a job to keep it here.")
        for opp in saved:
            self._send(cards.render(opp))

    def show_held(self, store: Store) -> None:
        held = store.held(limit=10)
        if not held:
            self._say("Nothing is being held back.")
            return
        lines = ["<b>Held back</b>, best first:"]
        lines += [f"• {link(o)} — {esc(o.org)}\n  <i>{esc(o.held or '')}</i>" for o in held]
        self._say("\n".join(lines))

    def show_stats(self, store: Store) -> None:
        stats = store.accountability()
        lines = [esc(accountability_line(stats)),
                 f"{stats['undecided']} open matches · {stats['held']} held back"]
        if reasons := store.skip_reasons():
            why = ", ".join(f"{REASONS.get(k, k).lower()} {n}" for k, n in reasons.items())
            lines.append(f"Why you said no: {esc(why)}")
        self._say("\n".join(lines))

    def show_settings(self, store: Store) -> None:
        self._send(settings_menu.screen(Config.load(self.config_dir), store))

    def add_word(self, store: Store, key: str, text: str) -> None:
        if not text:
            self._say(f"Add the words after it, like <code>/{key} "
                      f"{'consultant' if key == 'exclude' else 'game developer'}</code>")
            return
        word, problem = settings.add_word(store, key, text)
        if word is None:
            self._say(esc(problem))
            return
        effect = "Hiding titles with" if key == "exclude" else "Also looking for titles with"
        self._say(
            f"{effect} “{esc(word)}” from the next digest.",
            [[settings_menu.button("See all keywords", "words")]],
        )

    def handle_message(self, message: dict, store: Store) -> None:
        # Anyone can find a bot by name and write to it; only you get answers.
        if str((message.get("chat") or {}).get("id")) != self.chat_id:
            return
        first, _, rest = (message.get("text") or "").strip().partition(" ")
        command = first.split("@")[0].lstrip("/").casefold()
        if command in ("include", "exclude"):
            self.add_word(store, command, rest.strip())
            return
        show = {
            "picks": self.show_picks, "saved": self.show_saved,
            "held": self.show_held, "stats": self.show_stats,
            "settings": self.show_settings,
        }.get(command)
        if show:
            show(store)
        else:
            self._say("\n".join(f"/{name} — {what}" for name, what in COMMANDS.items()))

    # -- buttons --------------------------------------------------------------

    def handle_callback(self, query: dict, store: Store) -> None:
        message = query.get("message") or {}
        notice = ""
        try:
            if str((message.get("chat") or {}).get("id")) == self.chat_id:
                notice = self._act(query.get("data") or "", message.get("message_id"), store)
        finally:
            # Always answered, or the button shows a spinner until it times out.
            self._call(
                "answerCallbackQuery", {"callback_query_id": query["id"], "text": notice}
            )

    def _act(self, data: str, message_id: int, store: Store) -> str:
        action, _, rest = data.partition("|")
        if action in (cards.CB_PICKS, "tri"):  # "tri": the button on old digests
            self.show_picks(store)
            return ""
        if action == cards.CB_SHOW_SAVED:
            self.show_saved(store)
            return ""

        if action == settings_menu.PREFIX:
            message, notice = settings_menu.tap(Config.load(self.config_dir), store, data)
            self._edit(message_id, message)
            return notice

        fingerprint, _, extra = rest.partition("|")
        opp = store.get(fingerprint) if fingerprint else None
        if opp is None:
            log.warning("unusable callback payload: %r", data)
            return "That one is no longer available"

        if action == cards.CB_APPLIED:
            store.set_status(fingerprint, "applied")
            self._edit(message_id, cards.render_decided(opp, "applied"))
            return "Nice. Marked as applied"
        if action == cards.CB_SAVED:
            store.set_status(fingerprint, "saved")
            self._edit(message_id, cards.render_decided(opp, "saved"))
            return "Saved"
        if action == cards.CB_SKIPPED:
            # Recorded before asking why, so ignoring the question still counts.
            store.set_status(fingerprint, "skipped")
            self._edit(message_id, cards.render_decided(opp, "skipped", ask_why=True))
            return ""
        if action == cards.CB_REASON and extra in REASONS:
            store.set_status(fingerprint, "skipped", skip_reason=extra)
            self._edit(message_id, cards.render_decided(opp, "skipped"))
            return f"Won't show {opp.org} again" if extra == "company" else "Noted"
        if action == cards.CB_UNDO:
            store.set_status(fingerprint, "notified")
            self._edit(message_id, cards.render(opp))
            return "Undone"
        log.warning("unrecognized callback payload: %r", data)
        return ""

    # -- loop -----------------------------------------------------------------

    def poll_once(self, store: Store) -> int:
        payload = {
            "timeout": self.poll_timeout,
            "allowed_updates": ["callback_query", "message"],
        }
        if self._offset is not None:
            payload["offset"] = self._offset

        # Read timeout must exceed the long-poll timeout or every poll aborts.
        result = self._call("getUpdates", payload, http_timeout=self.poll_timeout + 15)
        updates = result.get("result") or []

        for update in updates:
            self._offset = update["update_id"] + 1
            try:
                if query := update.get("callback_query"):
                    self.handle_callback(query, store)
                elif message := update.get("message"):
                    self.handle_message(message, store)
            except Exception:  # noqa: BLE001 - one bad update must not kill the bot
                log.exception("update failed")
        return len(updates)

    def register_commands(self) -> None:
        """Fill in Telegram's command menu, so there is nothing to remember."""
        self._call("setMyCommands", {
            "commands": [{"command": k, "description": v} for k, v in COMMANDS.items()]
        })

    def run_forever(self) -> None:
        log.info("carodi bot listening")
        try:
            self.register_commands()
        except Exception as exc:  # noqa: BLE001 - a menu is not worth refusing to start
            log.warning("could not register commands: %s", exc)
        while True:
            try:
                with Store(self.db_path) as store:
                    self.poll_once(store)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - survive transient network failure
                log.warning("poll failed; retrying in 15s: %s", exc)
                time.sleep(15)
