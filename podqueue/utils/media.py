import datetime
import email.utils
import json
import os
import re
import subprocess
import logging
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("podqueue")

AUDIO_EXTENSIONS = (".m4a", ".mp3", ".wav", ".flac", ".ogg", ".opus")
TEMP_AUDIO_EXTENSIONS = tuple(f"*.temp{ext}" for ext in AUDIO_EXTENSIONS)
_MIME_TYPES = {
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
}
_XML_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def is_valid_audio_file(name: str) -> bool:
    """True when filename is a completed audio episode (not temp/part/metadata)."""
    lower = name.lower()
    return (
        lower.endswith(AUDIO_EXTENSIONS)
        and not lower.endswith(".info.json")
        and ".temp." not in lower
        and ".part" not in lower
    )


def list_audio_files(directory: Path) -> List[Path]:
    """Return completed audio files directly inside directory."""
    if not directory.exists():
        return []
    files: List[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if is_valid_audio_file(entry.name) and entry.is_file():
                    files.append(Path(entry.path))
    except OSError as e:
        logger.error(f"Error listing audio files in {directory}: {e}")
    return files


def count_audio_files(directory: Path) -> int:
    """Count completed audio files directly inside directory."""
    if not directory.exists():
        return 0
    count = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if is_valid_audio_file(entry.name) and entry.is_file():
                    count += 1
    except OSError as e:
        logger.error(f"Error counting audio files in {directory}: {e}")
    return count


def get_audio_mime_type(filename: str) -> str:
    """Return the podcast enclosure MIME type for a given audio filename."""
    suffix = Path(filename).suffix.lower()
    return _MIME_TYPES.get(suffix, "audio/mpeg")


def strip_xml_control_chars(text: str) -> str:
    """Remove characters forbidden by XML 1.0 (e.g. null bytes and C0 controls)."""
    if not text:
        return ""
    return _XML_CONTROL_RE.sub("", text)


def strip_html_tags(text: str) -> str:
    """Strip simple HTML tags from episode descriptions."""
    if not text:
        return ""
    text = re.sub(r"</?p\s*[^>]*>", "\n", text)
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n+", "\n", text).strip()
    return text


def rfc2822_format(dt: datetime.datetime) -> str:
    """Format datetime to RFC 2822 standard string (e.g. Wed, 02 Oct 2002 13:00:00 +0000)."""
    if not dt:
        dt = datetime.datetime.now(datetime.timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return email.utils.format_datetime(dt)

def format_duration(seconds: float) -> str:
    """Convert seconds to HH:MM:SS format for iTunes duration"""
    if not seconds or seconds < 0:
        return "00:00:00"
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"

def parse_upload_date(upload_date_str: str) -> Optional[datetime.datetime]:
    """Parse YouTube upload date (YYYYMMDD) to datetime object"""
    if not upload_date_str:
        return None
    
    try:
        # YouTube upload_date is in YYYYMMDD format
        year = int(upload_date_str[:4])
        month = int(upload_date_str[4:6])
        day = int(upload_date_str[6:8])
        return datetime.datetime(year, month, day, tzinfo=datetime.timezone.utc)
    except (ValueError, IndexError):
        return None

def sanitize_title(title: str) -> str:
    """Sanitize episode title for podcast compatibility by removing unprintable characters and normalizing whitespace."""
    if not title:
        return ""
    # Strip non-printable control characters while preserving full Unicode and standard punctuation (:, ?, !, -, etc.)
    title = strip_xml_control_chars(title)
    title = re.sub(r'\s+', ' ', title).strip()
    return title


def _thumb_resolution(thumb: dict) -> int:
    width = thumb.get("width")
    height = thumb.get("height")
    if isinstance(width, bool) or isinstance(height, bool):
        return 0
    if width is None or height is None or width <= 0 or height <= 0:
        return 0
    return width * height


def get_best_thumbnail(thumbnails):
    """Get the highest resolution square thumbnail from thumbnails with fallback to any image"""
    if not thumbnails:
        return None
    
    # First, try to find square thumbnails
    square_thumbnails = []
    for thumb in thumbnails:
        if _thumb_resolution(thumb) <= 0:
            continue
        if abs(thumb["width"] - thumb["height"]) <= 10:  # Allow small differences
            square_thumbnails.append(thumb)
    
    candidates = square_thumbnails if square_thumbnails else thumbnails
    best_thumb = None
    max_resolution = 0
    for thumb in candidates:
        resolution = _thumb_resolution(thumb)
        if resolution > max_resolution:
            max_resolution = resolution
            best_thumb = thumb
    
    return best_thumb["url"] if best_thumb and best_thumb.get("url") else None

def get_best_episode_thumbnail(thumbnails):
    """Get the highest resolution thumbnail from thumbnails (not necessarily square)"""
    if not thumbnails:
        return None
    
    best_thumb = None
    max_resolution = 0
    for thumb in thumbnails:
        resolution = _thumb_resolution(thumb)
        if resolution > max_resolution:
            max_resolution = resolution
            best_thumb = thumb
    
    return best_thumb["url"] if best_thumb and best_thumb.get("url") else None

def parse_chapters_from_description(description: str) -> list:
    """Parse chapter timestamps from video description, supporting bracketed and standard timestamps."""
    if not description:
        return []
    
    # Pattern to match timestamps like: 00:00, 0:00, 00:00:00, 0:00:00, [01:23], (01:23)
    timestamp_pattern = r'^[\[\(]?(\d{1,2}):(\d{2})(?::(\d{2}))?[\]\)]?\s+(.+)$'
    chapters = []
    
    for line in description.split('\n'):
        line = line.strip()
        match = re.match(timestamp_pattern, line)
        if match:
            hours, minutes, seconds, title = match.groups()
            
            # Convert to total seconds
            if seconds:  # Three segments: hours:minutes:seconds
                total_seconds = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
            else:  # Two segments: minutes:seconds
                total_seconds = int(hours) * 60 + int(minutes)
            
            # Format as HH:MM:SS
            chapter_time = f"{int(total_seconds // 3600):02d}:{int((total_seconds % 3600) // 60):02d}:{int(total_seconds % 60):02d}"
            
            # Clean up the title - remove any leading dash or hyphen
            clean_title = title.strip()
            if clean_title.startswith('-') or clean_title.startswith('–') or clean_title.startswith('—'):
                clean_title = clean_title[1:].strip()
            
            chapters.append({
                'time': chapter_time,
                'title': strip_xml_control_chars(clean_title)
            })
    
    return chapters

def extract_chapters(episode_info: dict) -> list:
    """Extract chapters from info.json native chapters list, falling back to description parsing."""
    if not episode_info:
        return []
    
    # 1. Native yt-dlp chapters from metadata
    native_chapters = episode_info.get("chapters")
    if isinstance(native_chapters, list) and len(native_chapters) > 0:
        parsed = []
        for ch in native_chapters:
            if isinstance(ch, dict) and "start_time" in ch:
                try:
                    start_sec = float(ch.get("start_time"))
                except (TypeError, ValueError):
                    continue
                if start_sec < 0:
                    start_sec = 0.0
                raw_title = ch.get("title")
                title = strip_xml_control_chars(raw_title.strip()) if isinstance(raw_title, str) else ""
                time_str = f"{int(start_sec // 3600):02d}:{int((start_sec % 3600) // 60):02d}:{int(start_sec % 60):02d}"
                parsed.append({
                    "time": time_str,
                    "title": title or "Chapter"
                })
        if parsed:
            return parsed
            
    # 2. Fallback to description parsing
    description = episode_info.get("description") or ""
    return parse_chapters_from_description(description)


def _extract_timestamp(info: dict) -> Optional[float]:
    ts = info.get("timestamp") or info.get("release_timestamp")
    if ts is None or isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        try:
            return float(ts.strip())
        except ValueError:
            return None
    return None


def get_episode_sort_key(file_path: Path, info: Optional[dict] = None) -> tuple:
    """Get a sorting key for an audio file based on its publish timestamp/upload_date
    from .info.json, falling back to file modification time."""
    mtime = 0.0
    try:
        mtime = file_path.stat().st_mtime
    except Exception:
        pass

    data = info
    if data is None:
        info_file = file_path.with_suffix(".info.json")
        if info_file.exists():
            try:
                with open(info_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = None

    if isinstance(data, dict):
        ts = _extract_timestamp(data)
        if ts is not None:
            try:
                dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
                return (dt.strftime("%Y%m%d"), ts)
            except (OSError, ValueError, OverflowError):
                pass
        upload_date = data.get("upload_date")
        if isinstance(upload_date, str) and len(upload_date) == 8 and upload_date.isdigit():
            return (upload_date, mtime)

    # Fallback: format mtime as YYYYMMDD
    try:
        mtime_dt = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc)
        mtime_str = mtime_dt.strftime("%Y%m%d")
        return (mtime_str, mtime)
    except Exception:
        return ("00000000", mtime)


def get_audio_duration(file_path: Path) -> int:
    """Use ffprobe to query audio file duration in seconds"""
    return int(get_audio_duration_seconds(file_path))


def get_audio_duration_seconds(file_path: Path, timeout: int = 60) -> float:
    """Like :func:`get_audio_duration` but keeps sub-second precision."""
    try:
        cmd = [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(file_path)
        ]
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            value = result.stdout.strip()
            if value:
                return float(value)
    except subprocess.TimeoutExpired:
        logger.error(f"ffprobe timed out after {timeout}s for {file_path.name}")
    except Exception as e:
        logger.error(f"Error extracting precise duration for {file_path.name}: {e}")
    return 0.0


def merge_ranges(ranges, duration: float = None) -> list:
    """Normalise ``[(start, end), ...]`` second ranges: clamp, sort, merge overlaps.

    Returns a list of disjoint ``(start, end)`` tuples. Ranges with no duration
    (or out of bounds) are dropped. This is used to turn a set of ad gaps into a
    clean "remove these" set before cutting.
    """
    cleaned = []
    for item in ranges or []:
        try:
            start, end = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        start = max(0.0, start)
        if duration:
            start = min(start, duration)
            end = max(0.0, min(end, duration))
        else:
            end = max(0.0, end)
        if end <= start:
            continue
        cleaned.append((start, end))

    cleaned.sort(key=lambda r: r[0])
    merged = []
    for start, end in cleaned:
        if merged and start <= merged[-1][1]:
            prev_start, prev_end = merged[-1]
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def build_aselect_expression(ranges) -> str:
    """Build the audio ``aselect`` expression that DROPS the given ranges."""
    terms = [f"between(t,{start:.3f},{end:.3f})" for start, end in ranges]
    if not terms:
        return ""
    return "not(" + "+".join(terms) + ")"


def cut_audio_segments(
    src: Path,
    dst: Path,
    remove_ranges,
    bitrate: str = "128k",
    threads: int = 1,
    duration: Optional[float] = None,
    timeout: int = 1800,
) -> bool:
    """Re-encode ``src`` to ``dst`` with ``remove_ranges`` seconds spliced out.

    ``remove_ranges`` is an iterable of ``(start, end)`` seconds to delete. The
    result is a lossy mp3 re-encode (the source is mp3 too). Returns True when a
    file was written, False when there was nothing to remove.
    """
    if duration is None:
        duration = get_audio_duration_seconds(src)
    ranges = merge_ranges(remove_ranges, duration=duration)
    if not ranges:
        return False

    # If the removal covers essentially the whole file there is nothing to keep.
    if duration and sum(end - start for start, end in ranges) >= duration - 0.5:
        logger.warning(f"Ad ranges cover the whole of {src.name}; skipping cut")
        return False

    expression = build_aselect_expression(ranges)
    audio_filter = f"aselect='{expression}',asetpts=N/SR/TB"

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-y",
        "-i", str(src),
        "-af", audio_filter,
        "-c:a", "libmp3lame",
        "-b:a", bitrate,
        "-threads", str(threads),
        str(dst),
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.error(f"ffmpeg cut timed out after {timeout}s for {src.name}")
        return False
    if result.returncode != 0:
        logger.error(f"ffmpeg cut failed for {src.name}: {result.stderr.strip()[-400:]}")
        return False
    return True

