"""More applicant-tracking systems, and the lists built on top of them.

Several of these list thousands of jobs without their text, and fetching every
text would take an hour. They leave `description` empty and implement
`read(opp)`, which the runner calls only for roles whose title, country and
sponsor already qualify.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from xml.etree import ElementTree

import feedparser

from carodi.models import Opportunity, Remote
from carodi.sources.ats import MAX_DESCRIPTION, _parse_dt, guess_kind, guess_remote, strip_html
from carodi.sources.base import MultiSource, Source, register

log = logging.getLogger(__name__)


def clean(html: str) -> str:
    return strip_html(html)[:MAX_DESCRIPTION]


@register("smartrecruiters")
class SmartRecruiters(MultiSource):
    API = "https://api.smartrecruiters.com/v1/companies/{board}/postings"

    def __init__(self, boards: list[str], queries: list[str] | None = None,
                 pages: int = 2, name: str = "smartrecruiters"):
        self.name = name
        self.boards = boards
        self.queries = queries or ["software"]
        self.pages = pages

    def targets(self) -> Iterable[str]:
        return self.boards

    def fetch_one(self, board: str) -> Iterator[Opportunity]:
        seen: set[str] = set()
        for query in self.queries:
            for page in range(self.pages):
                rows = self._get_json(
                    self.API.format(board=board),
                    params={"q": query, "limit": 100, "offset": page * 100},
                )["content"]
                for row in rows:
                    if row["id"] not in seen:
                        seen.add(row["id"])
                        yield self._convert(row)
                if len(rows) < 100:
                    break

    def _convert(self, row: dict) -> Opportunity:
        loc = row.get("location") or {}
        country = (loc.get("country") or "").upper()
        if loc.get("remote"):
            remote = Remote.REMOTE
        else:
            remote = Remote.HYBRID if loc.get("hybrid") else Remote.ONSITE
        company = row["company"]
        return Opportunity(
            source=self.name,
            kind=guess_kind(row["name"]),
            title=row["name"],
            org=company["name"],
            url=f"https://jobs.smartrecruiters.com/{company['identifier']}/{row['id']}",
            location_raw=loc.get("fullLocation") or loc.get("city") or "",
            countries=[country] if len(country) == 2 else [],
            remote=remote,
            posted_at=_parse_dt(row.get("releasedDate")),
        )

    def read(self, opp: Opportunity) -> str:
        board, job = str(opp.url).rstrip("/").split("/")[-2:]
        sections = self._get_json(f"{self.API.format(board=board)}/{job}")["jobAd"]["sections"]
        # The company blurb is last: it is the part to lose if the text is cut.
        wanted = ("jobDescription", "qualifications", "additionalInformation", "companyDescription")
        return clean(" ".join((sections.get(k) or {}).get("text") or "" for k in wanted))


class RateLimited(Exception):
    """The server wants fewer requests than we have left to make."""


@register("workday")
class Workday(Source):
    """Workday career sites. `boards` maps "tenant.wdN/site" to the employer.

    The site never states the employer's name, and the sponsor register is
    matched by name, so it has to be given.

    Every employer sits behind one rate limit, and it is strict: from a server,
    five requests are answered and the sixth is refused for minutes. So
    `per_day` employers are read each day, in turn, `pause` seconds apart.
    Twice `per_day` is the most to list: a job not seen for two days is taken
    to be closed.
    """

    PAGE = 20  # the endpoint refuses more
    COOL_DOWN = 45

    def __init__(self, boards: dict[str, str], query: str = "software intern",
                 per_day: int = 5, pause: float = 10, minutes: float = 2,
                 name: str = "workday"):
        self.name = name
        self.boards = boards
        self.query = query
        self.per_day = per_day
        self.pause = pause
        self.minutes = minutes
        self.failures: list[str] = []
        self._lock = threading.Lock()
        self._last = 0.0
        self._stop_at = 0.0
        self._refused = 0

    @staticmethod
    def _api(board: str) -> str:
        host, site = board.split("/")
        return f"https://{host}.myworkdayjobs.com/wday/cxs/{host.split('.')[0]}/{site}"

    def _ask(self, method: str, url: str, **kwargs) -> dict:
        with self._lock, self._client() as client:
            while True:
                wait = max(self._last + self.pause - time.monotonic(), 0)
                if self._refused >= 3 or time.monotonic() + wait > self._stop_at:
                    raise RateLimited
                time.sleep(wait)
                response = client.request(method, url, **kwargs)
                self._last = time.monotonic()
                if response.status_code != 429:
                    self._refused = 0
                    response.raise_for_status()
                    return response.json()
                self._refused += 1
                self._last += self.COOL_DOWN

    def _todays_boards(self, today: date) -> list[str]:
        boards = list(self.boards)
        start = today.toordinal() * self.per_day % len(boards)
        return (boards[start:] + boards[:start])[: self.per_day]

    def fetch(self) -> Iterator[Opportunity]:
        self._stop_at = time.monotonic() + self.minutes * 60
        done = 0
        for board in self._todays_boards(date.today()):
            try:
                data = self._ask("POST", f"{self._api(board)}/jobs", json={
                    "appliedFacets": {}, "limit": self.PAGE, "offset": 0,
                    "searchText": self.query,
                })
            except RateLimited:
                break
            except Exception as exc:  # noqa: BLE001 - one employer must not stop the rest
                log.warning("%s: %s failed: %s", self.name, board, exc)
                self.failures.append(self.boards[board])
                continue
            done += 1
            yield from self._convert(board, data.get("jobPostings") or [])
        log.info("%s: read %d of %d employers", self.name, done, len(self.boards))
        if not done and not self.failures:
            raise RuntimeError("rate limited before the first employer")
        # Reading the texts comes later in the run and gets its own, shorter time.
        self._stop_at = 0.0

    def _convert(self, board: str, rows: list[dict]) -> Iterator[Opportunity]:
        host, site = board.split("/")
        for row in rows:
            path, title = row.get("externalPath"), row.get("title")
            if not path or not title:
                continue
            location = self._location(row.get("locationsText") or "", path)
            yield Opportunity(
                source=self.name,
                kind=guess_kind(title),
                title=title,
                org=self.boards[board],
                url=f"https://{host}.myworkdayjobs.com/{site}{path}",
                location_raw=location,
                remote=guess_remote(location),
            )

    @staticmethod
    def _location(text: str, path: str) -> str:
        """The place, taken from the link when the listing only says "3 Locations"."""
        if text and not re.fullmatch(r"\d+ Locations?", text):
            return text
        parts = path.split("/")
        return parts[2].replace("-", " ") if len(parts) > 3 else ""

    def read(self, opp: Opportunity) -> str:
        with self._lock:
            if not self._stop_at:
                self._stop_at = time.monotonic() + self.minutes * 60 / 2
        host, site, path = re.match(
            r"https://([^/]+)\.myworkdayjobs\.com/([^/]+)(/.*)", str(opp.url)
        ).groups()
        info = self._ask("GET", f"{self._api(f'{host}/{site}')}{path}")["jobPostingInfo"]
        return clean(info.get("jobDescription") or "")


@register("workable")
class Workable(MultiSource):
    API = "https://apply.workable.com/api/v1/widget/accounts/{board}?details=true"
    workers = 2  # one host serves every company, and it counts requests

    def __init__(self, boards: list[str], name: str = "workable"):
        self.name = name
        self.boards = boards

    def targets(self) -> Iterable[str]:
        return self.boards

    def fetch_one(self, board: str) -> Iterator[Opportunity]:
        data = self._get_json(self.API.format(board=board))
        for job in data["jobs"]:
            places = job.get("locations") or []
            codes = {(p.get("countryCode") or "").upper() for p in places} - {""}
            location = ", ".join(x for x in (job.get("city"), job.get("country")) if x)
            yield Opportunity(
                source=self.name,
                kind=guess_kind(job["title"]),
                title=job["title"],
                org=data.get("name") or board,
                url=job["url"],
                location_raw=location,
                countries=sorted(codes),
                remote=Remote.REMOTE if job.get("telecommuting") else guess_remote(location),
                description=clean(job.get("description") or ""),
                posted_at=_parse_dt(job.get("published_on")),
            )


@register("recruitee")
class Recruitee(MultiSource):
    def __init__(self, boards: list[str], name: str = "recruitee"):
        self.name = name
        self.boards = boards

    def targets(self) -> Iterable[str]:
        return self.boards

    def fetch_one(self, board: str) -> Iterator[Opportunity]:
        for job in self._get_json(f"https://{board}.recruitee.com/api/offers/")["offers"]:
            country = (job.get("country_code") or "").upper()
            location = job.get("location") or job.get("city") or ""
            yield Opportunity(
                source=self.name,
                kind=guess_kind(job["title"]),
                title=job["title"],
                org=job.get("company_name") or board,
                url=job["careers_url"],
                location_raw=location,
                countries=[country] if country else [],
                remote=Remote.REMOTE if job.get("remote") else guess_remote(location),
                description=clean(f"{job.get('description')} {job.get('requirements') or ''}"),
            )


@register("personio")
class Personio(MultiSource):
    """`boards` maps the subdomain to the employer's name."""

    def __init__(self, boards: dict[str, str], name: str = "personio"):
        self.name = name
        self.boards = boards

    def targets(self) -> Iterable[str]:
        return self.boards

    def fetch_one(self, board: str) -> Iterator[Opportunity]:
        base = f"https://{board}.jobs.personio.de"
        with self._client() as client:
            response = client.get(f"{base}/xml?language=en")
            response.raise_for_status()
        for job in ElementTree.fromstring(response.content).iter("position"):
            title = (job.findtext("name") or "").strip()
            if not title:
                continue
            text = " ".join(v.text or "" for v in job.iter("value"))
            location = job.findtext("office") or ""
            yield Opportunity(
                source=self.name,
                kind=guess_kind(title),
                title=title,
                org=self.boards[board],
                url=f"{base}/job/{job.findtext('id')}",
                location_raw=location,
                remote=guess_remote(location),
                description=clean(text),
            )


@register("teamtailor")
class Teamtailor(MultiSource):
    """`boards` maps the subdomain to the employer's name."""

    def __init__(self, boards: dict[str, str], name: str = "teamtailor"):
        self.name = name
        self.boards = boards

    def targets(self) -> Iterable[str]:
        return self.boards

    def fetch_one(self, board: str) -> Iterator[Opportunity]:
        with self._client() as client:
            response = client.get(f"https://{board}.teamtailor.com/jobs.rss")
            response.raise_for_status()
        for entry in feedparser.parse(response.content).entries:
            location = ", ".join(
                v for k in ("tt_city", "tt_country") if (v := entry.get(k))
            )
            yield Opportunity(
                source=self.name,
                kind=guess_kind(entry.title),
                title=entry.title,
                org=self.boards[board],
                url=entry.link,
                location_raw=location,
                remote=Remote.REMOTE if entry.get("remotestatus") == "fully"
                else guess_remote(location),
                description=clean(entry.get("summary", "")),
            )


#: Amazon spells countries with three letters; everything else here uses two.
_ISO3 = {
    "GBR": "GB", "IRL": "IE", "DEU": "DE", "NLD": "NL", "SWE": "SE", "DNK": "DK", "FIN": "FI",
    "CHE": "CH", "AUT": "AT", "BEL": "BE", "LUX": "LU", "FRA": "FR", "ESP": "ES", "PRT": "PT",
    "ITA": "IT", "POL": "PL", "CZE": "CZ", "ROU": "RO", "EST": "EE", "GRC": "GR", "HUN": "HU",
    "TUR": "TR", "ARE": "AE", "SAU": "SA", "AUS": "AU", "NZL": "NZ", "SGP": "SG", "JPN": "JP",
    "KOR": "KR", "CAN": "CA", "JOR": "JO", "NOR": "NO",
}


@register("amazon")
class Amazon(MultiSource):
    API = "https://www.amazon.jobs/en/search.json"

    def __init__(self, queries: list[str], name: str = "amazon"):
        self.name = name
        self.queries = queries

    def targets(self) -> Iterable[str]:
        return self.queries

    def fetch_one(self, query: str) -> Iterator[Opportunity]:
        data = self._get_json(self.API, params={
            "base_query": query, "result_limit": 100, "sort": "recent",
            "normalized_country_code[]": list(_ISO3),
        })
        for job in data["jobs"]:
            code = _ISO3.get(job.get("country_code") or "")
            text = " ".join(
                job.get(k) or ""
                for k in ("description", "basic_qualifications", "preferred_qualifications")
            )
            yield Opportunity(
                source=self.name,
                kind=guess_kind(job["title"]),
                title=job["title"],
                org="Amazon",
                url="https://www.amazon.jobs" + job["job_path"],
                location_raw=job.get("normalized_location") or job.get("location") or "",
                countries=[code] if code else [],
                remote=Remote.ONSITE,
                description=clean(text),
            )


_JSON_LD = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.DOTALL | re.I
)


@register("simplify")
class Simplify(Source):
    """Simplify's community lists of graduate jobs and internships.

    Updated all day and early-career by definition, but mostly American. Only
    places outside the US are kept: a US graduate role needs a visa lottery.
    """

    def __init__(self, url: str, name: str = "simplify"):
        self.name = name
        self.url = url

    def fetch(self) -> Iterator[Opportunity]:
        # Here, not at the top: the pipeline package imports the sources package.
        from carodi.pipeline.geo import detect_countries

        for job in self._get_json(self.url):
            if not (job.get("active") and job.get("is_visible", True)):
                continue
            places = [p for p in job.get("locations") or []
                      if set(detect_countries(p)) - {"US"}]
            if not places:
                continue
            location = "; ".join(places)
            title = job["title"].strip()
            opp = Opportunity(
                source=self.name,
                kind=guess_kind(title),
                title=title,
                org=job["company_name"].strip(),
                url=job["url"],
                location_raw=location,
                remote=guess_remote(location),
                posted_at=datetime.fromtimestamp(job["date_posted"]),
            )
            # The list is the evidence of level; titles often do not repeat it.
            opp.enrichment["early_career"] = True
            yield opp

    def read(self, opp: Opportunity) -> str:
        """Most hiring systems embed the posting as schema.org data for Google."""
        with self._client() as client:
            response = client.get(str(opp.url))
            response.raise_for_status()
        for block in _JSON_LD.findall(response.text):
            try:
                data = json.loads(block, strict=False)
            except ValueError:
                continue
            for item in data if isinstance(data, list) else [data]:
                if isinstance(item, dict) and item.get("@type") == "JobPosting":
                    return clean(strip_html(item.get("description") or ""))
        return ""
