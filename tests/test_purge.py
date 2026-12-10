import builtins
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from f_offbook import cli
from f_offbook.cli import main
from f_offbook.config import Config, ensure_data_dirs, load_config
from f_offbook.errors import EXIT_ERROR, EXIT_OK, EXIT_USER_ABORT
from f_offbook.facebook import FriendRecord
from f_offbook.runner import InstanceLock
from f_offbook.store import Store


def seed(tmp_path: Path) -> Config:
    config = load_config({"F_OFFBOOK_DATA_DIR": str(tmp_path / "d")})
    ensure_data_dirs(config)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with Store(config.db_path) as store:
        store.save_scan(
            "id:9",
            [FriendRecord("A", "https://www.facebook.com/profile.php?id=1", "1")],
            status="complete",
            displayed_count=1,
            warnings=[],
            started_at=now,
            ended_at=now,
        )
    for directory in (
        config.backups_dir,
        config.exports_dir,
        config.screenshots_dir,
        config.logs_dir,
    ):
        (directory / "item.txt").write_text("private")
    (config.profile_dir / "Cookies").write_text("session")
    (config.data_dir / "config.toml").write_text("batch_cap = 5\n")
    return config


def answer(monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    def fake_input(prompt: str = "") -> str:
        if text is None:
            raise EOFError
        return text

    monkeypatch.setattr(builtins, "input", fake_input)


def run(config: Config, *extra: str) -> int:
    return main(["--data-dir", str(config.data_dir), "purge-local", *extra])


def test_confirmed_purge_deletes_data_but_keeps_profile_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = seed(tmp_path)
    outside = tmp_path / "keep-me.txt"
    outside.write_text("unrelated")
    answer(monkeypatch, "PURGE")
    assert run(config) == EXIT_OK
    assert not config.db_path.exists()
    for directory in (
        config.backups_dir,
        config.exports_dir,
        config.screenshots_dir,
        config.logs_dir,
    ):
        assert directory.is_dir() and list(directory.iterdir()) == []
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert not (config.backups_dir / "item.txt").exists()
    assert not (config.logs_dir / "item.txt").exists()
    assert (config.profile_dir / "Cookies").exists()
    assert (config.data_dir / "config.toml").exists()
    assert outside.read_text() == "unrelated"
    out = capsys.readouterr().out
    assert "profile and config.toml are kept" in out and "purged" in out


def test_include_profile_also_removes_the_browser_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = seed(tmp_path)
    answer(monkeypatch, "PURGE")
    assert run(config, "--include-profile") == EXIT_OK
    assert not (config.profile_dir / "Cookies").exists()
    assert (config.data_dir / "config.toml").exists()


@pytest.mark.parametrize("reply", ["", "purge", "yes", "PURGE ", "PURGE; rm -rf /"])
def test_wrong_confirmation_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    config = seed(tmp_path)
    answer(monkeypatch, reply)
    assert run(config) == EXIT_USER_ABORT
    assert config.db_path.exists() and (config.backups_dir / "item.txt").exists()


def test_no_input_available_aborts_without_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = seed(tmp_path)
    answer(monkeypatch, None)
    assert run(config) == EXIT_USER_ABORT
    assert config.db_path.exists()


def test_purge_refuses_while_another_run_holds_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = seed(tmp_path)
    answer(monkeypatch, "PURGE")
    with InstanceLock(config.lock_path):
        assert run(config) == EXIT_ERROR
    assert "another f-offbook run is active" in capsys.readouterr().err
    assert config.db_path.exists()


def test_symlinked_target_is_refused_and_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = seed(tmp_path)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "file.txt").write_text("do not delete")
    for child in config.backups_dir.iterdir():
        child.unlink()
    config.backups_dir.rmdir()
    config.backups_dir.symlink_to(precious, target_is_directory=True)
    answer(monkeypatch, "PURGE")
    assert run(config) == EXIT_ERROR
    assert "refusing to purge a symlink" in capsys.readouterr().err
    assert (precious / "file.txt").read_text() == "do not delete"
    assert config.db_path.exists()


def test_profile_in_use_blocks_include_profile_but_not_a_plain_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = seed(tmp_path)
    (config.profile_dir / "SingletonLock").symlink_to(f"somehost-{os.getpid()}")
    answer(monkeypatch, "PURGE")
    assert run(config, "--include-profile") == EXIT_ERROR
    assert "profile is in use" in capsys.readouterr().err
    assert (config.profile_dir / "Cookies").exists() and config.db_path.exists()
    assert run(config) == EXIT_OK
    assert (config.profile_dir / "Cookies").exists()


def test_stale_browser_lock_does_not_block_profile_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = seed(tmp_path)
    (config.profile_dir / "SingletonLock").symlink_to("somehost-999999999")
    answer(monkeypatch, "PURGE")
    assert run(config, "--include-profile") == EXIT_OK
    assert not (config.profile_dir / "Cookies").exists()


def test_scan_refuses_to_start_while_the_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = seed(tmp_path)

    def must_not_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("browser launched despite the held lock")

    monkeypatch.setattr(cli, "open_session", must_not_open)
    with InstanceLock(config.lock_path):
        assert main(["--data-dir", str(config.data_dir), "scan"]) == EXIT_ERROR
    assert "another f-offbook run is active" in capsys.readouterr().err
