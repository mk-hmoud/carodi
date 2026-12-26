"""Telegram digest: one short summary, then a card per pick.

Only the summary makes a sound. The cards arrive silently beneath it, each with
its own buttons, so acting on a job is one tap from the message that shows it.
"""

from __future__ import annotations

from collections.abc import Callable

from carodi import telegram
from carodi.sinks import cards
from carodi.sinks.cards import closes, esc, link
from carodi.models import Opportunity
from carodi.sinks.base import Sink, accountability_line

LIMIT = 3900  # under Telegram's 4096


class TelegramSink(Sink):
    name = "telegram"

    def __init__(self, token: str, chat_id: str):
        if not token or not chat_id:
            raise ValueError(
                "Telegram sink needs both a bot token and a chat id "
                "(set CARODI_TELEGRAM_TOKEN and CARODI_TELEGRAM_CHAT_ID)"
            )
        self.token = token
        self.chat_id = chat_id

    def render_summary(self, items: list[Opportunity], stats: dict, errors: dict) -> str:
        alerts = [o for o in items if o.curated]
        picks = len(items) - len(alerts)
        if picks:
            head = f"☀️ <b>{picks} worth a look today</b>"
        else:
            head = "☀️ Nothing worth applying to today."
        lines = [head]

        if alerts:
            lines.append("\n<b>Deadlines</b>")
            lines += [f"• {link(o)}\n  {closes(o.deadline)}" for o in alerts if o.deadline]

        lines.append(f"\n<i>{esc(accountability_line(stats))}</i>")
        if errors:
            detail = "; ".join(f"{name}: {why}" for name, why in sorted(errors.items()))
            lines.append(f"<i>⚠️ {esc(detail[:600])}</i>")
        return "\n".join(lines)

    def _chunks(self, text: str) -> list[str]:
        chunks, current = [], ""
        for line in text.split("\n"):
            if current and len(current) + len(line) + 1 > LIMIT:
                chunks.append(current)
                current = line
            else:
                current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)
        return chunks

    def _send(self, message: dict, silent: bool) -> None:
        telegram.call(
            self.token, "sendMessage",
            {"chat_id": self.chat_id, "disable_notification": silent, **message},
        )

    def deliver(
        self, items: list[Opportunity], accountability: dict, errors: dict,
        on_sent: Callable[[list[str]], None] = lambda fingerprints: None,
    ) -> None:
        alerts = [o for o in items if o.curated]
        picks = [o for o in items if not o.curated]

        # A quiet day should not buzz your phone to say so.
        chunks = self._chunks(self.render_summary(items, accountability, errors))
        for i, chunk in enumerate(chunks):
            message = {"text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True}
            if i == len(chunks) - 1 and accountability.get("saved"):
                message["reply_markup"] = {"inline_keyboard": [[{
                    "text": f"⭐ Saved ({accountability['saved']})",
                    "callback_data": cards.CB_SHOW_SAVED,
                }]]}
            self._send(message, silent=not items or i > 0)
        on_sent([o.fingerprint for o in alerts])

        # Recorded one by one: if the fourth card fails, the first three are not
        # sent again tomorrow.
        for opp in picks:
            self._send(cards.render(opp), silent=True)
            on_sent([opp.fingerprint])
