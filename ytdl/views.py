from functools import lru_cache
import glob
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.http import FileResponse, HttpResponse
from django.shortcuts import render
from django.utils.html import escape
import yt_dlp

from .forms import DownloadForm

try:
    from pytubefix import YouTube
    from pytubefix import exceptions as pytubefix_exceptions
except ImportError:
    YouTube = None
    pytubefix_exceptions = None

try:
    import fcntl
except ImportError:
    fcntl = None

logger = logging.getLogger("ytdl")

VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")
FORMAT_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
ALLOWED_MP3_BITRATES = {"128k", "192k", "256k", "320k"}
ALLOWED_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}

DOWNLOAD_DIR = os.path.join(tempfile.gettempdir(), "ytdl_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
_DOWNLOAD_LOCK = threading.Lock()
_ACTIVE_DOWNLOADS = {}


def extract_video_id(video_url):
    """
    Extract canonical 11-char YouTube video ID.
    Supports watch?v=, youtu.be/, /shorts/, /embed/, /live/, and /v/ URLs.
    """
    if not video_url or not isinstance(video_url, str):
        return None
    pattern = r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/|/live/)([a-zA-Z0-9_-]{11})"
    match = re.search(pattern, video_url.strip())
    return match.group(1) if match else None


def is_valid_youtube_url(video_url):
    """
    Verify URL uses an allowed YouTube domain and contains a valid 11-char video ID.
    """
    if not video_url or not isinstance(video_url, str):
        return False
    candidate = video_url.strip()
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = f"https://{candidate}"
    try:
        parsed = urlparse(candidate)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_YOUTUBE_HOSTS:
        return False
    return extract_video_id(candidate) is not None


def get_cookie_file():
    """
    Return path to a non-empty Netscape cookies.txt file if present, else None.
    """
    configured = getattr(settings, "COOKIES_FILE", "") if getattr(settings, "configured", False) else ""
    base_dir = str(settings.BASE_DIR) if getattr(settings, "configured", False) and hasattr(settings, "BASE_DIR") else ""
    cookie_candidates = [
        configured,
        os.path.join(base_dir, "cookies.txt") if base_dir else "",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cookies.txt"),
        "/var/www/YouTube-Downloader/cookies.txt",
    ]
    for path in cookie_candidates:
        if not path or not os.path.isfile(path) or os.path.getsize(path) <= 50:
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                has_cookie_entry = any(
                    line.strip() and not line.lstrip().startswith("#")
                    for line in fh
                )
            if has_cookie_entry:
                return path
        except OSError:
            continue
    return None


@lru_cache(maxsize=1)
def get_js_runtime_config():
    """
    Locate a supported JavaScript runtime for yt-dlp EJS challenge solving.
    Prefers system deno or node, then falls back to nodejs-wheel-binaries.
    Returns (ytdlp_api_dict, cli_arg_str) or (None, None).
    """
    import shutil

    deno_path = shutil.which("deno")
    if deno_path:
        return {"deno": {"path": deno_path}}, f"deno:{deno_path}"

    node_path = shutil.which("node")
    if node_path:
        return {"node": {"path": node_path}}, f"node:{node_path}"

    try:
        import nodejs_wheel.executable

        root_dir = nodejs_wheel.executable.ROOT_DIR
        candidates = (
            [os.path.join(root_dir, "node.exe")]
            if os.name == "nt"
            else [os.path.join(root_dir, "bin", "node"), os.path.join(root_dir, "node")]
        )
        for candidate in candidates:
            if os.path.isfile(candidate):
                return {"node": {"path": candidate}}, f"node:{candidate}"
    except Exception as exc:
        logger.debug("nodejs_wheel lookup failed: %s", exc)

    return None, None


@lru_cache(maxsize=1)
def get_ffmpeg_location():
    """
    Locate FFmpeg executable. Prefers system ffmpeg, falling back to imageio-ffmpeg.
    """
    import shutil

    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception as exc:
        logger.debug("imageio_ffmpeg lookup failed: %s", exc)

    return None


def _get_setting(name, default=""):
    if getattr(settings, "configured", False) and hasattr(settings, name):
        return getattr(settings, name) or default
    return os.environ.get(name, default)


def _is_local_bgutil_listening():
    try:
        with socket.create_connection(("127.0.0.1", 4416), timeout=0.15):
            return True
    except OSError:
        return False


def get_pot_extractor_args():
    """
    Return officially supported PO Token extractor_args for yt-dlp if configured.
    Supports bgutil HTTP provider (YTDL_BGUTIL_URL or active localhost:4416) and
    explicit PO tokens (YTDL_PO_TOKEN).
    """
    args = {}
    po_token = str(_get_setting("YTDL_PO_TOKEN", "")).strip()
    if po_token:
        args.setdefault("youtube", {})["po_token"] = [t.strip() for t in po_token.split(",") if t.strip()]

    bgutil_url = str(_get_setting("YTDL_BGUTIL_URL", "")).strip()
    if bgutil_url:
        args["youtubepot-bgutilhttp"] = {"base_url": [bgutil_url]}
    elif _is_local_bgutil_listening():
        args["youtubepot-bgutilhttp"] = {"base_url": ["http://127.0.0.1:4416"]}

    return args


def _is_permanent_unavailable_error(err_msg):
    msg = (err_msg or "").lower()
    permanent_markers = (
        "this video is unavailable",
        "video unavailable",
        "has been removed",
        "account associated with this video has been terminated",
        "members-only",
        "join this channel",
        "incomplete youtube id",
        "copyright",
        "premieres in",
        "live event will begin",
    )
    return any(marker in msg for marker in permanent_markers)


def _is_auth_or_bot_error(err_msg):
    msg = (err_msg or "").lower()
    markers = (
        "not a bot",
        "detected as a bot",
        "sign in to confirm",
        "private video",
        "age-restricted",
        "po token",
    )
    return any(marker in msg for marker in markers)


def _estimate_filesize_str(fmt, duration_sec):
    file_size = fmt.get("filesize") or fmt.get("filesize_approx")
    if file_size:
        try:
            return f"{round(int(file_size) / (1024 * 1024), 2)} MB"
        except Exception:
            pass
    tbr = fmt.get("tbr")
    if tbr and duration_sec:
        try:
            est_bytes = (float(tbr) * 1000 / 8) * float(duration_sec)
            return f"~{round(est_bytes / (1024 * 1024), 2)} MB"
        except Exception:
            pass
    return "Unknown"


def _format_quality_score(fmt):
    """
    Rank candidate formats for the same (resolution, ext, is_progressive) slot:
    prefer direct HTTPS over HLS manifests, and H.264 (avc1) over AV1/VP9 in MP4.
    """
    protocol = (fmt.get("protocol") or "").lower()
    is_https = 1 if protocol in ("https", "http") else 0
    vcodec = (fmt.get("vcodec") or "").lower()
    if vcodec.startswith("avc1"):
        codec_score = 3
    elif vcodec.startswith("vp9") or vcodec.startswith("vp09"):
        codec_score = 2
    elif vcodec.startswith("av01"):
        codec_score = 1
    else:
        codec_score = 0
    tbr = float(fmt.get("tbr") or 0)
    return (is_https, codec_score, tbr)


def _pick_best_thumbnail(meta, video_id):
    thumb = meta.get("thumbnail") or ""
    thumbnails = meta.get("thumbnails") or []
    if thumbnails:
        # Prefer standard HTTP(S) jpg/png thumbnails with highest resolution
        best = max(
            (t for t in thumbnails if t.get("url")),
            key=lambda t: (
                0 if ".webp" in (t.get("url") or "").lower() else 1,
                int(t.get("width") or 0) * int(t.get("height") or 0),
                int(t.get("preference") or 0),
            ),
            default=None,
        )
        if best and best.get("url"):
            thumb = best["url"]
    if not thumb and video_id:
        thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    return thumb


def _build_mp3_options(audio_streams):
    primary_audio_url = audio_streams[0]["video_url"] if audio_streams else ""
    return [
        {
            "format_id": "mp3-320",
            "resolution": "320 kbps (High Quality)",
            "extension": "mp3",
            "file_size": "MP3 Audio",
            "is_mp3": True,
            "abr": "320k",
            "video_url": primary_audio_url,
        },
        {
            "format_id": "mp3-192",
            "resolution": "192 kbps (Standard)",
            "extension": "mp3",
            "file_size": "MP3 Audio",
            "is_mp3": True,
            "abr": "192k",
            "video_url": primary_audio_url,
        },
    ] + audio_streams


def extract_with_ytdlp(video_url):
    """
    Primary extraction engine using yt-dlp with JS challenge solving (EJS + Node/Deno),
    official PO Token provider integration, and controlled fallback strategies.
    """
    cookie_path = get_cookie_file()
    js_runtimes, _ = get_js_runtime_config()
    ffmpeg_loc = get_ffmpeg_location()
    pot_args = get_pot_extractor_args()
    socket_timeout = int(_get_setting("YTDL_SOCKET_TIMEOUT", 15))

    logger.info(
        "[yt-dlp] Extracting %s (js_runtime=%s, ffmpeg=%s, cookies=%s, pot_args=%s)",
        video_url,
        list(js_runtimes.keys()) if js_runtimes else None,
        bool(ffmpeg_loc),
        bool(cookie_path),
        list(pot_args.keys()),
    )

    common_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "nocheckcertificate": True,
        "cachedir": False,
        "socket_timeout": socket_timeout,
        "getcomments": False,
        "writesubtitles": False,
        "writeautomaticsub": False,
        "extract_flat": False,
        "noplaylist": True,
        "no_color": True,
        "force_ipv4": True,
        "geo_bypass": True,
        "remote_components": ["ejs:github"],
    }
    if js_runtimes:
        common_opts["js_runtimes"] = js_runtimes
    if ffmpeg_loc:
        common_opts["ffmpeg_location"] = ffmpeg_loc

    def _merge_extractor_args(extra_youtube=None):
        merged = {k: dict(v) for k, v in pot_args.items()}
        if extra_youtube:
            merged.setdefault("youtube", {}).update(extra_youtube)
        return merged

    strategies = [
        # Strategy 1: yt-dlp maintained default auto-clients + JS runtime + PO token config
        {
            "name": "default-auto",
            "extractor_args": _merge_extractor_args(),
        },
        # Strategy 2: Explicit resilient client fallback (no deprecated tv_embedded)
        {
            "name": "multi-client-fallback",
            "extractor_args": _merge_extractor_args(
                {"player_client": ["visionos", "web_embedded", "mweb", "android_vr", "ios", "android"]}
            ),
        },
    ]

    if cookie_path:
        strategies.append(
            {
                "name": "cookie-authenticated",
                "cookiefile": cookie_path,
                "extractor_args": _merge_extractor_args(),
            }
        )

    meta = None
    last_err = None

    for strat in strategies:
        try:
            opts = dict(common_opts)
            if strat.get("extractor_args"):
                opts["extractor_args"] = strat["extractor_args"]
            if strat.get("cookiefile"):
                opts["cookiefile"] = strat["cookiefile"]

            with yt_dlp.YoutubeDL(opts) as ydl:
                meta = ydl.extract_info(video_url, download=False)
            if meta and meta.get("formats"):
                logger.info("[yt-dlp] Success using strategy '%s'", strat["name"])
                break
        except Exception as exc:
            last_err = exc
            err_str = str(exc)
            logger.warning("[yt-dlp] Strategy '%s' failed: %s", strat["name"], err_str)

            if _is_permanent_unavailable_error(err_str):
                raise RuntimeError(err_str) from exc

            if _is_auth_or_bot_error(err_str) and not cookie_path:
                # No cookies configured; avoid hammering additional unauthenticated clients
                break

            err_lower = err_str.lower()
            if ("not available in your country" in err_lower or "blocked it in your country" in err_lower) and "152" not in err_lower:
                for country in ("US", "DE"):
                    try:
                        retry_opts = dict(opts)
                        retry_opts["geo_bypass_country"] = country
                        with yt_dlp.YoutubeDL(retry_opts) as ydl:
                            meta = ydl.extract_info(video_url, download=False)
                        if meta and meta.get("formats"):
                            break
                    except Exception as inner_exc:
                        last_err = inner_exc
                if meta and meta.get("formats"):
                    break

    if not meta or not meta.get("formats"):
        raise last_err or RuntimeError("yt-dlp could not extract playable formats.")

    vid = meta.get("id") or extract_video_id(video_url) or ""
    duration_sec = meta.get("duration") or 0
    raw_formats = meta.get("formats", [])

    best_video_by_key = {}
    best_audio_by_key = {}

    for m in raw_formats:
        if m.get("ext") == "mhtml" or m.get("format_note") == "storyboard" or m.get("has_drm"):
            continue
        vurl = m.get("url", "")
        if not vurl:
            continue

        height = m.get("height")
        width = m.get("width")
        ext = m.get("ext", "mp4")
        vcodec = m.get("vcodec", "none")
        acodec = m.get("acodec", "none")

        is_video = bool(vcodec and vcodec != "none")
        is_audio = bool((not vcodec or vcodec == "none") and acodec and acodec != "none")
        is_progressive = bool(is_video and acodec and acodec != "none")

        if is_video:
            res_label = f"{height}p" if height else (f"{width}w" if width else "Video")
            key = (res_label, ext, is_progressive)
            score = _format_quality_score(m)
            existing = best_video_by_key.get(key)
            if existing is None or score > existing["_score"]:
                best_video_by_key[key] = {
                    "format_id": m.get("format_id", ""),
                    "resolution": res_label,
                    "height": height or 0,
                    "is_progressive": 1 if is_progressive else 0,
                    "extension": ext,
                    "file_size": _estimate_filesize_str(m, duration_sec),
                    "video_url": vurl,
                    "_score": score,
                }
        elif is_audio:
            abr = int(round(m.get("abr") or 0))
            key = (ext, abr)
            score = (1 if (m.get("protocol") or "").lower() in ("https", "http") else 0, float(m.get("tbr") or 0))
            existing = best_audio_by_key.get(key)
            if existing is None or score > existing["_score"]:
                best_audio_by_key[key] = {
                    "format_id": m.get("format_id", ""),
                    "resolution": f"{abr} kbps" if abr else "Audio",
                    "extension": ext,
                    "file_size": _estimate_filesize_str(m, duration_sec),
                    "video_url": vurl,
                    "_abr": abr,
                    "_score": score,
                }

    video_streams = sorted(
        ({k: v for k, v in item.items() if k != "_score"} for item in best_video_by_key.values()),
        key=lambda s: (s.get("height", 0), s.get("is_progressive", 0), 1 if s.get("extension") == "mp4" else 0),
        reverse=True,
    )

    audio_streams = sorted(
        ({k: v for k, v in item.items() if not k.startswith("_")} for item in best_audio_by_key.values()),
        key=lambda s: (
            int(re.sub(r"\D", "", s.get("resolution", "")) or 0),
            1 if s.get("extension") == "m4a" else 0,
        ),
        reverse=True,
    )

    if not video_streams and not audio_streams:
        raise RuntimeError("No downloadable video or audio streams were found for this video.")

    if not video_streams and audio_streams:
        video_streams = list(audio_streams)

    try:
        duration = round(float(duration_sec) / 60, 2) if duration_sec else 0
    except Exception:
        duration = 0

    try:
        views = f"{int(meta.get('view_count') or 0):,}"
    except Exception:
        views = "0"

    return {
        "id": vid,
        "title": meta.get("title") or "Unknown Title",
        "author": meta.get("channel") or meta.get("uploader") or meta.get("creator") or "",
        "streams": video_streams,
        "stream_audio": _build_mp3_options(audio_streams),
        "description": meta.get("description") or "",
        "likes": meta.get("like_count") or 0,
        "dislikes": meta.get("dislike_count") or 0,
        "thumb": _pick_best_thumbnail(meta, vid),
        "duration": duration,
        "views": views,
    }


def extract_with_pytubefix(video_url):
    """
    Controlled secondary metadata fallback using pytubefix.
    Uses official PO Token verifier when configured via YTDL_PO_TOKEN & YTDL_VISITOR_DATA,
    and avoids excessive retries on permanent unavailability or bot blocks.
    """
    if YouTube is None:
        raise RuntimeError("pytubefix is not installed")

    video_url = video_url.strip()
    vid = extract_video_id(video_url) or ""

    po_token = str(_get_setting("YTDL_PO_TOKEN", "")).strip()
    visitor_data = str(_get_setting("YTDL_VISITOR_DATA", "")).strip()

    extra_kwargs = {}
    if po_token and visitor_data:
        # Strip optional yt-dlp client prefix such as "web.gvs+" if shared across extractors
        raw_token = po_token.split("+", 1)[-1] if "+" in po_token else po_token
        extra_kwargs["use_po_token"] = True
        extra_kwargs["po_token_verifier"] = lambda: (visitor_data, raw_token)

    client_candidates = ["VISION_OS", "ANDROID", "IOS"]
    yt = None
    last_err = None

    for client_name in client_candidates:
        try:
            candidate_yt = YouTube(video_url, client=client_name, **extra_kwargs)
            _ = candidate_yt.streams
            yt = candidate_yt
            logger.info("[pytubefix] Fallback succeeded with client '%s'", client_name)
            break
        except Exception as exc:
            last_err = exc
            err_str = str(exc)
            logger.warning("[pytubefix] Client '%s' failed: %s", client_name, err_str)

            if pytubefix_exceptions and isinstance(
                exc,
                (
                    pytubefix_exceptions.VideoUnavailable,
                    pytubefix_exceptions.VideoPrivate,
                    pytubefix_exceptions.MembersOnly,
                    pytubefix_exceptions.BotDetection,
                ),
            ):
                raise RuntimeError(err_str) from exc

            if _is_permanent_unavailable_error(err_str) or _is_auth_or_bot_error(err_str):
                raise RuntimeError(err_str) from exc

    if yt is None:
        raise last_err or RuntimeError("pytubefix could not extract video metadata.")

    video_streams = []
    audio_streams = []
    seen_video_keys = set()
    seen_audio_keys = set()

    for stream in yt.streams:
        stream_url = getattr(stream, "url", None)
        if not stream_url:
            continue

        ext = getattr(stream, "subtype", "mp4") or "mp4"
        itag = str(getattr(stream, "itag", "") or "")

        filesize = getattr(stream, "filesize", None) or getattr(stream, "filesize_approx", None)
        if filesize:
            try:
                file_size_str = f"{round(int(filesize) / (1024 * 1024), 2)} MB"
            except Exception:
                file_size_str = "Unknown"
        else:
            file_size_str = "Unknown"

        resolution = getattr(stream, "resolution", None)
        if resolution:
            is_progressive = 1 if getattr(stream, "is_progressive", False) else 0
            key = (resolution, ext, is_progressive)
            if key not in seen_video_keys:
                seen_video_keys.add(key)
                try:
                    res_num = int(re.sub(r"\D", "", resolution) or 0)
                except Exception:
                    res_num = 0
                video_streams.append({
                    "format_id": itag,
                    "resolution": resolution,
                    "height": res_num,
                    "is_progressive": is_progressive,
                    "extension": ext,
                    "file_size": file_size_str,
                    "video_url": stream_url,
                })
        else:
            abr = getattr(stream, "abr", "") or ""
            key = (ext, abr)
            if key not in seen_audio_keys:
                seen_audio_keys.add(key)
                audio_streams.append({
                    "format_id": itag,
                    "resolution": abr or "Audio",
                    "extension": ext,
                    "file_size": file_size_str,
                    "video_url": stream_url,
                })

    video_streams.sort(
        key=lambda s: (s.get("height", 0), s.get("is_progressive", 0), 1 if s.get("extension") == "mp4" else 0),
        reverse=True,
    )
    audio_streams.sort(
        key=lambda s: (int(re.sub(r"\D", "", s.get("resolution", "")) or 0), 1 if s.get("extension") == "m4a" else 0),
        reverse=True,
    )

    if not video_streams and audio_streams:
        video_streams = list(audio_streams)

    duration = 0
    if getattr(yt, "length", None):
        try:
            duration = round(float(yt.length) / 60, 2)
        except Exception:
            duration = 0

    views = "0"
    if getattr(yt, "views", None):
        try:
            views = f"{int(yt.views):,}"
        except Exception:
            views = "0"

    try:
        title = getattr(yt, "title", None) or "Unknown Title"
    except Exception:
        title = "Unknown Title"

    try:
        author = getattr(yt, "author", None) or ""
    except Exception:
        author = ""

    try:
        description = getattr(yt, "description", None) or ""
    except Exception:
        description = ""

    try:
        thumb = getattr(yt, "thumbnail_url", None) or (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "")
    except Exception:
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""

    return {
        "id": getattr(yt, "video_id", "") or vid,
        "title": title,
        "author": author,
        "streams": video_streams,
        "stream_audio": _build_mp3_options(audio_streams),
        "description": description,
        "likes": 0,
        "dislikes": 0,
        "thumb": thumb,
        "duration": duration,
        "views": views,
    }


def get_video_data(video_url):
    """
    Extract YouTube video metadata & stream catalog with caching and URL normalization.
    Uses yt-dlp as primary extractor and pytubefix as controlled metadata fallback.
    """
    video_id = extract_video_id(video_url)
    if not video_id:
        raise ValueError("Could not extract a valid 11-character YouTube video ID from URL.")

    cache_key = f"yt_meta_{video_id}"
    cached_data = cache.get(cache_key)
    if cached_data:
        logger.debug("[Cache Hit] Returning cached metadata for %s", video_id)
        return dict(cached_data)

    clean_url = f"https://www.youtube.com/watch?v={video_id}"
    errors = []

    try:
        data = extract_with_ytdlp(clean_url)
        if data:
            cache.set(cache_key, data, timeout=1800)
            return data
    except Exception as exc:
        err_msg = str(exc)
        logger.warning("yt-dlp extraction failed for %s: %s", video_id, err_msg)
        errors.append(f"yt-dlp: {err_msg}")
        if _is_permanent_unavailable_error(err_msg):
            raise RuntimeError(" | ".join(errors)) from exc

    try:
        data = extract_with_pytubefix(clean_url)
        if data:
            cache.set(cache_key, data, timeout=1800)
            return data
    except Exception as exc:
        err_msg = str(exc)
        logger.warning("pytubefix fallback failed for %s: %s", video_id, err_msg)
        errors.append(f"pytubefix: {err_msg}")

    raise RuntimeError(" | ".join(errors))


def _render_download_page(request, template_name):
    form = DownloadForm(request.POST or None)
    if form.is_valid():
        video_url = (form.cleaned_data.get("url") or "").strip()
        logger.info("Submitted YouTube URL on %s: %s", template_name, video_url)

        if not is_valid_youtube_url(video_url):
            return HttpResponse("Enter correct YouTube URL.", status=400)

        try:
            context = get_video_data(video_url)
            context["form"] = form
            return render(request, template_name, context)
        except Exception as exc:
            logger.error("Failed fetching video info for %s: %s", video_url, exc)
            return HttpResponse(
                f"Unable to fetch video information.<br><br>Error: {escape(str(exc))}"
            )

    return render(request, template_name, {"form": form})


def download_video(request):
    return _render_download_page(request, "home.html")


def br(request):
    return _render_download_page(request, "br.html")


def fr(request):
    return _render_download_page(request, "fr.html")


def id(request):
    return _render_download_page(request, "id.html")


def cleanup_old_downloads():
    """
    Remove temporary downloaded files older than 30 minutes to prevent disk exhaustion.
    """
    try:
        now = time.time()
        for fname in os.listdir(DOWNLOAD_DIR):
            if fname.startswith(".") and fname.endswith(".lock"):
                continue
            fpath = os.path.join(DOWNLOAD_DIR, fname)
            if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > 1800:
                try:
                    os.remove(fpath)
                except OSError:
                    pass
    except OSError:
        pass


class _CrossProcessDownloadLock:
    """
    Coordinates concurrent downloads across threads (within a worker) and across
    multiple Gunicorn worker processes on Ubuntu/POSIX via fcntl.flock.
    """

    def __init__(self, lock_key):
        self.lock_key = re.sub(r"[^\w-]", "_", lock_key)
        self.lock_path = os.path.join(DOWNLOAD_DIR, f".{self.lock_key}.lock")
        self._lock_fh = None
        self._event = None
        self.is_owner = False

    def __enter__(self):
        if fcntl is not None:
            self._lock_fh = open(self.lock_path, "w")
            fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_EX)
            self.is_owner = True
            return self

        with _DOWNLOAD_LOCK:
            if self.lock_key not in _ACTIVE_DOWNLOADS:
                _ACTIVE_DOWNLOADS[self.lock_key] = threading.Event()
                self.is_owner = True
            else:
                self._event = _ACTIVE_DOWNLOADS[self.lock_key]
                self.is_owner = False
        return self

    def wait_for_owner(self, timeout=120):
        if not self.is_owner and self._event is not None:
            self._event.wait(timeout=timeout)

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_fh.close()
            return

        if self.is_owner:
            with _DOWNLOAD_LOCK:
                event = _ACTIVE_DOWNLOADS.pop(self.lock_key, None)
                if event:
                    event.set()


def _build_ytdlp_cli_cmd(output_template, format_spec, extra_args=None, cookie_path=None, player_clients=None):
    _, js_cli = get_js_runtime_config()
    ffmpeg_loc = get_ffmpeg_location()
    pot_args = get_pot_extractor_args()

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-warnings",
        "--no-playlist",
        "--force-ipv4",
        "--geo-bypass",
        "--remote-components", "ejs:github",
        "--concurrent-fragments", "3",
        "--retries", "3",
        "--fragment-retries", "3",
        "-f", format_spec,
        "-o", output_template,
    ]
    if js_cli:
        cmd.extend(["--js-runtimes", js_cli])
    if ffmpeg_loc:
        cmd.extend(["--ffmpeg-location", ffmpeg_loc])

    extractor_parts = []
    if player_clients:
        extractor_parts.append(f"youtube:player_client={','.join(player_clients)}")
    if pot_args.get("youtube", {}).get("po_token"):
        extractor_parts.append(f"youtube:po_token={','.join(pot_args['youtube']['po_token'])}")
    if pot_args.get("youtubepot-bgutilhttp", {}).get("base_url"):
        extractor_parts.append(f"youtubepot-bgutilhttp:base_url={pot_args['youtubepot-bgutilhttp']['base_url'][0]}")
    for part in extractor_parts:
        cmd.extend(["--extractor-args", part])

    if extra_args:
        cmd.extend(extra_args)
    if cookie_path:
        cmd.extend(["--cookies", cookie_path])

    return cmd


def _run_ytdlp_download_with_fallback(video_url, output_template, format_spec, extra_args=None, timeout=180):
    """
    Execute yt-dlp CLI download using the same extraction priority as get_video_data:
    default auto-clients -> resilient mobile/visionos clients -> cookies.txt (if present).
    """
    cookie_path = get_cookie_file()
    attempts = [
        {"name": "default-auto", "clients": None, "cookies": None},
        {"name": "multi-client-fallback", "clients": ["visionos", "web_embedded", "mweb", "android_vr", "ios", "android"], "cookies": None},
    ]
    if cookie_path:
        attempts.append({"name": "cookie-authenticated", "clients": None, "cookies": cookie_path})

    last_stderr = ""
    for attempt in attempts:
        cmd = _build_ytdlp_cli_cmd(
            output_template=output_template,
            format_spec=format_spec,
            extra_args=extra_args,
            cookie_path=attempt["cookies"],
            player_clients=attempt["clients"],
        )
        cmd.append(video_url)

        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode == 0:
                return True, ""
            last_stderr = (res.stderr or res.stdout or "").strip()
            logger.warning("[yt-dlp download '%s'] failed: %s", attempt["name"], last_stderr)
            if _is_permanent_unavailable_error(last_stderr):
                return False, last_stderr
            if _is_auth_or_bot_error(last_stderr) and not cookie_path:
                return False, last_stderr
        except subprocess.TimeoutExpired:
            logger.error("[yt-dlp download '%s'] timed out after %ss", attempt["name"], timeout)
            return False, "Download timed out."
        except Exception as exc:
            last_stderr = str(exc)
            logger.error("[yt-dlp download '%s'] exception: %s", attempt["name"], last_stderr)

    return False, last_stderr or "Download failed."


def convert_to_mp3(request):
    """
    Direct MP3 conversion using yt-dlp native audio extraction and FFmpeg.
    """
    video_id = (request.GET.get("v") or "").strip()
    title = request.GET.get("title", "audio")
    abr = (request.GET.get("abr") or "192k").strip().lower()

    if not VIDEO_ID_RE.match(video_id):
        return HttpResponse("Invalid or missing video id parameter 'v'.", status=400)
    if abr not in ALLOWED_MP3_BITRATES:
        return HttpResponse("Invalid audio bitrate parameter 'abr'.", status=400)

    if not get_ffmpeg_location():
        logger.error("FFmpeg binary not found on system or via imageio-ffmpeg.")
        return HttpResponse("FFmpeg is not installed on the server for MP3 conversion.", status=500)

    cleanup_old_downloads()

    safe_title = re.sub(r"[^\w\s-]", "", title).strip()[:120] or "audio"
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    target_pattern = os.path.join(DOWNLOAD_DIR, f"{video_id}_{abr}.mp3")
    timeout = int(_get_setting("YTDL_DOWNLOAD_TIMEOUT", 180))

    last_err = ""
    if not os.path.exists(target_pattern) or os.path.getsize(target_pattern) < 1000:
        with _CrossProcessDownloadLock(f"mp3_{video_id}_{abr}") as lock:
            if not lock.is_owner:
                lock.wait_for_owner(timeout=timeout)
            elif not os.path.exists(target_pattern) or os.path.getsize(target_pattern) < 1000:
                extra_args = [
                    "-x",
                    "--audio-format", "mp3",
                    "--audio-quality", abr,
                    "--postprocessor-args", "ffmpeg:-threads 2",
                ]
                ok, last_err = _run_ytdlp_download_with_fallback(
                    video_url=video_url,
                    output_template=os.path.join(DOWNLOAD_DIR, f"{video_id}_{abr}.%(ext)s"),
                    format_spec="ba[ext=m4a]/ba[ext=webm]/ba/b[ext=mp4]/b/best",
                    extra_args=extra_args,
                    timeout=timeout,
                )
                if not ok:
                    logger.error("MP3 conversion failed for %s (%s): %s", video_id, abr, last_err)

    candidates = [
        c for c in glob.glob(os.path.join(DOWNLOAD_DIR, f"{video_id}_{abr}*.mp3"))
        if os.path.isfile(c) and os.path.getsize(c) >= 1000
    ]
    if not candidates:
        status_code = 504 if "timed out" in last_err.lower() else 502
        msg = f"MP3 conversion failed: {escape(last_err)}" if last_err else "MP3 conversion failed or timed out. Please try again."
        return HttpResponse(msg, status=status_code)

    filepath = candidates[0]
    return FileResponse(open(filepath, "rb"), content_type="audio/mpeg", as_attachment=True, filename=f"{safe_title}.mp3")


def download_stream(request):
    """
    Download and serve the selected video or audio stream via yt-dlp + FFmpeg.
    """
    video_id = (request.GET.get("v") or "").strip()
    fid = (request.GET.get("fid") or "").strip()
    ext = (request.GET.get("ext") or "mp4").strip().lower()
    title = request.GET.get("title", "video")

    if not VIDEO_ID_RE.match(video_id):
        return HttpResponse("Invalid or missing video id parameter 'v'.", status=400)
    if fid and fid.lower() != "none" and not FORMAT_ID_RE.match(fid):
        return HttpResponse("Invalid format id parameter 'fid'.", status=400)

    cleanup_old_downloads()

    safe_title = re.sub(r"[^\w\s-]", "", title).strip()[:120] or "video"
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    fid_clean = re.sub(r"[^\w.-]", "", fid) if (fid and fid.lower() != "none") else "best"
    target_base = os.path.join(DOWNLOAD_DIR, f"{video_id}_{fid_clean}")
    timeout = int(_get_setting("YTDL_DOWNLOAD_TIMEOUT", 180))

    def _find_ready_file():
        for c in glob.glob(f"{target_base}.*"):
            if c.endswith(".part") or c.endswith(".ytdl") or c.endswith(".lock"):
                continue
            if os.path.isfile(c) and os.path.getsize(c) > 5000:
                return c
        return None

    # Determine whether the requested fid is audio-only from cached metadata or ext
    is_audio_only = ext in ("m4a", "opus", "ogg", "aac", "mp3")
    cached_meta = cache.get(f"yt_meta_{video_id}")
    if cached_meta and fid_clean != "best":
        audio_fids = {str(s.get("format_id")) for s in cached_meta.get("stream_audio", []) if s.get("format_id")}
        video_fids = {str(s.get("format_id")) for s in cached_meta.get("streams", []) if s.get("format_id")}
        if fid_clean in audio_fids and fid_clean not in video_fids:
            is_audio_only = True

    if fid_clean != "best":
        if is_audio_only:
            format_spec = f"{fid_clean}/ba[ext={ext}]/ba/best"
            extra_args = None
        else:
            format_spec = f"{fid_clean}+ba[ext=m4a]/{fid_clean}+ba/{fid_clean}/bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/best"
            extra_args = ["--merge-output-format", "mp4"]
    else:
        format_spec = "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/best"
        extra_args = ["--merge-output-format", "mp4"]

    valid_file = _find_ready_file()
    last_err = ""

    if not valid_file:
        with _CrossProcessDownloadLock(f"vid_{video_id}_{fid_clean}") as lock:
            if not lock.is_owner:
                lock.wait_for_owner(timeout=timeout)
            else:
                valid_file = _find_ready_file()
                if not valid_file:
                    ok, last_err = _run_ytdlp_download_with_fallback(
                        video_url=video_url,
                        output_template=f"{target_base}.%(ext)s",
                        format_spec=format_spec,
                        extra_args=extra_args,
                        timeout=timeout,
                    )
                    if not ok:
                        logger.error("Stream download failed for %s (fid=%s): %s", video_id, fid_clean, last_err)
        valid_file = _find_ready_file()

    if not valid_file:
        status_code = 504 if "timed out" in last_err.lower() else 502
        msg = f"Video download failed: {escape(last_err)}" if last_err else "Video download failed or timed out. Please try again."
        return HttpResponse(msg, status=status_code)

    actual_ext = valid_file.rsplit(".", 1)[-1].lower()
    content_type_map = {
        "mp4": "video/mp4",
        "webm": "audio/webm" if is_audio_only else "video/webm",
        "m4a": "audio/mp4",
        "mp3": "audio/mpeg",
        "opus": "audio/opus",
    }
    content_type = content_type_map.get(actual_ext, f"video/{actual_ext}")
    return FileResponse(open(valid_file, "rb"), content_type=content_type, as_attachment=True, filename=f"{safe_title}.{actual_ext}")


def privacy_policy(request):
    """
    Renders Privacy Policy page.
    """
    return render(request, "privacy-policy.html")


def terms_and_conditions(request):
    """
    Renders Terms and Conditions page.
    """
    return render(request, "terms-and-conditions.html")
