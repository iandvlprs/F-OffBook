"""SQLite persistence, transactions, migrations, backups and manifest hashing."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self
from uuid import uuid4

from .config import FILE_MODE
from .errors import InvalidProfileUrl, NotTargetable, SchemaTooNew
from .facebook import FriendRecord, canonicalize_profile_url

REVIEW_STATES = ("undecided", "keep", "remove")
SORT_KEYS = ("name", "state", "scan_order")
STATE_FILTERS = ("all", *REVIEW_STATES, "non-targetable")
MAX_IMPORT_ROWS = 20_000
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_ID_KEY = re.compile(r"id:\d{1,20}")

# Forward-only. Index i holds the statements that migrate schema version i to i + 1.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE scan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_key TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            friend_count INTEGER NOT NULL,
            displayed_count INTEGER,
            status TEXT NOT NULL CHECK (status IN ('complete', 'incomplete')),
            warnings TEXT NOT NULL
        )""",
        """CREATE TABLE friend (
            id TEXT PRIMARY KEY,
            scan_id INTEGER NOT NULL REFERENCES scan(id),
            friend_key TEXT,
            canonical_url TEXT,
            platform_id TEXT,
            display_name TEXT NOT NULL,
            review_state TEXT NOT NULL DEFAULT 'undecided'
                CHECK (review_state IN ('undecided', 'keep', 'remove')),
            decided_at TEXT
        )""",
        "CREATE UNIQUE INDEX friend_scan_key ON friend(scan_id, friend_key)"
        " WHERE friend_key IS NOT NULL",
        """CREATE TABLE decision_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_key TEXT NOT NULL,
            friend_key TEXT NOT NULL,
            friend_id TEXT NOT NULL,
            old_state TEXT NOT NULL,
            new_state TEXT NOT NULL,
            decided_at TEXT NOT NULL
        )""",
        "CREATE INDEX decision_history_lookup ON decision_history(account_key, friend_key, id)",
    ),
    (
        "ALTER TABLE decision_history ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE decision_history ADD COLUMN kind TEXT NOT NULL DEFAULT 'decide'"
        " CHECK (kind IN ('decide', 'undo'))",
        "ALTER TABLE decision_history ADD COLUMN reverts_batch TEXT",
        "CREATE INDEX decision_history_batch ON decision_history(batch_id)",
    ),
    (
        """CREATE TABLE manifest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id INTEGER NOT NULL REFERENCES scan(id),
            account_key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            decision_epoch INTEGER NOT NULL,
            digest TEXT NOT NULL,
            target_count INTEGER NOT NULL,
            approved_at TEXT,
            approval_method TEXT
        )""",
        """CREATE TABLE manifest_target (
            manifest_id INTEGER NOT NULL REFERENCES manifest(id),
            ordinal INTEGER NOT NULL,
            friend_key TEXT NOT NULL,
            display_name TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            platform_id TEXT,
            PRIMARY KEY (manifest_id, ordinal)
        )""",
    ),
    (
        """CREATE TABLE execution (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            manifest_id INTEGER NOT NULL REFERENCES manifest(id),
            account_key TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            status TEXT NOT NULL CHECK (status IN
                ('running', 'paused', 'stopped', 'completed', 'failed')),
            stop_reason TEXT
        )""",
        """CREATE TABLE attempt (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            execution_id INTEGER NOT NULL REFERENCES execution(id),
            ordinal INTEGER NOT NULL,
            friend_key TEXT NOT NULL,
            display_name TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            expected_platform_id TEXT,
            state TEXT NOT NULL CHECK (state IN
                ('pending', 'in_progress', 'verified_removed', 'already_absent',
                 'failed', 'skipped', 'uncertain')),
            started_at TEXT,
            ended_at TEXT,
            reason TEXT,
            evidence TEXT,
            UNIQUE (execution_id, ordinal)
        )""",
        "CREATE INDEX attempt_state ON attempt(state)",
        "CREATE TABLE control_flag (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ),
)

ATTEMPT_STATES = (
    "pending",
    "in_progress",
    "verified_removed",
    "already_absent",
    "failed",
    "skipped",
    "uncertain",
)


@dataclass(frozen=True)
class ScanRow:
    id: int
    account_key: str
    started_at: str
    ended_at: str
    friend_count: int
    displayed_count: int | None
    status: str
    warnings: list[str]


@dataclass(frozen=True)
class FriendRow:
    id: str
    scan_id: int
    friend_key: str | None
    canonical_url: str | None
    platform_id: str | None
    display_name: str
    review_state: str
    decided_at: str | None

    @property
    def targetable(self) -> bool:
        return self.friend_key is not None


@dataclass(frozen=True)
class ManifestRow:
    id: int
    scan_id: int
    account_key: str
    created_at: str
    decision_epoch: int
    digest: str
    target_count: int
    approved_at: str | None
    approval_method: str | None

    @property
    def approved(self) -> bool:
        return self.approved_at is not None


@dataclass(frozen=True)
class ManifestTargetRow:
    ordinal: int
    friend_key: str
    display_name: str
    canonical_url: str
    platform_id: str | None


@dataclass(frozen=True)
class ExecutionRow:
    id: int
    manifest_id: int
    account_key: str
    started_at: str
    ended_at: str | None
    status: str
    stop_reason: str | None


@dataclass(frozen=True)
class AttemptRow:
    id: int
    execution_id: int
    ordinal: int
    friend_key: str
    display_name: str
    canonical_url: str
    expected_platform_id: str | None
    state: str
    started_at: str | None
    ended_at: str | None
    reason: str | None
    evidence: str | None


@dataclass(frozen=True)
class ImportResult:
    applied: int
    unchanged: int
    not_in_scan: int
    invalid: int


def valid_friend_key(key: str) -> bool:
    """True for `id:<digits>` or `url:<canonical username URL>`; never trusts other shapes."""
    if _ID_KEY.fullmatch(key):
        return True
    if not key.startswith("url:"):
        return False
    try:
        profile = canonicalize_profile_url(key[4:])
    except InvalidProfileUrl:
        return False
    return profile.platform_id is None and profile.url == key[4:]


def fold(text: str) -> str:
    """Case- and accent-insensitive form used for searching and sorting names."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


class Store:
    def __init__(self, path: Path) -> None:
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, FILE_MODE))
        path.chmod(FILE_MODE)
        self._conn = sqlite3.connect(path, isolation_level=None)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    @property
    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        version = self.schema_version
        if version > len(MIGRATIONS):
            raise SchemaTooNew(
                f"database schema {version} is newer than supported ({len(MIGRATIONS)})"
            )
        for target in range(version, len(MIGRATIONS)):
            with self._tx() as conn:
                for statement in MIGRATIONS[target]:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {target + 1}")

    def wipe_all(self) -> None:
        """Delete every record (scans, friends, decisions, manifests, executions, attempts)."""
        with self._tx() as conn:
            for table in (
                "attempt",
                "execution",
                "manifest_target",
                "manifest",
                "decision_history",
                "friend",
                "scan",
                "control_flag",
            ):
                conn.execute(f"DELETE FROM {table}")

    def begin_scan(self, account_key: str, started_at: datetime) -> int:
        """Create an in-progress scan row; friends are committed as they are found."""
        with self._tx() as conn:
            scan_id = conn.execute(
                "INSERT INTO scan (account_key, started_at, ended_at, friend_count,"
                " displayed_count, status, warnings) VALUES (?, ?, ?, 0, NULL, 'incomplete', ?)",
                (
                    account_key,
                    _stamp(started_at),
                    _stamp(started_at),
                    json.dumps(["scan did not finish (interrupted or crashed); partial results"]),
                ),
            ).lastrowid
        assert scan_id is not None
        return scan_id

    def upsert_scan_friends(self, scan_id: int, records: Sequence[FriendRecord]) -> None:
        """Commit newly found (or better-named) records immediately."""
        with self._tx() as conn:
            for record in records:
                params = (
                    str(uuid4()),
                    scan_id,
                    record.key,
                    record.canonical_url,
                    record.platform_id,
                    record.display_name,
                )
                if record.key is None:
                    conn.execute(
                        "INSERT INTO friend (id, scan_id, friend_key, canonical_url, platform_id,"
                        " display_name) SELECT ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM"
                        " friend WHERE scan_id = ? AND friend_key IS NULL AND display_name = ?)",
                        (*params, scan_id, record.display_name),
                    )
                else:
                    conn.execute(
                        "INSERT INTO friend (id, scan_id, friend_key, canonical_url, platform_id,"
                        " display_name) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (scan_id, friend_key)"
                        " WHERE friend_key IS NOT NULL DO UPDATE SET display_name ="
                        " excluded.display_name",
                        params,
                    )

    def finish_scan(
        self,
        scan_id: int,
        *,
        status: str,
        displayed_count: int | None,
        warnings: Sequence[str],
        ended_at: datetime,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE scan SET ended_at = ?, displayed_count = ?, status = ?, warnings = ?,"
                " friend_count = (SELECT COUNT(*) FROM friend WHERE scan_id = ?) WHERE id = ?",
                (
                    _stamp(ended_at),
                    displayed_count,
                    status,
                    json.dumps(list(warnings)),
                    scan_id,
                    scan_id,
                ),
            )

    def save_scan(
        self,
        account_key: str,
        records: Sequence[FriendRecord],
        *,
        status: str,
        displayed_count: int | None,
        warnings: Sequence[str],
        started_at: datetime,
        ended_at: datetime,
    ) -> int:
        """Persist a scan atomically, carrying decisions over by stable identifier only."""
        with self._tx() as conn:
            latest = {
                key: (state, decided_at)
                for key, state, decided_at in conn.execute(
                    "SELECT friend_key, new_state, decided_at FROM decision_history"
                    " WHERE id IN (SELECT MAX(id) FROM decision_history"
                    " WHERE account_key = ? GROUP BY friend_key)",
                    (account_key,),
                )
            }
            removed = dict(
                conn.execute(
                    "SELECT a.friend_key, MAX(a.ended_at) FROM attempt a"
                    " JOIN execution e ON e.id = a.execution_id"
                    " WHERE e.account_key = ? AND a.state IN ('verified_removed', 'already_absent')"
                    " GROUP BY a.friend_key",
                    (account_key,),
                )
            )
            for key, (_, decided_at) in list(latest.items()):
                gone_at = removed.get(key)
                if gone_at and (decided_at or "") <= gone_at:
                    del latest[key]
            scan_id = conn.execute(
                "INSERT INTO scan (account_key, started_at, ended_at, friend_count,"
                " displayed_count, status, warnings) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    account_key,
                    _stamp(started_at),
                    _stamp(ended_at),
                    len(records),
                    displayed_count,
                    status,
                    json.dumps(list(warnings)),
                ),
            ).lastrowid
            for record in records:
                state, decided_at = latest.get(record.key or "", ("undecided", None))
                conn.execute(
                    "INSERT INTO friend (id, scan_id, friend_key, canonical_url, platform_id,"
                    " display_name, review_state, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(uuid4()),
                        scan_id,
                        record.key,
                        record.canonical_url,
                        record.platform_id,
                        record.display_name,
                        state,
                        decided_at,
                    ),
                )
        assert scan_id is not None
        return scan_id

    def decide(self, friend_ids: Sequence[str], state: str, now: datetime) -> int:
        """Set one state on many friends as a single undoable batch; returns rows changed."""
        return self.decide_many([(friend_id, state) for friend_id in friend_ids], now)

    def decide_many(self, pairs: Sequence[tuple[str, str]], now: datetime) -> int:
        for _, state in pairs:
            if state not in REVIEW_STATES:
                raise ValueError(f"unknown review state {state!r}")
        with self._tx() as conn:
            return self._apply(conn, pairs, now, str(uuid4()))

    def set_decision(self, friend_id: str, state: str, now: datetime) -> None:
        self.decide([friend_id], state, now)

    @staticmethod
    def _apply(
        conn: sqlite3.Connection,
        pairs: Sequence[tuple[str, str]],
        now: datetime,
        batch: str,
    ) -> int:
        stamp = _stamp(now)
        changed = 0
        for friend_id, state in dict(pairs).items():
            row = conn.execute(
                "SELECT f.friend_key, f.review_state, s.account_key FROM friend f"
                " JOIN scan s ON s.id = f.scan_id WHERE f.id = ?",
                (friend_id,),
            ).fetchone()
            if row is None:
                raise KeyError(friend_id)
            key, old_state, account_key = row
            if key is None:
                raise NotTargetable("record has no stable identifier")
            if old_state == state:
                continue
            conn.execute(
                "INSERT INTO decision_history (account_key, friend_key, friend_id, old_state,"
                " new_state, decided_at, batch_id, kind) VALUES (?, ?, ?, ?, ?, ?, ?, 'decide')",
                (account_key, key, friend_id, old_state, state, stamp, batch),
            )
            conn.execute(
                "UPDATE friend SET review_state = ?, decided_at = ? WHERE id = ?",
                (state, stamp, friend_id),
            )
            changed += 1
        return changed

    def undo_last(self, scan_id: int, now: datetime) -> int:
        """Revert the newest not-yet-undone batch for this scan's account; returns rows reverted.

        History is append-only: the revert is itself recorded as 'undo' rows.
        """
        scan = self.get_scan(scan_id)
        if scan is None:
            raise KeyError(scan_id)
        stamp = _stamp(now)
        with self._tx() as conn:
            target = conn.execute(
                "SELECT batch_id FROM decision_history WHERE kind = 'decide' AND batch_id != ''"
                " AND account_key = ? AND batch_id NOT IN (SELECT reverts_batch FROM"
                " decision_history WHERE reverts_batch IS NOT NULL) ORDER BY id DESC LIMIT 1",
                (scan.account_key,),
            ).fetchone()
            if target is None:
                return 0
            batch = str(uuid4())
            rows = conn.execute(
                "SELECT friend_id, friend_key, old_state, new_state FROM decision_history"
                " WHERE batch_id = ? ORDER BY id DESC",
                (target[0],),
            ).fetchall()
            for friend_id, key, old_state, new_state in rows:
                conn.execute(
                    "INSERT INTO decision_history (account_key, friend_key, friend_id, old_state,"
                    " new_state, decided_at, batch_id, kind, reverts_batch)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 'undo', ?)",
                    (
                        scan.account_key,
                        key,
                        friend_id,
                        new_state,
                        old_state,
                        stamp,
                        batch,
                        target[0],
                    ),
                )
                conn.execute(
                    "UPDATE friend SET review_state = ?, decided_at = ?"
                    " WHERE scan_id = ? AND friend_key = ?",
                    (old_state, None if old_state == "undecided" else stamp, scan_id, key),
                )
            return len(rows)

    def get_scan(self, scan_id: int) -> ScanRow | None:
        row = self._conn.execute(
            "SELECT id, account_key, started_at, ended_at, friend_count, displayed_count,"
            " status, warnings FROM scan WHERE id = ?",
            (scan_id,),
        ).fetchone()
        if row is None:
            return None
        return ScanRow(
            id=row[0],
            account_key=row[1],
            started_at=row[2],
            ended_at=row[3],
            friend_count=row[4],
            displayed_count=row[5],
            status=row[6],
            warnings=json.loads(row[7]),
        )

    def latest_scan_id(self) -> int | None:
        row = self._conn.execute("SELECT MAX(id) FROM scan").fetchone()
        return None if row[0] is None else int(row[0])

    def latest_account_key(self) -> str | None:
        scan_id = self.latest_scan_id()
        scan = None if scan_id is None else self.get_scan(scan_id)
        return None if scan is None else scan.account_key

    def list_friends(self, scan_id: int) -> list[FriendRow]:
        rows = self._conn.execute(
            "SELECT id, scan_id, friend_key, canonical_url, platform_id, display_name,"
            " review_state, decided_at FROM friend WHERE scan_id = ? ORDER BY rowid",
            (scan_id,),
        )
        return [FriendRow(*row) for row in rows]

    def remove_targets(self, scan_id: int) -> list[FriendRow]:
        """Targetable friends explicitly marked for removal, in deterministic key order."""
        rows = [
            r for r in self.list_friends(scan_id) if r.review_state == "remove" and r.targetable
        ]
        rows.sort(key=lambda r: r.friend_key or "")
        return rows

    def decision_epoch(self, account_key: str) -> int:
        """Latest decision_history id for the account; any later decision makes it stale."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM decision_history WHERE account_key = ?",
            (account_key,),
        ).fetchone()
        return int(row[0])

    def create_manifest(
        self,
        scan_id: int,
        targets: Sequence[tuple[str, str, str, str | None]],
        *,
        epoch: int,
        digest: str,
        now: datetime,
    ) -> int:
        """Store an immutable manifest (friend_key, display_name, canonical_url, platform_id)."""
        scan = self.get_scan(scan_id)
        if scan is None:
            raise KeyError(scan_id)
        with self._tx() as conn:
            manifest_id = conn.execute(
                "INSERT INTO manifest (scan_id, account_key, created_at, decision_epoch,"
                " digest, target_count) VALUES (?, ?, ?, ?, ?, ?)",
                (scan_id, scan.account_key, _stamp(now), epoch, digest, len(targets)),
            ).lastrowid
            for ordinal, (key, name, url, platform_id) in enumerate(targets):
                conn.execute(
                    "INSERT INTO manifest_target (manifest_id, ordinal, friend_key,"
                    " display_name, canonical_url, platform_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (manifest_id, ordinal, key, name, url, platform_id),
                )
        assert manifest_id is not None
        return manifest_id

    @staticmethod
    def _manifest_row(row: sqlite3.Row) -> ManifestRow:
        return ManifestRow(
            id=row[0],
            scan_id=row[1],
            account_key=row[2],
            created_at=row[3],
            decision_epoch=row[4],
            digest=row[5],
            target_count=row[6],
            approved_at=row[7],
            approval_method=row[8],
        )

    def get_manifest(self, manifest_id: int) -> ManifestRow | None:
        row = self._conn.execute(
            "SELECT id, scan_id, account_key, created_at, decision_epoch, digest,"
            " target_count, approved_at, approval_method FROM manifest WHERE id = ?",
            (manifest_id,),
        ).fetchone()
        return None if row is None else self._manifest_row(row)

    def list_manifests(self) -> list[ManifestRow]:
        return [
            self._manifest_row(row)
            for row in self._conn.execute(
                "SELECT id, scan_id, account_key, created_at, decision_epoch, digest,"
                " target_count, approved_at, approval_method FROM manifest ORDER BY id"
            )
        ]

    def manifest_by_digest(self, scan_id: int, digest: str) -> ManifestRow | None:
        row = self._conn.execute(
            "SELECT id, scan_id, account_key, created_at, decision_epoch, digest,"
            " target_count, approved_at, approval_method FROM manifest"
            " WHERE scan_id = ? AND digest = ? ORDER BY id DESC LIMIT 1",
            (scan_id, digest),
        ).fetchone()
        return None if row is None else self._manifest_row(row)

    def manifest_targets(self, manifest_id: int) -> list[ManifestTargetRow]:
        rows = self._conn.execute(
            "SELECT ordinal, friend_key, display_name, canonical_url, platform_id"
            " FROM manifest_target WHERE manifest_id = ? ORDER BY ordinal",
            (manifest_id,),
        )
        return [ManifestTargetRow(*row) for row in rows]

    def approve_manifest(self, manifest_id: int, now: datetime, method: str) -> None:
        if self.get_manifest(manifest_id) is None:
            raise KeyError(manifest_id)
        with self._tx() as conn:
            conn.execute(
                "UPDATE manifest SET approved_at = ?, approval_method = ? WHERE id = ?",
                (_stamp(now), method, manifest_id),
            )

    def create_execution(self, manifest_id: int, now: datetime) -> int:
        manifest = self.get_manifest(manifest_id)
        if manifest is None:
            raise KeyError(manifest_id)
        with self._tx() as conn:
            execution_id = conn.execute(
                "INSERT INTO execution (manifest_id, account_key, started_at, status)"
                " VALUES (?, ?, ?, 'running')",
                (manifest_id, manifest.account_key, _stamp(now)),
            ).lastrowid
            for t in self.manifest_targets(manifest_id):
                conn.execute(
                    "INSERT INTO attempt (execution_id, ordinal, friend_key, display_name,"
                    " canonical_url, expected_platform_id, state)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                    (
                        execution_id,
                        t.ordinal,
                        t.friend_key,
                        t.display_name,
                        t.canonical_url,
                        t.platform_id,
                    ),
                )
        assert execution_id is not None
        return execution_id

    @staticmethod
    def _execution_row(row: sqlite3.Row) -> ExecutionRow:
        return ExecutionRow(
            id=row[0],
            manifest_id=row[1],
            account_key=row[2],
            started_at=row[3],
            ended_at=row[4],
            status=row[5],
            stop_reason=row[6],
        )

    def get_execution(self, execution_id: int) -> ExecutionRow | None:
        row = self._conn.execute(
            "SELECT id, manifest_id, account_key, started_at, ended_at, status, stop_reason"
            " FROM execution WHERE id = ?",
            (execution_id,),
        ).fetchone()
        return None if row is None else self._execution_row(row)

    def latest_execution(self) -> ExecutionRow | None:
        row = self._conn.execute(
            "SELECT id, manifest_id, account_key, started_at, ended_at, status, stop_reason"
            " FROM execution ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return None if row is None else self._execution_row(row)

    def running_execution(self) -> ExecutionRow | None:
        row = self._conn.execute(
            "SELECT id, manifest_id, account_key, started_at, ended_at, status, stop_reason"
            " FROM execution WHERE status = 'running' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return None if row is None else self._execution_row(row)

    def finish_execution(
        self, execution_id: int, status: str, now: datetime, reason: str | None = None
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE execution SET status = ?, ended_at = ?, stop_reason = ? WHERE id = ?",
                (status, _stamp(now), reason, execution_id),
            )

    def attempts(self, execution_id: int, states: Sequence[str] | None = None) -> list[AttemptRow]:
        sql = (
            "SELECT id, execution_id, ordinal, friend_key, display_name, canonical_url,"
            " expected_platform_id, state, started_at, ended_at, reason, evidence"
            " FROM attempt WHERE execution_id = ?"
        )
        params: list[object] = [execution_id]
        if states:
            sql += " AND state IN (" + ",".join("?" * len(states)) + ")"
            params.extend(states)
        return [AttemptRow(*row) for row in self._conn.execute(sql + " ORDER BY ordinal", params)]

    def set_attempt_state(
        self,
        attempt_id: int,
        state: str,
        now: datetime,
        *,
        reason: str | None = None,
        evidence: str | None = None,
        start: bool = False,
    ) -> None:
        if state not in ATTEMPT_STATES:
            raise ValueError(f"unknown attempt state {state!r}")
        with self._tx() as conn:
            if start:
                conn.execute(
                    "UPDATE attempt SET state = ?, started_at = ?, reason = ?, evidence = ?"
                    " WHERE id = ?",
                    (state, _stamp(now), reason, evidence, attempt_id),
                )
            else:
                conn.execute(
                    "UPDATE attempt SET state = ?, ended_at = ?, reason = ?, evidence = ?"
                    " WHERE id = ?",
                    (state, _stamp(now), reason, evidence, attempt_id),
                )

    def remove_friend_records(self, friend_key: str) -> int:
        """Delete every friend row for this key (gone from Facebook).

        The audit trail is unaffected: attempts and decision_history keep the
        key, name and outcome as plain text. Returns rows deleted.
        """
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM friend WHERE friend_key = ?", (friend_key,))
            return cur.rowcount

    def settle_stale_attempts(self, now: datetime) -> int:
        """Any persisted in_progress attempt belongs to a dead run: mark it uncertain."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE attempt SET state = 'uncertain', ended_at = ?,"
                " reason = 'interrupted mid-step', evidence = NULL WHERE state = 'in_progress'",
                (_stamp(now),),
            )
            conn.execute(
                "UPDATE execution SET status = 'stopped', ended_at = ?,"
                " stop_reason = COALESCE(stop_reason, 'interrupted: new run started')"
                " WHERE status = 'running'",
                (_stamp(now),),
            )
            return cur.rowcount

    def set_flag(self, name: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO control_flag (name, value) VALUES (?, ?)"
                " ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (name, value),
            )

    def get_flag(self, name: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM control_flag WHERE name = ?", (name,)
        ).fetchone()
        return None if row is None else str(row[0])

    def backup(self, backups_dir: Path, now: datetime) -> Path:
        """Copy the live database into backups/ (0600), safe against open connections."""
        target = backups_dir / f"f-offbook-{now.strftime('%Y%m%dT%H%M%SZ')}.sqlite3"
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        try:
            with sqlite3.connect(target) as copy:
                self._conn.backup(copy)
        finally:
            os.close(fd)
        target.chmod(FILE_MODE)
        return target

    def state_counts(self, scan_id: int) -> dict[str, int]:
        counts = {"total": 0, "undecided": 0, "keep": 0, "remove": 0, "non_targetable": 0}
        for key, state, count in self._conn.execute(
            "SELECT friend_key IS NULL, review_state, COUNT(*) FROM friend WHERE scan_id = ?"
            " GROUP BY 1, 2",
            (scan_id,),
        ):
            counts["total"] += count
            counts["non_targetable" if key else state] += count
        return counts

    def query_friends(
        self,
        scan_id: int,
        *,
        q: str = "",
        state: str = "all",
        sort: str = "name",
        descending: bool = False,
    ) -> list[FriendRow]:
        """Filter and sort in Python so matching and ordering are Unicode-aware."""
        if state not in STATE_FILTERS or sort not in SORT_KEYS:
            raise ValueError("unknown filter or sort")
        needle = fold(q.strip())
        rows = [
            row
            for row in self.list_friends(scan_id)
            if (not needle or needle in fold(row.display_name))
            and (
                state == "all"
                or (state == "non-targetable" and not row.targetable)
                or (state == row.review_state and state in REVIEW_STATES)
            )
        ]
        if sort == "name":
            rows.sort(key=lambda r: (fold(r.display_name), r.id), reverse=descending)
        elif sort == "state":
            rows.sort(
                key=lambda r: (REVIEW_STATES.index(r.review_state), fold(r.display_name)),
                reverse=descending,
            )
        elif descending:
            rows.reverse()
        return rows

    def whitelist_candidates(self, scan_id: int) -> list[str]:
        """Targetable friends that are not marked Keep (the set whitelist mode would remove)."""
        return [
            row.id
            for row in self.list_friends(scan_id)
            if row.targetable and row.review_state != "keep"
        ]

    def export_decisions(self, scan_id: int, fmt: str) -> str:
        scan = self.get_scan(scan_id)
        if scan is None:
            raise KeyError(scan_id)
        rows = [r for r in self.list_friends(scan_id) if r.friend_key is not None]
        if fmt == "json":
            return json.dumps(
                {
                    "version": 1,
                    "account_key": scan.account_key,
                    "scan_id": scan_id,
                    "decisions": [
                        {
                            "friend_key": r.friend_key,
                            "display_name": r.display_name,
                            "state": r.review_state,
                        }
                        for r in rows
                    ],
                },
                indent=2,
            )
        if fmt != "csv":
            raise ValueError("format must be json or csv")
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["friend_key", "display_name", "state"])
        for r in rows:
            name = r.display_name
            writer.writerow(
                [
                    r.friend_key,
                    "'" + name if name.startswith(_CSV_FORMULA_PREFIXES) else name,
                    r.review_state,
                ]
            )
        return out.getvalue()

    def import_decisions(self, scan_id: int, text: str, fmt: str, now: datetime) -> ImportResult:
        """Apply exported decisions by stable key only, as one undoable batch."""
        entries = self._parse_import(text, fmt)
        by_key = {r.friend_key: r for r in self.list_friends(scan_id) if r.friend_key}
        pairs: list[tuple[str, str]] = []
        invalid = not_in_scan = unchanged = 0
        for key, state in entries:
            if not valid_friend_key(key) or state not in REVIEW_STATES:
                invalid += 1
            elif key not in by_key:
                not_in_scan += 1
            elif by_key[key].review_state == state:
                unchanged += 1
            else:
                pairs.append((by_key[key].id, state))
        applied = self.decide_many(pairs, now) if pairs else 0
        return ImportResult(applied, unchanged, not_in_scan, invalid)

    @staticmethod
    def _parse_import(text: str, fmt: str) -> list[tuple[str, str]]:
        entries: list[tuple[str, str]] = []
        if fmt == "json":
            try:
                data = json.loads(text)
                items = data["decisions"]
                entries = [(str(i["friend_key"]), str(i["state"])) for i in items]
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"not a valid decisions file: {exc}") from exc
        elif fmt == "csv":
            reader = csv.DictReader(io.StringIO(text))
            if reader.fieldnames is None or not {"friend_key", "state"} <= set(reader.fieldnames):
                raise ValueError("CSV needs friend_key and state columns")
            entries = [(row["friend_key"] or "", row["state"] or "") for row in reader]
        else:
            raise ValueError("format must be json or csv")
        if len(entries) > MAX_IMPORT_ROWS:
            raise ValueError(f"too many rows (limit {MAX_IMPORT_ROWS})")
        return entries
