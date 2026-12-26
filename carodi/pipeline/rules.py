"""Deterministic eligibility filter and score.

Two distinct jobs, kept separate on purpose:

  reject()  hard eligibility. Can you legally take this? No score can rescue a
            role that requires work authorization you do not have.
  score()   soft ranking among the survivors.

Keeping them apart is what makes an LLM stage safe to add later: it should only
ever reorder what has already passed reject(), never overrule it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from carodi.models import Kind, Opportunity, Remote
from carodi.pipeline import language
from carodi.pipeline.matching import find_phrase, matches, normalize_text


#: Titles that state the level outright, whatever a model made of the body.
_EARLY_CAREER = re.compile(
    r"\b(junior|jr|graduate|grad|trainee|traineeship|entry[- ]level|early careers?|yeni mezun|staj|stajyer|intern"
    r"|interns|internship"
    r"|stagiaire|débutant)\b",
    re.IGNORECASE,
)


@dataclass
class Verdict:
    passed: bool
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    rejected_by: str | None = None
    held: str | None = None


def country_codes(values: list, field: str) -> set[str]:
    """Validate a list of ISO country codes from YAML.

    YAML 1.1 parses bare `NO` (Norway) as boolean false, and `ON`/`OFF` are
    booleans too. That produces a baffling failure three layers down, so catch
    it here and say exactly what to fix.
    """
    codes: set[str] = set()
    for value in values or []:
        if isinstance(value, bool):
            raise ValueError(
                f"{field}: got boolean {value!r} instead of a country code. "
                "YAML reads bare NO/ON/OFF as booleans — quote them, e.g. \"NO\"."
            )
        codes.add(str(value).upper())
    return codes


#: "Bachelor's, Master's and PhD Scholarships" are for you as well.
_GRADUATE_LEVEL = re.compile(r"\b(?:master|msc|phd|doctoral|postgraduate)")

#: Fewer days than this is not enough to write an application.
_MIN_DAYS_LEFT = 3

_FUNDED = re.compile(
    r"funded|stipend|scholarship|bursary|\bpaid\b|prize|tuition|\bgrants?\b|\bwin\b|allowance"
    r"|travel (?:costs|support)|[$€£]\s?\d", re.IGNORECASE
)


def country_weights(mapping: dict | None, field: str) -> dict[str, float]:
    """Validate a country -> weight map from YAML.

    Same YAML 1.1 trap as country_codes, but on the key side, where it is
    easier to miss: a bare `NO: 4` key becomes the boolean False, so Norway
    silently drops to the default weight with nothing to show for it.
    """
    weights: dict[str, float] = {}
    for key, value in (mapping or {}).items():
        if isinstance(key, bool):
            raise ValueError(
                f"{field}: got boolean {key!r} as a country key. "
                'YAML reads bare NO/ON/OFF as booleans — quote them, e.g. "NO": 4.'
            )
        weights[str(key).upper()] = float(value)
    return weights


class Rules:
    def __init__(self, profile: dict):
        self.profile = profile
        self.targets = country_codes(profile.get("target_countries", []), "target_countries")

        #: Kinds switched off in /settings.
        self.kinds_off = set(profile.get("kinds_off") or [])

        remote_cfg = profile.get("remote", {})
        self.accept_remote = remote_cfg.get("accept", True)
        self.accept_anywhere = remote_cfg.get("accept_anywhere", True)
        self.accept_eu_wide = remote_cfg.get("accept_eu_wide", True)

        hard = profile.get("hard_filters", {})
        self.require_sponsor_onsite = hard.get("require_sponsor_if_onsite", True)
        self.sponsor_required_countries = country_codes(
            hard.get("sponsor_required_countries", ["GB", "NL"]),
            "hard_filters.sponsor_required_countries",
        )
        self.languages = {
            str(c).casefold() for c in (profile.get("identity", {}).get("languages") or [])
        }
        self.exclude_phrases_us = hard.get("exclude_phrases_us", [])
        self.exclude_phrases = hard.get("exclude_phrases", [])
        self.exclude_titles = hard.get("exclude_titles", [])
        self.max_age_days = hard.get("max_age_days", 45)

        calls = profile.get("open_calls", {})
        self.call_not_openings = calls.get("not_openings", [])
        self.call_other_level = calls.get("other_level", [])
        self.call_other_nationality = calls.get("other_nationality", [])
        self.call_fields = calls.get("fields", [])
        self.call_threshold = float(calls.get("threshold", 5))

        kw = profile.get("keywords", {})
        self.must_any = kw.get("must_any", [])
        self.phd_fields = kw.get("phd_fields", [])
        # "title" checks the job title only; "all" also reads the description.
        # Titles are far more honest -- descriptions list every technology the
        # company has ever touched, so "all" lets non-engineering roles through.
        self.must_any_scope = kw.get("must_any_scope", "title")
        self.boost = {normalize_text(k): float(v) for k, v in (kw.get("boost") or {}).items()}
        self.penalize = {normalize_text(k): float(v) for k, v in (kw.get("penalize") or {}).items()}

        scoring = profile.get("scoring", {})
        self.threshold = float(scoring.get("threshold", 4))
        self.phd_bonus = float(scoring.get("phd_bonus", 0))
        self.sponsor_bonus = float(scoring.get("sponsor_bonus", 5))

        # Being a target country is not one thing. A role in a country with a
        # public sponsor register, where eligibility is checkable, is worth more
        # than one behind a visa lottery -- but both belong in scope. Per-country
        # weights say "show me, rank low" instead of forcing include-or-exclude.
        self.country_bonus_default = float(scoring.get("target_country_bonus", 3))
        self.country_bonus = country_weights(scoring.get("country_bonus"), "scoring.country_bonus")
        # A remote role restricted to countries you barely value is nearly as
        # useless as one restricted somewhere you don't want at all, so the
        # penalty keys off the weight rather than off bare target membership.
        self.remote_restriction_floor = float(scoring.get("remote_restriction_floor", 2))

        # UTC offsets you can actually work. Some boards state a remote
        # role's permitted timezone band numerically, which is the only
        # unambiguous way to tell "remote" from "remote, US hours".
        self.utc_offsets = {
            int(o) for o in (profile.get("identity", {}).get("utc_offsets") or [])
        }
        self.timezone_excluded = float(scoring.get("timezone_excluded", -8))

        # Weights for facts read out of the posting by the LLM stage. All are
        # score adjustments, never rejections -- see carodi/enrich_llm.py for
        # why a wrong "sponsorship denied" must demote rather than drop.
        llm = scoring.get("llm", {})
        self.llm_sponsorship_offered = float(llm.get("sponsorship_offered", 8))
        self.llm_sponsorship_denied = float(llm.get("sponsorship_denied", -12))
        self.llm_entry_level = float(llm.get("entry_level", 4))
        self.llm_per_excess_year = float(llm.get("per_excess_year", -1.5))
        self.llm_years_allowed = int(llm.get("years_allowed", 2))
        self.llm_remote_excluded = float(llm.get("remote_excluded", -8))
        self.llm_local_status = float(llm.get("requires_local_status", -14))

    # -- hard eligibility -----------------------------------------------------

    def reject(self, opp: Opportunity) -> str | None:
        """Return a rejection reason, or None if the opportunity is eligible."""
        if str(opp.kind) in self.kinds_off:
            return f"{opp.kind} switched off in settings"

        # Curated calendar entries skip every rule below. You put them in the
        # file by hand, so keyword and geography filters can only get in the
        # way -- a scholarship's "location" is where you would study, not
        # where you must already be, and its title says "Erasmus Mundus",
        # not "backend engineer".
        #
        # Keyed on curated, not on kind: a scraped "Research Fellow, Nursing"
        # is a fellowship too, and a hand-written internship reminder is not.
        if opp.curated:
            return None

        hay = opp.haystack()
        title = normalize_text(opp.title)

        if hit := find_phrase(title, self.exclude_titles):
            return f"excluded title ({hit})"
        if hit := find_phrase(hay, self.exclude_phrases):
            return f"excluded phrase ({hit})"

        # Export-control boilerplate names citizens and permanent residents in
        # the London and Berlin postings of every US company, so these phrases
        # only disqualify a role that is in the US.
        if opp.countries == ["US"] and not opp.is_open_call and (hit := find_phrase(hay, self.exclude_phrases_us)):
            return f"excluded phrase ({hit})"

        if opp.is_open_call:
            # A programme abroad pays for you to come, so country does not decide.
            if opp.deadline and opp.deadline < date.today():
                return "deadline passed"
            if hit := find_phrase(title, self.call_not_openings):
                return f"an article, not an opening ({hit})"
            return None

        if opp.kind is Kind.PHD and self.phd_fields:
            # Substring, not whole word: Swedish and German compound freely.
            if not any(f in title for f in map(normalize_text, self.phd_fields)):
                return "PhD outside your field"
            return self._reject_on_geography(opp)

        scope = opp.title_haystack() if self.must_any_scope == "title" else hay
        if self.must_any and not find_phrase(scope, self.must_any):
            return "no required keyword"

        if self.max_age_days and opp.posted_at:
            if opp.posted_at < datetime.now() - timedelta(days=self.max_age_days):
                return f"older than {self.max_age_days}d"

        return self._reject_on_geography(opp)

    def _reject_on_geography(self, opp: Opportunity) -> str | None:
        in_target = bool(self.targets & set(opp.countries))
        anywhere = bool(opp.enrichment.get("region_anywhere"))
        eu_wide = bool(opp.enrichment.get("region_eu_wide"))

        if opp.remote is Remote.REMOTE:
            if not self.accept_remote:
                return "remote not accepted"
            if anywhere and self.accept_anywhere:
                return None
            if eu_wide and self.accept_eu_wide:
                return None
            if in_target:
                return None
            return f"remote but restricted to {', '.join(opp.countries) or 'unknown region'}"

        # Onsite or hybrid: must be somewhere you want to go...
        if not in_target:
            where = ", ".join(opp.countries) or "unknown location"
            return f"onsite in {where}, not a target country"

        # ...and, where the country publishes a register, at an employer that
        # is actually licensed to sponsor you.
        if self.require_sponsor_onsite:
            gated = self.sponsor_required_countries & set(opp.countries)
            if gated:
                sponsors = set(opp.enrichment.get("sponsor_countries") or [])
                if not (gated & sponsors):
                    return f"{'/'.join(sorted(gated))} employer not on sponsor register"
        return None

    # -- soft ranking ---------------------------------------------------------

    def country_weight(self, codes) -> tuple[float, str | None]:
        """Best per-country weight among `codes`, and which country earned it.

        Returns (0.0, None) when none of the codes are in scope at all -- which
        is different from (0.0, "US"), meaning in scope but deliberately valued
        at nothing.
        """
        best: float | None = None
        where: str | None = None
        for code in sorted(set(codes) & self.targets):
            weight = self.country_bonus.get(code, self.country_bonus_default)
            if best is None or weight > best:
                best, where = weight, code
        return (best or 0.0), where


    def _score_open_call(self, opp: Opportunity) -> tuple[float, list[str]]:
        parts: list[tuple[float, str]] = []
        title = normalize_text(opp.title)
        if opp.kind is Kind.HACKATHON:
            parts.append((5, "hackathon"))
            if int(opp.enrichment.get("prize_amount") or 0) >= 10_000:
                parts.append((2, "large prize"))
        elif hit := find_phrase(title, self.call_fields):
            parts.append((6, f"your field ({hit})"))
        elif hit := find_phrase(opp.description.casefold()[:3000], self.call_fields):
            parts.append((2, f"mentions your field ({hit})"))
        if "fully funded" in opp.haystack():
            parts.append((3, "fully funded"))
            opp.enrichment["fully_funded"] = True  # the card has no description to look in
        if opp.kind is Kind.SCHOLARSHIP or opp.kind is Kind.PHD:
            parts.append((2, str(opp.kind)))
        if self.targets & set(opp.countries):
            parts.append((2, "target country"))
        if opp.deadline:
            parts.append((2, "has deadline"))
        return sum(p for p, _ in parts), [f"+{p:g} {why}" for p, why in parts]

    def score(self, opp: Opportunity) -> tuple[float, list[str]]:
        if opp.is_open_call:
            return self._score_open_call(opp)
        hay = opp.haystack()
        score = 0.0
        reasons: list[str] = []

        for term, weight in self.boost.items():
            if matches(hay, term):
                score += weight
                reasons.append(f"+{weight:g} {term}")

        for term, weight in self.penalize.items():
            if matches(hay, term):
                score += weight
                reasons.append(f"{weight:+g} {term}")

        # Only registers for a country this job is actually in. Being on the UK
        # register is worth nothing to a role in Toronto.
        if sponsors := (opp.enrichment.get("sponsor_relevant") or []):
            score += self.sponsor_bonus
            reasons.append(f"+{self.sponsor_bonus:g} sponsor register: {', '.join(sponsors)}")

        weight, where = self.country_weight(opp.countries)
        if where is not None:
            score += weight
            # Surfaced even at zero: it explains why an in-scope role still
            # scores nothing for its location, rather than looking like a bug.
            note = f"+{weight:g} {where}" if weight else f"+0 {where} (in scope, unweighted)"
            reasons.append(note)

        if opp.kind is Kind.PHD and self.phd_bonus:
            score += self.phd_bonus
            reasons.append(f"+{self.phd_bonus:g} PhD position")

        if opp.kind is Kind.INTERNSHIP and not matches(hay, "internship"):
            score += 1
            reasons.append("+1 internship role")

        if opp.deadline:
            score += 2
            reasons.append("+2 has deadline")

        delta, notes = self._score_timezone(opp)
        score += delta
        reasons.extend(notes)

        delta, notes = self._score_llm_facts(opp)
        score += delta
        reasons.extend(notes)

        return score, reasons

    def _score_timezone(self, opp: Opportunity) -> tuple[float, list[str]]:
        """Penalise a remote role whose permitted hours you cannot work.

        A numeric offset band is worth more than any "remote" label: a role open
        only to UTC-8..-5 is US-hours work whatever the posting calls it.
        """
        offsets = opp.enrichment.get("timezone_offsets")
        if not (isinstance(offsets, list) and offsets and self.utc_offsets):
            return 0.0, []
        if self.utc_offsets & {int(o) for o in offsets}:
            return 0.0, []
        band = f"UTC{min(offsets):+d}..{max(offsets):+d}"
        return self.timezone_excluded, [f"{self.timezone_excluded:+g} timezone {band}"]

    def _score_llm_facts(self, opp: Opportunity) -> tuple[float, list[str]]:
        """Apply facts read out of the posting text, if the LLM stage ran.

        Every branch adjusts the score. None of them reject: an extraction error
        must cost you a digest slot, never an opportunity.
        """
        facts = opp.enrichment.get("llm")
        if not isinstance(facts, dict):
            return 0.0, []

        score = 0.0
        reasons: list[str] = []

        match facts.get("sponsorship"):
            case "offered":
                score += self.llm_sponsorship_offered
                reasons.append(f"+{self.llm_sponsorship_offered:g} posting offers sponsorship")
            case "denied":
                score += self.llm_sponsorship_denied
                reasons.append(f"{self.llm_sponsorship_denied:+g} posting denies sponsorship")

        # The single most common way a role is impossible rather than merely
        # unlikely: a German Werkstudent contract, a US internship needing F-1
        # CPT, "must already have the right to work here". Weighted below the
        # threshold on its own, but still a demotion rather than a rejection --
        # a wrong read here would silently delete a real opportunity.
        if facts.get("requires_local_status"):
            score += self.llm_local_status
            reasons.append(f"{self.llm_local_status:+g} requires local status you lack")

        if facts.get("is_entry_level"):
            score += self.llm_entry_level
            reasons.append(f"+{self.llm_entry_level:g} entry level")

        years = facts.get("min_years_experience")
        if isinstance(years, int) and years > self.llm_years_allowed:
            excess = years - self.llm_years_allowed
            penalty = self.llm_per_excess_year * excess
            score += penalty
            reasons.append(f"{penalty:+g} needs {years}y experience")

        # A "remote" role restricted to countries you cannot work from is the
        # single most common way a promising listing turns out to be useless.
        restricted = facts.get("remote_restricted_to")
        if isinstance(restricted, list) and restricted:
            allowed = {c.upper() for c in restricted}
            weight, _ = self.country_weight(allowed)
            if weight < self.remote_restriction_floor:
                score += self.llm_remote_excluded
                reasons.append(
                    f"{self.llm_remote_excluded:+g} remote limited to {', '.join(sorted(allowed))}"
                )

        return score, reasons

    # -- worth your time? ------------------------------------------------------

    def hold(self, opp: Opportunity, expect_facts: bool = False) -> str | None:
        """Why an eligible role should be held back from the digest, or None.

        reject() asks whether you may take the job; this asks whether applying
        would be a wasted evening. Holding is not rejecting: the role is stored
        with its reason and can be browsed, so a misread costs you a glance at
        /held rather than an opportunity.
        """
        facts = opp.enrichment.get("llm")
        facts = facts if isinstance(facts, dict) else {}

        if opp.is_open_call:
            return self._hold_open_call(opp)
        if place := opp.enrichment.get("unknown_place"):
            return f"unclear where it is ({place})"

        text = f"{opp.title}. {opp.description}"
        if needs := language.missing(text, facts.get("required_languages"), self.languages):
            return f"needs {', '.join(needs)}"
        if facts.get("sponsorship") == "denied":
            return "no visa sponsorship"
        if facts.get("requires_local_status"):
            return "needs work rights you lack"

        years = facts.get("min_years_experience")
        if isinstance(years, int) and years > self.llm_years_allowed:
            return f"asks for {years}+ years"

        # The title settles the level for these, so a missing or doubtful
        # reading of the body does not count against them.
        if opp.enrichment.get("early_career"):
            return None
        if opp.kind in (Kind.INTERNSHIP, Kind.PHD) or _EARLY_CAREER.search(opp.title):
            return None
        if facts:
            return None if facts.get("is_entry_level") else "not entry level"
        return "not read yet" if expect_facts else None

    def _hold_open_call(self, opp: Opportunity) -> str | None:
        if opp.deadline and (opp.deadline - date.today()).days < _MIN_DAYS_LEFT:
            return "closes too soon"
        title = normalize_text(opp.title)
        if hit := find_phrase(title, self.call_other_nationality):
            return f"looks limited to others ({hit})"
        hit = find_phrase(title, self.call_other_level)
        if hit and not _GRADUATE_LEVEL.search(title):
            return f"not your level ({hit})"
        if opp.kind is Kind.HACKATHON:
            if opp.remote is not Remote.REMOTE and not self.targets & set(opp.countries):
                return "in person, not in a target country"
            return None if opp.enrichment.get("prize") else "no cash prize"
        if not _FUNDED.search(f"{opp.title} {opp.description}"):
            return "doesn't say it is funded"
        return None

    def evaluate(self, opp: Opportunity, enrich: Callable | None = None) -> Verdict:
        if reason := self.reject(opp):
            return Verdict(passed=False, rejected_by=reason)

        # Hard eligibility is settled above; only now is it worth paying to read
        # the posting. Placing the hook here is what enforces the invariant that
        # the LLM can enrich the survivors but never revisit a rejection.
        # Open calls are judged without it: its questions are about jobs.
        if enrich is not None and not opp.is_open_call:
            enrich(opp)

        score, reasons = self.score(opp)

        # Curated entries are exempt from the score threshold as well: you
        # already decided they matter by putting them in the calendar.
        if opp.curated:
            return Verdict(passed=True, score=score, reasons=reasons)

        threshold = self.call_threshold if opp.is_open_call else self.threshold
        if score < threshold:
            return Verdict(
                passed=False, score=score, reasons=reasons,
                rejected_by=f"score {score:g} below threshold {threshold:g}",
            )
        held = self.hold(opp, expect_facts=enrich is not None)
        return Verdict(passed=True, score=score, reasons=reasons, held=held)
