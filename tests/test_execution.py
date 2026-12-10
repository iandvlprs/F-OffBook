"""Execution runner tests: every path driven by a scripted fake driver, no network."""

import sqlite3
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from f_offbook.config import Config
from f_offbook.errors import StepFailed, StopCondition
from f_offbook.manifest import canonical_payload, manifest_digest, plan_targets
from f_offbook.probes import DialogProbe, ProfileProbe
from f_offbook.runner import (
    TROUBLE_LIMIT,
    reconcile_execution,
    run_execution,
)
from f_offbook.store import Store
from test_review_app import NOW, make_config, rec

FAST = 0.01  # min_delay_s in tests


def probe(
    url: str,
    *,
    nid: str | None = "1",
    name: str | None = "Friend 000",
    state: str = "profile",
    relationship: str = "friends",
) -> ProfileProbe:
    return ProfileProbe(url, nid, name, state, relationship)


class FakeDriver:
    """Scripted RemovalDriver. `on_confirm` lets tests observe DB state at click time."""

    def __init__(
        self,
        probes: dict[str, ProfileProbe | Exception],
        *,
        dialogs: dict[str, DialogProbe | Exception] | None = None,
        recheck: dict[str, str] | None = None,
        on_confirm: Callable[[str], None] | None = None,
    ) -> None:
        self.probes = probes
        self.dialogs = dialogs or {}
        self.recheck = recheck or {}
        self.on_confirm = on_confirm
        self.calls: list[tuple[str, str]] = []
        self._url = ""

    def probe(self, canonical_url: str) -> ProfileProbe:
        self._url = canonical_url
        self.calls.append(("probe", canonical_url))
        found = self.probes.get(canonical_url)
        if found is None:
            raise AssertionError(f"unscripted probe: {canonical_url}")
        if isinstance(found, Exception):
            raise found
        return found

    def open_unfriend_dialog(self) -> DialogProbe:
        self.calls.append(("dialog", self._url))
        found = self.dialogs.get(self._url, DialogProbe("Unfriend this person?", True, True))
        if isinstance(found, Exception):
            raise found
        return found

    def confirm_unfriend(self) -> None:
        self.calls.append(("confirm", self._url))
        if self.on_confirm:
            self.on_confirm(self._url)

    def recheck_relationship(self) -> str:
        self.calls.append(("recheck", self._url))
        return self.recheck.get(self._url, "not_friends")


def url(i: int) -> str:
    return f"https://www.facebook.com/profile.php?id={10000 + i}"


def seed_execution(
    tmp_path: Path,
    n: int,
    *,
    approve: bool = True,
    min_delay: float = FAST,
    batch_cap: int = 20,
    session_cap: int | None = None,
) -> tuple[Config, Store, int, int]:
    """Scan + remove-marks + approved manifest + execution row. Returns store (open)."""
    config = make_config(tmp_path)
    config = Config(
        **{
            **config.__dict__,
            "min_delay_s": min_delay,
            "batch_cap": batch_cap,
            "session_cap": session_cap,
        }
    )
    store = Store(config.db_path)
    records = [rec(i) for i in range(n)]
    scan_now = datetime.now(UTC)  # fresh in real time so manifests pass the age check
    scan_id = store.save_scan(
        "id:99999",
        records,
        status="complete",
        displayed_count=n,
        warnings=[],
        started_at=scan_now,
        ended_at=scan_now,
    )
    ids = {f.display_name: f.id for f in store.list_friends(scan_id)}
    store.decide([r for r in ids.values()], "remove", NOW)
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
    eid = store.create_execution(mid, NOW)
    return config, store, eid, mid


def standard_probes(n: int) -> dict[str, ProfileProbe]:
    return {url(i): probe(url(i), nid=str(10000 + i), name=f"Friend {i:03d}") for i in range(n)}


def named_dialogs(n: int) -> dict[str, DialogProbe]:
    return {
        url(i): DialogProbe(f"Remove Friend {i:03d} as your friend?", True, True) for i in range(n)
    }


def test_all_targets_verified_removed(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3)
    driver = FakeDriver(standard_probes(3), dialogs=named_dialogs(3))
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    assert result.counts == {"verified_removed": 3}
    assert [a.state for a in store.attempts(eid)] == ["verified_removed"] * 3
    methods = [m for m, _ in driver.calls]
    assert methods.count("confirm") == 3
    store.close()


def test_in_progress_committed_before_the_click(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    observed: list[str] = []

    def at_click(clicked_url: str) -> None:
        with sqlite3.connect(config.db_path) as conn:
            observed.append(conn.execute("SELECT state FROM attempt").fetchone()[0])

    driver = FakeDriver(
        {url(0): probe(url(0), nid="10000")}, dialogs=named_dialogs(1), on_confirm=at_click
    )
    run_execution(store, eid, driver, config)
    assert observed == ["in_progress"]
    store.close()


def test_no_retry_and_no_parallel_calls(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    probes = standard_probes(2)
    recheck = {url(0): "friends", url(1): "not_friends"}
    driver = FakeDriver(probes, dialogs=named_dialogs(2), recheck=recheck)
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    attempts = {a.ordinal: a for a in store.attempts(eid)}
    assert attempts[0].state == "failed" and attempts[1].state == "verified_removed"
    # each target probed exactly once; failed target never revisited
    assert [u for m, u in driver.calls if m == "probe"].count(url(0)) == 1
    store.close()


def test_already_absent_skips_the_click(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    driver = FakeDriver({url(0): probe(url(0), nid="10000", relationship="not_friends")})
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    assert result.counts == {"already_absent": 1}
    assert not [c for c in driver.calls if c[0] == "confirm"]
    store.close()


@pytest.mark.parametrize("state", ["deactivated", "memorialized", "unavailable"])
def test_dead_profiles_are_skipped_without_guessing(tmp_path: Path, state: str) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    driver = FakeDriver(
        {url(0): probe(url(0), nid=None, name=None, state=state, relationship="unknown")}
    )
    result = run_execution(store, eid, driver, config)
    assert result.counts == {"skipped": 1}
    (attempt,) = store.attempts(eid)
    assert attempt.state == "skipped" and state in (attempt.reason or "")
    assert not [c for c in driver.calls if c[0] == "confirm"]
    store.close()


def test_numeric_id_mismatch_skips(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    driver = FakeDriver({url(0): probe(url(0), nid="999999999", name="Friend 000")})
    run_execution(store, eid, driver, config)
    (attempt,) = store.attempts(eid)
    assert attempt.state == "skipped" and "identity mismatch" in (attempt.reason or "")
    assert not [c for c in driver.calls if c[0] == "confirm"]
    store.close()


def test_redirected_url_skips(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    other = "https://www.facebook.com/someone.else"
    driver = FakeDriver({url(0): probe(other, nid="10000", name="Friend 000")})
    # the page resolved to a different canonical URL than the manifest target's
    run_execution(store, eid, driver, config)
    (attempt,) = store.attempts(eid)
    assert attempt.state == "skipped" and "redirected" in (attempt.reason or "")
    store.close()


def test_page_heading_differing_from_stored_name_does_not_halt(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    probes = standard_probes(2)
    probes[url(0)] = probe(url(0), nid="10000", name="Notifications")
    driver = FakeDriver(probes, dialogs=named_dialogs(2))
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    assert {a.state for a in store.attempts(eid)} == {"verified_removed"}
    store.close()


def test_unknown_relationship_is_skipped_and_the_run_goes_on(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    probes = standard_probes(2)
    probes[url(0)] = probe(url(0), nid="10000", relationship="unknown")  # e.g. an organisation
    driver = FakeDriver(probes, dialogs=named_dialogs(2))
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    attempts = {a.ordinal: a for a in store.attempts(eid)}
    assert attempts[0].state == "skipped" and "organisation" in (attempts[0].reason or "")
    assert attempts[1].state == "verified_removed"
    assert [c for c in driver.calls if c[0] == "confirm"] == [("confirm", url(1))]
    store.close()


def test_many_unprocessable_targets_in_a_row_stop_the_tab(tmp_path: Path) -> None:
    n = TROUBLE_LIMIT + 2
    config, store, eid, _ = seed_execution(tmp_path, n)
    probes = {u: probe(u, nid=u[-5:], relationship="unknown") for u in (url(i) for i in range(n))}
    result = run_execution(store, eid, FakeDriver(probes), config)
    assert result.status == "stopped" and "could not be processed" in (result.reason or "")
    assert list(a.state for a in store.attempts(eid)).count("pending") == 2
    store.close()


def test_a_success_resets_the_unprocessable_streak(tmp_path: Path) -> None:
    n = 2 * TROUBLE_LIMIT
    config, store, eid, _ = seed_execution(tmp_path, n)
    probes = standard_probes(n)
    for i in range(n):
        if i % TROUBLE_LIMIT != TROUBLE_LIMIT - 1:
            probes[url(i)] = probe(url(i), nid=str(10000 + i), relationship="unknown")
    result = run_execution(store, eid, FakeDriver(probes, dialogs=named_dialogs(n)), config)
    assert result.status == "completed"
    store.close()


def test_page_load_failure_skips_that_target_only(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    probes: dict[str, ProfileProbe | Exception] = dict(standard_probes(2))
    probes[url(0)] = StepFailed("page did not load: Timeout 30000ms exceeded.")
    result = run_execution(store, eid, FakeDriver(probes, dialogs=named_dialogs(2)), config)
    assert result.status == "completed"
    attempts = {a.ordinal: a for a in store.attempts(eid)}
    assert attempts[0].state == "skipped" and "did not load" in (attempts[0].reason or "")
    assert attempts[1].state == "verified_removed"
    store.close()


def test_menu_failure_skips_that_target_only(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    dialogs: dict[str, DialogProbe | Exception] = dict(named_dialogs(2))
    dialogs[url(0)] = StepFailed("'Unfriend' menu item did not appear")
    result = run_execution(store, eid, FakeDriver(standard_probes(2), dialogs=dialogs), config)
    assert result.status == "completed"
    attempts = {a.ordinal: a for a in store.attempts(eid)}
    assert attempts[0].state == "skipped" and attempts[1].state == "verified_removed"
    store.close()


def test_dialog_without_confirm_control_is_skipped(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    driver = FakeDriver(
        {url(0): probe(url(0), nid="10000")},
        dialogs={url(0): DialogProbe("Are you sure?", has_confirm=False, has_cancel=True)},
    )
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    (attempt,) = store.attempts(eid)
    assert attempt.state == "skipped"
    assert not [c for c in driver.calls if c[0] == "confirm"]
    store.close()


def test_failed_confirm_click_is_uncertain_and_the_run_goes_on(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)

    def click(target: str) -> None:
        if target == url(0):
            raise StepFailed("could not click Confirm: Timeout 10000ms exceeded.")

    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2), on_confirm=click)
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    attempts = {a.ordinal: a for a in store.attempts(eid)}
    assert attempts[0].state == "uncertain" and "could not click" in (attempts[0].reason or "")
    assert attempts[1].state == "verified_removed"
    store.close()


def test_dialog_not_naming_target_does_not_halt(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    driver = FakeDriver(
        {url(0): probe(url(0), nid="10000")},
        dialogs={url(0): DialogProbe("Remove someone else?", True, True)},
    )
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    (attempt,) = store.attempts(eid)
    assert attempt.state == "verified_removed"
    store.close()


def test_error_during_confirm_leaves_uncertain(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)

    def explode(_: str) -> None:
        raise StopCondition("checkpoint appeared")

    driver = FakeDriver(
        {url(0): probe(url(0), nid="10000")},
        dialogs=named_dialogs(1),
        on_confirm=explode,
    )
    result = run_execution(store, eid, driver, config)
    assert result.status == "stopped" and "checkpoint" in (result.reason or "")
    (attempt,) = store.attempts(eid)
    assert attempt.state == "uncertain"
    store.close()


def test_crash_leaves_in_progress_then_settle_marks_uncertain(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    (attempt,) = store.attempts(eid)
    store.set_attempt_state(attempt.id, "in_progress", NOW, start=True, reason="confirming")
    settled = store.settle_stale_attempts(NOW)
    assert settled == 1
    (attempt,) = store.attempts(eid)
    assert attempt.state == "uncertain"
    assert store.get_execution(eid).status == "stopped"
    store.close()


def test_batch_cap_pauses_for_checkpoint(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3, batch_cap=2)
    driver = FakeDriver(standard_probes(3), dialogs=named_dialogs(3))
    result = run_execution(store, eid, driver, config)
    assert result.status == "paused" and "batch cap" in (result.reason or "")
    assert result.counts.get("verified_removed") == 2
    assert result.counts.get("pending") == 1
    store.close()


def test_session_cap_stops(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3, session_cap=1)
    driver = FakeDriver(standard_probes(3), dialogs=named_dialogs(3))
    result = run_execution(store, eid, driver, config)
    assert result.status == "stopped" and "session cap" in (result.reason or "")
    assert result.counts.get("verified_removed") == 1
    store.close()


def test_stop_flag_prevents_the_next_removal(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3)
    seen: list[str] = []

    def stop_after_first(_: str) -> None:
        if not seen:
            store.set_flag("run_control", "stop")
        seen.append("x")

    driver = FakeDriver(standard_probes(3), dialogs=named_dialogs(3), on_confirm=stop_after_first)
    result = run_execution(store, eid, driver, config)
    assert result.status == "stopped"
    assert result.counts.get("verified_removed") == 1
    assert result.counts.get("pending") == 2
    assert [c for c in driver.calls if c[0] == "confirm"].__len__() == 1
    store.close()


def test_pause_flag_pauses(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3)
    fired: list[str] = []

    def pause_after_first(_: str) -> None:
        if not fired:
            store.set_flag("run_control", "pause")
        fired.append("x")

    driver = FakeDriver(standard_probes(3), dialogs=named_dialogs(3), on_confirm=pause_after_first)
    result = run_execution(store, eid, driver, config)
    assert result.status == "paused"
    assert result.counts.get("pending") == 2
    store.close()


def test_unverifiable_outcome_is_uncertain_and_the_run_goes_on(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    driver = FakeDriver(standard_probes(2), dialogs=named_dialogs(2), recheck={url(0): "unknown"})
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    attempts = {a.ordinal: a for a in store.attempts(eid)}
    assert attempts[0].state == "uncertain"
    assert attempts[1].state == "verified_removed"
    store.close()


@pytest.mark.parametrize("kind", ["liked", "following"])
def test_page_or_organisation_is_unliked_or_unfollowed(tmp_path: Path, kind: str) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    probes = standard_probes(2)
    probes[url(0)] = probe(url(0), nid="10000", relationship=kind)
    driver = FakeDriver(probes, dialogs=named_dialogs(2))
    result = run_execution(store, eid, driver, config)
    assert result.status == "completed"
    assert {a.state for a in store.attempts(eid)} == {"verified_removed"}
    assert ("confirm", url(0)) in driver.calls
    store.close()


def test_reconcile_treats_a_still_liked_page_as_failed(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    (attempt,) = store.attempts(eid)
    store.set_attempt_state(attempt.id, "uncertain", NOW, reason="x")
    driver = FakeDriver({url(0): probe(url(0), nid="10000", relationship="following")})
    assert reconcile_execution(store, eid, driver)["failed"] == 1
    store.close()


def test_reconcile_classifies_live_state(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3)
    attempts = store.attempts(eid)
    store.set_attempt_state(attempts[0].id, "uncertain", NOW, reason="x")
    store.set_attempt_state(attempts[1].id, "failed", NOW, reason="x")
    store.set_attempt_state(attempts[2].id, "uncertain", NOW, reason="x")
    probes = {
        url(0): probe(url(0), nid="10000", relationship="not_friends"),
        url(1): probe(url(1), nid="10001", relationship="friends"),
        url(2): probe(url(2), nid="10002", relationship="unknown"),
    }
    driver = FakeDriver(probes)
    updated = reconcile_execution(store, eid, driver)
    assert updated == {"verified_removed": 1, "failed": 1, "still_uncertain": 1}
    states = {a.ordinal: a.state for a in store.attempts(eid)}
    assert states == {0: "verified_removed", 1: "failed", 2: "uncertain"}
    # reconciliation never touches the menu or confirm
    assert not [c for c in driver.calls if c[0] in ("dialog", "confirm")]
    store.close()


def test_backup_creates_0600_copy(tmp_path: Path) -> None:
    config, store, _, _ = seed_execution(tmp_path, 1)
    backup = store.backup(config.backups_dir, NOW)
    assert backup.exists() and stat.S_IMODE(backup.stat().st_mode) == 0o600
    with sqlite3.connect(backup) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scan").fetchone()[0] == 1
    store.close()


def test_control_flags_round_trip(tmp_path: Path) -> None:
    config, store, _, _ = seed_execution(tmp_path, 1)
    assert store.get_flag("run_control") is None
    store.set_flag("run_control", "pause")
    assert store.get_flag("run_control") == "pause"
    store.set_flag("run_control", "")
    assert store.get_flag("run_control") == ""
    store.close()


def test_sigint_sets_stop_flag_and_original_handler_restored(tmp_path: Path) -> None:
    import os
    import signal

    from f_offbook.runner import RunControl

    config, store, _, _ = seed_execution(tmp_path, 1)
    previous = signal.getsignal(signal.SIGINT)
    control = RunControl(store)
    control.install()
    try:
        os.kill(os.getpid(), signal.SIGINT)
        assert control.requested() == "stop"
    finally:
        control.restore()
    assert signal.getsignal(signal.SIGINT) == previous
    store.close()


def test_verified_removed_drops_the_friend_row(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 3)
    driver = FakeDriver(standard_probes(3), dialogs=named_dialogs(3))
    run_execution(store, eid, driver, config)
    assert store.list_friends(store.latest_scan_id()) == []
    # the audit trail is untouched
    assert {a.state for a in store.attempts(eid)} == {"verified_removed"}
    store.close()


def test_already_absent_drops_the_friend_row(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    driver = FakeDriver({url(0): probe(url(0), nid="10000", relationship="not_friends")})
    run_execution(store, eid, driver, config)
    assert store.list_friends(store.latest_scan_id()) == []
    store.close()


def test_failed_and_skipped_keep_the_friend_row(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)
    probes = {
        url(0): probe(url(0), nid="10000"),
        url(1): probe(url(1), nid=None, name=None, state="deactivated", relationship="unknown"),
    }
    driver = FakeDriver(
        probes,
        dialogs={url(0): DialogProbe("Remove Friend 000 as your friend?", True, True)},
        recheck={url(0): "friends"},
    )
    run_execution(store, eid, driver, config)
    remaining = {f.display_name for f in store.list_friends(store.latest_scan_id())}
    assert remaining == {"Friend 000", "Friend 001"}
    store.close()


def test_reconcile_drops_reclassified_friend_rows(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 1)
    (attempt,) = store.attempts(eid)
    store.set_attempt_state(attempt.id, "uncertain", NOW, reason="crash")
    driver = FakeDriver({url(0): probe(url(0), nid="10000", relationship="not_friends")})
    reconcile_execution(store, eid, driver)
    assert store.list_friends(store.latest_scan_id()) == []
    store.close()
