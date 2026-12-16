"""Weekly maintenance script to re-verify stale leads (>30 days) via website enrichment."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

import httpx

# Allow running directly as `python app/refresh_stale.py` or `python -m app.refresh_stale`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.database import get_stale_leads, init_db, update_lead_enrichment  # noqa: E402
from app.enricher import enrich_website  # noqa: E402

LOGS_DIR = Path(os.getenv("LOGS_DIR", str(PROJECT_ROOT / "logs")))


def _configure_logger() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("b2b_lead_extractor.cron_refresh")
    log.setLevel(logging.INFO)
    if not log.handlers:
        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        )
        file_handler = logging.FileHandler(LOGS_DIR / "cron_refresh.log", encoding="utf-8")
        file_handler.setFormatter(formatter)
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        log.addHandler(file_handler)
        log.addHandler(stream_handler)
    log.propagate = False
    return log


logger = _configure_logger()


async def refresh_stale_leads(days: int = 30) -> dict[str, int]:
    """Re-verify leads older than `days` using enrich_website() and update last_checked_at."""
    init_db()
    stale_leads = get_stale_leads(days=days)
    total = len(stale_leads)
    logger.info("Found %d stale leads older than %d days.", total, days)

    if not stale_leads:
        return {"total": 0, "refreshed": 0, "errors": 0}

    sem = asyncio.Semaphore(3)
    refreshed = 0
    errors = 0

    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as client:
        async def _process(lead: dict) -> None:
            nonlocal refreshed, errors
            lead_id = lead["id"]
            website = lead.get("website")
            try:
                if website:
                    enrichment = await enrich_website(website, semaphore=sem, client=client)
                else:
                    enrichment = {}
                update_lead_enrichment(lead_id, enrichment)
                refreshed += 1
                logger.info(
                    "Refreshed lead #%d (%s) | website=%s | email=%s",
                    lead_id,
                    lead.get("business_name"),
                    website or "N/A",
                    enrichment.get("email") or lead.get("email") or "N/A",
                )
            except Exception as exc:
                errors += 1
                logger.exception("Error refreshing lead #%d (%s): %s", lead_id, website, exc)

        await asyncio.gather(*(_process(lead) for lead in stale_leads))

    logger.info(
        "Stale lead refresh complete | total=%d | refreshed=%d | errors=%d",
        total,
        refreshed,
        errors,
    )
    return {"total": total, "refreshed": refreshed, "errors": errors}


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh stale B2B leads older than N days.")
    parser.add_argument("--days", type=int, default=30, help="Stale threshold in days (default: 30)")
    args = parser.parse_args()
    asyncio.run(refresh_stale_leads(days=args.days))


if __name__ == "__main__":
    main()
