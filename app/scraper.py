"""Rate-limited headless Playwright scraper for public Google Maps business listings."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import random
import re
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus

from playwright.async_api import Page, async_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
LOGS_DIR = Path(os.getenv("LOGS_DIR", str(BASE_DIR / "logs")))


def _configure_logger() -> logging.Logger:
    """Configure file and console logging for the scraper."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("b2b_lead_extractor.scraper")
    log.setLevel(logging.INFO)
    if not log.handlers:
        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        )
        file_handler = logging.FileHandler(LOGS_DIR / "scraper.log", encoding="utf-8")
        file_handler.setFormatter(formatter)
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        log.addHandler(file_handler)
        log.addHandler(stream_handler)
    log.propagate = False
    return log


logger = _configure_logger()

CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/129.0.0.0 Safari/537.36"
)


async def _emit_progress(
    callback: Callable[[int, int, str], Any] | None,
    current: int,
    total: int,
    message: str,
) -> None:
    if callback is None:
        return
    try:
        result = callback(current, total, message)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        logger.warning("Progress callback error: %s", exc)


async def _polite_delay(min_sec: float = 1.5, max_sec: float = 3.2) -> None:
    await asyncio.sleep(random.uniform(min_sec, max_sec))


async def _dismiss_consent_if_present(page: Page) -> None:
    """Handle Google consent dialogs if shown in certain regions."""
    selectors = [
        'button:has-text("Accept all")',
        'button:has-text("Reject all")',
        'form[action*="consent"] button',
    ]
    for selector in selectors:
        try:
            btn = page.locator(selector).first
            if await btn.count() > 0 and await btn.is_visible():
                await btn.click(timeout=3000)
                await _polite_delay(1.0, 1.8)
                logger.info("Dismissed Google consent dialog via selector: %s", selector)
                return
        except Exception:
            continue


def _parse_rating(raw: str | None) -> float | None:
    if not raw:
        return None
    match = re.search(r"(\d(?:[.,]\d)?)", raw.replace(",", "."))
    if not match:
        return None
    try:
        val = float(match.group(1))
        return val if 0.0 <= val <= 5.0 else None
    except ValueError:
        return None


def _parse_reviews_count(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.replace(",", "").replace("\u00a0", " ")
    match = re.search(r"(\d+)", cleaned)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


async def _first_text(page: Page, selectors: list[str], timeout_ms: int = 2000) -> str | None:
    for selector in selectors:
        try:
            loc = page.locator(selector).first
            if await loc.count() > 0:
                text = (await loc.inner_text(timeout=timeout_ms)).strip()
                if text:
                    return text
        except Exception:
            continue
    return None


async def _first_attr(
    page: Page, selectors: list[str], attr: str, timeout_ms: int = 2000
) -> str | None:
    for selector in selectors:
        try:
            loc = page.locator(selector).first
            if await loc.count() > 0:
                val = await loc.get_attribute(attr, timeout=timeout_ms)
                if val and val.strip():
                    return val.strip()
        except Exception:
            continue
    return None


async def _collect_place_urls(page: Page, limit: int) -> list[str]:
    """Scroll the Google Maps results feed and collect unique place URLs."""
    urls: list[str] = []
    seen: set[str] = set()

    if "/maps/place/" in page.url:
        return [page.url]

    try:
        await page.wait_for_selector('div[role="feed"]', timeout=15000)
    except Exception:
        logger.warning("Results feed container not found on page: %s", page.url)
        return urls

    feed = page.locator('div[role="feed"]').first
    stalled_rounds = 0
    max_scroll_rounds = max(15, limit * 2)

    for round_idx in range(max_scroll_rounds):
        anchors = page.locator('div[role="feed"] a[href*="/maps/place/"]')
        count = await anchors.count()
        added_this_round = 0

        for idx in range(count):
            if len(urls) >= limit:
                break
            try:
                href = await anchors.nth(idx).get_attribute("href")
                if not href:
                    continue
                clean_href = href.split("&entry=")[0]
                if clean_href not in seen:
                    seen.add(clean_href)
                    urls.append(href)
                    added_this_round += 1
            except Exception:
                continue

        if len(urls) >= limit:
            break

        # Detect Google Maps explicit end-of-list marker.
        try:
            end_marker = page.locator(
                'div[role="feed"] :text-matches("You\'ve reached the end of the list", "i")'
            )
            if await end_marker.count() > 0 and await end_marker.first.is_visible():
                logger.info("Reached end of Google Maps results list at %d URLs.", len(urls))
                break
        except Exception:
            pass

        if added_this_round == 0:
            stalled_rounds += 1
            if stalled_rounds >= 4:
                logger.info(
                    "Feed scrolling stalled after %d rounds with %d URLs collected.",
                    round_idx + 1,
                    len(urls),
                )
                break
        else:
            stalled_rounds = 0

        try:
            await feed.evaluate("(el) => { el.scrollBy({ top: el.scrollHeight, behavior: 'smooth' }); }")
        except Exception:
            break

        await _polite_delay(1.5, 3.2)

    return urls[:limit]


async def _extract_place_details(page: Page, place_url: str, city: str) -> dict[str, Any] | None:
    """Open a single Google Maps place URL and extract structured business fields."""
    await page.goto(place_url, wait_until="domcontentloaded", timeout=25000)
    await _polite_delay(1.5, 3.2)

    try:
        await page.wait_for_selector("h1", timeout=10000)
    except Exception:
        logger.warning("Timed out waiting for business title on %s", place_url)
        return None

    business_name = await _first_text(page, ["h1.DUwDvf", 'div[role="main"] h1', "h1"])
    if not business_name:
        return None

    category = await _first_text(
        page,
        ['button[jsaction*="category"]', "button.DkEaL"],
    )

    address = await _first_text(
        page,
        ['button[data-item-id="address"] div.Io6YTe', 'button[data-item-id="address"]'],
    )
    if not address:
        addr_label = await _first_attr(page, ['button[data-item-id="address"]'], "aria-label")
        if addr_label:
            address = re.sub(r"^Address:\s*", "", addr_label, flags=re.IGNORECASE).strip()

    phone = await _first_text(
        page,
        ['button[data-item-id^="phone:tel:"] div.Io6YTe', 'button[data-item-id^="phone:"]'],
    )
    if not phone:
        phone_label = await _first_attr(page, ['button[data-item-id^="phone:"]'], "aria-label")
        if phone_label:
            phone = re.sub(r"^Phone:\s*", "", phone_label, flags=re.IGNORECASE).strip()

    website = await _first_attr(
        page,
        [
            'a[data-item-id="authority"]',
            'a[aria-label^="Website:"]',
        ],
        "href",
    )

    rating_raw = await _first_text(
        page,
        ['div.F7nice span[aria-hidden="true"]', 'span.ceNzKf[aria-label]'],
    )
    if not rating_raw:
        rating_raw = await _first_attr(
            page,
            ['span.ceNzKf[aria-label]', 'div.F7nice span[aria-label*="star"]'],
            "aria-label",
        )
    rating = _parse_rating(rating_raw)

    reviews_raw = await _first_attr(
        page,
        ['div.F7nice span[aria-label*="review"]', 'button[jsaction*="review"]'],
        "aria-label",
    )
    if not reviews_raw:
        reviews_raw = await _first_text(page, ['div.F7nice span:nth-child(2)'])
    reviews_count = _parse_reviews_count(reviews_raw)

    return {
        "business_name": business_name,
        "category": category,
        "city": city.strip(),
        "address": address,
        "phone": phone or "",
        "website": website,
        "rating": rating,
        "reviews_count": reviews_count,
        "gmb_link": page.url or place_url,
        "source": "Google Maps",
    }


async def _scrape_google_maps_async(
    keyword: str,
    city: str,
    limit: int = 20,
    progress_callback: Callable[[int, int, str], Any] | None = None,
) -> list[dict[str, Any]]:
    """Internal async Playwright routine scraping Google Maps for '{keyword} in {city}'."""
    query = f"{keyword.strip()} in {city.strip()}"
    search_url = f"https://www.google.com/maps/search/{quote_plus(query)}?hl=en"
    target_limit = max(1, min(100, int(limit)))

    logger.info("Starting Google Maps scrape | query=%r | limit=%d", query, target_limit)
    await _emit_progress(progress_callback, 0, target_limit, f"Launching browser for '{query}'")

    results: list[dict[str, Any]] = []

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            context = await browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent=DEFAULT_USER_AGENT,
                locale="en-US",
            )
            page = await context.new_page()

            try:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                await _polite_delay(1.5, 3.2)
                await _dismiss_consent_if_present(page)

                place_urls = await _collect_place_urls(page, target_limit)
                total_found = len(place_urls)
                logger.info("Collected %d candidate listing URLs for %r", total_found, query)
                await _emit_progress(
                    progress_callback,
                    0,
                    max(total_found, 1),
                    f"Found {total_found} listings, extracting details...",
                )

                for idx, place_url in enumerate(place_urls, start=1):
                    try:
                        record = await _extract_place_details(page, place_url, city)
                        if record:
                            results.append(record)
                            logger.info(
                                "Extracted (%d/%d): %s | phone=%s",
                                idx,
                                total_found,
                                record["business_name"],
                                record["phone"] or "N/A",
                            )
                    except Exception as exc:
                        logger.exception(
                            "Failed extracting listing %d/%d (%s): %s",
                            idx,
                            total_found,
                            place_url,
                            exc,
                        )
                    await _emit_progress(
                        progress_callback,
                        idx,
                        max(total_found, 1),
                        f"Scraped {idx}/{total_found} listings",
                    )
            finally:
                await context.close()
                await browser.close()
    except Exception as exc:
        logger.exception("Google Maps scrape failed for query=%r: %s", query, exc)
        raise

    logger.info("Completed Google Maps scrape | query=%r | extracted=%d", query, len(results))
    return results


def _run_scrape_in_proactor_thread(
    keyword: str,
    city: str,
    limit: int,
    progress_callback: Callable[[int, int, str], Any] | None,
    caller_loop: asyncio.AbstractEventLoop | None,
) -> list[dict[str, Any]]:
    """Run Playwright inside a dedicated Windows ProactorEventLoop thread.

    Uvicorn on Windows (especially with --reload) often uses SelectorEventLoop,
    which raises NotImplementedError when Playwright spawns Chromium subprocesses.
    """
    proactor_cls = getattr(asyncio, "ProactorEventLoop", None)
    loop = proactor_cls() if proactor_cls is not None else asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _thread_safe_callback(current: int, total: int, message: str) -> None:
        if progress_callback is None:
            return
        result = progress_callback(current, total, message)
        if inspect.isawaitable(result):
            if caller_loop is not None and caller_loop.is_running():
                future = asyncio.run_coroutine_threadsafe(result, caller_loop)
                future.result(timeout=10)

    cb = _thread_safe_callback if progress_callback is not None else None
    try:
        return loop.run_until_complete(
            _scrape_google_maps_async(
                keyword=keyword,
                city=city,
                limit=limit,
                progress_callback=cb,
            )
        )
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


async def scrape_google_maps(
    keyword: str,
    city: str,
    limit: int = 20,
    progress_callback: Callable[[int, int, str], Any] | None = None,
) -> list[dict[str, Any]]:
    """Scrape public Google Maps listings for '{keyword} in {city}' up to `limit`."""
    if sys.platform.startswith("win"):
        caller_loop = asyncio.get_running_loop()
        return await asyncio.to_thread(
            _run_scrape_in_proactor_thread,
            keyword,
            city,
            limit,
            progress_callback,
            caller_loop,
        )

    return await _scrape_google_maps_async(
        keyword=keyword,
        city=city,
        limit=limit,
        progress_callback=progress_callback,
    )
