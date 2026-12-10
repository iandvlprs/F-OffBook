"""Single-worker execution, instance lock, pacing, checkpointing and reconciliation.

Everything Facebook-facing goes through the RemovalDriver protocol so the safety
state machine is fully testable offline. The runner never retries a destructive
step and treats every ambiguity as a stop condition.
"""

from __future__ import annotations

import fcntl
import os
import queue
import signal
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType, TracebackType
from typing import Protocol, Self

from .config import FILE_MODE, Config
from .errors import InstanceLocked, StepFailed, StopCondition
from .probes import DialogProbe, ProfileProbe
from .store import AttemptRow, Store

# -- Attempt outcomes ---------------------------------------------------------

PENDING = "pending"
POLL_S = 0.2
TROUBLE_LIMIT = 10  # consecutive unprocessable targets in one tab before it stops
NOT_A_PERSON = "no Friends / Add friend control (a page, organisation or unusual profile)"
IN_PROGRESS = "in_progress"
VERIFIED_REMOVED = "verified_removed"
ALREADY_ABSENT = "already_absent"
GONE_STATES = (VERIFIED_REMOVED, ALREADY_ABSENT)
FAILED = "failed"
SKIPPED = "skipped"
UNCERTAIN = "uncertain"
TERMINAL_STATES = (VERIFIED_REMOVED, ALREADY_ABSENT, FAILED, SKIPPED)
UNRESOLVED_STATES = (IN_PROGRESS, UNCERTAIN)


class InstanceLock:
    """Exclusive, non-blocking filesystem lock; the OS drops it if the process dies."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> Self:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise InstanceLocked(
                "another f-offbook run is active (instance lock is held); wait for it to finish"
            ) from exc
        os.fchmod(fd, FILE_MODE)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


# -- Driver protocol ----------------------------------------------------------


class RemovalDriver(Protocol):
    """Facebook operations the runner needs. Implementations may raise StopCondition."""

    def probe(self, canonical_url: str) -> ProfileProbe:
        """Navigate to the profile read-only and classify it."""
        ...

    def open_unfriend_dialog(self) -> DialogProbe:
        """Open the Friends menu and click Unfriend; return the dialog without confirming."""
        ...

    def confirm_unfriend(self) -> None:
        """The destructive click."""
        ...

    def recheck_relationship(self) -> str:
        """'friends' | 'not_friends' | 'unknown' after the click (re-reads the page)."""
        ...


# -- Stop/pause control --------------------------------------------------------


class RunControl:
    """Stop sources: SIGINT/SIGTERM and the `control_flag` table (set by the UI)."""

    def __init__(self, store: Store, *, inline: bool = True) -> None:
        self._store = store
        self._inline = inline  # False: only the coordinator thread reads the DB (poll())
        self._signal_stop = False
        self._signal_pause = False
        self._latched: str | None = None
        self._previous: dict[int, object] = {}

    def install(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            self._previous[sig] = signal.signal(sig, self._on_signal)

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        self._signal_stop = True

    def restore(self) -> None:
        for sig, previous in self._previous.items():
            signal.signal(sig, previous)  # type: ignore[arg-type]
        self._previous.clear()

    def latch(self, request: str) -> None:
        """Make a stop/pause request visible to every worker (stop outranks pause)."""
        if self._latched != "stop":
            self._latched = request

    def poll(self) -> None:
        """Read the DB flag and latch it so every worker sees it, not just the first reader."""
        flag = self._store.get_flag("run_control")
        if flag in ("stop", "pause"):
            self._store.set_flag("run_control", "")
            self.latch(flag)

    def requested(self) -> str | None:
        """'stop' | 'pause' | None — checks signals first, then the DB flag."""
        if self._signal_stop:
            return "stop"
        if self._latched:
            return self._latched
        if self._signal_pause:
            return "pause"
        if self._inline:
            self.poll()
        return self._latched

    def sleep(self, seconds: float) -> str | None:
        """Fixed delay, sliced so a stop request is honoured within ~0.5 s."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            request = self.requested()
            if request:
                return request
            time.sleep(min(0.5, deadline - time.monotonic()))
        return None


# -- Execution loop ------------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    execution_id: int
    status: str  # completed | stopped | paused | failed
    reason: str | None
    counts: dict[str, int]


def _finish(store: Store, execution_id: int, status: str, reason: str | None) -> RunResult:
    store.finish_execution(execution_id, status, datetime.now(UTC), reason)
    counts: dict[str, int] = {}
    for attempt in store.attempts(execution_id):
        counts[attempt.state] = counts.get(attempt.state, 0) + 1
    return RunResult(execution_id, status, reason, counts)


def _classify_probe(attempt: AttemptRow, probe: ProfileProbe) -> tuple[str, str | None] | None:
    """Map a profile probe to (state, reason), or None meaning 'proceed to removal'.

    Identity rule (spec section 5): numeric ID must match when the manifest has one;
    lacking one, the canonical username URL must match. The page's display name is
    not compared (the heading locator can read unrelated headings), nor is the name in
    the confirmation dialog; identity rests on the numeric ID / canonical URL.
    """
    if probe.state in ("deactivated", "memorialized", "unavailable"):
        return (SKIPPED, f"profile is {probe.state}")
    if attempt.expected_platform_id:
        if probe.numeric_id is not None and probe.numeric_id != attempt.expected_platform_id:
            return (SKIPPED, "identity mismatch: page resolved to a different numeric ID")
        if probe.canonical_url != attempt.canonical_url:
            return (SKIPPED, "redirected: profile URL no longer resolves to this target")
    else:
        if probe.canonical_url != attempt.canonical_url:
            return (SKIPPED, "redirected: profile URL no longer resolves to this target")
    if probe.relationship == "not_friends":
        return (ALREADY_ABSENT, "relationship is already 'Add friend'")
    if probe.relationship == "unknown":
        return (SKIPPED, NOT_A_PERSON)
    return None


@dataclass(frozen=True)
class _Outcome:
    status: str  # completed | stopped | paused | failed
    reason: str | None


def _requested_outcome(request: str) -> _Outcome:
    return _Outcome("paused" if request == "pause" else "stopped", f"user requested {request}")


class _Budget:
    """Batch and session caps shared by every tab; reserved atomically before each click."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._done = 0
        self._inflight = 0

    def _exhausted(self) -> _Outcome | None:
        used = self._done + self._inflight
        if used >= self._config.batch_cap:
            return _Outcome(
                "paused", f"batch cap {self._config.batch_cap} reached; review and resume"
            )
        if self._config.session_cap is not None and used >= self._config.session_cap:
            return _Outcome("stopped", f"session cap {self._config.session_cap} reached")
        return None

    def exhausted(self) -> _Outcome | None:
        with self._lock:
            return self._exhausted()

    def reserve(self) -> _Outcome | None:
        """None if one more removal may start (and is now counted), else the stop outcome."""
        with self._lock:
            capped = self._exhausted()
            if capped is None:
                self._inflight += 1
            return capped

    def release(self) -> None:
        with self._lock:
            self._inflight -= 1
            self._done += 1


def _work(
    store: Store,
    execution_id: int,
    driver: RemovalDriver,
    config: Config,
    control: RunControl,
    claim: Callable[[], AttemptRow | None],
    budget: _Budget,
    now: Callable[[], datetime],
) -> _Outcome:
    """One tab's loop: claim a pending attempt, probe, unfriend, verify. Never retries.

    Ordering guarantees (spec section 6): the in_progress state is committed
    *before* the destructive click; ambiguity anywhere yields a stop, not a guess.
    """
    trouble = 0  # consecutive targets this tab could not process (drift/outage detector)

    def troubled() -> _Outcome | None:
        if trouble < TROUBLE_LIMIT:
            return None
        return _Outcome(
            "stopped",
            f"{trouble} targets in a row could not be processed; the page layout may have changed",
        )

    try:
        first_action = True
        while (attempt := claim()) is not None:
            request = control.requested()
            if request:
                return _requested_outcome(request)
            capped = budget.exhausted()
            if capped:
                return capped
            if not first_action:
                request = control.sleep(config.min_delay_s)
                if request:
                    return _requested_outcome(request)
            first_action = False

            try:
                probe = driver.probe(attempt.canonical_url)  # raises StopCondition
            except StepFailed as exc:
                store.set_attempt_state(attempt.id, SKIPPED, now(), reason=str(exc))
                trouble += 1
                if stop := troubled():
                    return stop
                continue
            outcome = _classify_probe(attempt, probe)
            if outcome is not None:
                state, reason = outcome
                store.set_attempt_state(attempt.id, state, now(), reason=reason)
                if state in GONE_STATES:
                    store.remove_friend_records(attempt.friend_key)
                trouble = trouble + 1 if reason == NOT_A_PERSON else 0
                if stop := troubled():
                    return stop
                continue

            try:
                dialog = driver.open_unfriend_dialog()  # raises StopCondition
            except StepFailed as exc:
                store.set_attempt_state(attempt.id, SKIPPED, now(), reason=str(exc))
                trouble += 1
                if stop := troubled():
                    return stop
                continue
            if not dialog.has_confirm:
                store.set_attempt_state(
                    attempt.id,
                    SKIPPED,
                    now(),
                    reason="confirmation dialog lacked the expected confirm control",
                    evidence=dialog.text[:200],
                )
                trouble += 1
                if stop := troubled():
                    return stop
                continue
            request = control.requested()
            if request:
                return _requested_outcome(request)
            capped = budget.reserve()
            if capped:
                return capped

            relationship: str | None = None
            try:
                # Persist in_progress BEFORE the destructive click — a crash here must
                # leave an 'uncertain' trail, not a silent removal.
                store.set_attempt_state(
                    attempt.id, IN_PROGRESS, now(), start=True, reason="confirming unfriend"
                )
                try:
                    driver.confirm_unfriend()
                except StopCondition:
                    store.set_attempt_state(
                        attempt.id, UNCERTAIN, now(), reason="error during confirm click"
                    )
                    raise
                except StepFailed as exc:
                    store.set_attempt_state(attempt.id, UNCERTAIN, now(), reason=str(exc))
                else:
                    relationship = driver.recheck_relationship()
            finally:
                budget.release()
            if relationship == "not_friends":
                store.set_attempt_state(
                    attempt.id,
                    VERIFIED_REMOVED,
                    now(),
                    evidence="control shows 'Add friend', Like or Follow after confirmation",
                )
                store.remove_friend_records(attempt.friend_key)
                trouble = 0
            elif relationship == "friends":
                store.set_attempt_state(
                    attempt.id,
                    FAILED,
                    now(),
                    reason="relationship still 'Friends' after confirmation",
                )
                trouble = 0
            else:
                if relationship is not None:
                    store.set_attempt_state(
                        attempt.id, UNCERTAIN, now(), reason="post-click relationship unknown"
                    )
                trouble += 1
                if stop := troubled():
                    return stop
        return _Outcome("completed", None)
    except StopCondition as exc:
        return _Outcome("stopped", str(exc))


def run_execution(
    store: Store,
    execution_id: int,
    driver: RemovalDriver,
    config: Config,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunResult:
    """Drive one execution row to a terminal status with a single tab."""
    control = RunControl(store)
    control.install()
    try:
        pending = iter(store.attempts(execution_id, [PENDING]))
        outcome = _work(
            store,
            execution_id,
            driver,
            config,
            control,
            lambda: next(pending, None),
            _Budget(config),
            now,
        )
        return _finish(store, execution_id, outcome.status, outcome.reason)
    finally:
        control.restore()


def _merge_outcomes(outcomes: Sequence[_Outcome]) -> _Outcome:
    problems = [o for o in outcomes if o.status != "completed"]
    if not problems:
        return _Outcome("completed", None)
    statuses = {o.status for o in problems}
    status = "failed" if "failed" in statuses else "stopped" if "stopped" in statuses else "paused"
    reasons = dict.fromkeys(o.reason for o in problems if o.reason)
    return _Outcome(status, "; ".join(reasons) or None)


def run_execution_parallel(
    config: Config,
    execution_id: int,
    open_driver: Callable[[], AbstractContextManager[RemovalDriver]],
    windows: int,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RunResult:
    """Drive one execution with `windows` tabs, each in its own thread, store and driver.

    Tabs share one work queue (every attempt is claimed once) and one batch/session cap;
    min_delay_s applies per tab. A stop condition ends only the tab that hit it; a user
    stop/pause (UI flag, SIGINT/SIGTERM) or an unexpected error ends every tab before its
    next removal. in_progress is still committed before every click.
    """
    with Store(config.db_path) as coordinator_store:
        control = RunControl(coordinator_store, inline=False)
        control.install()
        try:
            claims: queue.Queue[AttemptRow] = queue.Queue()
            for attempt in coordinator_store.attempts(execution_id, [PENDING]):
                claims.put(attempt)

            def claim() -> AttemptRow | None:
                try:
                    return claims.get_nowait()
                except queue.Empty:
                    return None

            budget = _Budget(config)
            outcomes: list[_Outcome] = []

            def tab() -> None:
                try:
                    with Store(config.db_path) as store, open_driver() as driver:
                        outcome = _work(
                            store, execution_id, driver, config, control, claim, budget, now
                        )
                except StopCondition as exc:
                    outcome = _Outcome("stopped", str(exc))
                except Exception as exc:  # fail closed: halt every tab
                    control.latch("stop")
                    outcome = _Outcome("failed", f"unexpected error in a tab: {exc!r}")
                outcomes.append(outcome)

            threads = [
                threading.Thread(target=tab, name=f"removal-tab-{i + 1}", daemon=True)
                for i in range(windows)
            ]
            for thread in threads:
                thread.start()
            while any(thread.is_alive() for thread in threads):
                control.poll()
                time.sleep(POLL_S)
            merged = _merge_outcomes(outcomes)
            return _finish(coordinator_store, execution_id, merged.status, merged.reason)
        finally:
            control.restore()


def reconcile_execution(
    store: Store,
    execution_id: int,
    driver: RemovalDriver,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, int]:
    """Read-only revisit of unresolved attempts; never touches the Friends menu.

    not_friends → verified_removed (goal state verified); friends → failed;
    anything else stays uncertain for manual resolution.
    """
    updated = {"verified_removed": 0, "failed": 0, "still_uncertain": 0}
    for attempt in store.attempts(execution_id, [IN_PROGRESS, UNCERTAIN, FAILED]):
        probe = driver.probe(attempt.canonical_url)
        if probe.relationship == "not_friends":
            store.set_attempt_state(
                attempt.id,
                VERIFIED_REMOVED,
                now(),
                reason="reconciled",
                evidence="live relationship is 'Add friend'",
            )
            store.remove_friend_records(attempt.friend_key)
            updated["verified_removed"] += 1
        elif probe.relationship in ("friends", "liked", "following"):
            store.set_attempt_state(
                attempt.id,
                FAILED,
                now(),
                reason="reconciled: still friends, liked or followed",
            )
            updated["failed"] += 1
        else:
            updated["still_uncertain"] += 1
    return updated


def backup_database(db_path: Path, store: Store, backups_dir: Path, now: datetime) -> Path:
    return store.backup(backups_dir, now)
