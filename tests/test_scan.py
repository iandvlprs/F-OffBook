from dataclasses import dataclass, field
from pathlib import Path

from f_offbook.config import Config, load_config
from f_offbook.errors import AuthenticationLost
from f_offbook.facebook import RawCard, ScanResult, record_from_card, scan_friends


def make_config(**env: str) -> Config:
    return load_config({"F_OFFBOOK_DATA_DIR": "/nonexistent", **env})


def card(i: int, name: str | None = None) -> RawCard:
    return RawCard(name or f"Friend {i}", (f"https://www.facebook.com/profile.php?id={10000 + i}",))


@dataclass
class FakeSource:
    """Reveals `batch` more cards per scroll; optionally breaks in configurable ways."""

    total: int
    batch: int = 20
    displayed: int | None = None
    start: int = 0
    stall_at: int | None = None
    loading_forever: bool = False
    logout_after_scrolls: int | None = None
    extra: list[RawCard] = field(default_factory=list)
    revealed: int = 0
    scrolls: int = 0

    def __post_init__(self) -> None:
        self.revealed = min(self.batch, self.total)

    def check_session(self) -> None:
        if self.logout_after_scrolls is not None and self.scrolls >= self.logout_after_scrolls:
            raise AuthenticationLost("signed out")

    def visible_cards(self) -> list[RawCard]:
        # Virtualised list: only a window of cards is in the DOM at any time.
        lo = max(0, self.revealed - 3 * self.batch)
        return [card(i) for i in range(lo, self.revealed)] + self.extra

    def is_loading(self) -> bool:
        return self.loading_forever

    def at_bottom(self) -> bool:
        return self.revealed >= self.total

    def scroll(self) -> None:
        self.scrolls += 1
        limit = self.total if self.stall_at is None else min(self.total, self.stall_at)
        self.revealed = min(self.revealed + self.batch, limit)

    def displayed_count(self) -> int | None:
        return self.displayed

    def diagnostics(self) -> list[str]:
        return ["diag"] if self.total != self.displayed else []


def run(source: FakeSource, **env: str) -> ScanResult:
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    return scan_friends(source, make_config(**env), sleep=sleep, monotonic=lambda: clock[0])


def test_complete_scan_matches_displayed_count() -> None:
    result = run(FakeSource(total=95, displayed=95))
    assert result.status == "complete"
    assert len(result.records) == 95
    assert result.warnings == []
    assert result.stop_reason is None


def test_5000_friends() -> None:
    result = run(FakeSource(total=5000, batch=25, displayed=5000))
    assert result.status == "complete"
    assert len({r.key for r in result.records}) == 5000
    assert result.passes < 1000


def test_partial_scan_when_list_stalls_is_incomplete() -> None:
    result = run(FakeSource(total=500, displayed=500, stall_at=200))
    assert result.status == "incomplete"
    assert len(result.records) == 200
    assert any("200 of 500" in w for w in result.warnings)


def test_shortfall_vs_displayed_blocks_complete_even_at_bottom() -> None:
    result = run(FakeSource(total=50, displayed=60))
    assert result.status == "incomplete"


def test_excess_over_displayed_only_warns() -> None:
    result = run(FakeSource(total=50, displayed=40))
    assert result.status == "complete"
    assert any("displays 40" in w for w in result.warnings)


def test_missing_displayed_count_warns_but_completes() -> None:
    result = run(FakeSource(total=30, displayed=None))
    assert result.status == "complete"
    assert any("unavailable" in w for w in result.warnings)


def test_pass_limit_marks_incomplete() -> None:
    result = run(FakeSource(total=5000, batch=20), F_OFFBOOK_SCAN_MAX_PASSES="10")
    assert result.status == "incomplete"
    assert any("pass limit" in w for w in result.warnings)


def test_loading_that_never_clears_marks_incomplete() -> None:
    result = run(FakeSource(total=100, loading_forever=True))
    assert result.status == "incomplete"
    assert any("loading indicator" in w for w in result.warnings)


def test_stale_session_stops_and_keeps_partial_records() -> None:
    result = run(FakeSource(total=500, displayed=500, logout_after_scrolls=3))
    assert result.status == "incomplete"
    assert result.stop_reason == "signed out"
    assert len(result.records) == 60
    assert any("stopped" in w for w in result.warnings)


def test_repeated_cards_are_deduplicated() -> None:
    result = run(FakeSource(total=20, displayed=20, extra=[card(1), card(2)]))
    assert len(result.records) == 20


def test_duplicate_names_remain_distinct() -> None:
    cards = [card(1, "Alex Smith"), card(2, "Alex Smith")]
    source = FakeSource(total=0, displayed=2, extra=cards)
    result = run(source)
    assert len(result.records) == 2
    assert len({r.key for r in result.records}) == 2


def test_missing_identifiers_are_non_targetable_and_flagged() -> None:
    nameless_link = RawCard("No Link", ("#", "javascript:void(0)"), "https://cdn.example/a.jpg")
    other = RawCard("No Link", (), "https://cdn.example/b.jpg")
    source = FakeSource(total=0, displayed=3, extra=[nameless_link, other, nameless_link])
    result = run(source)
    assert len(result.records) == 2
    assert not any(r.targetable for r in result.records)
    assert any("no stable identifier" in w for w in result.warnings)


def test_record_from_card_edge_cases() -> None:
    assert record_from_card(RawCard("", ())) is None
    unnamed = record_from_card(RawCard("", ("https://www.facebook.com/jane.doe",)))
    assert unnamed is not None
    assert unnamed.display_name == "(unnamed)"
    assert unnamed.key == "url:https://www.facebook.com/jane.doe"
    spaced = record_from_card(RawCard("  Jane \n  Doe ", ("https://evil.com/x", "/relative")))
    assert spaced is not None
    assert spaced.display_name == "Jane Doe"
    assert spaced.key is None


def test_first_valid_profile_link_wins() -> None:
    hrefs = ("https://www.facebook.com/friends", "https://www.facebook.com/profile.php?id=77777")
    rec = record_from_card(RawCard("A B", hrefs))
    assert rec is not None
    assert rec.platform_id == "77777"


def test_no_entries_recognised_is_a_stop_not_a_complete_scan() -> None:
    result = run(FakeSource(total=0, displayed=397))
    assert result.status == "incomplete"
    assert result.stop_reason is not None
    assert "no friend entries" in result.stop_reason


def test_unknown_displayed_count_with_no_entries_is_also_a_stop() -> None:
    result = run(FakeSource(total=0, displayed=None))
    assert result.stop_reason is not None


def test_genuinely_empty_friend_list_completes() -> None:
    result = run(FakeSource(total=0, displayed=0))
    assert result.status == "complete"
    assert result.records == []
    assert result.stop_reason is None


def test_name_link_upgrades_unnamed_avatar_link() -> None:
    href = ("https://www.facebook.com/profile.php?id=55555",)
    cards = [RawCard("", href, "https://cdn.example/a.jpg"), RawCard("Real Name", href)]
    result = run(FakeSource(total=0, displayed=1, extra=cards))
    assert [r.display_name for r in result.records] == ["Real Name"]
    result = run(FakeSource(total=0, displayed=1, extra=list(reversed(cards))))
    assert [r.display_name for r in result.records] == ["Real Name"]


def test_diagnostics_added_only_when_counts_disagree() -> None:
    assert "diag" in run(FakeSource(total=50, displayed=60)).warnings
    assert "diag" not in run(FakeSource(total=50, displayed=50)).warnings


def test_records_are_reported_one_at_a_time() -> None:
    seen: list[int] = []
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    result = scan_friends(
        FakeSource(total=50, displayed=50),
        make_config(),
        sleep=sleep,
        monotonic=lambda: clock[0],
        on_records=lambda recs: seen.append(len(recs)),
    )
    assert set(seen) == {1} and len(seen) == len(result.records) == 50


def test_partial_results_are_committed_when_scan_dies(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from f_offbook.store import Store

    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    with Store(tmp_path / "db.sqlite") as store:
        scan_id = store.begin_scan("id:99999", datetime.now(UTC))
        scan_friends(
            FakeSource(total=100, displayed=100, logout_after_scrolls=2),
            make_config(),
            sleep=sleep,
            monotonic=lambda: clock[0],
            on_records=lambda recs: store.upsert_scan_friends(scan_id, recs),
        )
        # even if finish_scan never ran, the friends found so far are in the database
        assert 0 < len(store.list_friends(scan_id)) < 100
        scan = store.get_scan(scan_id)
        assert scan is not None and scan.status == "incomplete"
        store.finish_scan(
            scan_id,
            status="incomplete",
            displayed_count=100,
            warnings=["w"],
            ended_at=datetime.now(UTC),
        )
        scan = store.get_scan(scan_id)
        assert scan is not None and scan.friend_count == len(store.list_friends(scan_id))


def test_upsert_deduplicates_and_upgrades_names(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from f_offbook.facebook import FriendRecord
    from f_offbook.store import Store

    with Store(tmp_path / "db.sqlite") as store:
        scan_id = store.begin_scan("id:99999", datetime.now(UTC))
        url = "https://www.facebook.com/profile.php?id=5"
        store.upsert_scan_friends(scan_id, [FriendRecord("(unnamed)", url, "5")])
        store.upsert_scan_friends(scan_id, [FriendRecord("Real Name", url, "5")])
        store.upsert_scan_friends(scan_id, [FriendRecord("Ghost", None, None, "fp")] * 2)
        names = sorted(f.display_name for f in store.list_friends(scan_id))
        assert names == ["Ghost", "Real Name"]
