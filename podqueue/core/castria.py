"""Castria ad-skip source for PodQueue.

A channel whose ``url`` starts with ``castria:`` is populated from the Castria
service (https://castria.app). For every new episode we download the publisher's
audio and *remove the ads* before publishing it through PodQueue's normal RSS
pipeline, so any podcast app (Overcast, Pocket Casts, Apple Podcasts, ...) plays
it ad-free.

Why we run Castria's own aligner instead of trusting ``adSegments``
------------------------------------------------------------------
Castria's ``GET /api/episodes/{id}`` returns ``adSegments`` (start/end seconds
plus a label such as ``pre_roll``/``sponsor_read``), but those timestamps are
measured against *Castria's* copy of the episode. Podcast hosts routinely do
**dynamic ad insertion**: the pre/mid/post-rolls your download receives can be
different and longer than the ones Castria saw (we observed a ~72s pre-roll on
the server vs ~160s in a real download of the same episode). Splicing at the
raw ``adSegments`` times therefore leaves ads behind.

Instead we ask the server for the episode's *show fingerprint*
(``GET /api/episodes/{id}/fingerprint`` -> a CFP1 blob) and hand it, together
with our local file, to Castria's own Rust->WASM alignment engine via
``tools/castria_align``. That reproduces exactly what the Castria client does
and yields the ad gaps for *our* file.

Channel URL forms
-----------------
- ``castria:<subscriptionId>``      e.g. ``castria:c7e1e018-6f86-4d53-94de-3c69990ccb7c``
- ``castria:<original feed url>``   matched against your Castria subscriptions
- ``castria:<show title>``          matched by title as a last resort
"""

import datetime
import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from podqueue.config import settings
from podqueue.core.channels import Channel
from podqueue.utils.castria_align import (
    AlignerError,
    chunk_count,
    exceeds_align_ceiling,
    run_aligner,
    run_aligner_chunked,
)
from podqueue.utils.media import (
    cut_audio_segments,
    get_audio_duration,
    get_audio_duration_seconds,
    merge_ranges,
    strip_html_tags,
)

logger = logging.getLogger("podqueue")
job_logger = logging.getLogger("podqueue_job")

CASTRIA_PREFIX = "castria:"
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# access tokens are keyed by (base_url, email) and reused for the process lifetime
_TOKEN_CACHE: Dict[str, str] = {}
_TOKEN_CACHE_LOCK = threading.Lock()


class CastriaError(RuntimeError):
    pass


class CastriaAuthError(CastriaError):
    pass


class CastriaApiError(CastriaError):
    pass


# --------------------------------------------------------------------------- #
# URL handling
# --------------------------------------------------------------------------- #

def is_castria_url(url: str) -> bool:
    """True when a channel url targets the Castria source."""
    return bool(url) and url.strip().lower().startswith(CASTRIA_PREFIX)


def parse_castria_target(url: str) -> Tuple[str, str]:
    """Split a ``castria:`` url into ``("id"|"url", value)``."""
    if not is_castria_url(url):
        raise ValueError("not a castria url")
    value = url.strip()[len(CASTRIA_PREFIX):].strip().lstrip("/").strip()
    if not value:
        raise ValueError("empty castria target (expected castria:<subscriptionId|feed url|title>)")
    if _UUID_RE.match(value):
        return ("id", value)
    return ("url", value)


# --------------------------------------------------------------------------- #
# Castria API client
# --------------------------------------------------------------------------- #

class CastriaClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        email: Optional[str] = None,
        password: Optional[str] = None,
        app_version: Optional[str] = None,
        session: Optional[requests.Session] = None,
    ):
        self.base_url = (base_url or settings.CASTRIA_BASE_URL).rstrip("/")
        self.email = email if email is not None else settings.CASTRIA_EMAIL
        self.password = password if password is not None else settings.CASTRIA_PASSWORD
        self.app_version = str(app_version or settings.CASTRIA_APP_VERSION)
        self.session = session or requests.Session()
        self._token: Optional[str] = None
        self._owns_session = session is None

    def close(self) -> None:
        if self._owns_session and self.session is not None:
            try:
                self.session.close()
            except Exception:
                pass

    def __enter__(self) -> "CastriaClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- auth --------------------------------------------------------------
    @property
    def _cache_key(self) -> str:
        return f"{self.base_url}|{self.email}"

    def _headers(self, auth: bool = True) -> Dict[str, str]:
        headers = {"Accept": "application/json", "X-App-Version": self.app_version}
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def login(self, force: bool = False) -> str:
        if not force and self._token:
            return self._token
        if not force:
            with _TOKEN_CACHE_LOCK:
                cached = _TOKEN_CACHE.get(self._cache_key)
            if cached:
                self._token = cached
                return self._token
        if not self.email or not self.password:
            raise CastriaAuthError("CASTRIA_EMAIL / CASTRIA_PASSWORD are not configured")

        try:
            resp = self.session.post(
                f"{self.base_url}/api/auth/login",
                json={"emailOrUsername": self.email, "password": self.password},
                headers={"Content-Type": "application/json", "Accept": "application/json", "X-App-Version": self.app_version},
                timeout=30,
            )
        except requests.RequestException as e:
            raise CastriaApiError(f"login request failed: {e}") from e

        if resp.status_code == 401:
            raise CastriaAuthError("Castria rejected the credentials (HTTP 401)")
        if resp.status_code >= 400:
            raise CastriaApiError(f"login failed: HTTP {resp.status_code} {resp.text[:200]}")

        try:
            data = resp.json()
        except ValueError as e:
            raise CastriaApiError("login returned non-JSON body") from e

        token = data.get("accessToken")
        if not token:
            raise CastriaAuthError("login response did not contain an accessToken")
        self._token = token
        with _TOKEN_CACHE_LOCK:
            _TOKEN_CACHE[self._cache_key] = token
        job_logger.info(f"Authenticated with Castria as {data.get('username') or self.email}")
        return token

    # -- generic GET -------------------------------------------------------
    def _get(self, path: str, params: Optional[dict] = None, timeout: int = 60) -> Optional[requests.Response]:
        self.login()
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        resp = self.session.get(url, params=params, headers=self._headers(), timeout=timeout)
        if resp.status_code == 401:
            self.login(force=True)
            resp = self.session.get(url, params=params, headers=self._headers(), timeout=timeout)
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise CastriaApiError(f"GET {path} -> HTTP {resp.status_code}: {resp.text[:200]}")
        return resp

    def _get_json(self, path: str, params: Optional[dict] = None, timeout: int = 60) -> Optional[Any]:
        resp = self._get(path, params=params, timeout=timeout)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError as e:
            raise CastriaApiError(f"GET {path} returned non-JSON body") from e

    # -- endpoints ---------------------------------------------------------
    def get_subscriptions(self) -> List[dict]:
        data = self._get_json("/api/subscriptions")
        return data if isinstance(data, list) else []

    def get_episodes(self, subscription_id: str, page_size: int = 20) -> List[dict]:
        data = self._get_json("/api/episodes", params={"subscriptionId": subscription_id, "pageSize": page_size})
        if isinstance(data, dict):
            return data.get("items") or []
        return data if isinstance(data, list) else []

    def get_episode(self, episode_id: str) -> Optional[dict]:
        data = self._get_json(f"/api/episodes/{episode_id}")
        return data if isinstance(data, dict) else None

    def get_fingerprint(self, episode_id: str) -> Optional[str]:
        data = self._get_json(f"/api/episodes/{episode_id}/fingerprint", timeout=120)
        if isinstance(data, dict):
            return data.get("showFingerprint") or data.get("showFingerprintB64")
        return None

    def get_skipplan(self, episode_id: str, file_hash: str, algo: int = 2) -> Optional[Any]:
        return self._get_json(
            f"/api/episodes/{episode_id}/showskip",
            params={"hash": file_hash, "algo": algo},
        )

    def resolve_subscription(self, kind: str, value: str) -> Optional[dict]:
        subs = self.get_subscriptions()
        value = (value or "").strip()
        if kind == "id":
            for sub in subs:
                if str(sub.get("id", "")).lower() == value.lower():
                    return sub
            return None
        # by original feed url first, then by title
        for sub in subs:
            if (sub.get("url") or "").strip() == value:
                return sub
        for sub in subs:
            if (sub.get("title") or "").strip().lower() == value.lower():
                return sub
        return None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _strip_html(text: str) -> str:
    return strip_html_tags(text)


def _parse_pubdate(value: Any) -> Optional[datetime.datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(float(value), datetime.timezone.utc)
        except (OSError, ValueError):
            return None
    text = str(value).strip()
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                parsed = datetime.datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _read_archive(archive_file: Path) -> set:
    ids = set()
    if not archive_file.exists():
        return ids
    try:
        with open(archive_file, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split(" ")
                # "youtube" lines are written by older cleanup_old_episodes calls.
                if len(parts) >= 2 and parts[0] in ("castria", "youtube"):
                    ids.add(parts[1])
    except OSError as e:
        job_logger.error(f"Error reading archive file: {e}")
    return ids


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk_size), b""):
            digest.update(block)
    return digest.hexdigest()


def _coerce_gaps(plan: Any) -> List[Tuple[float, float]]:
    """Tolerantly pull ``(start, end)`` seconds out of a /showskip response."""
    if not plan:
        return []
    gaps = None
    if isinstance(plan, dict):
        gaps = plan.get("gaps")
        if gaps is None and isinstance(plan.get("plan"), dict):
            gaps = plan["plan"].get("gaps")
    elif isinstance(plan, list):
        gaps = plan

    out: List[Tuple[float, float]] = []
    for gap in gaps or []:
        if isinstance(gap, dict):
            start, end = gap.get("start"), gap.get("end")
        elif isinstance(gap, (list, tuple)) and len(gap) >= 2:
            start, end = gap[0], gap[1]
        else:
            continue
        try:
            start, end = float(start), float(end)
        except (TypeError, ValueError):
            continue
        if end > start:
            out.append((start, end))
    return out


def _download_headers() -> Dict[str, str]:
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }


def _download_file(url: str, temp_path: Path, headers: Dict[str, str], max_retries: int = 5) -> bool:
    """Download ``url`` to ``temp_path`` with resume support (mirrors pawchive)."""
    attempt = 0
    while attempt < max_retries:
        attempt += 1
        downloaded_bytes = temp_path.stat().st_size if temp_path.exists() else 0

        headers_copy = dict(headers)
        if downloaded_bytes > 0:
            headers_copy["Range"] = f"bytes={downloaded_bytes}-"
            job_logger.info(f"Resuming download from byte {downloaded_bytes} (attempt {attempt}/{max_retries})...")
        else:
            job_logger.info(f"Starting download (attempt {attempt}/{max_retries})...")

        response = None
        try:
            response = requests.get(url, headers=headers_copy, stream=True, timeout=30)
            if downloaded_bytes > 0:
                if response.status_code == 200:
                    job_logger.warning("Server returned 200 for a Range request; restarting from byte 0.")
                    temp_path.unlink(missing_ok=True)
                    downloaded_bytes = 0
                elif response.status_code != 206:
                    job_logger.warning(f"Server rejected Range request with {response.status_code}; restarting.")
                    temp_path.unlink(missing_ok=True)
                    downloaded_bytes = 0
                    response.close()
                    response = requests.get(url, headers=headers, stream=True, timeout=30)

            response.raise_for_status()

            mode = "ab" if (downloaded_bytes > 0 and response.status_code == 206) else "wb"
            with open(temp_path, mode) as fh:
                for chunk in response.iter_content(chunk_size=65536):
                    if chunk:
                        fh.write(chunk)
            return True
        except requests.RequestException as e:
            job_logger.warning(f"Download attempt {attempt} failed: {e}")
            if attempt >= max_retries:
                return False
            time.sleep(min(30, 2 ** attempt))
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
    return False


def _episode_ready(episode: dict) -> bool:
    """Whether Castria has enough data for us to remove ads."""
    if episode.get("showFingerprintAvailable"):
        return True
    return str(episode.get("adStatus") or "").lower() == "completed"


def _resolve_gaps(
    client: CastriaClient,
    episode: dict,
    audio_path: Path,
    duration: Optional[float] = None,
) -> Tuple[List[Tuple[float, float]], str, Dict[str, Any]]:
    """Return ``(gaps, source, meta)`` where source is one of
    ``skipplan|alignment|adSegments|too-long|failed|none``.

    ``failed`` means alignment was attempted but did not succeed (e.g. the
    engine timed out); ``too-long`` means the episode is past the engine's
    single-pass ceiling *and* chunked alignment is turned off; ``none`` means
    genuinely no ads were found. ``meta`` carries diagnostics (how many
    alignment chunks were used, when relevant)."""
    ep_id = episode.get("id")
    alignment_failed = False
    meta: Dict[str, Any] = {}

    # 1. free exact hit from the crowd skip-map cache, keyed by our file hash.
    #    It has no duration limit, so it is worth trying even for long episodes.
    try:
        file_hash = _sha256_file(audio_path)
        plan = client.get_skipplan(ep_id, file_hash)
        gaps = _coerce_gaps(plan)
        if gaps:
            job_logger.info(f"[{ep_id}] Using cached skip-map ({len(gaps)} gap(s))")
            return gaps, "skipplan", meta
    except CastriaError as e:
        job_logger.warning(f"[{ep_id}] skip-map lookup failed: {e}")

    # 2. run Castria's own aligner against the show fingerprint. The engine caps
    #    a single fingerprint session at 7200s of decoded audio ("bug-543"), so
    #    longer files are split into chunks and the gaps stitched back together.
    if duration is None:
        duration = get_audio_duration_seconds(audio_path)
    too_long = exceeds_align_ceiling(duration)
    if settings.CASTRIA_ALIGN_ENABLED and episode.get("showFingerprintAvailable"):
        if too_long and not settings.CASTRIA_ALIGN_CHUNKING_ENABLED:
            job_logger.warning(
                f"[{ep_id}] Episode is {duration:.0f}s, past Castria's "
                f"{settings.CASTRIA_MAX_ALIGN_DURATION_SECONDS}s single-pass alignment "
                '(engine "bug-543" guard) and chunked alignment is disabled; '
                "skipping the aligner."
            )
        else:
            chunks = chunk_count(duration)
            meta["alignChunks"] = chunks
            try:
                fingerprint = client.get_fingerprint(ep_id)
                if fingerprint:
                    if chunks > 1:
                        gaps = run_aligner_chunked(audio_path, fingerprint, duration=duration)
                    else:
                        gaps = run_aligner(audio_path, fingerprint, duration=duration)
                    job_logger.info(
                        f"[{ep_id}] Alignment produced {len(gaps)} gap(s)"
                        + (f" (in {chunks} chunks)" if chunks > 1 else "")
                    )
                    return gaps, "alignment", meta
                alignment_failed = True
                job_logger.warning(f"[{ep_id}] server reported a fingerprint but none was returned")
            except (AlignerError, CastriaError) as e:
                alignment_failed = True
                job_logger.warning(f"[{ep_id}] Alignment failed: {e}")

    # 3. optional, inaccurate fallback
    if settings.CASTRIA_ALLOW_TIMESTAMP_FALLBACK:
        try:
            detail = client.get_episode(ep_id) or {}
            segments = detail.get("adSegments") or []
            gaps = [
                (float(s["startSeconds"]), float(s["endSeconds"]))
                for s in segments
                if float(s.get("endSeconds", 0)) > float(s.get("startSeconds", 0))
            ]
            if gaps:
                job_logger.warning(f"[{ep_id}] Falling back to raw adSegments ({len(gaps)} gap(s)); these may be off.")
                return gaps, "adSegments", meta
        except CastriaError as e:
            job_logger.warning(f"[{ep_id}] adSegments fallback failed: {e}")

    if too_long and not settings.CASTRIA_ALIGN_CHUNKING_ENABLED:
        return [], "too-long", meta
    return [], ("failed" if alignment_failed else "none"), meta


def _write_info_json(
    download_dir: Path,
    episode: dict,
    channel: Channel,
    duration: int,
    gaps: List[Tuple[float, float]],
    source: str,
    removed_seconds: float,
    original_bytes: int,
    align_chunks: Optional[int] = None,
) -> None:
    ep_id = episode["id"]
    pub = _parse_pubdate(episode.get("pubDate"))
    description = _strip_html(episode.get("description") or "") or (episode.get("episodeSummary") or "")
    image = episode.get("subscriptionImageUrl") or ""

    castria_meta: Dict[str, Any] = {
        "episodeId": ep_id,
        "subscriptionId": episode.get("subscriptionId"),
        "audioUrl": episode.get("audioUrl"),
        "adSource": source,
        "adRanges": [[round(s, 2), round(e, 2)] for s, e in gaps],
        "removedSeconds": round(removed_seconds, 2),
        "originalBytes": original_bytes,
    }
    if align_chunks:
        castria_meta["alignChunks"] = align_chunks

    data: Dict[str, Any] = {
        "id": ep_id,
        "title": episode.get("title") or f"Episode {ep_id}",
        "description": description,
        "duration": duration,
        "channel": episode.get("subscriptionTitle") or channel.id,
        "castria": castria_meta,
    }
    if pub:
        data["upload_date"] = pub.strftime("%Y%m%d")
        data["timestamp"] = int(pub.timestamp())
    if image:
        data["thumbnails"] = [{"url": image, "width": 1400, "height": 1400}]

    with open(download_dir / f"{ep_id}.info.json", "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)


def _is_same_origin(url: str, base_url: str) -> bool:
    u = urlparse(url)
    b = urlparse(base_url)
    return bool(u.scheme and u.netloc) and (u.scheme.lower(), u.netloc.lower()) == (b.scheme.lower(), b.netloc.lower())


def _cache_channel_artwork(channel_id: str, subscription: dict, client: CastriaClient) -> None:
    url = subscription.get("imageUrl") or ""
    if not url:
        return
    if url.startswith("/"):
        url = f"{client.base_url}{url}"
    out = settings.ARTWORK_DIR / f"{channel_id}.jpg"
    if out.exists():
        return
    headers = client._headers(auth=_is_same_origin(url, client.base_url))
    resp = None
    temp_out = None
    try:
        resp = client.session.get(url, headers=headers, timeout=30)
        if resp.status_code == 200 and resp.content:
            settings.ARTWORK_DIR.mkdir(parents=True, exist_ok=True)
            temp_out = out.with_suffix(f".tmp.{os.getpid()}")
            temp_out.write_bytes(resp.content)
            temp_out.replace(out)
            temp_out = None
            job_logger.info(f"Cached Castria artwork for {channel_id}")
        else:
            job_logger.warning(f"Could not fetch artwork for {channel_id}: HTTP {resp.status_code}")
    except (requests.RequestException, OSError) as e:
        job_logger.warning(f"Could not fetch artwork for {channel_id}: {e}")
    finally:
        if temp_out is not None:
            try:
                temp_out.unlink(missing_ok=True)
            except OSError:
                pass
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def _process_episode(client: CastriaClient, channel: Channel, episode: dict, download_dir: Path, archive_file: Path) -> bool:
    ep_id = episode["id"]
    temp_path = download_dir / f"{ep_id}.temp.mp3"
    work_path = download_dir / f"{ep_id}.work.mp3"
    dest_path = download_dir / f"{ep_id}.mp3"
    cut_path = download_dir / f"{ep_id}.cut.mp3"
    info_path = download_dir / f"{ep_id}.info.json"

    try:
        if not _episode_ready(episode):
            job_logger.info(f"[{ep_id}] Castria has not finished analysing this episode yet; will retry next run.")
            return True

        # If a prior run aborted mid-processing, dest_path may exist without info.json.
        # Recover it into temp_path so _download_file can resume or verify it.
        if dest_path.exists() and not info_path.exists():
            job_logger.warning(
                f"[{ep_id}] Found existing audio without info.json (aborted prior run); resuming download to verify."
            )
            dest_path.replace(temp_path)

        job_logger.info(f"[{ep_id}] Downloading '{episode.get('title')}'...")
        if not _download_file(episode["audioUrl"], temp_path, _download_headers()):
            job_logger.error(f"[{ep_id}] Download failed")
            return False
        temp_path.replace(work_path)
        original_bytes = work_path.stat().st_size

        # Probe source audio duration once and reuse across gap resolution & cutting.
        work_duration = get_audio_duration_seconds(work_path)
        gaps, source, meta = _resolve_gaps(client, episode, work_path, duration=work_duration)
        removed_seconds = 0.0
        final_audio = work_path
        if gaps:
            removed_seconds = sum(e - s for s, e in merge_ranges(gaps, work_duration))
            job_logger.info(
                f"[{ep_id}] Removing {len(gaps)} ad range(s) (~{removed_seconds:.0f}s) via {source}"
            )
            if cut_audio_segments(work_path, cut_path, gaps, duration=work_duration):
                final_audio = cut_path
            else:
                if cut_path.exists():
                    cut_path.unlink()
                job_logger.warning(f"[{ep_id}] Ad removal produced no output; keeping original audio")
        elif source == "failed":
            job_logger.warning(
                f"[{ep_id}] Could not determine ad ranges; publishing unchanged (ads may still be present)"
            )
        elif source == "too-long":
            job_logger.warning(
                f"[{ep_id}] Episode is too long for Castria's aligner; publishing unchanged (ads will remain)"
            )
        else:
            job_logger.info(f"[{ep_id}] No ad gaps found ({source}); publishing unchanged")

        duration = get_audio_duration(final_audio) if final_audio != work_path else int(work_duration)
        _write_info_json(
            download_dir, episode, channel, duration, gaps, source,
            removed_seconds, original_bytes, align_chunks=meta.get("alignChunks"),
        )

        final_audio.replace(dest_path)
        if work_path.exists() and work_path != dest_path:
            work_path.unlink(missing_ok=True)

        with open(archive_file, "a", encoding="utf-8") as fh:
            fh.write(f"castria {ep_id}\n")

        job_logger.info(f"[{ep_id}] Done -> {dest_path.name} ({duration}s, -{removed_seconds:.0f}s ads)")
        return True
    except Exception as e:  # noqa: BLE001 - one bad episode must not abort the run
        job_logger.error(f"Error processing Castria episode {ep_id}: {e}")
        for path in (temp_path, work_path, cut_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _episode_sort_ts(episode: dict) -> float:
    parsed = _parse_pubdate(episode.get("pubDate"))
    return parsed.timestamp() if parsed is not None else 0.0


def run_castria_download(channel: Channel, force: bool = False) -> None:
    """Sync one ``castria:`` channel into PodQueue's downloads/feeds."""
    from podqueue.core.downloader import cleanup_old_episodes, cleanup_leftovers, is_check_due, write_last_check

    job_logger.info(f"Starting Castria podcast sync for {channel.id}...")

    if not settings.CASTRIA_EMAIL or not settings.CASTRIA_PASSWORD:
        job_logger.error(
            "CASTRIA_EMAIL/CASTRIA_PASSWORD are not set; cannot sync Castria channel. "
            "Add them to .env (see .env.example) and restart."
        )
        return

    # interval check (shared across sources)
    current_time = int(time.time())
    if not is_check_due(channel, current_time, force=force):
        return

    download_dir = settings.DOWNLOADS_DIR / channel.id
    download_dir.mkdir(parents=True, exist_ok=True)
    archive_file = download_dir / "archive.txt"
    cleanup_leftovers(download_dir)
    cleanup_old_episodes(download_dir, archive_file, channel.limit, archive_prefix="castria")
    archive_set = _read_archive(archive_file)

    failed_episodes = False
    client = CastriaClient()
    try:
        try:
            kind, value = parse_castria_target(channel.url)
            subscription = client.resolve_subscription(kind, value)
        except ValueError as e:
            job_logger.error(f"Invalid Castria channel url '{channel.url}': {e}")
            return
        except CastriaError as e:
            job_logger.error(f"Castria auth/API error for {channel.id}: {e}")
            return

        if not subscription:
            job_logger.error(
                f"No Castria subscription matched '{channel.url}' for {channel.id}. "
                "Add the show in the Castria app first."
            )
            return

        job_logger.info(f"Castria channel {channel.id} -> '{subscription.get('title')}' ({subscription.get('id')})")
        _cache_channel_artwork(channel.id, subscription, client)

        try:
            episodes = client.get_episodes(subscription["id"], page_size=max(20, channel.limit * 5))
        except CastriaError as e:
            job_logger.error(f"Could not list episodes for {subscription.get('id')}: {e}")
            return

        episodes.sort(key=_episode_sort_ts, reverse=True)

        def _is_episode_done(ep_id: str) -> bool:
            if not ep_id:
                return False
            if ep_id in archive_set:
                return True
            return (download_dir / f"{ep_id}.mp3").exists() and (download_dir / f"{ep_id}.info.json").exists()

        # Only consider the newest channel.limit episodes so older items aren't
        # downloaded/aligned only to be immediately pruned.
        pending = [
            e for e in episodes[:channel.limit]
            if not _is_episode_done(e.get("id"))
        ]

        if pending:
            job_logger.info(f"Found {len(pending)} new episode(s) to process (limit {channel.limit}).")
            for episode in pending:
                if not _process_episode(client, channel, episode, download_dir, archive_file):
                    failed_episodes = True
        else:
            job_logger.info("No new Castria episodes.")
    finally:
        if hasattr(client, "close"):
            client.close()

    cleanup_leftovers(download_dir)
    cleanup_old_episodes(download_dir, archive_file, channel.limit, archive_prefix="castria")

    if not failed_episodes:
        write_last_check(channel.id, current_time)
    else:
        job_logger.warning(f"Skipped updating last check for {channel.id} due to failed episode(s); will retry next sync.")

    job_logger.info(f"Finished Castria sync for {channel.id}.")
