"""Data types shared by the runner and the Facebook driver (no imports, no cycles)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProfileProbe:
    """Read-only snapshot of a profile page. `state` is one of:

    'profile' (a normal profile), 'deactivated', 'memorialized', 'unavailable',
    'redirected' (URL resolved to a different profile). `relationship` is one of
    'friends', 'not_friends', 'liked', 'following' (a Page or organisation the account
    likes/follows; removable), 'unknown'. For recheck results 'friends' means 'still there'.
    """

    canonical_url: str
    numeric_id: str | None
    display_name: str | None
    state: str
    relationship: str


@dataclass(frozen=True)
class DialogProbe:
    """The unfriend confirmation dialog after opening it (before confirming)."""

    text: str
    has_confirm: bool
    has_cancel: bool
