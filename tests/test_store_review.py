import csv
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from f_offbook import store as store_module
from f_offbook.errors import NotTargetable
from f_offbook.facebook import FriendRecord
from f_offbook.store import ImportResult, Store, valid_friend_key

T0 = datetime(2026, 1, 1, tzinfo=UTC)
ACCOUNT = "id:99999"


def later(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def rec(i: int, name: str = "") -> FriendRecord:
    return FriendRecord(
        name or f"Friend {i}", f"https://www.facebook.com/profile.php?id={i}", str(i)
    )


def named(username: str, name: str) -> FriendRecord:
    return FriendRecord(name, f"https://www.facebook.com/{username}", None)


def anon(name: str) -> FriendRecord:
    return FriendRecord(name, None, None, "fp")


@pytest.fixture
def store(tmp_path: Path) -> Store:
    with Store(tmp_path / "db.sqlite") as s:
        yield s  # type: ignore[misc]


def save(store: Store, records: list[FriendRecord], status: str = "complete") -> int:
    return store.save_scan(
        ACCOUNT,
        records,
        status=status,
        displayed_count=len(records),
        warnings=[],
        started_at=T0,
        ended_at=T0,
    )


def ids(store: Store, scan_id: int) -> dict[str | None, str]:
    return {f.friend_key: f.id for f in store.list_friends(scan_id)}


def states(store: Store, scan_id: int) -> dict[str | None, str]:
    return {f.friend_key: f.review_state for f in store.list_friends(scan_id)}


def test_v1_database_with_history_migrates_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "db.sqlite"
    full = store_module.MIGRATIONS
    monkeypatch.setattr(store_module, "MIGRATIONS", full[:1])
    with Store(path) as s:
        scan_id = s._conn.execute(
            "INSERT INTO scan (account_key, started_at, ended_at, friend_count,"
            " displayed_count, status, warnings) VALUES (?, 't', 't', 1, 1, 'complete', '[]')",
            (ACCOUNT,),
        ).lastrowid
        s._conn.execute(
            "INSERT INTO friend (id, scan_id, friend_key, canonical_url, platform_id,"
            " display_name, review_state) VALUES ('f1', ?, 'id:1', 'u', '1', 'F1', 'undecided')",
            (scan_id,),
        )
        s._conn.execute(
            "INSERT INTO decision_history (account_key, friend_key, friend_id, old_state,"
            " new_state, decided_at) VALUES (?, 'id:1', 'x', 'undecided', 'remove', 't')",
            (ACCOUNT,),
        )
        assert s.schema_version == 1
    monkeypatch.setattr(store_module, "MIGRATIONS", full)
    with Store(path) as s:
        assert s.schema_version == len(full)
        row = s._conn.execute(
            "SELECT batch_id, kind, reverts_batch FROM decision_history"
        ).fetchone()
        assert row == ("", "decide", None)
        assert s.undo_last(scan_id, later(1)) == 0
        again = save(s, [rec(1)])
        assert states(s, again) == {"id:1": "remove"}


def test_decide_many_is_one_batch_and_skips_noops(store: Store) -> None:
    scan_id = save(store, [rec(1), rec(2), rec(3)])
    by_key = ids(store, scan_id)
    changed = store.decide([by_key["id:1"], by_key["id:2"]], "keep", later(1))
    assert changed == 2
    assert store.decide([by_key["id:1"], by_key["id:3"]], "keep", later(2)) == 1
    batches = {r[0] for r in store._conn.execute("SELECT batch_id FROM decision_history")}
    assert len(batches) == 2


def test_decide_is_all_or_nothing(store: Store) -> None:
    scan_id = save(store, [rec(1), anon("Ghost")])
    by_key = ids(store, scan_id)
    with pytest.raises(NotTargetable):
        store.decide([by_key["id:1"], by_key[None]], "remove", later(1))
    assert states(store, scan_id)["id:1"] == "undecided"
    with pytest.raises(KeyError):
        store.decide([by_key["id:1"], "nope"], "remove", later(1))
    assert states(store, scan_id)["id:1"] == "undecided"


def test_undo_reverts_whole_batch_and_is_repeatable(store: Store) -> None:
    scan_id = save(store, [rec(1), rec(2)])
    by_key = ids(store, scan_id)
    store.decide([by_key["id:1"]], "keep", later(1))
    store.decide([by_key["id:1"], by_key["id:2"]], "remove", later(2))
    assert states(store, scan_id) == {"id:1": "remove", "id:2": "remove"}
    assert store.undo_last(scan_id, later(3)) == 2
    assert states(store, scan_id) == {"id:1": "keep", "id:2": "undecided"}
    assert store.undo_last(scan_id, later(4)) == 1
    assert states(store, scan_id) == {"id:1": "undecided", "id:2": "undecided"}
    assert store.undo_last(scan_id, later(5)) == 0


def test_undo_is_append_only_and_survives_rescan_carry_over(store: Store) -> None:
    scan_id = save(store, [rec(1)])
    fid = ids(store, scan_id)["id:1"]
    store.decide([fid], "remove", later(1))
    before = store._conn.execute("SELECT COUNT(*) FROM decision_history").fetchone()[0]
    store.undo_last(scan_id, later(2))
    rows = store._conn.execute("SELECT kind, old_state, new_state FROM decision_history").fetchall()
    assert len(rows) == before + 1
    assert rows[-1] == ("undo", "remove", "undecided")
    assert states(store, save(store, [rec(1)])) == {"id:1": "undecided"}


def test_decisions_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    with Store(path) as s:
        scan_id = save(s, [rec(1), rec(2)])
        s.decide([ids(s, scan_id)["id:1"]], "remove", later(1))
        s.decide([ids(s, scan_id)["id:2"]], "keep", later(2))
    with Store(path) as s:
        assert states(s, scan_id) == {"id:1": "remove", "id:2": "keep"}
        assert s.undo_last(scan_id, later(3)) == 1
        assert states(s, scan_id) == {"id:1": "remove", "id:2": "undecided"}


def test_state_counts(store: Store) -> None:
    scan_id = save(store, [rec(1), rec(2), rec(3), anon("Ghost")])
    by_key = ids(store, scan_id)
    store.decide([by_key["id:1"]], "keep", later(1))
    store.decide([by_key["id:2"]], "remove", later(1))
    assert store.state_counts(scan_id) == {
        "total": 4,
        "undecided": 1,
        "keep": 1,
        "remove": 1,
        "non_targetable": 1,
    }


def test_query_search_filter_sort(store: Store) -> None:
    scan_id = save(
        store,
        [rec(1, "Émile Zola"), rec(2, "alice"), rec(3, "Bob"), rec(4, "ALICE B"), anon("Ghost")],
    )
    by_key = ids(store, scan_id)
    store.decide([by_key["id:3"]], "remove", later(1))
    names = lambda rows: [r.display_name for r in rows]  # noqa: E731
    assert names(store.query_friends(scan_id, sort="name")) == [
        "alice",
        "ALICE B",
        "Bob",
        "Émile Zola",
        "Ghost",
    ]
    assert names(store.query_friends(scan_id, q="ALICE")) == ["alice", "ALICE B"]
    assert names(store.query_friends(scan_id, q="émile")) == ["Émile Zola"]
    assert names(store.query_friends(scan_id, q="emile")) == ["Émile Zola"]
    assert names(store.query_friends(scan_id, state="remove")) == ["Bob"]
    assert names(store.query_friends(scan_id, state="non-targetable")) == ["Ghost"]
    assert names(store.query_friends(scan_id, sort="name", descending=True))[0] == "Ghost"
    assert names(store.query_friends(scan_id, sort="state"))[-1] == "Bob"
    assert names(store.query_friends(scan_id, sort="scan_order"))[0] == "Émile Zola"
    with pytest.raises(ValueError):
        store.query_friends(scan_id, state="bogus")
    with pytest.raises(ValueError):
        store.query_friends(scan_id, sort="id; DROP TABLE friend")


def test_whitelist_candidates_exclude_keep_and_non_targetable(store: Store) -> None:
    scan_id = save(store, [rec(1), rec(2), rec(3), anon("Ghost")])
    by_key = ids(store, scan_id)
    store.decide([by_key["id:1"]], "keep", later(1))
    store.decide([by_key["id:2"]], "remove", later(1))
    assert set(store.whitelist_candidates(scan_id)) == {by_key["id:2"], by_key["id:3"]}


def test_export_json_and_csv_exclude_non_targetable(store: Store) -> None:
    scan_id = save(store, [rec(1, "Ann"), named("jane.doe", "Jane"), anon("Ghost")])
    store.decide([ids(store, scan_id)["id:1"]], "keep", later(1))
    data = json.loads(store.export_decisions(scan_id, "json"))
    assert data["version"] == 1 and data["account_key"] == ACCOUNT
    assert {d["friend_key"]: d["state"] for d in data["decisions"]} == {
        "id:1": "keep",
        "url:https://www.facebook.com/jane.doe": "undecided",
    }
    rows = list(csv.DictReader(io.StringIO(store.export_decisions(scan_id, "csv"))))
    assert [r["friend_key"] for r in rows] == ["id:1", "url:https://www.facebook.com/jane.doe"]


def test_csv_export_neutralises_formula_injection(store: Store) -> None:
    scan_id = save(
        store, [rec(1, '=HYPERLINK("http://x")'), rec(2, "+1"), rec(3, "@x"), rec(4, "-1")]
    )
    rows = list(csv.DictReader(io.StringIO(store.export_decisions(scan_id, "csv"))))
    assert all(r["display_name"].startswith("'") for r in rows)


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_export_import_round_trip_by_key(store: Store, fmt: str) -> None:
    scan_id = save(store, [rec(1, "Alex"), rec(2, "Alex"), named("jane.doe", "Jane")])
    by_key = ids(store, scan_id)
    store.decide([by_key["id:1"]], "remove", later(1))
    store.decide([by_key["url:https://www.facebook.com/jane.doe"]], "keep", later(2))
    exported = store.export_decisions(scan_id, fmt)
    store.decide([by_key["id:1"]], "undecided", later(3))
    store.decide([by_key["id:2"]], "remove", later(3))
    result = store.import_decisions(scan_id, exported, fmt, later(4))
    assert result == ImportResult(applied=2, unchanged=1, not_in_scan=0, invalid=0)
    assert states(store, scan_id) == {
        "id:1": "remove",
        "id:2": "undecided",
        "url:https://www.facebook.com/jane.doe": "keep",
    }
    assert store.undo_last(scan_id, later(5)) == 2


def test_import_into_a_rescan_matches_by_key_not_name(store: Store) -> None:
    first = save(store, [rec(1, "Alex"), rec(2, "Alex")])
    store.decide([ids(store, first)["id:2"]], "remove", later(1))
    exported = store.export_decisions(first, "json")
    second = save(store, [rec(2, "Renamed"), rec(3, "Alex")])
    result = store.import_decisions(second, exported, "json", later(2))
    assert result.not_in_scan == 1
    assert states(store, second) == {"id:2": "remove", "id:3": "undecided"}


def test_import_rejects_bad_keys_states_and_reports_them(store: Store) -> None:
    scan_id = save(store, [rec(1)])
    payload = json.dumps(
        {
            "decisions": [
                {"friend_key": "id:1", "state": "delete-now"},
                {"friend_key": "id:abc", "state": "remove"},
                {"friend_key": "url:https://evil.com/x", "state": "remove"},
                {"friend_key": "url:https://www.facebook.com/Mixed.Case", "state": "remove"},
                {"friend_key": "id:424242", "state": "remove"},
            ]
        }
    )
    result = store.import_decisions(scan_id, payload, "json", later(1))
    assert result == ImportResult(applied=0, unchanged=0, not_in_scan=1, invalid=4)
    assert states(store, scan_id) == {"id:1": "undecided"}


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("not json", "json"),
        ('{"decisions": 5}', "json"),
        ('{"nope": []}', "json"),
        ("a,b\n1,2\n", "csv"),
        ("", "csv"),
        ("x", "xml"),
    ],
)
def test_import_rejects_malformed_files(store: Store, text: str, fmt: str) -> None:
    scan_id = save(store, [rec(1)])
    with pytest.raises(ValueError):
        store.import_decisions(scan_id, text, fmt, later(1))


def test_import_row_limit(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    scan_id = save(store, [rec(1)])
    monkeypatch.setattr(store_module, "MAX_IMPORT_ROWS", 2)
    rows = [{"friend_key": f"id:{i}", "state": "keep"} for i in range(3)]
    with pytest.raises(ValueError, match="too many rows"):
        store.import_decisions(scan_id, json.dumps({"decisions": rows}), "json", later(1))


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        ("id:123", True),
        ("id:", False),
        ("id:12a", False),
        ("url:https://www.facebook.com/jane.doe", True),
        ("url:https://www.facebook.com/Jane.Doe", False),
        ("url:https://www.facebook.com/profile.php?id=5", False),
        ("url:http://www.facebook.com/jane.doe", False),
        ("jane.doe", False),
        ("", False),
    ],
)
def test_valid_friend_key(key: str, ok: bool) -> None:
    assert valid_friend_key(key) is ok
