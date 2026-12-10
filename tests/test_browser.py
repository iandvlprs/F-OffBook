import stat
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Error as PlaywrightError

from f_offbook import browser, facebook
from f_offbook.config import load_config
from f_offbook.errors import (
    AccountMismatch,
    AccountUnknown,
    AuthenticationLost,
    NonEnglishUI,
)


def config(tmp_path: Path, **env: str):  # type: ignore[no-untyped-def]
    return load_config({"F_OFFBOOK_DATA_DIR": str(tmp_path / "d"), **env})


class FakeContext:
    def __init__(self) -> None:
        self.pages: list[Any] = []
        self.timeouts: dict[str, float] = {}

    def set_default_navigation_timeout(self, ms: float) -> None:
        self.timeouts["nav"] = ms

    def set_default_timeout(self, ms: float) -> None:
        self.timeouts["default"] = ms


class FakePlaywright:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.context = FakeContext()
        self.chromium = self

    def launch_persistent_context(self, user_data_dir: str, **kwargs: Any) -> FakeContext:
        self.calls.append((user_data_dir, kwargs))
        return self.context


def test_launch_is_headed_with_private_dedicated_profile(tmp_path: Path) -> None:
    cfg = config(tmp_path, F_OFFBOOK_NAV_TIMEOUT_S="12", F_OFFBOOK_LOCATOR_TIMEOUT_S="3")
    pw = FakePlaywright()
    context = browser.launch_persistent(pw, cfg)  # type: ignore[arg-type]
    ((profile, kwargs),) = pw.calls
    assert profile == str(cfg.profile_dir)
    assert kwargs == {"headless": False, "args": []}
    assert stat.S_IMODE(cfg.profile_dir.stat().st_mode) == 0o700
    assert context.timeouts == {"nav": 12000.0, "default": 3000.0}  # type: ignore[attr-defined]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def test_wait_for_login_succeeds_after_manual_signin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = iter([False, False, False, True, True])
    monkeypatch.setattr(facebook, "is_logged_in", lambda page: next(states))
    clock = Clock()
    browser.wait_for_login(
        object(),
        config(tmp_path),
        sleep=clock.sleep,
        monotonic=clock.monotonic,  # type: ignore[arg-type]
    )
    assert clock.now > 0


def test_wait_for_login_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(facebook, "is_logged_in", lambda page: False)
    clock = Clock()
    with pytest.raises(AuthenticationLost):
        browser.wait_for_login(
            object(),  # type: ignore[arg-type]
            config(tmp_path, F_OFFBOOK_LOGIN_TIMEOUT_S="30"),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )


def test_wait_for_login_tolerates_navigation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def flaky(page: object) -> bool:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PlaywrightError("Execution context was destroyed")
        return True

    monkeypatch.setattr(facebook, "is_logged_in", flaky)
    clock = Clock()
    browser.wait_for_login(
        object(),
        config(tmp_path),
        sleep=clock.sleep,
        monotonic=clock.monotonic,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("lang", ["en", "en-US", "EN_GB"])
def test_english_accepted(monkeypatch: pytest.MonkeyPatch, lang: str) -> None:
    monkeypatch.setattr(facebook, "ui_language", lambda page: lang)
    browser.check_language(object())  # type: ignore[arg-type]


@pytest.mark.parametrize("lang", ["fr", "de-DE", "", None, "xen"])
def test_non_english_or_unknown_stops(monkeypatch: pytest.MonkeyPatch, lang: str | None) -> None:
    monkeypatch.setattr(facebook, "ui_language", lambda page: lang)
    with pytest.raises(NonEnglishUI):
        browser.check_language(object())  # type: ignore[arg-type]


class RedirectPage:
    def __init__(self) -> None:
        self.visited: list[str] = []

    def goto(self, url: str) -> None:
        self.visited.append(url)


def test_detect_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = RedirectPage()
    monkeypatch.setattr(
        facebook, "own_profile_url", lambda p, t: "https://www.facebook.com/profile.php?id=4242"
    )
    account = browser.detect_account(page, config(tmp_path))  # type: ignore[arg-type]
    assert account.key == "id:4242"
    assert page.visited == [facebook.ME_URL]


@pytest.mark.parametrize("url", [None, "https://evil.com/x", "https://www.facebook.com/friends"])
def test_unknown_account_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str | None
) -> None:
    monkeypatch.setattr(facebook, "own_profile_url", lambda p, t: url)
    with pytest.raises(AccountUnknown):
        browser.detect_account(RedirectPage(), config(tmp_path))  # type: ignore[arg-type]


def test_verify_account() -> None:
    current = facebook.AccountIdentity.from_key("id:11111")
    browser.verify_account(None, current)
    browser.verify_account("id:11111", current)
    with pytest.raises(AccountMismatch):
        browser.verify_account("id:22222", current)
    with pytest.raises(AccountMismatch):
        browser.verify_account("url:https://www.facebook.com/someone", current)


def test_navigate_rejects_non_facebook_urls() -> None:
    class Page:
        def goto(self, url: str) -> None:
            raise AssertionError("must not navigate")

    with pytest.raises(facebook.InvalidProfileUrl):
        browser.navigate(Page(), "https://evil.com/")  # type: ignore[arg-type]
