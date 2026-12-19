"""Discovery and profile regression tests; browser traffic is fulfilled locally."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import async_playwright

from facebook_marketplace_scraper.collector import (
    FacebookMarketplaceCollector,
    FacebookRestrictionError,
)
from facebook_marketplace_scraper.config import Settings
from facebook_marketplace_scraper.feed import (
    FeedCapture,
    candidate_from_node,
    json_documents,
)
from facebook_marketplace_scraper.profile import profile_lock


def listing(identifier, amount=10000, city="Pattaya"):
    return {
        "id": identifier, "marketplace_listing_title": "Condo",
        "listing_price": {"amount": str(amount), "currency": "THB", "formatted_amount": f"฿{amount}"},
        "location": {"reverse_geocode": {"city": city}},
    }


def batch(*nodes, more=True):
    return {"data": {"marketplace_search": {"feed_units": {
        "edges": [{"node": {"listing": node}} for node in nodes],
        "page_info": {"has_next_page": more},
    }}}}


def test_json_stream_ignores_recommendations_and_invalid_nodes():
    capture = FeedCapture(None, 10)
    body = 'for (;;);\n' + json.dumps(batch(listing("1"))) + '\ninvalid\n' + json.dumps({
        **batch(listing("2"), listing("1"), {"id": "3"}, more=False),
        "recommendations": {"listing": listing("999")},
    })
    for doc in json_documents(body):
        capture.absorb(doc)
    assert set(capture.candidates) == {"1", "2"}
    assert capture.candidates["1"]["price_amount"] == 10000
    assert capture.finished
    assert candidate_from_node(listing("invalid")) is None
    assert candidate_from_node(listing("4", amount="NaN"))["price_amount"] is None
    assert json_documents(json.dumps(batch(listing("5")), indent=2))


async def test_price_ranges_are_bounded_disjoint_and_deduplicated(monkeypatch):
    settings = Settings(_env_file=None, facebook_price_split_threshold=2,
                        facebook_price_split_max_searches=2)
    collector = FacebookMarketplaceCollector(settings)
    items = [candidate_from_node(listing(str(i), i * 10000)) for i in (1, 2, 3)]
    search = AsyncMock(side_effect=[items[:2], items[:1], items[1:]])
    monkeypatch.setattr(collector, "_collect_candidates", search)
    result = await collector._search_category(AsyncMock(), "propertyrentals")
    assert [item["id"] for item in result] == ["1", "2", "3"]
    assert search.call_args_list[1].kwargs == {"min_price": 0, "max_price": 10000, "visit": None}
    assert search.call_args_list[2].kwargs == {"min_price": 10001, "max_price": None, "visit": None}
    assert search.await_count == 3


async def test_price_split_requires_reliable_prices(monkeypatch):
    collector = FacebookMarketplaceCollector(Settings(_env_file=None, facebook_price_split_threshold=2))
    items = [{"id": "1"}, {"id": "2"}]
    search = AsyncMock(return_value=items)
    monkeypatch.setattr(collector, "_collect_candidates", search)
    assert await collector._search_category(AsyncMock(), "propertyrentals") == items
    search.assert_awaited_once()


def stream(*batches, seller=False):
    source = iter(batches)

    async def emit(page, url, *, visit, **kwargs):
        rows = next(source)
        for row in rows:
            await visit(dict(row, additional_visit=seller or row.get("additional_visit", False)))
        return rows

    return AsyncMock(side_effect=emit)


@pytest.mark.parametrize("detail_limit, expected", [(1, ["1"]), (5, ["1", "2"])])
@pytest.mark.parametrize("with_browsing", [False, True])
async def test_seller_discovery_uses_shared_deduplication_and_due_checks(
    monkeypatch, detail_limit, expected, with_browsing,
):
    collector = FacebookMarketplaceCollector(Settings(_env_file=None, facebook_detail_limit=detail_limit,
                                                               facebook_photo_browsing_enabled=with_browsing))
    from facebook_marketplace_scraper import collector as facebook
    browse = AsyncMock()
    monkeypatch.setattr(facebook, "browse_listing_photos", browse)
    monkeypatch.setattr(facebook.random, "random", lambda: 0.0)
    feed = MagicMock(close=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=feed))
    monkeypatch.setattr(collector, "_search_category", stream(
        [{"id": "1"}, {"id": "9"}], [{"id": "1"}],
    ))
    fetch = AsyncMock(return_value=SimpleNamespace(raw_data={
        "seller_profile_url": "https://www.facebook.com/marketplace/profile/10/",
    }))
    monkeypatch.setattr(collector, "_fetch_detail", fetch)
    seller = stream([{"id": "1"}, {"id": "2"}, {"id": "9"}, {"id": "8"}], seller=True)
    monkeypatch.setattr(collector, "_collect_seller_candidates", seller)
    check = AsyncMock()
    await collector._fetch_from_context(context, {"8", "9"}, check_known=check)
    assert [call.args[1]["id"] for call in fetch.call_args_list] == expected
    seller.assert_awaited_once()
    assert browse.await_count == int(with_browsing and detail_limit > 1)
    check.assert_awaited_once_with(context, {"8", "9"})
    if detail_limit > 1:
        assert fetch.call_args_list[1].args[1]["feed_kinds"] == set()


def test_profile_lock_rejects_simultaneous_login_or_worker(tmp_path):
    with (profile_lock(tmp_path), pytest.raises(RuntimeError, match="already in use"),
          profile_lock(tmp_path)):
        pass
    with profile_lock(tmp_path):
        pass


@pytest.fixture
async def offline_page():
    executable = os.environ.get("TEST_BROWSER_EXECUTABLE")
    if not executable:
        pytest.skip("Set TEST_BROWSER_EXECUTABLE for offline browser tests")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)
        context = await browser.new_context(service_workers="block")
        await context.route("**/*", lambda route: route.fulfill(body="", content_type="text/html"))
        page = await context.new_page()
        yield page
        await browser.close()


async def test_embedded_network_json_and_html_fallback(offline_page):
    page = offline_page
    html = '''<body>Within 10 km<div style="height:5000px">
    <a href="/marketplace/item/2/?category_feed=1" aria-label="Pattaya condo">Condo</a>
    <a href="/marketplace/item/1/?category_feed=1" aria-label="Pattaya condo">Condo</a>
    <script type="application/json">PAYLOAD</script>
    <script>fetch('/api/graphql/', {method:'POST'});</script></div></body>'''.replace(
        "PAYLOAD", json.dumps(batch(listing("1"))),
    )
    async def respond(route):
        if "/api/graphql" in route.request.url:
            await route.fulfill(content_type="application/json", body=json.dumps(batch(
                listing("3"), listing("4", city="Bangkok"), more=False,
            )))
        else:
            await route.fulfill(content_type="text/html", body=html)
    await page.route("**/*", respond)
    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    found = await collector._collect_candidates(page, "propertyrentals")
    assert {item["id"] for item in found} == {"1", "2", "3"}
    assert next(item for item in found if item["id"] == "1")["price_amount"] == 10000


async def test_html_only_fallback_and_seller_local_filter(offline_page):
    await offline_page.route("**/*", lambda route: route.fulfill(content_type="text/html", body='''
      <main role="main"><a href="/marketplace/item/2/" aria-label="Pattaya condo">Condo</a>
      <a href="/marketplace/item/3/" aria-label="Bangkok condo">Condo</a></main>'''))
    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    result = await collector._collect_seller_candidates(
        offline_page, "https://www.facebook.com/marketplace/profile/10/",
    )
    assert [item["id"] for item in result] == ["2"]


async def test_warning_during_seller_enrichment_is_not_swallowed(offline_page):
    await offline_page.route("**/*", lambda route: route.fulfill(
        body="We suspect automated behavior on your account", content_type="text/html",
    ))
    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    with pytest.raises(FacebookRestrictionError):
        await collector._collect_seller_candidates(
            offline_page, "https://www.facebook.com/marketplace/profile/10/",
        )


async def test_profile_bootstrap_once_and_reuse_without_storage_state(tmp_path):
    executable = os.environ.get("TEST_BROWSER_EXECUTABLE")
    if not executable:
        pytest.skip("Set TEST_BROWSER_EXECUTABLE for offline browser tests")
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"cookies": [], "origins": [{
        "origin": "https://example.invalid", "localStorage": [{"name": "test", "value": "seed"}],
    }]}))
    profile = tmp_path / "profile"
    settings = Settings(_env_file=None, facebook_profile_dir=str(profile),
                        facebook_storage_state=str(state), facebook_browser_executable=executable)
    collector = FacebookMarketplaceCollector(settings)
    for expected in ("seed", "refreshed"):
        async with collector.browser_context(persist_storage_state=False) as context:
            await context.route("**/*", lambda route: route.fulfill(body="<html></html>", content_type="text/html"))
            page = await context.new_page()
            await page.goto("https://example.invalid")
            assert await page.evaluate("localStorage.getItem('test')") == expected
            await page.evaluate("localStorage.setItem('test', 'refreshed')")
        state.unlink(missing_ok=True)
    assert (profile / ".initialized").is_file()


async def test_capture_detaches_listener_and_cancels_pending_body_on_error():
    import asyncio

    page = MagicMock()
    capture = FeedCapture(page, 10)
    pending_read = asyncio.Event()
    response = SimpleNamespace(url="https://www.facebook.com/api/graphql/", text=pending_read.wait)
    with pytest.raises(RuntimeError, match="stop"):
        async with capture:
            capture.on_response(response)
            raise RuntimeError("stop")
    page.remove_listener.assert_called_once_with("response", capture.on_response)
    assert all(task.cancelled() for task in capture.tasks)


async def test_disabled_expansions_do_not_visit_extra_pages(monkeypatch):
    collector = FacebookMarketplaceCollector(Settings(
        _env_file=None, facebook_price_split_enabled=False, facebook_seller_listings_enabled=False,
    ))
    search = AsyncMock(return_value=[candidate_from_node(listing("1"))])
    monkeypatch.setattr(collector, "_collect_candidates", search)
    assert len(await collector._search_category(AsyncMock(), "propertyrentals")) == 1
    search.assert_awaited_once()
    feed = MagicMock(close=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=feed))
    monkeypatch.setattr(collector, "_search_category", stream([{"id": "1"}], []))
    monkeypatch.setattr(collector, "_fetch_detail", AsyncMock(return_value=SimpleNamespace(raw_data={
        "seller_profile_url": "https://www.facebook.com/marketplace/profile/10/",
    })))
    seller = AsyncMock()
    monkeypatch.setattr(collector, "_collect_seller_candidates", seller)
    await collector._fetch_from_context(context, set())
    seller.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
async def test_seller_stream_shares_detail_limit(monkeypatch, enabled):
    collector = FacebookMarketplaceCollector(Settings(
        _env_file=None, facebook_detail_limit=3, facebook_photo_browsing_enabled=False,
        facebook_seller_browsing_enabled=enabled, facebook_seller_browsing_max_cards=2,
    ))
    feed = MagicMock(close=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=feed))
    monkeypatch.setattr(collector, "_search_category", stream(
        [{"id": "1", "additional_visit": True}], [],
    ))
    fetch = AsyncMock(return_value=SimpleNamespace(raw_data={
        "seller_profile_url": "https://www.facebook.com/marketplace/profile/10/",
    }))
    monkeypatch.setattr(collector, "_fetch_detail", fetch)
    seller = stream([
        {"id": "1"}, {"id": "2"}, {"id": "2"}, {"id": "9"}, {"id": "3"}, {"id": "4"},
    ], seller=True)
    monkeypatch.setattr(collector, "_collect_seller_candidates", seller)
    check = AsyncMock()
    result = await collector._fetch_from_context(context, {"9"}, check_known=check)
    assert len(result) == 3
    assert [call.args[1]["id"] for call in fetch.call_args_list] == ["1", "2", "3"]
    assert collector.feed_stats["seller"]["unique_new"] == 3
    assert collector.feed_stats["seller"]["known"] == 1
    assert collector.feed_stats["seller"]["attempted"] == 2
    seller.assert_awaited_once()
    assert seller.await_args.args == (feed, "https://www.facebook.com/marketplace/profile/10/")
    assert seller.await_args.kwargs["browse"] is enabled
    check.assert_awaited_once_with(context, {"9"})


async def test_feed_scroll_modal_and_back_navigation(offline_page):
    page = offline_page
    html = """
    <div>Within 10 km</div><main role="main"><h1>Feed</h1>
    <a href="/marketplace/item/10/?category_feed=1" aria-label="Pattaya"
       onclick="event.preventDefault(); document.querySelector('dialog').showModal()">Open</a>
    <div style="height:5000px"></div>
    <dialog role="dialog"><h1>Condo</h1><div>Listed today</div><div>Description</div>
    <button onclick="this.outerHTML='<div>Full details</div>'">See more</button></dialog></main>
    <script>onscroll=()=>{
        if (scrollY >= 2200 && !document.getElementById('later'))
          document.querySelector('main').insertAdjacentHTML('beforeend',
            '<a id="later" href="/marketplace/item/11/?category_feed=1">Pattaya condo</a>');
    }</script>"""

    async def respond(route):
        if "/marketplace/item/" in route.request.url:
            assert "/item/11/" in route.request.url
            await route.fulfill(content_type="text/html", body="""
                <main role="main"><h1>Second</h1><div>Listed today</div>
                <div>Description</div><div>Another condo</div></main>""")
        else:
            await route.fulfill(content_type="text/html", body=html)

    await page.context.route("**/*", respond)
    collector = FacebookMarketplaceCollector(Settings(
        _env_file=None, facebook_max_scrolls=6, facebook_price_split_enabled=False,
        facebook_seller_listings_enabled=False,
    ))
    saved = []

    async def save(row):
        saved.append(row.external_id)

    returned = []
    page.context.on("page", lambda tab: tab.on("close", lambda _: returned.append(tab.url)))
    rows = await collector._fetch_from_context(page.context, set(), on_listing=save)
    assert saved == ["10", "11"]
    assert collector._stages["opened"] == collector._stages["open_attempted"] == 2
    assert collector._stages["feed_compared"] >= 1
    assert [row.text for row in rows] == ["Condo\n\nFull details", "Second\n\nAnother condo"]
    assert rows[0].raw_data["feed_kinds"] == ["rent", "sale"]
    assert len(returned) == 1
    assert "/propertyforsale/" in returned[0]


async def test_structured_card_waits_for_rendered_link(offline_page):
    html = """<div>Within 10 km</div><main role="main"><h1>Feed</h1>
    <div style="height:5000px"></div>
    <dialog role="dialog"><h1>Late card</h1><div>Listed today</div></dialog></main>
    <script type="application/json">PAYLOAD</script>
    <script>onscroll=()=>{
        if (scrollY > 800 && !document.querySelector('a')) {
            const a = document.createElement('a');
            a.href = '/marketplace/item/42/';
            a.textContent = 'Pattaya';
            a.onclick = e => {e.preventDefault(); document.querySelector('dialog').showModal()};
            document.body.appendChild(a);
        }
    }</script>""".replace("PAYLOAD", json.dumps(batch(listing("42"), more=False)))
    await offline_page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
    collector = FacebookMarketplaceCollector(Settings(_env_file=None, facebook_max_scrolls=4))
    saved = []

    async def visit(candidate):
        candidate["feed_kinds"] = {"rent"}
        saved.append(await collector._fetch_detail(offline_page, candidate))
        await offline_page.keyboard.press("Escape")

    await collector._collect_candidates(offline_page, "propertyrentals", visit=visit)
    row, = saved
    assert row.external_id == "42"
    assert row.title == "Late card"


async def test_processes_ephemeral_tiles_before_scroll_and_category_change(offline_page):
    events = []
    html = """
    <div>Within 10 km</div><main role="main"><h1>Feed</h1>
    <a id="tile" href="/marketplace/item/101/?category_feed=1">Pattaya</a>
    <div style="height:4000px"></div></main>
    <dialog role="dialog"><h1>Condo</h1><div>Listed today</div></dialog>
    <script>
    const tile = document.querySelector('#tile');
    tile.onclick = e => {e.preventDefault();document.querySelector('dialog').showModal()};
    onscroll = () => {
        if (scrollY > 0) {
            tile.href = '/marketplace/item/102/?category_feed=1';
            tile.style.position = 'fixed';
            tile.style.top = '20px';
        }
    };
    </script>"""

    async def respond(route):
        kind = "rent" if "propertyrentals" in route.request.url else "sale"
        events.append(kind)
        await route.fulfill(content_type="text/html", body=html if kind == "rent"
                            else "<div>Within 10 km</div>")

    async def save(row):
        events.append(row.external_id)

    await offline_page.context.route("**/*", respond)
    collector = FacebookMarketplaceCollector(Settings(
        _env_file=None, facebook_max_scrolls=1, facebook_price_split_enabled=False,
        facebook_seller_listings_enabled=False,
    ))
    await collector._fetch_from_context(offline_page.context, set(), on_listing=save)
    assert events == ["rent", "101", "102", "sale"]


@pytest.mark.parametrize("cover", ["partial", "duplicate", "nested"])
async def test_card_click_uses_only_exposed_link_and_waits_for_description(offline_page, cover):
    page = offline_page
    markup = """<style>
      a, button { display:block;width:240px;height:80px;position:relative }
      .cover {position:absolute;left:70px;top:0;width:100px;height:80px;z-index:2}
      .duplicate .cover {left:0;width:240px}
      .duplicate a + a {margin-top:15px}
      </style>
      <main role="main"><div>Within 10 km</div>
      <div class="MODE" style="position:relative">
        <a href="/marketplace/item/42/?category_feed=1">Pattaya NESTED</a>
        DUPLICATE
        COVER
      </div></main>
      <dialog role="dialog"><h1>Apartment</h1><div>Listed today</div></dialog>
      <script>
      window.badClicks = 0;
      document.querySelectorAll('.cover').forEach(el=>el.onclick=e=>{
          e.preventDefault();e.stopPropagation();badClicks++;
      });
      document.querySelectorAll('a').forEach(a=>a.onclick=e=>{
        e.preventDefault();
        const d=document.querySelector('dialog');
        d.showModal();
        setTimeout(()=>{
          d.insertAdjacentHTML('beforeend','<div>Description</div><div>Rental</div><button>See more</button>');
          const b=d.querySelector('button');
          b.onclick=()=>{
            b.remove();
            setTimeout(()=>d.insertAdjacentHTML('beforeend','<div>Example Residence</div>'),350);
          };
        },300);
      });
      </script>"""
    markup = (markup.replace("MODE", cover)
              .replace("NESTED", '<span class="cover" role="button">Badge</span>' if cover == "nested" else "")
              .replace("DUPLICATE", '<a href="/marketplace/item/42/">Other link</a>' if cover == "duplicate" else "")
              .replace("COVER", '<div class="cover"></div>' if cover != "nested" else ""))
    await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=markup))
    await page.goto("https://www.facebook.com/marketplace/")
    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    result = await collector._fetch_detail(page, {
        "id": "42", "url": "https://www.facebook.com/marketplace/item/42/",
        "feed_url": page.url, "feed_kinds": {"rent"}, "feed_label": "Pattaya",
    })
    assert await page.evaluate("badClicks") == 0
    assert result.text.endswith("Example Residence")
    assert result.raw_data["description_chars"] == len("Rental\nExample Residence")


async def test_blocked_card_never_clicks_overlay(offline_page):
    page = offline_page
    await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
      <a href="/marketplace/item/42/">Pattaya</a>
      <div style="position:fixed;inset:0" onclick="window.wrong=true"></div>"""))
    await page.goto("https://www.facebook.com/marketplace/")
    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    candidate = {"id": "42", "feed_url": page.url, "origin": "rent",
                 "visible_ids": {"42", "43"}, "feed_selector": "a:visible"}
    assert await collector._fetch_detail(page, candidate) is None
    assert candidate["feed_delta"] == (1, 0)
    assert collector.feed_stats["rent"]["blocker.other"] == 1
    assert not await page.evaluate("window.wrong")
    assert collector._outcomes["open_failed"] == 1
    assert collector._failures == {"click.covered": 1}
    assert not collector._stages["opened"]



async def test_missing_and_hidden_links_have_distinct_outcomes(offline_page):
    page = offline_page
    await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
        <a hidden href="/marketplace/item/42/">Hidden</a>
        <a href="/marketplace/item/421/">Other</a>"""))
    await page.goto("https://www.facebook.com/marketplace/")
    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    for identifier in ("42", "43"):
        assert await collector._fetch_detail(page, {"id": identifier, "feed_url": page.url}) is None
    assert collector._failures == {"find_link.link_missing": 1, "find_link.link_hidden": 1}
    assert collector._stages == {"open_attempted": 2, "open_failed": 2}


async def test_failure_after_open_is_read_failure(monkeypatch, caplog):
    from playwright.async_api import Error

    from facebook_marketplace_scraper import collector as facebook

    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    page = MagicMock(url="feed")
    root = MagicMock()
    root.locator.return_value.first.inner_text = AsyncMock(side_effect=Error("private text"))
    monkeypatch.setattr(facebook, "_open_from_feed", AsyncMock(return_value=root))
    monkeypatch.setattr(facebook, "check_facebook_page", AsyncMock())
    assert await collector._fetch_detail(page, {"id": "1", "feed_url": "feed"}) is None
    assert collector._stages == {"open_attempted": 1, "opened": 1, "read_failed": 1}
    assert collector._outcomes == {"read_failed": 1}
    assert "private text" not in caplog.text


async def test_open_failure_still_consumes_limit_and_skips_duplicates(monkeypatch, caplog):
    from facebook_marketplace_scraper import collector as facebook

    collector = FacebookMarketplaceCollector(Settings(_env_file=None, facebook_detail_limit=2))
    page = MagicMock(url="feed", close=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=page))
    first = {"id": "1", "feed_url": "different"}
    second = {"id": "2", "feed_url": "different"}
    monkeypatch.setattr(collector, "_search_category", stream(
        [first, first], [first, second, {"id": "3"}],
    ))
    monkeypatch.setattr(facebook, "check_facebook_page", AsyncMock())
    with caplog.at_level("INFO"):
        assert await collector._fetch_from_context(context, set()) == []
    assert collector._stages == {
        "discovered": 3, "open_attempted": 2, "open_failed": 2,
        "opened": 0, "read_failed": 0, "saved": 0,
    }
    assert collector._failures == {"find_link.feed_url_changed": 2}
    assert '"opened": 0' in caplog.text
    assert '"saved": 0' in caplog.text


async def test_saved_counts_new_sqlite_rows_only(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager

    from facebook_marketplace_scraper.models import RawAdvertisement

    collector = FacebookMarketplaceCollector(Settings(
        _env_file=None, facebook_start_hour=0, facebook_end_hour=24,
        facebook_storage_state=str(tmp_path / "state.json"),
    ))

    @asynccontextmanager
    async def browser():
        yield SimpleNamespace(new_page=AsyncMock(return_value=MagicMock(close=AsyncMock())))

    monkeypatch.setattr(collector, "browser_context", browser)
    monkeypatch.setattr(collector, "_search_category", stream([{"id": "1"}], [], [{"id": "1"}], []))
    row = RawAdvertisement(source=collector.name, external_id="1", text="Condo", raw_data={})
    monkeypatch.setattr(collector, "_fetch_detail", AsyncMock(return_value=row))
    assert len(await collector.fetch()) == 1
    assert collector._stages["saved"] == 1
    assert await collector.fetch() == []
    assert collector._stages["saved"] == 0



async def test_feed_replacement_after_return(offline_page, caplog):
    html = """<div>Within 10 km</div>
        <a href="/marketplace/item/41/?category_feed=1">Pattaya</a>"""
    await offline_page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
    collector = FacebookMarketplaceCollector(Settings(_env_file=None, facebook_max_scrolls=1))

    async def visit(candidate):
        if candidate["id"] == "41":
            candidate["return_offset"] = 0
            await offline_page.locator("a").evaluate(
                "a => a.href = '/marketplace/item/42/?category_feed=1'"
            )

    with caplog.at_level("INFO"):
        await collector._collect_candidates(offline_page, "propertyrentals", visit=visit)
    assert collector._stages["feed_changed"] == 1
    assert "item=41 removed=1 added=1" in caplog.text


async def test_failed_return_is_separate_from_read_failure(monkeypatch):
    from playwright.async_api import Error

    from facebook_marketplace_scraper import collector as facebook

    collector = FacebookMarketplaceCollector(Settings(_env_file=None))
    page = MagicMock(close=AsyncMock(), goto=AsyncMock(), evaluate=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=page))
    monkeypatch.setattr(collector, "_search_category", stream(
        [{"id": "1", "return_offset": 0, "feed_url": "feed"}], [],
    ))
    monkeypatch.setattr(collector, "_fetch_detail", AsyncMock(return_value=None))
    monkeypatch.setattr(facebook, "_return_to_feed", AsyncMock(side_effect=Error("return")))
    monkeypatch.setattr(facebook, "check_facebook_page", AsyncMock())
    await collector._fetch_from_context(context, set())
    assert collector._stages["return_failed"] == collector._stages["return_recovered"] == 1
    assert collector._stages["read_failed"] == 0
