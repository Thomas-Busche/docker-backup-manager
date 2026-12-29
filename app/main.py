import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import scheduler
from app.config import APP_VERSION, SECRET_KEY, SESSION_COOKIE_NAME, SESSION_HTTPS_ONLY, SESSION_MAX_AGE
from app.database import init_db
from app.event_log import DBLogHandler
from app.routers import auth, backups, containers, jobs, logs, netpulse, schedules, settings

# dbm.* loggers have no handlers in uvicorn's default config (only uvicorn.* are
# configured). Without this, all INFO messages from dbm.remote_cleanup etc. are
# silently dropped by Python's lastResort handler which only passes WARNING+.
_dbm_handler = logging.StreamHandler(sys.stdout)
_dbm_handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s  %(name)s - %(message)s"))
_dbm_logger = logging.getLogger("dbm")
_dbm_logger.addHandler(_dbm_handler)
# Also write to the persistent DB log so entries appear in the web UI
_db_log_handler = DBLogHandler()
_db_log_handler.setLevel(logging.INFO)
_dbm_logger.addHandler(_db_log_handler)
_dbm_logger.setLevel(logging.INFO)
_dbm_logger.propagate = False

STATIC_DIR = Path(__file__).parent / "static"

def _cleanup_interrupted_backups() -> None:
    """Leftovers of a backup that was running when the app stopped. The folders
    are listed now (before the scheduler can start a new run); removing them,
    which may mean forgetting restic snapshots on the NAS, runs in background."""
    import threading
    from app import backup_engine, event_log, storage_sync
    from app.config import BACKUPS_DIR
    from app.database import SessionLocal
    from app.models import BackupRecord

    dirs = backup_engine.find_interrupted_runs(BACKUPS_DIR)
    if not dirs:
        return

    def _run():
        db = SessionLocal()
        try:
            known = {p for (p,) in db.query(BackupRecord.path).all()}
            removed = backup_engine.cleanup_interrupted_runs(
                BACKUPS_DIR, dirs, known, lambda tid: storage_sync.resolve_stream_target(db, tid))
            if removed:
                event_log.log_event("backup", f"{len(removed)} Rest(e) unterbrochener Backups entfernt")
        except Exception:  # noqa: BLE001
            logging.getLogger("dbm").exception("Aufräumen unterbrochener Backups fehlgeschlagen")
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name="cleanup-interrupted").start()


def _cleanup_temp_leftovers() -> None:
    """Temp files of exports/imports/restores that were running when the app
    stopped (e.g. a half-built "Komplett herunterladen" file). Listed now,
    before anything new can start, removed in the background."""
    import threading
    from app import event_log, export_import

    leftovers = export_import.find_startup_leftovers()
    if not leftovers:
        return

    def _run():
        n = export_import.remove_paths(leftovers)
        if n:
            event_log.log_event("backup", f"{n} temporäre Rest(e) von Export/Import/Wiederherstellung entfernt")

    threading.Thread(target=_run, daemon=True, name="cleanup-temp").start()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _cleanup_temp_leftovers()
    _cleanup_interrupted_backups()
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown()


app = FastAPI(title="Docker Backup Manager", lifespan=lifespan)

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    session_cookie=SESSION_COOKIE_NAME,
    max_age=SESSION_MAX_AGE,
    same_site="lax",
    https_only=SESSION_HTTPS_ONLY,
)

app.include_router(auth.router)
app.include_router(containers.router)
app.include_router(backups.router)
app.include_router(schedules.router)
app.include_router(settings.router)
app.include_router(jobs.router)
app.include_router(logs.router)
app.include_router(netpulse.router)

app.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")


_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class SecurityAndCacheHeaders:
    """Plain ASGI middleware (not @app.middleware("http"), whose wrapper ends
    a streamed response cleanly even when the app fails in the middle of it -
    then a broken "Komplett herunterladen" would look finished in the
    browser instead of failed)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        # CSRF: the session cookie is SameSite=Lax, which still lets *same-site*
        # pages (e.g. another web app on the same NAS, different port) send it
        # along. Browsers label every request with Sec-Fetch-Site; anything that
        # changes state must come from this app's own origin. Requests without
        # the header (curl, scripts, old browsers) are not affected.
        if (path.startswith("/api/") and scope.get("method") in _UNSAFE_METHODS
                and headers.get("sec-fetch-site") in ("cross-site", "same-site")):
            return await JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                raw = list(message.get("headers") or [])
                present = {k.decode("latin-1").lower() for k, _ in raw}
                # Nach einem Update sofort die neue Oberfläche: der Browser fragt jedes Mal kurz nach (sonst 304)
                extra = {"cache-control": "no-store" if path.startswith("/api/") else "no-cache",
                         "x-content-type-options": "nosniff", "x-frame-options": "DENY",
                         "referrer-policy": "same-origin"}
                raw += [(k.encode(), v.encode()) for k, v in extra.items() if k not in present]
                message = {**message, "headers": raw}
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(SecurityAndCacheHeaders)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


_INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace(
    "/assets/js/app.js", f"/assets/js/app.js?v={APP_VERSION}").replace(
    "/assets/css/style.css", f"/assets/css/style.css?v={APP_VERSION}")


@app.get("/{full_path:path}")
def spa(full_path: str):
    # Versionsnummer an Skript/Stylesheet: neue Version = neue Adresse = kein alter Stand aus dem Cache
    return HTMLResponse(_INDEX_HTML)


