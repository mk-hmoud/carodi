"""Sites for the Middle East and Türkiye, which the global boards barely cover."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator
from datetime import date, datetime

from carodi.models import Kind, Opportunity, Remote
from carodi.sources.ats import MAX_DESCRIPTION, guess_kind, strip_html
from carodi.sources.base import Source, register
from carodi.sources.open_calls import call_kind

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)


class PageSource(Source):
    """A site read through its web pages, for want of an API."""

    def _page(self, url: str) -> str:
        with self._client() as client:
            response = client.get(url)
            response.raise_for_status()
            return response.text

    def _props(self, url: str) -> dict:
        """The data a Next.js page is rendered from."""
        match = _NEXT_DATA.search(self._page(url))
        if match is None:
            raise ValueError("the page no longer carries its data")
        return json.loads(match[1])["props"]["pageProps"]


@register("for9a")
class For9a(PageSource):
    """Scholarships and programmes for the Arab world, with real deadlines."""

    URL = "https://www.for9a.com/en/opportunity"

    def __init__(self, name: str = "for9a"):
        self.name = name

    def fetch(self) -> Iterator[Opportunity]:
        props = self._props(self.URL)
        rows = [*props["data"][0]["items"], *(props.get("latestOpportunities") or []),
                *(props.get("periodicOpportunities") or [])]
        seen: set[str] = set()
        for row in rows:
            if row["id"] in seen or row.get("closed"):
                continue
            seen.add(row["id"])
            title = html.unescape(row["title"]).strip()
            place = ((row.get("country") or {}).get("place") or {}).get("name") or ""
            deadline = None if row.get("no_deadline") else row.get("deadline")
            yield Opportunity(
                source=self.name,
                kind=call_kind(title),
                title=title,
                org=(row.get("organization") or {}).get("name") or "For9a",
                url=row["url"],
                location_raw=place,
                remote=Remote.REMOTE if row.get("is_remote") else Remote.UNKNOWN,
                deadline=date.fromisoformat(deadline[:10]) if deadline else None,
                enrichment={"open_call": True},
            )

    def read(self, opp: Opportunity) -> str:
        page = self._page(str(opp.url))
        body = page[max(page.find("<h1"), 0):]
        body = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", body)
        return strip_html(body)[:MAX_DESCRIPTION]


@register("techcareer")
class Techcareer(PageSource):
    """Technology jobs in Türkiye. The page shows the twenty newest."""

    URL = "https://www.techcareer.net/en/jobs"

    def __init__(self, name: str = "techcareer"):
        self.name = name

    def fetch(self) -> Iterator[Opportunity]:
        for row in self._props(self.URL)["initialJobList"]["jobListItems"]:
            places = " ".join(row.get("workPlaces") or []).casefold()
            if "uzaktan" in places or "remote" in places:
                remote = Remote.REMOTE
            else:
                remote = Remote.HYBRID if "hibrit" in places else Remote.ONSITE
            yield Opportunity(
                source=self.name,
                kind=guess_kind(row["title"]),
                title=row["title"].strip(),
                org=(row.get("owner") or {}).get("name") or "undisclosed employer",
                url=f"{self.URL}/detail/{row['slug']}",
                location_raw=row.get("location") or "Türkiye",
                countries=["TR"],
                remote=remote,
                # The English name of the role, for the keyword rules.
                tags=[row["jobTitleEn"]] if row.get("jobTitleEn") else [],
            )

    def read(self, opp: Opportunity) -> str:
        job = self._props(str(opp.url))["jobDetail"]
        years = " ".join(job["head"].get("yearsOfExperiences") or [])
        return strip_html(f"{years} {job['content'].get('description') or ''}")[:MAX_DESCRIPTION]


@register("youthall")
class Youthall(PageSource):
    """Internships and graduate programmes in Türkiye."""

    URL = "https://www.youthall.com/tr/is-ilanlari/"
    _CARD = re.compile(
        r'<a[^>]*href="([^"]+)"[^>]*>(?:(?!</a>).)*?<div class="jobs-cover">(.*?)</a>', re.DOTALL
    )

    def __init__(self, name: str = "youthall", pages: int = 3):
        self.name = name
        self.pages = pages

    def fetch(self) -> Iterator[Opportunity]:
        for page in range(1, self.pages + 1):
            cards = self._CARD.findall(self._page(f"{self.URL}?page={page}"))
            if not cards:
                if page == 1:
                    raise ValueError("no listings found, the page has probably changed")
                return
            for url, card in cards:
                yield self._convert(url, card)

    def _convert(self, url: str, card: str) -> Opportunity:
        title = strip_html(re.search(r"<h5>(.*?)</h5>", card, re.DOTALL)[1])
        employer = re.search(r'jobs-content-logo" alt="(.*?) logo"', card)
        tags = [strip_html(t) for t in
                re.findall(r'<div class="jobs-tag">(.*?)</div>', card, re.DOTALL)]
        closes = next((t for t in tags if re.fullmatch(r"\d\d\.\d\d\.\d{4}", t)), None)
        contract, place = (tags + [""])[0], (tags + [""])[-1]
        kind = guess_kind(title)
        opp = Opportunity(
            source=self.name,
            kind=Kind.INTERNSHIP if "staj" in contract.casefold() else kind,
            title=title,
            org=html.unescape(employer[1]) if employer else "undisclosed employer",
            url=url if url.startswith("http") else f"https://www.youthall.com{url}",
            location_raw=place if place != closes else "Türkiye",
            countries=["TR"],
            remote=Remote.HYBRID if "hibrit" in place.casefold() else Remote.UNKNOWN,
            deadline=datetime.strptime(closes, "%d.%m.%Y").date() if closes else None,
        )
        opp.enrichment["early_career"] = True
        return opp

    def read(self, opp: Opportunity) -> str:
        page = self._page(str(opp.url))
        page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page[max(page.find("<h1"), 0):])
        return strip_html(page)[:MAX_DESCRIPTION]
