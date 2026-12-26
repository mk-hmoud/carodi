"""The funnel.

    sources -> exact dedupe -> geo -> sponsors -> eligibility
            -> variant dedupe -> llm -> score -> store

Every source is isolated: one board returning HTML instead of JSON logs a
warning and the run continues. A funnel that dies because one of forty sources
changed its schema is a funnel you stop trusting.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from carodi.config import Config
from carodi.enrichment import SponsorIndex
from carodi.models import Opportunity
from carodi.pipeline import geo
from carodi.pipeline.dedupe import merge_exact, merge_variants, same_call
from carodi.pipeline.rules import Rules
from carodi.sources import build
from carodi.store import Store

log = logging.getLogger(__name__)

#: Full postings downloaded per run, best-scoring first.
MAX_READS = 400


@dataclass
class RunResult:
    fetched: int = 0
    after_dedupe: int = 0
    passed: int = 0
    orgs_seen: int = 0
    new: list[Opportunity] = field(default_factory=list)
    held: Counter = field(default_factory=Counter)
    rejections: Counter = field(default_factory=Counter)
    source_counts: Counter = field(default_factory=Counter)
    source_errors: dict[str, str] = field(default_factory=dict)
    llm_stats: dict = field(default_factory=dict)

    def as_stats(self) -> dict:
        return {
            "fetched": self.fetched,
            "after_dedupe": self.after_dedupe,
            "passed": self.passed,
            "orgs_seen": self.orgs_seen,
            "llm": self.llm_stats,
            "new": len(self.new),
            "held": dict(self.held.most_common(12)),
            "top_rejections": dict(self.rejections.most_common(8)),
            "sources": dict(self.source_counts),
            "errors": self.source_errors,
        }


class Funnel:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.rules = Rules(config.profile)
        self.sponsors = SponsorIndex.from_config(config.registers)
        self.llm = self._build_enricher()
        #: source name -> function returning a posting's full text
        self.readers: dict = {}

    def _build_enricher(self):
        """Construct the LLM stage, or None if it is disabled or unusable.

        A misconfigured enricher must not stop the digest: the deterministic
        signals work without it, so a failure here logs and degrades.
        """
        cfg = self.config.settings.get("llm") or {}
        if not cfg.get("enabled"):
            return None
        try:
            from carodi.enrich_llm import LlmEnricher

            return LlmEnricher(
                api_key=os.environ.get(cfg.get("api_key_env", "CARODI_GEMINI_API_KEY"), ""),
                model=cfg.get("model", "gemini-2.5-flash"),
                store=self.store,
                max_per_run=cfg.get("max_per_run", 40),
                requests_per_minute=cfg.get("requests_per_minute", 15),
                disable_thinking=cfg.get("disable_thinking", True),
                request_timeout=cfg.get("request_timeout", 45),
                max_minutes=cfg.get("max_minutes", 15),
            )
        except Exception as exc:  # noqa: BLE001 - optional stage
            log.warning("LLM enrichment unavailable, continuing without it: %s", exc)
            return None

    def collect(self, result: RunResult) -> list[Opportunity]:
        def load(entry: dict):
            try:
                source = build(entry["type"], entry.get("params", {}))
                return source, list(source.fetch()), None
            except Exception as exc:  # noqa: BLE001 - per-source isolation is the point
                return None, [], exc

        # In config order whichever finishes first, so that runs are repeatable.
        with ThreadPoolExecutor(4) as pool:
            loaded = list(pool.map(load, self.config.sources))

        items: list[Opportunity] = []
        for entry, (source, produced, exc) in zip(self.config.sources, loaded, strict=True):
            type_name = entry["type"]
            label = entry.get("params", {}).get("name", type_name)
            if exc is not None:
                log.warning("source %s failed: %s", label, exc)
                result.source_errors[label] = f"{type(exc).__name__}: {exc}"
                continue
            if reader := getattr(source, "read", None):
                self.readers[label] = reader
            result.source_counts[label] = len(produced)
            if failures := getattr(source, "failures", None):
                result.source_errors[label] = f"no response from {', '.join(failures)}"
            elif not produced and type_name != "deadlines":
                # A source that quietly returns nothing looks exactly like a
                # quiet day, so say so. The calendar is often legitimately empty.
                result.source_errors[label] = "returned nothing"
            items.extend(produced)
            log.info("source %s produced %d items", label, len(produced))
        return items

    def read_postings(self, eligible: list[Opportunity]) -> list[Opportunity]:
        """Fetch the text of roles whose source lists only titles.

        Texts are kept in the store, so a posting is downloaded once.
        """
        todo = []
        for opp in eligible:
            if opp.description or opp.source not in self.readers:
                continue
            opp.description = self.store.posting_text(str(opp.url))
            todo.append(opp)

        def read(opp: Opportunity) -> None:
            try:
                opp.description = self.readers[opp.source](opp)
            except Exception as exc:  # noqa: BLE001 - judged on its title instead
                log.info("could not read %s: %s", opp.url, exc)

        missing = [o for o in todo if not o.description]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(read, missing[:MAX_READS]))
        if missing:
            self.store.save_postings({str(o.url): o.description for o in missing if o.description})
            log.info("read %d of %d postings listed without text",
                     sum(bool(o.description) for o in missing), len(missing))
        return todo

    def run(self, dry_run: bool = False) -> RunResult:
        result = RunResult()

        raw = self.collect(result)
        result.fetched = len(raw)

        merged = merge_exact(raw)
        result.after_dedupe = len(merged)

        eligible: list[Opportunity] = []
        rejected: dict[str, str] = {}
        for opp in merged:
            geo.annotate(opp)
            self.sponsors.apply(opp)
            if reason := self.rules.reject(opp):
                result.rejections[reason] += 1
                rejected[opp.fingerprint] = reason
            else:
                eligible.append(opp)

        # Variants are merged only among eligible roles, so a role you can take
        # is never absorbed by one you cannot. Best first: merge_variants keeps
        # the earlier item, and the LLM's per-run budget goes to the roles most
        # likely to reach the digest.
        eligible.sort(key=lambda o: self.rules.score(o)[0], reverse=True)

        dropped: set[int] = set()
        # The text can rule a role out, and changes its score.
        for opp in self.read_postings(eligible):
            if reason := self.rules.reject(opp):
                result.rejections[reason] += 1
                rejected[opp.fingerprint] = reason
                dropped.add(id(opp))
        eligible = [o for o in eligible if id(o) not in dropped]
        eligible.sort(key=lambda o: self.rules.score(o)[0], reverse=True)

        known_calls = self.store.open_calls()

        blocked = self.store.blocked_orgs()
        passed: list[Opportunity] = []
        for opp in merge_variants(eligible):
            if opp.is_open_call:
                if any(fp != opp.fingerprint and same_call(title, opp.title)
                       for fp, title in known_calls):
                    result.rejections["already known from another site"] += 1
                    continue
                known_calls.append((opp.fingerprint, opp.title))

            # The enricher runs inside evaluate(), after reject() and before
            # score() -- see Rules.evaluate for why that position matters.
            verdict = self.rules.evaluate(
                opp, enrich=self.llm.enrich if self.llm else None
            )
            if not verdict.passed:
                result.rejections[verdict.rejected_by or "unknown"] += 1
                rejected[opp.fingerprint] = verdict.rejected_by or "unknown"
                continue

            opp.score = verdict.score
            opp.reasons = verdict.reasons
            opp.held = "you ruled out this employer" if opp.org_key in blocked else verdict.held
            if opp.held:
                result.held[opp.held] += 1
            passed.append(opp)
        result.passed = len(passed)

        # Written in one batch after the loop, never inside it. The first write
        # opens a transaction, and the enricher then sleeps for minutes with it
        # held -- long enough that a Triage tap fails with "database is locked".
        for opp in passed:
            if dry_run or self.store.upsert(opp):
                result.new.append(opp)

        if self.llm is not None:
            result.llm_stats = self.llm.stats()
            log.info("llm extraction: %s", result.llm_stats)

        if not dry_run:
            self.store.withdraw(rejected)
            # Every employer, passing or not: one whose current openings are all
            # senior is still a lead, and is what `carodi discover` seeds from.
            result.orgs_seen = self.store.record_orgs(merged)
            self.store.commit()

        result.new.sort(key=lambda o: o.score, reverse=True)
        return result
