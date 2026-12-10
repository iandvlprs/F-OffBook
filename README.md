# F-OffBook

A local Linux utility to review and purge **your own** Facebook friend list while keeping explicit control over every removal. Python 3.12+ and Playwright, with a local-only review web UI. See `SPEC.md` (behaviour), `RULES.md` (how work is done) and `CHECK.md` (progress).

**Status:** all commands implemented. Live-tested so far: several real scans, friend removals end-to-end (single tab), `execute --resolve-ids`, and an organisation Page unfollowed (Club23). Not yet live-tested: `-w/--windows` parallel tabs (its browser mechanism was checked against a local page) and the Liked/Unlike flow. Groups are not handled.

## Terms-of-service disclaimer

Automating Facebook may violate its terms of service and may lead to warnings, rate limits or account restrictions. You are solely responsible for reading the current terms and deciding whether to use live automation. No batch size or delay is claimed to be permitted or safe. The tool never bypasses challenges, CAPTCHAs or throttling: on any such condition it stops. Unfriending cannot be undone by this tool.

## Setup

Linux, Python 3.12+, run from the project root:

```
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
pip install -e .
playwright install chromium
```

Linux prerequisites: Chromium needs system libraries (GTK/NSS/X11 and fonts). On Debian/Ubuntu `playwright install-deps chromium` installs them (requires sudo, run it yourself). The browser always runs headed, so a graphical session (X11/Wayland) is required.

`pip install -e .` installs the package editably into the venv, so commands run from
anywhere inside the activated venv with no `PYTHONPATH`:

```
f-offbook --help
```

(`PYTHONPATH=src python -m f_offbook` still works and is equivalent.)

## Commands

`scan`, `review`, `execute`, `resume`, `reconcile`, `report`, `export`, `import`, `purge-local`. All commands are implemented. `execute`, `resume` and `reconcile` perform (or probe) live Facebook actions and only run after the freshness and digest checks. Global options: `--data-dir`, `--log-level`, `--version`.

### `scan`

Read-only. Opens a headed Chromium with the dedicated profile (`~/.local/f-offbook/profile/`), waits for you to sign in yourself (including MFA; no credentials are ever handled), checks the UI is English, identifies the signed-in account (sign-in is detected from the account-controls button; the account from where `https://www.facebook.com/me/` redirects), opens your friends list, scrolls until completion is established, and saves the result to the local database.

- A scan is `complete` only if scrolling is exhausted (no growth for `scan_no_growth_limit` passes at the bottom, no loading indicator) and at least as many friends were collected as Facebook displays. Otherwise it is `incomplete` with warnings (e.g. fewer collected than displayed, pass limit, loading timeout, session loss, selector drift).
- Friend entries are read from the profile links in the page's main region (avatar and name links are merged by ID; your own profile link is skipped, including the "Edit profile" card that links to it). A scan that recognises no entries stops with an error instead of reporting success.
- Friends are identified by numeric ID or canonical username URL. Cards with neither are stored as non-targetable and flagged. Display names and avatars are never used for identity.
- Avatar URLs are not stored.
- **Starting a scan deletes all earlier data.** As soon as `scan` starts (before the browser opens), every previous record (scans, review decisions, manifests, executions, audit trail) is deleted, so nothing is carried over and you re-review from a clean list. A copy of the database is written to `backups/` first (`export` your decisions beforehand if you want to re-`import` them). If the scan then fails or stops, the old data is not restored automatically; use the backup.
- **Results are committed as the scan progresses.** The scan row is created when scrolling starts and each friend is written to the database as soon as it is found (one transaction per friend), not at the end. If the scan is interrupted or crashes, the friends found so far stay in the database under an `incomplete` scan with a "did not finish" warning, and you can review them.
- If the local database holds scans of a different account, `scan` stops. (`purge-local` resets.)
- Canonical usernames are lower-cased because Facebook usernames are case-insensitive.

### `review`

Starts the local review UI on **127.0.0.1 only** (the host cannot be changed) at `review_port` (default 8765) and opens the UI in a plain headed Chromium window launched through Playwright (a throwaway context, never the Facebook profile; nothing drives the page). The URL, which contains a random token, is also printed. The token is exchanged for an HttpOnly, SameSite=Strict session cookie and removed from the address bar. **Close the browser window when you are done**: the server then stops and `review` exits (Ctrl-C also works). Nothing in this UI touches Facebook; it only records decisions in the local database. Needs a graphical session and the Playwright Chromium install.

- **Security:** Host and Origin checks, a per-session CSRF token on every change, a strict Content-Security-Policy (no inline script or style, no remote images), escaped output, and profile links shown only if they re-validate as canonical Facebook profile URLs. The token is printed to your terminal only, never logged. Framework telemetry is explicitly disabled.
- **Reviewing:** search (case- and accent-insensitive), state filter, sort, pagination, per-state counts. Records without a stable identifier are shown as non-targetable and cannot be marked.
- **Keyboard:** Down/Up move, Space selects, `a` selects the page, `k` Keep, `r` Remove, `u` Undecided (applies to selected rows, or the focused row), `z` undo, `/` search.
- **Bulk marking:** "Mark all N matching" applies to every page of the current filter. It asks for confirmation (and for the count to be typed when marking Remove), and the server refuses if the match count has changed since you loaded the page.
- **Undo:** every change is one batch in an append-only history; undo reverts the newest batch (repeatable). Decisions survive restarts; starting a scan wipes them (see `scan`).
- **Whitelist mode:** marks every targetable friend who is not Keep as Remove, after typing `WHITELIST` and with a matching count. It is refused for incomplete scans. It only marks; nothing is removed from Facebook.

### `export` / `import`

`export [--format json|csv] [--output FILE]` writes the latest scan's decisions (default: a 0600 file in the data directory's `exports/`). CSV neutralises spreadsheet formula injection. `import FILE [--format ...]` applies a file by stable identifier only (`id:<n>` or `url:<canonical username URL>`), as one undoable batch; unknown or malformed rows are counted and skipped. The same export/import is available in the UI.

### `execute` / `resume` / `reconcile`

`execute` freezes your current Remove marks into an **immutable manifest** (account, scan, every target's key + canonical URL + numeric ID when known, SHA-256 digest, decision epoch), lists them, and asks you to **type the exact target count** — that single confirmation approves the manifest and starts the run. `execute MANIFEST_ID` runs a specific earlier manifest instead. A manifest can't run if it is stale: you changed any review decision after it was frozen, a newer scan exists, or the scan is older than `scan_max_age_days` (default 7) — in that case just run `execute` again and it freezes the current marks.

**`-w/--windows N`** (also on `resume`; 1-10, default 1) removes through N tabs in parallel, e.g. `execute -w 5`. Tabs share one queue (each target is handled once) and one batch/session cap; `min_delay_s` applies **per tab**, so N tabs remove roughly N times as fast. A stop condition (challenge, sign-in loss, ambiguity) ends only the tab that hit it, and its target stays pending; the others carry on and the run ends as `stopped`. Pause/Stop in the review UI, Ctrl-C and any unexpected error end every tab before its next removal. With more than one tab the browser exposes Chromium's debugging endpoint on 127.0.0.1 (random port) for the length of the run, so other local processes could reach it meanwhile; it is closed with the browser. The original tab stays open next to the N working tabs. More tabs raise the chance of Facebook throttling or a challenge; no count is claimed to be safe.

`execute --resolve-ids` first opens the browser and visits each target profile read-only to capture its numeric ID from page meta tags (needed because many friends are keyed by username URL, which can change). Requires sign-in; visits are paced, unrandomized, read-only.

The run itself: instance lock, backup of the database first, sign-in/language/account re-verified, then for each target — read-only identity probe → open Friends menu → Unfriend → verify the confirmation dialog offers the confirm control (names are not compared) → **persist `in_progress`** → confirm → wait for the dialog to close, the page to show "Add friend" and the network to go quiet (so the request has finished) → reload and verify the relationship changed. One target at a time, fixed `min_delay_s` (default 10) between removals, `batch_cap` (default 20) pauses for a checkpoint between batches, `session_cap` optional. Stops immediately on challenges, sign-in loss, language change, a closed browser or a reached cap. Trouble confined to one target does not stop the run: a page that will not load, a profile with no removable control (no Friends/Add friend button and no Liked/Following control), a menu or dialog that does not appear, or an ID/URL mismatch is `skipped`; a failed confirm click or an unverifiable result is `uncertain` (use `reconcile`); the run moves on. A tab that meets 10 such targets in a row stops, since the page layout has probably changed — `Ctrl-C` or the review UI's Pause/Stop take effect before the next removal. No retries, ever.

Outcomes per target: `verified_removed`, `already_absent`, `skipped` (deactivated/unavailable/mismatched, no removable control, page would not load), `failed` (still friends after confirm) or `uncertain` (crash, failed click or ambiguous result). A crash between click and verification leaves `in_progress`, which the next run converts to `uncertain`. `reconcile` re-checks unresolved records read-only (`reconcile --resolve KEY STATE` for manual resolution); `resume` reconciles then continues pending targets of the last execution — and refuses while anything remains uncertain.

Once a target is confirmed gone (`verified_removed` or `already_absent`, including via `reconcile`), its row is deleted from the database so it leaves the review list and can never be re-marked. The audit record is unaffected: the attempt keeps the key, name, outcome and evidence, and `report` still shows every removal. The next `scan` deletes the audit trail along with everything else (the pre-scan backup keeps a copy).

**Pages and organisations:** a target with no Friends button but a "Liked" and/or "Following" control in its header is unliked/unfollowed instead. **Following** opens Facebook's "Follow settings" dialog: the tool selects the "Unfollow" option (nothing is committed yet), saves `in_progress`, then clicks **Update**. **Liked** opens a menu whose Unlike item is clicked after `in_progress` is saved. If a Page is both liked and followed, both are removed. A page that already only offers Like/Follow counts as `already_absent`. Other profiles without any of these controls are still `skipped`. Joining/leaving **groups** is not handled. The Following/Unfollow flow was validated live on one organisation (Club23, 2026-12-08, `LOCATOR_VERSION 5-pages-2026-12-08`); the Liked/Unlike flow is still untested live.

### `report`

Prints the latest scan summary, decision counts, each run's per-target outcome, and the current manifests. Manifests that can no longer run (decisions changed, newer scan, aged scan) are collapsed to one line; `report --all` lists them with the reason.

The removal locators are versioned as `LOCATOR_VERSION` in `facebook.py` (currently `5-pages-2026-12-08`): the unfriend flow was validated live on 2026-12-07 (Facebook embeds the person's name in the relationship-button labels, which the matchers prefix-match) and the Page Unfollow flow on 2026-12-08.

### `purge-local`

Deletes local runtime data after you type `PURGE`: the database, backups, exports, screenshots and logs. It keeps `config.toml` and, unless you pass `--include-profile`, the browser profile (your Facebook sign-in). It lists exactly what it will delete first, refuses symlinked targets (never follows them), and refuses to remove the profile while the browser is running. It only deletes inside the data directory.

### Single instance

`scan`, `execute`, `resume`, `reconcile` and `purge-local` take an exclusive lock on `f-offbook.lock` in the data directory. A second run is refused with exit code 1 instead of waiting. The OS releases the lock if the process dies, so a crash cannot leave it stuck. `review` does not take the lock because it never touches Facebook.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Error (including not-yet-implemented commands, invalid configuration) |
| 2 | Usage error (bad arguments) |
| 3 | User abort (Ctrl-C or declined confirmation) |
| 4 | Stop condition (challenge, ambiguity, authentication loss, etc.) |

## Configuration

Runtime data lives outside the project, default `~/.local/f-offbook/` (override with `--data-dir` or `F_OFFBOOK_DATA_DIR`). It is created on first run with mode 0700; files inside are 0600. Layout: `profile/`, `logs/`, `backups/`, `exports/`, `screenshots/`, the database, and an optional `config.toml`.

Precedence: defaults, then `config.toml`, then `F_OFFBOOK_<NAME>` environment variables. Unknown keys and invalid values are rejected.

| Key | Default | Notes |
|-----|---------|-------|
| `batch_cap` | 20 | removals per batch |
| `min_delay_s` | 10 | fixed minimum delay between removals |
| `session_cap` | none | optional cap per session |
| `scan_max_age_days` | 7 | manifests from older scans are rejected |
| `nav_timeout_s` / `locator_timeout_s` / `dialog_timeout_s` | 30 / 10 / 10 | per-step timeouts |
| `login_timeout_s` | 600 | how long to wait for manual sign-in |
| `scan_max_passes` | 1000 | scroll passes before a scan is marked incomplete |
| `scan_no_growth_limit` | 3 | consecutive passes without new friends (at the bottom) that count as exhausted |
| `scan_settle_s` | 0.75 | fixed pause after each scroll and between loading checks |
| `review_port` | 8765 | loopback port for `review` |
| `review_page_size` | 50 | default rows per page (25, 50, 100 or 200 in the UI) |
| `log_level` | INFO | DEBUG, INFO, WARNING, ERROR, CRITICAL |
| `log_max_bytes` | 1000000 | size before rotation |
| `log_retention_files` | 5 | rotated files kept |
| `screenshots_enabled` | false | |
| `remote_avatars` | false | |

Defaults for delay, batch cap and scan age are conservative placeholders, not validated limits.

## Privacy and logging

No telemetry, analytics or crash reporting; the tool makes no network calls of its own. Logs go to `logs/f-offbook.log` (rotated, 0600). Cookie and authorization headers and `key=value` secrets (tokens, passwords, session/CSRF values) are redacted before being written. Profile names and URLs are only to be logged at DEBUG.

## Dependencies

All direct dependencies are pinned exactly in `requirements.txt` (transitive dependencies are not pinned). Versions were chosen on 2026-12-07 as the newest non-yanked, non-pre-release version published at least 7 days earlier (queried from PyPI): fastapi 0.165.0, httpx2 2.16.2, jinja2 3.1.6, mypy 2.4.1, playwright 1.65.2, pytest 9.2.0, ruff 0.17.6, uvicorn 0.55.0. Upgrade deliberately and record each change below.

Upgrade log:
- 2026-12-10: added setuptools>=68 as the build backend in pyproject.toml (what: build requirement for `pip install -e .`; why: installs a `f-offbook` command into the venv so PYTHONPATH is not needed). It is not a runtime dependency and is not in requirements.txt.
- 2026-12-07: added httpx 0.29.0 (what: new test dependency; why: FastAPI's `TestClient` needs it to test the review UI). Starlette warned that `httpx` is deprecated in favour of `httpx2`.
- 2026-12-07: replaced httpx 0.29.0 with httpx2 2.16.2 (what: the tests-only HTTP client used by FastAPI's `TestClient`; why: Starlette deprecates `httpx`; 2.16.2 is the newest release at least 7 days old). httpx and httpcore were uninstalled from the venv.
- 2026-12-07: initial pins replaced earlier from-memory guesses with PyPI-verified versions (what: all seven direct dependencies; why: the guesses were unverified and outdated).

## Development

Inside the venv:

```
ruff format --check .
ruff check .
mypy src
pytest
```

Tool configuration is in `pyproject.toml`.

## Runbook

1. `scan`, then review completion warnings and count discrepancies.
2. `review`: mark people Keep/Remove; leave uncertain people Undecided. Optionally `export` decisions as a backup.
3. `execute`: it lists the marked friends, you type the count, it removes them — one at a time, with the checks described above.
4. `reconcile` any uncertain outcomes manually before `resume`.
5. `report`, close the browser, and optionally `purge-local` (removes profile, database, backups, logs and screenshots).

## Limitations

- English UI, Linux and Chromium only (design defaults, not confirmed requirements).
- Scan and removal locators were validated live on one account on 2026-12-07 (`LOCATOR_VERSION` in `facebook.py`; bump it when locators change). Facebook's markup changes often, so expect to re-validate.
- A scan that finds fewer friends than Facebook displays is marked incomplete (kept deliberately strict). In the first live test 5 of 397 were missing, probably unavailable accounts; the user reconciles such gaps manually. Incomplete scans still allow explicit Keep/Remove selection; only whitelist mode is blocked.
- Account identity falls back to the canonical username URL when no numeric ID is available.
- Tests render fixtures in headless Chromium (tests only; the tool itself is always headed). They make no network calls.
- `execute -w` parallel tabs and the Page Liked/Unlike flow have not been exercised live yet; the Page Unfollow flow was validated live on one organisation.
- Single-target problems (page will not load, no removable control, failed click, unverifiable result) are now `skipped`/`uncertain` and do not stop the run; a tab still stops after 10 such targets in a row. (Owner-approved exceptions recorded in RULES.md.)
