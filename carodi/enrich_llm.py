"""Read job descriptions with an LLM and extract structured facts.

This is the one part of carodi that is not deterministic, so its role is
deliberately narrow: it **extracts facts, it does not make decisions**. It runs
after `Rules.reject()` has already settled hard eligibility and before
`Rules.score()` ranks the survivors. The rules stay in charge of what the facts
mean, which keeps eligibility auditable and testable.

Two consequences of that split are load-bearing:

* It cannot rescue a rejected role, so a hallucination can never smuggle an
  ineligible job into the digest.
* It cannot reject one either. Even `sponsorship: denied` only applies a score
  penalty. A false positive there would silently delete a real opportunity you
  would never learn existed -- and a lost job is a far worse error than a wasted
  evening. Demote, never drop.

Results are cached by fingerprint forever: a posting is read once, ever.

Provider is Google Gemini (`google-genai`) rather than the Anthropic SDK used
nowhere else in this project -- chosen for its free tier, which comfortably
covers this volume. See config/sources.yaml.
"""

from __future__ import annotations

import logging
import time
from enum import Enum

from pydantic import BaseModel, Field

from carodi.models import Opportunity
from carodi.store import Store

log = logging.getLogger(__name__)

#: Substrings that mark "you are out of quota" rather than a transient fault.
#: Matched on the exception text because the SDK raises one ClientError type
#: for every 4xx, so the status code alone does not distinguish them.
_QUOTA_MARKERS = ("RESOURCE_EXHAUSTED", "429", "quota")

#: Bump whenever the Extraction schema changes. Rows cached under an older
#: version are treated as misses: a row extracted before a field existed cannot
#: answer for it, and reading a missing key as False would look exactly like a
#: confident "no" rather than "never asked".
EXTRACTION_SCHEMA_VERSION = 3

#: Oldest schema still worth using when today's quota cannot cover a re-read.
#: Version 2 lacks only the language and summary fields, and both have fallbacks.
USABLE_SCHEMA_VERSION = 2


def _is_quota_error(exc: Exception) -> bool:
    text = str(exc)
    return any(marker in text for marker in _QUOTA_MARKERS)


class Sponsorship(str, Enum):
    """Modelled as three states, not a bool.

    "The posting never mentions sponsorship" is different from "the posting
    says no", and collapsing them loses the distinction that matters most.
    """

    OFFERED = "offered"
    DENIED = "denied"
    UNMENTIONED = "unmentioned"


class Extraction(BaseModel):
    """What the model reads out of a posting.

    Every field exists because a regex gets it wrong today.
    """

    sponsorship: Sponsorship = Field(
        description=(
            "offered: the posting explicitly says visa sponsorship or relocation "
            "support is available. denied: it explicitly says sponsorship is not "
            "available, or that applicants must already hold work authorization. "
            "unmentioned: the posting does not address it. Do not infer from the "
            "mere presence of the word 'visa'."
        )
    )
    min_years_experience: int | None = Field(
        default=None,
        description="Minimum years of professional experience required. Null if unstated.",
    )
    is_entry_level: bool = Field(
        description=(
            "True if a candidate finishing a master's with internship-level "
            "experience could plausibly be hired. Judge the requirements, not the "
            "job title."
        )
    )
    remote_restricted_to: list[str] = Field(
        default_factory=list,
        description=(
            "If the role is remote but restricted to particular countries, their "
            "ISO 3166-1 alpha-2 codes. Empty if not remote, or if remote with no "
            "stated geographic restriction."
        ),
    )
    requires_local_status: bool = Field(
        description=(
            "True if the applicant must ALREADY hold local work authorization, or "
            "already be enrolled at a university in the role's own country. "
            "Examples: a German Werkstudent contract (requires a German university "
            "place), a US internship requiring F-1 CPT/OPT, 'must have the right to "
            "work in the UK', 'open to students enrolled at a Berlin university'. "
            "This is about status the applicant must already possess. It is NOT the "
            "same as an employer declining to sponsor, which belongs in the "
            "sponsorship field."
        )
    )
    salary_min: int | None = Field(default=None, description="Annual minimum, if stated.")
    salary_currency: str | None = Field(default=None, description="ISO 4217, e.g. EUR.")
    required_languages: list[str] = Field(
        description=(
            "ISO 639-1 codes of the human languages the job requires, e.g. ['en', 'de']. "
            "Include the language the posting is written in unless it says the working "
            "language is different. Leave out languages described as a plus or optional."
        )
    )
    summary: str = Field(
        description=(
            "Max 25 words, in English: what this person would actually build or "
            "research, and with which main technologies. Concrete, no marketing "
            "language, no verdict on the candidate."
        )
    )


INSTRUCTIONS = """You extract structured facts from job postings.

Report only what the posting states. Do not infer, do not guess, and do not be
generous: when a posting is silent on something, say so rather than assuming the
favourable reading.

The reader is a computer engineering master's student graduating mid-2027, a
Jordanian national who requires visa sponsorship for any role outside their
home country. Sponsorship and seniority are therefore the fields that matter
most -- get those right before anything else.
"""


class LlmEnricher:
    """Extracts facts from postings, caching by fingerprint."""

    def __init__(
        self,
        api_key: str,
        model: str,
        store: Store,
        max_per_run: int = 40,
        requests_per_minute: int = 15,
        safety: float = 1.15,
        max_chars: int = 12_000,
        disable_thinking: bool = True,
        request_timeout: float = 45.0,
        max_minutes: float = 15.0,
    ):
        if not api_key:
            raise ValueError(
                "LLM enrichment is enabled but no API key is set "
                "(set CARODI_GEMINI_API_KEY, or disable llm in sources.yaml)"
            )
        from google import genai  # imported lazily so the dep stays optional
        from google.genai import types

        # The SDK waits forever by default. One hung call took over 15 minutes
        # and got the whole run killed by systemd before it could deliver.
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=int(request_timeout * 1000)),
        )
        self.max_seconds = max_minutes * 60
        self.model = model
        self.store = store
        # Pacing is derived from the provider's stated RPM, never hand-tuned.
        # Writing an interval by hand means guessing the limit, and a guess that
        # is too fast fails every call: the first live run paced 9/min against a
        # 5 RPM ceiling and burned a whole day's quota in about two minutes.
        # `safety` leaves headroom for clock skew and request jitter.
        self.max_per_run = max_per_run
        self.requests_per_minute = requests_per_minute
        self.min_interval = (60.0 / requests_per_minute) * safety
        self.max_chars = max_chars
        self.disable_thinking = disable_thinking

        self._reset_counters()

    def _reset_counters(self) -> None:
        """Run-scoped state, in one place so test doubles cannot drift from it."""
        self.extracted = 0
        self.cached = 0
        self.skipped = 0
        self.failed = 0
        # Set when the provider says we are out of quota. Once that happens
        # every further call is guaranteed to fail, so the stage stops for the
        # rest of the run rather than grinding through the remaining postings.
        self.halted: str | None = None
        self._last_call = 0.0
        self._started: float | None = None

    # -- request ---------------------------------------------------------------

    def _config(self):
        from google.genai import types

        kwargs = {
            "system_instruction": INSTRUCTIONS,
            "response_mime_type": "application/json",
            "response_schema": Extraction,
            "temperature": 0,  # extraction should be reproducible
        }
        if self.disable_thinking:
            # Reading a posting is not a reasoning task; thinking tokens here are
            # spend against a free-tier quota for no gain.
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        return types.GenerateContentConfig(**kwargs)

    def _prompt(self, opp: Opportunity) -> str:
        return (
            f"Title: {opp.title}\n"
            f"Company: {opp.org}\n"
            f"Location: {opp.location_raw or 'unstated'}\n\n"
            f"{opp.description[: self.max_chars]}"
        )

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call = time.monotonic()

    def extract(self, opp: Opportunity) -> Extraction | None:
        """Extract from one posting, or return None if it could not be read."""
        self._throttle()
        prompt = self._prompt(opp)
        try:
            response = self.client.models.generate_content(
                model=self.model, contents=prompt, config=self._config()
            )
        except Exception as exc:  # noqa: BLE001 - inspected and re-raised below
            # Not every model accepts a zero thinking budget: the `*-latest`
            # aliases reject it with a bare 400 INVALID_ARGUMENT. Rather than
            # let a model name and a boolean in config combine into something
            # unusable, drop the option once and carry on.
            if not (self.disable_thinking and "INVALID_ARGUMENT" in str(exc)):
                raise
            log.info("%s rejects thinking_budget=0; retrying with thinking on", self.model)
            self.disable_thinking = False
            response = self.client.models.generate_content(
                model=self.model, contents=prompt, config=self._config()
            )

        parsed = response.parsed
        if isinstance(parsed, Extraction):
            return parsed
        log.warning("model returned no parseable extraction for %s", opp.fingerprint)
        return None

    # -- pipeline hook ---------------------------------------------------------

    def enrich(self, opp: Opportunity) -> None:
        """Annotate an opportunity in place. Never raises.

        A failure here must degrade to "unenriched" rather than taking down the
        run -- the deterministic signals still work without it, exactly as a
        missing sponsor register degrades to "unknown".
        """
        if cached := self.store.cached_extraction(opp.fingerprint, EXTRACTION_SCHEMA_VERSION):
            opp.enrichment["llm"] = cached
            self.cached += 1
            return

        # Until the posting is re-read, an older extraction beats none.
        if stale := self.store.cached_extraction(opp.fingerprint, USABLE_SCHEMA_VERSION):
            opp.enrichment["llm"] = stale

        if self.halted:
            self.skipped += 1
            return

        if not opp.description or len(opp.description) < 200:
            self.skipped += 1
            return

        # Budget counts attempts, not successes. Counting only successes lets a
        # run that is failing every call make unbounded requests -- which is
        # exactly what happened the first time this ran: 15 extracted, 65 failed,
        # all 65 of them pointless calls against an already-exhausted quota.
        if self.extracted + self.failed >= self.max_per_run:
            self.skipped += 1
            return

        # A slow provider must cost some enrichment, not the digest.
        if self._started is None:
            self._started = time.monotonic()
        elif time.monotonic() - self._started > self.max_seconds:
            self.halted = "time limit reached"
            log.warning("LLM stage hit its time limit after %d extraction(s)", self.extracted)
            self.skipped += 1
            return

        try:
            extraction = self.extract(opp)
        except Exception as exc:  # noqa: BLE001 - degrade, never crash the run
            self.failed += 1
            if _is_quota_error(exc):
                self.halted = "quota exhausted"
                log.warning(
                    "LLM quota exhausted after %d extraction(s); skipping the rest "
                    "of this run. Cached results are kept, so the next run resumes "
                    "where this one stopped.",
                    self.extracted,
                )
            else:
                log.warning("extraction failed for %s: %s", opp.fingerprint, exc)
            return

        if extraction is None:
            self.failed += 1
            return

        payload = extraction.model_dump(mode="json")
        opp.enrichment["llm"] = payload
        self.store.record_extraction(
            opp.fingerprint, self.model, payload, EXTRACTION_SCHEMA_VERSION
        )
        self.extracted += 1

    def stats(self) -> dict:
        stats = {
            "extracted": self.extracted,
            "cached": self.cached,
            "skipped": self.skipped,
            "failed": self.failed,
        }
        if self.halted:
            stats["halted"] = self.halted
        return stats
