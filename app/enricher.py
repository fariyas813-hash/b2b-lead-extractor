"""Async website crawler for extracting public emails and social media handles."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("b2b_lead_extractor.enricher")

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")

INVALID_EMAIL_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".bmp",
    ".tiff",
    ".css",
    ".js",
    ".mjs",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".otf",
    ".pdf",
    ".mp4",
    ".mp3",
    ".zip",
    ".avif",
)

IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "email.com",
    "yoursite.com",
    "yourdomain.com",
    "sentry.io",
    "sentry.wixpress.com",
    "wixpress.com",
    "w3.org",
    "schema.org",
}

SOCIAL_DOMAINS: dict[str, tuple[str, ...]] = {
    "linkedin": ("linkedin.com",),
    "instagram": ("instagram.com",),
    "facebook": ("facebook.com", "fb.com"),
    "twitter": ("twitter.com", "x.com"),
}

IGNORED_SOCIAL_SUBSTRINGS = (
    "sharer.php",
    "/share",
    "sharearticle",
    "/intent/",
    "/plugins/",
    "facebook.com/tr",
    "/hashtag/",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _normalize_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if not parsed.netloc or "." not in parsed.netloc:
        return None
    return cleaned


def _is_valid_email(email: str) -> bool:
    lower = email.strip().lower()
    if not lower or "@" not in lower or len(lower) > 120:
        return False
    if any(lower.endswith(ext) for ext in INVALID_EMAIL_EXTENSIONS):
        return False
    _, domain = lower.rsplit("@", 1)
    if domain in IGNORED_EMAIL_DOMAINS:
        return False
    if any(domain.endswith(ext) for ext in INVALID_EMAIL_EXTENSIONS):
        return False
    if ".." in lower or lower.startswith("."):
        return False
    return True


def _clean_social_url(href: str) -> str:
    parsed = urlparse(href)
    # Strip tracking query parameters while keeping meaningful profile paths.
    return urlunparse((parsed.scheme or "https", parsed.netloc.lower(), parsed.path.rstrip("/"), "", "", ""))


def _extract_from_html(html: str, base_url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    emails: list[str] = []
    seen_emails: set[str] = set()
    socials: dict[str, str | None] = {
        "linkedin": None,
        "instagram": None,
        "facebook": None,
        "twitter": None,
    }
    contact_candidate: str | None = None

    base_host = urlparse(base_url).netloc.lower().lstrip("www.")

    def add_email(candidate: str) -> None:
        clean = candidate.strip().strip(".,;:!?\"'<>()[]{}")
        lower = clean.lower()
        if _is_valid_email(lower) and lower not in seen_emails:
            seen_emails.add(lower)
            emails.append(clean)

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        lower_href = href.lower()

        if lower_href.startswith("mailto:"):
            raw_addr = href[7:].split("?")[0].strip()
            add_email(raw_addr)
            continue

        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        host = parsed.netloc.lower()
        abs_lower = abs_url.lower()

        # Check social profiles
        if not any(ignored in abs_lower for ignored in IGNORED_SOCIAL_SUBSTRINGS):
            for key, domains in SOCIAL_DOMAINS.items():
                if socials[key] is None and any(host == d or host.endswith(f".{d}") for d in domains):
                    if parsed.path and parsed.path != "/":
                        socials[key] = _clean_social_url(abs_url)

        # Look for up to 1 internal /contact or /contact-us link on same domain
        if contact_candidate is None:
            link_host = host.lstrip("www.")
            if link_host == base_host:
                path_lower = parsed.path.lower()
                text_lower = anchor.get_text(" ", strip=True).lower()
                if (
                    "/contact-us" in path_lower
                    or "/contact" in path_lower
                    or "contact us" in text_lower
                    or text_lower == "contact"
                ):
                    if abs_url.rstrip("/") != base_url.rstrip("/"):
                        contact_candidate = abs_url

    # Regex scan over visible text and HTML attributes
    text_content = soup.get_text(" ", strip=True)
    for match in EMAIL_REGEX.findall(text_content):
        add_email(match)
    for match in EMAIL_REGEX.findall(html):
        add_email(match)

    return {
        "emails": emails,
        "socials": socials,
        "contact_candidate": contact_candidate,
    }


async def _fetch_html(client: httpx.AsyncClient, url: str) -> tuple[str, str] | None:
    try:
        resp = await client.get(url, headers=HEADERS, follow_redirects=True)
        content_type = resp.headers.get("content-type", "").lower()
        if resp.status_code >= 400:
            return None
        if content_type and "html" not in content_type and "text/plain" not in content_type:
            return None
        return resp.text, str(resp.url)
    except Exception as exc:
        logger.debug("HTTP fetch failed for %s: %s", url, exc)
        return None


async def enrich_website(
    url: str | None,
    semaphore: asyncio.Semaphore | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str | None]:
    """Crawl a business website (and up to 1 contact page) for public emails and social links."""
    empty_result: dict[str, str | None] = {
        "email": None,
        "linkedin": None,
        "instagram": None,
        "facebook": None,
        "twitter": None,
    }
    normalized = _normalize_url(url)
    if not normalized:
        return empty_result

    sem = semaphore or asyncio.Semaphore(3)

    async def _run(http_client: httpx.AsyncClient) -> dict[str, str | None]:
        async with sem:
            fetched = await _fetch_html(http_client, normalized)
            if not fetched:
                return empty_result

            html, final_url = fetched
            parsed_home = _extract_from_html(html, final_url)
            emails: list[str] = list(parsed_home["emails"])
            socials: dict[str, str | None] = dict(parsed_home["socials"])

            # If no email on homepage, check up to 1 internal contact page on same domain
            if not emails:
                contact_url = parsed_home["contact_candidate"] or urljoin(final_url, "/contact")
                contact_fetched = await _fetch_html(http_client, contact_url)
                if contact_fetched:
                    c_html, c_final_url = contact_fetched
                    parsed_contact = _extract_from_html(c_html, c_final_url)
                    for em in parsed_contact["emails"]:
                        if em.lower() not in {e.lower() for e in emails}:
                            emails.append(em)
                    for key, val in parsed_contact["socials"].items():
                        if not socials.get(key) and val:
                            socials[key] = val

            return {
                "email": ", ".join(emails[:3]) if emails else None,
                "linkedin": socials.get("linkedin"),
                "instagram": socials.get("instagram"),
                "facebook": socials.get("facebook"),
                "twitter": socials.get("twitter"),
            }

    if client is not None:
        return await _run(client)

    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as own_client:
        return await _run(own_client)


async def enrich_leads_batch(
    leads: list[dict[str, Any]],
    max_concurrency: int = 3,
) -> list[dict[str, Any]]:
    """Enrich a list of lead dicts concurrently using a shared semaphore and HTTP client."""
    if not leads:
        return leads

    sem = asyncio.Semaphore(max_concurrency)
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as client:
        async def _enrich_single(lead: dict[str, Any]) -> dict[str, Any]:
            website = lead.get("website")
            if not website:
                return lead
            try:
                enrichment = await enrich_website(website, semaphore=sem, client=client)
                for key in ("email", "linkedin", "instagram", "facebook", "twitter"):
                    if enrichment.get(key):
                        lead[key] = enrichment[key]
            except Exception as exc:
                logger.warning("Enrichment failed for %s: %s", website, exc)
            return lead

        await asyncio.gather(*(_enrich_single(lead) for lead in leads))

    return leads
