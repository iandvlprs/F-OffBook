"""Review UI in headless Chromium, served by routing requests into the in-process test client.

No server, port or network is involved; the page's CSP and JavaScript run for real.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Dialog,
    Page,
    Route,
    expect,
    sync_playwright,
)

from f_offbook.config import Config
from f_offbook.facebook import FriendRecord
from test_review_app import (
    BASE,
    friend_ids,
    friend_states,
    make_config,
    rec,
    save_scan,
    signed_in,
)

WAIT = 5000


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        yield instance
        instance.close()


class Harness:
    def __init__(self, browser: Browser, config: Config, scan_id: int) -> None:
        self.config, self.scan = config, scan_id
        self.client: TestClient = signed_in(config)
        self.context: BrowserContext = browser.new_context(accept_downloads=True)
        self.page: Page = self.context.new_page()
        self.dialogs: list[str] = []
        self.dialog_reply: str | None = None
        self.accept_dialogs = True
        self.page.on("dialog", self._on_dialog)
        self.context.route(f"{BASE}/**", self._forward)

    def _on_dialog(self, dialog: Dialog) -> None:
        self.dialogs.append(dialog.message)
        if self.accept_dialogs:
            dialog.accept(self.dialog_reply)
        else:
            dialog.dismiss()

    def _forward(self, route: Route) -> None:
        request = route.request
        url = urlsplit(request.url)
        wanted = ("origin", "content-type", "x-csrf-token")
        headers = {k: v for k, v in request.all_headers().items() if k.lower() in wanted}
        headers["host"] = url.netloc
        path = url.path + (f"?{url.query}" if url.query else "")
        response = self.client.request(
            request.method, path, headers=headers, content=request.post_data_buffer
        )
        route.fulfill(
            status=response.status_code,
            headers={k: v for k, v in response.headers.items() if k.lower() != "content-length"},
            body=response.content,
        )

    def open(self, query: str = "") -> None:
        self.page.goto(f"{BASE}/{query}")

    def csrf(self) -> str:
        meta = self.page.locator('meta[name="csrf-token"]')
        return str(meta.get_attribute("content"))

    def states(self) -> dict[str, str]:
        return friend_states(self.config, self.scan)

    def status(self) -> str:
        return self.page.locator("#status").inner_text()

    def close(self) -> None:
        self.context.close()
        self.client.close()


@pytest.fixture
def make(browser: Browser, tmp_path: Path) -> Iterator[Any]:
    created: list[Harness] = []

    def build(records: list[FriendRecord], status: str = "complete") -> Harness:
        config = make_config(tmp_path)
        scan_id = save_scan(config, records, status)
        harness = Harness(browser, config, scan_id)
        created.append(harness)
        return harness

    yield build
    for harness in created:
        harness.close()


def people(n: int) -> list[FriendRecord]:
    return [rec(i) for i in range(n)]


def test_keyboard_shortcuts_navigate_set_state_and_undo(make: Any) -> None:
    h: Harness = make(people(5))
    h.open()
    page = h.page
    page.keyboard.press("ArrowDown")
    page.keyboard.press("k")
    expect(page.locator("#count-keep")).to_have_text("1", timeout=WAIT)
    assert h.states()["Friend 000"] == "keep"
    page.keyboard.press("r")
    expect(page.locator("#count-remove")).to_have_text("1", timeout=WAIT)
    assert h.states()["Friend 000"] == "remove"
    page.keyboard.press("u")
    expect(page.locator("#count-undecided")).to_have_text("5", timeout=WAIT)
    page.keyboard.press("ArrowDown")
    page.keyboard.press("r")
    expect(page.locator("#count-remove")).to_have_text("1", timeout=WAIT)
    assert h.states()["Friend 001"] == "remove"
    page.keyboard.press("z")
    expect(page.locator("#count-remove")).to_have_text("0", timeout=WAIT)
    page.wait_for_load_state("load")
    assert h.states()["Friend 001"] == "undecided"


def test_arrow_keys_move_the_focus_highlight(make: Any) -> None:
    h: Harness = make(people(4))
    h.open()
    for _ in range(3):
        h.page.keyboard.press("ArrowDown")
    assert h.page.locator("tr.friend-row.focused").get_attribute("data-id") == (
        h.page.locator("tr.friend-row").nth(2).get_attribute("data-id")
    )
    h.page.keyboard.press("ArrowUp")
    assert h.page.locator("tr.friend-row").nth(1).get_attribute("class").endswith("focused")
    for _ in range(10):
        h.page.keyboard.press("ArrowUp")
    assert h.page.locator("tr.friend-row").nth(0).get_attribute("class").endswith("focused")


def test_space_selects_and_shortcut_applies_to_all_selected(make: Any) -> None:
    h: Harness = make(people(5))
    h.open()
    page = h.page
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Space")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Space")
    assert page.locator("#selected-count").inner_text() == "2"
    page.keyboard.press("k")
    expect(page.locator("#count-keep")).to_have_text("2", timeout=WAIT)
    states = h.states()
    assert [states[f"Friend 00{i}"] for i in range(3)] == ["keep", "keep", "undecided"]


def test_select_page_toggle_selects_only_targetable_rows(make: Any) -> None:
    records = [*people(3), FriendRecord("Ghost", None, None, "fp")]
    h: Harness = make(records)
    h.open()
    h.page.keyboard.press("a")
    assert h.page.locator("#selected-count").inner_text() == "3"
    assert h.page.locator("tr.friend-row", has_text="Ghost").locator("input.pick").count() == 0


def test_non_targetable_row_has_no_controls_and_shortcuts_refuse(make: Any) -> None:
    h: Harness = make([FriendRecord("Ghost", None, None, "fp")])
    h.open()
    row = h.page.locator("tr.friend-row")
    assert row.locator("button").count() == 0
    h.page.keyboard.press("ArrowDown")
    h.page.keyboard.press("r")
    expect(h.page.locator("#status")).not_to_be_empty(timeout=WAIT)
    assert "targetable" in h.status()
    assert set(h.states().values()) == {"undecided"}


def test_row_buttons_change_only_that_row(make: Any) -> None:
    h: Harness = make(people(3))
    h.open()
    h.page.locator("tr.friend-row").nth(1).locator("button.act[data-state='remove']").click()
    expect(h.page.locator("#count-remove")).to_have_text("1", timeout=WAIT)
    assert h.states() == {
        "Friend 000": "undecided",
        "Friend 001": "remove",
        "Friend 002": "undecided",
    }


def test_typing_in_search_does_not_trigger_shortcuts(make: Any) -> None:
    h: Harness = make(people(3))
    h.open()
    h.page.keyboard.press("/")
    h.page.keyboard.type("rkuz")
    assert h.page.locator("#search").input_value() == "rkuz"
    assert set(h.states().values()) == {"undecided"}


def test_bulk_filtered_asks_to_confirm_and_to_type_the_count_for_remove(make: Any) -> None:
    h: Harness = make(people(30))
    h.open("?q=Friend%200&state=all")
    page = h.page
    h.accept_dialogs = False
    page.locator("button.bulk[data-state='keep']").click()
    assert "ALL 30" in h.dialogs[-1]
    assert set(h.states().values()) == {"undecided"}
    h.accept_dialogs = True
    h.dialog_reply = "29"
    page.locator("button.bulk[data-state='remove']").click()
    expect(page.locator("#status")).to_have_text("Cancelled.", timeout=WAIT)
    assert set(h.states().values()) == {"undecided"}
    h.dialog_reply = "30"
    page.locator("button.bulk[data-state='remove']").click()
    expect(page.locator("#status")).to_contain_text("30 changed", timeout=WAIT)
    assert set(h.states().values()) == {"remove"}


def test_bulk_with_stale_count_is_refused_by_the_server(make: Any) -> None:
    h: Harness = make(people(10))
    h.open("?state=undecided")
    ids = friend_ids(h.config, h.scan)
    stale = h.client.post(
        "/api/decide",
        json={"scan": h.scan, "ids": [ids["Friend 000"]], "state": "keep"},
        headers={"Origin": BASE, "X-CSRF-Token": h.csrf()},
    )
    assert stale.status_code == 200
    h.dialog_reply = "10"
    h.page.locator("button.bulk[data-state='remove']").click()
    expect(h.page.locator("#status")).to_contain_text("match count changed", timeout=WAIT)
    assert list(h.states().values()).count("remove") == 0


def test_whitelist_requires_the_typed_phrase(make: Any) -> None:
    h: Harness = make(people(6))
    h.open()
    page = h.page
    page.keyboard.press("ArrowDown")
    page.keyboard.press("k")
    expect(page.locator("#count-keep")).to_have_text("1", timeout=WAIT)
    page.locator("details.whitelist summary").click()
    page.fill("#wl-confirm", "nope")
    page.click("#wl-go")
    expect(page.locator("#status")).to_have_class("error", timeout=WAIT)
    assert "phrase" in h.status()
    assert list(h.states().values()).count("remove") == 0
    page.fill("#wl-confirm", "WHITELIST")
    page.click("#wl-go")
    expect(page.locator("#status")).to_contain_text("marked Remove", timeout=WAIT)
    states = h.states()
    assert states["Friend 000"] == "keep"
    assert list(states.values()).count("remove") == 5


def test_whitelist_is_unavailable_for_incomplete_scans(make: Any) -> None:
    h: Harness = make(people(4), status="incomplete")
    h.open()
    h.page.locator("details.whitelist summary").click()
    assert h.page.locator("#wl-go").count() == 0
    assert "Not available" in h.page.locator("details.whitelist").inner_text()


def test_untrusted_names_never_execute_script(make: Any) -> None:
    evil = [
        rec(1, "<script>window.__pwned = 1</script>"),
        rec(2, '"><img src=x onerror="window.__pwned = 1">'),
        rec(3, "<svg onload=window.__pwned=1>"),
    ]
    h: Harness = make(evil)
    h.open("?per_page=200")
    assert h.page.evaluate("window.__pwned === undefined")
    names = h.page.locator("td.name").all_inner_texts()
    assert "<script>window.__pwned = 1</script>" in names


def test_csp_blocks_remote_images_and_inline_script(make: Any) -> None:
    h: Harness = make(people(2))
    violations: list[str] = []
    h.page.on(
        "console",
        lambda m: violations.append(m.text) if "Content Security Policy" in m.text else None,
    )
    h.open()
    h.page.evaluate(
        "() => { const i = document.createElement('img'); i.src = 'https://example.com/x.png';"
        " document.body.appendChild(i);"
        " const s = document.createElement('script'); s.textContent = 'window.__inline = 1';"
        " document.body.appendChild(s); }"
    )
    h.page.wait_for_timeout(300)
    assert h.page.evaluate("window.__inline === undefined")
    assert any("img-src" in v for v in violations)


def test_import_through_the_file_picker(make: Any, tmp_path: Path) -> None:
    h: Harness = make(people(4))
    ids = friend_ids(h.config, h.scan)
    exported = tmp_path / "decisions.json"
    exported.write_text(
        '{"decisions": [{"friend_key": "id:10001", "state": "remove"},'
        ' {"friend_key": "id:10002", "state": "keep"}, {"friend_key": "id:777", "state": "keep"}]}'
    )
    h.open()
    h.page.set_input_files("#import-file", str(exported))
    expect(h.page.locator("#status")).to_contain_text("Imported", timeout=WAIT)
    assert "2 applied" in h.status() and "1 not in this scan" in h.status()
    states = h.states()
    assert states["Friend 001"] == "remove" and states["Friend 002"] == "keep"
    assert len(ids) == 4


def test_export_link_downloads_a_file(make: Any) -> None:
    h: Harness = make(people(3))
    h.open()
    with h.page.expect_download() as info:
        h.page.locator("a", has_text="Export CSV").click()
    assert info.value.suggested_filename == "decisions.csv"


def test_selection_bar_buttons_apply_to_selected(make: Any) -> None:
    h: Harness = make(people(5))
    h.open()
    page = h.page
    # header checkbox selects all targetable rows on the page
    page.locator("th label").click()
    expect(page.locator("#sel-n")).to_have_text("5", timeout=WAIT)
    expect(page.locator("#selected-count")).to_have_text("5", timeout=WAIT)
    # sel-act buttons become enabled; mark Remove applies to all five
    page.locator(".sel-act[data-state='remove']").click()
    expect(page.locator("#count-remove")).to_have_text("5", timeout=WAIT)
    assert set(h.states().values()) == {"remove"}


def test_clear_selection_button(make: Any) -> None:
    h: Harness = make(people(3))
    h.open()
    h.page.locator("th label").click()
    expect(h.page.locator("#sel-n")).to_have_text("3", timeout=WAIT)
    h.page.locator("#sel-clear").click()
    expect(h.page.locator("#sel-n")).to_have_text("0", timeout=WAIT)
    assert h.page.locator(".sel-act[data-state='remove']").is_disabled()


def test_select_all_has_hover_tooltip_and_indeterminate(make: Any) -> None:
    h: Harness = make(people(4))
    h.open()
    page = h.page
    label = page.locator("th label")
    assert label.get_attribute("title") == (
        "Select or deselect every targetable friend on this page"
    )
    # pick one row manually -> header checkbox shows indeterminate
    page.locator("tr.friend-row").nth(1).locator("input.pick").click()
    assert page.locator("#pick-page").evaluate("e => e.indeterminate")
    # sel buttons each carry a tooltip too
    assert page.locator(".sel-act[data-state='remove']").get_attribute("title")


def test_undo_button_in_selection_bar(make: Any) -> None:
    h: Harness = make(people(2))
    h.open()
    h.page.locator("tr.friend-row").nth(0).locator("button.act[data-state='keep']").click()
    expect(h.page.locator("#count-keep")).to_have_text("1", timeout=WAIT)
    h.page.locator("#undo").click()
    expect(h.page.locator("#count-keep")).to_have_text("0", timeout=WAIT)


def test_run_banner_pause_button_sets_control_flag(make: Any, tmp_path: Path) -> None:
    from datetime import UTC
    from datetime import datetime as dt

    h: Harness = make(people(2))
    with h.client as _:
        pass
    from f_offbook.store import Store

    with Store(h.config.db_path) as store:
        mid = store.create_manifest(
            h.scan,
            [("id:10000", "Friend 000", "https://www.facebook.com/profile.php?id=10000", "10000")],
            epoch=0,
            digest="x" * 64,
            now=dt.now(UTC),
        )
        store.create_execution(mid, dt.now(UTC))
    h.open()
    h.page.locator("#run-pause").click()
    expect(h.page.locator("#status")).to_contain_text("pause", timeout=WAIT)
    with Store(h.config.db_path) as store:
        assert store.get_flag("run_control") == "pause"
