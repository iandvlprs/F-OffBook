"""execute/resume/reconcile CLI paths with the browser seam faked; no network."""

import builtins
import contextlib
import stat
from pathlib import Path
from typing import Any

import pytest

import f_offbook.cli as cli
from f_offbook.cli import main
from f_offbook.config import Config
from f_offbook.errors import EXIT_ERROR, EXIT_OK, EXIT_STOP_CONDITION, EXIT_USER_ABORT
from f_offbook.runner import InstanceLock
from f_offbook.store import Store
from test_execution import FakeDriver, named_dialogs, seed_execution, standard_probes, url
from test_review_app import NOW


def answer(monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    def fake_input(prompt: str = "") -> str:
        if text is None:
            raise EOFError
        return text

    monkeypatch.setattr(builtins, "input", fake_input)


def fake_browser(monkeypatch: pytest.MonkeyPatch, driver: Any) -> list[Any]:
    """Replace the browser session and driver factory used by the CLI."""
    monkeypatch.setattr(
        cli,
        "_open_verified_session",
        lambda config, key: (contextlib.nullcontext(), object()),
    )
    monkeypatch.setattr(cli, "PlaywrightRemovalDriver", lambda *a, **k: driver)
    return [driver]


def run(config: Config, *argv: str) -> int:
    return main(["--data-dir", str(config.data_dir), *argv])


def test_execute_full_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 2)
    store.close()
    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "2")
    assert run(config, "execute", str(mid)) == EXIT_OK
    out = capsys.readouterr().out
    assert "completed" in out and "verified_removed: 2" in out
    backups = list(config.backups_dir.glob("*.sqlite3"))
    assert len(backups) == 1 and stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    with Store(config.db_path) as check:
        assert all(
            a.state == "verified_removed" for a in check.attempts(check.latest_execution().id)
        )


def test_execute_refuses_digest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 1)
    store._conn.execute(
        "UPDATE manifest_target SET display_name = 'Tampered' WHERE manifest_id = ?", (mid,)
    )
    store.close()
    driver = FakeDriver(standard_probes(1))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "1")
    assert run(config, "execute", str(mid)) == EXIT_ERROR
    assert "digest mismatch" in capsys.readouterr().err
    assert not driver.calls  # never reached the browser


def test_execute_refuses_wrong_typed_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 2)
    store.close()
    driver = FakeDriver(standard_probes(2))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "3")
    assert run(config, "execute", str(mid)) == EXIT_USER_ABORT
    assert not driver.calls


def test_execute_refuses_stale_manifest_after_decision_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, eid, mid = seed_execution(tmp_path, 2)
    ids = {f.display_name: f.id for f in store.list_friends(store.latest_scan_id())}
    store.decide([ids["Friend 000"]], "keep", NOW)
    store.close()
    assert run(config, "execute", str(mid)) == EXIT_ERROR
    assert "decisions changed" in capsys.readouterr().err


def test_execute_stop_condition_exits_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 2)
    store.close()
    probes = standard_probes(2)
    from f_offbook.errors import StopCondition

    probes[url(1)] = StopCondition("checkpoint")
    driver = FakeDriver(probes, dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "2")
    assert run(config, "execute", str(mid)) == EXIT_STOP_CONDITION
    assert "stopped" in capsys.readouterr().out


def test_execute_refused_while_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 1)
    store.close()
    driver = FakeDriver(standard_probes(1))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "1")
    with InstanceLock(config.lock_path):
        assert run(config, "execute", str(mid)) == EXIT_ERROR
    assert "another f-offbook run is active" in capsys.readouterr().err


def test_resume_refuses_with_unresolved_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    (attempt,) = store.attempts(eid)
    store.set_attempt_state(attempt.id, "uncertain", NOW, reason="crashed")
    store.finish_execution(eid, "stopped", NOW, "crash")
    store.close()
    driver = FakeDriver(
        {
            url(0): standard_probes(1)[url(0)].__class__(
                url(0), "10000", "Friend 000", "profile", "unknown"
            )
        }
    )
    fake_browser(monkeypatch, driver)
    assert run(config, "resume") == EXIT_STOP_CONDITION
    assert "manual resolution" in capsys.readouterr().err


def test_resume_continues_pending_after_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, eid, mid = seed_execution(tmp_path, 2)
    attempts = store.attempts(eid)
    store.set_attempt_state(attempts[0].id, "uncertain", NOW, reason="crash mid-step")
    store.finish_execution(eid, "stopped", NOW, "crash")
    store.close()
    probes = {
        url(0): standard_probes(1)[url(0)].__class__(
            url(0), "10000", "Friend 000", "profile", "not_friends"
        ),
        url(1): standard_probes(2)[url(1)],
    }
    driver = FakeDriver(probes, dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    assert run(config, "resume") == EXIT_OK
    assert "completed" in capsys.readouterr().out
    with Store(config.db_path) as check:
        states = {a.ordinal: a.state for a in check.attempts(eid)}
        assert states == {0: "verified_removed", 1: "verified_removed"}


def test_reconcile_manual_resolve(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    (attempt,) = store.attempts(eid)
    key = attempt.friend_key
    store.set_attempt_state(attempt.id, "uncertain", NOW, reason="x")
    store.finish_execution(eid, "stopped", NOW, "crash")
    store.close()
    assert run(config, "reconcile", "--resolve", key, "skipped") == EXIT_OK
    assert "manual" in capsys.readouterr().out
    with Store(config.db_path) as check:
        (a,) = check.attempts(eid)
        assert a.state == "skipped" and a.reason == "manual resolution"


def test_reconcile_live_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    attempts = store.attempts(eid)
    store.set_attempt_state(attempts[0].id, "uncertain", NOW, reason="crash")
    store.set_attempt_state(attempts[1].id, "uncertain", NOW, reason="crash")
    store.finish_execution(eid, "stopped", NOW, "crash")
    store.close()
    probes = {
        url(0): standard_probes(1)[url(0)].__class__(
            url(0), "10000", "Friend 000", "profile", "not_friends"
        ),
        url(1): standard_probes(2)[url(1)].__class__(
            url(1), "10001", "Friend 001", "profile", "friends"
        ),
    }
    driver = FakeDriver(probes)
    fake_browser(monkeypatch, driver)
    assert run(config, "reconcile") == EXIT_OK
    out = capsys.readouterr().out
    assert "1 verified" in out and "1 failed" in out
    assert not [c for c in driver.calls if c[0] in ("dialog", "confirm")]


def test_report_shows_execution_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 1)
    store.close()
    driver = FakeDriver(standard_probes(1), dialogs=named_dialogs(1))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "1")
    run(config, "execute", str(mid))
    capsys.readouterr()
    assert run(config, "report") == EXIT_OK
    out = capsys.readouterr().out
    assert "status completed" in out
    assert "verified_removed" in out


def test_execute_no_arg_builds_approves_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from test_manifest import mark_remove, seed

    config, scan_id = seed(tmp_path, ended=dt.now(UTC))
    mark_remove(config, scan_id, [0, 1], now=dt.now(UTC))
    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "2")
    assert run(config, "execute") == EXIT_OK
    out = capsys.readouterr().out
    assert "2 friend(s) marked for removal" in out
    assert "Friend 000" in out and "Friend 001" in out
    assert "completed" in out and "verified_removed: 2" in out
    with Store(config.db_path) as store:
        (m,) = store.list_manifests()
        assert m.approved and m.target_count == 2


def test_execute_no_arg_reuses_same_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from test_manifest import mark_remove, seed

    config, scan_id = seed(tmp_path, ended=dt.now(UTC))
    mark_remove(config, scan_id, [0, 1], now=dt.now(UTC))
    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    # declined first run leaves an unapproved draft; the second run reuses it
    answer(monkeypatch, "9")
    assert run(config, "execute") == EXIT_USER_ABORT
    capsys.readouterr()
    answer(monkeypatch, "2")
    assert run(config, "execute") == EXIT_OK
    out = capsys.readouterr().out
    assert "manifest 1" in out
    with Store(config.db_path) as store:
        assert len(store.list_manifests()) == 1


def test_execute_after_all_removed_finds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from test_manifest import mark_remove, seed

    config, scan_id = seed(tmp_path, ended=dt.now(UTC))
    mark_remove(config, scan_id, [0], now=dt.now(UTC))
    driver = FakeDriver(standard_probes(1), dialogs=named_dialogs(1))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "1")
    assert run(config, "execute") == EXIT_OK
    capsys.readouterr()
    # the removed friend's row is gone, so nothing is marked Remove anymore
    assert run(config, "execute") == EXIT_ERROR
    assert "marked Remove" in capsys.readouterr().err


def test_execute_no_arg_without_remove_marks_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from test_manifest import seed

    config, _ = seed(tmp_path, ended=dt.now(UTC))
    assert run(config, "execute") == EXIT_ERROR
    assert "marked Remove" in capsys.readouterr().err


def test_execute_no_arg_wrong_count_leaves_unapproved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from test_manifest import mark_remove, seed

    config, scan_id = seed(tmp_path, ended=dt.now(UTC))
    mark_remove(config, scan_id, [0, 1], now=dt.now(UTC))
    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "9")
    assert run(config, "execute") == EXIT_USER_ABORT
    assert not driver.calls
    with Store(config.db_path) as store:
        (m,) = store.list_manifests()
        assert not m.approved


def test_execute_explicit_id_on_unapproved_manifest_approves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 1, approve=False)
    store.close()
    driver = FakeDriver(standard_probes(1), dialogs=named_dialogs(1))
    fake_browser(monkeypatch, driver)
    answer(monkeypatch, "1")
    assert run(config, "execute", str(mid)) == EXIT_OK
    with Store(config.db_path) as check:
        m = check.get_manifest(mid)
        assert m.approved and m.approval_method == "cli-typed-count"


def test_execute_resolve_ids_flag_calls_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    from test_manifest import mark_remove, seed

    config, scan_id = seed(tmp_path, ended=dt.now(UTC))
    mark_remove(config, scan_id, [0, 1], now=dt.now(UTC))
    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2))
    fake_browser(monkeypatch, driver)
    seen = []
    monkeypatch.setattr(cli, "_resolve_numeric_ids", lambda c, t: (seen.append(len(t)), t)[1])
    answer(monkeypatch, "2")
    assert run(config, "execute", "--resolve-ids") == EXIT_OK
    assert seen == [2]


def test_execute_resolve_ids_ignored_for_existing_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 1)
    store.close()
    driver = FakeDriver(standard_probes(1), dialogs=named_dialogs(1))
    fake_browser(monkeypatch, driver)
    called = []
    monkeypatch.setattr(cli, "_resolve_numeric_ids", lambda c, t: called.append(1) or t)
    answer(monkeypatch, "1")
    assert run(config, "execute", str(mid), "--resolve-ids") == EXIT_OK
    assert not called


def test_reconcile_manual_resolve_drops_friend_row(tmp_path: Path, capsys: Any) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    (attempt,) = store.attempts(eid)
    key = attempt.friend_key
    store.set_attempt_state(attempt.id, "uncertain", NOW, reason="x")
    store.finish_execution(eid, "stopped", NOW, "crash")
    store.close()
    assert run(config, "reconcile", "--resolve", key, "verified_removed") == EXIT_OK
    with Store(config.db_path) as check:
        assert check.list_friends(check.latest_scan_id()) == []


def test_scan_wipes_database_at_start_even_if_it_then_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, _ = seed_execution(tmp_path, 2)
    store.close()

    def boom(_config: Config) -> Any:
        raise cli.FOffBookError("browser unavailable")

    monkeypatch.setattr(cli, "open_session", boom)
    assert run(config, "scan") == EXIT_ERROR
    assert "all previous records deleted" in capsys.readouterr().out
    with Store(config.db_path) as check:
        assert check.latest_scan_id() is None
    backups = list(config.backups_dir.glob("*.sqlite3"))
    assert len(backups) == 1
    import sqlite3

    assert sqlite3.connect(backups[0]).execute("SELECT COUNT(*) FROM scan").fetchone()[0] == 1
