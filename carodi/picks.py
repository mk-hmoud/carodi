"""Choose the few matches worth your morning."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from carodi.models import Opportunity

#: One employer filling the whole digest is a worse morning than a spread.
MAX_PER_ORG = 2


def select_picks(
    items: Iterable[Opportunity], limit: int, extras: int = 0
) -> list[Opportunity]:
    """The best `limit` jobs, internships and PhDs, then the best `extras` others.

    Counted apart so that neither can crowd the other out: a hackathon is not a
    substitute for a job, nor worth losing one for.
    """
    items = list(items)
    return (
        _best([o for o in items if not o.is_open_call], limit)
        + _best([o for o in items if o.is_open_call], extras)
    )


def _best(items: list[Opportunity], limit: int) -> list[Opportunity]:
    """The best `limit` items, with each kind you are after represented.

    The top job, top internship and top PhD each get a place first, because
    their scores are not comparable: a PhD matches few job keywords and would
    otherwise never appear. The rest is filled by score.
    """
    ranked = sorted(items, key=lambda o: o.score, reverse=True)
    chosen: list[Opportunity] = []
    per_org: Counter = Counter()

    def take(opp: Opportunity) -> None:
        if len(chosen) < limit and per_org[opp.org_key] < MAX_PER_ORG:
            chosen.append(opp)
            per_org[opp.org_key] += 1

    leaders: dict[str, Opportunity] = {}
    for opp in ranked:
        leaders.setdefault(str(opp.kind), opp)
    for opp in leaders.values():
        take(opp)
    for opp in ranked:
        if opp not in chosen:
            take(opp)
    return sorted(chosen, key=lambda o: o.score, reverse=True)
