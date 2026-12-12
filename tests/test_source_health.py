from deal_hunter.health import REMIND_EVERY, health_message
from deal_hunter.models import ScanResult
from deal_hunter.repo.listings_repo import ListingsRepo


def _log(repo: ListingsRepo, source: str, fetched: int, errors: list[str] | None = None) -> None:
    repo.log_scan(ScanResult(source=source, fetched=fetched, errors=errors or []))


def test_streak_counts_empty_scans_since_last_fetch(tmp_path):
    with ListingsRepo(tmp_path / "t.db") as repo:
        _log(repo, "yad2", 100)
        _log(repo, "yad2", 0)
        _log(repo, "yad2", 0, ["all 9 map tiles failed"])
        _log(repo, "ad", 5)
        assert repo.failure_streak("yad2", count_empty=True) == 2
        assert repo.failure_streak("ad", count_empty=True) == 0
        _log(repo, "yad2", 3)
        assert repo.failure_streak("yad2", count_empty=True) == 0


def test_empty_scans_are_healthy_without_count_empty(tmp_path):
    with ListingsRepo(tmp_path / "t.db") as repo:
        _log(repo, "onmap", 1)
        _log(repo, "onmap", 0)
        _log(repo, "onmap", 0)
        assert repo.failure_streak("onmap", count_empty=False) == 0
        _log(repo, "onmap", 0, ["no valid response"])
        _log(repo, "onmap", 0, ["no valid response"])
        assert repo.failure_streak("onmap", count_empty=False) == 2
        _log(repo, "onmap", 0)
        assert repo.failure_streak("onmap", count_empty=False) == 0


def test_only_yad2_and_ad_alert_on_empty():
    from deal_hunter.adapters.ad import AdAdapter
    from deal_hunter.adapters.onmap import OnMapAdapter
    from deal_hunter.adapters.yad2 import Yad2Adapter

    assert Yad2Adapter.alert_on_empty and AdAdapter.alert_on_empty
    assert not getattr(OnMapAdapter, "alert_on_empty", False)


def test_onmap_raises_on_a_bad_response():
    from unittest.mock import patch

    import pytest

    from deal_hunter.adapters.onmap import OnMapAdapter

    adapter = OnMapAdapter(["or-yehuda"], {})
    with patch("deal_hunter.adapters.onmap.fetch", return_value=None):
        with pytest.raises(RuntimeError):
            list(adapter.fetch_feed(None))
    with patch("deal_hunter.adapters.onmap.fetch", return_value={"data": [], "meta": {}}):
        assert list(adapter.fetch_feed(None)) == []


def test_alerts_at_threshold_then_on_reminders_only():
    def msg(streak):
        return health_message("yad2", prev_streak=streak - 1, streak=streak, threshold=3, last_error="boom")

    assert msg(1) is None and msg(2) is None
    assert "3 scans" in msg(3) and "boom" in msg(3)
    assert msg(4) is None
    assert msg(3 + REMIND_EVERY) is not None


def test_recovery_message_only_after_an_alerted_outage():
    assert "again" in health_message("yad2", prev_streak=5, streak=0, threshold=3)
    assert health_message("yad2", prev_streak=2, streak=0, threshold=3) is None


def test_threshold_zero_disables():
    assert health_message("yad2", prev_streak=9, streak=10, threshold=0) is None
