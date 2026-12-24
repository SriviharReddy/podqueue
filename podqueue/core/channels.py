import os
import re
import json
import logging
import asyncio
import threading
from pathlib import Path
from typing import List, Union, Optional
from pydantic import BaseModel, Field
from podqueue.config import settings

logger = logging.getLogger("podqueue")

CHANNEL_ID_PATTERN = r"^[a-zA-Z0-9_-]+$"
_CHANNEL_ID_RE = re.compile(CHANNEL_ID_PATTERN)


def is_valid_channel_id(channel_id: str) -> bool:
    """Return True when channel_id contains only safe URL/path characters."""
    return bool(channel_id) and bool(_CHANNEL_ID_RE.match(channel_id))


def safe_child_path(base_dir: Path, filename: str) -> Path:
    """Resolve filename inside base_dir and reject any path traversal attempt."""
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / filename).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as e:
        raise ValueError(f"Path '{filename}' escapes base directory '{base_dir}'") from e
    if candidate == base_resolved:
        raise ValueError(f"Path '{filename}' must refer to a child inside '{base_dir}'")
    return candidate


class Channel(BaseModel):
    id: str = Field(..., min_length=1, pattern=CHANNEL_ID_PATTERN)
    url: str = Field(..., min_length=1)
    limit: int = Field(default=5, ge=1)
    sponsorblock: Union[bool, str] = False
    check_interval_hours: int = Field(default=1, ge=1)

# Thread-safe lock for serializing file reads/writes across threads and event loops
_channels_lock = threading.RLock()

def _load_channels_raw() -> list:
    if not settings.CHANNELS_FILE.exists():
        return []
    try:
        with open(settings.CHANNELS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error loading channels.json: {e}")
        return []

def _save_channels_raw(channels_data: list):
    temp_file = None
    try:
        target = settings.CHANNELS_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_file = target.with_suffix(f".tmp.{os.getpid()}")
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(channels_data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        temp_file.replace(target)
        temp_file = None
    except Exception as e:
        logger.error(f"Error saving channels.json: {e}")
        raise
    finally:
        if temp_file is not None:
            try:
                temp_file.unlink(missing_ok=True)
            except OSError:
                pass
def load_channels_sync() -> List[Channel]:
    with _channels_lock:
        raw = _load_channels_raw()
        channels = []
        for item in raw:
            try:
                channels.append(Channel(**item))
            except Exception as e:
                logger.error(f"Error parsing channel record {item}: {e}")
        return channels

def save_channels_sync(channels: List[Channel]):
    with _channels_lock:
        data = [c.model_dump() if hasattr(c, "model_dump") else c.dict() for c in channels]
        _save_channels_raw(data)

def add_channel_sync(channel: Channel) -> bool:
    with _channels_lock:
        raw = _load_channels_raw()
        for item in raw:
            if item.get("id") == channel.id:
                return False
        raw.append(channel.model_dump() if hasattr(channel, "model_dump") else channel.dict())
        _save_channels_raw(raw)
        return True

def update_channel_sync(
    channel_id: str,
    limit: Optional[int] = None,
    sponsorblock: Optional[Union[bool, str]] = None,
    check_interval_hours: Optional[int] = None
) -> bool:
    with _channels_lock:
        raw = _load_channels_raw()
        updated = False
        for item in raw:
            if item.get("id") == channel_id:
                if limit is not None:
                    item["limit"] = limit
                if sponsorblock is not None:
                    item["sponsorblock"] = sponsorblock
                if check_interval_hours is not None:
                    item["check_interval_hours"] = check_interval_hours
                updated = True
                break
        if updated:
            _save_channels_raw(raw)
        return updated

def delete_channel_sync(channel_id: str) -> bool:
    with _channels_lock:
        raw = _load_channels_raw()
        initial_len = len(raw)
        raw = [item for item in raw if item.get("id") != channel_id]
        if len(raw) < initial_len:
            _save_channels_raw(raw)
            return True
        return False

async def load_channels() -> List[Channel]:
    return await asyncio.to_thread(load_channels_sync)

async def save_channels(channels: List[Channel]):
    await asyncio.to_thread(save_channels_sync, channels)

async def add_channel(channel: Channel) -> bool:
    return await asyncio.to_thread(add_channel_sync, channel)

async def update_channel(
    channel_id: str,
    limit: Optional[int] = None,
    sponsorblock: Optional[Union[bool, str]] = None,
    check_interval_hours: Optional[int] = None
) -> bool:
    return await asyncio.to_thread(update_channel_sync, channel_id, limit, sponsorblock, check_interval_hours)

async def delete_channel(channel_id: str) -> bool:
    return await asyncio.to_thread(delete_channel_sync, channel_id)
