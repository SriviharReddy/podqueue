"""Regression tests for security, reliability, and performance improvements."""

import io
import json
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from podqueue.config import settings
from podqueue.core.channels import Channel, is_valid_channel_id, safe_child_path


# --------------------------------------------------------------------------- #
# Security: channel ID validation, path traversal, login rate limiting, uploads
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad_id", ["../evil", "a/b", "a\\b", "foo bar", "foo;rm", "..", "."])
def test_channel_id_rejects_unsafe_values(bad_id):
    assert is_valid_channel_id(bad_id) is False
    with pytest.raises(ValidationError):
        Channel(id=bad_id, url="https://example.com")


def test_safe_child_path_blocks_escape(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    assert safe_child_path(base, "ok_name") == (base / "ok_name").resolve()
    with pytest.raises(ValueError):
        safe_child_path(base, "../outside")
    with pytest.raises(ValueError):
        safe_child_path(base, ".")


@pytest.mark.asyncio
async def test_api_channel_endpoints_reject_traversal_ids():
    from podqueue.api.channels import ChannelUpdate, edit_channel, remove_channel_api

    req = MagicMock()
    req.session = {"authenticated": True}

    with pytest.raises(HTTPException) as exc:
        await edit_channel(req, "../evil", ChannelUpdate(limit=2))
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await remove_channel_api(req, "../evil")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_artwork_upload_handles_none_content_type_and_size_limit(tmp_path):
    from podqueue.api.channels import MAX_ARTWORK_BYTES, upload_channel_artwork

    req = MagicMock()
    req.session = {"authenticated": True}
    chan = Channel(id="ArtTest", url="https://example.com")

    none_ct_file = MagicMock()
    none_ct_file.content_type = None
    none_ct_file.file = io.BytesIO(b"abc")

    with patch("podqueue.api.channels.load_channels", return_value=[chan]), \
         patch.object(settings, "ARTWORK_DIR", tmp_path):
        with pytest.raises(HTTPException) as exc:
            await upload_channel_artwork(req, "ArtTest", none_ct_file)
        assert exc.value.status_code == 400

        oversized = MagicMock()
        oversized.content_type = "image/jpeg"
        oversized.file = io.BytesIO(b"\x00" * (MAX_ARTWORK_BYTES + 1))
        with pytest.raises(HTTPException) as exc2:
            await upload_channel_artwork(req, "ArtTest", oversized)
        assert exc2.value.status_code == 400
        assert not (tmp_path / "ArtTest.jpg").exists()


@pytest.mark.asyncio
async def test_login_rate_limiting():
    from podqueue.api import auth

    with auth._login_lock:
        auth._login_failures.clear()

    req = MagicMock()
    req.session = {}
    req.client = MagicMock(host="127.0.0.99")

    with patch.object(settings, "ADMIN_PASSWORD", "super-secret"):
        for _ in range(auth._LOGIN_MAX_ATTEMPTS):
            with pytest.raises(HTTPException) as exc:
                await auth.login(req, auth.LoginRequest(password="wrong"))
            assert exc.value.status_code == 401

        with pytest.raises(HTTPException) as exc_limited:
            await auth.login(req, auth.LoginRequest(password="super-secret"))
        assert exc_limited.value.status_code == 429

    with auth._login_lock:
        auth._login_failures.clear()


# --------------------------------------------------------------------------- #
# Security: Castria token isolation on third-party artwork URLs
# --------------------------------------------------------------------------- #


def test_castria_artwork_does_not_leak_bearer_token_to_external_host(tmp_path):
    from podqueue.core.castria import CastriaClient, _cache_channel_artwork

    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200, content=b"img-bytes")
    mock_session.get.return_value = mock_resp

    client = CastriaClient(base_url="https://castria.app", session=mock_session)
    client._token = "secret-bearer-token"

    with patch.object(settings, "ARTWORK_DIR", tmp_path):
        _cache_channel_artwork(
            "ExtShow",
            {"imageUrl": "https://cdn.thirdparty.example/art.jpg"},
            client,
        )

    sent_headers = mock_session.get.call_args.kwargs["headers"]
    assert "Authorization" not in sent_headers
    assert (tmp_path / "ExtShow.jpg").read_bytes() == b"img-bytes"
    mock_resp.close.assert_called_once()


def test_castria_artwork_sends_bearer_token_to_same_origin(tmp_path):
    from podqueue.core.castria import CastriaClient, _cache_channel_artwork

    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200, content=b"img-bytes")
    mock_session.get.return_value = mock_resp

    client = CastriaClient(base_url="https://castria.app", session=mock_session)
    client._token = "secret-bearer-token"

    with patch.object(settings, "ARTWORK_DIR", tmp_path):
        _cache_channel_artwork("SameShow", {"imageUrl": "/api/shows/1/art.jpg"}, client)

    sent_headers = mock_session.get.call_args.kwargs["headers"]
    assert sent_headers["Authorization"] == "Bearer secret-bearer-token"


# --------------------------------------------------------------------------- #
# Media utils & RSS hardening
# --------------------------------------------------------------------------- #


def test_media_none_guards_and_negative_clamping():
    from podqueue.utils.media import (
        extract_chapters,
        format_duration,
        get_best_episode_thumbnail,
        get_best_thumbnail,
        merge_ranges,
    )

    thumbs = [
        {"url": "https://img/none", "width": None, "height": None},
        {"url": "https://img/ok", "width": 640, "height": 480},
    ]
    assert get_best_thumbnail(thumbs) == "https://img/ok"
    assert get_best_episode_thumbnail(thumbs) == "https://img/ok"

    chapters = extract_chapters({
        "chapters": [
            {"start_time": 0, "title": None},
            {"start_time": "bad", "title": "Skip"},
            {"start_time": 12, "title": "Good\x00Title"},
        ]
    })
    assert chapters == [
        {"time": "00:00:00", "title": "Chapter"},
        {"time": "00:00:12", "title": "GoodTitle"},
    ]

    assert format_duration(-5) == "00:00:00"
    assert merge_ranges([(-10, 5), (-20, -1)], duration=None) == [(0.0, 5.0)]


def test_media_subprocess_timeouts():
    from podqueue.utils.media import cut_audio_segments, get_audio_duration_seconds

    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 60)):
        assert get_audio_duration_seconds(Path("ep.mp3")) == 0.0

    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1800)):
        assert cut_audio_segments(Path("a.mp3"), Path("b.mp3"), [(0, 10)], duration=60.0) is False


def test_rss_supports_all_formats_encodes_urls_strips_xml_controls_and_reads_json_once(tmp_path):
    from podqueue.core.rss import generate_rss

    downloads_dir = tmp_path / "downloads"
    feeds_dir = tmp_path / "feeds"
    artwork_dir = tmp_path / "artwork"
    for d in (downloads_dir, feeds_dir, artwork_dir):
        d.mkdir()

    feed_dir = downloads_dir / "MultiFmt"
    feed_dir.mkdir()
    (feed_dir / "ep #1.opus").write_bytes(b"opus-bytes")
    (feed_dir / "ep #1.info.json").write_text(json.dumps({
        "id": "ep #1",
        "title": "Opus\x00 Ep",
        "description": "Hello\x0bWorld\x1f!",
        "timestamp": 1784573130,
        "chapters": [{"start_time": 0, "title": "Intro\x08"}],
    }), encoding="utf-8")

    # Older episode same day with earlier timestamp must sort after newer one
    (feed_dir / "ep_early.flac").write_bytes(b"flac-bytes")
    (feed_dir / "ep_early.info.json").write_text(json.dumps({
        "id": "ep_early",
        "title": "Earlier Ep",
        "timestamp": 1784570000,
    }), encoding="utf-8")

    open_calls = []
    real_open = open

    def tracking_open(path, *args, **kwargs):
        if str(path).endswith(".info.json"):
            open_calls.append(str(path))
        return real_open(path, *args, **kwargs)

    with patch.object(settings, "DOWNLOADS_DIR", downloads_dir), \
         patch.object(settings, "FEEDS_DIR", feeds_dir), \
         patch.object(settings, "ARTWORK_DIR", artwork_dir), \
         patch.object(settings, "BASE_URL", "http://localhost:8000"), \
         patch("builtins.open", side_effect=tracking_open):
        generate_rss("MultiFmt", feed_dir)

    # Each episode .info.json must be read only once
    assert len([p for p in open_calls if p.endswith("ep #1.info.json")]) == 1
    assert len([p for p in open_calls if p.endswith("ep_early.info.json")]) == 1

    # No leftover temp XML files
    assert list(feeds_dir.glob("*.tmp*")) == []

    tree = ET.parse(feeds_dir / "MultiFmt.xml")
    items = tree.getroot().findall("channel/item")
    assert len(items) == 2
    assert items[0].find("title").text == "Opus Ep"
    assert items[0].find("description").text == "HelloWorld!"
    assert items[0].find("enclosure").attrib["url"] == "http://localhost:8000/downloads/MultiFmt/ep%20%231.opus"
    assert items[0].find("enclosure").attrib["type"] == "audio/opus"
    assert items[1].find("enclosure").attrib["type"] == "audio/flac"

    ch = items[0].find("{http://podlove.org/simple-chapters}chapters/{http://podlove.org/simple-chapters}chapter")
    assert ch.attrib["title"] == "Intro"


def test_rss_cache_artwork_cleans_up_on_failure(tmp_path):
    import requests
    from podqueue.core.rss import cache_artwork

    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.headers = {"Content-Type": "image/jpeg"}
    mock_resp.raise_for_status = MagicMock()
    mock_resp.iter_content.side_effect = requests.ConnectionError("dropped")

    with patch.object(settings, "ARTWORK_DIR", tmp_path), \
         patch("podqueue.core.rss.requests.get", return_value=mock_resp):
        assert cache_artwork("BrokenArt", "https://img.example/a.jpg") is None

    assert not (tmp_path / "BrokenArt.jpg").exists()
    assert list(tmp_path.glob("*.tmp*")) == []


# --------------------------------------------------------------------------- #
# Sync optimizations & retry behavior
# --------------------------------------------------------------------------- #


def test_pawchive_matches_integer_post_ids_in_archive_and_closes_response(tmp_path):
    from podqueue.core.pawchive import run_pawchive_download

    chan_dir = tmp_path / "downloads" / "IntPawchive"
    chan_dir.mkdir(parents=True)
    (chan_dir / "archive.txt").write_text("pawchive 42\n", encoding="utf-8")

    # post 42 is an integer in JSON and already archived -> must NOT be re-downloaded
    stdout = json.dumps([
        [2, {
            "id": 42,
            "title": "Already Downloaded",
            "date": None,
            "attachments": [{"url": "https://file.pawchive.pw/42.mp3", "extension": "mp3"}],
        }],
        [2, {
            "id": 43,
            "title": "New Post",
            "date": "2026-08-01 10:00:00",
            "attachments": [{"url": "https://file.pawchive.pw/43.mp3", "extension": "mp3"}],
        }],
    ])

    channel = Channel(id="IntPawchive", url="https://pawchive.pw/user/test", limit=5)
    mock_resp = MagicMock(status_code=200)
    mock_resp.iter_content.return_value = [b"audio"]
    mock_resp.raise_for_status = MagicMock()

    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=stdout, stderr="")), \
         patch("requests.get", return_value=mock_resp) as m_get, \
         patch("podqueue.utils.media.get_audio_duration", return_value=10), \
         patch.object(settings, "DOWNLOADS_DIR", tmp_path / "downloads"), \
         patch.object(settings, "STATE_DIR", tmp_path / "state"):
        (tmp_path / "state").mkdir(parents=True)
        run_pawchive_download(channel, force=True)

    assert m_get.call_count == 1
    assert "43.mp3" in m_get.call_args[0][0]
    mock_resp.close.assert_called_once()
    assert not (chan_dir / "42.mp3").exists()
    assert (chan_dir / "43.mp3").exists()


def test_castria_probes_duration_once_sorts_dmy_dates_and_skips_last_check_on_failure(tmp_path):
    from podqueue.core.castria import _episode_sort_ts, run_castria_download

    # DD-MM-YYYY date parsing sorts chronologically rather than lexicographically
    older = {"pubDate": "30-09-2026 12:00:00"}
    newer = {"pubDate": "02-10-2026 12:00:00"}
    assert _episode_sort_ts(newer) > _episode_sort_ts(older)

    class FailClient:
        def __init__(self):
            self.base_url = "https://castria.app"
            self.session = MagicMock()
            self.closed = False

        def close(self):
            self.closed = True

        def resolve_subscription(self, kind, value):
            return {"id": "sub-1", "title": "Show", "url": "https://feed", "imageUrl": ""}

        def get_episodes(self, sub_id, page_size=20):
            return [{
                "id": "ep-fail",
                "title": "Fail Ep",
                "pubDate": "2026-10-14T09:30:00+00:00",
                "audioUrl": "https://cdn.example/fail.mp3",
                "showFingerprintAvailable": True,
                "adStatus": "completed",
            }]

    created = []

    def make_client():
        c = FailClient()
        created.append(c)
        return c

    channel = Channel(id="CastriaFail", url="castria:sub-1", limit=1)
    with patch("podqueue.core.castria.CastriaClient", side_effect=make_client), \
         patch("podqueue.core.castria._download_file", return_value=False), \
         patch.object(settings, "CASTRIA_EMAIL", "u@example.com"), \
         patch.object(settings, "CASTRIA_PASSWORD", "pw"), \
         patch.object(settings, "DOWNLOADS_DIR", tmp_path / "downloads"), \
         patch.object(settings, "STATE_DIR", tmp_path / "state"):
        (tmp_path / "state").mkdir(parents=True)
        run_castria_download(channel, force=True)

    assert created[0].closed is True
    assert not (tmp_path / "state" / "CastriaFail.last_check").exists()


def test_castria_process_episode_reuses_single_ffprobe_call(tmp_path):
    from podqueue.core.castria import _process_episode

    chan_dir = tmp_path / "dl"
    chan_dir.mkdir()
    archive = chan_dir / "archive.txt"
    channel = Channel(id="SingleProbe", url="castria:sub-1", limit=5)
    episode = {
        "id": "ep-ok",
        "title": "Ok Ep",
        "pubDate": "2026-10-14T09:30:00+00:00",
        "audioUrl": "https://cdn.example/ok.mp3",
        "showFingerprintAvailable": True,
        "adStatus": "completed",
    }

    mock_resp = MagicMock(status_code=200)
    mock_resp.iter_content.return_value = [b"audio"]
    mock_resp.raise_for_status = MagicMock()

    with patch("podqueue.core.castria.requests.get", return_value=mock_resp), \
         patch("podqueue.core.castria.get_audio_duration_seconds", return_value=1234.5) as m_probe, \
         patch("podqueue.core.castria._resolve_gaps", return_value=([], "alignment", {})) as m_gaps:
        ok = _process_episode(MagicMock(), channel, episode, chan_dir, archive)

    assert ok is True
    # Probed once and passed directly to _resolve_gaps; unchanged file reuses int(work_duration)
    assert m_probe.call_count == 1
    assert m_gaps.call_args.kwargs["duration"] == 1234.5
    mock_resp.close.assert_called_once()


def test_downloader_skips_last_check_on_scan_error_and_cleans_all_temp_exts(tmp_path):
    from podqueue.core.downloader import cleanup_leftovers, run_download_job

    dl = tmp_path / "downloads" / "FailYT"
    dl.mkdir(parents=True)
    (dl / "a.temp.opus").write_bytes(b"tmp")
    (dl / "b.temp.flac").write_bytes(b"tmp")
    cleanup_leftovers(dl)
    assert not (dl / "a.temp.opus").exists()
    assert not (dl / "b.temp.flac").exists()

    channel = Channel(id="FailYT", url="https://www.youtube.com/channel/UC123/videos", limit=2)
    mock_ydl = MagicMock()
    mock_ydl.__enter__.return_value = mock_ydl
    mock_ydl.extract_info.side_effect = RuntimeError("network down")

    with patch("podqueue.core.downloader.load_channels_sync", return_value=[channel]), \
         patch("yt_dlp.YoutubeDL", return_value=mock_ydl), \
         patch.object(settings, "DOWNLOADS_DIR", tmp_path / "downloads"), \
         patch.object(settings, "STATE_DIR", tmp_path / "state"):
        (tmp_path / "state").mkdir(parents=True)
        run_download_job(force=True)

    assert not (tmp_path / "state" / "FailYT.last_check").exists()
