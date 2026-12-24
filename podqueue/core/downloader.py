import os
import time
import json
import logging
import gc
import yt_dlp
from pathlib import Path
from typing import List
from podqueue.config import settings
from podqueue.core.channels import Channel, load_channels_sync
from podqueue.utils.media import get_episode_sort_key, list_audio_files, TEMP_AUDIO_EXTENSIONS
from podqueue.core.pawchive import is_pawchive_url, run_pawchive_download
from podqueue.core.castria import is_castria_url, run_castria_download

logger = logging.getLogger("podqueue")
job_logger = logging.getLogger("podqueue_job")


def is_check_due(channel: Channel, current_time: int, force: bool = False) -> bool:
    """Return True when the channel should be synced now, logging if skipped."""
    if force:
        return True
    last_check_file = settings.STATE_DIR / f"{channel.id}.last_check"
    if not last_check_file.exists():
        return True
    try:
        last_check_str = last_check_file.read_text().strip()
        if last_check_str.isdigit():
            last_check_time = int(last_check_str)
            next_check_time = last_check_time + (channel.check_interval_hours * 3600)
            if current_time < next_check_time:
                remaining_minutes = (next_check_time - current_time + 59) // 60
                job_logger.info(f"Skipping {channel.id}. Next check in about {remaining_minutes} minute(s).")
                return False
    except Exception as e:
        job_logger.error(f"Error reading last check file for {channel.id}: {e}")
    return True


def write_last_check(channel_id: str, timestamp: int) -> None:
    """Persist the last successful sync timestamp for a channel."""
    try:
        settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
        (settings.STATE_DIR / f"{channel_id}.last_check").write_text(str(timestamp))
    except Exception as e:
        job_logger.error(f"Error writing last check file for {channel_id}: {e}")


def get_valid_cookies_file() -> str | None:
    path = settings.COOKIES_FILE
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            first_line = f.readline()
            if "# Netscape HTTP Cookie File" in first_line:
                return str(path)
            for _ in range(5):
                line = f.readline()
                if not line:
                    break
                if len(line.split("\t")) >= 7:
                    return str(path)
    except Exception:
        pass
    
    logger.warning(f"Cookies file '{path}' is not a valid Netscape format cookies file. Running without cookies.")
    return None

class YTDLPLogger:
    def __init__(self, logger_obj):
        self.logger = logger_obj

    def debug(self, msg):
        # Filter out verbose debug logs unless needed
        if not msg.startswith('[debug]'):
            self.logger.info(msg)

    def info(self, msg):
        self.logger.info(msg)

    def warning(self, msg):
        self.logger.warning(msg)

    def error(self, msg):
        self.logger.error(msg)

def ytdlp_progress_hook(d):
    if d['status'] == 'downloading':
        total = d.get('total_bytes') or d.get('total_bytes_estimate')
        downloaded = d.get('downloaded_bytes', 0)
        if total:
            percent = int(downloaded / total * 100)
            # Only log every 20% to prevent console spam in Web UI
            last_percent = getattr(ytdlp_progress_hook, 'last_percent', -20)
            if percent >= last_percent + 20 or percent >= 100:
                ytdlp_progress_hook.last_percent = percent
                speed = d.get('_speed_str', 'unknown speed')
                eta = d.get('_eta_str', 'unknown ETA')
                job_logger.info(f"[download] {percent}% of {total / (1024*1024):.2f}MiB at {speed} ETA {eta}")
    elif d['status'] == 'finished':
        # Reset last_percent for next download
        ytdlp_progress_hook.last_percent = -20
        job_logger.info(f"Finished downloading: {d.get('filename')}. Processing...")

def resolve_channel_url(url: str, cookies_file: Path = None) -> str:
    """Resolve @username or custom channel URL to standard channel URL and ensure it points to the videos tab"""
    resolved = url
    if "@" in url and "youtube.com" in url:
        if cookies_file is None:
            cookie_path = get_valid_cookies_file()
        elif cookies_file.exists():
            cookie_path = str(cookies_file)
        else:
            cookie_path = None
        opts = {
            'extract_flat': True,
            'playlistend': 1,
            'cookiefile': cookie_path,
            'quiet': True,
            'no_warnings': True,
            'proxy': settings.YTDLP_PROXY,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
                channel_id = info.get('channel_id') or info.get('id')
                if channel_id:
                    resolved = f"https://www.youtube.com/channel/{channel_id}"
                    logger.info(f"Resolved URL {url} to {resolved}")
            except Exception as e:
                logger.error(f"Error resolving channel URL {url}: {e}")
                
    # If the URL points to a channel, ensure it targets the videos tab to extract individual uploads (YouTube only)
    if "youtube.com" in resolved or "youtu.be" in resolved:
        if ("/channel/" in resolved or "/c/" in resolved or "/user/" in resolved or "/@" in resolved) and not any(x in resolved for x in ["/videos", "/shorts", "/streams", "/playlists", "watch?v=", "playlist?"]):
            resolved = resolved.rstrip("/") + "/videos"
            logger.info(f"Appended /videos to channel URL: {resolved}")
        
    return resolved

def cleanup_old_episodes(download_dir: Path, archive_file: Path, limit: int, archive_prefix: str = "youtube"):
    """Delete old episodes exceeding the limit, sorting by publish timestamp/upload date (newest first)"""
    audio_files = sorted(
        list_audio_files(download_dir),
        key=get_episode_sort_key,
        reverse=True,
    )
    audio_count = len(audio_files)
    job_logger.info(f"[{download_dir.name}] Found {audio_count} audio files, limit is {limit}")
    
    if audio_count > limit:
        to_delete = audio_files[limit:]
        for file_path in to_delete:
            job_logger.info(f"[{download_dir.name}] Deleting old episode: {file_path.name}")
            
            # Delete info.json
            info_file = file_path.with_suffix(".info.json")
            video_id = file_path.stem
            
            if info_file.exists():
                try:
                    info_file.unlink()
                except Exception as e:
                    job_logger.error(f"Error deleting info file {info_file}: {e}")
                    
            try:
                file_path.unlink()
            except Exception as e:
                job_logger.error(f"Error deleting audio file {file_path}: {e}")
                
            # Write the pruned video ID to the archive file to prevent re-download
            try:
                with open(archive_file, "a", encoding="utf-8") as f:
                    f.write(f"{archive_prefix} {video_id}\n")
                job_logger.info(f"[{download_dir.name}] Wrote {video_id} to archive to prevent re-download.")
            except Exception as e:
                job_logger.error(f"Error writing {video_id} to archive file: {e}")

def cleanup_leftovers(download_dir: Path):
    """Clean up leftover temp files"""
    job_logger.info(f"[{download_dir.name}] Cleaning up leftover temp and mp4 files...")
    patterns = ("*.mp4", "*.temp.mp4", "*.part", "*.ytdl", *TEMP_AUDIO_EXTENSIONS, "*.work.mp3", "*.cut.mp3")
    for ext in patterns:
        for f in download_dir.glob(ext):
            if f.is_file() and not f.name.endswith(".info.json"):
                try:
                    f.unlink()
                    job_logger.info(f"Deleted leftover: {f.name}")
                except Exception as e:
                    job_logger.error(f"Error deleting leftover {f.name}: {e}")

def run_download_job(force: bool = False):
    """Run yt-dlp downloads for all configured channels"""
    job_logger.info("Starting YouTube podcast sync...")
    
    channels = load_channels_sync()
    if not channels:
        job_logger.info("No channels configured. Sync complete.")
        return

    for channel in channels:
        job_logger.info(f"--- Processing: {channel.id} ---")
        
        if is_pawchive_url(channel.url):
            try:
                run_pawchive_download(channel, force=force)
            except Exception as e:
                job_logger.error(f"Error in Pawchive downloader for {channel.id}: {e}")
            continue

        if is_castria_url(channel.url):
            try:
                run_castria_download(channel, force=force)
            except Exception as e:
                job_logger.error(f"Error in Castria downloader for {channel.id}: {e}")
            continue
            
        # Check interval
        current_time = int(time.time())
        if not is_check_due(channel, current_time, force=force):
            continue

        # Directory setup
        download_dir = settings.DOWNLOADS_DIR / channel.id
        download_dir.mkdir(parents=True, exist_ok=True)
        archive_file = download_dir / "archive.txt"
        
        # Clean up leftover temp files then prune old episodes BEFORE download
        cleanup_leftovers(download_dir)
        cleanup_old_episodes(download_dir, archive_file, channel.limit)
        
        # Build list of already downloaded video IDs
        archive_set = set()
        if archive_file.exists():
            try:
                with open(archive_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        parts = line.split(" ")
                        if len(parts) >= 2 and parts[0] in ("youtube", "pawchive"):
                            archive_set.add(parts[1])
            except Exception as e:
                job_logger.error(f"Error reading archive file: {e}")

        # Resolve @username URL BEFORE opening the flat YoutubeDL instance so
        # two YoutubeDL contexts are never live in memory at the same time.
        resolved_url = resolve_channel_url(channel.url)

        # Flat extraction pre-pass
        playlist_scan_limit = max(20, channel.limit * 5)
        job_logger.info(f"Scanning playlist (limit {playlist_scan_limit})...")
        
        flat_opts = {
            'extract_flat': True,
            'playlistend': playlist_scan_limit,
            'cookiefile': get_valid_cookies_file(),
            'quiet': True,
            'no_warnings': True,
            'proxy': settings.YTDLP_PROXY,
        }
        
        sync_failed = False
        new_videos = []
        with yt_dlp.YoutubeDL(flat_opts) as ydl:
            try:
                info = ydl.extract_info(resolved_url, download=False)
                
                if info:
                    entries = info.get('entries') if 'entries' in info else [info]
                    valid_count = 0
                    for entry in entries:
                        if not entry:
                            continue
                        # Layer 2 defense: Skip entries that are actually other playlists/tabs rather than videos
                        if entry.get('_type') == 'playlist':
                            continue
                        video_id = entry.get('id')
                        video_url = entry.get('url') or entry.get('webpage_url') or f"https://www.youtube.com/watch?v={video_id}"
                        
                        # Filter Shorts out based on URL
                        if video_url and '/shorts/' in video_url:
                            continue
                            
                        valid_count += 1
                        if valid_count > channel.limit:
                            break
                            
                        if video_id and video_id not in archive_set:
                            new_videos.append((video_id, video_url))
            except Exception as e:
                sync_failed = True
                job_logger.error(f"Error scanning playlist for {channel.id}: {e}")

        # Download new videos one by one (only download up to the channel limit)
        if new_videos:
            videos_to_download = new_videos[:channel.limit]
            job_logger.info(f"Limiting downloads to the newest {len(videos_to_download)} new episodes (channel limit is {channel.limit}).")
            for video_id, video_url in videos_to_download:
                job_logger.info(f"Downloading video: {video_id} ({video_url})")
                
                ydl_opts = {
                    'cookiefile': get_valid_cookies_file(),
                    'download_archive': str(archive_file),
                    'format': 'bestaudio[ext=m4a]/bestaudio/best',
                    'postprocessors': [{
                        'key': 'FFmpegExtractAudio',
                        'preferredcodec': 'm4a',
                    }],
                    'writeinfojson': True,
                    'restrictfilenames': True,
                    'logger': YTDLPLogger(job_logger),
                    'progress_hooks': [ytdlp_progress_hook],
                    'outtmpl': str(download_dir / '%(id)s.%(ext)s'),
                    'postprocessor_args': {'ffmpeg': ['-threads', '1']},
                    'noprogress': True,
                    'quiet': True,
                    'no_warnings': True,
                    'proxy': settings.YTDLP_PROXY,
                }
                
                # Add SponsorBlock if enabled
                sb_val = channel.sponsorblock
                if sb_val:
                    if sb_val in (True, 'true', '1', 'yes', 'on'):
                        categories = ['sponsor', 'intro', 'outro', 'selfpromo', 'preview', 'filler', 'interaction', 'music_offtopic', 'hook']
                    elif isinstance(sb_val, str):
                        categories = [c.strip() for c in sb_val.split(',') if c.strip()]
                    else:
                        categories = ['sponsor']

                    ydl_opts['postprocessors'].append({
                        'key': 'SponsorBlock',
                        'categories': categories,
                        'when': 'after_filter',
                    })
                    ydl_opts['postprocessors'].append({
                        'key': 'ModifyChapters',
                        'remove_sponsor_segments': set(categories),
                    })

                ytdlp_progress_hook.last_percent = -20
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    try:
                        ydl.download([video_url])
                    except Exception as e:
                        sync_failed = True
                        job_logger.error(f"Error downloading {video_id}: {e}")
                    finally:
                        ytdlp_progress_hook.last_percent = -20
                        
        # Clean up AFTER download
        cleanup_old_episodes(download_dir, archive_file, channel.limit)
        cleanup_leftovers(download_dir)
        
        # Only mark the channel checked when the scan and all downloads succeeded.
        if not sync_failed:
            write_last_check(channel.id, current_time)
        else:
            job_logger.warning(f"Skipped updating last check for {channel.id} due to errors; will retry next sync.")
            
        job_logger.info(f"--- Finished processing: {channel.id} ---")
        
    job_logger.info("Sync complete.")
    gc.collect()
