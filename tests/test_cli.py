import json
import stat
from unittest.mock import AsyncMock, Mock

import pytest
from facebook_marketplace_scraper import cli
from facebook_marketplace_scraper.models import RawAdvertisement
from facebook_marketplace_scraper.photos import browser_photos


async def test_export_json_and_skip_known_ids(tmp_path, monkeypatch):
    known = tmp_path / "known.json"
    known.write_text('["123"]')
    rows = [RawAdvertisement(
        source="facebook_marketplace", external_id="456", text="Квартира ฿10000",
        raw_data={"photo_urls": ["https://example.invalid/photo.jpg"]},
    )]

    async def fetch(self, *, known_external_ids, export):
        assert known_external_ids == {"123"}
        export(rows)
        return rows

    monkeypatch.setattr(cli.FacebookMarketplaceCollector, "fetch", fetch)
    destination = tmp_path / "output" / "listings.json"
    assert await cli.collect(destination, known) == 1
    result = json.loads(destination.read_text())
    assert result[0]["external_id"] == "456"
    assert result[0]["text"] == "Квартира ฿10000"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


async def test_existing_output_rejected_before_collection(tmp_path, monkeypatch):
    destination = tmp_path / "listings.json"
    destination.write_text("keep")
    fetch = AsyncMock()
    monkeypatch.setattr(cli.FacebookMarketplaceCollector, "fetch", fetch)
    with pytest.raises(FileExistsError):
        await cli.collect(destination)
    fetch.assert_not_awaited()
    assert destination.read_text() == "keep"


@pytest.mark.parametrize("value", [{"id": "123"}, [123], "123"])
async def test_invalid_known_ids_rejected_before_collection(tmp_path, monkeypatch, value):
    known = tmp_path / "known.json"
    known.write_text(json.dumps(value))
    fetch = AsyncMock()
    monkeypatch.setattr(cli.FacebookMarketplaceCollector, "fetch", fetch)
    with pytest.raises(ValueError, match="JSON array of strings"):
        await cli.collect(tmp_path / "out.json", known)
    fetch.assert_not_awaited()


async def test_failed_collection_does_not_write_output(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.FacebookMarketplaceCollector, "fetch", AsyncMock(side_effect=RuntimeError("stop")))
    destination = tmp_path / "out.json"
    with pytest.raises(RuntimeError, match="stop"):
        await cli.collect(destination)
    assert not destination.exists()


async def test_photo_urls_are_returned_without_downloads():
    page = AsyncMock()
    page.evaluate.return_value = {"urls": ["https://example.invalid/1.jpg"], "complete": True}
    assert await browser_photos(page) == {
        "photo_urls": ["https://example.invalid/1.jpg"], "photos_complete": True,
    }
    page.request.get.assert_not_called()


async def test_unreadable_gallery_is_incomplete():
    page = AsyncMock()
    page.evaluate.side_effect = RuntimeError("gone")
    assert await browser_photos(page) == {"photo_urls": [], "photos_complete": False}


@pytest.mark.parametrize("reason", ["restriction", "login"])
async def test_pause_survives_restart_until_verified_login(tmp_path, monkeypatch, reason):
    from contextlib import asynccontextmanager
    from unittest.mock import MagicMock

    from facebook_marketplace_scraper import collector, login

    settings = cli.Settings(facebook_storage_state=str(tmp_path / "state.json"),
                            facebook_start_hour=0, facebook_end_hour=24)
    monkeypatch.setattr(login, "get_settings", lambda: settings)
    monkeypatch.setattr("builtins.input", lambda _: "")
    page = MagicMock(url="https://www.facebook.com/marketplace/")
    page.goto = AsyncMock()
    page.locator.return_value.inner_text = AsyncMock(return_value="Marketplace")
    page.locator.return_value.count = AsyncMock(return_value=0)
    context = AsyncMock()
    context.new_page.return_value = page
    opened = []

    @asynccontextmanager
    async def browser(self, **kwargs):
        opened.append(kwargs)
        yield context

    cls = cli.FacebookMarketplaceCollector
    monkeypatch.setattr(cls, "browser_context", browser)
    error = (collector.FacebookRestrictionError if reason == "restriction"
             else collector.FacebookSessionExpiredError)
    fetch = AsyncMock(side_effect=error("stop"))
    monkeypatch.setattr(cls, "_fetch_from_context", fetch)
    with pytest.raises(error):
        await cls(settings).fetch()
    with pytest.raises(collector.FacebookRestrictionError, match="paused"):
        await cls(settings).fetch()
    assert len(opened) == 1
    context.cookies.return_value = []
    with pytest.raises(RuntimeError, match="not confirmed"):
        await login.main()
    assert cls(settings).pause_path.exists()
    context.cookies.return_value = [{"name": "c_user", "value": "123"}]
    await login.main()
    fetch.side_effect = None
    fetch.return_value = []
    assert await cls(settings).fetch() == []


async def test_resume_after_interrupt_and_failed_export(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    settings = cli.Settings(_env_file=None, facebook_storage_state=str(tmp_path / "state.json"),
                            facebook_start_hour=0, facebook_end_hour=24)
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    cls = cli.FacebookMarketplaceCollector
    opened = []

    @asynccontextmanager
    async def browser(self):
        yield None

    async def run(self, context, known, *, on_listing, check_known):
        results = []
        for identifier in ["1", "2"]:
            if identifier not in known:
                opened.append(identifier)
                raw = RawAdvertisement(source=self.name, external_id=identifier, text="Condo",
                                       raw_data={"feed_kinds": ["rent"]})
                await on_listing(raw)
                raw.raw_data["feed_kinds"] = ["rent", "sale"]
                results.append(raw)
                if identifier == "1":
                    raise ConnectionError("stopped")
        return results

    monkeypatch.setattr(cls, "browser_context", browser)
    monkeypatch.setattr(cls, "_fetch_from_context", run)
    output = tmp_path / "listings.json"
    with pytest.raises(ConnectionError):
        await cli.collect(output)
    assert not output.exists()
    with monkeypatch.context() as patch:
        patch.setattr(cli.os, "link", Mock(side_effect=OSError("disk error")))
        with pytest.raises(OSError):
            await cli.collect(output)
    assert not output.exists()
    assert await cli.collect(output) == 2
    assert [row["external_id"] for row in json.loads(output.read_text())] == ["1", "2"]
    assert json.loads(output.read_text())[1]["raw_data"]["feed_kinds"] == ["rent", "sale"]
    assert await cli.collect(tmp_path / "next.json") == 0
    assert opened == ["1", "2"]
