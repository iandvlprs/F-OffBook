import stat
from pathlib import Path

import pytest

from f_offbook.config import ensure_data_dirs, load_config
from f_offbook.errors import ConfigError


def env_for(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"F_OFFBOOK_DATA_DIR": str(tmp_path / "data"), **extra}


def test_defaults(tmp_path: Path) -> None:
    config = load_config(env_for(tmp_path))
    assert config.batch_cap == 20
    assert config.min_delay_s == 10.0
    assert config.scan_max_age_days == 7
    assert config.log_level == "INFO"
    assert config.session_cap is None
    assert not config.screenshots_enabled
    assert not config.remote_avatars


def test_default_data_dir_is_outside_project(tmp_path: Path) -> None:
    config = load_config({})
    assert config.data_dir == Path("~/.local/f-offbook").expanduser()


def test_env_overrides(tmp_path: Path) -> None:
    config = load_config(
        env_for(
            tmp_path,
            F_OFFBOOK_BATCH_CAP="5",
            F_OFFBOOK_SESSION_CAP="40",
            F_OFFBOOK_LOG_LEVEL="debug",
        )
    )
    assert (config.batch_cap, config.session_cap, config.log_level) == (5, 40, "DEBUG")


def test_toml_overridden_by_env(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.toml").write_text("batch_cap = 3\nmin_delay_s = 15\n")
    config = load_config(env_for(tmp_path, F_OFFBOOK_BATCH_CAP="7"))
    assert config.batch_cap == 7
    assert config.min_delay_s == 15.0


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("F_OFFBOOK_BATCH_CAP", "0"),
        ("F_OFFBOOK_BATCH_CAP", "abc"),
        ("F_OFFBOOK_MIN_DELAY_S", "-1"),
        ("F_OFFBOOK_LOG_LEVEL", "loud"),
        ("F_OFFBOOK_SCREENSHOTS_ENABLED", "maybe"),
    ],
)
def test_invalid_values_rejected(tmp_path: Path, key: str, value: str) -> None:
    with pytest.raises(ConfigError):
        load_config(env_for(tmp_path, **{key: value}))


def test_unknown_toml_key_rejected(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.toml").write_text("bind_address = '0.0.0.0'\n")
    with pytest.raises(ConfigError):
        load_config(env_for(tmp_path))


def test_malformed_toml_rejected(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.toml").write_text("batch_cap = = 3\n")
    with pytest.raises(ConfigError):
        load_config(env_for(tmp_path))


def test_data_dirs_created_0700(tmp_path: Path) -> None:
    config = load_config(env_for(tmp_path))
    ensure_data_dirs(config)
    for directory in config.runtime_dirs:
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_existing_loose_dir_is_tightened(tmp_path: Path) -> None:
    config = load_config(env_for(tmp_path))
    config.data_dir.mkdir()
    config.data_dir.chmod(0o755)
    ensure_data_dirs(config)
    assert stat.S_IMODE(config.data_dir.stat().st_mode) == 0o700
