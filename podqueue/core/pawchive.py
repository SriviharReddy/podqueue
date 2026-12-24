import sys
import os
import subprocess
import json
import logging
import time
import re
import html
import shutil
import requests
from pathlib import Path
from urllib.parse import urlparse
from podqueue.config import settings
from podqueue.core.channels import Channel
from podqueue.utils.media import strip_html_tags

logger = logging.getLogger("podqueue")
job_logger = logging.getLogger("podqueue_job")

# Pawchive's file host (file.pawchive.pw) enforces its own bot policy: requests
# must use an identifiable user agent, stay under 1 request/second, and must NOT
# pretend to be a browser ("pretending to be a browser will result in a block").
# Violations return 403 with a plain-text explanation.
_last_pawchive_request = 0.0

def _pawchive_throttle():
    """Rate-limit file requests to stay within pawchive's 1 request/second policy."""
    global _last_pawchive_request
    now = time.monotonic()
    wait = 1.1 - (now - _last_pawchive_request)
    if wait > 0:
        time.sleep(wait)
    _last_pawchive_request = time.monotonic()

def is_pawchive_url(url: str) -> bool:
    return "pawchive." in url.lower()

_JSON_VALUE_STARTS = '[{"-0123456789tfn'

def _iter_json_documents(text: str):
    """Yield every JSON value in gallery-dl's stdout, skipping non-JSON noise.

    gallery-dl pretty-prints its --dump-json output across many lines, so
    decoding line by line yields nothing; decoding the whole text is required.
    """
    decoder = json.JSONDecoder()
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index] not in _JSON_VALUE_STARTS:
            index += 1
        if index >= length:
            return
        try:
            value, index = decoder.raw_decode(text, index)
        except ValueError:
            newline = text.find("\n", index)
            if newline == -1:
                return
            index = newline + 1
            continue
        yield value

def _is_item(value) -> bool:
    """True for gallery-dl's [type_code, ...metadata] tuples."""
    return isinstance(value, list) and any(isinstance(part, dict) for part in value[1:3])

def _iter_items(document):
    """Flatten a decoded document down to gallery-dl item tuples."""
    if isinstance(document, dict):
        yield document
    elif _is_item(document):
        yield document
    elif isinstance(document, list):
        for element in document:
            yield from _iter_items(element)

def _extract_metadata(item):
    if isinstance(item, dict):
        return item
    if isinstance(item, list):
        for part in item[1:3]:
            if isinstance(part, dict):
                return part
    return None

def run_pawchive_download(channel: Channel, force: bool = False):
    from podqueue.core.downloader import cleanup_old_episodes, cleanup_leftovers, is_check_due, write_last_check
    job_logger.info(f"Starting Pawchive podcast sync for {channel.id}...")
    failed_downloads = False
    
    # Check interval
    current_time = int(time.time())
    if not is_check_due(channel, current_time, force=force):
        return

    download_dir = settings.DOWNLOADS_DIR / channel.id
    download_dir.mkdir(parents=True, exist_ok=True)
    archive_file = download_dir / "archive.txt"
    cleanup_leftovers(download_dir)
    cleanup_old_episodes(download_dir, archive_file, channel.limit, archive_prefix="pawchive")

    # Build archive set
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

    # Resolve gallery-dl path dynamically
    gallery_dl_path = shutil.which("gallery-dl")
    if not gallery_dl_path:
        python_bin_dir = Path(sys.executable).parent
        for candidate in ["gallery-dl.exe", "gallery-dl"]:
            p = python_bin_dir / candidate
            if p.exists():
                gallery_dl_path = str(p)
                break
    if not gallery_dl_path:
        gallery_dl_path = "gallery-dl"
    # Normalize the URL for gallery-dl's pawchive extractor
    target_url = channel.url.strip().rstrip('/')
    for suffix in ['/videos', '/posts', '/files', '/photos']:
        if target_url.endswith(suffix):
            target_url = target_url[:-len(suffix)]
            break

    job_logger.info(f"Running gallery-dl metadata scan for {target_url}...")
    cmd = [
        str(gallery_dl_path),
        "--dump-json",
        "--range", f"1-{max(10, channel.limit * 2)}",
        target_url
    ]
    
    # Apply proxy if configured
    if settings.YTDLP_PROXY:
        cmd.extend(["--proxy", settings.YTDLP_PROXY])

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=300,
        )
        if result.returncode != 0:
            job_logger.error(f"gallery-dl failed with code {result.returncode}: {result.stderr}")
            return
        
        # gallery-dl's --dump-json writes a single pretty-printed JSON document
        # (indent=2), not JSON Lines, so it has to be decoded as a whole.
        posts_metadata = {}
        for doc in _iter_json_documents(result.stdout):
            for item in _iter_items(doc):
                meta = _extract_metadata(item)
                if meta:
                    post_id = meta.get("id")
                    if post_id is not None and str(post_id) != "":
                        posts_metadata[str(post_id)] = meta
        if not posts_metadata:
            job_logger.warning(
                f"gallery-dl returned no posts for {target_url} "
                f"({len(result.stdout)} bytes of stdout) - upstream may have changed its output format."
            )
    except subprocess.TimeoutExpired:
        job_logger.error(f"gallery-dl timed out after 300s for {target_url}")
        return
    except Exception as e:
        job_logger.error(f"Error executing gallery-dl: {e}")
        return

    parsed_origin = urlparse(target_url)
    icon_origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}" if parsed_origin.scheme and parsed_origin.netloc else "https://pawchive.st"

    # Download new posts
    new_posts = []
    for post_id, meta in sorted(posts_metadata.items(), key=lambda x: str(x[1].get("date") or ""), reverse=True):
        if post_id not in archive_set:
            attachments = meta.get("attachments", [])
            audio_url = None
            audio_name = None
            audio_ext = "mp3"
            allowed_exts = {"mp3", "m4a", "wav", "flac", "ogg", "opus"}
            for att in attachments:
                ext = (att.get("extension") or "").lower()
                url_clean = (att.get("url") or "").split("?")[0].lower()
                for candidate_ext in allowed_exts:
                    if ext == candidate_ext or url_clean.endswith(f".{candidate_ext}"):
                        audio_url = att.get("url")
                        audio_ext = candidate_ext
                        audio_name = att.get("name") or f"{post_id}.{audio_ext}"
                        break
                if audio_url:
                    break
            if audio_url:
                new_posts.append((post_id, audio_url, audio_name, audio_ext, meta))

    if new_posts:
        posts_to_download = new_posts[:channel.limit]
        job_logger.info(f"Found {len(new_posts)} new posts. Downloading the newest {len(posts_to_download)} (limit {channel.limit}).")
        
        proxies = None
        if settings.YTDLP_PROXY:
            proxies = {"http": settings.YTDLP_PROXY, "https": settings.YTDLP_PROXY}

        headers = {
            "User-Agent": f"PodQueue/1.0 (podcast RSS server; +{settings.BASE_URL})"
        }

        for post_id, audio_url, audio_name, audio_ext, meta in posts_to_download:
            dest_path = download_dir / f"{post_id}.{audio_ext}"
            temp_path = download_dir / f"{post_id}.temp.{audio_ext}"
            try:
                job_logger.info(f"Downloading Pawchive file: {audio_name} ({audio_url})")
                
                max_retries = 5
                attempt = 0
                success = False
                
                while attempt < max_retries and not success:
                    attempt += 1
                    downloaded_bytes = 0
                    if temp_path.exists():
                        downloaded_bytes = temp_path.stat().st_size
                    
                    headers_copy = headers.copy()
                    if downloaded_bytes > 0:
                        headers_copy["Range"] = f"bytes={downloaded_bytes}-"
                        job_logger.info(f"Resuming download from byte {downloaded_bytes} (attempt {attempt}/{max_retries})...")
                    else:
                        job_logger.info(f"Starting fresh download (attempt {attempt}/{max_retries})...")
                        
                    response = None
                    try:
                        _pawchive_throttle()
                        response = requests.get(audio_url, headers=headers_copy, proxies=proxies, stream=True, timeout=30)
                        
                        if downloaded_bytes > 0:
                            if response.status_code == 200:
                                job_logger.warning("Server returned 200 OK for Range request. Restarting download from byte 0...")
                                temp_path.unlink(missing_ok=True)
                                downloaded_bytes = 0
                            elif response.status_code != 206:
                                job_logger.warning(f"Server rejected Range request with code {response.status_code}. Restarting download...")
                                temp_path.unlink(missing_ok=True)
                                downloaded_bytes = 0
                                response.close()
                                _pawchive_throttle()
                                response = requests.get(audio_url, headers=headers, proxies=proxies, stream=True, timeout=30)
                        
                        response.raise_for_status()
                        
                        mode = "ab" if (downloaded_bytes > 0 and response.status_code == 206) else "wb"
                        with open(temp_path, mode) as f:
                            for chunk in response.iter_content(chunk_size=16384):
                                if chunk:
                                    f.write(chunk)
                                    
                        success = True
                    except requests.RequestException as e:
                        job_logger.warning(f"Download attempt {attempt} failed: {e}")
                        if attempt >= max_retries:
                            raise
                        else:
                            sleep_time = min(30, 2 ** attempt)
                            job_logger.info(f"Sleeping {sleep_time} seconds before retry...")
                            time.sleep(sleep_time)
                    finally:
                        if response is not None:
                            try:
                                response.close()
                            except Exception:
                                pass
                            
                if temp_path.exists() and success:
                    temp_path.replace(dest_path)
                        
                    # Extract actual duration using ffprobe
                    from podqueue.utils.media import get_audio_duration
                    duration = get_audio_duration(dest_path)

                    # Write info.json
                    info_path = download_dir / f"{post_id}.info.json"
                    raw_date = str(meta.get("date") or "").split(" ")[0].replace("-", "")
                    user_profile = meta.get("user_profile") if isinstance(meta.get("user_profile"), dict) else {}
                    artist_name = user_profile.get("name") or meta.get("username") or channel.id
                    avatar_url = f"{icon_origin}/icons/patreon/{meta.get('user')}" if meta.get("user") else ""
                    
                    info_data = {
                        "id": post_id,
                        "title": meta.get("title") or f"Post {post_id}",
                        "upload_date": raw_date,
                        "description": strip_html_tags(meta.get("content") or ""),
                        "duration": duration,
                        "channel": artist_name,
                        "thumbnails": [{"url": avatar_url, "width": 400, "height": 400}] if avatar_url else []
                    }
                    
                    with open(info_path, "w", encoding="utf-8") as f:
                        json.dump(info_data, f, indent=2)
                        
                    # Write to archive
                    with open(archive_file, "a", encoding="utf-8") as f:
                        f.write(f"pawchive {post_id}\n")
                        
                    job_logger.info(f"Successfully processed post: {post_id}")
            except Exception as e:
                job_logger.error(f"Error downloading post {post_id}: {e}")
                failed_downloads = True
                if temp_path.exists():
                    temp_path.unlink()

    cleanup_leftovers(download_dir)
    cleanup_old_episodes(download_dir, archive_file, channel.limit, archive_prefix="pawchive")

    # Only mark the channel as checked when every download succeeded; otherwise
    # retry on the next sync cycle instead of waiting a full check interval.
    if not failed_downloads:
        write_last_check(channel.id, current_time)
    else:
        job_logger.warning(f"Skipped updating last check for {channel.id} due to failed downloads; will retry next sync.")

    job_logger.info(f"Finished Pawchive sync for {channel.id}.")
