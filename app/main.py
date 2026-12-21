"""FastAPI backend for B2B Local Business Lead Generation, Export, and S3 Sync."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid

if sys.platform.startswith("win"):
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import boto3
import pandas as pd
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from app.database import (
    create_job,
    get_filter_options,
    get_job,
    get_search_history,
    init_db,
    query_leads,
    update_job,
    upsert_leads,
)
from app.enricher import enrich_leads_batch
from app.scraper import scrape_google_maps

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
EXPORTS_DIR = Path(os.getenv("EXPORTS_DIR", str(BASE_DIR / "exports")))
LOGS_DIR = Path(os.getenv("LOGS_DIR", str(BASE_DIR / "logs")))

logger = logging.getLogger("b2b_lead_extractor.api")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

EXPORT_COLUMNS = [
    "business_name",
    "category",
    "city",
    "address",
    "phone",
    "website",
    "email",
    "linkedin",
    "instagram",
    "facebook",
    "twitter",
    "rating",
    "reviews_count",
    "gmb_link",
    "source",
    "last_checked_at",
]

EXPORT_HEADERS = {
    "business_name": "Business Name",
    "category": "Category",
    "city": "City",
    "address": "Address",
    "phone": "Phone",
    "website": "Website",
    "email": "Email",
    "linkedin": "LinkedIn",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "twitter": "Twitter / X",
    "rating": "Rating",
    "reviews_count": "Reviews Count",
    "gmb_link": "Google Maps Link",
    "source": "Source",
    "last_checked_at": "Last Checked At (UTC)",
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    logger.info("Database and runtime directories initialized.")
    yield


app = FastAPI(
    title="B2B Local Business Lead Extractor",
    description="100% open-source Google-sourced B2B lead extraction & website enrichment platform.",
    version="1.0.0",
    lifespan=lifespan,
)


class ExtractRequest(BaseModel):
    keyword: str = Field(..., min_length=1, max_length=120, description="Business type or keyword")
    city: str = Field(..., min_length=1, max_length=120, description="Target city or locality")
    limit: int = Field(default=20, ge=1, le=100, description="Maximum leads to extract (1-100)")


async def _run_extraction_pipeline(job_id: str, keyword: str, city: str, limit: int) -> None:
    """Background task executing scraping, website enrichment, and DB upsert."""
    try:
        update_job(job_id, status="running", progress=5)

        def on_scrape_progress(current: int, total: int, _message: str) -> None:
            ratio = current / max(total, 1)
            pct = 10 + int(ratio * 55)  # 10% -> 65%
            update_job(job_id, progress=pct, total_leads=current)

        leads = await scrape_google_maps(
            keyword=keyword,
            city=city,
            limit=limit,
            progress_callback=on_scrape_progress,
        )

        update_job(job_id, progress=70, total_leads=len(leads))

        if leads:
            leads = await enrich_leads_batch(leads, max_concurrency=3)
        update_job(job_id, progress=90, total_leads=len(leads))

        saved_count = upsert_leads(leads)
        update_job(
            job_id,
            status="completed",
            progress=100,
            total_leads=saved_count,
        )
        logger.info("Job %s completed with %d leads.", job_id, saved_count)
    except Exception as exc:
        logger.exception("Job %s failed: %s", job_id, exc)
        update_job(
            job_id,
            status="failed",
            error_message=str(exc),
        )


def _upload_to_s3_if_configured(file_path: Path) -> str | None:
    """Upload exported file to AWS S3 using EC2 IAM role credentials when AWS_S3_BUCKET is set."""
    bucket = os.getenv("AWS_S3_BUCKET", "").strip()
    if not bucket:
        return None

    prefix = os.getenv("AWS_S3_PREFIX", "exports").strip("/")
    s3_key = f"{prefix}/{file_path.name}" if prefix else file_path.name

    try:
        s3_client = boto3.client("s3")
        s3_client.upload_file(str(file_path), bucket, s3_key)
        s3_uri = f"s3://{bucket}/{s3_key}"
        logger.info("Uploaded export to %s", s3_uri)
        return s3_uri
    except (BotoCoreError, ClientError, Exception) as exc:
        logger.error("Failed S3 upload for %s to bucket %s: %s", file_path.name, bucket, exc)
        return None


def _write_excel_with_formatting(df: pd.DataFrame, output_path: Path) -> None:
    """Export DataFrame to Excel with styled headers, frozen header row, and auto-fit widths."""
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="B2B Leads")
        worksheet = writer.sheets["B2B Leads"]

        header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True, size=11)
        header_align = Alignment(horizontal="left", vertical="center")

        for col_idx in range(1, len(df.columns) + 1):
            cell = worksheet.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align

        worksheet.freeze_panes = "A2"
        worksheet.row_dimensions[1].height = 24

        for col_idx, col_name in enumerate(df.columns, start=1):
            max_len = len(str(col_name))
            for val in df[col_name].astype(str):
                if val and val != "nan":
                   max_len = max(max_len, len(str(val)))
            adjusted_width = min(max(max_len + 4, 14), 52)
            worksheet.column_dimensions[get_column_letter(col_idx)].width = adjusted_width


@app.get("/", include_in_schema=False)
async def serve_dashboard() -> FileResponse:
    """Serve the single-page B2B lead generation dashboard."""
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Dashboard UI not found")
    return FileResponse(index_path)


@app.get("/api/health")
async def health_check() -> dict[str, str]:
    """Health check endpoint for Docker, Nginx, and load balancers."""
    return {"status": "ok"}


@app.post("/api/extract")
async def start_extraction(
    payload: ExtractRequest,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Queue a new Google Maps extraction + website enrichment background job."""
    keyword = payload.keyword.strip()
    city = payload.city.strip()
    if not keyword or not city:
        raise HTTPException(status_code=400, detail="Both keyword and city are required.")

    job_id = uuid.uuid4().hex[:12]
    job = create_job(job_id=job_id, keyword=keyword, city=city, limit_count=payload.limit)
    background_tasks.add_task(_run_extraction_pipeline, job_id, keyword, city, payload.limit)
    return job


@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str) -> dict[str, Any]:
    """Return live job progress, status, and total leads found."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Extraction job not found.")
    return job


@app.get("/api/history")
async def list_search_history(limit: int = Query(default=30, ge=1, le=200)) -> dict[str, Any]:
    """Return recent search jobs ordered by created_at DESC."""
    history = get_search_history(limit=limit)
    return {"history": history}


@app.get("/api/leads")
async def list_leads(
    city: str | None = Query(default=None),
    category: str | None = Query(default=None),
    min_rating: float | None = Query(default=None, ge=0.0, le=5.0),
    search: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
) -> dict[str, Any]:
    """Return filtered leads along with distinct city/category filter options."""
    leads = query_leads(
        city=city,
        category=category,
        min_rating=min_rating,
        search=search,
        limit=limit,
    )
    filters = get_filter_options()
    return {
        "leads": leads,
        "total": len(leads),
        "filters": filters,
    }


@app.get("/api/export")
async def export_leads(
    format: Literal["csv", "xlsx"] = Query(default="csv"),
    city: str | None = Query(default=None),
    category: str | None = Query(default=None),
    min_rating: float | None = Query(default=None, ge=0.0, le=5.0),
    search: str | None = Query(default=None),
) -> FileResponse:
    """Export filtered leads to CSV or styled Excel (.xlsx) and optionally upload to S3."""
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    leads = query_leads(
        city=city,
        category=category,
        min_rating=min_rating,
        search=search,
        limit=5000,
    )

    if leads:
        df = pd.DataFrame(leads)
        for col in EXPORT_COLUMNS:
            if col not in df.columns:
                df[col] = ""
        df = df[EXPORT_COLUMNS]
    else:
        df = pd.DataFrame(columns=EXPORT_COLUMNS)

    df = df.rename(columns=EXPORT_HEADERS)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"b2b_leads_{timestamp}.{format}"
    output_path = EXPORTS_DIR / filename

    if format == "xlsx":
        _write_excel_with_formatting(df, output_path)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        df.to_csv(output_path, index=False, encoding="utf-8-sig")
        media_type = "text/csv; charset=utf-8"

    s3_uri = _upload_to_s3_if_configured(output_path)
    headers = {}
    if s3_uri:
        headers["X-S3-Location"] = s3_uri

    return FileResponse(
        path=output_path,
        media_type=media_type,
        filename=filename,
        headers=headers,
    )


if __name__ == "__main__":
    import uvicorn

    if sys.platform.startswith("win"):
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000)
