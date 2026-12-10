"""Multi-tab execution: shared queue and caps, per-tab stops, user stop, CLI wiring; no network."""

import contextlib
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import f_offbook.cli as cli
from f_offbook.cli import main
from f_offbook.errors import EXIT_OK, EXIT_STOP_CONDITION, EXIT_USAGE, StopCondition
from f_offbook.probes import ProfileProbe
from f_offbook.runner import RemovalDriver, run_execution_parallel
from f_offbook.store import Store
from test_execution import FakeDriver, named_dialogs, seed_execution, standard_probes, url


class Tabs:
    """Driver factory: every tab (thread) gets its own FakeDriver, like real tabs get pages."""

    def __init__(
        self,
        n: int,
        *,
        probes: dict[str, ProfileProbe | Exception] | None = None,
        on_confirm: Callable[[str], None] | None = None,
    ) -> None:
        self.probes = probes if probes is not None else standard_probes(n)
        self.dialogs = named_dialogs(n)
        self.on_confirm = on_confirm
        self.drivers: list[FakeDriver] = []
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def open(self) -> Iterator[RemovalDriver]:
        driver = FakeDriver(self.probes, dialogs=self.dialogs, on_confirm=self.on_confirm)
        with self._lock:
            self.drivers.append(driver)
        yield driver

    def confirmed(self) -> list[str]:
        return [u for d in self.drivers for kind, u in d.calls if kind == "confirm"]


def states(store: Store, eid: int) -> dict[int, str]:
    return {a.ordinal: a.state for a in store.attempts(eid)}


def test_tabs_run_concurrently_and_each_target_is_removed_once(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 9)
    barrier = threading.Barrier(3, timeout=10)
    arrived = []

    def meet(_: str) -> None:
        if len(arrived) < 3:
            arrived.append(1)
            barrier.wait()  # only passes if three tabs are at the click at the same time

    tabs = Tabs(9, on_confirm=meet)
    result = run_execution_parallel(config, eid, tabs.open, 3)
    assert result.status == "completed"
    assert sorted(tabs.confirmed()) == sorted(url(i) for i in range(9))
    assert set(states(store, eid).values()) == {"verified_removed"}
    assert len(tabs.drivers) == 3
    store.close()


def test_stop_condition_ends_only_that_tab(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 6)
    probes: dict[str, ProfileProbe | Exception] = dict(standard_probes(6))
    probes[url(0)] = StopCondition("challenge page")
    tabs = Tabs(6, probes=probes)
    result = run_execution_parallel(config, eid, tabs.open, 3)
    assert result.status == "stopped" and "challenge page" in (result.reason or "")
    by_state = states(store, eid)
    assert by_state[0] == "pending"  # the claimed target was never touched
    assert all(by_state[i] == "verified_removed" for i in range(1, 6))
    store.close()


def test_batch_cap_is_shared_by_all_tabs(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 9, batch_cap=3)
    tabs = Tabs(9)
    result = run_execution_parallel(config, eid, tabs.open, 3)
    assert result.status == "paused"
    assert len(tabs.confirmed()) == 3
    assert list(states(store, eid).values()).count("pending") == 6
    store.close()


def test_session_cap_is_shared_by_all_tabs(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 9, session_cap=2)
    tabs = Tabs(9)
    result = run_execution_parallel(config, eid, tabs.open, 4)
    assert result.status == "stopped" and "session cap" in (result.reason or "")
    assert len(tabs.confirmed()) == 2
    store.close()


def test_user_stop_halts_every_tab(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 20, min_delay=0.3)
    flagged = []

    def request_stop(_: str) -> None:
        if not flagged:
            flagged.append(1)
            with Store(config.db_path) as other:
                other.set_flag("run_control", "stop")

    tabs = Tabs(20, on_confirm=request_stop)
    result = run_execution_parallel(config, eid, tabs.open, 3)
    assert result.status == "stopped" and "user requested stop" in (result.reason or "")
    assert list(states(store, eid).values()).count("pending") > 0
    store.close()


def test_unexpected_error_in_a_tab_halts_all_and_reports_failed(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 12, min_delay=0.3)
    probes: dict[str, ProfileProbe | Exception] = dict(standard_probes(12))
    probes[url(0)] = RuntimeError("boom")
    tabs = Tabs(12, probes=probes)
    result = run_execution_parallel(config, eid, tabs.open, 3)
    assert result.status == "failed" and "boom" in (result.reason or "")
    assert list(states(store, eid).values()).count("pending") > 0
    store.close()


def test_tab_that_cannot_open_is_a_stop_not_a_crash(tmp_path: Path) -> None:
    config, store, eid, _ = seed_execution(tmp_path, 2)

    @contextlib.contextmanager
    def broken() -> Iterator[RemovalDriver]:
        raise StopCondition("browser connection lost")
        yield  # pragma: no cover

    result = run_execution_parallel(config, eid, broken, 2)
    assert result.status == "stopped" and "browser connection lost" in (result.reason or "")
    assert set(states(store, eid).values()) == {"pending"}
    store.close()


def fake_shared_browser(monkeypatch: pytest.MonkeyPatch, tabs: Tabs) -> None:
    monkeypatch.setattr(
        cli,
        "_open_shared_verified_session",
        lambda config, key: (contextlib.nullcontext(), object(), "http://127.0.0.1:1"),
    )
    monkeypatch.setattr(cli, "PlaywrightRemovalDriver", lambda *a, **k: object())
    monkeypatch.setattr(cli, "_tab_driver", lambda config, endpoint: tabs.open())


def test_execute_with_windows_flag_uses_parallel_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 6)
    store.close()
    tabs = Tabs(6)
    fake_shared_browser(monkeypatch, tabs)
    monkeypatch.setattr("builtins.input", lambda prompt="": "6")
    code = main(["--data-dir", str(config.data_dir), "execute", str(mid), "-w", "3"])
    assert code == EXIT_OK
    out = capsys.readouterr().out
    assert "working in 3 tabs" in out and "verified_removed: 6" in out
    assert len(tabs.confirmed()) == 6


def test_execute_with_windows_reports_a_tab_stop_as_stop_condition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, store, _, mid = seed_execution(tmp_path, 4)
    store.close()
    probes: dict[str, ProfileProbe | Exception] = dict(standard_probes(4))
    probes[url(1)] = StopCondition("challenge page")
    fake_shared_browser(monkeypatch, Tabs(4, probes=probes))
    monkeypatch.setattr("builtins.input", lambda prompt="": "4")
    code = main(["--data-dir", str(config.data_dir), "execute", str(mid), "--windows", "2"])
    assert code == EXIT_STOP_CONDITION


@pytest.mark.parametrize("value", ["0", "11", "-1", "x"])
def test_windows_option_is_validated(tmp_path: Path, value: str) -> None:
    assert main(["--data-dir", str(tmp_path), "execute", "-w", value]) == EXIT_USAGE


def test_default_is_a_single_tab() -> None:
    args: Any = cli.build_parser().parse_args(["execute"])
    assert args.windows == 1
    assert cli.build_parser().parse_args(["resume", "-w", "5"]).windows == 5
