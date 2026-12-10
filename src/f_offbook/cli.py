"""Command-line interface. Exit codes are defined in errors.py and documented in the README."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import shutil
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Page

from . import __version__
from .browser import (
    HOME_URL,
    check_language,
    detect_account,
    navigate,
    open_session,
    open_shared_session,
    open_tab,
    verify_account,
    wait_for_login,
)
from .config import FILE_MODE, Config, ensure_data_dirs, load_config
from .errors import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_STOP_CONDITION,
    EXIT_USER_ABORT,
    ConfigError,
    FOffBookError,
    NotImplementedYetError,
    StopCondition,
    UserAbort,
)
from .facebook import (
    PlaywrightFriendsSource,
    PlaywrightRemovalDriver,
    extract_numeric_id,
    friends_list_url,
    scan_friends,
)
from .log import LOGGER_NAME, setup_logging, shutdown_logging
from .manifest import (
    APPROVAL_METHOD,
    ManifestTarget,
    canonical_payload,
    freshness,
    manifest_digest,
    plan_targets,
    resolve_ids,
)
from .review import run_review
from .runner import (
    InstanceLock,
    RunResult,
    reconcile_execution,
    run_execution,
    run_execution_parallel,
)
from .store import ManifestRow, Store

COMMANDS: dict[str, str] = {
    "scan": "read-only scan of the friends list",
    "review": "start the local review UI",
    "execute": "remove the friends you marked Remove",
    "resume": "reconcile and resume an interrupted execution",
    "reconcile": "read-only reconciliation of attempted records",
    "report": "show the outcome report",
    "export": "export review decisions",
    "import": "import review decisions",
    "purge-local": "delete local runtime data",
}


MAX_WINDOWS = 10


def _windows_count(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from exc
    if not 1 <= value <= MAX_WINDOWS:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_WINDOWS}")
    return value


def _add_windows_option(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "-w",
        "--windows",
        type=_windows_count,
        default=1,
        metavar="N",
        help=(
            f"removal tabs working in parallel, 1-{MAX_WINDOWS} (default 1); the min delay "
            "applies per tab and a stop condition ends only the tab that hit it"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="f-offbook", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--data-dir", help="runtime data directory (default ~/.local/f-offbook)")
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ERROR or CRITICAL")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in COMMANDS.items():
        command = sub.add_parser(name, help=help_text)
        if name == "execute":
            command.add_argument(
                "manifest_id",
                type=int,
                nargs="?",
                help="existing manifest to run (default: build one from the current Remove marks)",
            )
            command.add_argument(
                "--resolve-ids",
                action="store_true",
                help="visit each target profile read-only first to capture its numeric ID",
            )
            _add_windows_option(command)
        elif name == "report":
            command.add_argument(
                "--all",
                action="store_true",
                help="also list superseded manifests",
            )
        elif name == "resume":
            command.add_argument(
                "execution_id", type=int, nargs="?", help="execution to resume (default: latest)"
            )
            _add_windows_option(command)
        elif name == "reconcile":
            command.add_argument(
                "execution_id", type=int, nargs="?", help="execution to reconcile (default: latest)"
            )
            command.add_argument(
                "--resolve",
                nargs=2,
                metavar=("FRIEND_KEY", "STATE"),
                help="manually resolve an uncertain attempt",
            )
        elif name == "export":
            command.add_argument("--format", choices=("json", "csv"), default="json")
            command.add_argument("--output", help="file to write (default: data dir exports/)")
        elif name == "purge-local":
            command.add_argument(
                "--include-profile",
                action="store_true",
                help="also delete the browser profile (your sign-in); the browser must be closed",
            )
        elif name == "import":
            command.add_argument("file", help="decisions file exported by this tool")
            command.add_argument("--format", choices=("json", "csv"), help="default: by extension")
    return parser


MAX_IMPORT_BYTES = 5_000_000


def _latest_scan_id(store: Store) -> int:
    scan_id = store.latest_scan_id()
    if scan_id is None:
        raise FOffBookError("no scan found; run `scan` first")
    return scan_id


RESOLVE_VISIT_DELAY_S = 1.5


def _resolve_numeric_ids(config: Config, targets: list[ManifestTarget]) -> list[ManifestTarget]:
    """Paced, read-only profile visits to capture numeric IDs; the account is rechecked."""
    missing = sum(1 for t in targets if t.platform_id is None)
    if not missing:
        return targets
    print(f"resolving numeric IDs for {missing} target(s) (read-only profile visits)")
    with open_session(config) as page:
        navigate(page, HOME_URL)
        wait_for_login(page, config)
        check_language(page)
        account = detect_account(page, config)
        with Store(config.db_path) as store:
            verify_account(store.latest_account_key(), account)
        visited = 0

        def fetch(target: ManifestTarget) -> str | None:
            nonlocal visited
            if visited:
                time.sleep(RESOLVE_VISIT_DELAY_S)
            visited += 1
            navigate(page, target.canonical_url)
            check_language(page)
            return extract_numeric_id(page, int(config.locator_timeout_s * 1000))

        resolved = resolve_ids(targets, fetch)
    found = sum(1 for t in resolved if t.platform_id is not None)
    print(f"numeric IDs: {found} of {len(resolved)} target(s) resolved")
    return resolved


def _checked_manifest(store: Store, manifest_id: int, config: Config, now: datetime) -> ManifestRow:
    """Fail-closed manifest gate: approved, fresh, digest intact."""
    from .manifest import freshness  # local import keeps cli.py readable

    manifest = store.get_manifest(manifest_id)
    if manifest is None:
        raise FOffBookError(f"no manifest {manifest_id}")
    problems = freshness(store, manifest, config, now)
    if problems:
        raise FOffBookError(f"manifest {manifest_id} cannot run: {'; '.join(problems)}")
    from .manifest import ManifestTarget, canonical_payload, manifest_digest

    targets = store.manifest_targets(manifest_id)
    recomputed = manifest_digest(
        canonical_payload(
            [
                ManifestTarget(t.friend_key, t.display_name, t.canonical_url, t.platform_id)
                for t in targets
            ]
        )
    )
    if recomputed != manifest.digest:
        raise FOffBookError(f"manifest {manifest_id} digest mismatch; refusing to run")
    return manifest


def _confirm_count(expected: int, prompt: str) -> None:
    try:
        answer = input(prompt)
    except EOFError as exc:
        raise UserAbort("no confirmation given") from exc
    if answer != str(expected):
        raise UserAbort("confirmation did not match; nothing was executed")


def _open_verified_session(
    config: Config, account_key: str
) -> tuple[contextlib.AbstractContextManager[Page], Page]:
    """Browser session with sign-in, language and account checks; must be held in a lock."""
    session = open_session(config)
    page = session.__enter__()
    try:
        navigate(page, HOME_URL)
        wait_for_login(page, config)
        check_language(page)
        account = detect_account(page, config)
        verify_account(account_key, account)
    except BaseException:
        session.__exit__(None, None, None)
        raise
    return session, page


def _open_shared_verified_session(
    config: Config, account_key: str
) -> tuple[contextlib.AbstractContextManager[tuple[Page, str]], Page, str]:
    """Like _open_verified_session, with the loopback endpoint extra tabs connect to."""
    session = open_shared_session(config)
    page, endpoint = session.__enter__()
    try:
        navigate(page, HOME_URL)
        wait_for_login(page, config)
        check_language(page)
        account = detect_account(page, config)
        verify_account(account_key, account)
    except BaseException:
        session.__exit__(None, None, None)
        raise
    return session, page, endpoint


@contextlib.contextmanager
def _removal_session(
    config: Config, account_key: str, windows: int
) -> Iterator[tuple[PlaywrightRemovalDriver, str | None]]:
    """Verified browser session plus a driver for its first tab (and the endpoint if shared)."""
    endpoint: str | None = None
    session: contextlib.AbstractContextManager[Any]
    if windows > 1:
        session, page, endpoint = _open_shared_verified_session(config, account_key)
    else:
        session, page = _open_verified_session(config, account_key)
    try:
        yield PlaywrightRemovalDriver(page, int(config.locator_timeout_s * 1000)), endpoint
    finally:
        session.__exit__(None, None, None)


@contextlib.contextmanager
def _tab_driver(config: Config, endpoint: str) -> Iterator[PlaywrightRemovalDriver]:
    with open_tab(config, endpoint) as page:
        yield PlaywrightRemovalDriver(page, int(config.locator_timeout_s * 1000))


def _run_removals(
    config: Config,
    store: Store,
    execution_id: int,
    driver: PlaywrightRemovalDriver,
    endpoint: str | None,
    windows: int,
) -> RunResult:
    if endpoint is None:
        return run_execution(store, execution_id, driver, config)
    print(f"working in {windows} tabs")
    return run_execution_parallel(
        config, execution_id, lambda: _tab_driver(config, endpoint), windows
    )


def _ensure_manifest(
    store: Store, scan_id: int, targets: list[ManifestTarget], now: datetime
) -> ManifestRow:
    """Reuse the manifest matching this exact target set, or create it."""
    digest = manifest_digest(canonical_payload(targets))
    manifest = store.manifest_by_digest(scan_id, digest)
    if manifest is None:
        scan = store.get_scan(scan_id)
        assert scan is not None
        manifest = store.get_manifest(
            store.create_manifest(
                scan_id,
                [(t.friend_key, t.display_name, t.canonical_url, t.platform_id) for t in targets],
                epoch=store.decision_epoch(scan.account_key),
                digest=digest,
                now=now,
            )
        )
    assert manifest is not None
    return manifest


def _cmd_execute(args: argparse.Namespace, config: Config) -> int:
    now = datetime.now(UTC)
    scan_id: int | None = None
    with Store(config.db_path) as store:
        if args.manifest_id is None:
            scan_id = _latest_scan_id(store)
            targets = plan_targets(store, scan_id)
            if not targets:
                raise FOffBookError("no friends are marked Remove; mark them in `review` first")
        else:
            if store.get_manifest(args.manifest_id) is None:
                raise FOffBookError(f"no manifest {args.manifest_id}")
            targets = [
                ManifestTarget(t.friend_key, t.display_name, t.canonical_url, t.platform_id)
                for t in store.manifest_targets(args.manifest_id)
            ]
    if args.manifest_id is None and args.resolve_ids:
        with InstanceLock(config.lock_path):
            targets = _resolve_numeric_ids(config, targets)
    with Store(config.db_path) as store:
        manifest: ManifestRow | None
        if args.manifest_id is None:
            assert scan_id is not None
            manifest = _ensure_manifest(store, scan_id, targets, now)
        else:
            manifest = store.get_manifest(args.manifest_id)
        assert manifest is not None
        problems = [p for p in freshness(store, manifest, config, now) if p != "not approved"]
        if problems:
            raise FOffBookError(f"manifest {manifest.id} cannot run: {'; '.join(problems)}")
        print(
            f"{len(targets)} friend(s) marked for removal "
            f"(manifest {manifest.id}, scan {manifest.scan_id}):"
        )
        for t in targets:
            ident = f"id:{t.platform_id}" if t.platform_id else "no numeric id"
            print(f"  {t.display_name} — {t.friend_key} ({ident})")
        _confirm_count(
            len(targets),
            f"Type the target count ({len(targets)}) to "
            + ("" if manifest.approved else "approve and ")
            + "execute on Facebook: ",
        )
        if not manifest.approved:
            store.approve_manifest(manifest.id, now, APPROVAL_METHOD)
        manifest = _checked_manifest(store, manifest.id, config, now)
    with InstanceLock(config.lock_path):
        with Store(config.db_path) as store:
            backup = store.backup(config.backups_dir, now)
            settled = store.settle_stale_attempts(now)
            account_key = manifest.account_key
        print(f"database backed up to {backup}")
        if settled:
            print(f"settled {settled} stale in-progress attempt(s) to uncertain")
        with _removal_session(config, account_key, args.windows) as (driver, endpoint):
            with Store(config.db_path) as store:
                execution_id = store.create_execution(manifest.id, datetime.now(UTC))
                result = _run_removals(config, store, execution_id, driver, endpoint, args.windows)
    print(
        f"execution {result.execution_id}: {result.status}"
        + (f" ({result.reason})" if result.reason else "")
    )
    for state, count in sorted(result.counts.items()):
        print(f"  {state}: {count}")
    if result.status in ("stopped", "failed"):
        raise StopCondition(result.reason or "execution stopped")
    return EXIT_OK


def _cmd_reconcile(args: argparse.Namespace, config: Config) -> int:
    now = datetime.now(UTC)
    with Store(config.db_path) as store:
        execution = (
            store.get_execution(args.execution_id)
            if args.execution_id
            else store.latest_execution()
        )
        if execution is None:
            raise FOffBookError("no execution to reconcile")
        if args.resolve:
            key, state = args.resolve
            if state not in ("verified_removed", "skipped", "failed", "uncertain"):
                raise FOffBookError("state must be verified_removed, skipped, failed or uncertain")
            hits = [a for a in store.attempts(execution.id) if a.friend_key == key]
            if not hits:
                raise FOffBookError(f"no attempt for {key} in execution {execution.id}")
            store.set_attempt_state(hits[0].id, state, now, reason="manual resolution")
            if state in ("verified_removed", "already_absent"):
                store.remove_friend_records(key)
            print(f"{key} -> {state} (manual)")
            return EXIT_OK
    with InstanceLock(config.lock_path):
        with Store(config.db_path) as store:
            settled = store.settle_stale_attempts(now)
            execution = store.get_execution(execution.id)
            assert execution is not None
        if settled:
            print(f"settled {settled} stale in-progress attempt(s) to uncertain")
        session, page = _open_verified_session(config, execution.account_key)
        try:
            with Store(config.db_path) as store:
                driver = PlaywrightRemovalDriver(page, int(config.locator_timeout_s * 1000))
                updated = reconcile_execution(store, execution.id, driver)
        finally:
            session.__exit__(None, None, None)
        with Store(config.db_path) as store:
            left = store.attempts(execution.id, ["uncertain", "in_progress"])
    print(
        f"reconciled execution {execution.id}: {updated['verified_removed']} verified, "
        f"{updated['failed']} failed, {updated['still_uncertain']} still uncertain"
    )
    for attempt in left:
        print(f"  still uncertain: {attempt.friend_key} ({attempt.display_name})")
        print(f"    resolve with: reconcile --resolve '{attempt.friend_key}' <state>")
    return EXIT_OK


def _cmd_resume(args: argparse.Namespace, config: Config) -> int:
    now = datetime.now(UTC)
    with Store(config.db_path) as store:
        execution = (
            store.get_execution(args.execution_id)
            if args.execution_id
            else store.latest_execution()
        )
        if execution is None:
            raise FOffBookError("no execution to resume")
        execution_id = execution.id
        manifest = _checked_manifest(store, execution.manifest_id, config, now)
    with InstanceLock(config.lock_path):
        with Store(config.db_path) as store:
            settled = store.settle_stale_attempts(now)
            backup = store.backup(config.backups_dir, now)
        if settled:
            print(f"settled {settled} stale in-progress attempt(s) to uncertain")
        print(f"database backed up to {backup}")
        with _removal_session(config, manifest.account_key, args.windows) as (driver, endpoint):
            with Store(config.db_path) as store:
                updated = reconcile_execution(store, execution_id, driver)
                if updated["still_uncertain"]:
                    left = store.attempts(execution_id, ["uncertain"])
                    keys = ", ".join(a.friend_key for a in left)
                    raise StopCondition(
                        f"{updated['still_uncertain']} record(s) need manual resolution "
                        f"before resume: {keys}"
                    )
                pending = store.attempts(execution_id, ["pending"])
                if not pending:
                    print("nothing left to resume")
                    result = None
                else:
                    store._conn.execute(
                        "UPDATE execution SET status = 'running', ended_at = NULL,"
                        " stop_reason = NULL WHERE id = ?",
                        (execution_id,),
                    )
                    result = _run_removals(
                        config, store, execution_id, driver, endpoint, args.windows
                    )
    if result is None:
        return EXIT_OK
    print(
        f"execution {result.execution_id}: {result.status}"
        + (f" ({result.reason})" if result.reason else "")
    )
    for state, count in sorted(result.counts.items()):
        print(f"  {state}: {count}")
    if result.status in ("stopped", "failed"):
        raise StopCondition(result.reason or "execution stopped")
    return EXIT_OK


def _cmd_report(args: argparse.Namespace, config: Config) -> int:
    now = datetime.now(UTC)
    with Store(config.db_path) as store:
        scan_id = _latest_scan_id(store)
        scan = store.get_scan(scan_id)
        assert scan is not None
        counts = store.state_counts(scan_id)
        print(
            f"scan {scan_id}: {scan.friend_count} friends "
            f"(displayed {scan.displayed_count if scan.displayed_count is not None else 'n/a'}), "
            f"status {scan.status}, account {scan.account_key}, ended {scan.ended_at}"
        )
        print(
            "decisions: "
            + ", ".join(
                f"{k} {counts[k]}" for k in ("undecided", "keep", "remove", "non_targetable")
            )
        )
        manifests = store.list_manifests()
        current: list[tuple[ManifestRow, list[str]]] = []
        stale: list[tuple[ManifestRow, list[str]]] = []
        for m in manifests:
            problems = [p for p in freshness(store, m, config, now) if p != "not approved"]
            (stale if problems else current).append((m, problems))
        print("manifests:")
        for m, _ in current:
            state = (
                f"approved ({m.approval_method} at {m.approved_at})"
                if m.approved
                else "draft (not approved)"
            )
            marker = "" if m.scan_id == scan_id else "  (older scan)"
            print(
                f"  {m.id}: {m.created_at}  targets {m.target_count}  "
                f"sha256:{m.digest[:16]}…  {state}{marker}"
            )
        if not manifests:
            print("  (none)")
        elif stale:
            if args.all:
                for m, problems in stale:
                    print(
                        f"  {m.id}: {m.created_at}  targets {m.target_count}  "
                        f"sha256:{m.digest[:16]}…  superseded "
                        f"[not executable: {'; '.join(problems)}]"
                    )
            else:
                print(f"  ({len(stale)} superseded manifest(s) hidden; `report --all` shows them)")
        executions = [
            row for row in store._conn.execute("SELECT id FROM execution ORDER BY id").fetchall()
        ]
        if executions:
            print("executions:")
            for (eid,) in executions:
                execution = store.get_execution(eid)
                assert execution is not None
                print(
                    f"  {execution.id}: manifest {execution.manifest_id}, "
                    f"started {execution.started_at}, status {execution.status}"
                    + (f" ({execution.stop_reason})" if execution.stop_reason else "")
                )
                for a in store.attempts(execution.id):
                    detail = a.reason or a.evidence or "-"
                    print(f"    {a.ordinal + 1}. {a.display_name} — {a.state} ({detail})")
    return EXIT_OK


def _cmd_review(config: Config) -> int:
    with Store(config.db_path) as store:
        _latest_scan_id(store)
    run_review(config)
    return EXIT_OK


def _cmd_export(args: argparse.Namespace, config: Config) -> int:
    with Store(config.db_path) as store:
        scan_id = _latest_scan_id(store)
        text = store.export_decisions(scan_id, args.format)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = (
        Path(args.output)
        if args.output
        else config.exports_dir / f"decisions-{stamp}.{args.format}"
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    path.chmod(FILE_MODE)
    print(f"exported decisions for scan {scan_id} to {path}")
    return EXIT_OK


def _cmd_import(args: argparse.Namespace, config: Config) -> int:
    path = Path(args.file)
    fmt = args.format or ("csv" if path.suffix.lower() == ".csv" else "json")
    try:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise FOffBookError(f"{path} is larger than {MAX_IMPORT_BYTES} bytes")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FOffBookError(f"cannot read {path}: {exc}") from exc
    with Store(config.db_path) as store:
        scan_id = _latest_scan_id(store)
        try:
            result = store.import_decisions(scan_id, text, fmt, datetime.now(UTC))
        except ValueError as exc:
            raise FOffBookError(str(exc)) from exc
    print(
        f"imported into scan {scan_id}: {result.applied} applied, {result.unchanged} unchanged, "
        f"{result.not_in_scan} not in this scan, {result.invalid} invalid"
    )
    return EXIT_OK


def _cmd_scan(config: Config) -> int:
    with InstanceLock(config.lock_path):
        return _scan_locked(config)


def _scan_locked(config: Config) -> int:
    started = datetime.now(UTC)
    with Store(config.db_path) as store:
        backup = store.backup(config.backups_dir, started)
        store.wipe_all()
    print(f"all previous records deleted (backup: {backup})")
    with open_session(config) as page:
        navigate(page, HOME_URL)
        wait_for_login(page, config)
        check_language(page)
        account = detect_account(page, config)
        with Store(config.db_path) as store:
            verify_account(store.latest_account_key(), account)
            navigate(page, friends_list_url(account))
            check_language(page)
            scan_id = store.begin_scan(account.key, started)
            result = scan_friends(
                PlaywrightFriendsSource(
                    page, own=account, timeout_ms=config.locator_timeout_s * 1000
                ),
                config,
                on_records=lambda records: store.upsert_scan_friends(scan_id, records),
            )
            store.finish_scan(
                scan_id,
                status=result.status,
                displayed_count=result.displayed_count,
                warnings=result.warnings,
                ended_at=datetime.now(UTC),
            )
    print(
        f"scan {scan_id}: {len(result.records)} friends, status {result.status}, "
        f"displayed count {result.displayed_count if result.displayed_count is not None else 'n/a'}"
    )
    for warning in result.warnings:
        print(f"warning: {warning}")
    if result.stop_reason:
        raise StopCondition(result.stop_reason)
    return EXIT_OK


PURGE_PHRASE = "PURGE"


def _browser_running(profile_dir: Path) -> bool:
    """True if Chromium's SingletonLock names a live process (a stale lock does not count)."""
    lock = profile_dir / "SingletonLock"
    if not lock.is_symlink():
        return False
    try:
        pid = int(os.readlink(lock).rsplit("-", 1)[-1])
        os.kill(pid, 0)
    except (ValueError, ProcessLookupError, OSError):
        return False
    return True


def _purge_targets(config: Config, include_profile: bool) -> list[Path]:
    db = config.db_path
    files = [db, *(db.with_name(db.name + suffix) for suffix in ("-journal", "-wal", "-shm"))]
    dirs = [config.backups_dir, config.exports_dir, config.screenshots_dir, config.logs_dir]
    if include_profile:
        dirs.append(config.profile_dir)
    return [path for path in (*files, *dirs) if path.is_symlink() or path.exists()]


def _describe(path: Path) -> str:
    if path.is_dir() and not path.is_symlink():
        items = [p for p in path.rglob("*") if p.is_file()]
        return f"{path.name}/ ({len(items)} files, {sum(p.stat().st_size for p in items)} bytes)"
    return f"{path.name} ({path.stat().st_size} bytes)" if path.exists() else path.name


def _cmd_purge(args: argparse.Namespace, config: Config) -> int:
    with InstanceLock(config.lock_path):
        if args.include_profile and _browser_running(config.profile_dir):
            raise FOffBookError("the browser profile is in use; close the browser first")
        targets = _purge_targets(config, args.include_profile)
        if not targets:
            print("nothing to purge")
            return EXIT_OK
        for path in targets:
            if path.is_symlink():
                raise FOffBookError(f"refusing to purge a symlink: {path.name}")
        print(f"This will permanently delete from {config.data_dir}:")
        for path in targets:
            print(f"  {_describe(path)}")
        if not args.include_profile:
            print("(profile and config.toml are kept; --include-profile also deletes the profile)")
        try:
            answer = input(f"Type {PURGE_PHRASE} to confirm: ")
        except EOFError as exc:
            raise UserAbort("no confirmation given") from exc
        if answer != PURGE_PHRASE:
            raise UserAbort("confirmation did not match; nothing was deleted")
        shutdown_logging()
        for path in targets:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        ensure_data_dirs(config)
    print(f"purged {len(targets)} item(s)")
    return EXIT_OK


def _dispatch(args: argparse.Namespace, config: Config) -> int:
    command: str = args.command
    logging.getLogger(LOGGER_NAME).info("command %s requested", command)
    if command == "scan":
        return _cmd_scan(config)
    if command == "review":
        return _cmd_review(config)
    if command == "report":
        return _cmd_report(args, config)
    if command == "execute":
        return _cmd_execute(args, config)
    if command == "reconcile":
        return _cmd_reconcile(args, config)
    if command == "resume":
        return _cmd_resume(args, config)
    if command == "export":
        return _cmd_export(args, config)
    if command == "import":
        return _cmd_import(args, config)
    if command == "purge-local":
        return _cmd_purge(args, config)
    raise NotImplementedYetError(f"'{command}' is not implemented yet")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_ERROR

    env = dict(os.environ)
    if args.data_dir:
        env["F_OFFBOOK_DATA_DIR"] = args.data_dir
    if args.log_level:
        env["F_OFFBOOK_LOG_LEVEL"] = args.log_level

    previous_umask = os.umask(0o077)
    try:
        config = load_config(env)
        ensure_data_dirs(config)
        setup_logging(config)
        return _dispatch(args, config)
    except (UserAbort, KeyboardInterrupt):
        print("aborted", file=sys.stderr)
        return EXIT_USER_ABORT
    except StopCondition as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return EXIT_STOP_CONDITION
    except (ConfigError, FOffBookError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        shutdown_logging()
        os.umask(previous_umask)


if __name__ == "__main__":
    sys.exit(main())
