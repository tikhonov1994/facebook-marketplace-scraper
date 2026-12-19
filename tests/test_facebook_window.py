import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from facebook_marketplace_scraper import window
from facebook_marketplace_scraper.collector import FacebookMarketplaceCollector
from facebook_marketplace_scraper.config import Settings
from facebook_marketplace_scraper.models import RawAdvertisement


@pytest.mark.parametrize(("utc", "remaining"), [
    ("2026-12-18T23:59:59", -1),
    ("2026-12-19T00:00:00", 15 * 3600),
    ("2026-12-19T14:59:59", 1),
    ("2026-12-19T15:00:00", -9 * 3600),
    ("2026-12-19T17:00:00", -7 * 3600),
])
def test_bangkok_boundaries(utc, remaining):
    now = datetime.fromisoformat(utc).replace(tzinfo=UTC)
    settings = Settings(_env_file=None, facebook_start_hour=7, facebook_end_hour=22)
    assert window.window_seconds(settings, now) == remaining


def test_custom_hours(monkeypatch):
    monkeypatch.setenv("FACEBOOK_START_HOUR", "9")
    monkeypatch.setenv("FACEBOOK_END_HOUR", "21")
    assert window.window_seconds(Settings(_env_file=None), datetime(2026, 1, 1, tzinfo=UTC)) == -7200
    with pytest.raises(ValueError):
        Settings(_env_file=None, facebook_end_hour=9)


async def test_other_timeouts_propagate(monkeypatch):
    monkeypatch.setattr(window, "window_seconds", lambda settings: 10)
    with pytest.raises(TimeoutError, match="network"):
        async with window.browsing_window(None):
            raise TimeoutError("network")


async def test_cutoff_closes_browser_and_returns_checkpoint(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, facebook_storage_state=str(tmp_path / "state.json"),
                        facebook_start_hour=0, facebook_end_hour=24)
    collector = FacebookMarketplaceCollector(settings)
    closed = Mock()

    @asynccontextmanager
    async def browser():
        try:
            yield None
        finally:
            closed()

    async def visit(context, known, *, on_listing, check_known):
        await on_listing(RawAdvertisement(source=collector.name, external_id="1", text="Condo"))
        await asyncio.sleep(10)

    monkeypatch.setattr(collector, "browser_context", browser)
    monkeypatch.setattr(collector, "_fetch_from_context", visit)
    monkeypatch.setattr(window, "window_seconds", lambda settings: 0.05)
    rows = await collector.fetch()
    assert [row.external_id for row in rows] == ["1"]
    closed.assert_called_once()

    async def next_day(context, known, **kwargs):
        assert "1" in known
        return []

    monkeypatch.setattr(collector, "_fetch_from_context", next_day)
    assert await collector.fetch() == []


async def test_night_cli_does_not_open_profile_or_export(tmp_path, monkeypatch):
    from facebook_marketplace_scraper import cli, collector

    monkeypatch.setattr(collector, "window_seconds", lambda settings: -1)
    browser = Mock()
    monkeypatch.setattr(FacebookMarketplaceCollector, "browser_context", browser)
    assert await cli.collect(tmp_path / "night.json") == 0
    browser.assert_not_called()
    assert not list(tmp_path.iterdir())
