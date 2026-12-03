import json
import logging
import os
import sqlite3
import threading
import uuid
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("steam_etl.main")

from . import analytics_queries, api_key_store, chatbot, data_loader, db, etl_runner, llm_etl_generator, pipeline_stats, quota_guard, sql_console  # noqa: E402  (needs load_dotenv() first)
from .format_detector import detect_format  # noqa: E402
from .models import ApiKeyRequest, ChatRequest, ChatResponse, ETLJobStatus, SqlQueryRequest, UploadResponse  # noqa: E402

APP_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = APP_ROOT.parent
LANDING_DIR = APP_ROOT / "landing"
GENERATED_ETL_DIR = APP_ROOT / "generated_etl"
# In Docker the built frontend is copied to /app/frontend_dist (see Dockerfile); locally
# (no env var set) it defaults to the sibling frontend/dist produced by `npm run build`.
FRONTEND_DIST = Path(os.getenv("FRONTEND_DIST_PATH", str(REPO_ROOT / "frontend" / "dist")))
LANDING_DIR.mkdir(parents=True, exist_ok=True)
GENERATED_ETL_DIR.mkdir(parents=True, exist_ok=True)

db.init_db()

JOBS_FILE = APP_ROOT / "data" / "jobs.json"
_jobs_lock = threading.Lock()


def _persist_jobs() -> None:
    """Job state otherwise lives only in this process's memory, so it's lost on
    every container restart and can look "erased" if you navigate away and the
    server happened to restart (e.g. during active development) before you check
    back. Persisting to disk means a page revisit always gets the real last state."""
    try:
        JOBS_FILE.parent.mkdir(parents=True, exist_ok=True)
        JOBS_FILE.write_text(
            json.dumps({jid: job.model_dump() for jid, job in _jobs.items()}),
            encoding="utf-8",
        )
    except OSError:
        logger.warning("Failed to persist job state", exc_info=True)


def _load_jobs() -> None:
    if not JOBS_FILE.exists():
        return
    try:
        raw = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        for jid, data in raw.items():
            _jobs[jid] = ETLJobStatus(**data)
        logger.info("Loaded %d persisted job(s) from disk", len(raw))
    except (json.JSONDecodeError, OSError, ValueError):
        logger.warning("Failed to load persisted job state", exc_info=True)


def _set_job(job_id: str, job: ETLJobStatus) -> None:
    with _jobs_lock:
        _jobs[job_id] = job
        _persist_jobs()


app = FastAPI(title="Steam Scraper")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

api = APIRouter(prefix="/api")

# In-memory registries (jobs are also persisted to disk, see _persist_jobs/_load_jobs
# above). Fine for a single-process demo/research app; would move to the database or a
# task queue for anything long-lived or multi-worker.
_files: dict[str, dict] = {}
_jobs: dict[str, ETLJobStatus] = {}
_load_jobs()

# Jobs whose background thread is still running in THIS process. Deliberately not
# derived from _jobs' "running" status: a job persisted as running before a restart
# has no thread anymore and must not block anything. While one is active, clearing
# the warehouse or starting another job is refused - the job's subprocess commits
# only when it finishes, so a clear issued mid-run was undone moments later (the
# "data still there after clearing" symptom), and two overlapping jobs could both
# write the same data.
_active_jobs: set[str] = set()
_active_jobs_lock = threading.Lock()


def _busy_error(action: str) -> HTTPException:
    return HTTPException(
        409,
        f"An ETL job is still running - wait for it to finish before {action}.",
    )


@api.post("/upload", response_model=UploadResponse)
async def upload(file: UploadFile):
    content = await file.read()
    fmt = detect_format(file.filename, content)
    file_id = str(uuid.uuid4())
    dest = LANDING_DIR / f"{file_id}_{file.filename}"
    dest.write_bytes(content)
    _files[file_id] = {"path": dest, "format": fmt, "filename": file.filename}
    logger.info("Uploaded %s (%d bytes) -> file_id=%s, detected format=%s", file.filename, len(content), file_id, fmt)
    return UploadResponse(file_id=file_id, filename=file.filename, detected_format=fmt)


MAX_CELL_CHARS = 100
TARGET_SAMPLE_CHARS = 6000
MIN_SAMPLE_ROWS = 3
MAX_SAMPLE_ROWS = 30


def _truncate_cell(value: object) -> object:
    if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
        return value[:MAX_CELL_CHARS] + "…"
    if isinstance(value, (list, dict)):
        text = str(value)
        if len(text) > MAX_CELL_CHARS:
            return text[:MAX_CELL_CHARS] + "…"
    return value


def _build_sample(df: pd.DataFrame) -> str:
    """Row count adapts to the table's actual width so the sample stays within a
    roughly constant character budget (TARGET_SAMPLE_CHARS) regardless of column
    count: a narrow table (few columns) gets more example rows, a wide one gets
    fewer, since a fixed row count would otherwise make wide tables' samples grow
    linearly with column count for no benefit to the LLM. Every cell is still
    individually capped at MAX_CELL_CHARS first (free-text fields, URL arrays)."""
    capped = df.head(MAX_SAMPLE_ROWS).copy()
    for col in capped.columns:
        capped[col] = capped[col].apply(_truncate_cell)

    total_available = len(capped)
    if total_available == 0:
        return capped.to_csv(index=False)

    rows = min(MIN_SAMPLE_ROWS, total_available)
    best = capped.head(rows).to_csv(index=False)
    while rows < total_available:
        rows += 1
        candidate = capped.head(rows).to_csv(index=False)
        if len(candidate) > TARGET_SAMPLE_CHARS:
            break
        best = candidate
    return best


def _run_etl_job(job_id: str, file_id: str, meta: dict) -> None:
    def report_progress(logs: list) -> None:
        current = _jobs[job_id]
        _set_job(job_id, current.model_copy(update={"logs": logs}))

    def report_step(msg: str) -> None:
        current = _jobs[job_id]
        _set_job(job_id, current.model_copy(update={"current_step": msg}))

    try:
        report_step("Loading and parsing the uploaded file...")
        df = data_loader.load_dataframe(meta["path"], meta["format"])
        sample = _build_sample(df)

        outcome = etl_runner.run_etl_with_retries(
            file_format=meta["format"],
            df=df,
            ddl=db.get_ddl_text(),
            sample=sample,
            on_progress=report_progress,
            on_step=report_step,
        )
        if outcome["status"] == "success":
            # The generated code now runs (and commits) inside its own subprocess and
            # connection - see etl_runner._child_entry - so its writes are already
            # durable on disk by the time we get here. This connection is only for
            # the cleanup pass below, not the ETL transaction itself.
            conn = db.get_connection()
            try:
                report_step("Normalizing release dates to YYYY-MM-DD...")
                dates = db.normalize_release_dates(conn)
                if dates["normalized"]:
                    logger.info("Job %s: normalized %d release date(s) to ISO", job_id, dates["normalized"])
                    if outcome.get("result"):
                        outcome["result"]["normalized_release_dates"] = dates["normalized"]

                report_step("Removing games with any missing field...")
                removed = db.remove_incomplete_games(conn)
                if removed.get("skipped_all_incomplete"):
                    logger.warning(
                        "Job %s: completeness cleanup skipped (would have removed every row)",
                        job_id,
                    )
                    if outcome.get("result"):
                        outcome["result"]["incomplete_cleanup_skipped"] = True
                elif any(removed.values()):
                    logger.info("Removed incomplete games after job %s: %s", job_id, removed)
                    if outcome.get("result"):
                        outcome["result"]["removed_incomplete"] = removed["dim_game"]
            finally:
                conn.close()

        if outcome.get("code"):
            artifact_path = GENERATED_ETL_DIR / f"{meta['format']}_{job_id}.py"
            artifact_path.write_text(outcome["code"], encoding="utf-8")

        _set_job(job_id, ETLJobStatus(
            job_id=job_id,
            file_id=file_id,
            status=outcome["status"],
            generated_code=outcome.get("code"),
            logs=outcome.get("logs", []),
            result=outcome.get("result"),
            error=outcome.get("error"),
            mapping=outcome.get("mapping"),
        ))
    except Exception as exc:  # keeps a crash in the background thread from vanishing silently
        logger.exception("ETL job %s crashed", job_id)
        _set_job(job_id, ETLJobStatus(
            job_id=job_id,
            file_id=file_id,
            status="failed",
            error=f"{exc.__class__.__name__}: {exc}",
        ))
    finally:
        with _active_jobs_lock:
            _active_jobs.discard(job_id)


@api.post("/etl/run/{file_id}", response_model=ETLJobStatus)
def run_etl(file_id: str):
    meta = _files.get(file_id)
    if meta is None:
        raise HTTPException(404, "Unknown file_id")

    job_id = str(uuid.uuid4())
    with _active_jobs_lock:
        if _active_jobs:
            raise _busy_error("starting another one")
        _active_jobs.add(job_id)
    initial_status = ETLJobStatus(job_id=job_id, file_id=file_id, status="running", logs=[])
    _set_job(job_id, initial_status)

    logger.info("Starting ETL job %s for file_id=%s (format=%s)", job_id, file_id, meta["format"])
    threading.Thread(target=_run_etl_job, args=(job_id, file_id, meta), daemon=True).start()

    return initial_status


@api.get("/etl/status/{job_id}", response_model=ETLJobStatus)
def etl_status(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown job_id")
    return job


@api.get("/etl/format-comparison")
def etl_format_comparison():
    """Per-source-format stats on how the LLM's ETL generation has actually gone
    across every run archived in generated_etl/ - the comparison the project is
    nominally about (see pipeline_stats.format_comparison)."""
    return pipeline_stats.format_comparison(GENERATED_ETL_DIR, _jobs)


@api.get("/games")
def list_games(
    q: str | None = None,
    sort: str = "snapshot_date",
    dir: str = "desc",
    limit: int = 50,
    offset: int = 0,
):
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)
    conn = db.get_connection()
    try:
        rows, total = analytics_queries.list_games(
            conn, search=q, sort_key=sort, sort_dir=dir, limit=limit, offset=offset
        )
        return {"rows": rows, "total": total}
    finally:
        conn.close()


@api.get("/games/{app_id}/history")
def game_price_history(app_id: str):
    conn = db.get_connection()
    try:
        return analytics_queries.price_history_for_game(conn, app_id)
    finally:
        conn.close()


@api.get("/analytics/price-by-year")
def analytics_price_by_year():
    conn = db.get_connection()
    try:
        return analytics_queries.price_by_release_year(conn)
    finally:
        conn.close()


@api.get("/analytics/summary")
def analytics_summary():
    conn = db.get_connection()
    try:
        return analytics_queries.summary_stats(conn)
    finally:
        conn.close()


@api.get("/analytics/dss")
def analytics_dss():
    """Rule-based decision-support signals (not just descriptive analytics): games
    worth discounting given their reception, and games whose price may need
    correcting given theirs. See analytics_queries.discount_opportunities /
    reprice_flags for the actual thresholds."""
    conn = db.get_connection()
    try:
        return {
            "discount_candidates": analytics_queries.discount_opportunities(conn),
            "reprice_candidates": analytics_queries.reprice_flags(conn),
        }
    finally:
        conn.close()


@api.get("/schema")
def get_schema():
    conn = db.get_connection()
    try:
        return db.get_schema_info(conn)
    finally:
        conn.close()


@api.post("/sql/query")
def run_sql_query(payload: SqlQueryRequest):
    conn = db.get_readonly_connection()
    try:
        return sql_console.run_readonly_query(conn, payload.sql)
    except sql_console.QueryError as exc:
        raise HTTPException(400, str(exc))
    except sqlite3.Error as exc:
        raise HTTPException(400, f"{exc.__class__.__name__}: {exc}")
    finally:
        conn.close()


@api.delete("/warehouse")
def clear_warehouse():
    # Held for the whole clear so a job can't start between the check and the DELETEs.
    with _active_jobs_lock:
        if _active_jobs:
            raise _busy_error("clearing the database")
        logger.info("Clearing warehouse data (dim_game, dim_genre, bridge_game_genre, fact_game)")
        db.clear_data()
    return {"status": "cleared"}


@api.get("/gemini-usage")
def gemini_usage():
    return quota_guard.get_usage()


@api.get("/chat/status")
def chat_status():
    return chatbot.status()


@api.post("/chat", response_model=ChatResponse)
def chat(payload: ChatRequest):
    """One chat turn with Steam Assistant (see app/chatbot). Stateless: the client
    sends the visible conversation each time and gets back the reply plus every tool
    the assistant ran to produce it."""
    try:
        return chatbot.chat([m.model_dump() for m in payload.messages])
    except chatbot.ChatInputError as exc:
        raise HTTPException(400, str(exc))
    except llm_etl_generator.MissingApiKeyError as exc:
        raise HTTPException(400, str(exc))
    except (quota_guard.BudgetExceededError, llm_etl_generator.QuotaExceededError) as exc:
        raise HTTPException(429, str(exc))
    except llm_etl_generator.ModelUnavailableError as exc:
        raise HTTPException(503, str(exc))
    except llm_etl_generator.GenerationTimeoutError as exc:
        raise HTTPException(504, str(exc))


@api.get("/settings/api-key")
def get_api_key_status():
    return api_key_store.get_status()


@api.post("/settings/api-key")
def set_api_key(payload: ApiKeyRequest):
    try:
        api_key_store.set_api_key(payload.api_key)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return api_key_store.get_status()


@api.delete("/settings/api-key")
def clear_api_key():
    api_key_store.clear_api_key()
    return api_key_store.get_status()


app.include_router(api)

# Serve the built frontend (npm run build -> frontend/dist) as static files, so the
# whole app is reachable from a single origin/port. Only active when a build exists;
# in local dev without a build, only the /api/* routes above are served (run the
# Vite dev server separately on :5173, which proxies /api to this backend).
if FRONTEND_DIST.is_dir():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="frontend-assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        # Without this, an unmatched /api/* path (typo, removed endpoint) would fall
        # through to here and silently return the SPA's index.html with a 200 instead
        # of a proper 404 - masking a real bug as an empty page.
        if full_path.startswith("api/"):
            raise HTTPException(404, "Not Found")
        candidate = FRONTEND_DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")
