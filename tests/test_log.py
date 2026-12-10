import logging
import stat
from pathlib import Path

import pytest

from f_offbook.config import ensure_data_dirs, load_config
from f_offbook.log import LOGGER_NAME, redact, setup_logging, shutdown_logging


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("Cookie: c_user=123; xs=abc%3Adef", "abc%3Adef"),
        ("Set-Cookie: datr=zzz; Path=/", "zzz"),
        ("password=hunter2", "hunter2"),
        ("access_token=EAAB123", "EAAB123"),
        ('{"csrf": "s3cr3t-value"}', "s3cr3t-value"),
        ("Authorization: Bearer abc", "abc"),
        ("sessionid=deadbeef", "deadbeef"),
    ],
)
def test_redact_masks_secrets(text: str, secret: str) -> None:
    out = redact(text)
    assert secret not in out
    assert "[REDACTED]" in out


def test_redact_leaves_plain_text() -> None:
    assert redact("scan finished: 123 friends") == "scan finished: 123 friends"


def test_log_file_private_and_redacted(tmp_path: Path) -> None:
    config = load_config({"F_OFFBOOK_DATA_DIR": str(tmp_path / "d")})
    ensure_data_dirs(config)
    try:
        logger = setup_logging(config)
        logger.info("login ok token=SUPERSECRET")
        logging.getLogger(LOGGER_NAME).handlers[0].flush()
    finally:
        shutdown_logging()
    assert stat.S_IMODE(config.log_file.stat().st_mode) == 0o600
    content = config.log_file.read_text()
    assert "SUPERSECRET" not in content
    assert "[REDACTED]" in content


def test_rotation_and_retention(tmp_path: Path) -> None:
    config = load_config(
        {
            "F_OFFBOOK_DATA_DIR": str(tmp_path / "d"),
            "F_OFFBOOK_LOG_MAX_BYTES": "200",
            "F_OFFBOOK_LOG_RETENTION_FILES": "2",
        }
    )
    ensure_data_dirs(config)
    try:
        logger = setup_logging(config)
        for i in range(50):
            logger.info("line %d %s", i, "x" * 40)
    finally:
        shutdown_logging()
    files = sorted(config.logs_dir.glob("f-offbook.log*"))
    assert len(files) == 3
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)


def test_level_applied(tmp_path: Path) -> None:
    config = load_config(
        {"F_OFFBOOK_DATA_DIR": str(tmp_path / "d"), "F_OFFBOOK_LOG_LEVEL": "WARNING"}
    )
    ensure_data_dirs(config)
    try:
        logger = setup_logging(config)
        assert logger.level == logging.WARNING
    finally:
        shutdown_logging()
