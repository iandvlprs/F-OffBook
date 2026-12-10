import os
import stat
from pathlib import Path

import pytest

from f_offbook.cli import COMMANDS, main
from f_offbook.errors import EXIT_ERROR, EXIT_OK, EXIT_USAGE


def test_all_spec_commands_present() -> None:
    assert set(COMMANDS) == {
        "scan",
        "review",
        "execute",
        "resume",
        "reconcile",
        "report",
        "export",
        "import",
        "purge-local",
    }


def test_version_exits_ok(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == EXIT_OK
    assert "f-offbook" in capsys.readouterr().out


def test_missing_command_is_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == EXIT_USAGE


def test_unknown_command_is_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["frobnicate"]) == EXIT_USAGE


def test_execute_with_unknown_manifest_returns_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--data-dir", str(tmp_path / "d"), "execute", "99"]) == EXIT_ERROR
    assert "manifest" in capsys.readouterr().err


def test_first_run_creates_private_data_dir(tmp_path: Path) -> None:
    data = tmp_path / "d"
    main(["--data-dir", str(data), "report"])
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    log_file = data / "logs" / "f-offbook.log"
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600


def test_umask_restored(tmp_path: Path) -> None:
    before = os.umask(0o022)
    try:
        main(["--data-dir", str(tmp_path / "d"), "report"])
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


def test_invalid_log_level_is_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--data-dir", str(tmp_path / "d"), "--log-level", "loud", "report"])
    assert code == EXIT_ERROR
    assert "log_level" in capsys.readouterr().err


def _seed(data: Path) -> None:
    from datetime import UTC, datetime

    from f_offbook.config import ensure_data_dirs, load_config
    from f_offbook.facebook import FriendRecord
    from f_offbook.store import Store

    config = load_config({"F_OFFBOOK_DATA_DIR": str(data)})
    ensure_data_dirs(config)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    records = [
        FriendRecord(f"F{i}", f"https://www.facebook.com/profile.php?id={i}", str(i))
        for i in (1, 2, 3)
    ]
    with Store(config.db_path) as store:
        store.save_scan(
            "id:9",
            records,
            status="complete",
            displayed_count=3,
            warnings=[],
            started_at=now,
            ended_at=now,
        )


@pytest.mark.parametrize("command", [["export"], ["review"]])
def test_commands_need_a_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    assert main(["--data-dir", str(tmp_path / "d"), *command]) == EXIT_ERROR
    assert "no scan found" in capsys.readouterr().err


def test_import_needs_a_scan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    decisions = tmp_path / "decisions.json"
    decisions.write_text('{"decisions": []}')
    assert main(["--data-dir", str(tmp_path / "d"), "import", str(decisions)]) == EXIT_ERROR
    assert "no scan found" in capsys.readouterr().err


@pytest.mark.parametrize("fmt", ["json", "csv"])
def test_export_import_cli_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str
) -> None:
    data = tmp_path / "d"
    _seed(data)
    out = tmp_path / f"decisions.{fmt}"
    assert (
        main(["--data-dir", str(data), "export", "--format", fmt, "--output", str(out)]) == EXIT_OK
    )
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    capsys.readouterr()
    assert main(["--data-dir", str(data), "import", str(out)]) == EXIT_OK
    assert "0 applied, 3 unchanged" in capsys.readouterr().out


def test_export_defaults_to_private_file_in_exports_dir(tmp_path: Path) -> None:
    data = tmp_path / "d"
    _seed(data)
    assert main(["--data-dir", str(data), "export"]) == EXIT_OK
    (written,) = list((data / "exports").glob("decisions-*.json"))
    assert stat.S_IMODE(written.stat().st_mode) == 0o600


def test_import_rejects_bad_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "d"
    _seed(data)
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    assert main(["--data-dir", str(data), "import", str(bad)]) == EXIT_ERROR
    assert "not a valid decisions file" in capsys.readouterr().err
    assert main(["--data-dir", str(data), "import", str(tmp_path / "missing.json")]) == EXIT_ERROR
    assert "cannot read" in capsys.readouterr().err
    big = tmp_path / "big.json"
    big.write_text("x" * 5_000_001)
    assert main(["--data-dir", str(data), "import", str(big)]) == EXIT_ERROR
    assert "larger than" in capsys.readouterr().err


def test_review_starts_server_on_loopback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    data = tmp_path / "d"
    _seed(data)
    seen: dict[str, object] = {}

    class FakeServer:
        def __init__(self, cfg: uvicorn.Config) -> None:
            seen["host"] = cfg.host
            self.started = False
            self.should_exit = False

        def run(self) -> None:
            self.started = True

    from f_offbook import browser

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(browser, "browse_until_closed", lambda url: seen.update(url=url))
    assert main(["--data-dir", str(data), "review"]) == EXIT_OK
    assert seen["host"] == "127.0.0.1"
    assert str(seen["url"]).startswith("http://127.0.0.1:")
