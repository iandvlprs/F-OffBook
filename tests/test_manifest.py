import builtins
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from f_offbook.cli import main
from f_offbook.config import Config
from f_offbook.errors import EXIT_OK, NotTargetable
from f_offbook.facebook import FriendRecord, numeric_id_from_metas
from f_offbook.manifest import (
    ManifestTarget,
    canonical_payload,
    freshness,
    manifest_digest,
    plan_targets,
    resolve_ids,
)
from f_offbook.store import Store
from test_review_app import NOW, make_config, rec


def seed(tmp_path: Path, n: int = 4, *, ended: datetime = NOW) -> tuple[Config, int]:
    config = make_config(tmp_path)
    with Store(config.db_path) as store:
        records = [rec(i) for i in range(n)]
        scan_id = store.save_scan(
            "id:99999",
            records,
            status="complete",
            displayed_count=n,
            warnings=[],
            started_at=ended - timedelta(minutes=1),
            ended_at=ended,
        )
    return config, scan_id


def mark_remove(config: Config, scan_id: int, names: list[int], now: datetime = NOW) -> None:
    with Store(config.db_path) as store:
        ids = {f.display_name: f.id for f in store.list_friends(scan_id)}
        store.decide([ids[f"Friend {i:03d}"] for i in names], "remove", now)


def test_plan_targets_picks_only_remove_marked_targetable_rows(tmp_path: Path) -> None:
    ghost = FriendRecord("Ghost", None, None, "fp")
    config = make_config(tmp_path)
    with Store(config.db_path) as store:
        scan_id = store.save_scan(
            "id:99999",
            [rec(0), rec(1), ghost, rec(2)],
            status="complete",
            displayed_count=4,
            warnings=[],
            started_at=NOW,
            ended_at=NOW,
        )
        ids = {f.display_name: f.id for f in store.list_friends(scan_id)}
        store.decide([ids["Friend 000"], ids["Friend 002"]], "remove", NOW)
        store.decide([ids["Friend 001"]], "keep", NOW)
        with pytest.raises(NotTargetable):
            store.set_decision(ids["Ghost"], "remove", NOW)
        targets = plan_targets(store, scan_id)
    assert [t.display_name for t in targets] == ["Friend 002", "Friend 000"] or sorted(
        t.display_name for t in targets
    ) == ["Friend 000", "Friend 002"]
    assert all(t.friend_key.startswith("id:") for t in targets)
    assert all(t.platform_id for t in targets)


def test_canonical_payload_and_digest_are_deterministic() -> None:
    a = ManifestTarget("id:1", "Zoë", "https://www.facebook.com/profile.php?id=1", "1")
    b = ManifestTarget(
        "url:https://www.facebook.com/x", "B <b>", "https://www.facebook.com/x", None
    )
    p1 = canonical_payload([a, b])
    p2 = canonical_payload([a, b])
    assert p1 == p2
    decoded = json.loads(p1)
    assert list(decoded[0].keys()) == sorted(decoded[0].keys())
    digest = manifest_digest(p1)
    assert digest == hashlib.sha256(p1.encode()).hexdigest()
    assert manifest_digest(canonical_payload([b, a])) != digest


def test_manifest_round_trip_and_dedupe_by_digest(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [0, 2])
    with Store(config.db_path) as store:
        targets = plan_targets(store, scan_id)
        digest = manifest_digest(canonical_payload(targets))
        epoch = store.decision_epoch("id:99999")
        m1 = store.create_manifest(
            scan_id,
            [(t.friend_key, t.display_name, t.canonical_url, t.platform_id) for t in targets],
            epoch=epoch,
            digest=digest,
            now=NOW,
        )
        loaded = store.get_manifest(m1)
        assert loaded is not None and loaded.digest == digest and not loaded.approved
        assert loaded.decision_epoch == epoch and loaded.target_count == 2
        rows = store.manifest_targets(m1)
        assert [r.ordinal for r in rows] == list(range(len(rows)))
        assert store.manifest_by_digest(scan_id, digest).id == m1
        assert store.manifest_by_digest(scan_id, "0" * 64) is None


def test_approve_manifest_records_method_and_time(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [1])
    with Store(config.db_path) as store:
        targets = plan_targets(store, scan_id)
        mid = store.create_manifest(
            scan_id,
            [(t.friend_key, t.display_name, t.canonical_url, t.platform_id) for t in targets],
            epoch=0,
            digest="x" * 64,
            now=NOW,
        )
        store.approve_manifest(mid, NOW, "cli-typed-count")
        loaded = store.get_manifest(mid)
        assert loaded.approved and loaded.approval_method == "cli-typed-count"
        with pytest.raises(KeyError):
            store.approve_manifest(9999, NOW, "cli-typed-count")


def test_decision_epoch_changes_when_decisions_change(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        epoch = store.decision_epoch("id:99999")
        assert epoch > 0
        ids = {f.display_name: f.id for f in store.list_friends(scan_id)}
        store.decide([ids["Friend 001"]], "keep", NOW)
        assert store.decision_epoch("id:99999") > epoch


def _manifest(store: Store, config: Config, scan_id: int, approve: bool = True) -> int:
    targets = plan_targets(store, scan_id)
    mid = store.create_manifest(
        scan_id,
        [(t.friend_key, t.display_name, t.canonical_url, t.platform_id) for t in targets],
        epoch=store.decision_epoch("id:99999"),
        digest=manifest_digest(canonical_payload(targets)),
        now=NOW,
    )
    if approve:
        store.approve_manifest(mid, NOW, "cli-typed-count")
    return mid


def test_fresh_approved_manifest_has_no_problems(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        mid = _manifest(store, config, scan_id)
        assert freshness(store, store.get_manifest(mid), config, NOW) == []


def test_freshness_flags_unapproved(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        mid = _manifest(store, config, scan_id, approve=False)
        assert freshness(store, store.get_manifest(mid), config, NOW) == ["not approved"]


def test_freshness_flags_newer_scan(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        mid = _manifest(store, config, scan_id)
        store.save_scan(
            "id:99999",
            [rec(0)],
            status="complete",
            displayed_count=1,
            warnings=[],
            started_at=NOW,
            ended_at=NOW,
        )
        problems = freshness(store, store.get_manifest(mid), config, NOW)
        assert any("newer scan" in p for p in problems)


def test_freshness_flags_changed_decisions(tmp_path: Path) -> None:
    config, scan_id = seed(tmp_path)
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        mid = _manifest(store, config, scan_id)
        ids = {f.display_name: f.id for f in store.list_friends(scan_id)}
        store.decide([ids["Friend 000"]], "keep", NOW)
        problems = freshness(store, store.get_manifest(mid), config, NOW)
        assert any("decisions changed" in p for p in problems)


def test_freshness_flags_old_scan(tmp_path: Path) -> None:
    old = NOW - timedelta(days=10)
    config, scan_id = seed(tmp_path, ended=old)
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        mid = _manifest(store, config, scan_id)
        problems = freshness(store, store.get_manifest(mid), config, NOW)
        assert any("days old" in p for p in problems)


def test_numeric_id_from_metas() -> None:
    assert numeric_id_from_metas(["fb://profile/123456789?x=1"]) == "123456789"
    assert numeric_id_from_metas(["fb://page/987654"]) == "987654"
    assert (
        numeric_id_from_metas(["fb://group/1", "https://www.facebook.com/profile.php?id=55555"])
        == "55555"
    )
    assert numeric_id_from_metas(["fb://profile/12", None, "garbage"]) is None
    assert numeric_id_from_metas([]) is None


def test_resolve_ids_fills_missing_only() -> None:
    targets = [
        ManifestTarget("id:1", "A", "u1", "1"),
        ManifestTarget("url:x", "B", "u2", None),
        ManifestTarget("url:y", "C", "u3", None),
    ]
    answers = {"u2": "222", "u3": None}
    resolved = resolve_ids(targets, lambda t: answers[t.canonical_url])
    assert [t.platform_id for t in resolved] == ["1", "222", None]


def answer(monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    def fake_input(prompt: str = "") -> str:
        if text is None:
            raise EOFError
        return text

    monkeypatch.setattr(builtins, "input", fake_input)


def run(config: Config, *argv: str) -> int:
    return main(["--data-dir", str(config.data_dir), *argv])


def test_report_lists_scan_decisions_and_manifests(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, scan_id = seed(tmp_path, ended=datetime.now(UTC))
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        _manifest(store, config, scan_id)
    assert run(config, "report") == EXIT_OK
    out = capsys.readouterr().out
    assert "status complete" in out
    assert "remove 1" in out
    assert "sha256:" in out and "approved" in out
    assert "not executable" not in out and "superseded" not in out


def test_report_collapses_stale_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, scan_id = seed(tmp_path, ended=datetime.now(UTC))
    mark_remove(config, scan_id, [0])
    with Store(config.db_path) as store:
        _manifest(store, config, scan_id)
        ids = {f.display_name: f.id for f in store.list_friends(scan_id)}
        store.decide([ids["Friend 001"]], "remove", NOW)
    assert run(config, "report") == EXIT_OK
    out = capsys.readouterr().out
    assert "1 superseded manifest" in out and "decisions changed" not in out
    assert run(config, "report", "--all") == EXIT_OK
    out = capsys.readouterr().out
    assert "not executable" in out and "decisions changed" in out
