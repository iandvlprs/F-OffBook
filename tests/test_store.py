import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from f_offbook import store as store_module
from f_offbook.errors import NotTargetable, SchemaTooNew
from f_offbook.facebook import FriendRecord
from f_offbook.store import Store

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACCOUNT = "id:99999"


def rec(i: int, name: str = "") -> FriendRecord:
    return FriendRecord(name or f"F{i}", f"https://www.facebook.com/profile.php?id={i}", str(i))


def anon(name: str) -> FriendRecord:
    return FriendRecord(name, None, None, "fingerprint")


def save(store: Store, records: list[FriendRecord], account: str = ACCOUNT, **kw: object) -> int:
    args: dict[str, object] = {
        "status": "complete",
        "displayed_count": len(records),
        "warnings": [],
        "started_at": NOW,
        "ended_at": NOW,
    }
    args.update(kw)
    return store.save_scan(account, records, **args)  # type: ignore[arg-type]


@pytest.fixture
def store(tmp_path: Path) -> Store:
    with Store(tmp_path / "db.sqlite") as s:
        yield s  # type: ignore[misc]


def test_new_db_is_0600_and_migrated(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    with Store(path) as s:
        assert s.schema_version == len(store_module.MIGRATIONS)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_reopen_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    with Store(path) as s:
        save(s, [rec(1)])
    with Store(path) as s:
        assert s.schema_version == len(store_module.MIGRATIONS)
        assert s.latest_scan_id() == 1


def test_newer_schema_refused(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {len(store_module.MIGRATIONS) + 1}")
    conn.close()
    with pytest.raises(SchemaTooNew):
        Store(path)


def test_forward_migration_from_older_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "db.sqlite"
    with Store(path) as s:
        save(s, [rec(1)])
    extra = ("ALTER TABLE scan ADD COLUMN note TEXT",)
    monkeypatch.setattr(store_module, "MIGRATIONS", (*store_module.MIGRATIONS, extra))
    with Store(path) as s:
        assert s.schema_version == len(store_module.MIGRATIONS)
        scan = s.get_scan(1)
        assert scan is not None
        assert scan.friend_count == 1


def test_failed_migration_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "db.sqlite"
    with Store(path):
        pass
    bad = ("ALTER TABLE scan ADD COLUMN ok TEXT", "THIS IS NOT SQL")
    monkeypatch.setattr(store_module, "MIGRATIONS", (*store_module.MIGRATIONS, bad))
    with pytest.raises(sqlite3.Error):
        Store(path)
    monkeypatch.undo()
    with Store(path) as s:
        assert s.schema_version == len(store_module.MIGRATIONS)
        cols = [r[1] for r in s._conn.execute("PRAGMA table_info(scan)")]
        assert "ok" not in cols


def test_scan_persists_status_counts_warnings(store: Store) -> None:
    scan_id = save(
        store,
        [rec(1), anon("X")],
        status="incomplete",
        displayed_count=5,
        warnings=["w1", "w2"],
    )
    scan = store.get_scan(scan_id)
    assert scan is not None
    assert (scan.status, scan.friend_count, scan.displayed_count) == ("incomplete", 2, 5)
    assert scan.warnings == ["w1", "w2"]
    assert scan.account_key == ACCOUNT
    friends = store.list_friends(scan_id)
    assert [f.targetable for f in friends] == [True, False]
    assert all(f.review_state == "undecided" for f in friends)


def test_scan_save_is_atomic(store: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        save(store, [rec(1), rec(1)])
    assert store.latest_scan_id() is None


def test_decisions_carry_over_by_identifier_only(store: Store) -> None:
    first = save(store, [rec(1, "Alex"), rec(2, "Alex"), rec(3)])
    ids = {f.friend_key: f.id for f in store.list_friends(first)}
    store.set_decision(ids["id:1"], "remove", NOW)
    store.set_decision(ids["id:2"], "keep", NOW)
    second = save(store, [rec(2, "Alex Renamed"), rec(1, "Alex"), rec(4, "Alex")])
    states = {f.friend_key: f.review_state for f in store.list_friends(second)}
    assert states == {"id:1": "remove", "id:2": "keep", "id:4": "undecided"}


def test_carry_over_uses_latest_decision_and_respects_account(store: Store) -> None:
    first = save(store, [rec(1)])
    fid = store.list_friends(first)[0].id
    store.set_decision(fid, "remove", NOW)
    store.set_decision(fid, "keep", NOW)
    same = save(store, [rec(1)])
    other = save(store, [rec(1)], account="id:12345")
    assert store.list_friends(same)[0].review_state == "keep"
    assert store.list_friends(other)[0].review_state == "undecided"


def test_decision_history_is_append_only_log(store: Store) -> None:
    scan_id = save(store, [rec(1)])
    fid = store.list_friends(scan_id)[0].id
    store.set_decision(fid, "remove", NOW)
    store.set_decision(fid, "remove", NOW)
    store.set_decision(fid, "undecided", NOW)
    rows = store._conn.execute(
        "SELECT old_state, new_state FROM decision_history ORDER BY id"
    ).fetchall()
    assert rows == [("undecided", "remove"), ("remove", "undecided")]


def test_records_without_identifier_cannot_be_decided(store: Store) -> None:
    scan_id = save(store, [anon("Ghost")])
    fid = store.list_friends(scan_id)[0].id
    with pytest.raises(NotTargetable):
        store.set_decision(fid, "remove", NOW)


def test_invalid_state_and_unknown_friend(store: Store) -> None:
    scan_id = save(store, [rec(1)])
    fid = store.list_friends(scan_id)[0].id
    with pytest.raises(ValueError):
        store.set_decision(fid, "delete-everything", NOW)
    with pytest.raises(KeyError):
        store.set_decision("nope", "keep", NOW)


def test_latest_account_key(store: Store) -> None:
    assert store.latest_account_key() is None
    save(store, [rec(1)])
    assert store.latest_account_key() == ACCOUNT


def test_avatar_fingerprint_is_not_persisted(store: Store) -> None:
    save(store, [anon("Ghost")])
    dump = " ".join(str(r) for r in store._conn.iterdump())
    assert "fingerprint" not in dump


def _remove_verified(store: Store, scan_id: int, when: datetime) -> None:
    friend = store.list_friends(scan_id)[0]
    mid = store.create_manifest(
        scan_id,
        [(friend.friend_key, friend.display_name, friend.canonical_url, friend.platform_id)],
        epoch=0,
        digest="d" * 64,
        now=when,
    )
    eid = store.create_execution(mid, when)
    (attempt,) = store.attempts(eid)
    store.set_attempt_state(attempt.id, "verified_removed", when)
    store.remove_friend_records(friend.friend_key)


def test_removed_friend_does_not_come_back_as_remove(store: Store) -> None:
    first = save(store, [rec(1), rec(2)])
    ids = {f.friend_key: f.id for f in store.list_friends(first)}
    store.set_decision(ids["id:1"], "remove", NOW)
    store.set_decision(ids["id:2"], "remove", NOW)
    later = datetime(2026, 1, 2, tzinfo=UTC)
    friend = next(f for f in store.list_friends(first) if f.friend_key == "id:1")
    mid = store.create_manifest(
        first,
        [("id:1", friend.display_name, friend.canonical_url or "", "1")],
        epoch=0,
        digest="e" * 64,
        now=later,
    )
    eid = store.create_execution(mid, later)
    (attempt,) = store.attempts(eid)
    store.set_attempt_state(attempt.id, "verified_removed", later)
    assert store.remove_friend_records("id:1") == 1
    assert [f.friend_key for f in store.list_friends(first)] == ["id:2"]
    second = save(store, [rec(1), rec(2)])
    states = {f.friend_key: f.review_state for f in store.list_friends(second)}
    assert states == {"id:1": "undecided", "id:2": "remove"}


def test_decision_after_removal_still_carries_over(store: Store) -> None:
    first = save(store, [rec(1)])
    fid = store.list_friends(first)[0].id
    store.set_decision(fid, "remove", NOW)
    _remove_verified(store, first, datetime(2026, 1, 2, tzinfo=UTC))
    second = save(store, [rec(1)])
    fid2 = store.list_friends(second)[0].id
    store.set_decision(fid2, "remove", datetime(2026, 1, 3, tzinfo=UTC))
    third = save(store, [rec(1)])
    assert store.list_friends(third)[0].review_state == "remove"


def test_wipe_all_deletes_everything_and_carries_nothing(store: Store) -> None:
    first = save(store, [rec(1), rec(2)])
    ids = {f.friend_key: f.id for f in store.list_friends(first)}
    store.set_decision(ids["id:1"], "remove", NOW)
    friend = store.list_friends(first)[0]
    mid = store.create_manifest(
        first,
        [(friend.friend_key, friend.display_name, "u", None)],
        epoch=1,
        digest="f" * 64,
        now=NOW,
    )
    store.create_execution(mid, NOW)
    store.wipe_all()
    for table in ("scan", "friend", "decision_history", "manifest", "manifest_target"):
        assert store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    for table in ("execution", "attempt"):
        assert store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    second = save(store, [rec(1), rec(3)])
    assert {f.friend_key: f.review_state for f in store.list_friends(second)} == {
        "id:1": "undecided",
        "id:3": "undecided",
    }
