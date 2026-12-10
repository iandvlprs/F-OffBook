import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from f_offbook import review
from f_offbook.config import Config, ensure_data_dirs, load_config
from f_offbook.facebook import FriendRecord
from f_offbook.review import create_app, safe_profile_url
from f_offbook.store import Store

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "test-token-123"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def rec(i: int, name: str | None = None) -> FriendRecord:
    return FriendRecord(
        name or f"Friend {i:03d}",
        f"https://www.facebook.com/profile.php?id={10000 + i}",
        str(10000 + i),
    )


def make_config(tmp_path: Path) -> Config:
    config = load_config(
        {"F_OFFBOOK_DATA_DIR": str(tmp_path / "d"), "F_OFFBOOK_REVIEW_PORT": str(PORT)}
    )
    ensure_data_dirs(config)
    return config


def save_scan(config: Config, records: list[FriendRecord], status: str = "complete") -> int:
    with Store(config.db_path) as store:
        return store.save_scan(
            "id:99999",
            records,
            status=status,
            displayed_count=len(records),
            warnings=["a <b>warning</b>"],
            started_at=NOW,
            ended_at=NOW,
        )


def friend_states(config: Config, scan_id: int) -> dict[str, str]:
    with Store(config.db_path) as store:
        return {f.display_name: f.review_state for f in store.list_friends(scan_id)}


def friend_ids(config: Config, scan_id: int) -> dict[str, str]:
    with Store(config.db_path) as store:
        return {f.display_name: f.id for f in store.list_friends(scan_id)}


class Ui:
    def __init__(self, client: TestClient, config: Config, scan_id: int) -> None:
        self.client, self.config, self.scan = client, config, scan_id
        self.csrf = re.search(
            r'name="csrf-token" content="([0-9a-f]+)"', client.get("/").text
        ).group(1)  # type: ignore[union-attr]

    def post(self, path: str, payload: Any = None, **kw: Any) -> Any:
        headers = {"Origin": BASE, "X-CSRF-Token": self.csrf, **kw.pop("headers", {})}
        if payload is not None and "content" not in kw:
            kw["json"] = payload
        return self.client.post(path, headers=headers, **kw)

    def decide(self, names: list[str], state: str) -> Any:
        ids = friend_ids(self.config, self.scan)
        return self.post(
            "/api/decide", {"scan": self.scan, "ids": [ids[n] for n in names], "state": state}
        )


def signed_in(config: Config) -> TestClient:
    client = TestClient(create_app(config, token=TOKEN, now=lambda: NOW), base_url=BASE)
    client.get(f"/?token={TOKEN}", follow_redirects=False)
    return client


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return make_config(tmp_path)


@pytest.fixture
def ui(config: Config) -> Iterator[Ui]:
    records = [rec(i) for i in range(60)] + [
        FriendRecord("Ghost Person", None, None, "fp"),
        rec(100, "<script>alert(1)</script>"),
        rec(101, '"><img src=x onerror=alert(1)>'),
    ]
    scan_id = save_scan(config, records)
    with signed_in(config) as client:
        yield Ui(client, config, scan_id)


# ---------------------------------------------------------------- security ---


def test_loopback_only_host_constant() -> None:
    assert review.HOST == "127.0.0.1"


def test_run_review_binds_loopback_and_keeps_token_out_of_logs(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import uvicorn

    captured: dict[str, Any] = {}

    class FakeServer:
        def __init__(self, cfg: uvicorn.Config) -> None:
            captured["cfg"] = cfg
            self.started = False
            self.should_exit = False

        def run(self) -> None:
            self.started = True
            captured["server"] = self

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    opened: list[str] = []
    review.run_review(config, browse=opened.append)
    cfg = captured["cfg"]
    assert cfg.host == "127.0.0.1"
    assert cfg.port == PORT
    assert cfg.access_log is False
    out = capsys.readouterr().out
    assert f"http://127.0.0.1:{PORT}/?token=" in out
    assert opened == [out.split("Review UI: ")[1].split()[0]]
    assert captured["server"].should_exit is True


def test_run_review_stops_server_when_browser_is_interrupted(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    servers: list[Any] = []

    class FakeServer:
        def __init__(self, cfg: uvicorn.Config) -> None:
            self.started = False
            self.should_exit = False
            servers.append(self)

        def run(self) -> None:
            self.started = True

    def interrupted(url: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    review.run_review(config, browse=interrupted)
    assert servers[0].should_exit is True


def test_run_review_fails_when_server_does_not_start(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    from f_offbook.errors import FOffBookError

    class DeadServer:
        started = False
        should_exit = False

        def __init__(self, cfg: uvicorn.Config) -> None:
            pass

        def run(self) -> None:
            return

    opened: list[str] = []
    monkeypatch.setattr(uvicorn, "Server", DeadServer)
    with pytest.raises(FOffBookError):
        review.run_review(config, browse=opened.append)
    assert opened == []


@pytest.mark.parametrize(
    "host", ["evil.com", "127.0.0.1", "127.0.0.1:9999", "localhost", "127.0.0.1.evil.com:8765", ""]
)
def test_bad_host_rejected(ui: Ui, host: str) -> None:
    assert ui.client.get("/", headers={"host": host}).status_code == 400


def test_localhost_host_header_allowed(ui: Ui) -> None:
    assert ui.client.get("/", headers={"host": f"localhost:{PORT}"}).status_code == 200


def test_no_session_means_401_everywhere(config: Config) -> None:
    save_scan(config, [rec(1)])
    client = TestClient(create_app(config, token=TOKEN), base_url=BASE)
    assert client.get("/").status_code == 401
    assert client.get("/export?scan=1&format=json").status_code == 401
    for path in ("/api/decide", "/api/undo", "/api/whitelist", "/api/decide-filtered"):
        assert client.post(path, json={}, headers={"Origin": BASE}).status_code == 401


def test_wrong_token_is_forbidden_and_sets_no_cookie(config: Config) -> None:
    client = TestClient(create_app(config, token=TOKEN), base_url=BASE)
    response = client.get("/?token=nope", follow_redirects=False)
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


def test_token_exchange_sets_hardened_cookie_and_strips_token(config: Config) -> None:
    client = TestClient(create_app(config, token=TOKEN), base_url=BASE)
    response = client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert TOKEN not in response.headers["set-cookie"]
    assert client.get("/").status_code == 200


def test_forged_cookie_rejected(config: Config) -> None:
    client = TestClient(create_app(config, token=TOKEN), base_url=BASE)
    client.cookies.set("frs", "guess")
    assert client.get("/").status_code == 401


@pytest.mark.parametrize(
    "origin", [None, "null", "http://evil.com", f"http://127.0.0.1:{PORT + 1}"]
)
def test_post_needs_matching_origin(ui: Ui, origin: str | None) -> None:
    headers = {"X-CSRF-Token": ui.csrf}
    if origin:
        headers["Origin"] = origin
    response = ui.client.post("/api/undo", json={"scan": ui.scan}, headers=headers)
    assert response.status_code == 403


def test_localhost_origin_allowed(ui: Ui) -> None:
    headers = {
        "Origin": f"http://localhost:{PORT}",
        "X-CSRF-Token": ui.csrf,
        "host": f"localhost:{PORT}",
    }
    assert ui.client.post("/api/undo", json={"scan": ui.scan}, headers=headers).status_code == 200


@pytest.mark.parametrize("csrf", [None, "", "deadbeef", "0" * 64])
def test_post_needs_csrf_token(ui: Ui, csrf: str | None) -> None:
    headers = {"Origin": BASE}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    response = ui.client.post("/api/undo", json={"scan": ui.scan}, headers=headers)
    assert response.status_code == 403
    assert response.json()["error"] == "bad CSRF token"


def test_csrf_token_is_not_the_session_cookie(ui: Ui) -> None:
    assert ui.csrf != ui.client.cookies.get("frs")


def test_security_headers_and_strict_csp(ui: Ui) -> None:
    response = ui.client.get("/")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "img-src 'self' data:" in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert ui.client.get("/static/review.js").headers["content-security-policy"] == csp


def test_page_has_no_inline_script_style_handlers_or_remote_resources(ui: Ui) -> None:
    html = ui.client.get("/").text
    assert not re.findall(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\son[a-z]+\s*=", html.replace("onerror=alert(1)", ""))
    assert "style=" not in html
    assert not re.findall(r"""(?:src|href)=["']https?://(?!www\.facebook\.com/)""", html)
    assert "<img" not in html.replace("&lt;img", "")


def test_untrusted_names_are_escaped(ui: Ui) -> None:
    html = ui.client.get("/?q=script").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    html = ui.client.get("/").text
    assert '"><img src=x' not in html
    assert "a <b>warning</b>" not in html and "a &lt;b&gt;warning&lt;/b&gt;" in html


def test_search_term_is_escaped_in_the_form(ui: Ui) -> None:
    html = ui.client.get('/?q="><script>x</script>').text
    assert "<script>x</script>" not in html


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://evil.com/x",
        "http://www.facebook.com/jane.doe",
        "",
        None,
        "https://www.facebook.com/jane.doe/friends",
    ],
)
def test_safe_profile_url_rejects_everything_but_canonical_profiles(url: str | None) -> None:
    assert safe_profile_url(url) is None


def test_safe_profile_url_accepts_canonical() -> None:
    assert (
        safe_profile_url("https://www.facebook.com/jane.doe/")
        == "https://www.facebook.com/jane.doe"
    )


def test_tampered_stored_url_is_never_rendered_as_a_link(config: Config) -> None:
    scan_id = save_scan(config, [rec(1)])
    with Store(config.db_path) as store:
        store._conn.execute("UPDATE friend SET canonical_url = 'javascript:alert(1)'")
    client = signed_in(config)
    html = client.get(f"/?scan={scan_id}").text
    assert "javascript:" not in html


def test_no_docs_or_openapi_endpoints(ui: Ui) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert ui.client.get(path).status_code in (404, 405)


# ----------------------------------------------------------------- features ---


def test_index_lists_counts_and_marks_non_targetable(ui: Ui) -> None:
    html = ui.client.get("/?per_page=200").text
    assert 'id="count-total">63<' in html
    assert 'id="count-non_targetable">1<' in html
    ghost = html[html.index("Ghost Person") :]
    ghost = ghost[: ghost.index("</tr>")]
    assert "non-targetable" in ghost and "no stable identifier" in ghost
    assert 'class="act"' not in ghost and 'class="pick"' not in ghost


def test_search_filter_sort_pagination(ui: Ui) -> None:
    assert ui.decide(["Friend 001", "Friend 002"], "keep").status_code == 200
    html = ui.client.get("/?q=friend 00&state=keep&per_page=25").text
    assert html.count('class="friend-row"') == 2
    html = ui.client.get("/?per_page=25").text
    assert html.count('class="friend-row"') == 25 and "Page 1 of 3" in html
    assert "Page 3 of 3" in ui.client.get("/?per_page=25&page=3").text
    assert "Page 3 of 3" in ui.client.get("/?per_page=25&page=99").text
    assert "Page 1 of 3" in ui.client.get("/?per_page=25&page=-4").text
    desc = ui.client.get("/?per_page=25&sort=name&dir=desc").text
    assert desc.index("Ghost Person") < desc.index("Friend 059") < desc.index("Friend 058")
    assert ui.client.get("/?state=non-targetable").text.count('class="friend-row"') == 1


@pytest.mark.parametrize("query", ["state=bogus", "sort=bogus", "dir=sideways"])
def test_bad_filters_rejected(ui: Ui, query: str) -> None:
    assert ui.client.get("/?" + query).status_code == 400


def test_empty_database_shows_guidance(config: Config) -> None:
    html = signed_in(config).get("/").text
    assert "No scan found" in html


def test_decide_updates_state_counts_and_persists_across_restart(ui: Ui) -> None:
    response = ui.decide(["Friend 001", "Friend 002"], "remove")
    assert response.status_code == 200
    assert response.json()["changed"] == 2
    assert response.json()["counts"]["remove"] == 2
    again = signed_in(ui.config)
    assert (
        Ui(again, ui.config, ui.scan).post("/api/undo", {"scan": ui.scan}).json()["reverted"] == 2
    )
    assert friend_states(ui.config, ui.scan)["Friend 001"] == "undecided"


def test_decide_rejects_bad_input_without_side_effects(ui: Ui) -> None:
    ids = friend_ids(ui.config, ui.scan)
    assert (
        ui.post(
            "/api/decide", {"scan": ui.scan, "ids": [ids["Friend 001"]], "state": "delete"}
        ).status_code
        == 400
    )
    assert (
        ui.post("/api/decide", {"scan": ui.scan, "ids": ["nope"], "state": "keep"}).status_code
        == 400
    )
    assert ui.post("/api/decide", {"scan": 999, "ids": [], "state": "keep"}).status_code == 404
    assert (
        ui.post(
            "/api/decide", {"scan": ui.scan, "ids": [ids["Ghost Person"]], "state": "remove"}
        ).status_code
        == 409
    )
    assert ui.post("/api/decide", {"ids": [], "state": "keep"}).status_code == 422
    assert set(friend_states(ui.config, ui.scan).values()) == {"undecided"}


def test_decide_rejects_ids_from_another_scan(ui: Ui) -> None:
    other = save_scan(ui.config, [rec(1, "Other Scan Person")])
    other_ids = friend_ids(ui.config, other)
    response = ui.post(
        "/api/decide", {"scan": ui.scan, "ids": [other_ids["Other Scan Person"]], "state": "remove"}
    )
    assert response.status_code == 400


def test_bulk_filtered_requires_exact_expected_count(ui: Ui) -> None:
    payload = {"scan": ui.scan, "q": "Friend 05", "list_state": "all", "state": "remove"}
    stale = ui.post("/api/decide-filtered", {**payload, "expected_count": 3})
    assert stale.status_code == 409 and "now 10" in stale.json()["error"]
    assert set(friend_states(ui.config, ui.scan).values()) == {"undecided"}
    assert ui.post("/api/decide-filtered", payload).status_code == 422
    ok = ui.post("/api/decide-filtered", {**payload, "expected_count": 10})
    assert ok.json()["changed"] == 10
    states = friend_states(ui.config, ui.scan)
    assert sum(1 for s in states.values() if s == "remove") == 10
    assert states["Friend 050"] == "remove" and states["Friend 049"] == "undecided"


def test_bulk_filtered_never_includes_non_targetable(ui: Ui) -> None:
    everything = {
        "scan": ui.scan,
        "q": "",
        "list_state": "all",
        "state": "remove",
        "expected_count": 62,
    }
    assert ui.post("/api/decide-filtered", everything).json()["changed"] == 62
    assert friend_states(ui.config, ui.scan)["Ghost Person"] == "undecided"
    assert ui.post("/api/decide-filtered", {**everything, "list_state": "bogus"}).status_code == 400


def test_bulk_is_one_undo_step(ui: Ui) -> None:
    payload = {
        "scan": ui.scan,
        "q": "Friend 0",
        "list_state": "all",
        "state": "keep",
        "expected_count": 60,
    }
    ui.post("/api/decide-filtered", payload)
    assert ui.post("/api/undo", {"scan": ui.scan}).json()["reverted"] == 60
    assert ui.post("/api/undo", {"scan": ui.scan}).json()["reverted"] == 0


def test_whitelist_blocked_for_incomplete_scans(config: Config) -> None:
    scan_id = save_scan(config, [rec(i) for i in range(5)], status="incomplete")
    client = signed_in(config)
    ui = Ui(client, config, scan_id)
    html = client.get("/").text
    assert "Not available: this scan is incomplete" in html and 'id="wl-go"' not in html
    count = len([1 for v in friend_states(config, scan_id).values() if v != "keep"])
    response = ui.post(
        "/api/whitelist", {"scan": scan_id, "confirm": "WHITELIST", "expected_count": count}
    )
    assert response.status_code == 409
    assert "incomplete" in response.json()["error"]
    assert set(friend_states(config, scan_id).values()) == {"undecided"}


def test_whitelist_needs_phrase_and_matching_count_then_marks_only_non_kept(ui: Ui) -> None:
    ui.decide(["Friend 001", "Friend 002"], "keep")
    ui.decide(["Friend 003"], "remove")
    assert 'id="wl-go"' in ui.client.get("/").text
    candidates = 63 - 1 - 2  # minus the non-targetable record and the two Keeps
    body = {"scan": ui.scan, "confirm": "WHITELIST", "expected_count": candidates}
    assert ui.post("/api/whitelist", {**body, "confirm": "whitelist"}).status_code == 400
    assert ui.post("/api/whitelist", {**body, "confirm": ""}).status_code == 400
    assert ui.post("/api/whitelist", {**body, "expected_count": candidates + 1}).status_code == 409
    assert friend_states(ui.config, ui.scan)["Friend 004"] == "undecided"
    response = ui.post("/api/whitelist", body)
    assert response.status_code == 200
    states = friend_states(ui.config, ui.scan)
    assert states["Friend 001"] == "keep" and states["Friend 002"] == "keep"
    assert states["Friend 004"] == "remove" and states["Ghost Person"] == "undecided"
    assert sum(1 for s in states.values() if s == "remove") == candidates
    assert ui.post("/api/undo", {"scan": ui.scan}).json()["reverted"] == candidates - 1
    assert friend_states(ui.config, ui.scan)["Friend 003"] == "remove"


def test_export_endpoints(ui: Ui) -> None:
    ui.decide(["Friend 001"], "keep")
    response = ui.client.get(f"/export?scan={ui.scan}&format=json")
    assert response.headers["content-disposition"] == 'attachment; filename="decisions.json"'
    decisions = {d["display_name"]: d["state"] for d in response.json()["decisions"]}
    assert decisions["Friend 001"] == "keep" and "Ghost Person" not in decisions
    csv_response = ui.client.get(f"/export?scan={ui.scan}&format=csv")
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert ui.client.get(f"/export?scan={ui.scan}&format=xml").status_code == 400
    assert ui.client.get("/export?scan=999&format=json").status_code == 404


def test_import_endpoint_round_trip_and_hardening(ui: Ui) -> None:
    ui.decide(["Friend 001"], "remove")
    exported = ui.client.get(f"/export?scan={ui.scan}&format=json").text
    ui.post("/api/undo", {"scan": ui.scan})
    assert friend_states(ui.config, ui.scan)["Friend 001"] == "undecided"
    ok = ui.post(
        f"/api/import?scan={ui.scan}&format=json",
        content=exported.encode(),
        headers={"Content-Type": "text/plain"},
    )
    assert ok.status_code == 200 and ok.json()["applied"] == 1
    assert friend_states(ui.config, ui.scan)["Friend 001"] == "remove"
    bad_format = ui.post(f"/api/import?scan={ui.scan}&format=xml", content=b"{}")
    assert bad_format.status_code == 400
    assert (
        ui.post(f"/api/import?scan={ui.scan}&format=json", content=b"\xff\xfe").status_code == 400
    )
    assert (
        ui.post(f"/api/import?scan={ui.scan}&format=json", content=b"not json").status_code == 400
    )
    assert ui.post("/api/import?scan=999&format=json", content=b"{}").status_code == 404
    assert ui.post("/api/import?format=json", content=b"{}").status_code == 422


def test_import_size_limit(ui: Ui, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review, "MAX_BODY_BYTES", 10)
    response = ui.post(f"/api/import?scan={ui.scan}&format=json", content=b"x" * 11)
    assert response.status_code == 413


def test_import_requires_csrf_and_origin(ui: Ui) -> None:
    url = f"/api/import?scan={ui.scan}&format=json"
    assert ui.client.post(url, content=b"{}", headers={"Origin": BASE}).status_code == 403
    assert ui.client.post(url, content=b"{}", headers={"X-CSRF-Token": ui.csrf}).status_code == 403


def test_get_requests_never_change_state(ui: Ui) -> None:
    before = friend_states(ui.config, ui.scan)
    for path in ("/", "/?state=keep", f"/export?scan={ui.scan}&format=csv", "/static/review.js"):
        ui.client.get(path)
    assert friend_states(ui.config, ui.scan) == before
    assert ui.client.get("/api/decide").status_code == 405
    assert json.dumps(before)


def test_framework_telemetry_is_explicitly_off_even_if_env_requests_it(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    app = create_app(config, token=TOKEN)
    telemetry = app._telemetry  # type: ignore[attr-defined]
    assert telemetry["auto_configure"] is False
    assert not any(telemetry[k] for k in ("tracing", "metrics", "logs", "operation_spans"))


def test_execution_control_endpoint_sets_and_requires_flag(config: Config, ui: "Ui") -> None:
    # no running execution -> 409
    res = ui.post("/api/execution/control", {"action": "pause"})
    assert res.status_code == 409
    with Store(config.db_path) as store:
        scan_id = store.latest_scan_id()
        assert scan_id is not None
        mid = store.create_manifest(
            scan_id,
            [("id:1", "A", "https://www.facebook.com/profile.php?id=1", "1")],
            epoch=0,
            digest="x" * 64,
            now=NOW,
        )
        eid = store.create_execution(mid, NOW)
    # bad action -> 400
    assert ui.post("/api/execution/control", {"action": "nuke"}).status_code == 400
    res = ui.post("/api/execution/control", {"action": "stop"})
    assert res.status_code == 200 and res.json()["execution"] == eid
    with Store(config.db_path) as store:
        assert store.get_flag("run_control") == "stop"


def test_control_requires_csrf_and_origin(config: Config, ui: "Ui") -> None:
    assert ui.client.post("/api/execution/control", json={"action": "pause"}).status_code == 403
    assert (
        ui.client.post(
            "/api/execution/control",
            json={"action": "pause"},
            headers={"Origin": "https://evil.example", "X-CSRF-Token": "tok"},
        ).status_code
        == 403
    )


def test_run_banner_shown_while_execution_runs(config: Config, ui: "Ui") -> None:
    assert "run-banner" not in ui.client.get("/").text
    with Store(config.db_path) as store:
        scan_id = store.latest_scan_id()
        assert scan_id is not None
        mid = store.create_manifest(
            scan_id,
            [("id:1", "A", "https://www.facebook.com/profile.php?id=1", "1")],
            epoch=0,
            digest="x" * 64,
            now=NOW,
        )
        store.create_execution(mid, NOW)
    page = ui.client.get("/")
    assert "run-banner" in page.text and "run-pause" in page.text and "run-stop" in page.text
