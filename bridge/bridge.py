#!/usr/bin/env python3
"""Hiro Bridge — HTTP adapter between the Yuki source plugin and the Hiro CLI.

The bridge does three things:
  1. Searches the public Apple iTunes Search API for song candidates.
  2. For previews, returns Apple's public 30-second preview URL.
  3. For full imports, runs `hiro run <apple-music-url> -o <file>` in a worker
     (Hiro performs the account-authenticated download and decryption), caches
     the decrypted audio file, and serves it to Yuki over an opaque file URL.

No Apple credentials are handled here: the operator logs in once with Hiro's
own CLI into HIRO_STATE_DIR. Standard library only; requires `hiro` on PATH
(or HIRO_BIN pointing to the installed hiro console script).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SERVICE = "hiro-bridge"
VERSION = "0.2.1"
PLUGIN_ID = "hiro-apple-music"
MAX_BODY_BYTES = 256 * 1024
MAX_ITUNES_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_AMP_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_SEARCH_CACHE = 3000
SEARCH_CACHE_TTL = 300.0
ALLOWED_APPLE_HOSTS = ("music.apple.com", "itunes.apple.com")
AMP_API_BASE = "https://amp-api.music.apple.com"
AMP_WEB_BASE = "https://music.apple.com"
AMP_JS_ASSET_RE = re.compile(r'/assets/index~[^"\']+\.js')
AMP_JWT_RE = re.compile(r'eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')
AMP_DEFAULT_LANG = "zh-Hans-CN"
AUDIO_MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
}
QUALITY_ALIASES = {
    "hires": "hi-res",
    "hi-res": "hi-res",
    "hi_res": "hi-res",
    "master": "hi-res",
    # Yuki only forwards preferred_quality to plugins (not min_quality_floor), and its
    # "flac" preference may still be paired with a "hires" floor. Ask Hiro for its best
    # lossless tier so the resulting ALAC can pass a Hi-Res floor when the track has one.
    "flac": "hi-res",
    "lossless": "hi-res",
    "alac": "hi-res",
    "atmos": "atmos",
    "ac3": "ac3",
    "aac": "aac",
    "m4a": "aac",
    "320k": "aac",
    "128k": "aac",
    "standard": "aac",
}
VALID_HIRO_QUALITIES = {"alac", "hi-res", "atmos", "ac3", "aac", "auto"}
FILENAME_BAD_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
# Apple numeric storefront id -> ISO country code (same table as Hiro).
STOREFRONT_COUNTRY_CODES = {
    "143441": "US", "143442": "FR", "143443": "DE", "143444": "GB", "143445": "AT",
    "143446": "BE", "143447": "FI", "143448": "GR", "143449": "IE", "143450": "IT",
    "143451": "LU", "143452": "NL", "143453": "PT", "143454": "ES", "143455": "CA",
    "143456": "SE", "143457": "NO", "143458": "DK", "143459": "CH", "143460": "AU",
    "143461": "NZ", "143462": "JP", "143463": "HK", "143464": "SG", "143465": "CN",
    "143466": "KR", "143467": "IN", "143468": "MX", "143469": "RU", "143470": "TW",
    "143471": "VN", "143472": "ZA", "143473": "MY", "143474": "PH", "143475": "TH",
    "143476": "ID", "143478": "PL", "143479": "SA", "143480": "TR", "143481": "AE",
    "143482": "HU", "143483": "CL", "143489": "CZ", "143491": "IL", "143492": "UA",
    "143501": "CO", "143503": "BR", "143505": "AR", "143507": "PE", "143515": "MO",
    "143516": "EG", "143561": "NG",
}


class BridgeError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = str(message)
        self.status = int(status)


def now_ts() -> float:
    return time.time()


def clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def clamp_float(raw: Any, default: float, lo: float, hi: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:
        return default
    return max(lo, min(hi, value))


def clean_one_line(raw: Any, max_chars: int = 300) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:max_chars]


def has_cjk(raw: Any) -> bool:
    return bool(CJK_RE.search(str(raw or "")))


def sanitize_filename(raw: Any, fallback: str = "hiro-track", max_chars: int = 160) -> str:
    text = clean_one_line(raw, max_chars)
    text = FILENAME_BAD_RE.sub("_", text).strip(" .")
    return text[:max_chars] or fallback


def upgrade_artwork(url: Any) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if not re.match(r"^https://[A-Za-z0-9.-]+/", text):
        return ""
    return text.replace("100x100bb.jpg", "600x600bb.jpg").replace("100x100bb.png", "600x600bb.png")


def extract_apple_track_id(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return ""
    qs = urllib.parse.parse_qs(parsed.query)
    for key in ("i", "trackId", "id"):
        for value in qs.get(key, []):
            digits = re.sub(r"\D", "", value)
            if digits:
                return digits
    nums = re.findall(r"\d{4,}", parsed.path)
    return nums[-1] if nums else ""


def validate_apple_url(url: str) -> str:
    text = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(text)
    except Exception:
        raise BridgeError("invalid_request", "无效的 Apple Music 链接")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host == h or host.endswith("." + h) for h in ALLOWED_APPLE_HOSTS):
        raise BridgeError("invalid_request", "只允许解析 music.apple.com 的 HTTPS 链接")
    if parsed.username or parsed.password:
        raise BridgeError("invalid_request", "Apple Music 链接不允许携带凭据")
    return text


class BridgeConfig:
    def __init__(self, args: argparse.Namespace | None = None) -> None:
        env = os.environ
        args = args or argparse.Namespace(host=None, port=None, token=None)
        self.token = str(args.token or env.get("HIRO_BRIDGE_TOKEN") or "").strip()
        if not self.token:
            raise SystemExit("HIRO_BRIDGE_TOKEN 未设置：请为 Bridge 设置一个至少 24 字符的随机访问令牌")
        self.bind = str(args.host or env.get("HIRO_BRIDGE_BIND") or "0.0.0.0")
        self.port = clamp_int(args.port or env.get("HIRO_BRIDGE_PORT"), 8765, 1, 65535)
        self.public_base = str(env.get("HIRO_PUBLIC_BASE_URL") or "").strip().rstrip("/")
        self.state_dir = Path(env.get("HIRO_STATE_DIR") or "/data/hiro-state").expanduser()
        self.cache_dir = Path(env.get("HIRO_CACHE_DIR") or "/data/hiro-cache").expanduser()
        self.hiro_bin = str(env.get("HIRO_BIN") or "hiro").strip() or "hiro"
        self.hiro_extra_args = shlex.split(env.get("HIRO_EXTRA_ARGS") or "")
        # Yuki's default "flac" quality floor literally requires a FLAC codec
        # (ALAC is rejected even when it is Hi-Res lossless), so transcode
        # Hiro's ALAC M4A output to FLAC by default. Set "source" to keep the
        # original M4A container.
        self.output_format = str(env.get("HIRO_OUTPUT_FORMAT") or "flac").strip().lower()
        if self.output_format not in ("flac", "source"):
            self.output_format = "flac"
        self.ffmpeg_bin = str(env.get("HIRO_FFMPEG_BIN") or "ffmpeg").strip() or "ffmpeg"
        raw_country = str(env.get("HIRO_SEARCH_COUNTRY") or "auto").strip()
        cc = raw_country.upper()[:2]
        # "auto" (default) follows the Apple Music account storefront found in
        # HIRO_STATE_DIR; explicit two-letter values still override it.
        self.search_country = cc if raw_country.lower() not in ("", "auto") and re.match(r"^[A-Z]{2}$", cc) else "auto"
        self.search_lang = str(env.get("HIRO_SEARCH_LANG") or "").strip()
        self.itunes_base = str(env.get("HIRO_ITUNES_BASE") or "https://itunes.apple.com").rstrip("/")
        self.itunes_timeout = clamp_float(env.get("HIRO_ITUNES_TIMEOUT"), 15.0, 2.0, 60.0)
        # Apple Music catalog (amp-api) search: real catalog ranking + localized
        # metadata. Falls back to the iTunes Search API whenever it is disabled,
        # unreachable, or the public developer JWT cannot be obtained.
        self.amp_search = str(env.get("HIRO_AMP_SEARCH") or "1").strip().lower() not in ("0", "false", "no", "off")
        self.amp_lang = str(env.get("HIRO_AMP_LANG") or AMP_DEFAULT_LANG).strip() or AMP_DEFAULT_LANG
        self.amp_api_base = str(env.get("HIRO_AMP_API_BASE") or AMP_API_BASE).rstrip("/")
        self.amp_web_base = str(env.get("HIRO_AMP_WEB_BASE") or AMP_WEB_BASE).rstrip("/")
        self.amp_token_override = str(env.get("HIRO_AMP_TOKEN") or "").strip()
        self.default_quality = str(env.get("HIRO_QUALITY") or "alac").strip().lower()
        self.default_quality = QUALITY_ALIASES.get(self.default_quality, self.default_quality)
        if self.default_quality not in VALID_HIRO_QUALITIES:
            self.default_quality = "alac"
        self.workers = clamp_int(env.get("HIRO_WORKERS"), 8, 1, 8)
        self.file_wait_secs = clamp_float(env.get("HIRO_FILE_WAIT_SECS"), 240.0, 10.0, 1800.0)
        self.job_timeout_secs = clamp_float(env.get("HIRO_JOB_TIMEOUT_SECS"), 600.0, 30.0, 7200.0)
        self.cache_max_bytes = int(clamp_float(env.get("HIRO_CACHE_MAX_GB"), 20.0, 0.05, 2000.0) * 1024 ** 3)
        self.cache_ttl_secs = clamp_float(env.get("HIRO_CACHE_TTL_HOURS"), 168.0, 0.1, 24 * 365.0) * 3600.0
        self.max_attempts = clamp_int(env.get("HIRO_MAX_ATTEMPTS"), 2, 1, 5)

    def redact(self, text: Any) -> str:
        out = str(text)
        if self.token:
            out = out.replace(self.token, "<redacted>")
        out = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", out)
        out = re.sub(r"(?i)(x-hiro-bridge-token\s*[:=]\s*)\S+", r"\1<redacted>", out)
        return out


# ---------------------------------------------------------------------------
# iTunes catalog helpers
# ---------------------------------------------------------------------------


class ItunesClient:
    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self._cache: dict[tuple[str, int, str], tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.cfg.itunes_base}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "HiroYukiBridge/0.1", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.itunes_timeout) as resp:
                raw = resp.read(MAX_ITUNES_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise BridgeError("upstream_error", f"iTunes API 返回 HTTP {exc.code}", 502)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BridgeError("upstream_error", f"无法访问 iTunes API：{clean_one_line(exc, 200)}", 502)
        if len(raw) > MAX_ITUNES_RESPONSE_BYTES:
            raise BridgeError("upstream_error", "iTunes API 响应超过大小上限", 502)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            raise BridgeError("upstream_error", "iTunes API 返回了无效 JSON", 502)
        if not isinstance(parsed, dict):
            raise BridgeError("upstream_error", "iTunes API 返回了非对象 JSON", 502)
        return parsed

    def search(self, query: str, limit: int, country: str) -> dict[str, Any]:
        key = (query, limit, country)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < SEARCH_CACHE_TTL:
                return hit[1]
        params: dict[str, Any] = {
            "term": query,
            "media": "music",
            "entity": "song",
            "limit": str(limit),
            "country": country,
        }
        if self.cfg.search_lang:
            params["lang"] = self.cfg.search_lang
        parsed = self._get_json("/search", params)
        with self._lock:
            self._cache[key] = (now, parsed)
            if len(self._cache) > 256:
                oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[:64]
                for k, _ in oldest:
                    self._cache.pop(k, None)
        return parsed

    def lookup(self, track_id: str, country: str) -> dict[str, Any] | None:
        params = {"id": track_id, "entity": "song", "country": country}
        parsed = self._get_json("/lookup", params)
        results = parsed.get("results")
        if not isinstance(results, list):
            return None
        for item in results:
            if isinstance(item, dict) and str(item.get("trackId") or "") == str(track_id):
                return item
        return results[0] if results and isinstance(results[0], dict) else None


class AmpApiClient:
    """Apple Music catalog search via amp-api.music.apple.com.

    The endpoint needs only the public developer JWT that ships inside the
    music.apple.com web player bundle (the same token Hiro itself scrapes in
    tokens.py). No account credentials are involved, so no subscription data
    or Apple ID secret is ever placed in this process.
    """

    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self._token = cfg.amp_token_override
        self._token_exp = 0.0
        self._token_lock = threading.Lock()
        self._cache: dict[tuple[str, int, str, str], tuple[float, dict[str, Any]]] = {}
        self._cache_lock = threading.Lock()

    @staticmethod
    def _jwt_exp(token: str) -> float:
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
            return float(data.get("exp") or 0)
        except Exception:
            return 0.0

    def _fetch(self, url: str, *, token: str | None = None) -> dict[str, Any]:
        headers = {
            "User-Agent": "HiroYukiBridge/0.1",
            "Accept": "application/json",
            "Origin": self.cfg.amp_web_base,
            "Referer": self.cfg.amp_web_base + "/us/browse",
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.itunes_timeout) as resp:
                raw = resp.read(MAX_AMP_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise BridgeError("upstream_error", f"Apple Music API 返回 HTTP {exc.code}", 502)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BridgeError("upstream_error", f"无法访问 Apple Music API：{clean_one_line(exc, 200)}", 502)
        if len(raw) > MAX_AMP_RESPONSE_BYTES:
            raise BridgeError("upstream_error", "Apple Music API 响应超过大小上限", 502)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            raise BridgeError("upstream_error", "Apple Music API 返回了无效 JSON", 502)
        if not isinstance(parsed, dict):
            raise BridgeError("upstream_error", "Apple Music API 返回了非对象 JSON", 502)
        return parsed

    def _get_text(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
                "Accept": "text/html,application/javascript,*/*",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.itunes_timeout) as resp:
                return resp.read(MAX_AMP_RESPONSE_BYTES + 1).decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            raise BridgeError("upstream_error", f"music.apple.com 返回 HTTP {exc.code}", 502)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BridgeError("upstream_error", f"无法访问 music.apple.com：{clean_one_line(exc, 200)}", 502)

    def _developer_token(self, *, force: bool = False) -> str:
        with self._token_lock:
            now = now_ts()
            if not force and self._token and self._token_exp - 60 > now:
                return self._token
            page = self._get_text(self.cfg.amp_web_base + "/")
            match = AMP_JS_ASSET_RE.search(page)
            if not match:
                raise BridgeError("upstream_error", "music.apple.com 页面未找到播放器脚本", 502)
            bundle = self._get_text(self.cfg.amp_web_base + match.group(0))
            jwt_match = AMP_JWT_RE.search(bundle)
            if not jwt_match:
                raise BridgeError("upstream_error", "播放器脚本中未找到开发者令牌", 502)
            token = jwt_match.group(0)
            exp = self._jwt_exp(token) or (now + 3600)
            self._token = token
            self._token_exp = exp
            return token

    def search(self, query: str, limit: int, country: str, lang: str) -> dict[str, Any]:
        key = (query, limit, country, lang)
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < SEARCH_CACHE_TTL:
                return hit[1]
        params = {"term": query, "types": "songs", "limit": str(limit), "l": lang}
        url = f"{self.cfg.amp_api_base}/v1/catalog/{country}/search?{urllib.parse.urlencode(params)}"
        token = self._developer_token()
        try:
            parsed = self._fetch(url, token=token)
        except BridgeError:
            # Token rotated/expired mid-flight: refresh once and retry.
            token = self._developer_token(force=True)
            parsed = self._fetch(url, token=token)
        results = parsed.get("results") if isinstance(parsed.get("results"), dict) else {}
        songs = results.get("songs") if isinstance(results.get("songs"), dict) else {}
        data = songs.get("data") if isinstance(songs.get("data"), list) else []
        items = [amp_track_from_song(song, country, lang) for song in data if isinstance(song, dict)]
        out = {"results": [t for t in items if t]}
        with self._cache_lock:
            self._cache[key] = (now, out)
            if len(self._cache) > 256:
                oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[:64]
                for k, _ in oldest:
                    self._cache.pop(k, None)
        return out

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.cfg.amp_api_base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        token = self._developer_token()
        try:
            return self._fetch(url, token=token)
        except BridgeError:
            token = self._developer_token(force=True)
            return self._fetch(url, token=token)

    def search_artists(self, query: str, limit: int, country: str, lang: str) -> list[dict[str, Any]]:
        parsed = self._get(
            f"/v1/catalog/{country}/search",
            {"term": query, "types": "artists", "limit": str(limit), "l": lang},
        )
        results = parsed.get("results") if isinstance(parsed.get("results"), dict) else {}
        artists = results.get("artists") if isinstance(results.get("artists"), dict) else {}
        data = artists.get("data") if isinstance(artists.get("data"), list) else []
        items: list[dict[str, Any]] = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            at = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
            name = clean_one_line(at.get("name"), 200)
            aid = str(raw.get("id") or "").strip()
            if not aid or not name:
                continue
            genres = at.get("genreNames") if isinstance(at.get("genreNames"), list) else []
            items.append(
                {
                    "artist_id": aid,
                    "name": name,
                    "genre": clean_one_line(genres[0] if genres else "", 80),
                    "country": country,
                    "url": str(at.get("url") or "").strip(),
                }
            )
        return items

    def artist_albums(self, artist_id: str, country: str, lang: str, limit: int = 200) -> list[dict[str, Any]]:
        albums: list[dict[str, Any]] = []
        offset = 0
        page = 100
        while len(albums) < limit and offset < 1000:
            parsed = self._get(
                f"/v1/catalog/{country}/artists/{artist_id}/albums",
                {"limit": str(page), "offset": str(offset), "l": lang},
            )
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            if not data:
                break
            for raw in data:
                if not isinstance(raw, dict):
                    continue
                at = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
                cid = str(raw.get("id") or "").strip()
                name = clean_one_line(at.get("name"), 300)
                if not cid or not name:
                    continue
                art = at.get("artwork") if isinstance(at.get("artwork"), dict) else {}
                art_url = str(art.get("url") or "").strip()
                if art_url:
                    art_url = art_url.replace("{w}", str(art.get("width") or 100)).replace(
                        "{h}", str(art.get("height") or 100)
                    )
                albums.append(
                    {
                        "album_id": cid,
                        "name": name,
                        "artist": clean_one_line(at.get("artistName"), 200),
                        "track_count": clamp_int(at.get("trackCount"), 0, 0, 999),
                        "release_date": str(at.get("releaseDate") or "")[:10],
                        "genre": clean_one_line(
                            (at.get("genreNames") or [""])[0] if isinstance(at.get("genreNames"), list) else "", 80
                        ),
                        "cover_url": art_url,
                        "view_url": str(at.get("url") or "").split("?")[0],
                        "is_single": bool(at.get("isSingle")),
                        "is_compilation": bool(at.get("isCompilation")),
                        "audio_traits": list(at.get("audioTraits") or []) if isinstance(at.get("audioTraits"), list) else [],
                    }
                )
            if not parsed.get("next"):
                break
            offset += page
        albums.sort(key=lambda a: (a.get("release_date") or "", a.get("name") or ""), reverse=True)
        return albums[:limit]

    def album_tracks(self, album_id: str, country: str, lang: str) -> list[dict[str, Any]]:
        tracks: list[dict[str, Any]] = []
        offset = 0
        page = 100
        while offset < 2000:
            parsed = self._get(
                f"/v1/catalog/{country}/albums/{album_id}/tracks",
                {"limit": str(page), "offset": str(offset), "l": lang},
            )
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            if not data:
                break
            tracks.extend(x for x in data if isinstance(x, dict))
            if not parsed.get("next"):
                break
            offset += page
        return tracks

    def lookup_song(self, track_id: str, country: str, lang: str) -> dict[str, Any] | None:
        tid = re.sub(r"\D", "", str(track_id or ""))
        if not tid:
            return None
        cc = (country or "US").lower()
        parsed = self._get(f"/v1/catalog/{cc}/songs/{tid}", {"l": lang})
        data = parsed.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return amp_track_from_song(data[0], country, lang)
        return None


def amp_track_from_song(song: dict[str, Any], country: str, lang: str) -> dict[str, Any] | None:
    """Map an amp-api song resource onto the iTunes Search item shape."""
    attrs = song.get("attributes") if isinstance(song.get("attributes"), dict) else {}
    track_id = str(song.get("id") or attrs.get("id") or "").strip()
    if not track_id.isdigit() or not attrs:
        return None
    name = clean_one_line(attrs.get("name"), 300)
    artist = clean_one_line(attrs.get("artistName"), 200)
    if not name or not artist:
        return None
    view_url = str(attrs.get("url") or "").strip()
    if view_url:
        # amp-api appends ?l=zh-Hans-CN; the path already carries the storefront.
        parsed_url = urllib.parse.urlsplit(view_url)
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed_url.query) if k != "l"]
        view_url = urllib.parse.urlunsplit(
            (parsed_url.scheme, parsed_url.netloc, parsed_url.path, urllib.parse.urlencode(query), "")
        )
    preview = ""
    previews = attrs.get("previews")
    if isinstance(previews, list):
        for entry in previews:
            if isinstance(entry, dict) and str(entry.get("url") or "").strip():
                preview = str(entry["url"]).strip()
                break
    artwork = ""
    art = attrs.get("artwork")
    if isinstance(art, dict):
        art_url = str(art.get("url") or "").strip()
        if art_url:
            width, height = art.get("width") or 100, art.get("height") or 100
            artwork = art_url.replace("{w}", str(width)).replace("{h}", str(height))
    duration = int(attrs.get("durationInMillis") or 0)
    genres = attrs.get("genreNames")
    return {
        "wrapperType": "track",
        "kind": "song",
        "trackId": int(track_id),
        "trackName": name,
        "artistName": artist,
        "albumArtistName": clean_one_line(attrs.get("albumArtistName") or artist, 200),
        "collectionName": clean_one_line(attrs.get("albumName"), 300),
        "trackTimeMillis": max(0, min(duration, 86_400_000)),
        "trackViewUrl": view_url,
        "artworkUrl100": artwork,
        "previewUrl": preview,
        "country": country,
        "primaryGenreName": clean_one_line((genres or [""])[0] if genres else "", 80),
        "audioLocale": str(attrs.get("audioLocale") or ""),
        "_lang": lang,
    }


def track_from_itunes(item: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    try:
        track_id = str(int(item.get("trackId")))
    except (TypeError, ValueError):
        return None
    title = clean_one_line(item.get("trackName") or item.get("trackCensoredName"), 300)
    artist = clean_one_line(item.get("artistName"), 200)
    view_url = str(item.get("trackViewUrl") or "").strip()
    if not title or not artist or not view_url:
        return None
    try:
        view_url = validate_apple_url(view_url)
    except BridgeError:
        return None
    try:
        duration_ms = int(item.get("trackTimeMillis") or 0)
    except (TypeError, ValueError):
        duration_ms = 0
    preview = str(item.get("previewUrl") or "").strip()
    if preview and not re.match(r"^https?://[A-Za-z0-9.-]+(?::\d+)?/", preview):
        preview = ""
    return {
        "ref_id": f"itunes:{track_id}",
        "track_id": track_id,
        "title": title,
        "artist": artist,
        "artists": [artist],
        "album": clean_one_line(item.get("collectionName"), 300),
        "album_artist": clean_one_line(item.get("albumArtistName") or artist, 200),
        "duration_ms": max(0, min(duration_ms, 86_400_000)),
        "cover_url": upgrade_artwork(item.get("artworkUrl100") or item.get("artworkUrl60")),
        "view_url": view_url,
        "preview_url": preview,
        "platform": "apple_music",
        "platform_label": "Apple Music",
        "qualities": ["alac", "hi-res", "aac"],
        "country": str(item.get("country") or "").upper(),
        "lang": str(item.get("_lang") or ""),
    }


def candidate_from_track(track: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": track["ref_id"],
        "ref_id": track["ref_id"],
        "title": track["title"],
        "artist": track["artist"],
        "artists": list(track["artists"]),
        "album": track["album"],
        "duration_ms": track["duration_ms"],
        "cover_url": track["cover_url"],
        "platform": "apple_music",
        "platform_label": "Apple Music",
        "qualities": list(track["qualities"]),
        "plugin_id": PLUGIN_ID,
    }


# ---------------------------------------------------------------------------
# Bridge core
# ---------------------------------------------------------------------------


class HiroBridge:
    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir = self.cfg.cache_dir / "files"
        self.work_dir = self.cfg.cache_dir / "work"
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_path = self.cfg.cache_dir / "jobs.json"
        self.tracks_path = self.cfg.cache_dir / "tracks.json"
        self.lock = threading.RLock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.token_to_key: dict[str, str] = {}
        self.tracks: dict[str, dict[str, Any]] = {}
        self.itunes = ItunesClient(cfg)
        self.amp = AmpApiClient(cfg)
        self.executor = ThreadPoolExecutor(max_workers=cfg.workers, thread_name_prefix="hiro-job")
        self.stopping = threading.Event()
        self._load_state()
        self.hiro_version = self._probe_hiro_version()

    # ---- persistence -----------------------------------------------------

    def _load_state(self) -> None:
        try:
            raw_tracks = json.loads(self.tracks_path.read_text(encoding="utf-8")) if self.tracks_path.is_file() else {}
            if isinstance(raw_tracks, dict):
                for key, value in list(raw_tracks.items())[-MAX_SEARCH_CACHE:]:
                    if isinstance(value, dict) and value.get("view_url"):
                        self.tracks[str(key)] = value
        except Exception:
            self.tracks = {}
        try:
            raw_jobs = json.loads(self.jobs_path.read_text(encoding="utf-8")) if self.jobs_path.is_file() else {}
        except Exception:
            raw_jobs = {}
        if isinstance(raw_jobs, dict):
            for key, job in raw_jobs.items():
                if not isinstance(job, dict) or not key:
                    continue
                job["key"] = str(key)
                token = self._token_for(str(key))
                job["token"] = token
                path = self.files_dir / str(job.get("file") or "")
                if job.get("status") == "ready":
                    if job.get("file") and path.is_file() and path.stat().st_size > 0:
                        job["size"] = path.stat().st_size
                    else:
                        job["status"] = "error"
                        job["error"] = "缓存的音频文件已丢失，请重新导入"
                elif job.get("status") in ("queued", "running"):
                    job["status"] = "error"
                    job["error"] = "Bridge 重启导致上次下载任务中断，请重新导入"
                self.jobs[str(key)] = job
                self.token_to_key[token] = str(key)
        # Drop orphan files that no ready job references.
        referenced = {str(j.get("file") or "") for j in self.jobs.values() if j.get("status") == "ready"}
        for path in self.files_dir.iterdir():
            if path.is_file() and path.name not in referenced:
                try:
                    path.unlink()
                except OSError:
                    pass
        for path in self.work_dir.iterdir():
            try:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
            except OSError:
                pass
        self._save_jobs_locked()

    def _save_jobs_locked(self) -> None:
        try:
            tmp = self.jobs_path.with_name(f".{self.jobs_path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(self.jobs, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.jobs_path)
        except OSError:
            pass

    def _save_tracks_locked(self) -> None:
        if len(self.tracks) > MAX_SEARCH_CACHE:
            for key in list(self.tracks.keys())[: len(self.tracks) - MAX_SEARCH_CACHE]:
                self.tracks.pop(key, None)
        try:
            tmp = self.tracks_path.with_name(f".{self.tracks_path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(self.tracks, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.tracks_path)
        except OSError:
            pass

    def _probe_hiro_version(self) -> str:
        if not (shutil.which(self.cfg.hiro_bin) or Path(self.cfg.hiro_bin).is_file()):
            return "unavailable"
        try:
            proc = subprocess.run(
                [self.cfg.hiro_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=8,
                cwd=str(self.cfg.state_dir),
            )
        except Exception:
            return "unavailable"
        text = clean_one_line((proc.stdout or proc.stderr or ""), 120)
        return text or ("ok" if proc.returncode == 0 else "unavailable")

    # ---- tokens / hashing ------------------------------------------------

    def _token_for(self, key: str) -> str:
        return hmac.new(self.cfg.token.encode("utf-8"), f"file:{key}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]

    def _job_key(self, url: str, quality: str) -> str:
        return hashlib.sha256(f"{url}\n{quality}".encode("utf-8")).hexdigest()[:24]

    # ---- health / search -------------------------------------------------

    def detect_account_country(self) -> str:
        """Read the Apple Music account storefront from Hiro's persisted state."""
        for name in ("session.json", "store.json", "device.json"):
            path = self.cfg.state_dir / name
            try:
                if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            candidates: list[Any] = []
            if isinstance(data, dict):
                candidates.extend([data.get("storefront"), data.get("store_front")])
                for key in ("store", "device", "account", "session", "profile"):
                    sub = data.get(key)
                    if isinstance(sub, dict):
                        candidates.extend([sub.get("storefront"), sub.get("store_front")])
            for value in candidates:
                m = re.match(r"^\s*(\d{5,})", str(value or ""))
                if m and m.group(1) in STOREFRONT_COUNTRY_CODES:
                    return STOREFRONT_COUNTRY_CODES[m.group(1)]
        return ""

    def effective_search_country(self) -> str:
        if re.match(r"^[A-Z]{2}$", self.cfg.search_country):
            return self.cfg.search_country
        return self.detect_account_country() or "US"

    def health(self) -> dict[str, Any]:
        with self.lock:
            counts: dict[str, int] = {}
            ready_bytes = 0
            for job in self.jobs.values():
                st = str(job.get("status") or "unknown")
                counts[st] = counts.get(st, 0) + 1
                if st == "ready":
                    ready_bytes += int(job.get("size") or 0)
            ready_jobs = counts.get("ready", 0)
            total_jobs = len(self.jobs)
        session_ready = (self.cfg.state_dir / "session.json").is_file() or (self.cfg.state_dir / "store.json").is_file()
        effective_country = self.effective_search_country()
        return {
            "ok": True,
            "service": SERVICE,
            "version": VERSION,
            "plugin_id": PLUGIN_ID,
            "hiro_bin": self.cfg.hiro_bin,
            "hiro_available": self.hiro_version != "unavailable",
            "hiro_version": self.hiro_version,
            "state_ready": session_ready,
            "state_dir": str(self.cfg.state_dir),
            "search_country": effective_country,
            "search_country_mode": self.cfg.search_country,
            "account_storefront": self.detect_account_country(),
            "default_quality": self.cfg.default_quality,
            "output_format": self.cfg.output_format,
            "workers": self.cfg.workers,
            "cache": {
                "ready_jobs": ready_jobs,
                "total_jobs": total_jobs,
                "ready_bytes": ready_bytes,
                "max_bytes": self.cfg.cache_max_bytes,
            },
            "jobs": counts,
            "itunes_base": self.cfg.itunes_base,
            "search_engine": "amp-api" if self.cfg.amp_search else "itunes",
            "amp_api_base": self.cfg.amp_api_base,
            "amp_lang": self.cfg.amp_lang,
        }

    def _remember_track(self, track: dict[str, Any], *, persist: bool = True) -> None:
        with self.lock:
            self.tracks[track["ref_id"]] = track
            if track.get("track_id"):
                self.tracks[str(track["track_id"])] = track
            if track.get("view_url"):
                self.tracks[str(track["view_url"])] = track
            if persist:
                self._save_tracks_locked()

    def search(self, query: str, limit: int, country: str | None) -> dict[str, Any]:
        q = clean_one_line(query, 200)
        if not q:
            raise BridgeError("invalid_request", "搜索关键词不能为空")
        limit = clamp_int(limit, 10, 1, 30)
        raw_country = str(country or "").strip().upper()
        if raw_country and raw_country != "AUTO" and re.match(r"^[A-Z]{2}$", raw_country):
            cc = raw_country
        else:
            cc = self.effective_search_country()
        search_engine = "itunes"
        parsed: dict[str, Any] | None = None
        if self.cfg.amp_search:
            try:
                parsed = self.amp.search(q, limit, cc, self.cfg.amp_lang)
                search_engine = "amp-api"
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(
                    f"[hiro-bridge] amp-api search failed, falling back to iTunes: {clean_one_line(exc, 200)}\n"
                )
                sys.stderr.flush()
        if parsed is None:
            parsed = self.itunes.search(q, limit, cc)
        results = parsed.get("results")
        items: list[dict[str, Any]] = []
        if isinstance(results, list):
            for item in results:
                track = track_from_itunes(item)
                if not track:
                    continue
                self._remember_track(track, persist=False)
                items.append(candidate_from_track(track))
                if len(items) >= limit:
                    break
        if items:
            with self.lock:
                self._save_tracks_locked()
        return {
            "items": items,
            "platforms": [{"id": "apple_music", "label": "Apple Music"}],
            "errors": [],
            "country": cc,
            "search_engine": search_engine,
            "lang": self.cfg.amp_lang if search_engine == "amp-api" else "",
        }

    # ---- catalog discovery for artist subscriptions ----------------------

    def catalog_search_artists(self, query: str, limit: int) -> dict[str, Any]:
        q = clean_one_line(query, 200)
        if not q:
            raise BridgeError("invalid_request", "歌手搜索关键词不能为空")
        limit = clamp_int(limit, 10, 1, 25)
        country = self.effective_search_country()
        if self.cfg.amp_search:
            try:
                items = self.amp.search_artists(q, limit, country, self.cfg.amp_lang)
                if items:
                    return {"items": items, "country": country, "search_engine": "amp-api"}
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(
                    f"[hiro-bridge] amp-api artist search failed, falling back to iTunes: {clean_one_line(exc, 200)}\n"
                )
                sys.stderr.flush()
        params: dict[str, Any] = {
            "term": q,
            "media": "music",
            "entity": "musicArtist",
            "limit": str(limit),
            "country": country,
        }
        parsed = self.itunes._get_json("/search", params)
        items: list[dict[str, Any]] = []
        for raw in parsed.get("results") if isinstance(parsed.get("results"), list) else []:
            if not isinstance(raw, dict) or not raw.get("artistId"):
                continue
            name = clean_one_line(raw.get("artistName"), 200)
            if not name:
                continue
            items.append(
                {
                    "artist_id": str(raw.get("artistId")),
                    "name": name,
                    "genre": clean_one_line(raw.get("primaryGenreName"), 80),
                    "country": country,
                }
            )
        return {"items": items, "country": country, "search_engine": "itunes"}

    def catalog_artist_albums(self, artist_id: str, limit: int = 200) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid:
            raise BridgeError("invalid_request", "artist_id 无效")
        limit = clamp_int(limit, 200, 1, 200)
        country = self.effective_search_country()
        if self.cfg.amp_search:
            try:
                albums = self.amp.artist_albums(aid, country, self.cfg.amp_lang, limit)
                if albums:
                    return {"artist_id": aid, "items": albums, "country": country, "search_engine": "amp-api"}
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(
                    f"[hiro-bridge] amp-api artist albums failed, falling back to iTunes: {clean_one_line(exc, 200)}\n"
                )
                sys.stderr.flush()
        parsed = self.itunes._get_json(
            "/lookup",
            {"id": aid, "entity": "album", "limit": str(limit), "country": country, "sort": "recent"},
        )
        seen: set[str] = set()
        albums: list[dict[str, Any]] = []
        for raw in parsed.get("results") if isinstance(parsed.get("results"), list) else []:
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("collectionId") or "").strip()
            name = clean_one_line(raw.get("collectionName"), 300)
            if not cid or not name or cid in seen or raw.get("wrapperType") not in ("collection", None):
                continue
            if raw.get("wrapperType") is None and not raw.get("trackCount"):
                continue
            seen.add(cid)
            albums.append(
                {
                    "album_id": cid,
                    "name": name,
                    "artist": clean_one_line(raw.get("artistName"), 200),
                    "track_count": clamp_int(raw.get("trackCount"), 0, 0, 999),
                    "release_date": str(raw.get("releaseDate") or "")[:10],
                    "genre": clean_one_line(raw.get("primaryGenreName"), 80),
                    "cover_url": upgrade_artwork(raw.get("artworkUrl100") or raw.get("artworkUrl60")),
                    "view_url": str(raw.get("collectionViewUrl") or "").strip(),
                }
            )
        albums.sort(key=lambda a: (a.get("release_date") or "", a.get("name") or ""), reverse=True)
        return {"artist_id": aid, "items": albums, "country": country, "search_engine": "itunes"}

    def catalog_album_tracks(self, album_id: str) -> dict[str, Any]:
        cid = re.sub(r"\D", "", str(album_id or ""))
        if not cid:
            raise BridgeError("invalid_request", "album_id 无效")
        country = self.effective_search_country()
        tracks: list[dict[str, Any]] = []
        if self.cfg.amp_search:
            try:
                raw_songs = self.amp.album_tracks(cid, country, self.cfg.amp_lang)
                for raw in raw_songs:
                    item = amp_track_from_song(raw, country, self.cfg.amp_lang)
                    track = track_from_itunes(item or {})
                    if not track:
                        continue
                    attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
                    track["track_no"] = clamp_int(attrs.get("trackNumber"), 0, 0, 999)
                    track["disc_no"] = clamp_int(attrs.get("discNumber"), 0, 0, 99)
                    track["release_date"] = str(attrs.get("releaseDate") or "")[:10]
                    track["genre"] = clean_one_line(
                        (attrs.get("genreNames") or [""])[0] if isinstance(attrs.get("genreNames"), list) else "", 80
                    )
                    track["album_artist"] = clean_one_line(attrs.get("albumArtistName"), 200)
                    track["isrc"] = clean_one_line(attrs.get("isrc"), 32)
                    track["audio_traits"] = list(attrs.get("audioTraits") or []) if isinstance(attrs.get("audioTraits"), list) else []
                    track["has_lyrics"] = bool(attrs.get("hasLyrics"))
                    self._remember_track(track, persist=False)
                    tracks.append(track)
                if tracks:
                    with self.lock:
                        self._save_tracks_locked()
                    tracks.sort(key=lambda t: (t.get("disc_no") or 0, t.get("track_no") or 0, t["title"]))
                    return {"album_id": cid, "items": tracks, "country": country, "search_engine": "amp-api"}
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(
                    f"[hiro-bridge] amp-api album tracks failed, falling back to iTunes: {clean_one_line(exc, 200)}\n"
                )
                sys.stderr.flush()
                tracks = []
        parsed = self.itunes._get_json(
            "/lookup",
            {"id": cid, "entity": "song", "limit": "200", "country": country},
        )
        for raw in parsed.get("results") if isinstance(parsed.get("results"), list) else []:
            if not isinstance(raw, dict):
                continue
            if raw.get("wrapperType") != "track" and raw.get("kind") != "song":
                continue
            track = track_from_itunes(raw)
            if not track:
                continue
            track["track_no"] = clamp_int(raw.get("trackNumber"), 0, 0, 999)
            track["disc_no"] = clamp_int(raw.get("discNumber"), 0, 0, 99)
            track["release_date"] = str(raw.get("releaseDate") or "")[:10]
            track["genre"] = clean_one_line(raw.get("primaryGenreName"), 80)
            track["album_artist"] = clean_one_line(raw.get("artistName"), 200)
            self._remember_track(track, persist=False)
            tracks.append(track)
        if tracks:
            with self.lock:
                self._save_tracks_locked()
        tracks.sort(key=lambda t: (t.get("disc_no") or 0, t.get("track_no") or 0, t["title"]))
        return {"album_id": cid, "items": tracks, "country": country, "search_engine": "itunes"}

    # ---- catalog resolve -------------------------------------------------

    def _lookup_track_localized(self, track_id: str) -> dict[str, Any] | None:
        cc = self.effective_search_country()
        if self.cfg.amp_search:
            try:
                amp_item = self.amp.lookup_song(track_id, cc, self.cfg.amp_lang)
                track = track_from_itunes(amp_item or {})
                if track:
                    return track
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(
                    f"[hiro-bridge] amp-api song lookup failed for {track_id}, falling back to iTunes: {clean_one_line(exc, 200)}\n"
                )
                sys.stderr.flush()
        item = self.itunes.lookup(track_id, cc)
        return track_from_itunes(item or {})

    @staticmethod
    def _apply_localized_hints(
        track: dict[str, Any],
        req_title: str,
        req_artist: str,
        req_album: str,
    ) -> dict[str, Any]:
        out = dict(track)
        # When track metadata came from non-localized iTunes (e.g. US English names)
        # but the caller already passed localized CJK metadata for this exact song ID,
        # prefer the caller's localized names so embedded tags match Yuki's target.
        if not out.get("lang"):
            if req_title and has_cjk(req_title) and not has_cjk(out.get("title")):
                out["title"] = req_title
            if req_artist and has_cjk(req_artist) and not has_cjk(out.get("artist")):
                out["artist"] = req_artist
                out["artists"] = [req_artist]
                out["album_artist"] = req_artist
            if req_album and has_cjk(req_album) and not has_cjk(out.get("album")):
                out["album"] = req_album
        if not out.get("album") and req_album:
            out["album"] = req_album
        if not out.get("album_artist"):
            out["album_artist"] = out.get("artist") or ""
        return out

    def _track_from_ref(self, payload: dict[str, Any]) -> dict[str, Any]:
        ref = str(
            payload.get("ref_id")
            or payload.get("source_ref")
            or payload.get("id")
            or payload.get("url")
            or ""
        ).strip()
        title = clean_one_line(payload.get("title"), 300)
        artist = clean_one_line(payload.get("artist"), 200)
        album = clean_one_line(payload.get("album"), 300)

        # 1) Direct Apple Music URL.
        if ref.startswith("http://") or ref.startswith("https://"):
            view_url = validate_apple_url(ref)
            track_id = extract_apple_track_id(view_url)
            with self.lock:
                cached = self.tracks.get(view_url) or (self.tracks.get(track_id) if track_id else None)
            if cached and cached.get("view_url") == view_url:
                if self.cfg.amp_search and track_id and not cached.get("lang"):
                    upgraded = self._lookup_track_localized(track_id)
                    if upgraded and upgraded.get("lang"):
                        upgraded["view_url"] = view_url
                        self._remember_track(upgraded)
                        return self._apply_localized_hints(upgraded, title, artist, album)
                return self._apply_localized_hints(cached, title, artist, album)
            if track_id:
                track = self._lookup_track_localized(track_id)
                if track:
                    track["view_url"] = view_url
                    self._remember_track(track)
                    return self._apply_localized_hints(track, title, artist, album)
            if title and artist:
                return {
                    "ref_id": view_url,
                    "track_id": track_id,
                    "title": title,
                    "artist": artist,
                    "artists": [artist],
                    "album": album,
                    "album_artist": artist,
                    "duration_ms": clamp_int(payload.get("duration_ms"), 0, 0, 86_400_000),
                    "cover_url": "",
                    "view_url": view_url,
                    "preview_url": "",
                    "platform": "apple_music",
                    "platform_label": "Apple Music",
                    "qualities": ["alac", "hi-res", "aac"],
                    "country": "",
                }
            raise BridgeError("not_found", "无法解析该 Apple Music 链接的曲目元数据", 404)

        # 2) iTunes track id (`itunes:123` or plain digits).
        track_id = ""
        if ref.lower().startswith("itunes:"):
            track_id = re.sub(r"\D", "", ref.split(":", 1)[1])
        elif ref.isdigit():
            track_id = ref
        if track_id:
            with self.lock:
                cached = self.tracks.get(f"itunes:{track_id}")
            if cached:
                if self.cfg.amp_search and not cached.get("lang"):
                    upgraded = self._lookup_track_localized(track_id)
                    if upgraded and upgraded.get("lang"):
                        self._remember_track(upgraded)
                        return self._apply_localized_hints(upgraded, title, artist, album)
                return self._apply_localized_hints(cached, title, artist, album)
            track = self._lookup_track_localized(track_id)
            if track:
                self._remember_track(track)
                return self._apply_localized_hints(track, title, artist, album)
            raise BridgeError("not_found", f"iTunes 曲目 {track_id} 不存在或不可用", 404)

        # 3) Fallback: search by title + artist (never used for arbitrary URLs).
        if title:
            q = f"{title} {artist}".strip()
            parsed = self.itunes.search(q, 1, self.effective_search_country())
            results = parsed.get("results")
            if isinstance(results, list) and results:
                track = track_from_itunes(results[0])
                if track:
                    self._remember_track(track)
                    return self._apply_localized_hints(track, title, artist, album)
        raise BridgeError("invalid_request", "缺少可解析的 ref_id（或 title）", 400)

    def _resolve_preview(self, track: dict[str, Any]) -> dict[str, Any]:
        preview = str(track.get("preview_url") or "").strip()
        if not preview:
            raise BridgeError("not_found", "该曲目没有可用的 Apple 公开试听片段", 404)
        return {
            "download_url": preview,
            "stream_url": preview,
            "preview_url": preview,
            "mime_hint": "audio/mp4",
            "mime_type": "audio/mp4",
            "file_ext": "m4a",
            "filename": sanitize_filename(f"{track['artist']} - {track['title']}") + ".m4a",
            "title": track["title"],
            "artist": track["artist"],
            "artists": list(track["artists"]),
            "album": track.get("album") or "",
            "duration_ms": int(track.get("duration_ms") or 0),
            "cover_url": track.get("cover_url") or "",
            "platform": "apple_music",
            "platform_label": "Apple Music",
            "qualities": ["aac"],
            "quality": "standard",
            "quality_label": "standard",
            "resolved_by_plugin_id": PLUGIN_ID,
            "expires_in_secs": 900,
            "requires_custom_headers": False,
            "mode": "preview",
            "ref_id": track["ref_id"],
        }

    def _resolve_download(self, payload: dict[str, Any], track: dict[str, Any], public_base: str) -> dict[str, Any]:
        pref = str(payload.get("preferred_quality") or payload.get("quality") or "").strip().lower()
        floor = str(payload.get("min_quality_floor") or "").strip().lower()
        if floor in ("hires", "hi-res", "master"):
            quality = "hi-res"
        elif pref in QUALITY_ALIASES:
            quality = QUALITY_ALIASES[pref]
        else:
            quality = self.cfg.default_quality
        if quality not in VALID_HIRO_QUALITIES:
            quality = self.cfg.default_quality
        result = self._ensure_job(track, quality)
        if result.get("status") == "error" and int(result.get("attempts") or 0) >= self.cfg.max_attempts:
            raise BridgeError("download_failed", f"Hiro 下载失败：{clean_one_line(result.get('error'), 300)}", 502)
        token = result["token"]
        base = (self.cfg.public_base or public_base).rstrip("/")
        filename = result.get("filename") or (sanitize_filename(f"{track['artist']} - {track['title']}") + ".m4a")
        file_url = f"{base}/file/{token}?name={urllib.parse.quote(filename)}"
        preview = str(track.get("preview_url") or "").strip()
        return {
            "download_url": file_url,
            "stream_url": file_url,
            "preview_url": preview or file_url,
            "mime_hint": "audio/mp4",
            "mime_type": "audio/mp4",
            "file_ext": "m4a",
            "filename": filename,
            "title": track["title"],
            "artist": track["artist"],
            "artists": list(track["artists"]),
            "album": track.get("album") or "",
            "duration_ms": int(track.get("duration_ms") or 0),
            "cover_url": track.get("cover_url") or "",
            "platform": "apple_music",
            "platform_label": "Apple Music",
            "qualities": [quality],
            "quality": quality,
            "quality_label": quality,
            "resolved_by_plugin_id": PLUGIN_ID,
            "expires_in_secs": 3600,
            "requires_custom_headers": False,
            "mode": "download",
            "ref_id": track["ref_id"],
            "job_status": result.get("status"),
            "job_progress": {
                "status": result.get("status"),
                "attempts": int(result.get("attempts") or 0),
                "file_url": file_url,
            },
        }

    def resolve(self, payload: dict[str, Any], public_base: str) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeError("invalid_request", "resolve 请求必须是 JSON 对象")
        track = self._track_from_ref(payload)
        pref = str(payload.get("preferred_quality") or "").strip().lower()
        purpose = str(payload.get("purpose") or "").strip().lower()
        preview_mode = (
            payload.get("preview_only") is True
            or payload.get("force_preview") is True
            or pref in ("standard", "preview")
            or purpose in ("preview", "stream")
        )
        if preview_mode:
            return self._resolve_preview(track)
        return self._resolve_download(payload, track, public_base)

    # ---- jobs ------------------------------------------------------------

    @staticmethod
    def _desired_tag_meta(src: dict[str, Any]) -> dict[str, str]:
        meta: dict[str, str] = {}
        title = clean_one_line(src.get("title"), 300)
        artist = clean_one_line(src.get("artist"), 200)
        album = clean_one_line(src.get("album"), 300)
        album_artist = clean_one_line(src.get("album_artist") or artist, 200)
        if title:
            meta["title"] = title
        if artist:
            meta["artist"] = artist
        if album:
            meta["album"] = album
        if album_artist:
            meta["album_artist"] = album_artist
        return meta

    @staticmethod
    def _ffmpeg_metadata_args(meta: dict[str, str]) -> list[str]:
        args: list[str] = []
        for k in ("title", "artist", "album", "album_artist"):
            val = meta.get(k)
            if val:
                args.extend(["-metadata", f"{k}={val}"])
        return args

    def _retag_file_copy(self, src: Path, dst: Path, meta: dict[str, str]) -> bool:
        if not meta:
            return False
        ext = src.suffix.lower()
        cmd = [
            self.cfg.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-vn",
            "-c:a",
            "copy",
            "-map_metadata",
            "0",
            *self._ffmpeg_metadata_args(meta),
        ]
        if ext in (".m4a", ".mp4"):
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(dst))
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=min(self.cfg.job_timeout_secs, 120),
                env=os.environ.copy(),
            )
            if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                return True
            sys.stderr.write(f"[ffmpeg] metadata copy retag failed for {src.name}: {(proc.stderr or '')[-300:]}\n")
            sys.stderr.flush()
            return False
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"[ffmpeg] metadata copy retag error for {src.name}: {clean_one_line(exc, 200)}\n")
            sys.stderr.flush()
            return False

    def _maybe_schedule_retag_locked(self, key: str) -> bool:
        job = self.jobs.get(key)
        if not job or job.get("status") != "ready":
            return False
        if self.cfg.output_format != "flac":
            return False
        path = self.files_dir / str(job.get("file") or "")
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        if path.suffix.lower() not in (".flac", ".m4a", ".mp4"):
            return False
        desired_meta = self._desired_tag_meta(job)
        if not desired_meta or job.get("tagged_meta") == desired_meta:
            return False
        job.update({"status": "queued", "retag_only": True, "error": None, "updated_at": now_ts()})
        self._save_jobs_locked()
        return True

    def _ensure_job(self, track: dict[str, Any], quality: str) -> dict[str, Any]:
        url = track["view_url"]
        key = self._job_key(url, quality)
        submit = False
        with self.lock:
            job = self.jobs.get(key)
            if job is None:
                token = self._token_for(key)
                job = {
                    "key": key,
                    "token": token,
                    "url": url,
                    "quality": quality,
                    "ref_id": track.get("ref_id") or "",
                    "title": track.get("title") or "",
                    "artist": track.get("artist") or "",
                    "album": track.get("album") or "",
                    "album_artist": track.get("album_artist") or track.get("artist") or "",
                    "duration_ms": int(track.get("duration_ms") or 0),
                    "filename": sanitize_filename(f"{track.get('artist') or ''} - {track.get('title') or ''}") + ".m4a",
                    "status": "queued",
                    "retag_only": False,
                    "tagged_meta": None,
                    "attempts": 0,
                    "error": None,
                    "file": "",
                    "size": 0,
                    "mime": "audio/mp4",
                    "created_at": now_ts(),
                    "updated_at": now_ts(),
                }
                self.jobs[key] = job
                self.token_to_key[token] = key
                submit = True
                self._save_jobs_locked()
            elif job.get("status") == "ready":
                for field in ("title", "artist", "album", "album_artist"):
                    val = clean_one_line(track.get(field), 300)
                    if val:
                        job[field] = val
                path = self.files_dir / str(job.get("file") or "")
                if not path.is_file() or path.stat().st_size <= 0:
                    job.update({"status": "queued", "retag_only": False, "tagged_meta": None, "error": None, "attempts": 0, "file": ""})
                    submit = True
                    self._save_jobs_locked()
                elif self._maybe_schedule_retag_locked(key):
                    submit = True
                else:
                    self._save_jobs_locked()
            elif job.get("status") == "error":
                for field in ("title", "artist", "album", "album_artist"):
                    val = clean_one_line(track.get(field), 300)
                    if val:
                        job[field] = val
                if int(job.get("attempts") or 0) < self.cfg.max_attempts:
                    job.update({"status": "queued", "retag_only": False, "error": None, "updated_at": now_ts()})
                    submit = True
                self._save_jobs_locked()
            result = dict(job)
        if submit and not self.stopping.is_set():
            self.executor.submit(self._run_job, key)
        return result

    def _run_job(self, key: str) -> None:
        with self.lock:
            job = self.jobs.get(key)
            if not job or job.get("status") != "queued":
                return
            retag_only = bool(job.get("retag_only"))
            existing_file = str(job.get("file") or "")
            desired_meta = self._desired_tag_meta(job)
            job["status"] = "running"
            if not retag_only:
                job["attempts"] = int(job.get("attempts") or 0) + 1
            job["error"] = None
            job["updated_at"] = now_ts()
            url = str(job["url"])
            quality = str(job["quality"])
            self._save_jobs_locked()

        work = self.work_dir / key
        try:
            # Fast path: already-cached file whose embedded tags need updating
            # (e.g. US-storefront English tags -> Apple official localized tags).
            if retag_only and existing_file:
                existing = self.files_dir / existing_file
                if existing.is_file() and existing.stat().st_size > 0:
                    shutil.rmtree(work, ignore_errors=True)
                    work.mkdir(parents=True, exist_ok=True)
                    ext = existing.suffix.lower() or ".flac"
                    retagged = work / f"retagged{ext}"
                    tagged_ok = self._retag_file_copy(existing, retagged, desired_meta)
                    if tagged_ok:
                        os.replace(str(retagged), str(existing))
                    with self.lock:
                        job = self.jobs.get(key)
                        if not job:
                            return
                        updates: dict[str, Any] = {
                            "status": "ready",
                            "retag_only": False,
                            "size": existing.stat().st_size,
                            "filename": sanitize_filename(f"{job.get('artist') or ''} - {job.get('title') or ''}") + ext,
                            "error": None,
                            "updated_at": now_ts(),
                        }
                        if tagged_ok:
                            updates["tagged_meta"] = desired_meta
                        job.update(updates)
                        self._save_jobs_locked()
                    return
                with self.lock:
                    job = self.jobs.get(key)
                    if job:
                        job["retag_only"] = False
                        job["attempts"] = int(job.get("attempts") or 0) + 1
                        self._save_jobs_locked()

            # Yuki only forwards preferred_quality (not min_quality_floor), so the
            # requested hi-res is best-effort. If the track has no Hi-Res variant,
            # step down within the same job instead of failing before Yuki's own
            # quality floor gate gets a chance to accept a normal lossless file.
            if quality == "hi-res":
                quality_chain = ["hi-res", "alac", "aac"]
            elif quality == "alac":
                quality_chain = ["alac", "aac"]
            else:
                quality_chain = [quality]
            chosen: Path | None = None
            effective_quality = quality
            last_message = "hiro 未生成可用的音频文件"
            for q in quality_chain:
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir(parents=True, exist_ok=True)
                out_path = work / "output.m4a"
                cmd = [
                    self.cfg.hiro_bin,
                    "run",
                    url,
                    "-o",
                    str(out_path),
                    "--quality",
                    q,
                    "--state",
                    str(self.cfg.state_dir),
                    "--overwrite",
                    "--no-sidecars",
                    *self.cfg.hiro_extra_args,
                ]
                proc = subprocess.run(
                    cmd,
                    cwd=str(work),
                    capture_output=True,
                    text=True,
                    timeout=self.cfg.job_timeout_secs,
                    env=os.environ.copy(),
                )
                stdout_tail = (proc.stdout or "")[-1200:]
                stderr_tail = (proc.stderr or "")[-1200:]
                chosen = None
                if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                    chosen = out_path
                elif proc.returncode == 0:
                    candidates = [
                        p
                        for p in work.rglob("*")
                        if p.is_file() and p.suffix.lower() in AUDIO_MIME and p.stat().st_size > 1024
                    ]
                    if candidates:
                        chosen = max(candidates, key=lambda p: p.stat().st_size)
                if chosen is not None and chosen.stat().st_size > 0:
                    effective_quality = q
                    break
                message = stderr_tail.strip() or stdout_tail.strip() or "hiro 未生成可用的音频文件"
                last_message = f"hiro exit={proc.returncode} (quality={q}): {message[-700:]}"
                low = (stderr_tail + "\n" + stdout_tail).lower()
                if q != quality_chain[-1] and "no variant matches" in low:
                    continue
                raise RuntimeError(last_message)
            if chosen is None or chosen.stat().st_size <= 0:
                raise RuntimeError(last_message)
            tagged_meta: dict[str, str] | None = None
            if self.cfg.output_format == "flac" and effective_quality in ("hi-res", "alac"):
                flac_out = work / "output.flac"
                try:
                    conv = subprocess.run(
                        [
                            self.cfg.ffmpeg_bin,
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-i",
                            str(chosen),
                            "-map",
                            "0:a:0",
                            "-vn",
                            "-c:a",
                            "flac",
                            "-compression_level",
                            "5",
                            "-map_metadata",
                            "0",
                            *self._ffmpeg_metadata_args(desired_meta),
                            str(flac_out),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=min(self.cfg.job_timeout_secs, 300),
                        env=os.environ.copy(),
                    )
                    if conv.returncode == 0 and flac_out.is_file() and flac_out.stat().st_size > 0:
                        chosen = flac_out
                        tagged_meta = desired_meta or None
                    else:
                        sys.stderr.write(f"[ffmpeg] FLAC transcode failed for {key}: {(conv.stderr or '')[-300:]}\n")
                        sys.stderr.flush()
                except Exception as exc:
                    sys.stderr.write(f"[ffmpeg] FLAC transcode error for {key}: {clean_one_line(exc, 200)}\n")
                    sys.stderr.flush()
            elif self.cfg.output_format == "flac" and desired_meta and chosen.suffix.lower() in (".m4a", ".mp4"):
                retagged = work / f"tagged{chosen.suffix.lower()}"
                if self._retag_file_copy(chosen, retagged, desired_meta):
                    chosen = retagged
                    tagged_meta = desired_meta
            ext = chosen.suffix.lower() or ".m4a"
            if ext not in AUDIO_MIME:
                ext = ".m4a"
            dest = self.files_dir / f"{key}{ext}"
            os.replace(str(chosen), str(dest))
            with self.lock:
                job = self.jobs.get(key)
                if not job:
                    return
                job.update(
                    {
                        "status": "ready",
                        "retag_only": False,
                        "tagged_meta": tagged_meta,
                        "file": dest.name,
                        "size": dest.stat().st_size,
                        "mime": AUDIO_MIME.get(ext, "audio/mp4"),
                        "filename": sanitize_filename(f"{job.get('artist') or ''} - {job.get('title') or ''}") + ext,
                        "effective_quality": effective_quality,
                        "error": None,
                        "updated_at": now_ts(),
                    }
                )
                self._save_jobs_locked()
        except subprocess.TimeoutExpired:
            self._mark_failed(key, f"Hiro 下载超时（>{int(self.cfg.job_timeout_secs)} 秒）")
        except Exception as exc:  # noqa: BLE001
            self._mark_failed(key, self.cfg.redact(clean_one_line(exc, 900)))
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self.cleanup_cache()

    def _mark_failed(self, key: str, message: str) -> None:
        with self.lock:
            job = self.jobs.get(key)
            if not job:
                return
            job.update({"status": "error", "error": message, "updated_at": now_ts()})
            self._save_jobs_locked()

    def _maybe_refresh_job_meta_from_amp(self, key: str) -> None:
        """If a legacy cached job has no tagged_meta and non-CJK title, try upgrading its metadata via amp-api."""
        with self.lock:
            job = self.jobs.get(key)
            if not job or job.get("status") != "ready" or job.get("tagged_meta"):
                return
            if not self.cfg.amp_search or has_cjk(job.get("title")):
                return
            ref_id = str(job.get("ref_id") or "")
            url = str(job.get("url") or "")
        track_id = ""
        if ref_id.lower().startswith("itunes:"):
            track_id = re.sub(r"\D", "", ref_id.split(":", 1)[1])
        elif ref_id.isdigit():
            track_id = ref_id
        elif url:
            track_id = extract_apple_track_id(url)
        if not track_id:
            return
        upgraded = self._lookup_track_localized(track_id)
        if not upgraded or not upgraded.get("lang"):
            return
        self._remember_track(upgraded)
        with self.lock:
            job = self.jobs.get(key)
            if not job:
                return
            for field in ("title", "artist", "album", "album_artist"):
                val = clean_one_line(upgraded.get(field), 300)
                if val:
                    job[field] = val
            self._save_jobs_locked()

    def wait_for_job(self, token: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.cfg.file_wait_secs
        checked_retag = False
        while True:
            submit_key: str | None = None
            with self.lock:
                key = self.token_to_key.get(token)
                job = dict(self.jobs.get(key) or {}) if key else {}
            if not job:
                raise BridgeError("not_found", "文件令牌不存在或已失效", 404)
            status = job.get("status")
            if status == "ready":
                if not checked_retag and key and self.cfg.output_format == "flac":
                    checked_retag = True
                    # Yuki's Retry button requests /file/<token> directly without calling /resolve;
                    # ensure legacy cached files still get localized tags embedded before streaming.
                    self._maybe_refresh_job_meta_from_amp(key)
                    with self.lock:
                        if self._maybe_schedule_retag_locked(key):
                            submit_key = key
                    if submit_key and not self.stopping.is_set():
                        self.executor.submit(self._run_job, submit_key)
                        time.sleep(0.05)
                        continue
                return job
            if status == "error":
                raise BridgeError("download_failed", f"Hiro 下载失败：{clean_one_line(job.get('error'), 500)}", 502)
            if time.monotonic() >= deadline:
                raise BridgeError("timeout", "等待 Hiro 完成下载超时，请稍后重试", 504)
            time.sleep(0.2)

    def get_job(self, key: str) -> dict[str, Any] | None:
        with self.lock:
            job = self.jobs.get(key)
            return dict(job) if job else None

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: float(j.get("created_at") or 0), reverse=True)
            return [
                {
                    "id": j.get("key"),
                    "status": j.get("status"),
                    "title": j.get("title"),
                    "artist": j.get("artist"),
                    "quality": j.get("quality"),
                    "size": j.get("size"),
                    "attempts": j.get("attempts"),
                    "error": j.get("error"),
                    "updated_at": j.get("updated_at"),
                }
                for j in jobs[: max(1, min(limit, 200))]
            ]

    def cleanup_cache(self) -> dict[str, Any]:
        removed = 0
        freed = 0
        now = now_ts()
        with self.lock:
            ready = [j for j in self.jobs.values() if j.get("status") == "ready" and j.get("file")]
            referenced = {str(j.get("file")) for j in ready}
            # Orphan files.
            for path in list(self.files_dir.iterdir()):
                if path.is_file() and path.name not in referenced:
                    try:
                        freed += path.stat().st_size
                        path.unlink()
                        removed += 1
                    except OSError:
                        pass
            entries = []
            total = 0
            for job in ready:
                path = self.files_dir / str(job.get("file"))
                if not path.is_file():
                    job.update({"status": "error", "error": "缓存文件丢失", "file": ""})
                    continue
                st = path.stat()
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, path, job))
            entries.sort(key=lambda e: e[0])
            for mtime, size, path, job in entries:
                expired = now - mtime > self.cfg.cache_ttl_secs
                too_big = total > self.cfg.cache_max_bytes
                if not (expired or too_big):
                    continue
                if self.stopping.is_set() and not expired:
                    continue
                try:
                    path.unlink()
                    total -= size
                    freed += size
                    removed += 1
                    job.update({"status": "error", "error": "缓存已清理，请重新导入", "file": "", "size": 0})
                except OSError:
                    pass
            if removed:
                self._save_jobs_locked()
        return {"ok": True, "removed": removed, "freed_bytes": freed}

    def shutdown(self) -> None:
        self.stopping.set()
        self.executor.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HiroBridge/0.1"
    sys_version = ""

    @property
    def bridge(self) -> HiroBridge:
        return self.server.bridge  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        try:
            text = fmt % args
        except Exception:
            text = str(fmt)
        text = re.sub(r"/file/([0-9a-f]{6})[0-9a-f]+", r"/file/\1…", text)
        sys.stderr.write(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] {self.cfg_redact(text)}\n")
        sys.stderr.flush()

    def cfg_redact(self, text: str) -> str:
        try:
            return self.bridge.cfg.redact(text)
        except Exception:
            return text

    def _send_json(self, status: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, exc: BridgeError) -> None:
        self._send_json(exc.status, {"ok": False, "error": {"code": exc.code, "message": self.cfg_redact(exc.message)}})

    def _require_auth(self) -> None:
        got = str(self.headers.get("X-Hiro-Bridge-Token") or "").strip()
        if not got:
            auth = str(self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                got = auth[7:].strip()
        if not got or not hmac.compare_digest(got, self.bridge.cfg.token):
            raise BridgeError("unauthorized", "无效的 Hiro Bridge 访问令牌", 401)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BridgeError("invalid_request", "无效的 Content-Length")
        if length <= 0:
            raise BridgeError("invalid_request", "请求体不能为空")
        if length > MAX_BODY_BYTES:
            raise BridgeError("invalid_request", "请求体过大")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            raise BridgeError("invalid_request", "请求体不是有效 JSON")
        if not isinstance(parsed, dict):
            raise BridgeError("invalid_request", "请求体必须是 JSON 对象")
        return parsed

    def _public_base(self) -> str:
        if self.bridge.cfg.public_base:
            return self.bridge.cfg.public_base
        host = str(self.headers.get("Host") or f"127.0.0.1:{self.bridge.cfg.port}").strip()
        if not re.match(r"^[A-Za-z0-9.\-:\[\]]+$", host):
            host = f"127.0.0.1:{self.bridge.cfg.port}"
        return f"http://{host}"

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head_only=True)

    def _handle_get(self, head_only: bool) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path in ("/file", "/file/"):
                raise BridgeError("not_found", "缺少文件令牌", 404)
            if path.startswith("/file/"):
                token = urllib.parse.unquote(path[len("/file/") :]).strip("/")
                if not re.match(r"^[0-9a-f]{32}$", token):
                    raise BridgeError("not_found", "无效的文件令牌", 404)
                self._serve_file(token, head_only=head_only)
                return
            if path == "/":
                self._send_json(200, {"ok": True, "service": SERVICE, "version": VERSION})
                return
            self._require_auth()
            if path == "/health":
                self._send_json(200, self.bridge.health())
                return
            if path == "/search":
                qs = urllib.parse.parse_qs(parsed.query)
                data = self.bridge.search(
                    qs.get("q", [""])[0],
                    clamp_int(qs.get("limit", ["10"])[0], 10, 1, 30),
                    qs.get("country", [""])[0] or None,
                )
                self._send_json(200, {"ok": True, **data})
                return
            if path == "/catalog/artists":
                qs = urllib.parse.parse_qs(parsed.query)
                data = self.bridge.catalog_search_artists(
                    qs.get("q", [""])[0],
                    clamp_int(qs.get("limit", ["10"])[0], 10, 1, 25),
                )
                self._send_json(200, {"ok": True, **data})
                return
            if path == "/catalog/artist_albums":
                qs = urllib.parse.parse_qs(parsed.query)
                data = self.bridge.catalog_artist_albums(
                    qs.get("artist_id", [""])[0],
                    clamp_int(qs.get("limit", ["200"])[0], 200, 1, 200),
                )
                self._send_json(200, {"ok": True, **data})
                return
            if path == "/catalog/album_tracks":
                qs = urllib.parse.parse_qs(parsed.query)
                data = self.bridge.catalog_album_tracks(qs.get("album_id", [""])[0])
                self._send_json(200, {"ok": True, **data})
                return
            if path == "/jobs":
                qs = urllib.parse.parse_qs(parsed.query)
                limit = clamp_int(qs.get("limit", ["50"])[0], 50, 1, 200)
                self._send_json(200, {"ok": True, "items": self.bridge.list_jobs(limit)})
                return
            raise BridgeError("not_found", "未知接口", 404)
        except BridgeError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._error(BridgeError("internal_error", f"Bridge 内部错误：{clean_one_line(exc, 300)}", 500))

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urllib.parse.urlsplit(self.path)
            self._require_auth()
            if parsed.path == "/resolve":
                payload = self._read_json()
                try:
                    info = {
                        k: payload.get(k)
                        for k in (
                            "ref_id",
                            "preferred_quality",
                            "min_quality_floor",
                            "quality",
                            "quality_label",
                            "purpose",
                            "preview_only",
                            "force_online",
                        )
                        if k in payload
                    }
                    sys.stderr.write("[resolve-request] " + json.dumps(info, ensure_ascii=False) + "\n")
                    sys.stderr.flush()
                except Exception:
                    pass
                data = self.bridge.resolve(payload, self._public_base())
                self._send_json(200, {"ok": True, "data": data})
                return
            if parsed.path == "/cache/cleanup":
                self._send_json(200, self.bridge.cleanup_cache())
                return
            raise BridgeError("not_found", "未知接口", 404)
        except BridgeError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            self._error(BridgeError("internal_error", f"Bridge 内部错误：{clean_one_line(exc, 300)}", 500))

    def _serve_file(self, token: str, *, head_only: bool) -> None:
        try:
            job = self.bridge.wait_for_job(token)
        except BridgeError as exc:
            self._error(exc)
            return
        path = self.bridge.files_dir / str(job.get("file") or "")
        if not path.is_file() or path.stat().st_size <= 0:
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "音频文件不存在"}})
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = str(self.headers.get("Range") or "").strip()
        if range_header:
            m = re.match(r"^bytes=(\d*)-(\d*)$", range_header)
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            a, b = m.group(1), m.group(2)
            if a == "":
                suffix = int(b)
                if suffix <= 0:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(a)
                end = int(b) if b else size - 1
                if start >= size or end < start:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, size - 1)
            status = 206
        length = end - start + 1
        filename = str(job.get("filename") or path.name)
        mime = str(job.get("mime") or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition", "inline; filename=\"download.m4a\"; filename*=UTF-8''" + urllib.parse.quote(filename))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head_only:
            return
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hiro Bridge for the Yuki Hiro Apple Music source plugin")
    parser.add_argument("--host", default=None, help="Bind address (env HIRO_BRIDGE_BIND, default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (env HIRO_BRIDGE_PORT, default 8765)")
    parser.add_argument("--token", default=None, help="Bridge access token (env HIRO_BRIDGE_TOKEN; required)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = BridgeConfig(args)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2
    bridge = HiroBridge(cfg)
    server = BridgeHTTPServer((cfg.bind, cfg.port), BridgeHandler)
    server.bridge = bridge  # type: ignore[attr-defined]
    print(f"[hiro-bridge] v{VERSION} listening on http://{cfg.bind}:{cfg.port}  hiro={bridge.hiro_version}  state={cfg.state_dir}  cache={cfg.cache_dir}", flush=True)
    print(f"[hiro-bridge] search country={bridge.effective_search_country()} (mode={cfg.search_country}) default_quality={cfg.default_quality} workers={cfg.workers}", flush=True)
    if not bridge.health().get("state_ready"):
        print("[hiro-bridge] WARNING: 尚未发现 Hiro 登录会话（state/session.json）。请先在容器内执行 hiro device new / hiro login。", flush=True)

    def _stop(signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        bridge.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
