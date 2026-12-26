"""Collapse the same opportunity arriving from several sources.

Two passes, run at different points of the funnel:
  1. merge_exact    same normalized org + title + location. Safe on raw input.
  2. merge_variants near-identical titles at one employer, which catches
     "Senior Backend Engineer" vs "Senior Backend Engineer (Remote)"

The second pass must only see roles that already cleared hard eligibility.
Before that rule existed, "Software Engineer I" in London was folded into
"Senior Software Engineer" in San Francisco, which was then rejected -- taking
the eligible role with it. For the same reason it refuses to merge across
places or seniority levels: a duplicate line in the digest costs a second, a
wrongly merged role is one you never hear about.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

from rapidfuzz import fuzz

from carodi.models import Opportunity, slug
from carodi.pipeline.geo import uninformative_location

#: Title words that make two postings different jobs however alike the rest is.
#: Years are included: the 2026 and 2027 intakes are separate applications.
_LEVEL_ALIASES = {
    "sr": "senior", "jr": "junior", "grad": "graduate", "internship": "intern",
    "interns": "intern", "1": "i", "2": "ii", "3": "iii", "4": "iv", "5": "v",
}
_LEVELS = frozenset(
    {
        "senior", "junior", "graduate", "intern", "staff", "principal", "lead", "head",
        "director", "manager", "trainee", "entry", "mid", "i", "ii", "iii", "iv", "v",
    }
)
_YEAR = re.compile(r"20\d\d")

#: Placeholders the sources use when the employer is not named.
_ANONYMOUS = frozenset({"", "unknown", "undisclosed employer"})

#: Title words that say nothing about which job it is.
_TITLE_NOISE = frozenset({"remote", "hybrid", "onsite", "m", "w", "f", "d", "x"})


def dedupe(items: Iterable[Opportunity], title_threshold: int = 90) -> list[Opportunity]:
    """Both passes back to back, for input that needs no filtering in between."""
    return merge_variants(merge_exact(items), title_threshold)


def merge_exact(items: Iterable[Opportunity]) -> list[Opportunity]:
    by_fingerprint: dict[str, Opportunity] = {}
    for opp in items:
        existing = by_fingerprint.get(opp.fingerprint)
        if existing is None:
            by_fingerprint[opp.fingerprint] = opp
        else:
            _merge(existing, opp)
    return list(by_fingerprint.values())


def merge_variants(items: Iterable[Opportunity], title_threshold: int = 90) -> list[Opportunity]:
    """Fold title variants together. Earlier items win, so pass the best first."""
    by_org: dict[str, list[Opportunity]] = defaultdict(list)
    kept: list[Opportunity] = []
    for opp in items:
        survivors = by_org[opp.org_key]
        match = next((s for s in survivors if _same_role(s, opp, title_threshold)), None)
        if match is None:
            survivors.append(opp)
            kept.append(opp)
        else:
            _merge(match, opp)
    return kept


def _same_role(a: Opportunity, b: Opportunity, threshold: int) -> bool:
    if a.curated or b.curated:
        return False  # each calendar entry is there because you put it there
    if a.org_key in _ANONYMOUS:
        return False  # two employers that both withheld their name
    if _levels(a.title) != _levels(b.title) or not _same_place(a, b):
        return False
    # token_sort, not token_set: token_set scores any subset at 100, so
    # "Software Engineer" would match "Software Engineer, Payments".
    return fuzz.token_sort_ratio(_title_core(a), _title_core(b)) >= threshold


_CALL_FILLER = frozenset(
    "the a an in at of for and to by with on fully funded paid program programme programs "
    "scholarship scholarships fellowship fellowships internship internships summer apply "
    "applications open now international students".split()
)


def _call_core(title: str) -> set[str]:
    """The words that name a call: "NUS IRIS Internship 2027 in Singapore" -> nus iris."""
    head = re.split(r"\s[|–—-]\s|\s*[|(:]", title, maxsplit=1)[0]
    head = re.split(r"\s+in\s+(?:the\s+)?(?=[A-Z])", head, maxsplit=1)[0]
    return {w for w in slug(head).split() if w not in _CALL_FILLER and not _YEAR.fullmatch(w)}


def same_call(a: str, b: str) -> bool:
    """Whether two blog headlines announce the same thing."""
    x, y = _call_core(a), _call_core(b)
    years = [{w for w in slug(t).split() if _YEAR.fullmatch(w)} for t in (a, b)]
    if all(years) and not years[0] & years[1]:
        return False
    small, large = sorted((x, y), key=len)
    if len(small) < 2:
        return bool(small) and x == y
    return small <= large and len(large) - len(small) <= 2


def _levels(title: str) -> set[str]:
    words = {_LEVEL_ALIASES.get(w, w) for w in slug(title).split()}
    return {w for w in words if w in _LEVELS or _YEAR.fullmatch(w)}


def _title_core(opp: Opportunity) -> str:
    """The title without work-arrangement words or a repeat of the location."""
    noise = _TITLE_NOISE | set(slug(opp.location_raw).split())
    words = [_LEVEL_ALIASES.get(w, w) for w in slug(opp.title).split()]
    return " ".join(w for w in words if w not in noise) or " ".join(words)


def _same_place(a: Opportunity, b: Opportunity) -> bool:
    """True for "London" and "London, United Kingdom", not London and Leeds."""
    if set(a.countries) != set(b.countries):
        return False
    if uninformative_location(a.location_raw) or uninformative_location(b.location_raw):
        return True
    x, y = set(slug(a.location_raw).split()), set(slug(b.location_raw).split())
    # EURES gives only the country code, so "SE" has to match "Örebro, Sweden".
    codes = {c.casefold() for c in a.countries}
    return x <= y or y <= x or x <= codes or y <= codes


def _merge(keep: Opportunity, drop: Opportunity) -> None:
    """Fold a duplicate into the record being kept, preferring richer data."""
    if len(drop.description) > len(keep.description):
        keep.description = drop.description
    if keep.posted_at is None:
        keep.posted_at = drop.posted_at
    if keep.deadline is None:
        keep.deadline = drop.deadline
    if keep.salary_min is None and drop.salary_min is not None:
        keep.salary_min, keep.salary_max = drop.salary_min, drop.salary_max
        keep.salary_currency = drop.salary_currency
    if not keep.location_raw:
        keep.location_raw = drop.location_raw

    keep.curated = keep.curated or drop.curated
    keep.tags = sorted(set(keep.tags) | set(drop.tags))

    also = keep.enrichment.setdefault("also_seen_in", [])
    if isinstance(also, list) and drop.source not in also and drop.source != keep.source:
        also.append(drop.source)
