"""FastAPI application: routes, SSE stream, and lifecycle wiring."""
import asyncio
import json
import shutil
import stat
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import covers, db, routes_auth, routes_prefs, routes_system
from .ao3_client import AO3Client
from .auth import AuthMiddleware
from .bootstrap import apply_password_reset, seed_admin
from .config import Settings
from .downloader import ROOT_CATEGORY, DownloadManager
from .events import EventBus
from .logsetup import configure_logging, describe_error, logger
from .metadata import METADATA_FILE, downloads, load_metadata_or_empty, remove_metadata_entry
from .models import EnqueueRequest, QueueItem, SearchRequest, TagSearchRequest
from .searches import DuplicateSearchError, SearchManager
from .utils import safe_child

APP_DIR = Path(__file__).parent
SSE_KEEPALIVE_SECONDS = 15


def _migrate_metadata(settings: Settings, bus: EventBus) -> None:
    """Move metadata.json out of downloads_dir (pre-config_dir layout).

    Losing it would make the app re-download everything Calibre has already
    imported, so the files are moved rather than left behind.
    """
    sources = [(settings.downloads_dir / METADATA_FILE, settings.config_dir / METADATA_FILE)]
    if settings.downloads_dir.exists():
        for folder in settings.downloads_dir.iterdir():
            if folder.is_dir():
                sources.append((folder / METADATA_FILE, settings.config_dir / folder.name / METADATA_FILE))

    for src, dst in sources:
        if not src.exists() or dst.exists():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            # shutil.move, not os.replace: the two volumes are separate mounts.
            shutil.move(str(src), str(dst))
            bus.log("info", f"Moved {src} to {dst} (metadata now lives outside the downloads folder).")
        except OSError as exc:
            # Never let a migration failure take down startup — worst case the
            # old file stays put and dedup starts from an empty record.
            bus.log("warning", f"Could not move {src} to {dst}: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    bus = EventBus()
    client = AO3Client(settings, bus)
    manager = DownloadManager(client, settings, bus)
    searches = SearchManager(client, settings, bus)
    settings.downloads_dir.mkdir(parents=True, exist_ok=True)
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    _migrate_metadata(settings, bus)

    db.init_db(settings.db_path)
    seed_admin(settings.db_path)
    apply_password_reset(settings.db_path)
    now = datetime.now(timezone.utc)
    db.purge_expired_sessions(settings.db_path, now.isoformat())
    db.purge_oidc_states(
        settings.db_path, (now - timedelta(seconds=settings.oidc_state_ttl)).isoformat()
    )

    manager.start()

    app.state.settings = settings
    app.state.bus = bus
    app.state.client = client
    app.state.manager = manager
    app.state.searches = searches
    app.state.templates = Jinja2Templates(directory=APP_DIR / "templates")
    logger.info("FicFetch started: downloads in %s, state in %s.", settings.downloads_dir, settings.config_dir)
    yield
    logger.info("FicFetch is shutting down.")
    await searches.stop()
    await manager.stop()
    await client.close()


app = FastAPI(title="FicFetch", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.include_router(routes_auth.router)
app.include_router(routes_system.router)
app.include_router(routes_prefs.router)
# Added last so it runs first: every route above is protected unless it is
# explicitly listed in auth.PUBLIC_PATHS.
app.add_middleware(AuthMiddleware, db_path=Settings.from_env().db_path)


@app.get("/")
async def index(request: Request) -> HTMLResponse:
    """Serve the app shell with a cache-busted app.js URL.

    Without the version parameter a browser can pair freshly served HTML with a
    cached older app.js, leaving new controls wired to nothing.
    """
    script = APP_DIR / "static" / "app.js"
    response = request.app.state.templates.TemplateResponse(
        request,
        "index.html",
        {"user": request.state.user, "csrf_token": request.state.session.csrf_token,
         "app_js_version": int(script.stat().st_mtime)},
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.post("/api/search", status_code=202)
async def api_search(req: SearchRequest, request: Request) -> dict:
    """Start a search job; progress and `search_done` arrive over /api/events."""
    settings: Settings = request.app.state.settings
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query must not be empty.")
    req.query = query

    max_results = max(1, min(req.max_results, settings.max_results_cap))
    searches: SearchManager = request.app.state.searches
    try:
        job = searches.start(request.state.user.id, req, max_results)
    except DuplicateSearchError:
        raise HTTPException(status_code=409, detail="A search with this id already exists.")
    return {"search_id": job.search_id}


@app.post("/api/tag-search", status_code=202)
async def api_tag_search(req: TagSearchRequest, request: Request) -> dict:
    """Start a lookup of canonical AO3 tags for the tag picker; the result is
    fetched like a search's, from GET /api/search/{id} after `search_done`."""
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query must not be empty.")
    searches: SearchManager = request.app.state.searches
    try:
        job = searches.start_tag_lookup(request.state.user.id, req.search_id, query)
    except DuplicateSearchError:
        raise HTTPException(status_code=409, detail="A search with this id already exists.")
    return {"search_id": job.search_id}


@app.get("/api/search/{search_id}")
async def api_search_result(search_id: str, request: Request) -> dict:
    searches: SearchManager = request.app.state.searches
    job = searches.get(search_id, request.state.user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Search not found (results expire after a while).")
    return job.detail()


# POST rather than DELETE so navigator.sendBeacon can call it when a tab closes.
@app.post("/api/search/{search_id}/cancel")
async def api_search_cancel(search_id: str, request: Request) -> dict:
    searches: SearchManager = request.app.state.searches
    job = searches.cancel(search_id, request.state.user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Search not found.")
    return {"search_id": job.search_id, "status": job.status}


@app.post("/api/download")
async def api_download(req: EnqueueRequest, request: Request) -> dict:
    if not req.works:
        raise HTTPException(status_code=400, detail="No works selected.")
    if not req.category.strip():
        raise HTTPException(status_code=400, detail="Category must not be empty.")

    manager: DownloadManager = request.app.state.manager
    # Cover style is a per-user preference, sourced server-side rather than
    # trusted from the request body.
    items = manager.enqueue(
        req.works,
        req.format,
        req.category.strip(),
        request.state.user.cover_style,
        user_id=request.state.user.id,
        username=request.state.user.username,
    )
    return {"queued": len(items)}


@app.get("/api/cover-preview/{style}")
async def api_cover_preview(style: str) -> Response:
    """Render the sample cover for a style — drives the /preferences gallery."""
    if style not in covers.ALLOWED_STYLES:
        raise HTTPException(status_code=404, detail="Unknown cover style.")
    return Response(
        content=covers.generate_preview(style),
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/queue")
async def api_queue(request: Request) -> dict:
    manager: DownloadManager = request.app.state.manager
    return manager.snapshot()


def _mine(request: Request, items: list[QueueItem]) -> list[QueueItem]:
    """Those the user may change: their own, or anyone's for an admin."""
    user = request.state.user
    return [i for i in items if user.is_admin or i.batch.user_id == user.id]


def _my_item(request: Request, item_id: int) -> list[QueueItem]:
    item = request.app.state.manager.get(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="That story is no longer in the queue.")
    if not _mine(request, [item]):
        raise HTTPException(status_code=403, detail="Only the one who added a story can change it.")
    return [item]


# Fixed paths first: they would otherwise be taken for an item id.
@app.post("/api/queue/retry-failed")
async def api_queue_retry_failed(request: Request) -> dict:
    manager: DownloadManager = request.app.state.manager
    return {"queued": len(manager.retry(_mine(request, manager.failed())))}


@app.post("/api/queue/clear")
async def api_queue_clear(request: Request) -> dict:
    """Clear away the stories that are done. Files stay where they are."""
    manager: DownloadManager = request.app.state.manager
    items = _mine(request, manager.ended())
    manager.remove(items)
    return {"removed": len(items)}


@app.post("/api/queue/batch/{batch_id}/remove")
async def api_queue_remove_batch(batch_id: str, request: Request) -> dict:
    """Take what is left of a batch off the queue."""
    manager: DownloadManager = request.app.state.manager
    items = [i for i in _mine(request, manager.batch(batch_id)) if i.waiting]
    manager.remove(items)
    return {"removed": len(items)}


@app.post("/api/queue/{item_id}/remove")
async def api_queue_remove(item_id: int, request: Request) -> dict:
    request.app.state.manager.remove(_my_item(request, item_id))
    return {"removed": 1}


@app.post("/api/queue/{item_id}/retry")
async def api_queue_retry(item_id: int, request: Request) -> dict:
    return {"queued": len(request.app.state.manager.retry(_my_item(request, item_id)))}


def _category_listing(folder: Path, meta_folder: Path, name: str) -> dict:
    """List everything downloaded for a category.

    Driven by metadata rather than the filesystem: Calibre's automatic adding
    removes each file once imported, so a file-only listing would go blank.
    """
    meta = load_metadata_or_empty(meta_folder)
    recorded = downloads(meta)
    by_filename = {entry.get("filename"): (wid, entry) for wid, entry in recorded}

    files = []
    on_disk: set[str] = set()
    if folder.exists():
        for f in sorted(folder.iterdir()):
            if f.name == METADATA_FILE or f.name.endswith(".part") or f.name.startswith("."):
                continue
            try:
                info = f.stat()
            except OSError:  # Calibre took it since the folder was read
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            on_disk.add(f.name)
            work_id, entry = by_filename.get(f.name, (None, None))
            files.append(
                {
                    "filename": f.name,
                    "size": info.st_size,
                    "work_id": work_id,
                    "entry": entry,
                    "present": True,
                }
            )

    # Recorded downloads whose file is gone — imported by Calibre, or removed.
    for work_id, entry in recorded:
        filename = entry.get("filename")
        if not filename or filename in on_disk:
            continue
        files.append(
            {
                "filename": filename,
                "size": None,
                "work_id": work_id,
                "entry": entry,
                "present": False,
            }
        )

    files.sort(key=lambda f: f["filename"].lower())
    return {"name": name, "files": files, "metadata_entries": len(meta)}


@app.get("/api/downloads")
async def api_downloads(request: Request) -> dict:
    settings: Settings = request.app.state.settings
    categories = []

    # Flat-mode files live directly in the downloads root.
    root = _category_listing(settings.downloads_dir, settings.config_dir, ROOT_CATEGORY)
    if root["files"] or root["metadata_entries"]:
        categories.append(root)

    # Union of both trees: a category survives Calibre emptying (or removing)
    # its download folder as long as its metadata is still around.
    names = set()
    for base in (settings.downloads_dir, settings.config_dir):
        if base.exists():
            names.update(p.name for p in base.iterdir() if p.is_dir())

    for name in sorted(names):
        listing = _category_listing(settings.downloads_dir / name, settings.config_dir / name, name)
        if listing["files"] or listing["metadata_entries"]:
            categories.append(listing)

    return {"categories": categories}


def _resolve_library_file(settings: Settings, category: str, filename: str) -> tuple[Path, Path]:
    """Returns (file path in downloads_dir, matching metadata folder in config_dir)."""
    if filename == METADATA_FILE or filename.endswith(".part"):
        raise HTTPException(status_code=400, detail="Invalid path.")
    if category == ROOT_CATEGORY:
        path = safe_child(settings.downloads_dir, filename)
        meta_folder = settings.config_dir
    else:
        path = safe_child(settings.downloads_dir, category, filename)
        meta_folder = safe_child(settings.config_dir, category)
    if path is None or meta_folder is None:
        raise HTTPException(status_code=400, detail="Invalid path.")
    return path, meta_folder


@app.get("/api/downloads/{category}/{filename}")
async def api_download_file(category: str, filename: str, request: Request) -> FileResponse:
    path, _ = _resolve_library_file(request.app.state.settings, category, filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found.")
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@app.delete("/api/downloads/{category}/{filename}")
async def api_delete_file(category: str, filename: str, request: Request) -> dict:
    # async def with no await between metadata load and write: the read-modify-
    # write cannot interleave with the download worker's on the event loop.
    path, meta_folder = _resolve_library_file(request.app.state.settings, category, filename)
    file_removed = path.is_file()
    try:
        path.unlink(missing_ok=True)
        metadata_removed = remove_metadata_entry(meta_folder, filename)
    except OSError as exc:
        logger.error("Could not delete %s/%s", category, filename, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Could not delete it ({describe_error(exc)}).")
    if not file_removed and not metadata_removed:
        raise HTTPException(status_code=404, detail="File not found.")
    bus: EventBus = request.app.state.bus
    bus.log("info", f"Deleted {category}/{filename} (metadata entry removed: {metadata_removed}).")
    return {"deleted": file_removed, "metadata_removed": metadata_removed, "filename": filename}


@app.get("/api/events")
async def api_events(request: Request) -> StreamingResponse:
    bus: EventBus = request.app.state.bus
    manager: DownloadManager = request.app.state.manager

    async def stream():
        q = bus.subscribe()
        try:
            snapshot = json.dumps({**manager.snapshot(), "log": bus.recent_log()}, ensure_ascii=False)
            yield f"event: snapshot\ndata: {snapshot}\n\n"
            while True:
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=SSE_KEEPALIVE_SECONDS)
                    yield frame
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            bus.unsubscribe(q)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
