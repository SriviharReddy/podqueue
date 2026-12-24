import os
import shutil
import asyncio
import logging
from typing import List, Union, Optional
from fastapi import APIRouter, Request, HTTPException, status, UploadFile, File
from pydantic import BaseModel, Field
from podqueue.config import settings
from podqueue.core.channels import (
    CHANNEL_ID_PATTERN,
    Channel,
    load_channels,
    add_channel,
    update_channel,
    delete_channel,
    is_valid_channel_id,
    safe_child_path,
)
from podqueue.api.auth import require_auth
from podqueue.core.downloader import resolve_channel_url
from podqueue.core.castria import CastriaClient, CastriaError

router = APIRouter(prefix="/api")
logger = logging.getLogger("podqueue")

MAX_ARTWORK_BYTES = 10 * 1024 * 1024  # 10 MB
_ARTWORK_CHUNK_SIZE = 64 * 1024  # 64 KB


def _require_valid_channel_id(channel_id: str) -> None:
    if not is_valid_channel_id(channel_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid channel ID. Only letters, numbers, underscores, and hyphens are allowed.",
        )


class ChannelCreate(BaseModel):
    id: str = Field(..., min_length=1, pattern=CHANNEL_ID_PATTERN)
    url: str = Field(..., min_length=1)
    limit: int = Field(default=5, ge=1)
    sponsorblock: Union[bool, str] = False
    check_interval_hours: int = Field(default=1, ge=1)

class ChannelUpdate(BaseModel):
    limit: Optional[int] = Field(default=None, ge=1)
    sponsorblock: Optional[Union[bool, str]] = None
    check_interval_hours: Optional[int] = Field(default=None, ge=1)

@router.get("/channels")
async def list_channels(request: Request):
    require_auth(request)
    channels = await load_channels()
    result = []
    for c in channels:
        # Check files count
        downloads_subdir = settings.DOWNLOADS_DIR / c.id
        audio_count = 0
        if downloads_subdir.exists():
            audio_count = len([
                f for f in (list(downloads_subdir.glob("*.m4a")) + list(downloads_subdir.glob("*.mp3")))
                if f.is_file() and not f.name.endswith(".info.json") and ".temp." not in f.name and ".part" not in f.name
            ])
        last_check = None
        next_check = None
        last_check_file = settings.STATE_DIR / f"{c.id}.last_check"
        if last_check_file.exists():
            try:
                val = last_check_file.read_text().strip()
                if val.isdigit():
                    t = int(val)
                    last_check = t
                    next_check = t + (c.check_interval_hours * 3600)
            except Exception:
                pass
                
        result.append({
            "id": c.id,
            "url": c.url,
            "limit": c.limit,
            "sponsorblock": c.sponsorblock,
            "check_interval_hours": c.check_interval_hours,
            "audio_count": audio_count,
            "last_check": last_check,
            "next_check": next_check
        })
    return result

@router.post("/channels")
async def create_channel(request: Request, data: ChannelCreate):
    require_auth(request)
    _require_valid_channel_id(data.id)
    
    # Auto convert @username URLs in a thread pool
    try:
        resolved_url = await asyncio.to_thread(resolve_channel_url, data.url)  # Uses get_valid_cookies_file() for default cookies
    except Exception as e:
        logger.error(f"Failed to resolve channel URL {data.url}: {e}")
        resolved_url = data.url
        
    new_chan = Channel(
        id=data.id,
        url=resolved_url,
        limit=data.limit,
        sponsorblock=data.sponsorblock,
        check_interval_hours=data.check_interval_hours
    )
    
    success = await add_channel(new_chan)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Channel with ID '{data.id}' already exists."
        )
        
    return {"status": "ok", "channel": new_chan}

@router.get("/castria/subscriptions")
async def list_castria_subscriptions(request: Request):
    """List the Castria shows on the configured account (for the UI picker)."""
    require_auth(request)

    if not settings.CASTRIA_EMAIL or not settings.CASTRIA_PASSWORD:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Castria is not configured. Set CASTRIA_EMAIL and CASTRIA_PASSWORD in .env and restart.",
        )

    def _fetch():
        client = CastriaClient()
        try:
            return client.get_subscriptions()
        finally:
            if hasattr(client, "close"):
                client.close()

    try:
        subscriptions = await asyncio.to_thread(_fetch)
    except CastriaError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Castria request failed: {e}",
        )

    return [
        {
            "id": sub.get("id"),
            "title": sub.get("title"),
            "url": sub.get("url"),
            "imageUrl": sub.get("imageUrl"),
            "episodeCount": sub.get("episodeCount"),
        }
        for sub in subscriptions
    ]

@router.put("/channels/{channel_id}")
async def edit_channel(request: Request, channel_id: str, data: ChannelUpdate):
    require_auth(request)
    _require_valid_channel_id(channel_id)
    success = await update_channel(
        channel_id,
        limit=data.limit,
        sponsorblock=data.sponsorblock,
        check_interval_hours=data.check_interval_hours
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Channel not found"
        )
    return {"status": "ok", "message": f"Channel '{channel_id}' updated successfully."}

def _cleanup_channel_files(channel_id: str) -> None:
    download_dir = safe_child_path(settings.DOWNLOADS_DIR, channel_id)
    feed_file = safe_child_path(settings.FEEDS_DIR, f"{channel_id}.xml")
    state_file = safe_child_path(settings.STATE_DIR, f"{channel_id}.last_check")
    artwork_file = safe_child_path(settings.ARTWORK_DIR, f"{channel_id}.jpg")

    if download_dir.exists():
        shutil.rmtree(download_dir, ignore_errors=True)
    if feed_file.exists():
        feed_file.unlink(missing_ok=True)
    if state_file.exists():
        state_file.unlink(missing_ok=True)
    if artwork_file.exists():
        artwork_file.unlink(missing_ok=True)


@router.delete("/channels/{channel_id}")
async def remove_channel_api(request: Request, channel_id: str):
    require_auth(request)
    _require_valid_channel_id(channel_id)
    success = await delete_channel(channel_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Channel not found"
        )
        
    # Clean up physical files off the event loop
    await asyncio.to_thread(_cleanup_channel_files, channel_id)
        
    return {"status": "ok", "message": f"Channel '{channel_id}' and all associated files deleted."}

def _save_artwork_stream(file_obj, artwork_file) -> int:
    artwork_file.parent.mkdir(parents=True, exist_ok=True)
    temp_file = artwork_file.with_suffix(f".tmp.{os.getpid()}")
    total = 0
    try:
        with open(temp_file, "wb") as out:
            while True:
                chunk = file_obj.read(_ARTWORK_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ARTWORK_BYTES:
                    raise ValueError("Image exceeds maximum allowed size of 10 MB.")
                out.write(chunk)
        if total == 0:
            raise ValueError("Uploaded image file is empty.")
        temp_file.replace(artwork_file)
        return total
    except Exception:
        temp_file.unlink(missing_ok=True)
        raise


@router.post("/channels/{channel_id}/artwork")
async def upload_channel_artwork(request: Request, channel_id: str, file: UploadFile = File(...)):
    require_auth(request)
    _require_valid_channel_id(channel_id)
    
    # Verify the channel exists first
    channels = await load_channels()
    if not any(c.id == channel_id for c in channels):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Channel not found"
        )
        
    # Validate content type safely (may be None)
    content_type = file.content_type or ""
    if not content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File must be an image"
        )
         
    # Save the artwork atomically inside ARTWORK_DIR as channel_id.jpg
    artwork_file = safe_child_path(settings.ARTWORK_DIR, f"{channel_id}.jpg")
    
    try:
        await asyncio.to_thread(_save_artwork_stream, file.file, artwork_file)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    except Exception as e:
        logger.error(f"Error saving uploaded artwork for {channel_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save image file."
        )
        
    return {"status": "ok", "message": f"Artwork updated for channel '{channel_id}'."}
