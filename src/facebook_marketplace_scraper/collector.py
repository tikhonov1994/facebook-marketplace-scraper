from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import sqlite3
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from playwright.async_api import BrowserContext, Locator, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from facebook_marketplace_scraper.browser_lifecycle import (
    close_browser_resource,
    managed_playwright,
)
from facebook_marketplace_scraper.browsing import browse_listing_photos
from facebook_marketplace_scraper.config import Settings
from facebook_marketplace_scraper.feed import FeedCapture
from facebook_marketplace_scraper.models import RawAdvertisement
from facebook_marketplace_scraper.photos import browser_photos
from facebook_marketplace_scraper.profile import (
    browser_profile_lock,
    profile_lock,
    seed_profile,
)
from facebook_marketplace_scraper.window import browsing_window, window_seconds

logger = logging.getLogger(__name__)


def marketplace_price_label(body: str, title: str) -> str | None:
    """Read only the price block after the exact heading, never description prices."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if title not in lines:
        return None
    candidates = []
    for line in lines[lines.index(title) + 1:][:6]:
        if line.casefold().startswith(("описание", "description", "รายละเอียด", "listed", "опубликовано", "ลงประกาศ")):
            break
        if re.search(r"(?:฿|THB|บาท|бат|Baht|\$|€|USD|EUR)", line, re.IGNORECASE) and re.search(r"\d", line):
            candidates.append(line)
    # Two prices may include a crossed-out value; do not guess which is current.
    return candidates[0] if len(candidates) == 1 else None


def listing_text(title: str, description: str | None, price_label: str | None) -> str:
    return "\n\n".join(part for part in (
        title, f"Facebook Marketplace displayed price: {price_label}" if price_label else None,
        description,
    ) if part)

FACEBOOK_CATEGORIES = {"rent": "propertyrentals", "sale": "propertyforsale"}
LOCAL_LOCATION_MARKERS = (
    "pattaya",
    "พัทยา",
    "паттайя",
    "jomtien",
    "จอมเทียน",
    "na kluea",
    "naklua",
    "บางละมุง",
    "bang lamung",
    "nong prue",
    "หนองปรือ",
    "pratumnak",
    "พระตำหนัก",
)


class FacebookSessionExpiredError(PermissionError):
    """Raised when Facebook redirects the collector to the login page."""


class FacebookRestrictionError(RuntimeError):
    """Facebook requires human review; collection must remain paused."""


def check_facebook_restriction(url: str, text: str = "") -> None:
    path = urlsplit(url).path.lower()
    if any(part in path for part in ("/checkpoint", "/challenge", "/captcha")):
        raise FacebookRestrictionError("security_check")
    normalized = " ".join(text.casefold().split())
    markers = (
        "we suspect automated behavior", "we suspect automated behaviour",
        "suspected automated behavior", "suspected automated behaviour",
        "your account has been temporarily blocked", "you're temporarily blocked",
        "your account has been suspended", "your account has been disabled",
        "confirm you're human", "confirm you’re human", "verify you're human",
        "verify you’re human", "complete the security check",
        "enter the text you see", "введите текст с картинки",
        "подозреваем автоматизирован", "подозрение на автоматизирован",
        "мы заподозрили автоматизированное поведение в вашем аккаунте",
        "подозрении в автоматизации", "подозрительная автоматизированная",
        "ваш аккаунт временно заблокирован", "ваш аккаунт заблокирован",
        "действие временно заблокировано", "подтвердите, что вы человек",
        "подтвердите, что вы не робот", "введите символы с картинки",
        "you can't use this feature right now", "you can’t use this feature right now",
        "вы временно не можете использовать эту функцию",
    )
    if any(marker in normalized for marker in markers):
        raise FacebookRestrictionError("restriction_notice")


async def check_facebook_page(page: Page) -> str:
    check_facebook_restriction(page.url)
    text = await page.locator("body").inner_text(timeout=7000)
    check_facebook_restriction(page.url, text)
    if "/login" in urlsplit(page.url).path or await page.locator('input[type="password"]:visible').count():
        raise FacebookSessionExpiredError("Facebook requests login")
    return text


def relative_age_minutes(label: str) -> int | None:
    normalized = label.replace("\u00a0", " ").casefold()
    day_match = re.search(r"(\d+)\s*(?:дней|дня|день|days?|วัน)", normalized)
    if day_match:
        return int(day_match.group(1)) * 1440
    if any(marker in normalized for marker in (
        "вчера", "yesterday", "около дня", "about a day", "เมื่อวาน", "ประมาณหนึ่งวัน",
    )):
        return 1440
    minute_match = re.search(r"(\d+)\s*(?:мин|minute|min|นาที)", normalized)
    if minute_match:
        return int(minute_match.group(1))
    hour_match = re.search(r"(\d+)\s*(?:час|hour|hr|ชั่วโมง)", normalized)
    if hour_match:
        return int(hour_match.group(1)) * 60
    if any(
        marker in normalized
        for marker in ("около часа", "about an hour", "ประมาณหนึ่งชั่วโมง")
    ):
        return 60
    if any(
        marker in normalized
        for marker in ("только что", "секунд", "just now", "second", "เมื่อสักครู่")
    ):
        return 0
    return None


def is_local_marketplace_label(label: str) -> bool:
    normalized = label.casefold()
    return any(marker in normalized for marker in LOCAL_LOCATION_MARKERS)


def has_radius_confirmation(text: str, radius_km: int) -> bool:
    normalized = text.replace("\u00a0", " ").casefold()
    # Marketplace can display whole miles even with a Russian locale and a
    # kilometre radius in the URL (10 km is displayed as 6 miles).
    displayed_miles = int(radius_km / 1.609344 + 0.5)
    for match in re.finditer(
        r"(?<![\w.,])(?P<distance>\d+(?:[.,]\d+)?)\s*"
        r"(?P<unit>км|km|กม|миль|мили|миля|miles?|mi|ไมล์)(?!\w)",
        normalized,
    ):
        distance = float(match["distance"].replace(",", "."))
        if match["unit"] in {"км", "km", "กม"}:
            if distance == radius_km:
                return True
        elif distance == displayed_miles:
            return True
    return False


def parse_detail_text(body: str, title: str) -> dict[str, str | None]:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    start = lines.index(title) if title in lines else 0
    detail = lines[start:]
    published_label = next(
        (
            line
            for line in detail
            if line.casefold().startswith(("опубликовано", "listed", "ลงประกาศ"))
        ),
        None,
    )

    description = None
    description_markers = ("Описание", "Description", "รายละเอียด")
    description_index = next(
        (detail.index(marker) for marker in description_markers if marker in detail),
        None,
    )
    if description_index is not None:
        end = len(detail)
        for marker in (
            "Ещё",
            "Еще",
            "Показать ещё",
            "Показать еще",
            "See more",
            "ดูเพิ่มเติม",
            "Показать перевод",
            "See translation",
            "Информация о продавце",
            "Seller information",
        ):
            if marker in detail[description_index + 1 :]:
                end = min(end, detail.index(marker, description_index + 1))
        description = "\n".join(detail[description_index + 1 : end]).strip() or None

    seller = None
    seller_markers = ("Информация о продавце", "Seller information")
    seller_index = next((detail.index(marker) for marker in seller_markers if marker in detail), None)
    if seller_index is not None:
        ignored = {*seller_markers}
        seller = next(
            (
                line
                for line in detail[seller_index + 1 :]
                if line not in ignored
                and not line.startswith(("На Facebook", "Joined Facebook", "Если вы считаете"))
            ),
            None,
        )
    return {
        "published_label": published_label,
        "description": description,
        "seller_name": seller,
    }


async def save_refreshed_storage_state(
    context: BrowserContext,
    destination: Path,
) -> None:
    """Atomically persist cookies refreshed during a successful collection."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    try:
        await context.storage_state(path=str(temporary))
        temporary.chmod(0o600)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


# Some layouts scroll inside the results panel instead of the window.
_FEED_SCROLL = """target => {
    let panel = document.querySelector('a[href*="/marketplace/item/"]')?.parentElement;
    while (panel && panel !== document.body) {
        if (panel.scrollHeight > panel.clientHeight &&
            /auto|scroll/.test(getComputedStyle(panel).overflowY)) break;
        panel = panel.parentElement;
    }
    if (!panel || panel === document.body) panel = document.scrollingElement;
    if (target === "next") panel.scrollBy(0, Math.max(1, panel.clientHeight * 0.9));
    else if (typeof target === "number") panel.scrollTop = target;
    return [panel.scrollTop, panel.scrollHeight];
}"""


# Playwright offsets are relative to the padding box. Only accept points
# actually owned by this control, excluding nested buttons and other links.
_CLICK_POINT = """(element, center) => {
    if (center) element.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
    const box = element.getBoundingClientRect();
    let reason = 'outside_viewport_or_too_small', blocker = 'unknown';
    for (const rect of element.getClientRects()) {
        const left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
        const top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
        if (right - left < 2 || bottom - top < 2) continue;
        reason = 'covered';
        for (const fy of [0.5, 0.25, 0.75, 0.1, 0.9]) {
            for (const fx of [0.5, 0.25, 0.75, 0.1, 0.9]) {
                const x = left + (right - left) * fx, y = top + (bottom - top) * fy;
                const hit = document.elementFromPoint(x, y);
                if (!hit || !element.contains(hit)) {
                    if (hit && blocker === 'unknown') {
                        if (hit.closest('dialog,[role="dialog"]')) blocker = 'dialog';
                        else if (hit.closest('nav,header,[role="navigation"]')) blocker = 'navigation';
                        else if (hit.closest('button,[role="button"]')) blocker = 'button';
                        else if (hit.closest('a')) blocker = 'link';
                        else if (hit.closest('img,video')) blocker = 'media';
                        else blocker = 'other';
                    }
                    continue;
                }
                const control = hit.closest('a, button, input, select, textarea, [role="button"]');
                if (control && control !== element && element.contains(control)) {
                    reason = 'nested_control';
                    continue;
                }
                return {x: x - box.left - element.clientLeft, y: y - box.top - element.clientTop};
            }
        }
    }
    return {reason, blocker};
}"""


class _ListingFailure(PlaywrightError):
    """A bounded diagnostic code, safe to aggregate without page content."""


async def click_visible_control(
    page: Page, locator: Locator, *, timeout: int, item_path: str | None = None,
) -> None:
    """Use normal Playwright actionability checks even when a tile is partly covered."""
    deadline = asyncio.get_running_loop().time() + timeout / 1000
    blocker = "unknown"
    for attempt in range(5):
        await check_facebook_page(page)
        reason = "control_disappeared"
        for control in await locator.all():
            remaining = int((deadline - asyncio.get_running_loop().time()) * 1000)
            if remaining <= 0:
                raise _ListingFailure("control_timeout")
            if item_path:
                href = urlsplit(await control.evaluate("a => a.href", timeout=remaining))
                if (href.hostname not in {"www.facebook.com", "facebook.com", "m.facebook.com"}
                        or href.scheme != "https" or href.path.rstrip("/") != item_path):
                    reason = "link_changed"
                    continue
            point = await control.evaluate(_CLICK_POINT, attempt == 1, timeout=remaining)
            if "reason" in point:
                reason = point["reason"]
                blocker = point.get("blocker", "unknown")
                continue
            await control.click(position=point, timeout=remaining)
            return
        if attempt < 4:
            await page.wait_for_timeout(250)
    error = _ListingFailure(reason)
    if reason == "covered":
        error.blocker = blocker
    raise error


_MORE = re.compile(r"^(?:See more|Ещё|Еще|Показать ещё|Показать еще|ดูเพิ่มเติม)$", re.IGNORECASE)


async def _read_listing_body(page: Page, root: Locator, title: str) -> str:
    # The heading and publication date can precede the description.
    for attempt in range(5):
        if attempt:
            await page.wait_for_timeout(500)
            await check_facebook_page(page)
        body = await root.inner_text(timeout=5000)
        more = root.get_by_text(_MORE)
        if await more.count() == 1 and await more.is_visible():
            await click_visible_control(page, more, timeout=3000)
            before = parse_detail_text(body, title)["description"]
            for _ in range(6):
                await page.wait_for_timeout(250)
                await check_facebook_page(page)
                body = await root.inner_text(timeout=5000)
                description = parse_detail_text(body, title)["description"]
                if description and description != before and not await more.is_visible():
                    break
            return body
        if parse_detail_text(body, title)["description"]:
            break
    return body


async def _open_from_feed(page: Page, candidate: dict, timeout: int) -> Locator:
    feed = candidate["feed_url"]
    if page.url != feed:
        raise _ListingFailure("feed_url_changed")
    await check_facebook_page(page)
    item = candidate["id"]
    path = f"/marketplace/item/{item}"
    link = page.locator(
        f'a[href*="{path}/"]:visible, a[href$="{path}"]:visible, a[href*="{path}?"]:visible'
    )
    if "visible_ids" in candidate:
        # Compare the same selector as discovery, including already known tiles.
        current = await page.locator(candidate["feed_selector"]).evaluate_all(
            r"""nodes => nodes.filter(a => ["www.facebook.com", "facebook.com", "m.facebook.com"]
                     .includes(a.hostname)).map(a => a.pathname.match(/^\/marketplace\/item\/(\d+)\/?$/)?.[1])
                     .filter(Boolean)"""
        )
        before, now = candidate["visible_ids"], set(current)
        candidate["feed_delta"] = (len(before - now), len(now - before))
    if not await link.count():
        # Inspect only on failure. A later DOM sample cannot prove why a tile vanished.
        reason = await page.locator('a[href*="/marketplace/item/"]').evaluate_all(
            r"""(links, path) => {
                const matches = links.filter(a => a.pathname.replace(/\/$/, '') === path);
                if (!matches.length) return 'link_missing';
                return matches.some(a => a.getClientRects().length &&
                    getComputedStyle(a).visibility !== 'hidden')
                    ? 'link_visible_on_recheck' : 'link_hidden';
            }""", path,
        )
        raise _ListingFailure(reason)
    candidate["return_offset"] = (await page.evaluate(_FEED_SCROLL))[0]
    feed_heading = await page.locator('[role="main"] h1:visible').all_inner_texts()
    candidate["open_stage"] = "click"
    await click_visible_control(page, link, timeout=timeout, item_path=path)
    candidate["open_stage"] = "wait_for_card"
    await check_facebook_page(page)
    # A modal may leave the feed URL unchanged. Never read the feed's own heading.
    await page.wait_for_function(
        r"""([feed, path, previous]) => {
            const visible = selector => [...document.querySelectorAll(selector)]
                .find(node => node.getClientRects().length && node.innerText.trim());
            const dialog = visible('[role="dialog"] h1');
            if (location.href === feed) return !!dialog;
            if (location.pathname.replace(/\/$/, '') !== path) return false;
            const heading = visible('[role="main"] h1');
            return !!dialog || (heading && !previous.includes(heading.innerText));
        }""", arg=[feed, path, feed_heading], timeout=timeout,
    )
    await check_facebook_page(page)
    dialog = page.locator('[role="dialog"]:visible').filter(has=page.locator("h1")).last
    if await dialog.count():
        return dialog
    return page.locator('[role="main"]:visible').filter(has=page.locator("h1")).last


async def _return_to_feed(page: Page, candidate: dict) -> None:
    feed = candidate["feed_url"]
    dialog = page.locator('[role="dialog"]:visible').filter(has=page.locator("h1")).last
    await check_facebook_page(page)
    if await dialog.count():
        await page.keyboard.press("Escape")
        try:
            await dialog.wait_for(state="hidden", timeout=2000)
        except PlaywrightTimeoutError:
            candidate["return_fallback"] = "dialog_timeout"
            await check_facebook_page(page)
            await page.goto(feed, wait_until="domcontentloaded")
    elif page.url != feed:
        await page.go_back(wait_until="domcontentloaded")
    await check_facebook_page(page)
    if page.url != feed:
        candidate["return_fallback"] = "feed_url_changed"
        await page.goto(feed, wait_until="domcontentloaded")
        await check_facebook_page(page)
    await page.evaluate(_FEED_SCROLL, candidate["return_offset"])


class FacebookMarketplaceCollector:
    """Collect Pattaya listings with publication ages in seconds, minutes or hours."""

    name = "facebook_marketplace"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.seen_external_ids: set[str] = set()
        self.run_id = uuid.uuid4().hex
        self._outcomes: Counter[str] = Counter()
        self._stages: Counter[str] = Counter()
        self._failures: Counter[str] = Counter()
        self.feed_stats = {key: Counter() for key in ("rent", "sale", "seller")}
        self.completed = False
        self._timezone = ZoneInfo("Asia/Bangkok")

    @property
    def pause_path(self) -> Path:
        state = Path(self._settings.facebook_storage_state)
        return state.with_name(state.name + ".paused")

    async def fetch(
        self,
        known_external_ids: set[str] | None = None,
        *,
        export: Callable[[list[RawAdvertisement]], None] | None = None,
        check_known: Callable[[BrowserContext, set[str]], Awaitable[None]] | None = None,
    ) -> list[RawAdvertisement]:
        if window_seconds(self._settings) <= 0:
            logger.info("Outside Facebook collection hours in Asia/Bangkok, skipping")
            return []
        state = Path(self._settings.facebook_storage_state)
        directory = state.with_name(state.name + ".progress")
        with profile_lock(directory), closing(sqlite3.connect(directory / "history.sqlite3")) as db:
            if self.pause_path.exists():
                raise FacebookRestrictionError(
                    "Collection paused. Review the account and run facebook-scraper login."
                )
            db.execute("CREATE TABLE IF NOT EXISTS listings (id TEXT PRIMARY KEY, pending TEXT)")
            known = set(known_external_ids or ())
            known.update(row[0] for row in db.execute("SELECT id FROM listings"))

            async def save_listing(raw: RawAdvertisement) -> None:
                with db:
                    db.execute("INSERT INTO listings VALUES (?, ?)",
                               (raw.external_id, raw.model_dump_json()))
                self._stages["saved"] += 1

            collected = []
            try:
                async with browsing_window(self._settings) as allowed:
                    if not allowed:
                        return []
                    async with self.browser_context() as context:
                        collected = await self._fetch_from_context(
                            context, known, check_known=check_known, on_listing=save_listing,
                        )
            except (FacebookRestrictionError, FacebookSessionExpiredError):
                self.pause_path.touch(mode=0o600)
                raise
            # A later category can add provenance after the first durable write.
            with db:
                db.executemany("UPDATE listings SET pending = ? WHERE id = ?", (
                    (row.model_dump_json(), row.external_id) for row in collected or ()
                    if len((row.raw_data or {}).get("feed_kinds", [])) > 1
                ))
            rows = [
                RawAdvertisement.model_validate_json(payload)
                for payload, in db.execute(
                    "SELECT pending FROM listings WHERE pending IS NOT NULL ORDER BY rowid"
                )
            ]
            if export:
                export(rows)
            # Keep only IDs once the batch has been delivered.
            with db:
                db.execute("UPDATE listings SET pending = NULL WHERE pending IS NOT NULL")
            return rows

    @asynccontextmanager
    async def browser_context(
        self, *, persist_storage_state: bool = True, headless: bool = True,
        require_auth: bool = True,
    ):
        storage_state = Path(self._settings.facebook_storage_state)
        profile = Path(self._settings.facebook_profile_dir) if self._settings.facebook_profile_dir else None
        initialized = profile is not None and (profile / ".initialized").is_file()
        if require_auth and not initialized and not storage_state.is_file():
            raise ValueError(
                f"Facebook storage state not found: {storage_state}. "
                "Run facebook-scraper login first."
            )

        async with managed_playwright() as playwright:
            launch_options: dict[str, Any] = {
                "headless": headless,
                "args": ["--disable-dev-shm-usage", "--no-sandbox"],
            }
            executable = self._settings.facebook_browser_executable
            if executable and Path(executable).is_file():
                launch_options["executable_path"] = executable
            context_options = {"locale": "ru-RU", "timezone_id": "Asia/Bangkok"}
            if profile:
                with browser_profile_lock(profile) as remember_owner:
                    context = await playwright.chromium.launch_persistent_context(
                        user_data_dir=str(profile), **launch_options, **context_options,
                    )
                    try:
                        remember_owner()
                        if not initialized and storage_state.is_file():
                            await seed_profile(context, storage_state)
                        context.set_default_timeout(self._settings.facebook_page_timeout_seconds * 1000)
                        yield context
                        if persist_storage_state:
                            await save_refreshed_storage_state(context, storage_state)
                        (profile / ".initialized").touch(mode=0o600)
                    finally:
                        await close_browser_resource(context.close(), "facebook persistent context")
            else:
                browser = await playwright.chromium.launch(**launch_options)
                try:
                    if storage_state.is_file():
                        context_options["storage_state"] = str(storage_state)
                    context = await browser.new_context(**context_options)
                    context.set_default_timeout(self._settings.facebook_page_timeout_seconds * 1000)
                    try:
                        yield context
                        if persist_storage_state:
                            await save_refreshed_storage_state(context, storage_state)
                    finally:
                        await close_browser_resource(context.close(), "facebook context")
                finally:
                    await close_browser_resource(browser.close(), "facebook browser")

    async def _fetch_from_context(
        self,
        context: BrowserContext,
        known_external_ids: set[str],
        *,
        on_listing: Callable[[RawAdvertisement], Awaitable[None]] | None = None,
        check_known: Callable[[BrowserContext, set[str]], Awaitable[None]] | None = None,
    ) -> list[RawAdvertisement]:
        self.run_id = uuid.uuid4().hex
        self._outcomes.clear()
        self._stages.clear()
        self._stages.update(discovered=0, open_attempted=0, opened=0, open_failed=0,
                            read_failed=0, saved=0)
        self._failures.clear()
        self.completed = False
        for counts in self.feed_stats.values():
            counts.clear()
        seen_by_feed = {key: set() for key in self.feed_stats}
        self.seen_external_ids = set()
        completed = False
        page = await context.new_page()
        attempted: set[str] = set()
        kinds: dict[str, set[str]] = {}
        advertisements: dict[str, RawAdvertisement] = {}
        sellers: dict[str, bool] = {}
        browsing_visits = 0
        listing_type: str | None = None

        async def visit(candidate):
            nonlocal browsing_visits
            identifier = candidate["id"]
            origin = listing_type or "seller"
            stats = self.feed_stats[origin]
            if identifier not in seen_by_feed[origin]:
                stats["discovered"] += 1
                seen_by_feed[origin].add(identifier)
                if identifier in known_external_ids:
                    stats["known"] += 1
                elif identifier not in kinds:
                    stats["unique_new"] += 1
            if identifier not in kinds:
                self._stages["discovered"] += 1
            categories = kinds.setdefault(identifier, set())
            if listing_type:
                categories.add(listing_type)
            if identifier in known_external_ids:
                self.seen_external_ids.add(identifier)
                return
            if identifier in attempted or len(attempted) >= self._settings.facebook_detail_limit:
                return
            # A failed open still uses one attempt and is never retried in this run.
            attempted.add(identifier)
            candidate["feed_kinds"] = categories
            if len(attempted) == 1 or len(attempted) % 10 == 0:
                logger.info("Facebook details attempted=%d limit=%d", len(attempted),
                            self._settings.facebook_detail_limit)
            stats["attempted"] += 1
            candidate["origin"] = origin
            advertisement = await self._fetch_detail(page, candidate)
            if "feed_delta" in candidate:
                removed, added = candidate["feed_delta"]
                stats["compared"] += 1
                if removed or added:
                    stats["changed"] += 1
                    stats["removed"] += removed
                    stats["added"] += added
                    logger.info("Facebook feed before open run=%s source=%s removed=%d added=%d",
                                self.run_id, origin, removed, added)
            if advertisement is not None:
                if on_listing:
                    await on_listing(advertisement)
                stats["accepted"] += 1
                advertisements[identifier] = advertisement
                if (candidate.get("additional_visit")
                        and self._settings.facebook_photo_browsing_enabled
                        and browsing_visits < self._settings.facebook_photo_browsing_visit_limit
                        and random.random() < 0.5):
                    browsing_visits += 1
                    await browse_listing_photos(
                        page, check_facebook_page,
                        max_steps=self._settings.facebook_photo_browsing_max_steps,
                    )
                seller = (advertisement.raw_data or {}).get("seller_profile_url")
                if (seller and self._settings.facebook_seller_listings_enabled
                        and len(sellers) < self._settings.facebook_seller_page_limit):
                    sellers.setdefault(seller, bool(candidate.get("additional_visit")
                                                    and self._settings.facebook_seller_browsing_enabled))
            # A failed read can also leave a dialog or a full details page open.
            if "return_offset" in candidate:
                try:
                    await _return_to_feed(page, candidate)
                    if fallback := candidate.get("return_fallback"):
                        self._stages["return_fallback"] += 1
                        logger.info("Facebook feed reloaded run=%s item=%s reason=%s",
                                    self.run_id, identifier, fallback)
                except PlaywrightError as error:
                    self._stages["return_failed"] += 1
                    logger.warning("Facebook return failed run=%s item=%s error=%s",
                                   self.run_id, identifier, type(error).__name__)
                    await check_facebook_page(page)
                    await page.goto(candidate["feed_url"], wait_until="domcontentloaded")
                    await check_facebook_page(page)
                    await page.evaluate(_FEED_SCROLL, candidate["return_offset"])
                    self._stages["return_recovered"] += 1

        try:
            for listing_type, category in FACEBOOK_CATEGORIES.items():
                await self._search_category(page, category, visit=visit)
            # Do not navigate away from a live results page to inspect a seller.
            listing_type = None
            visited = set()
            while len(visited) < len(sellers):
                seller = next(url for url in sellers if url not in visited)
                visited.add(seller)
                await self._collect_seller_candidates(page, seller, browse=sellers[seller], visit=visit)
            for identifier, advertisement in advertisements.items():
                if advertisement.raw_data is not None:
                    advertisement.raw_data["feed_kinds"] = sorted(kinds[identifier])
            if check_known and self.seen_external_ids:
                await check_known(context, self.seen_external_ids)
            completed = True
            return list(advertisements.values())
        finally:
            self.completed = completed
            logger.info("Facebook feed statistics run=%s feeds=%s",
                        self.run_id, json.dumps(self.feed_stats, sort_keys=True))
            logger.info(
                "Facebook collection summary run=%s completed=%s candidates=%d known=%d "
                "attempted=%d outcomes=%s stages=%s failures=%s",
                self.run_id, completed, len(kinds),
                len(self.seen_external_ids), len(attempted),
                json.dumps(dict(self._outcomes), sort_keys=True),
                json.dumps(dict(self._stages), sort_keys=True),
                json.dumps(dict(self._failures), sort_keys=True),
            )
            await close_browser_resource(page.close(), "facebook collection page")

    async def _search_category(self, page: Page, category: str, *, visit=None):
        initial = await self._collect_candidates(page, category, visit=visit)
        found = {item["id"]: item for item in initial}
        if not self._settings.facebook_price_split_enabled:
            return initial
        pending = [(initial, 0, None)]
        searches = 0
        threshold = self._settings.facebook_price_split_threshold
        budget = self._settings.facebook_price_split_max_searches
        while pending and searches + 2 <= budget:
            items, lower, upper = pending.pop(0)
            if len(items) < threshold:
                continue
            prices = sorted({item.get("price_amount") for item in items
                             if item.get("price_currency") == "THB"
                             and isinstance(item.get("price_amount"), int)
                             and item["price_amount"] >= lower
                             and (upper is None or item["price_amount"] <= upper)})
            if len(prices) < 2:
                continue
            midpoint = prices[(len(prices) - 1) // 2]
            if midpoint < lower or (upper is not None and midpoint >= upper):
                continue
            for minimum, maximum in ((lower, midpoint), (midpoint + 1, upper)):
                await page.wait_for_timeout(self._settings.facebook_check_pause_seconds * 1000)
                batch = await self._collect_candidates(
                    page, category, min_price=minimum, max_price=maximum, visit=visit,
                )
                searches += 1
                for item in batch:
                    item["additional_visit"] = True
                    found.setdefault(item["id"], item)
                pending.append((batch, minimum, maximum))
        return list(found.values())

    async def _collect_candidates(
        self, page: Page, category: str, *, min_price=None, max_price=None, visit=None,
    ) -> list[dict[str, Any]]:
        location_id = self._settings.facebook_location_id
        url = (
            f"https://www.facebook.com/marketplace/{location_id}/{category}/"
            f"?daysSinceListed=1&sortBy=creation_time_descend&exact=false"
            f"&radius={self._settings.facebook_radius_km}"
        )
        if min_price is not None:
            url += f"&minPrice={min_price}"
        if max_price is not None:
            url += f"&maxPrice={max_price}"
        return await self._read_candidate_page(
            page, url, require_radius=True, additional=min_price is not None, visit=visit,
        )

    async def _collect_seller_candidates(self, page: Page, url: str, *, browse=False, visit=None):
        try:
            return await self._read_candidate_page(
                page, url, require_radius=False, browse=browse, additional=True, visit=visit,
            )
        except PlaywrightError:
            # Do not hide challenges behind an optional enrichment failure.
            await check_facebook_page(page)
            logger.warning("Unable to read Facebook seller listings")
            return []

    async def _save_radius_diagnostics(self, page: Page, requested_url: str, text: str) -> None:
        captured_at = datetime.now(self._timezone)
        directory = (
            Path(self._settings.facebook_storage_state).parent / "diagnostics"
            / f"radius-{captured_at:%Y%m%dT%H%M%S}-{self.run_id}-{uuid.uuid4().hex[:8]}"
        )
        try:
            directory.mkdir(parents=True, mode=0o700)
            metadata = {
                "captured_at": captured_at.isoformat(),
                "run_id": self.run_id,
                "requested_url": requested_url,
                "final_url": page.url,
                "radius_km": self._settings.facebook_radius_km,
            }
            (directory / "metadata.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            # Preserve the exact text used by the failing check, without another DOM read.
            (directory / "page.txt").write_text(text, encoding="utf-8")
        except Exception:
            logger.exception("Unable to save Facebook radius diagnostics run=%s", self.run_id)
            return
        logger.warning("Facebook radius diagnostics run=%s saved to %s", self.run_id, directory)
        try:
            await page.screenshot(path=str(directory / "page.png"), timeout=5000)
        except Exception:
            logger.exception("Unable to save Facebook radius screenshot run=%s", self.run_id)

    async def _wait_for_search_radius(self, page: Page, url: str) -> None:
        timeout = self._settings.facebook_page_timeout_seconds
        radius = self._settings.facebook_radius_km
        text = ""
        try:
            async with asyncio.timeout(timeout):
                for _ in range(timeout * 2):
                    # Check login redirects and restrictions on every poll, not only after waiting.
                    text = await check_facebook_page(page)
                    if has_radius_confirmation(text, radius):
                        return
                    await page.wait_for_timeout(500)
        except (TimeoutError, PlaywrightTimeoutError):
            pass
        await self._save_radius_diagnostics(page, url, text)
        if not text.strip():
            raise PlaywrightTimeoutError(
                f"Facebook search page did not load within {timeout} seconds"
            )
        raise ValueError(f"Facebook did not confirm the configured {radius} km search radius")

    async def _read_candidate_page(
        self, page: Page, url: str, *, require_radius: bool, browse: bool = False,
        additional: bool = False, visit=None,
    ):
        limit = self._settings.facebook_history_limit
        candidates = {}
        async with FeedCapture(page, limit * 2) as capture:
            try:
                await page.goto(url, wait_until="domcontentloaded")
            except PlaywrightError:
                try:
                    await check_facebook_page(page)
                except PlaywrightError:
                    pass
                raise
            if require_radius:
                await self._wait_for_search_radius(page, url)
            else:
                await page.wait_for_timeout(1500)
                await check_facebook_page(page)
            await capture.embedded()
            unchanged = 0
            previous_progress = None
            priority_ids = []
            scroll_limit = (min(self._settings.facebook_max_scrolls, random.randint(2, 4))
                            if browse else self._settings.facebook_max_scrolls)
            rendered = set()
            before_return = None
            selector = ('a[href*="/marketplace/item/"]:visible' if require_radius else
                        '[role="main"] a[href*="/marketplace/item/"]:visible')
            step = 0
            while True:
                await check_facebook_page(page)
                await capture.drain()
                for item in capture.candidates.values():
                    if is_local_marketplace_label(item["feed_location"]):
                        candidates[item["id"]] = item
                rows = await page.locator(selector).evaluate_all(
                    """elements => elements.map(element => ({
                        href: element.href,
                        label: element.getAttribute('aria-label') || element.innerText || ''
                    }))"""
                )
                batch = {}
                visible_ids = set()
                for row in rows:
                    parsed = urlsplit(row["href"])
                    match = re.fullmatch(r"/marketplace/item/(\d+)/?", parsed.path)
                    if not match or parsed.hostname not in {"www.facebook.com", "facebook.com", "m.facebook.com"}:
                        continue
                    item_id = match[1]
                    visible_ids.add(item_id)
                    if item_id in rendered:
                        continue
                    if item_id not in candidates:
                        if require_radius and "category_feed" not in row["href"]:
                            continue
                        if not is_local_marketplace_label(row["label"]):
                            continue
                        candidates[item_id] = {
                            "id": item_id,
                            "url": f"https://www.facebook.com/marketplace/item/{item_id}/",
                            "feed_label": row["label"],
                        }
                    batch[item_id] = candidates[item_id]
                if before_return is not None:
                    previous_item, previous_ids = before_return
                    before_return = None
                    self._stages["feed_compared"] += 1
                    if previous_ids != visible_ids:
                        self._stages["feed_changed"] += 1
                        logger.info(
                            "Facebook feed changed run=%s item=%s removed=%d added=%d",
                            self.run_id, previous_item, len(previous_ids - visible_ids),
                            len(visible_ids - previous_ids),
                        )
                if batch:
                    if browse and not rendered:
                        count = min(len(batch), self._settings.facebook_seller_browsing_max_cards)
                        priority_ids = random.sample(list(batch), count)
                    items = [batch.pop(key) for key in priority_ids if key in batch]
                    items.extend(batch.values())
                    for item in items[:limit - len(rendered)]:
                        current = dict(item, feed_url=page.url, additional_visit=additional,
                                       visible_ids=visible_ids, feed_selector=selector)
                        if visit:
                            await visit(current)
                        rendered.add(item["id"])
                        if "return_offset" in current:
                            before_return = (item["id"], visible_ids)
                            break
                    if len(rendered) >= limit:
                        break
                    # Returning from a card can replace the tiles at the same scroll offset.
                    if visit:
                        continue
                offset, height = await page.evaluate(_FEED_SCROLL)
                progress = (len(rendered), capture.batches, offset, height)
                unchanged = unchanged + 1 if progress == previous_progress else 0
                previous_progress = progress
                if unchanged >= 2 or step >= scroll_limit:
                    break
                await page.evaluate(_FEED_SCROLL, "next")
                await page.wait_for_timeout(750)
                step += 1
            logger.info("Facebook feed run=%s candidates=%d json=%d", self.run_id,
                        len(candidates), len(capture.candidates))
            return list(candidates.values())[:limit]

    async def _fetch_detail(
        self,
        page: Page,
        candidate: dict[str, Any],
    ) -> RawAdvertisement | None:
        self._stages["open_attempted"] += 1
        stats = self.feed_stats.get(candidate.get("origin"))
        candidate["open_stage"] = "find_link" if "feed_url" in candidate else "navigate"
        opened = False
        try:
            navigation_timeout = min(
                self._settings.facebook_page_timeout_seconds,
                10,
            ) * 1000
            root = None
            if "feed_url" in candidate:
                root = await _open_from_feed(page, candidate, navigation_timeout)
                opened = True
                self._stages["opened"] += 1
                if stats is not None:
                    stats["opened"] += 1
                title = (await root.locator("h1").first.inner_text(timeout=5000)).strip()
                body = await _read_listing_body(page, root, title)
            else:
                await page.goto(candidate["url"], wait_until="commit", timeout=navigation_timeout)
                await page.wait_for_timeout(1200)
                body = await check_facebook_page(page)
                title_locator = page.locator('[role="main"] h1, [role="dialog"] h1').last
                title = (await title_locator.inner_text(timeout=15000)).strip()
                opened = True
                self._stages["opened"] += 1
                if stats is not None:
                    stats["opened"] += 1
            detail = parse_detail_text(body, title)
            # The heading can render before the publication metadata.
            for _ in range(2):
                if detail["published_label"]:
                    break
                await page.wait_for_timeout(1500)
                body = await check_facebook_page(page)
                if root is not None:
                    body = await root.inner_text(timeout=5000)
                detail = parse_detail_text(body, title)
        except PlaywrightError as error:
            # Navigation or heading timeouts can conceal a challenge page.
            try:
                await check_facebook_page(page)
            except PlaywrightError:
                pass
            phase = "read" if opened else candidate["open_stage"]
            failure = "read_failed" if opened else "open_failed"
            reason = error.message if isinstance(error, _ListingFailure) else type(error).__name__
            self._stages[failure] += 1
            self._failures[f"{phase}.{reason}"] += 1
            if stats is not None:
                stats[failure] += 1
                stats[f"{phase}.{reason}"] += 1
                if hasattr(error, "blocker"):
                    stats[f"blocker.{error.blocker}"] += 1
                if reason == "link_missing" and any(candidate.get("feed_delta", ())):
                    stats["missing_after_change"] += 1
            self._record_outcome(candidate, failure)
            logger.warning("Facebook item failed run=%s item=%s phase=%s reason=%s source=%s blocker=%s",
                           self.run_id, candidate["id"], phase, reason, candidate.get("origin"),
                           getattr(error, "blocker", None))
            return None

        published_label = detail["published_label"]
        age_minutes = relative_age_minutes(published_label or "")
        collected_at = datetime.now(self._timezone)
        # Unknown publication time is not a rejection: freshness falls back to detection.
        published_at = (collected_at - timedelta(minutes=age_minutes)
                        if age_minutes is not None else None)
        description = detail["description"]
        price_label = marketplace_price_label(body, title)
        text = listing_text(title, description, price_label)
        if not text:
            if stats is not None:
                stats["empty_text"] += 1
            self._record_outcome(candidate, "empty_text", published_label)
            return None
        seller_profile_url = None
        if self._settings.facebook_seller_listings_enabled:
            href = await page.evaluate("""() => {
                const root = document.querySelector('[role="dialog"]') ||
                             document.querySelector('[role="main"]');
                return root?.querySelector('a[href*="/marketplace/profile/"]')?.href || null;
            }""")
            if isinstance(href, str):
                parsed = urlsplit(href)
                match = re.fullmatch(r"/marketplace/profile/(\d+)/?", parsed.path)
                if parsed.hostname in {"www.facebook.com", "facebook.com"} and match:
                    seller_profile_url = f"https://www.facebook.com/marketplace/profile/{match[1]}/"
        advertisement = RawAdvertisement(
            source=self.name,
            external_id=candidate["id"],
            url=candidate["url"],
            title=title,
            text=text,
            author_name=detail["seller_name"],
            published_at=published_at,
            collected_at=collected_at,
            raw_data={
                **await browser_photos(page),
                "seller_profile_url": seller_profile_url,
                "feed_kinds": sorted(candidate["feed_kinds"]),
                "feed_label": candidate["feed_label"],
                "description_chars": len(description or ""),
                "marketplace_price_label": price_label,
                "published_label": published_label,
                "published_at_is_approximate": True,
                "search_location": self._settings.facebook_location_name,
                "search_location_id": self._settings.facebook_location_id,
                "search_radius_km": self._settings.facebook_radius_km,
                "search_days_since_listed": 1,
                "search_sort": "creation_time_descend",
                "collected_via": "playwright",
            },
        )

        self._record_outcome(candidate, "accepted")
        return advertisement

    def _record_outcome(
        self, candidate: dict[str, Any], reason: str, published_label: str | None = None,
    ) -> None:
        self._outcomes[reason] += 1
        if reason != "accepted":
            # Only the bounded date label is needed; never log page bodies or seller details.
            logger.info(
                "Facebook item skipped run=%s item=%s reason=%s published_label=%s",
                self.run_id, candidate["id"], reason,
                json.dumps(published_label[:200] if published_label else None, ensure_ascii=True),
            )


class FacebookSnapshotCollector:
    """Read a browser-exported Facebook Marketplace NDJSON snapshot."""

    name = "facebook_marketplace"

    def __init__(
        self,
        path: Path,
        *,
        location: str = "Pattaya",
        radius_km: int = 10,
        timezone: str = "Asia/Bangkok",
        today: date | None = None,
    ) -> None:
        self._path = path
        self._location = location.casefold()
        self._radius_km = radius_km
        self._timezone = ZoneInfo(timezone)
        self._today = today

    async def fetch(self) -> list[RawAdvertisement]:
        target_date = self._today or datetime.now(self._timezone).date()
        advertisements: list[RawAdvertisement] = []
        for line_number, line in enumerate(self._path.read_text().splitlines(), start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
                advertisement = RawAdvertisement.model_validate(payload)
            except (json.JSONDecodeError, ValueError) as error:
                raise ValueError(
                    f"Invalid Facebook snapshot row at line {line_number}: {error}"
                ) from error
            if self._matches_scope(advertisement, target_date):
                advertisements.append(advertisement)
        return advertisements

    def _matches_scope(self, advertisement: RawAdvertisement, target_date: date) -> bool:
        if advertisement.source != self.name or advertisement.published_at is None:
            return False
        published_date = advertisement.published_at.astimezone(self._timezone).date()
        if published_date != target_date:
            return False
        metadata = advertisement.raw_data or {}
        location = str(metadata.get("search_location", "")).casefold()
        return (
            location == self._location
            and metadata.get("search_radius_km") == self._radius_km
        )
