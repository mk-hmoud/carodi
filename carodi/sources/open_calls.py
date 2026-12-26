"""Things to apply to that are not jobs: scholarships, funded programmes,
fellowships, competitions and hackathons.

They are marked `open_call`, which sends them through their own rules: a
scholarship has no sponsor licence, and its title never says "engineer".
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from time import mktime

import feedparser

from carodi.models import Kind, Opportunity, Remote
from carodi.sources.ats import _FELLOW_RE, _INTERN_RE, _PHD_RE, MAX_DESCRIPTION, strip_html
from carodi.sources.base import MultiSource, Source, register

_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_DATE = re.compile(
    rf"\b{_DAY}\s+(?:of\s+)?{_MONTH},?\s+(20\d\d)\b|\b{_MONTH}\s+{_DAY},?\s+(20\d\d)\b", re.I
)
_CUE = re.compile(
    r"deadline|last date|closing date|apply (?:by|before)|applications? (?:close|due|must be)"
    r"|closes on|open until", re.I
)


def parse_date(text: str) -> date | None:
    """The first written-out date in `text`, such as "31st January, 2027"."""
    for m in _DATE.finditer(text):
        day, month, year = (m[1], m[2], m[3]) if m[1] else (m[5], m[4], m[6])
        try:
            return date(int(year), _MONTHS[month.casefold()], int(day))
        except ValueError:
            continue
    return None


def find_deadline(text: str) -> date | None:
    """The date nearest after the first mention of a deadline that has one."""
    for cue in _CUE.finditer(text):
        if found := parse_date(text[cue.end() : cue.end() + 110]):
            return found
    return None


def call_kind(title: str) -> Kind:
    if re.search(r"hackathon", title, re.I):
        return Kind.HACKATHON
    if _PHD_RE.search(title):
        return Kind.PHD
    if _INTERN_RE.search(title):
        return Kind.INTERNSHIP
    if re.search(r"scholarship|bursar|tuition|master.?s\b", title, re.I):
        return Kind.SCHOLARSHIP
    if _FELLOW_RE.search(title):
        return Kind.FELLOWSHIP
    return Kind.PROGRAM


@register("opportunity_blogs")
class OpportunityBlogs(MultiSource):
    """WordPress sites announcing funded opportunities. `feeds` maps name to URL.

    Feeds hold about ten posts and often only a teaser, so an article is opened
    when the feed does not give the deadline.
    """

    def __init__(self, feeds: dict[str, str], name: str = "opportunities"):
        self.name = name
        self.feeds = feeds

    def targets(self) -> Iterable[str]:
        return self.feeds

    def fetch_one(self, label: str) -> Iterable[Opportunity]:
        with self._client() as client:
            response = client.get(self.feeds[label])
            response.raise_for_status()
            entries = feedparser.parse(response.content).entries
            if not entries:
                raise ValueError("no posts in the feed")

            def convert(entry) -> Opportunity:
                content = entry.get("content") or [{}]
                text = strip_html(content[0].get("value") or entry.get("summary", ""))
                deadline = find_deadline(text)
                if deadline is None:
                    try:
                        page = client.get(entry.link)
                        page.raise_for_status()
                        # From the heading on: menus above it list other posts.
                        body = strip_html(re.sub(
                            r"(?is)<(script|style)\b.*?</\1>", " ",
                            page.text[max(page.text.find("<h1"), 0):],
                        ))
                        deadline = find_deadline(body)
                        text = body if len(body) > len(text) else text
                    except Exception:  # noqa: BLE001 - the teaser is still useful
                        pass
                title = html.unescape(entry.title).strip()
                struct = entry.get("published_parsed")
                return Opportunity(
                    source=self.name,
                    kind=call_kind(title),
                    title=title,
                    org=label,
                    url=entry.link,
                    description=text[:MAX_DESCRIPTION],
                    posted_at=datetime.fromtimestamp(mktime(struct)) if struct else None,
                    deadline=deadline,
                    enrichment={"open_call": True},
                )

            with ThreadPoolExecutor(4) as pool:
                return list(pool.map(convert, entries))


@register("devpost")
class Devpost(Source):
    """Hackathons, online and in person."""

    API = "https://devpost.com/api/hackathons"

    def __init__(self, pages: int = 4, name: str = "devpost"):
        self.name = name
        self.pages = pages

    def fetch(self) -> Iterator[Opportunity]:
        for page in range(1, self.pages + 1):
            rows = self._get_json(
                self.API, params={"status[]": ["open", "upcoming"], "page": page}
            )["hackathons"]
            for row in rows:
                if not row.get("invite_only"):
                    yield self._convert(row)
            if not rows:
                return

    def _convert(self, row: dict) -> Opportunity:
        place = (row.get("displayed_location") or {}).get("location") or "Online"
        online = place.casefold() == "online"
        prize = strip_html(row.get("prize_amount") or "").replace(" ", "")
        amount = int(re.sub(r"\D", "", prize) or 0)
        themes = [t["name"] for t in row.get("themes") or []]
        return Opportunity(
            source=self.name,
            kind=Kind.HACKATHON,
            title=row["title"].strip(),
            org=row.get("organization_name") or "Devpost",
            url=row["url"],
            location_raw=place,
            remote=Remote.REMOTE if online else Remote.ONSITE,
            description=f"Themes: {', '.join(themes) or 'open'}. Prizes: {prize or 'none'}.",
            deadline=self._ends(row.get("submission_period_dates") or ""),
            enrichment={"open_call": True, "prize": prize if amount else "",
                        "prize_amount": amount},
        )

    @staticmethod
    def _ends(period: str) -> date | None:
        """The end of "Nov 11, 2026 - Jan 11, 2027" or "Dec 21 - 27, 2026"."""
        start, _, end = period.rpartition(" - ")
        if re.match(r"\d", end):
            end = f"{(start.split() or [''])[0]} {end}"
        return parse_date(end)
