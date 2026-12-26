"""SQLite state.

Two things live here: what has already been seen (so the digest only ever shows
new matches), and what you did about it. The second one is the point -- a funnel
that cannot tell you "60 matches delivered, 3 applications sent" is an elaborate
way to procrastinate.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path

from carodi.models import Kind, Opportunity, Remote, org_key
from carodi.picks import select_picks


def to_opportunity(row: sqlite3.Row) -> Opportunity:
    """Rebuild an Opportunity from a stored row.

    The fingerprint is derived from org, title and location rather than stored,
    and all three round-trip, so the rebuilt record identifies the same row.
    """
    return Opportunity(
        source=row["source"],
        kind=Kind(row["kind"]),
        title=row["title"],
        org=row["org"],
        url=row["url"],
        location_raw=row["location_raw"] or "",
        countries=json.loads(row["countries"] or "[]"),
        remote=Remote(row["remote"]),
        deadline=date.fromisoformat(row["deadline"]) if row["deadline"] else None,
        curated=bool(row["curated"]),
        held=row["held_reason"],
        score=row["score"] or 0.0,
        reasons=json.loads(row["reasons"] or "[]"),
        enrichment=json.loads(row["enrichment"] or "{}"),
    )

SCHEMA = """
CREATE TABLE IF NOT EXISTS opportunities (
    fingerprint   TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    title         TEXT NOT NULL,
    org           TEXT NOT NULL,
    url           TEXT NOT NULL,
    location_raw  TEXT,
    countries     TEXT,
    remote        TEXT,
    deadline      TEXT,
    score         REAL DEFAULT 0,
    reasons       TEXT,
    enrichment    TEXT,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    notified_at   TEXT,
    status        TEXT NOT NULL DEFAULT 'new',
    note          TEXT,
    curated       INTEGER NOT NULL DEFAULT 0,
    tier          TEXT NOT NULL DEFAULT '',   -- 'pick', 'held', or '' (never judged)
    held_reason   TEXT,
    picked_at     TEXT,                       -- when it was sent to you as a pick
    decided_at    TEXT,
    skip_reason   TEXT
);
CREATE INDEX IF NOT EXISTS idx_status     ON opportunities(status);
CREATE INDEX IF NOT EXISTS idx_notified   ON opportunities(notified_at);
CREATE INDEX IF NOT EXISTS idx_first_seen ON opportunities(first_seen);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    stats       TEXT
);

-- Every employer the funnel has ever seen, whether or not its roles passed.
-- This is the seed list for `carodi discover`: companies a job board already
-- listed are real tech employers by construction, which no heuristic over
-- register names manages to be.
CREATE TABLE IF NOT EXISTS seen_orgs (
    org_key           TEXT PRIMARY KEY,
    org               TEXT NOT NULL,
    sponsor_countries TEXT,
    first_seen        TEXT NOT NULL,
    last_seen         TEXT NOT NULL,
    times_seen        INTEGER NOT NULL DEFAULT 1
);

-- Probe results, cached forever so a token is never re-requested. Negative
-- results matter as much as positive ones: most companies have no public
-- board, and re-checking them nightly would be pure waste.
CREATE TABLE IF NOT EXISTS ats_probes (
    token         TEXT NOT NULL,
    provider      TEXT NOT NULL,
    org_key       TEXT NOT NULL,
    found         INTEGER NOT NULL,
    declared_name TEXT,
    confidence    INTEGER NOT NULL DEFAULT 0,
    job_count     INTEGER,
    probed_at     TEXT NOT NULL,
    PRIMARY KEY (token, provider)
);
CREATE INDEX IF NOT EXISTS idx_probe_found ON ats_probes(found, confidence);

-- Full text of postings whose source lists only titles, so that each is
-- downloaded once rather than every morning it stays open.
CREATE TABLE IF NOT EXISTS postings (
    url      TEXT PRIMARY KEY,
    text     TEXT NOT NULL,
    read_at  TEXT NOT NULL
);

-- What you changed from Telegram, layered over the config files.
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- LLM-extracted facts, keyed by fingerprint so a posting is read once, ever.
-- The model is recorded alongside: swapping models should not silently mix
-- outputs from two different readers in one digest.
CREATE TABLE IF NOT EXISTS llm_extractions (
    fingerprint    TEXT PRIMARY KEY,
    model          TEXT NOT NULL,
    payload        TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    extracted_at   TEXT NOT NULL
);
"""

#: Columns added to tables that already exist in deployed databases.
#:
#: `CREATE TABLE IF NOT EXISTS` silently does nothing when the table is already
#: there, so a new column in SCHEMA reaches fresh databases only. Tests all run
#: against a fresh tmp file and therefore cannot catch this -- the first sign is
#: `no such column` on the live database, mid-run.
#:
#: (table, column, full column definition)
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("llm_extractions", "schema_version", "schema_version INTEGER NOT NULL DEFAULT 1"),
    ("opportunities", "curated", "curated INTEGER NOT NULL DEFAULT 0"),
    ("opportunities", "tier", "tier TEXT NOT NULL DEFAULT ''"),
    ("opportunities", "held_reason", "held_reason TEXT"),
    ("opportunities", "picked_at", "picked_at TEXT"),
    ("opportunities", "decided_at", "decided_at TEXT"),
    ("opportunities", "skip_reason", "skip_reason TEXT"),
)

#: A posting no source has returned for this long is treated as closed. More than
#: one day, so a single failed fetch does not empty the list.
LIVE_DAYS = 2

#: Blogs announce something once and push it off their feed within days, while it
#: stays open for weeks. These go by their deadline, or by this when none is known.
OPEN_CALL_DAYS = 14

_LIVE = (
    "(last_seen >= :live OR (json_extract(enrichment, '$.open_call') "
    "AND (deadline IS NOT NULL OR last_seen >= :live_call)))"
)

#: Eligible, judged worth applying to, still open, and not decided on.
_OPEN_PICK = (
    "tier = 'pick' AND curated = 0 AND status IN ('new', 'notified') "
    f"AND {_LIVE} AND (deadline IS NULL OR deadline >= :today)"
)


def _window() -> dict[str, str]:
    live = datetime.now() - timedelta(days=LIVE_DAYS)
    call = datetime.now() - timedelta(days=OPEN_CALL_DAYS)
    return {
        "live": live.isoformat(timespec="seconds"),
        "live_call": call.isoformat(timespec="seconds"),
        "today": date.today().isoformat(),
    }


class Store:
    def __init__(self, path: str | Path = "data/carodi.db"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The daily run and the bot are separate processes on one file. WAL lets
        # each read while the other writes; the timeout makes a writer wait its
        # turn rather than fail. WAL persists in the file, so this is a no-op
        # after the first open.
        self.conn = sqlite3.connect(self.path, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns SCHEMA cannot add to an already-existing table."""
        for table, column, definition in MIGRATIONS:
            existing = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if existing and column not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- writing --------------------------------------------------------------

    def upsert(self, opp: Opportunity) -> bool:
        """Insert or refresh. Returns True if this fingerprint is new."""
        now = datetime.now().isoformat(timespec="seconds")
        cur = self.conn.execute(
            "SELECT fingerprint FROM opportunities WHERE fingerprint = ?", (opp.fingerprint,)
        )
        exists = cur.fetchone() is not None

        if exists:
            # Refresh the score but never touch status/notified_at -- a decision
            # you already made must survive the job being re-scraped.
            self.conn.execute(
                "UPDATE opportunities SET last_seen = ?, score = ?, reasons = ?, enrichment = ?, "
                "tier = ?, held_reason = ? WHERE fingerprint = ?",
                (now, opp.score, json.dumps(opp.reasons), json.dumps(opp.enrichment, default=str),
                 "held" if opp.held else "pick", opp.held, opp.fingerprint),
            )
            return False

        self.conn.execute(
            """INSERT INTO opportunities (
                   fingerprint, source, kind, title, org, url, location_raw, countries,
                   remote, deadline, score, reasons, enrichment, first_seen, last_seen,
                   curated, tier, held_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                opp.fingerprint, opp.source, str(opp.kind), opp.title, opp.org, str(opp.url),
                opp.location_raw, json.dumps(opp.countries), str(opp.remote),
                opp.deadline.isoformat() if opp.deadline else None,
                opp.score, json.dumps(opp.reasons),
                json.dumps(opp.enrichment, default=str), now, now, int(opp.curated),
                "held" if opp.held else "pick", opp.held,
            ),
        )
        return True

    def withdraw(self, reasons: dict[str, str]) -> None:
        """Hold stored picks that this run rejected, keyed by fingerprint.

        Without this, a role stored as a pick yesterday would still be sent
        after you exclude its country or keyword today.
        """
        self.conn.executemany(
            "UPDATE opportunities SET tier = 'held', held_reason = ? "
            "WHERE fingerprint = ? AND tier = 'pick'",
            [(reason, fp) for fp, reason in reasons.items()],
        )

    def commit(self) -> None:
        self.conn.commit()

    def mark_notified(self, fingerprints: Iterable[str]) -> None:
        """Record that these were sent to you as picks."""
        now = datetime.now().isoformat(timespec="seconds")
        self.conn.executemany(
            "UPDATE opportunities SET picked_at = COALESCE(picked_at, :now), "
            "notified_at = COALESCE(notified_at, :now), "
            "status = CASE status WHEN 'new' THEN 'notified' ELSE status END "
            "WHERE fingerprint = :fp",
            [{"now": now, "fp": fp} for fp in fingerprints],
        )
        self.conn.commit()

    def set_status(
        self, fingerprint: str, status: str, note: str | None = None,
        skip_reason: str | None = None,
    ) -> bool:
        """Record a decision. Setting 'notified' undoes one."""
        decided = None if status == "notified" else datetime.now().isoformat(timespec="seconds")
        cur = self.conn.execute(
            "UPDATE opportunities SET status = ?, note = COALESCE(?, note), decided_at = ?, "
            "skip_reason = ? WHERE fingerprint = ?",
            (status, note, decided, skip_reason, fingerprint),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def start_run(self) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (started_at) VALUES (?)",
            (datetime.now().isoformat(timespec="seconds"),),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict) -> None:
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, stats = ? WHERE id = ?",
            (datetime.now().isoformat(timespec="seconds"), json.dumps(stats), run_id),
        )
        self.conn.commit()

    # -- reading --------------------------------------------------------------

    def undelivered(self, limit: int = 5, extras: int = 2) -> list[Opportunity]:
        """Every pending deadline alert, then the best `limit` picks not yet sent.

        Built from the store rather than from "what this run found", so a run
        that fails before delivering strands nothing. Picks also draw on older
        roles that are still open: a good one crowded out on a busy day gets its
        turn on a quiet one.
        """
        window = _window()
        alerts = self.conn.execute(
            "SELECT * FROM opportunities WHERE curated = 1 AND tier = 'pick' "
            "AND notified_at IS NULL AND (deadline IS NULL OR deadline >= :today) "
            "ORDER BY deadline", window,
        ).fetchall()
        rows = self.conn.execute(
            f"SELECT * FROM opportunities WHERE {_OPEN_PICK} AND picked_at IS NULL "
            "ORDER BY score DESC, first_seen DESC", window,
        ).fetchall()
        picks = select_picks([to_opportunity(r) for r in rows], limit, extras)
        return [to_opportunity(r) for r in alerts] + picks

    def get(self, fingerprint: str) -> Opportunity | None:
        row = self.conn.execute(
            "SELECT * FROM opportunities WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        return to_opportunity(row) if row else None

    def posting_text(self, url: str) -> str:
        row = self.conn.execute("SELECT text FROM postings WHERE url = ?", (url,)).fetchone()
        return row["text"] if row else ""

    def save_postings(self, texts: dict[str, str]) -> None:
        now = datetime.now()
        old = (now - timedelta(days=60)).isoformat(timespec="seconds")
        self.conn.execute("DELETE FROM postings WHERE read_at < ?", (old,))
        self.conn.executemany(
            "INSERT OR REPLACE INTO postings VALUES (?, ?, ?)",
            [(url, text, now.isoformat(timespec="seconds")) for url, text in texts.items()],
        )
        self.conn.commit()

    def open_calls(self, days: int = 150) -> list[tuple[str, str]]:
        """(fingerprint, title) of known calls, to spot one on a second blog."""
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT fingerprint, title FROM opportunities "
            "WHERE json_extract(enrichment, '$.open_call') AND last_seen >= ?", (since,)
        )
        return [(r["fingerprint"], r["title"]) for r in rows]

    def undecided(self, limit: int = 50) -> list[Opportunity]:
        """Open picks you have not decided on, whether or not they were sent."""
        return self._list(_OPEN_PICK, limit)

    def sent_as_picks(self) -> set[str]:
        rows = self.conn.execute(
            "SELECT fingerprint FROM opportunities WHERE picked_at IS NOT NULL"
        )
        return {r["fingerprint"] for r in rows}

    def saved(self, limit: int = 50) -> list[Opportunity]:
        return self._list("status = 'saved'", limit)

    def held(self, limit: int = 10) -> list[Opportunity]:
        """Open roles kept out of the digest, best first, with their reasons."""
        return self._list(
            f"tier = 'held' AND status IN ('new', 'notified') AND {_LIVE} "
            "AND (deadline IS NULL OR deadline >= :today)", limit
        )

    def _list(self, where: str, limit: int) -> list[Opportunity]:
        rows = self.conn.execute(
            f"SELECT * FROM opportunities WHERE {where} "
            "ORDER BY score DESC, fingerprint ASC LIMIT :limit",
            {**_window(), "limit": limit},
        ).fetchall()
        return [to_opportunity(r) for r in rows]

    def blocked_orgs(self) -> set[str]:
        """Employers you have said never to show again."""
        rows = self.conn.execute(
            "SELECT DISTINCT org FROM opportunities WHERE skip_reason = 'company'"
        )
        return {org_key(r["org"]) for r in rows}

    def blocked_employers(self) -> dict[str, str]:
        """Normalized key -> name, for showing them to you."""
        rows = self.conn.execute(
            "SELECT DISTINCT org FROM opportunities WHERE skip_reason = 'company' ORDER BY org"
        )
        return {org_key(r["org"]): r["org"] for r in rows}

    def unblock(self, key: str) -> None:
        rows = self.conn.execute(
            "SELECT fingerprint, org FROM opportunities WHERE skip_reason = 'company'"
        ).fetchall()
        self.conn.executemany(
            "UPDATE opportunities SET skip_reason = NULL WHERE fingerprint = ?",
            [(r["fingerprint"],) for r in rows if org_key(r["org"]) == key],
        )
        self.conn.commit()

    # -- settings -------------------------------------------------------------

    def settings(self) -> dict:
        rows = self.conn.execute("SELECT key, value FROM settings")
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def set_setting(self, key: str, value: object) -> None:
        self.conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, json.dumps(value), datetime.now().isoformat(timespec="seconds")),
        )
        self.conn.commit()

    def clear_settings(self) -> None:
        self.conn.execute("DELETE FROM settings")
        self.conn.commit()

    def accountability(self, days: int = 30) -> dict:
        """What you were sent and what you did about it."""
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        row = self.conn.execute(
            f"""SELECT
                 COUNT(*) FILTER (WHERE picked_at >= :since)                         AS delivered,
                 COUNT(*) FILTER (WHERE status = 'applied' AND decided_at >= :since) AS applied,
                 COUNT(*) FILTER (WHERE status = 'skipped' AND decided_at >= :since) AS skipped,
                 COUNT(*) FILTER (WHERE status = 'saved')                            AS saved,
                 COUNT(*) FILTER (WHERE {_OPEN_PICK})                                AS undecided,
                 COUNT(*) FILTER (WHERE tier = 'held' AND last_seen >= :live)        AS held
               FROM opportunities""",
            {**_window(), "since": since},
        ).fetchone()
        return {"days": days, **{k: row[k] for k in row.keys()}}

    def skip_reasons(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT skip_reason, COUNT(*) AS n FROM opportunities "
            "WHERE status = 'skipped' AND skip_reason IS NOT NULL GROUP BY 1 ORDER BY n DESC"
        )
        return {r["skip_reason"]: r["n"] for r in rows}

    # -- employer harvest -----------------------------------------------------

    def record_orgs(self, items: Iterable[Opportunity]) -> int:
        """Remember every employer seen this run, passing or not.

        Called with the deduped set *before* filtering: a company whose current
        openings are all senior is still worth watching, and is exactly the kind
        of lead the filter would otherwise throw away.
        """
        now = datetime.now().isoformat(timespec="seconds")
        rows = 0
        for opp in items:
            key = opp.org_key
            if not key:
                continue
            # Only registers matching at >=90 reach sponsor_countries, so the
            # 60%-confidence noise never gets promoted into a discovery lead.
            sponsors = json.dumps(opp.enrichment.get("sponsor_countries") or [])
            self.conn.execute(
                """INSERT INTO seen_orgs (org_key, org, sponsor_countries, first_seen,
                                          last_seen, times_seen)
                   VALUES (?,?,?,?,?,1)
                   ON CONFLICT(org_key) DO UPDATE SET
                       last_seen = excluded.last_seen,
                       times_seen = times_seen + 1,
                       sponsor_countries = excluded.sponsor_countries""",
                (key, opp.org, sponsors, now, now),
            )
            rows += 1
        return rows

    def seed_orgs(self, sponsored_only: bool = True, limit: int | None = None) -> list[dict]:
        """Employers to probe for a public job board, most-seen first."""
        sql = "SELECT org_key, org, sponsor_countries, times_seen FROM seen_orgs"
        if sponsored_only:
            sql += " WHERE sponsor_countries IS NOT NULL AND sponsor_countries != '[]'"
        sql += " ORDER BY times_seen DESC, org_key ASC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [
            {
                "org_key": r["org_key"],
                "org": r["org"],
                "sponsors": json.loads(r["sponsor_countries"] or "[]"),
                "times_seen": r["times_seen"],
            }
            for r in self.conn.execute(sql).fetchall()
        ]

    def cached_probe(self, token: str, provider: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM ats_probes WHERE token = ? AND provider = ?", (token, provider)
        ).fetchone()

    def record_probe(
        self,
        token: str,
        provider: str,
        org_key: str,
        found: bool,
        declared_name: str | None = None,
        confidence: int = 0,
        job_count: int | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO ats_probes (token, provider, org_key, found, declared_name,
                                       confidence, job_count, probed_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(token, provider) DO UPDATE SET
                   found = excluded.found,
                   declared_name = excluded.declared_name,
                   confidence = excluded.confidence,
                   job_count = excluded.job_count,
                   probed_at = excluded.probed_at""",
            (
                token, provider, org_key, int(found), declared_name, confidence,
                job_count, datetime.now().isoformat(timespec="seconds"),
            ),
        )
        # Committed per probe: discovery sleeps between requests, and must not
        # hold the write lock while it does.
        self.conn.commit()

    def discovered(self, min_confidence: int = 0) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT p.*, o.org, o.sponsor_countries FROM ats_probes p "
            "LEFT JOIN seen_orgs o ON o.org_key = p.org_key "
            "WHERE p.found = 1 AND p.confidence >= ? "
            "ORDER BY p.confidence DESC, p.job_count DESC",
            (min_confidence,),
        ).fetchall()

    # -- LLM extraction cache -------------------------------------------------

    def cached_extraction(self, fingerprint: str, schema_version: int = 1) -> dict | None:
        """Cached facts, but only if written under the current schema.

        A row from an older schema is a miss, not a hit: it cannot answer for
        a field that did not exist when it was written.
        """
        row = self.conn.execute(
            "SELECT payload FROM llm_extractions "
            "WHERE fingerprint = ? AND schema_version >= ?",
            (fingerprint, schema_version),
        ).fetchone()
        return json.loads(row["payload"]) if row else None

    def record_extraction(
        self, fingerprint: str, model: str, payload: dict, schema_version: int = 1
    ) -> None:
        self.conn.execute(
            """INSERT INTO llm_extractions
                   (fingerprint, model, payload, schema_version, extracted_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(fingerprint) DO UPDATE SET
                   model = excluded.model,
                   payload = excluded.payload,
                   schema_version = excluded.schema_version,
                   extracted_at = excluded.extracted_at""",
            (fingerprint, model, json.dumps(payload), schema_version,
             datetime.now().isoformat(timespec="seconds")),
        )
        # Committed at once: the next call may sleep for seconds, and holding
        # the write lock through that blocks the bot. It also means a crashed
        # or dry run keeps the extractions it already spent quota on.
        self.conn.commit()

    def count_extractions(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM llm_extractions").fetchone()[0])
