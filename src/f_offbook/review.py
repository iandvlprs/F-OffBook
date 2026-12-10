"""Local FastAPI/Jinja2 review UI (loopback only)."""

from __future__ import annotations

import hashlib
import hmac
import math
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.responses import Response

from .config import Config
from .errors import FOffBookError, InvalidProfileUrl, NotTargetable
from .facebook import canonicalize_profile_url
from .store import REVIEW_STATES, SORT_KEYS, STATE_FILTERS, Store

HOST = "127.0.0.1"
SERVER_START_TIMEOUT_S = 10.0
COOKIE = "frs"
WHITELIST_PHRASE = "WHITELIST"
PAGE_SIZES = (25, 50, 100, 200)
MAX_BODY_BYTES = 5_000_000
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
_PACKAGE = Path(__file__).parent


class DecideBody(BaseModel):
    scan: int
    ids: list[str] = Field(max_length=10_000)
    state: str


class DecideFilteredBody(BaseModel):
    scan: int
    q: str = ""
    list_state: str = "all"
    state: str
    expected_count: int


class UndoBody(BaseModel):
    scan: int


class ControlBody(BaseModel):
    action: str


class WhitelistBody(BaseModel):
    scan: int
    confirm: str
    expected_count: int


def safe_profile_url(url: str | None) -> str | None:
    """Only ever link to a re-validated canonical Facebook profile URL."""
    if not url:
        return None
    try:
        return canonicalize_profile_url(url).url
    except InvalidProfileUrl:
        return None


def create_app(
    config: Config,
    *,
    token: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )
    app.state.token = token or secrets.token_urlsafe(32)
    app.state.cookie = secrets.token_urlsafe(32)
    hosts = {f"{HOST}:{config.review_port}", f"localhost:{config.review_port}"}
    origins = {f"http://{host}" for host in hosts}
    templates = Jinja2Templates(directory=str(_PACKAGE / "templates"))
    app.mount("/static", StaticFiles(directory=str(_PACKAGE / "static")), name="static")

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.headers.get("host", "").lower() not in hosts:
            return PlainTextResponse("bad host", status_code=400)
        if request.method not in ("GET", "HEAD") and request.headers.get("origin") not in origins:
            return PlainTextResponse("bad origin", status_code=403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def session_ok(request: Request) -> bool:
        return hmac.compare_digest(request.cookies.get(COOKIE, ""), app.state.cookie)

    def csrf_token() -> str:
        return hmac.new(app.state.cookie.encode(), b"csrf", hashlib.sha256).hexdigest()

    def api_guard(request: Request) -> None:
        if not session_ok(request):
            raise HTTPException(status_code=401, detail="not signed in")
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), csrf_token()):
            raise HTTPException(status_code=403, detail="bad CSRF token")

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    def require_scan(store: Store, scan_id: int) -> Any:
        scan = store.get_scan(scan_id)
        if scan is None:
            raise HTTPException(status_code=404, detail="unknown scan")
        return scan

    def require_state(state: str) -> None:
        if state not in REVIEW_STATES:
            raise HTTPException(status_code=400, detail="unknown review state")

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        token: str | None = None,
        q: str = "",
        state: str = "all",
        sort: str = "name",
        dir: str = "asc",
        page: int = 1,
        per_page: int | None = None,
        scan: int | None = None,
    ) -> Response:
        if token is not None:
            if not hmac.compare_digest(token, app.state.token):
                return PlainTextResponse("forbidden", status_code=403)
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(
                COOKIE, app.state.cookie, httponly=True, samesite="strict", path="/"
            )
            return response
        if not session_ok(request):
            return PlainTextResponse(
                "Not signed in. Open the URL printed by `f-offbook review`.", status_code=401
            )
        size = per_page if per_page in PAGE_SIZES else min(max(config.review_page_size, 1), 200)
        if state not in STATE_FILTERS or sort not in SORT_KEYS or dir not in ("asc", "desc"):
            return PlainTextResponse("bad filter", status_code=400)
        with Store(config.db_path) as store:
            scan_id = scan if scan is not None else store.latest_scan_id()
            scan_row = None if scan_id is None else store.get_scan(scan_id)
            ctx: dict[str, Any] = {"csrf": csrf_token(), "scan": scan_row}
            running = store.running_execution()
            if running is not None:
                ctx["running_execution"] = running
            if scan_row is not None:
                rows = store.query_friends(
                    scan_row.id, q=q, state=state, sort=sort, descending=dir == "desc"
                )
                pages = max(1, math.ceil(len(rows) / size))
                page = min(max(page, 1), pages)
                shown = rows[(page - 1) * size : page * size]
                base = {"q": q, "state": state, "sort": sort, "dir": dir, "per_page": size}
                if scan is not None:
                    base["scan"] = scan_row.id

                def link(n: int) -> str:
                    return "/?" + urlencode({**base, "page": n})

                ctx.update(
                    rows=[
                        {
                            "id": r.id,
                            "name": r.display_name,
                            "url": safe_profile_url(r.canonical_url),
                            "state": r.review_state,
                            "targetable": r.targetable,
                        }
                        for r in shown
                    ],
                    counts=store.state_counts(scan_row.id),
                    matching=len(rows),
                    match_targetable=sum(1 for r in rows if r.targetable),
                    whitelist_count=len(store.whitelist_candidates(scan_row.id)),
                    can_whitelist=scan_row.status == "complete",
                    page=page,
                    pages=pages,
                    prev_url=link(page - 1) if page > 1 else None,
                    next_url=link(page + 1) if page < pages else None,
                    filters={"q": q, "state": state, "sort": sort, "dir": dir, "per_page": size},
                    states=REVIEW_STATES,
                    state_filters=STATE_FILTERS,
                    sorts=SORT_KEYS,
                    page_sizes=PAGE_SIZES,
                    phrase=WHITELIST_PHRASE,
                )
        return templates.TemplateResponse(request, "index.html", ctx)

    @app.post("/api/decide")
    def decide(body: DecideBody, _: None = Depends(api_guard)) -> dict[str, Any]:
        require_state(body.state)
        with Store(config.db_path) as store:
            require_scan(store, body.scan)
            members = {row.id for row in store.list_friends(body.scan)}
            if not set(body.ids) <= members:
                raise HTTPException(status_code=400, detail="unknown friend in request")
            try:
                changed = store.decide(body.ids, body.state, now())
            except NotTargetable as exc:
                raise HTTPException(status_code=409, detail="non-targetable record") from exc
            return {"changed": changed, "counts": store.state_counts(body.scan)}

    @app.post("/api/decide-filtered")
    def decide_filtered(body: DecideFilteredBody, _: None = Depends(api_guard)) -> dict[str, Any]:
        require_state(body.state)
        if body.list_state not in STATE_FILTERS:
            raise HTTPException(status_code=400, detail="unknown filter")
        with Store(config.db_path) as store:
            require_scan(store, body.scan)
            rows = store.query_friends(body.scan, q=body.q, state=body.list_state)
            targets = [r.id for r in rows if r.targetable]
            if len(targets) != body.expected_count:
                raise HTTPException(
                    status_code=409,
                    detail=f"the match count changed (now {len(targets)}); reload and retry",
                )
            changed = store.decide(targets, body.state, now())
            return {"changed": changed, "counts": store.state_counts(body.scan)}

    @app.post("/api/undo")
    def undo(body: UndoBody, _: None = Depends(api_guard)) -> dict[str, Any]:
        with Store(config.db_path) as store:
            require_scan(store, body.scan)
            reverted = store.undo_last(body.scan, now())
            return {"reverted": reverted, "counts": store.state_counts(body.scan)}

    @app.post("/api/whitelist")
    def whitelist(body: WhitelistBody, _: None = Depends(api_guard)) -> dict[str, Any]:
        with Store(config.db_path) as store:
            scan = require_scan(store, body.scan)
            if scan.status != "complete":
                raise HTTPException(
                    status_code=409, detail="whitelist mode is not available for incomplete scans"
                )
            if body.confirm != WHITELIST_PHRASE:
                raise HTTPException(status_code=400, detail="confirmation phrase is wrong")
            targets = store.whitelist_candidates(body.scan)
            if len(targets) != body.expected_count:
                raise HTTPException(
                    status_code=409,
                    detail=f"the count changed (now {len(targets)}); reload and retry",
                )
            changed = store.decide(targets, "remove", now())
            return {"changed": changed, "counts": store.state_counts(body.scan)}

    @app.post("/api/import")
    async def import_decisions(
        request: Request, scan: int, format: str, _: None = Depends(api_guard)
    ) -> dict[str, Any]:
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="file too large")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail="file is not UTF-8") from exc
        with Store(config.db_path) as store:
            require_scan(store, scan)
            try:
                result = store.import_decisions(scan, text, format, now())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {
                "applied": result.applied,
                "unchanged": result.unchanged,
                "not_in_scan": result.not_in_scan,
                "invalid": result.invalid,
                "counts": store.state_counts(scan),
            }

    @app.post("/api/execution/control")
    def execution_control(body: ControlBody, _: None = Depends(api_guard)) -> dict[str, Any]:
        if body.action not in ("pause", "stop"):
            raise HTTPException(status_code=400, detail="action must be pause or stop")
        with Store(config.db_path) as store:
            running = store.running_execution()
            if running is None:
                raise HTTPException(status_code=409, detail="no execution is running")
            store.set_flag("run_control", body.action)
            return {"execution": running.id, "action": body.action}

    @app.get("/export")
    def export(request: Request, scan: int, format: str = "json") -> Response:
        if not session_ok(request):
            return PlainTextResponse("not signed in", status_code=401)
        if format not in ("json", "csv"):
            return PlainTextResponse("bad format", status_code=400)
        with Store(config.db_path) as store:
            if store.get_scan(scan) is None:
                return PlainTextResponse("unknown scan", status_code=404)
            text = store.export_decisions(scan, format)
        media = "application/json" if format == "json" else "text/csv"
        return Response(
            text,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="decisions.{format}"'},
        )

    return app


def run_review(config: Config, *, browse: Callable[[str], None] | None = None) -> None:
    """Serve the review UI on loopback only (the host is not configurable).

    The UI is shown in a plain browser window; the server stops when that window closes.
    """
    import uvicorn

    from .browser import browse_until_closed

    token = secrets.token_urlsafe(32)
    url = f"http://{HOST}:{config.review_port}/?token={token}"
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(config, token=token),
            host=HOST,
            port=config.review_port,
            log_level="warning",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, name="review-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + SERVER_START_TIMEOUT_S
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        server.should_exit = True
        raise FOffBookError(f"review server did not start on {HOST}:{config.review_port}")
    print(f"Review UI: {url}", flush=True)
    print("Opening a browser window; close it when you are done (Ctrl-C also stops).", flush=True)
    try:
        (browse or browse_until_closed)(url)
    except KeyboardInterrupt:
        print("interrupted", flush=True)
    finally:
        server.should_exit = True
        thread.join(SERVER_START_TIMEOUT_S)
    print("Review finished.", flush=True)
