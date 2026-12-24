import logging
import mimetypes
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
import asyncio
from fastapi import FastAPI, Request, HTTPException, status
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from podqueue.config import settings, ROOT_DIR
from podqueue.api.auth import router as auth_router, require_auth
from podqueue.api.channels import router as channels_router
from podqueue.api.jobs import router as jobs_router
from urllib.parse import quote
from podqueue.core.scheduler import init_scheduler, shutdown_scheduler
from podqueue.core.job_runner import shutdown_job_runner
from podqueue.utils.media import count_audio_files
logger = logging.getLogger("podqueue")

# Ensure standard podcast media MIME types are registered across all OS environments
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/wav", ".wav")
mimetypes.add_type("audio/flac", ".flac")
mimetypes.add_type("audio/ogg", ".ogg")
mimetypes.add_type("audio/opus", ".opus")
mimetypes.add_type("application/xml", ".xml")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    if settings.ADMIN_PASSWORD == "changeme":
        logger.warning("ADMIN_PASSWORD is still set to the default 'changeme'. Change it in .env!")
    if settings.SESSION_SECRET == "changeme":
        logger.warning("SESSION_SECRET is still set to the default 'changeme'. Change it in .env!")

    loop = asyncio.get_running_loop()
    
    # Initialize background scheduler
    init_scheduler(loop)
    
    yield
    
    # Shutdown actions
    shutdown_scheduler()
    shutdown_job_runner()
app = FastAPI(
    title="PodQueue API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan
)

# Enable signed session cookies
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SESSION_SECRET,
    session_cookie="podqueue_session",
    max_age=30 * 24 * 3600,  # 30 days
    same_site="lax",
)

# Register routers
app.include_router(auth_router)
app.include_router(channels_router)
app.include_router(jobs_router)

def _collect_feeds() -> list:
    feeds = []
    if not settings.FEEDS_DIR.exists():
        return feeds
    for file_path in settings.FEEDS_DIR.glob("*.xml"):
        feed_url = f"{settings.BASE_URL}/feeds/{quote(file_path.name)}"
        try:
            tree = ET.parse(file_path)
            root = tree.getroot()
            channel = root.find("channel")
            title_el = channel.find("title") if channel is not None else None
            title = title_el.text if title_el is not None and title_el.text else file_path.stem
            audio_count = count_audio_files(settings.DOWNLOADS_DIR / file_path.stem)
            feeds.append({
                "name": file_path.stem,
                "title": title,
                "url": feed_url,
                "audio_count": audio_count,
            })
        except Exception as e:
            logger.error(f"Error parsing feed {file_path.name}: {e}")
            feeds.append({
                "name": file_path.stem,
                "title": file_path.stem,
                "url": feed_url,
                "audio_count": 0,
            })
    return feeds


# GET /api/feeds - lists generated RSS feeds with metadata
@app.get("/api/feeds")
async def list_feeds(request: Request):
    require_auth(request)
    return await asyncio.to_thread(_collect_feeds)

# Public static mounts (without auth) supporting range requests
app.mount("/feeds", StaticFiles(directory=str(settings.FEEDS_DIR)), name="feeds")
app.mount("/downloads", StaticFiles(directory=str(settings.DOWNLOADS_DIR)), name="downloads")
app.mount("/artwork", StaticFiles(directory=str(settings.ARTWORK_DIR)), name="artwork")

# Serve frontend at root last
static_dir = ROOT_DIR / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")
