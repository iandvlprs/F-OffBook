"""Locator adapter against synthetic HTML in headless Chromium (no network, no account).

Headless is used here only to render fixtures; the tool itself always runs headed.
"""

from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, Page, Route, sync_playwright

from f_offbook import facebook
from f_offbook.config import load_config
from f_offbook.facebook import AccountIdentity, PlaywrightFriendsSource, scan_friends

PAGE = """<!doctype html><html lang="{lang}"><body>
<header role="banner">
<div aria-label="Account controls and settings" role="navigation">
<div aria-label="Account, your profile" role="button" tabindex="0">me</div>
</div></header>
<main><a href="https://www.facebook.com/me.name">Me Name</a>
<a href="https://www.facebook.com/me.name/friends">Friends</a>
<h1>Friends</h1><span>{shown} friends</span><div id="list"></div>
<div id="spinner" role="progressbar" hidden></div></main>
<script>
const total = {total}; let loaded = 0;
function addBatch() {{
  const list = document.getElementById('list');
  for (let n = 0; n < 20 && loaded < total; n++, loaded++) {{
    const card = document.createElement('div');
    const u = 'https://www.facebook.com/profile.php?id=' + (10000 + loaded);
    card.innerHTML = '<div><a href="' + u + '"><img src="a.png"></a></div>' +
      '<div><a href="' + u + '"><span>Friend ' + loaded + '</span>' +
      '<div>12 mutual friends</div></a></div>';
    list.appendChild(card);
  }}
}}
addBatch();
window.addEventListener('scroll', () => {{
  const s = document.getElementById('spinner');
  if (loaded < total && window.innerHeight + window.scrollY > document.body.scrollHeight - 400) {{
    s.hidden = false;
    setTimeout(() => {{ addBatch(); s.hidden = true; }}, 40);
  }}
}});
</script></body></html>"""

OWN = AccountIdentity.from_key("url:https://www.facebook.com/me.name")


def source(page: Page) -> PlaywrightFriendsSource:
    return PlaywrightFriendsSource(page, own=OWN, timeout_ms=500)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        yield instance
        instance.close()


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    fresh = browser.new_page(viewport={"width": 600, "height": 400})
    yield fresh
    fresh.close()


def load(page: Page, total: int, shown: int | None = None, lang: str = "en") -> None:
    page.set_content(
        PAGE.format(total=total, shown=shown if shown is not None else total, lang=lang)
    )


def test_lazy_loaded_list_is_fully_scanned(page: Page) -> None:
    load(page, 130)
    config = load_config({"F_OFFBOOK_DATA_DIR": "/nonexistent", "F_OFFBOOK_SCAN_SETTLE_S": "0.1"})
    result = scan_friends(source(page), config)
    assert result.status == "complete", result.warnings
    assert len(result.records) == 130
    assert result.displayed_count == 130
    assert all(r.targetable for r in result.records)
    assert {r.display_name for r in result.records} == {f"Friend {i}" for i in range(130)}


def test_displayed_count_shortfall_marks_incomplete(page: Page) -> None:
    load(page, 40, shown=60)
    config = load_config({"F_OFFBOOK_DATA_DIR": "/nonexistent", "F_OFFBOOK_SCAN_SETTLE_S": "0.1"})
    result = scan_friends(source(page), config)
    assert result.status == "incomplete"
    assert any("40 of 60" in w for w in result.warnings)


def test_ignored_links_reported_by_shape_only(page: Page) -> None:
    load(page, 5, shown=7)
    page.evaluate(
        "document.querySelector('main').insertAdjacentHTML('beforeend',"
        " '<a href=\"https://www.facebook.com/people/Some-One/100012345/\">x</a>')"
    )
    config = load_config({"F_OFFBOOK_DATA_DIR": "/nonexistent", "F_OFFBOOK_SCAN_SETTLE_S": "0.1"})
    result = scan_friends(source(page), config)
    joined = " ".join(result.warnings)
    assert "fb/a/a-a/9/" in joined
    assert "Some-One" not in joined and "100012345" not in joined


def test_selector_drift_yields_nothing_and_incomplete(page: Page) -> None:
    page.set_content('<html lang="en"><body><div class="x"><div>Friend</div></div></body></html>')
    config = load_config({"F_OFFBOOK_DATA_DIR": "/nonexistent", "F_OFFBOOK_SCAN_SETTLE_S": "0.1"})
    result = scan_friends(source(page), config)
    assert result.records == []
    assert result.status == "incomplete"
    assert result.stop_reason is not None


def test_language_and_login_helpers(page: Page) -> None:
    load(page, 1, lang="fr")
    assert facebook.ui_language(page) == "fr"
    assert facebook.is_logged_in(page)


def test_not_logged_in_without_account_button(page: Page) -> None:
    page.set_content('<html lang="en"><body><form>login</form></body></html>')
    assert not facebook.is_logged_in(page)


def test_not_logged_in_on_login_url(page: Page) -> None:
    page.route(
        "https://www.facebook.com/login/**",
        lambda route: route.fulfill(status=200, content_type="text/html", body=LOGGED_IN),
    )
    page.goto("https://www.facebook.com/login/?next=x")
    assert not facebook.is_logged_in(page)


LOGGED_IN = """<html lang="en"><body>
<div aria-label="Account controls and settings" role="navigation">
<div aria-label="Account, your profile" role="button">me</div></div></body></html>"""


def test_own_profile_url_follows_me_redirect(page: Page) -> None:
    def me(route: Route) -> None:
        route.fulfill(
            status=302, headers={"location": "https://www.facebook.com/profile.php?id=4242"}
        )

    page.route("https://www.facebook.com/me/", me)
    page.route(
        "https://www.facebook.com/profile.php**",
        lambda route: route.fulfill(status=200, content_type="text/html", body=LOGGED_IN),
    )
    page.goto(facebook.ME_URL)
    url = facebook.own_profile_url(page, 2000)
    assert url == "https://www.facebook.com/profile.php?id=4242"
    assert facebook.AccountIdentity.from_profile_url(url).key == "id:4242"


def test_own_profile_url_none_when_still_on_me(page: Page) -> None:
    page.route(
        "https://www.facebook.com/me/",
        lambda route: route.fulfill(status=200, content_type="text/html", body=LOGGED_IN),
    )
    page.goto(facebook.ME_URL)
    assert facebook.own_profile_url(page, 300) is None


def test_own_profile_edit_card_is_never_a_friend(page: Page) -> None:
    load(page, 3)
    page.evaluate(
        "document.querySelector('main').insertAdjacentHTML('beforeend',"
        ' \'<a href="https://www.facebook.com/profile.php?id=777"><img src="a.png"></a>'
        '<a href="https://www.facebook.com/profile.php?id=777">Edit profile</a>\')'
    )
    config = load_config({"F_OFFBOOK_DATA_DIR": "/nonexistent", "F_OFFBOOK_SCAN_SETTLE_S": "0.1"})
    result = scan_friends(source(page), config)
    assert sorted(r.display_name for r in result.records) == ["Friend 0", "Friend 1", "Friend 2"]


PAGE_PROFILE = """<!doctype html><html lang="en"><body>
<main>
<div style="height:60px">
{buttons}
<div id="menu" role="menu" hidden></div>
<div id="dlg" role="dialog" hidden\
 style="position:fixed;top:0;z-index:9;background:#fff"></div></div>
<div style="height:1600px"></div>
<button id="post">Liked</button>
</main><script>
function openMenu(label, done) {{
  const m = document.getElementById('menu'); m.hidden = false;
  m.innerHTML = '<div role="menuitem" tabindex="0">' + label + '</div>';
  m.firstChild.onclick = () => {{ m.hidden = true; done(); }};
}}
const liked = document.getElementById('liked');
const following = document.getElementById('following');
if (liked) liked.onclick = () => openMenu('Unlike', () => {{ liked.textContent = 'Like'; }});
if (following) following.onclick = () => {{
  const d = document.getElementById('dlg'); d.hidden = false;
  d.innerHTML = '<div>Follow settings</div>' +
    '<div><div>Default</div><input type="radio" name="f" checked></div>' +
    '<div><div>Unfollow</div><input type="radio" name="f" id="unf"></div>' +
    '<button>Cancel</button><button id="upd">Update</button>';
  document.getElementById('upd').onclick = () => {{
    if (document.getElementById('unf').checked) following.textContent = 'Follow';
    d.hidden = true;
  }};
}};
</script></body></html>"""


def page_driver(page: Page, buttons: str) -> facebook.PlaywrightRemovalDriver:
    page.set_content(PAGE_PROFILE.format(buttons=buttons))
    return facebook.PlaywrightRemovalDriver(page, 500)


def test_page_with_liked_control_is_classified_liked(page: Page) -> None:
    driver = page_driver(page, '<button id="liked">Liked</button><button>Message</button>')
    assert driver._relationship() == "liked"


def test_post_buttons_below_the_header_are_not_page_controls(page: Page) -> None:
    driver = page_driver(page, "<button>Message</button>")
    assert driver._relationship() == "unknown"  # the 'Liked' button on a post is ignored


def test_page_with_plain_like_and_follow_has_nothing_left_to_remove(page: Page) -> None:
    driver = page_driver(page, "<button>Like</button><button>Follow</button>")
    assert driver._relationship() == "not_friends"


def test_person_with_friends_button_is_unchanged(page: Page) -> None:
    driver = page_driver(page, '<button id="following">Friends</button>')
    assert driver._relationship() == "friends"


def test_unlike_and_unfollow_are_both_removed_with_the_click_deferred_to_confirm(
    page: Page,
) -> None:
    driver = page_driver(
        page, '<button id="liked">Liked</button><button id="following">Following</button>'
    )
    driver._kind = driver._relationship()
    assert driver._kind == "liked"
    dialog = driver.open_unfriend_dialog()
    assert dialog.has_confirm and dialog.text == "Unlike"
    # opening the menu changed nothing yet
    assert page.locator("#liked").text_content() == "Liked"
    driver.confirm_unfriend()
    assert page.locator("#liked").text_content() == "Like"
    assert page.locator("#following").text_content() == "Follow"
    assert driver._relationship() == "not_friends"


def test_following_only_page_is_unfollowed(page: Page) -> None:
    driver = page_driver(page, '<button id="following">Following</button>')
    driver._kind = driver._relationship()
    assert driver._kind == "following"
    assert "Unfollow" in driver.open_unfriend_dialog().text
    driver.confirm_unfriend()
    assert page.locator("#following").text_content() == "Follow"


def test_missing_menu_item_is_a_step_failure_not_a_crash(page: Page) -> None:
    from f_offbook.errors import StepFailed

    page.set_content(
        '<main><button id="liked">Liked</button></main>'  # clicking opens nothing
    )
    driver = facebook.PlaywrightRemovalDriver(page, 300)
    driver._kind = "liked"
    with pytest.raises(StepFailed):
        driver.open_unfriend_dialog()
