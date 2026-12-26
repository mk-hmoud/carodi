"""Source plugin contract and registry.

A source does exactly one thing: produce Opportunity records. It does not
filter, score, dedupe or know that Telegram exists. That keeps "add a new
source" to a single file plus a config entry.
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar

import httpx

from carodi.models import Opportunity

log = logging.getLogger(__name__)

_REGISTRY: dict[str, type["Source"]] = {}

USER_AGENT = "carodi/0.1 (personal job funnel)"


def register(type_name: str):
    """Class decorator that makes a source addressable from sources.yaml."""

    def wrap(cls: type[Source]) -> type[Source]:
        if type_name in _REGISTRY:
            raise ValueError(f"duplicate source type: {type_name}")
        cls.type_name = type_name
        _REGISTRY[type_name] = cls
        return cls

    return wrap


def build(type_name: str, params: dict[str, Any]) -> "Source":
    try:
        cls = _REGISTRY[type_name]
    except KeyError:
        known = ", ".join(sorted(_REGISTRY)) or "<none>"
        raise KeyError(f"unknown source type {type_name!r}; known types: {known}") from None
    return cls(**params)


def known_types() -> list[str]:
    return sorted(_REGISTRY)


class Source(ABC):
    """Base class for every source."""

    type_name: ClassVar[str] = "unset"

    #: Human-readable instance name, e.g. "greenhouse:monzo". Appears in the digest.
    name: str

    #: Set once a server has told this source to slow down.
    throttled: bool = False

    @abstractmethod
    def fetch(self) -> Iterable[Opportunity]:
        """Yield opportunities. May raise; the runner isolates failures per source."""

    # -- helpers available to all sources -------------------------------------

    def _client(self, timeout: float = 20.0) -> httpx.Client:
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )

    def _get_json(self, url: str, **kwargs: Any) -> Any:
        with self._client() as c:
            r = c.get(url, **kwargs)
            if r.status_code == 429 and not self.throttled:
                # Asked to slow down. Do so once per run: waiting for each of fifty
                # companies on a host that has shut us out would stall everything.
                self.throttled = True
                wait = r.headers.get("retry-after", "")
                time.sleep(min(int(wait), 30) if wait.isdigit() else 10)
                r = c.get(url, **kwargs)
            r.raise_for_status()
            return r.json()


class MultiSource(Source):
    """A source that fans out over a list of targets (e.g. many ATS boards).

    One failing board must not take out the other forty, so failures are logged
    and skipped rather than raised. Targets are read a few at a time, since
    nearly all of the time goes on waiting for someone's server.
    """

    workers: ClassVar[int] = 8

    def fetch(self) -> Iterator[Opportunity]:
        #: Read by the runner, so a dead board is named in the digest.
        self.failures: list[str] = []

        def attempt(target: str) -> tuple[str, list[Opportunity], Exception | None]:
            found: list[Opportunity] = []
            try:
                for opp in self.fetch_one(target):
                    found.append(opp)
            except Exception as exc:  # noqa: BLE001 - deliberate per-target isolation
                return target, found, exc
            return target, found, None

        with ThreadPoolExecutor(self.workers) as pool:
            for target, found, exc in pool.map(attempt, self.targets()):
                yield from found  # including what arrived before a failure
                if exc is not None:
                    log.warning("%s: target %r failed: %s", self.name, target, exc)
                    self.failures.append(str(target))

    @abstractmethod
    def targets(self) -> Iterable[str]: ...

    @abstractmethod
    def fetch_one(self, target: str) -> Iterable[Opportunity]: ...
