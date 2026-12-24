import os
import datetime
import json
import requests
import xml.etree.ElementTree as ET
import logging
import gc
from pathlib import Path
from urllib.parse import quote
from podqueue.config import settings
from podqueue.utils.media import (
    rfc2822_format,
    format_duration,
    parse_upload_date,
    sanitize_title,
    strip_xml_control_chars,
    get_best_thumbnail,
    get_best_episode_thumbnail,
    extract_chapters,
    get_episode_sort_key,
    list_audio_files,
    get_audio_mime_type,
)

logger = logging.getLogger("podqueue")
job_logger = logging.getLogger("podqueue_job")


def _safe_timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def cache_artwork(channel_id: str, image_url: str) -> str:
    if not image_url:
        job_logger.warning(f"No image URL provided for {channel_id}.")
        return None

    artwork_filename = f"{channel_id}.jpg"
    local_artwork_path = settings.ARTWORK_DIR / artwork_filename
    public_artwork_url = f"{settings.BASE_URL}/artwork/{quote(artwork_filename)}"

    if not local_artwork_path.exists():
        job_logger.info(f"Downloading artwork for {channel_id}...")
        temp_path = local_artwork_path.with_suffix(f".tmp.{os.getpid()}")
        try:
            settings.ARTWORK_DIR.mkdir(parents=True, exist_ok=True)
            with requests.get(image_url, stream=True, timeout=15) as response:
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "")
                if content_type and not content_type.lower().startswith("image/"):
                    job_logger.warning(
                        f"Skipping non-image artwork for {channel_id} (Content-Type: {content_type})"
                    )
                    return None
                with open(temp_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
            temp_path.replace(local_artwork_path)
            temp_path = None
            job_logger.info(f"Successfully cached artwork for {channel_id}")
        except (requests.exceptions.RequestException, OSError) as e:
            job_logger.error(f"Error downloading artwork for {channel_id}: {e}")
            return None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    return public_artwork_url


def _add_basic_item_fields(item, feed_name: str, video_id: str, file_path: Path, file_url: str, mime_type: str):
    file_size = os.path.getsize(file_path)
    ET.SubElement(item, "title").text = sanitize_title(video_id)
    pub_date = datetime.datetime.fromtimestamp(os.path.getmtime(file_path), datetime.timezone.utc)
    ET.SubElement(item, "pubDate").text = rfc2822_format(pub_date)
    ET.SubElement(item, "guid", isPermaLink="false").text = f"podqueue:{feed_name}:{video_id}"
    ET.SubElement(item, "enclosure", url=file_url, length=str(file_size), type=mime_type)


def generate_rss(feed_name: str, podcast_dir: Path):
    job_logger.info(f"--- Processing feed for: {feed_name} ---")
    encoded_feed = quote(feed_name)
    channel_title = feed_name
    channel_desc = "A podcast stream of audio from the YouTube Channel"
    local_image_url = None
    local_artwork_path = settings.ARTWORK_DIR / f"{feed_name}.jpg"
    if local_artwork_path.exists():
        local_image_url = f"{settings.BASE_URL}/artwork/{quote(f'{feed_name}.jpg')}"

    # Discover audio files once and load each episode's .info.json once.
    raw_audio_files = list_audio_files(podcast_dir)
    audio_stems = {p.stem for p in raw_audio_files}

    episode_entries = []
    parsed_by_stem = {}
    for file_path in raw_audio_files:
        video_id = file_path.stem
        info_file_path = podcast_dir / f"{video_id}.info.json"
        episode_info = None
        if info_file_path.exists():
            try:
                with open(info_file_path, "r", encoding="utf-8") as f:
                    episode_info = json.load(f)
            except Exception as e:
                job_logger.error(f"Error reading episode info for {video_id}: {e}")
        parsed_by_stem[video_id] = episode_info
        sort_key = get_episode_sort_key(file_path, info=episode_info)
        episode_entries.append((sort_key, file_path, episode_info))

    episode_entries.sort(key=lambda entry: entry[0], reverse=True)

    # Look for channel info JSON: prefer non-episode info files, fall back to longest filename.
    all_info_files = list(podcast_dir.glob("*.info.json"))
    if all_info_files:
        channel_candidates = [p for p in all_info_files if p.name[:-10] not in audio_stems]
        pool = channel_candidates if channel_candidates else all_info_files
        pool.sort(key=lambda x: len(x.name), reverse=True)
        channel_info_file = pool[0]
        job_logger.info(f"Found channel info file: {channel_info_file.name}")

        try:
            stem = channel_info_file.name[:-10]
            if stem in parsed_by_stem and isinstance(parsed_by_stem[stem], dict):
                data = parsed_by_stem[stem]
            else:
                with open(channel_info_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
            channel_title = strip_xml_control_chars(data.get("channel") or feed_name)
            channel_desc = f"A podcast stream of audio from {channel_title}"

            if not local_image_url:
                image_to_download = get_best_thumbnail(data.get("thumbnails", []))
                if image_to_download:
                    local_image_url = cache_artwork(feed_name, image_to_download)
                else:
                    job_logger.info(f"No thumbnail found for {feed_name}")
        except Exception as e:
            job_logger.error(f"Error reading channel info JSON for {feed_name}: {e}")
    else:
        job_logger.info(f"No channel info file found for {feed_name}")

    # Create RSS XML
    ET.register_namespace("itunes", "http://www.itunes.com/dtds/podcast-1.0.dtd")
    ET.register_namespace("psc", "http://podlove.org/simple-chapters")

    rss = ET.Element("rss", version="2.0", attrib={
        "xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
        "xmlns:psc": "http://podlove.org/simple-chapters",
    })

    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = channel_title
    ET.SubElement(channel, "link").text = f"{settings.BASE_URL}/feeds/{encoded_feed}.xml"
    ET.SubElement(channel, "description").text = channel_desc
    ET.SubElement(channel, "language").text = "en-US"
    ET.SubElement(channel, "lastBuildDate").text = rfc2822_format(datetime.datetime.now(datetime.timezone.utc))
    ET.SubElement(channel, "itunes:author").text = channel_title

    if local_image_url:
        ET.SubElement(channel, "itunes:image", href=local_image_url)

    job_logger.info(f"Found {len(episode_entries)} audio files")

    for _sort_key, file_path, episode_info in episode_entries:
        filename = file_path.name
        file_url = f"{settings.BASE_URL}/downloads/{encoded_feed}/{quote(filename)}"
        file_size = os.path.getsize(file_path)
        mime_type = get_audio_mime_type(filename)
        video_id = file_path.stem

        item = ET.SubElement(channel, "item")

        if isinstance(episode_info, dict):
            try:
                episode_title = episode_info.get("title", video_id)
                ET.SubElement(item, "title").text = sanitize_title(episode_title)

                # Determine exact publication datetime: timestamp/release_timestamp -> upload_date -> file mtime
                ts = _safe_timestamp(episode_info.get("timestamp") or episode_info.get("release_timestamp"))
                pub_date = None
                if ts is not None:
                    try:
                        pub_date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
                    except (OSError, ValueError, OverflowError):
                        pub_date = None

                if not pub_date:
                    upload_date_str = episode_info.get("upload_date")
                    pub_date = parse_upload_date(upload_date_str) if upload_date_str else None

                if not pub_date:
                    pub_date = datetime.datetime.fromtimestamp(os.path.getmtime(file_path), datetime.timezone.utc)
                ET.SubElement(item, "pubDate").text = rfc2822_format(pub_date)
                ET.SubElement(item, "guid", isPermaLink="false").text = f"podqueue:{feed_name}:{video_id}"
                ET.SubElement(item, "enclosure", url=file_url, length=str(file_size), type=mime_type)

                description = strip_xml_control_chars(episode_info.get("description") or "")
                if description:
                    ET.SubElement(item, "description").text = description

                duration = episode_info.get("duration", 0)
                if duration:
                    ET.SubElement(item, "itunes:duration").text = format_duration(duration)

                thumbnails = episode_info.get("thumbnails", [])
                if thumbnails:
                    ep_thumb = get_best_episode_thumbnail(thumbnails)
                    if ep_thumb:
                        ET.SubElement(item, "itunes:image", href=ep_thumb)

                chapters = extract_chapters(episode_info)
                if chapters:
                    chapters_element = ET.SubElement(item, "psc:chapters", attrib={"version": "1.2"})
                    for ch in chapters:
                        ET.SubElement(
                            chapters_element,
                            "psc:chapter",
                            attrib={"start": ch["time"], "title": strip_xml_control_chars(ch["title"])},
                        )
            except Exception as e:
                job_logger.error(f"Error building RSS item for {video_id}: {e}")
                item.clear()
                _add_basic_item_fields(item, feed_name, video_id, file_path, file_url, mime_type)
        else:
            _add_basic_item_fields(item, feed_name, video_id, file_path, file_url, mime_type)

    settings.FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    output_path = settings.FEEDS_DIR / f"{feed_name}.xml"
    temp_output_path = output_path.with_suffix(f".tmp.{os.getpid()}")
    try:
        tree = ET.ElementTree(rss)
        tree.write(temp_output_path, encoding="utf-8", xml_declaration=True)
        temp_output_path.replace(output_path)
        temp_output_path = None
        job_logger.info(f"Generated RSS feed: {output_path}")
    finally:
        if temp_output_path is not None:
            try:
                temp_output_path.unlink(missing_ok=True)
            except OSError:
                pass


def run_rss_job():
    job_logger.info("Starting RSS feed generation...")
    if not settings.DOWNLOADS_DIR.exists():
        job_logger.info("Downloads directory does not exist. RSS generation complete.")
        return

    for name in os.listdir(settings.DOWNLOADS_DIR):
        podcast_dir = settings.DOWNLOADS_DIR / name
        if podcast_dir.is_dir():
            try:
                generate_rss(name, podcast_dir)
            except Exception as e:
                job_logger.error(f"Error generating RSS for {name}: {e}")

    job_logger.info("RSS feed generation complete.")
    gc.collect()
