"""Playwright lifecycle, dedicated profile, manual login detection and account identification."""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager

from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright
from playwright.sync_api import Error as PlaywrightError

from . import facebook
from .config import DIR_MODE, Config
from .errors import (
    AccountMismatch,
    AccountUnknown,
    AuthenticationLost,
    InvalidProfileUrl,
    NonEnglishUI,
)

HOME_URL = f"{facebook.BASE_URL}/"
LOGIN_POLL_S = 2.0
BROWSER_POLL_MS = 500
_log = logging.getLogger(__name__)


def launch_persistent(
    pw: Playwright, config: Config, *, args: Sequence[str] = ()
) -> BrowserContext:
    """Open the dedicated profile in a headed Chromium; headless is never used."""
    config.profile_dir.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    config.profile_dir.chmod(DIR_MODE)
    context = pw.chromium.launch_persistent_context(
        str(config.profile_dir), headless=False, args=list(args)
    )
    context.set_default_navigation_timeout(config.nav_timeout_s * 1000)
    context.set_default_timeout(config.locator_timeout_s * 1000)
    return context


@contextmanager
def open_session(config: Config) -> Iterator[Page]:
    with sync_playwright() as pw:
        context = launch_persistent(pw, config)
        try:
            yield context.pages[0] if context.pages else context.new_page()
        finally:
            context.close()


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def open_shared_session(config: Config) -> Iterator[tuple[Page, str]]:
    """Like open_session, but also exposes Chromium's debugging endpoint on loopback.

    The sync Playwright API is bound to one thread, so each extra tab's thread connects
    to this same browser (same sign-in) through its own Playwright instance. The endpoint
    exists only while the session is open.
    """
    port = _free_loopback_port()
    with sync_playwright() as pw:
        context = launch_persistent(pw, config, args=[f"--remote-debugging-port={port}"])
        try:
            yield (
                context.pages[0] if context.pages else context.new_page(),
                f"http://127.0.0.1:{port}",
            )
        finally:
            context.close()


@contextmanager
def open_tab(config: Config, endpoint: str) -> Iterator[Page]:
    """A new tab in the shared browser, driven from the calling thread's own Playwright."""
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(endpoint)
        context = browser.contexts[0]
        context.set_default_navigation_timeout(config.nav_timeout_s * 1000)
        context.set_default_timeout(config.locator_timeout_s * 1000)
        page = context.new_page()
        try:
            yield page
        finally:
            page.close()


def browse_until_closed(url: str) -> None:
    """Show `url` in a plain headed Chromium and return when the user closes it.

    A throwaway context is used (never the Facebook profile) and nothing drives the page;
    Playwright is only the launcher and the way to learn that the browser was closed.
    """
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False, ignore_default_args=["--enable-automation"])
        try:
            page = browser.new_context(no_viewport=True).new_page()
            page.goto(url)
            while browser.is_connected():
                try:
                    page.wait_for_timeout(BROWSER_POLL_MS)
                except PlaywrightError:
                    break  # the page (and so the window) was closed
        finally:
            if browser.is_connected():
                browser.close()


def navigate(page: Page, url: str) -> None:
    facebook.validate_facebook_url(url)
    page.goto(url)


def _logged_in(page: Page) -> bool:
    try:
        return facebook.is_logged_in(page)
    except PlaywrightError:
        return False  # page is mid-navigation during login


def wait_for_login(
    page: Page,
    config: Config,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Wait for the user to sign in (including MFA) by hand; credentials are never handled."""
    deadline = monotonic() + config.login_timeout_s
    if not _logged_in(page):
        _log.info("waiting for manual sign-in in the browser window")
    while not _logged_in(page):
        if monotonic() >= deadline:
            raise AuthenticationLost("sign-in was not completed before the timeout")
        sleep(LOGIN_POLL_S)


def check_language(page: Page) -> None:
    language = facebook.ui_language(page)
    if language is None or not language.lower().startswith("en"):
        raise NonEnglishUI(f"UI language {language!r} is not English")


def detect_account(page: Page, config: Config) -> facebook.AccountIdentity:
    """Identify the signed-in account from where /me/ redirects (read-only navigation)."""
    navigate(page, facebook.ME_URL)
    url = facebook.own_profile_url(page, config.nav_timeout_s * 1000)
    if url is None:
        raise AccountUnknown("/me/ did not redirect to the signed-in account's profile")
    try:
        return facebook.AccountIdentity.from_profile_url(url)
    except InvalidProfileUrl as exc:
        raise AccountUnknown(f"/me/ resolved to a non-profile URL: {exc}") from exc


def verify_account(expected_key: str | None, current: facebook.AccountIdentity) -> None:
    """Stop if the local data belongs to another account (or cannot be compared)."""
    if expected_key is None:
        return
    expected = facebook.AccountIdentity.from_key(expected_key)
    if not facebook.same_account(expected, current):
        raise AccountMismatch(
            "signed-in account differs from the account recorded in the local database"
        )
