"""SQLite persistence layer for search jobs, deduplicated leads, and freshness tracking."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "leads_platform.db")))


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Yield a configured SQLite connection with row access and safe concurrency."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create database tables and indexes if they do not exist."""
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_jobs (
                job_id TEXT PRIMARY KEY,
                keyword TEXT NOT NULL,
                city TEXT NOT NULL,
                limit_count INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                progress INTEGER NOT NULL DEFAULT 0,
                total_leads INTEGER NOT NULL DEFAULT 0,
                error_message TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                business_name TEXT NOT NULL,
                category TEXT,
                city TEXT,
                address TEXT,
                phone TEXT NOT NULL DEFAULT '',
                website TEXT,
                email TEXT,
                linkedin TEXT,
                instagram TEXT,
                facebook TEXT,
                twitter TEXT,
                rating REAL,
                reviews_count INTEGER,
                gmb_link TEXT,
                source TEXT NOT NULL DEFAULT 'Google Maps',
                last_checked_at TEXT NOT NULL,
                UNIQUE(business_name, phone)
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_city ON leads(city);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_category ON leads(category);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_rating ON leads(rating);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_last_checked ON leads(last_checked_at);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON search_jobs(created_at DESC);")


def create_job(job_id: str, keyword: str, city: str, limit_count: int) -> dict[str, Any]:
    """Insert a new extraction job in 'queued' state and return its record."""
    created_at = utc_now_iso()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO search_jobs (
                job_id, keyword, city, limit_count, status, progress, total_leads, error_message, created_at
            )
            VALUES (?, ?, ?, ?, 'queued', 0, 0, NULL, ?);
            """,
            (job_id, keyword.strip(), city.strip(), int(limit_count), created_at),
        )
    return {
        "job_id": job_id,
        "keyword": keyword.strip(),
        "city": city.strip(),
        "limit_count": int(limit_count),
        "status": "queued",
        "progress": 0,
        "total_leads": 0,
        "error_message": None,
        "created_at": created_at,
    }


def update_job(
    job_id: str,
    *,
    status: str | None = None,
    progress: int | None = None,
    total_leads: int | None = None,
    error_message: str | None = None,
) -> None:
    """Update status, progress, lead count, or error message for an existing job."""
    fields: list[str] = []
    values: list[Any] = []

    if status is not None:
        fields.append("status = ?")
        values.append(status)
    if progress is not None:
        fields.append("progress = ?")
        values.append(max(0, min(100, int(progress))))
    if total_leads is not None:
        fields.append("total_leads = ?")
        values.append(int(total_leads))
    if error_message is not None:
        fields.append("error_message = ?")
        values.append(error_message)

    if not fields:
        return

    values.append(job_id)
    sql = f"UPDATE search_jobs SET {', '.join(fields)} WHERE job_id = ?;"
    with get_connection() as conn:
        conn.execute(sql, values)


def get_job(job_id: str) -> dict[str, Any] | None:
    """Fetch a single search job by ID."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM search_jobs WHERE job_id = ?;",
            (job_id,),
        ).fetchone()
    return dict(row) if row else None


def get_search_history(limit: int = 50) -> list[dict[str, Any]]:
    """Return recent search jobs ordered newest first."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM search_jobs ORDER BY created_at DESC LIMIT ?;",
            (int(limit),),
        ).fetchall()
    return [dict(row) for row in rows]


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def upsert_lead(lead: dict[str, Any]) -> None:
    """Insert a lead or update an existing duplicate matched on (business_name, phone)."""
    business_name = (_clean_str(lead.get("business_name")) or "Unknown Business")
    # Normalize empty phone to '' so SQLite UNIQUE(business_name, phone) deduplicates reliably.
    phone = _clean_str(lead.get("phone")) or ""
    last_checked_at = _clean_str(lead.get("last_checked_at")) or utc_now_iso()

    params = (
        business_name,
        _clean_str(lead.get("category")),
        _clean_str(lead.get("city")),
        _clean_str(lead.get("address")),
        phone,
        _clean_str(lead.get("website")),
        _clean_str(lead.get("email")),
        _clean_str(lead.get("linkedin")),
        _clean_str(lead.get("instagram")),
        _clean_str(lead.get("facebook")),
        _clean_str(lead.get("twitter")),
        float(lead["rating"]) if lead.get("rating") is not None else None,
        int(lead["reviews_count"]) if lead.get("reviews_count") is not None else None,
        _clean_str(lead.get("gmb_link")),
        _clean_str(lead.get("source")) or "Google Maps",
        last_checked_at,
    )

    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO leads (
                business_name, category, city, address, phone, website,
                email, linkedin, instagram, facebook, twitter,
                rating, reviews_count, gmb_link, source, last_checked_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(business_name, phone) DO UPDATE SET
                category = COALESCE(NULLIF(excluded.category, ''), leads.category),
                city = COALESCE(NULLIF(excluded.city, ''), leads.city),
                address = COALESCE(NULLIF(excluded.address, ''), leads.address),
                website = COALESCE(NULLIF(excluded.website, ''), leads.website),
                email = COALESCE(NULLIF(excluded.email, ''), leads.email),
                linkedin = COALESCE(NULLIF(excluded.linkedin, ''), leads.linkedin),
                instagram = COALESCE(NULLIF(excluded.instagram, ''), leads.instagram),
                facebook = COALESCE(NULLIF(excluded.facebook, ''), leads.facebook),
                twitter = COALESCE(NULLIF(excluded.twitter, ''), leads.twitter),
                rating = COALESCE(excluded.rating, leads.rating),
                reviews_count = COALESCE(excluded.reviews_count, leads.reviews_count),
                gmb_link = COALESCE(NULLIF(excluded.gmb_link, ''), leads.gmb_link),
                source = COALESCE(NULLIF(excluded.source, ''), leads.source),
                last_checked_at = excluded.last_checked_at;
            """,
            params,
        )


def upsert_leads(leads: list[dict[str, Any]]) -> int:
    """Batch upsert leads and return count processed."""
    count = 0
    for lead in leads:
        if not lead.get("business_name"):
            continue
        upsert_lead(lead)
        count += 1
    return count


def query_leads(
    *,
    city: str | None = None,
    category: str | None = None,
    min_rating: float | None = None,
    search: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Query stored leads with optional city, category, minimum rating, and text filters."""
    clauses: list[str] = []
    params: list[Any] = []

    if city and city.strip():
        clauses.append("LOWER(COALESCE(city, '')) LIKE LOWER(?)")
        params.append(f"%{city.strip()}%")

    if category and category.strip():
        clauses.append("LOWER(COALESCE(category, '')) LIKE LOWER(?)")
        params.append(f"%{category.strip()}%")

    if min_rating is not None:
        clauses.append("COALESCE(rating, 0) >= ?")
        params.append(float(min_rating))

    if search and search.strip():
        term = f"%{search.strip()}%"
        clauses.append(
            "("
            "LOWER(COALESCE(business_name, '')) LIKE LOWER(?) OR "
            "LOWER(COALESCE(category, '')) LIKE LOWER(?) OR "
            "LOWER(COALESCE(address, '')) LIKE LOWER(?) OR "
            "LOWER(COALESCE(city, '')) LIKE LOWER(?) OR "
            "LOWER(COALESCE(email, '')) LIKE LOWER(?) OR "
            "LOWER(COALESCE(phone, '')) LIKE LOWER(?)"
            ")"
        )
        params.extend([term, term, term, term, term, term])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT * FROM leads
        {where_sql}
        ORDER BY last_checked_at DESC, id DESC
        LIMIT ?;
    """
    params.append(int(limit))

    with get_connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_filter_options() -> dict[str, list[str]]:
    """Return sorted distinct cities and categories currently stored in the database."""
    with get_connection() as conn:
        city_rows = conn.execute(
            "SELECT DISTINCT city FROM leads WHERE city IS NOT NULL AND TRIM(city) != '' ORDER BY city ASC;"
        ).fetchall()
        cat_rows = conn.execute(
            "SELECT DISTINCT category FROM leads WHERE category IS NOT NULL AND TRIM(category) != '' ORDER BY category ASC;"
        ).fetchall()
    return {
        "cities": [row["city"] for row in city_rows],
        "categories": [row["category"] for row in cat_rows],
    }


def get_stale_leads(days: int = 30) -> list[dict[str, Any]]:
    """Return leads whose last_checked_at timestamp is older than the specified days."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM leads
            WHERE last_checked_at < ?
            ORDER BY last_checked_at ASC;
            """,
            (cutoff,),
        ).fetchall()
    return [dict(row) for row in rows]


def update_lead_enrichment(lead_id: int, enrichment: dict[str, Any]) -> None:
    """Update enrichment columns and refresh last_checked_at for a specific lead ID."""
    last_checked_at = utc_now_iso()
    with get_connection() as conn:
        conn.execute(
            """
            UPDATE leads SET
                email = COALESCE(NULLIF(?, ''), email),
                linkedin = COALESCE(NULLIF(?, ''), linkedin),
                instagram = COALESCE(NULLIF(?, ''), instagram),
                facebook = COALESCE(NULLIF(?, ''), facebook),
                twitter = COALESCE(NULLIF(?, ''), twitter),
                last_checked_at = ?
            WHERE id = ?;
            """,
            (
                _clean_str(enrichment.get("email")),
                _clean_str(enrichment.get("linkedin")),
                _clean_str(enrichment.get("instagram")),
                _clean_str(enrichment.get("facebook")),
                _clean_str(enrichment.get("twitter")),
                last_checked_at,
                int(lead_id),
            ),
        )
