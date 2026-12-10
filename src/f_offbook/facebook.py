"""Versioned locator adapter, enumeration, URL canonicalization and identity checks.

All Facebook-specific selectors live in this module. They were derived from synthetic
fixtures only and are NOT yet validated against the live site.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import SplitResult, parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

from .config import Config
from .errors import (
    AuthenticationLost,
    InvalidProfileUrl,
    NonEnglishUI,
    SecurityChallenge,
    SelectorDrift,
    StepFailed,
    StopCondition,
)
from .probes import DialogProbe, ProfileProbe

LOCATOR_VERSION = "5-pages-2026-12-08"  # + Page Unfollow via live-inspected dialog; Unlike untested
BASE_URL = "https://www.facebook.com"
ME_URL = f"{BASE_URL}/me/"
FACEBOOK_HOSTS = frozenset({"facebook.com", "www.facebook.com"})

_USERNAME = re.compile(r"[A-Za-z0-9.]{5,50}")
_RESERVED_SEGMENTS = frozenset(
    {
        "ads", "bookmarks", "business", "checkpoint", "events", "flx", "friends", "gaming",
        "groups", "hashtag", "help", "home.php", "login", "login.php", "marketplace", "messages",
        "notifications", "pages", "permalink.php", "photo", "photo.php", "photos", "policies",
        "privacy", "profile", "profile.php", "public", "recover", "reel", "search", "settings",
        "stories", "story.php", "watch",
    }
)  # fmt: skip
UNNAMED = "(unnamed)"
PROGRESS_EVERY = 25
log = logging.getLogger(__name__)
_COUNT_RE = re.compile(r"(\d[\d,]*)\s+friends?\b", re.IGNORECASE)
_LOGIN_PREFIXES = ("/login", "/recover")
_CHALLENGE_PREFIXES = ("/checkpoint", "/two_step_verification", "/security")


@dataclass(frozen=True)
class CanonicalProfile:
    url: str
    platform_id: str | None
    username: str | None

    @property
    def key(self) -> str:
        return f"id:{self.platform_id}" if self.platform_id else f"url:{self.url}"


def validate_facebook_url(url: str) -> SplitResult:
    """Require https and a facebook.com host, with no credentials or odd port."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise InvalidProfileUrl(f"unparseable URL: {exc}") from exc
    if parts.scheme != "https":
        raise InvalidProfileUrl("URL must use https")
    if parts.username is not None or parts.password is not None:
        raise InvalidProfileUrl("URL must not contain credentials")
    if (parts.hostname or "").lower() not in FACEBOOK_HOSTS:
        raise InvalidProfileUrl("URL host is not facebook.com")
    if port not in (None, 443):
        raise InvalidProfileUrl("URL must not use a custom port")
    return parts


def _by_id(platform_id: str) -> CanonicalProfile:
    return CanonicalProfile(f"{BASE_URL}/profile.php?id={platform_id}", platform_id, None)


def canonicalize_profile_url(url: str) -> CanonicalProfile:
    """Reduce a profile URL to `profile.php?id=<n>` or `/<username>`, or raise."""
    parts = validate_facebook_url(url)
    path = parts.path.rstrip("/")
    if path == "/profile.php":
        ids = parse_qs(parts.query).get("id", [])
        if len(ids) != 1 or not (ids[0].isascii() and ids[0].isdecimal()):
            raise InvalidProfileUrl("profile.php requires exactly one numeric id")
        return _by_id(ids[0])
    segments = path.split("/")
    if len(segments) != 2 or not segments[1]:
        raise InvalidProfileUrl("not a profile URL")
    segment = segments[1]
    if segment.isascii() and segment.isdecimal():
        return _by_id(segment)
    if segment.lower() in _RESERVED_SEGMENTS or not _USERNAME.fullmatch(segment):
        raise InvalidProfileUrl("not a profile URL")
    username = segment.lower()
    return CanonicalProfile(f"{BASE_URL}/{username}", None, username)


@dataclass(frozen=True)
class AccountIdentity:
    platform_id: str | None
    canonical_url: str

    @property
    def key(self) -> str:
        return f"id:{self.platform_id}" if self.platform_id else f"url:{self.canonical_url}"

    @classmethod
    def from_profile_url(cls, url: str) -> AccountIdentity:
        profile = canonicalize_profile_url(url)
        return cls(profile.platform_id, profile.url)

    @classmethod
    def from_key(cls, key: str) -> AccountIdentity:
        kind, _, value = key.partition(":")
        if kind == "id" and value.isascii() and value.isdecimal():
            return cls(value, _by_id(value).url)
        if kind == "url":
            return cls.from_profile_url(value)
        raise InvalidProfileUrl(f"bad account key {key!r}")


def same_account(a: AccountIdentity, b: AccountIdentity) -> bool:
    """Numeric IDs compare to IDs, URLs to URLs; a mixed pair cannot be verified."""
    if a.platform_id and b.platform_id:
        return a.platform_id == b.platform_id
    if not a.platform_id and not b.platform_id:
        return a.canonical_url == b.canonical_url
    return False


def friends_list_url(account: AccountIdentity) -> str:
    if account.platform_id:
        return f"{BASE_URL}/profile.php?id={account.platform_id}&sk=friends"
    return f"{account.canonical_url}/friends"


def parse_displayed_count(text: str) -> int | None:
    match = _COUNT_RE.search(text)
    return int(match.group(1).replace(",", "")) if match else None


def check_session_url(url: str) -> None:
    """Stop on login redirects (stale session) and security checkpoints."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return
    if path.startswith(_CHALLENGE_PREFIXES):
        raise SecurityChallenge("Facebook presented a security checkpoint")
    if path.startswith(_LOGIN_PREFIXES):
        raise AuthenticationLost("session is signed out")


@dataclass(frozen=True)
class RawCard:
    display_name: str
    hrefs: tuple[str, ...]
    avatar_url: str | None = None


@dataclass(frozen=True)
class FriendRecord:
    display_name: str
    canonical_url: str | None
    platform_id: str | None
    # In-memory dedupe aid for records without identifiers. Never persisted.
    avatar_fingerprint: str | None = None

    @property
    def key(self) -> str | None:
        if self.platform_id:
            return f"id:{self.platform_id}"
        return f"url:{self.canonical_url}" if self.canonical_url else None

    @property
    def targetable(self) -> bool:
        return self.key is not None


def record_from_card(card: RawCard) -> FriendRecord | None:
    """Build a record from a raw card; None if it has neither a name nor an identifier."""
    name = " ".join(card.display_name.split())
    profile: CanonicalProfile | None = None
    for href in card.hrefs:
        try:
            profile = canonicalize_profile_url(href)
        except InvalidProfileUrl:
            continue
        break
    if profile is None:
        if not name:
            return None
        fingerprint = (
            hashlib.sha256(card.avatar_url.encode()).hexdigest()[:16] if card.avatar_url else None
        )
        return FriendRecord(name, None, None, fingerprint)
    return FriendRecord(name or UNNAMED, profile.url, profile.platform_id)


class FriendsSource(Protocol):
    def check_session(self) -> None: ...
    def visible_cards(self) -> list[RawCard]: ...
    def is_loading(self) -> bool: ...
    def at_bottom(self) -> bool: ...
    def scroll(self) -> None: ...
    def displayed_count(self) -> int | None: ...
    def diagnostics(self) -> list[str]: ...


@dataclass
class ScanResult:
    records: list[FriendRecord]
    status: str
    displayed_count: int | None
    warnings: list[str]
    passes: int
    stop_reason: str | None = None


def scan_friends(
    source: FriendsSource,
    config: Config,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    on_records: Callable[[list[FriendRecord]], None] | None = None,
) -> ScanResult:
    """Scroll and collect until completion is established, or mark the scan incomplete.

    `on_records` is called once per new (or better-named) record, so callers can persist
    each friend as soon as it is found.
    """
    keyed: dict[str, FriendRecord] = {}
    anonymous: dict[tuple[str, str | None], FriendRecord] = {}
    warnings: list[str] = []
    displayed: int | None = None
    no_growth = 0
    passes = 0
    completed = False
    stop_reason: str | None = None
    ended_reason: str | None = None

    def absorb(cards: list[RawCard]) -> int:
        added = 0
        for card in cards:
            record = record_from_card(card)
            if record is None:
                continue
            if record.key is not None:
                known = keyed.get(record.key)
                if known is None:
                    keyed[record.key] = record
                    added += 1
                elif known.display_name == UNNAMED and record.display_name != UNNAMED:
                    keyed[record.key] = record
                else:
                    continue
            else:
                anon_key = (record.display_name, record.avatar_fingerprint)
                if anon_key in anonymous:
                    continue
                anonymous[anon_key] = record
                added += 1
            if on_records is not None:
                on_records([record])
        return added

    def wait_while_loading() -> bool:
        deadline = monotonic() + config.nav_timeout_s
        while source.is_loading():
            if monotonic() >= deadline:
                return False
            sleep(config.scan_settle_s)
        return True

    try:
        while passes < config.scan_max_passes:
            passes += 1
            source.check_session()
            if not wait_while_loading():
                ended_reason = "loading indicator did not clear before the timeout"
                break
            no_growth = 0 if absorb(source.visible_cards()) else no_growth + 1
            if displayed is None:
                displayed = source.displayed_count()
            if passes % PROGRESS_EVERY == 0:
                log.info("scan progress: pass %d, %d friends so far", passes, len(keyed))
            if no_growth >= config.scan_no_growth_limit and source.at_bottom():
                completed = True
                break
            source.scroll()
            sleep(config.scan_settle_s)
        else:
            ended_reason = f"reached the pass limit ({config.scan_max_passes})"
    except StopCondition as exc:
        stop_reason = str(exc)

    records = [*keyed.values(), *anonymous.values()]
    short = displayed is not None and len(records) != displayed
    if not completed or short:
        warnings.extend(source.diagnostics())
    if completed and not records and displayed != 0:
        stop_reason = "no friend entries were recognised; the page structure may have changed"
    if stop_reason:
        warnings.append(f"stopped: {stop_reason}")
    elif ended_reason:
        warnings.append(f"scan ended before completion could be established: {ended_reason}")
    if anonymous:
        warnings.append(
            f"{len(anonymous)} record(s) have no stable identifier; they are non-targetable and "
            "were deduplicated by name and avatar for display only"
        )
    complete = completed and not stop_reason
    if displayed is None:
        warnings.append("Facebook's displayed friend count was unavailable")
    elif len(records) < displayed:
        warnings.append(f"collected {len(records)} of {displayed} displayed friends")
        complete = False
    elif len(records) > displayed:
        warnings.append(f"collected {len(records)} but Facebook displays {displayed}")
    log.info("scan finished: %d records, complete=%s, passes=%d", len(records), complete, passes)
    return ScanResult(
        records, "complete" if complete else "incomplete", displayed, warnings, passes, stop_reason
    )


_EXTRACT_LINKS_JS = """els => els.map(a => {
  const img = a.querySelector('img[src]');
  return {text: a.innerText || '', href: a.href, avatar: img ? img.src : null};
})"""


def link_shape(href: str) -> str:
    """Privacy-safe shape of a URL: letters and digits masked, query keys kept."""
    try:
        parts = urlsplit(href)
    except ValueError:
        return "(unparseable)"
    host = "fb" if (parts.hostname or "").lower() in FACEBOOK_HOSTS else "other-host"
    path = re.sub(r"\d+", "9", re.sub(r"[A-Za-z_%]+", "a", parts.path))
    keys = "&".join(sorted(parse_qs(parts.query)))
    return f"{host}{path}" + (f"?{keys}" if keys else "")


OWN_PROFILE_LABELS = frozenset({"Edit profile"})


class PlaywrightFriendsSource:
    """Locator adapter over a live page.

    Friend cards have no stable role, so entries are read from the profile links inside the
    main region. A person's avatar link and name link share one profile ID and are merged by
    the scanner. The signed-in account's own links (page header) are skipped.
    """

    def __init__(
        self,
        page: Page,
        own: AccountIdentity | None = None,
        timeout_ms: float = 10_000,
    ) -> None:
        self._page = page
        self._own = own
        self._own_keys: set[str] = set()
        self._timeout_ms = timeout_ms
        self._ignored: set[str] = set()

    @property
    def _main(self) -> Any:
        return self._page.get_by_role("main")

    def check_session(self) -> None:
        check_session_url(self._page.url)

    def _is_own(self, profile: CanonicalProfile) -> bool:
        if self._own is None:
            return False
        return same_account(AccountIdentity(profile.platform_id, profile.url), self._own)

    def visible_cards(self) -> list[RawCard]:
        rows = self._main.get_by_role("link").evaluate_all(_EXTRACT_LINKS_JS)
        cards: list[RawCard] = []
        parsed: list[tuple[dict[str, Any], CanonicalProfile]] = []
        for row in rows:
            try:
                parsed.append((row, canonicalize_profile_url(row["href"])))
            except InvalidProfileUrl:
                self._ignored.add(row["href"])
        for row, profile in parsed:
            first = next((x.strip() for x in row["text"].splitlines() if x.strip()), "")
            if first in OWN_PROFILE_LABELS:
                self._own_keys.add(profile.platform_id or profile.url)
        for row, profile in parsed:
            href = row["href"]
            if self._is_own(profile) or (profile.platform_id or profile.url) in self._own_keys:
                continue
            lines = [line.strip() for line in row["text"].splitlines() if line.strip()]
            cards.append(RawCard(lines[0] if lines else "", (href,), row["avatar"]))
        return cards

    def diagnostics(self) -> list[str]:
        if not self._ignored:
            return []
        shapes = Counter(link_shape(href) for href in self._ignored)
        top = ", ".join(f"{shape} x{count}" for shape, count in shapes.most_common(30))
        return [f"{len(self._ignored)} non-profile link(s) ignored in the list area; shapes: {top}"]

    def is_loading(self) -> bool:
        return bool(self._main.get_by_role("progressbar").count() > 0)

    def at_bottom(self) -> bool:
        return bool(
            self._page.evaluate(
                "window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2"
            )
        )

    def scroll(self) -> None:
        self._page.evaluate("window.scrollBy(0, window.innerHeight)")

    def displayed_count(self) -> int | None:
        try:
            text = self._main.inner_text(timeout=self._timeout_ms)
        except PlaywrightError as exc:
            raise SelectorDrift("friends list container (main region) not found") from exc
        return parse_displayed_count(text)


def ui_language(page: Page) -> str | None:
    return page.locator("html").get_attribute("lang")


def _account_button(page: Page) -> Any:
    return page.get_by_role(
        "navigation", name=re.compile(r"^Account controls and settings$", re.IGNORECASE)
    ).get_by_role("button", name=re.compile(r"^Account, your profile$", re.IGNORECASE))


def own_profile_url(page: Page, timeout_ms: float) -> str | None:
    """After navigating to ME_URL, return the profile URL Facebook redirected to, if any."""
    try:
        page.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") != "/me", timeout=timeout_ms)
    except PlaywrightError:
        return None
    return page.url


def is_logged_in(page: Page) -> bool:
    try:
        check_session_url(page.url)
    except StopCondition:
        return False
    return bool(_account_button(page).count() > 0)


_META_ID_PATTERNS = (
    re.compile(r"fb://(?:profile|page)/(\d{5,})"),
    re.compile(r"profile\.php\?id=(\d{5,})"),
)


def numeric_id_from_metas(contents: list[str | None]) -> str | None:
    """First numeric profile ID in App-Links-style meta contents; None if absent."""
    for content in contents:
        if not content:
            continue
        for pattern in _META_ID_PATTERNS:
            match = pattern.search(content)
            if match:
                return match.group(1)
    return None


def extract_numeric_id(page: Page, timeout_ms: int) -> str | None:
    """Numeric profile ID from the page's App-Links meta tags; read-only, None if absent."""
    try:
        contents: list[str | None] = page.locator('meta[property^="al:"]').evaluate_all(
            "(els) => els.map((e) => e.getAttribute('content'))"
        )
    except Exception:
        return None
    return numeric_id_from_metas(contents)


POST_SETTLE_MS = 3000
HEADER_MAX_Y = 700  # page-level Like/Follow controls sit above the fold; post buttons below it
PAGE_KINDS = ("liked", "following")
_PAGE_CONTROL = {
    "liked": re.compile(r"^liked\b", re.IGNORECASE),
    "following": re.compile(r"^following\b", re.IGNORECASE),
}
_PAGE_MENU_ITEM = {
    "liked": re.compile(r"^unlike\b", re.IGNORECASE),
    "following": re.compile(r"^unfollow\b", re.IGNORECASE),
}
_UNFOLLOW_OPTION = re.compile(r"^unfollow$", re.IGNORECASE)
_UPDATE_BUTTON = re.compile(r"^update$", re.IGNORECASE)
_PAGE_NOT_FOLLOWING = re.compile(r"^(like|follow)$", re.IGNORECASE)

_UNAVAILABLE_MARKERS = (
    re.compile(r"content isn'?t available", re.IGNORECASE),
    re.compile(r"page isn'?t available", re.IGNORECASE),
    re.compile(r"something went wrong", re.IGNORECASE),
)
_MEMORIALIZED_MARKER = re.compile(r"^remembering\b", re.IGNORECASE)


@contextmanager
def _step(what: str) -> Iterator[None]:
    """Turn a Playwright failure into StepFailed; a closed browser or tab is a stop."""
    try:
        yield
    except PlaywrightError as exc:
        if type(exc).__name__ == "TargetClosedError":
            raise StopCondition("the browser or tab was closed") from exc
        raise StepFailed(f"{what}: {str(exc).strip().splitlines()[0][:120]}") from exc


class PlaywrightRemovalDriver:
    """Live removal operations. Every ambiguous outcome raises StopCondition or is
    reported as 'unknown' for the runner to fail closed on."""

    def __init__(self, page: Page, timeout_ms: int) -> None:
        self._page = page
        self._timeout = timeout_ms
        self._kind = "friends"  # what the last probe found; selects the removal flow

    def _header_buttons(self, name: re.Pattern[str]) -> list[Locator]:
        """Visible buttons matching `name` in the top part of the page (not post buttons)."""
        found: list[Locator] = []
        for button in self._page.get_by_role("button", name=name).all():
            try:
                box = button.bounding_box(timeout=self._timeout)
            except PlaywrightError:
                continue
            if box is not None and box["y"] < HEADER_MAX_Y:
                found.append(button)
        return found

    def _relationship(self) -> str:
        """'friends' | 'not_friends' | 'liked' | 'following' | 'unknown'.

        'liked'/'following' are for Pages and organisations (no Friends button): the
        header shows a Liked and/or Following control. 'not_friends' also covers a page
        whose header offers plain Like/Follow, i.e. there is nothing left to remove.
        """
        friends = self._page.get_by_role(
            "button", name=re.compile(r"^friends\b", re.IGNORECASE)
        ).count()
        add = self._page.get_by_role(
            "button", name=re.compile(r"^add friend\b", re.IGNORECASE)
        ).count()
        if friends == 1 and add == 0:
            return "friends"
        if friends == 0 and add == 1:
            return "not_friends"
        if friends == 0 and add == 0:
            for kind in PAGE_KINDS:
                if len(self._header_buttons(_PAGE_CONTROL[kind])) == 1:
                    return kind
            if self._header_buttons(_PAGE_NOT_FOLLOWING):
                return "not_friends"
        return "unknown"

    def probe(self, canonical_url: str) -> ProfileProbe:
        """Navigate read-only to the profile and classify it. Raises StopCondition."""
        validate_facebook_url(canonical_url)
        with _step("page did not load"):
            self._page.goto(canonical_url)
        check_session_url(self._page.url)
        lang = ui_language(self._page)
        if lang is not None and not lang.lower().startswith("en"):
            raise NonEnglishUI(f"UI language changed to {lang!r}")
        body_text = ""
        try:
            body_text = self._page.locator("body").inner_text(timeout=self._timeout)
        except PlaywrightError:
            pass
        state = "profile"
        if _MEMORIALIZED_MARKER.search(body_text):
            state = "memorialized"
        elif any(marker.search(body_text) for marker in _UNAVAILABLE_MARKERS):
            state = "unavailable"
        heading = None
        try:
            heading = self._page.locator("h1").first.text_content(timeout=self._timeout)
        except PlaywrightError:
            pass
        canonical = canonicalize_profile_url(self._page.url).url
        relationship = "unknown" if state != "profile" else self._relationship()
        self._kind = relationship
        return ProfileProbe(
            canonical_url=canonical,
            numeric_id=extract_numeric_id(self._page, self._timeout),
            display_name=heading.strip() if heading else None,
            state=state,
            relationship=relationship,
        )

    def _open_page_menu(self, kind: str) -> DialogProbe:
        """Open a Page's Liked/Following control and stage the removal; nothing is committed.

        Liked opens a menu with Unlike. Following opens a 'Follow settings' dialog in which
        Unfollow is selected but only the Update button commits it (observed live).
        """
        controls = self._header_buttons(_PAGE_CONTROL[kind])
        with _step(f"could not open the {kind} control"):
            if len(controls) != 1:
                raise StepFailed(f"expected exactly one '{kind}' control")
            controls[0].click()
        if kind == "following":
            return self._stage_unfollow()
        item = self._page.get_by_role("menuitem", name=_PAGE_MENU_ITEM[kind])
        with _step("Unlike menu item did not appear"):
            item.first.wait_for(state="visible", timeout=self._timeout)
            text = item.first.inner_text(timeout=self._timeout)
        return DialogProbe(text=text, has_confirm=item.count() == 1, has_cancel=True)

    def _stage_unfollow(self) -> DialogProbe:
        dialog = self._page.get_by_role("dialog")
        with _step("'Follow settings' dialog did not appear"):
            dialog.wait_for(state="visible", timeout=self._timeout)
            label = dialog.get_by_text(_UNFOLLOW_OPTION)
            label.first.wait_for(state="visible", timeout=self._timeout)
            text = dialog.inner_text(timeout=self._timeout)
            if label.count() != 1:
                raise StepFailed("Unfollow option is not uniquely identifiable")
            radio = label.first.locator(
                "xpath=ancestor::*[.//input[@type='radio']][1]"
            ).get_by_role("radio")
            if radio.count() != 1:
                raise StepFailed("Unfollow radio button is not uniquely identifiable")
            radio.first.click()
            selected = radio.first.is_checked()
        update = dialog.get_by_role("button", name=_UPDATE_BUTTON)
        cancel = dialog.get_by_role("button", name=re.compile(r"^cancel$", re.IGNORECASE))
        return DialogProbe(
            text=text[:200],
            has_confirm=selected and update.count() == 1,
            has_cancel=cancel.count() == 1,
        )

    def _commit_page_removal(self, kind: str) -> None:
        if kind == "following":
            dialog = self._page.get_by_role("dialog")
            update = dialog.get_by_role("button", name=_UPDATE_BUTTON)
            with _step("could not click Update"):
                if update.count() != 1:
                    raise StepFailed("Update button is not uniquely identifiable")
                update.first.click()
                dialog.wait_for(state="hidden", timeout=self._timeout)
            return
        item = self._page.get_by_role("menuitem", name=_PAGE_MENU_ITEM[kind])
        with _step("could not click the Unlike menu item"):
            if item.count() != 1:
                raise StepFailed("menu item is not uniquely identifiable")
            item.first.click()
            item.first.wait_for(state="hidden", timeout=self._timeout)

    def open_unfriend_dialog(self) -> DialogProbe:
        if self._kind in PAGE_KINDS:
            return self._open_page_menu(self._kind)
        friends = self._page.get_by_role("button", name=re.compile(r"^friends\b", re.IGNORECASE))
        with _step("could not open the Friends menu"):
            if friends.count() != 1:
                raise StepFailed("expected exactly one 'Friends' control")
            friends.first.click()
        unfriend = self._page.get_by_role("menuitem", name=re.compile(r"^unfriend$", re.IGNORECASE))
        with _step("'Unfriend' menu item did not appear"):
            unfriend.wait_for(state="visible", timeout=self._timeout)
            unfriend.first.click()
        dialog = self._page.get_by_role("dialog")
        with _step("unfriend confirmation dialog did not appear"):
            dialog.wait_for(state="visible", timeout=self._timeout)
            text = dialog.inner_text(timeout=self._timeout)
        confirm = dialog.get_by_role(
            "button", name=re.compile(r"^(confirm|unfriend|remove)$", re.IGNORECASE)
        )
        cancel = dialog.get_by_role("button", name=re.compile(r"^cancel$", re.IGNORECASE))
        return DialogProbe(
            text=text,
            has_confirm=confirm.count() == 1,
            has_cancel=cancel.count() == 1,
        )

    def confirm_unfriend(self) -> None:
        if self._kind in PAGE_KINDS:
            self._commit_page_removal(self._kind)
            for other in PAGE_KINDS:
                # a Page can be both liked and followed; remove the second relationship too
                if other != self._kind and len(self._header_buttons(_PAGE_CONTROL[other])) == 1:
                    self._open_page_menu(other)
                    self._commit_page_removal(other)
            return
        dialog = self._page.get_by_role("dialog")
        confirm = dialog.get_by_role(
            "button", name=re.compile(r"^(confirm|unfriend|remove)$", re.IGNORECASE)
        )
        with _step("could not click Confirm"):
            if confirm.count() != 1:
                raise StepFailed("confirmation control is not uniquely identifiable")
            confirm.first.click()

    def recheck_relationship(self) -> str:
        # Let the unfriend request finish before reloading: a reload mid-request can abort it.
        # Waits are best-effort; the reload below is the actual verification.
        try:
            if self._kind not in PAGE_KINDS:
                self._page.get_by_role("dialog").wait_for(state="hidden", timeout=self._timeout)
            self._page.get_by_role(
                "button", name=re.compile(r"^(add friend\b|like$|follow$)", re.IGNORECASE)
            ).first.wait_for(state="visible", timeout=self._timeout)
            self._page.wait_for_load_state("networkidle", timeout=POST_SETTLE_MS)
        except PlaywrightError:
            pass
        try:
            self._page.reload()
            check_session_url(self._page.url)
            self._page.wait_for_load_state("domcontentloaded")
        except PlaywrightError:
            return "unknown"
        relationship = self._relationship()
        return "friends" if relationship in PAGE_KINDS else relationship
