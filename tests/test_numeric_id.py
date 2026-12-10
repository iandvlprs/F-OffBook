"""Numeric-ID extraction from profile meta tags, in a real page context."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, sync_playwright

from f_offbook.config import Config
from f_offbook.facebook import extract_numeric_id
from test_review_app import make_config


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        yield instance
        instance.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    context = browser.new_context()
    yield context.new_page()
    context.close()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return make_config(tmp_path)


def test_extracts_numeric_id_from_app_links(page: Page) -> None:
    page.set_content(
        "<html><head>"
        '<meta property="al:android:url" content="fb://profile/123456789">'
        '<meta property="al:ios:url" content="fb://profile/123456789">'
        "</head><body></body></html>"
    )
    assert extract_numeric_id(page, 2000) == "123456789"


def test_extracts_from_profile_php_style(page: Page) -> None:
    page.set_content(
        '<meta property="al:web:url" content="https://www.facebook.com/profile.php?id=777777">'
    )
    assert extract_numeric_id(page, 2000) == "777777"


def test_no_meta_returns_none(page: Page) -> None:
    page.set_content("<html><head></head><body>hi</body></html>")
    assert extract_numeric_id(page, 2000) is None


def test_group_link_is_not_a_profile_id(page: Page) -> None:
    page.set_content('<meta property="al:android:url" content="fb://group/444444">')
    assert extract_numeric_id(page, 2000) is None
