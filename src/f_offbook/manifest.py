"""Dry-run manifests: target selection, canonical serialization, digest and freshness."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from .config import Config
from .store import ManifestRow, Store

APPROVAL_METHOD = "cli-typed-count"


@dataclass(frozen=True)
class ManifestTarget:
    friend_key: str
    display_name: str
    canonical_url: str
    platform_id: str | None


def plan_targets(store: Store, scan_id: int) -> list[ManifestTarget]:
    """Every targetable friend marked Remove, in deterministic friend_key order."""
    return [
        ManifestTarget(
            friend_key=row.friend_key or "",
            display_name=row.display_name,
            canonical_url=row.canonical_url or "",
            platform_id=row.platform_id,
        )
        for row in store.remove_targets(scan_id)
    ]


def canonical_payload(targets: list[ManifestTarget]) -> str:
    """Deterministic serialization; the digest input. Field order and escaping are fixed."""
    return json.dumps(
        [
            {
                "canonical_url": t.canonical_url,
                "display_name": t.display_name,
                "friend_key": t.friend_key,
                "platform_id": t.platform_id,
            }
            for t in targets
        ],
        separators=(",", ":"),
        sort_keys=True,
    )


def manifest_digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def resolve_ids(
    targets: list[ManifestTarget], fetch: Callable[[ManifestTarget], str | None]
) -> list[ManifestTarget]:
    """Fill platform_id for targets that lack one, via the caller's read-only fetch."""
    return [t if t.platform_id else replace(t, platform_id=fetch(t)) for t in targets]


def freshness(store: Store, manifest: ManifestRow, config: Config, now: datetime) -> list[str]:
    """Reasons a manifest may not be executed; empty means current. Fail-closed list."""
    problems: list[str] = []
    scan = store.get_scan(manifest.scan_id)
    if scan is None:
        return ["its scan no longer exists"]
    latest = store.latest_scan_id()
    if latest != manifest.scan_id:
        problems.append(f"a newer scan exists (scan {latest})")
    ended = datetime.fromisoformat(scan.ended_at)
    age_days = (now - ended).total_seconds() / 86400
    if age_days > config.scan_max_age_days:
        problems.append(f"its scan is {int(age_days)} days old (limit {config.scan_max_age_days})")
    if store.decision_epoch(manifest.account_key) != manifest.decision_epoch:
        problems.append("review decisions changed after the manifest was created")
    if not manifest.approved:
        problems.append("not approved")
    return problems


def age_of(iso: str, now: datetime) -> float:
    return (now - datetime.fromisoformat(iso)).total_seconds() / 86400
