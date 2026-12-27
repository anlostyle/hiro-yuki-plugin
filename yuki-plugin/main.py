#!/usr/bin/env python3
"""Yuki source plugin: Hiro · Apple Music 音源 (Plugin Contract v1).

Implements `source.search` and `source.resolve` by talking to a companion
Hiro Bridge (see bridge/bridge.py). The plugin process holds no Apple
credentials and never touches library files; Yuki downloads from the file URL
returned by `source.resolve`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PLUGIN_ID = "hiro-apple-music"
PLUGIN_VERSION = "0.4.6"
MAX_STDIN_BYTES = 2 * 1024 * 1024
MAX_BRIDGE_RESPONSE_BYTES = 8 * 1024 * 1024
DEFAULT_COUNTRY = "auto"
DEFAULT_QUALITY = "alac"
DEFAULT_TIMEOUT = 20.0
VALID_QUALITIES = {"alac", "hi-res", "hires", "atmos", "ac3", "aac", "auto", "standard"}
USER_AGENT = "Yuki-Hiro-AppleMusic/0.1"

# Words that mark a non-studio recording; kept out of artist subscriptions
# (scope: studio albums + singles, no live/concert/instrumental/karaoke).
LIVE_WORDS = ("live", "演唱会", "演唱會", "concert", "巡演", "unplugged", "不插电", "不插電")
NON_STUDIO_WORDS = (
    "伴奏",
    "instrumental",
    "karaoke",
    "ktv",
    "卡拉",
    "纯音乐",
    "純音樂",
    "piano version",
    "钢琴版",
    "鋼琴版",
    "demo",
    "翻唱",
)
KALA_RE = re.compile(r"(?<![a-z])kala(?![a-z])")
REMIX_WORDS = ("remix", "dj版", "dj 版")
SOUNDTRACK_WORDS = (
    "原声带",
    "原聲帶",
    "电影原声",
    "電影原聲",
    "影视原声",
    "影視原聲",
    "电视原声",
    "電視原聲",
    "配乐",
    "配樂",
    "soundtrack",
    "original motion picture",
    "original score",
    "motion picture",
)
OST_RE = re.compile(r"(?<![a-z])ost(?![a-z])")
ARTIST_NORM_RE = re.compile(r"[\s·•・\-\u3000()（）\[\]【】'\"`]+")
SUBSCRIPTION_PAGE_LIMIT = 1000
SYNC_DEFAULT_BATCH_ALBUMS = 15
SYNC_MAX_WORKERS = 6
SYNC_TIME_BUDGET_SECS = 12.0


class PluginError(Exception):
    def __init__(self, code: str, message: str, retryable: bool | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": data}


def make_error(code: str, message: str, retryable: bool | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": str(message)}
    if retryable is not None:
        err["retryable"] = retryable
    return {"ok": False, "data": {}, "error": err}


def clean_text(raw: Any, max_chars: int = 300) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:max_chars]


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


class Config:
    def __init__(self, req: dict[str, Any]) -> None:
        cfg = req.get("config") if isinstance(req.get("config"), dict) else {}
        self.bridge_url = str(cfg.get("bridge_url") or "").strip().rstrip("/")
        self.bridge_token = str(cfg.get("bridge_token") or "").strip()
        raw_country = str(cfg.get("search_country") or DEFAULT_COUNTRY).strip()
        if raw_country.lower() in ("", "auto"):
            self.search_country = "auto"
        else:
            country = re.sub(r"[^A-Za-z]", "", raw_country).upper()[:2]
            self.search_country = country if len(country) == 2 else DEFAULT_COUNTRY
        quality = str(cfg.get("default_quality") or DEFAULT_QUALITY).strip().lower()
        self.default_quality = quality if quality in VALID_QUALITIES else DEFAULT_QUALITY
        self.timeout_secs = clamp_float(cfg.get("timeout_secs"), DEFAULT_TIMEOUT, 3.0, 60.0)
        sub_enabled = cfg.get("subscriptions_enabled", True)
        self.subscriptions_enabled = bool(sub_enabled) if isinstance(sub_enabled, bool) else str(sub_enabled).lower() not in ("0", "false", "no", "off")
        self.subscription_max_tracks = clamp_int(cfg.get("subscription_max_tracks_per_tick"), 8, 1, 20)
        floor = str(cfg.get("subscription_quality_floor") or "flac").strip().lower()
        self.subscription_quality_floor = floor if floor in ("flac", "lossless", "hires", "any") else "flac"
        self.subscription_refresh_hours = clamp_float(cfg.get("subscription_refresh_hours"), 6.0, 1.0, 168.0)

    def redact(self, message: Any) -> str:
        text = str(message)
        if self.bridge_token:
            text = text.replace(self.bridge_token, "<redacted>")
        return re.sub(r"(?i)(bearer\s+)\S+", r"\1<redacted>", text)


def bridge_request(plugin_cfg: Config, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    if not plugin_cfg.bridge_url or not plugin_cfg.bridge_token:
        raise PluginError("invalid_config", "请先在插件配置中填写 Hiro Bridge 地址与访问令牌")
    if not re.match(r"^https?://[^/\s]+", plugin_cfg.bridge_url, re.IGNORECASE):
        raise PluginError("invalid_config", "Hiro Bridge 地址必须是 http:// 或 https:// 开头的 URL")
    if not path.startswith("/"):
        raise PluginError("invalid_request", "无效的 Bridge 接口路径")
    url = plugin_cfg.bridge_url + path
    data = None
    headers = {
        "X-Hiro-Bridge-Token": plugin_cfg.bridge_token,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=plugin_cfg.timeout_secs) as resp:
            raw = resp.read(MAX_BRIDGE_RESPONSE_BYTES + 1)
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_BRIDGE_RESPONSE_BYTES) if exc.fp is not None else b""
        status = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = plugin_cfg.redact(clean_text(getattr(exc, "reason", exc), 240))
        raise PluginError("upstream_error", f"无法连接 Hiro Bridge（{plugin_cfg.bridge_url}）：{reason}", True)
    if len(raw) > MAX_BRIDGE_RESPONSE_BYTES:
        raise PluginError("upstream_error", "Hiro Bridge 响应超过大小上限")
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        parsed = {}
    if status >= 400 or (isinstance(parsed, dict) and parsed.get("ok") is False):
        message = ""
        code = ""
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or err.get("code") or "")
                code = str(err.get("code") or "")
            elif err:
                message = str(err)
        message = plugin_cfg.redact(clean_text(message, 400))
        if status == 401:
            raise PluginError("unauthorized", "Hiro Bridge 拒绝了访问令牌，请检查 bridge_token 配置")
        if status == 404:
            raise PluginError("not_found", message or "Hiro Bridge 找不到该曲目")
        if status == 504:
            raise PluginError("timeout", message or "Hiro 下载超时", True)
        raise PluginError(code or "upstream_error", message or f"Hiro Bridge 返回 HTTP {status}", status >= 500)
    if not isinstance(parsed, dict):
        raise PluginError("upstream_error", "Hiro Bridge 返回了非对象 JSON")
    return parsed


def _artists_of(raw: dict[str, Any]) -> list[str]:
    out: list[str] = []
    artists = raw.get("artists")
    if isinstance(artists, list):
        for item in artists:
            name = clean_text(item.get("name") if isinstance(item, dict) else item, 200)
            if name and name not in out:
                out.append(name)
    if not out and raw.get("artist"):
        name = clean_text(raw.get("artist"), 200)
        if name:
            out.append(name)
    return out


def normalize_candidate(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    ref_id = str(raw.get("ref_id") or raw.get("source_ref") or raw.get("id") or "").strip()
    title = clean_text(raw.get("title") or raw.get("name"), 300)
    if not ref_id or not title:
        return None
    artists = _artists_of(raw)
    if not artists:
        artists = ["未知艺人"]
    quals = raw.get("qualities")
    if not isinstance(quals, list):
        quals = ["alac", "hi-res", "aac"]
    qualities = [str(q).strip() for q in quals if str(q).strip()][:6] or ["alac"]
    cover = str(raw.get("cover_url") or "").strip()
    if cover and not re.match(r"^https://", cover, re.IGNORECASE):
        cover = ""
    try:
        duration_ms = max(0, min(int(raw.get("duration_ms") or 0), 86_400_000))
    except (TypeError, ValueError):
        duration_ms = 0
    return {
        "id": ref_id,
        "ref_id": ref_id,
        "plugin_id": PLUGIN_ID,
        "title": title,
        "artist": "; ".join(artists),
        "artists": artists,
        "album": clean_text(raw.get("album"), 300),
        "duration_ms": duration_ms,
        "cover_url": cover,
        "platform": "apple_music",
        "platform_label": "Apple Music",
        "qualities": qualities,
    }


def handle_health(plugin_cfg: Config) -> dict[str, Any]:
    health = bridge_request(plugin_cfg, "GET", "/health")
    return ok(
        {
            "status": "ok",
            "plugin_id": PLUGIN_ID,
            "version": PLUGIN_VERSION,
            "bridge_url": plugin_cfg.bridge_url,
            "search_country": plugin_cfg.search_country,
            "default_quality": plugin_cfg.default_quality,
            "bridge": health,
        }
    )


# ---------------------------------------------------------------------------
# Artist subscriptions (local SQLite in YUKI_PLUGIN_DATA_DIR)
# ---------------------------------------------------------------------------


def _data_dir() -> str:
    root = os.environ.get("YUKI_PLUGIN_DATA_DIR") or os.path.join(tempfile.gettempdir(), "hiro-apple-music")
    os.makedirs(root, exist_ok=True)
    return root


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(os.path.join(_data_dir(), "subscriptions.sqlite"), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subs ("
        " artist_id TEXT PRIMARY KEY, name TEXT, country TEXT, include_singles INTEGER DEFAULT 1,"
        " skip_soundtracks INTEGER DEFAULT 1, artist_match_only INTEGER DEFAULT 1,"
        " enabled INTEGER DEFAULT 1, created_at INTEGER, last_sync_at INTEGER, last_error TEXT)"
    )
    for col_sql in (
        "ALTER TABLE subs ADD COLUMN skip_soundtracks INTEGER DEFAULT 1",
        "ALTER TABLE subs ADD COLUMN artist_match_only INTEGER DEFAULT 1",
    ):
        try:
            conn.execute(col_sql)
        except sqlite3.OperationalError:
            pass
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tracks ("
        " ref_id TEXT PRIMARY KEY, artist_id TEXT, track_id TEXT, title TEXT, artist TEXT,"
        " album TEXT, album_id TEXT, release_date TEXT, is_single INTEGER DEFAULT 0,"
        " isrc TEXT, duration_ms INTEGER, track_no INTEGER, disc_no INTEGER,"
        " audio_traits TEXT, cover_url TEXT, state TEXT DEFAULT 'pending',"
        " added_at INTEGER, updated_at INTEGER)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist_id, state)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS synced_albums ("
        " artist_id TEXT NOT NULL, album_id TEXT NOT NULL, synced_at INTEGER,"
        " PRIMARY KEY (artist_id, album_id))"
    )
    return conn


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    low = (text or "").lower()
    return any(w in low for w in words)


def _is_non_studio(text: str) -> bool:
    low = (text or "").lower()
    return _has_any(low, LIVE_WORDS) or _has_any(low, NON_STUDIO_WORDS) or bool(KALA_RE.search(low))


def _is_soundtrack(text: str) -> bool:
    low = (text or "").lower()
    return _has_any(low, SOUNDTRACK_WORDS) or bool(OST_RE.search(low))


def _norm_artist_token(text: str) -> str:
    return ARTIST_NORM_RE.sub("", str(text or "").strip().lower())


def _artist_matches(sub_name: str, track_artist: str) -> bool:
    target = _norm_artist_token(sub_name)
    # If subscription has no textual artist name (e.g. raw numeric ID), do not filter out tracks.
    if not target or target.isdigit():
        return True
    actual = _norm_artist_token(track_artist)
    if not actual:
        return False
    return target in actual or actual in target


def _prune_non_studio_pending(conn: sqlite3.Connection, artist_id: str | None = None) -> int:
    sub_rows = conn.execute(
        "SELECT artist_id, name, skip_soundtracks, artist_match_only FROM subs"
    ).fetchall()
    sub_map = {
        str(r["artist_id"]): (
            str(r["name"] or ""),
            bool(1 if r["skip_soundtracks"] is None else r["skip_soundtracks"]),
            bool(1 if r["artist_match_only"] is None else r["artist_match_only"]),
        )
        for r in sub_rows
    }
    sql = "SELECT ref_id, artist_id, title, artist, album FROM tracks WHERE state IN ('pending','failed')"
    args: list[Any] = []
    if artist_id:
        sql += " AND artist_id=?"
        args.append(artist_id)
    rows = conn.execute(sql, args).fetchall()
    to_skip: list[str] = []
    for r in rows:
        sub_name, skip_ost, match_artist = sub_map.get(str(r["artist_id"]), ("", True, True))
        if _is_non_studio(r["title"]) or _is_non_studio(r["album"]) or _has_any(r["title"], REMIX_WORDS):
            to_skip.append(str(r["ref_id"]))
            continue
        if skip_ost and (_is_soundtrack(r["album"]) or _is_soundtrack(r["title"])):
            to_skip.append(str(r["ref_id"]))
            continue
        if match_artist and sub_name and not _artist_matches(sub_name, r["artist"]):
            to_skip.append(str(r["ref_id"]))
            continue
    if not to_skip:
        return 0
    now = int(time.time())
    with conn:
        for ref_id in to_skip:
            conn.execute(
                "UPDATE tracks SET state='skipped', updated_at=? WHERE ref_id=?",
                (now, ref_id),
            )
    return len(to_skip)


def _artist_id(raw: Any) -> str:
    aid = re.sub(r"\D", "", str(raw or ""))
    if not aid or len(aid) > 18:
        raise PluginError("invalid_request", "歌手 ID 无效")
    return aid


def _bridge_catalog_artists(plugin_cfg: Config, query: str, limit: int = 15) -> list[dict[str, Any]]:
    qs = urllib.parse.urlencode({"q": query, "limit": limit})
    resp = bridge_request(plugin_cfg, "GET", f"/catalog/artists?{qs}")
    items = resp.get("items")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def _bridge_catalog_albums(plugin_cfg: Config, artist_id: str) -> list[dict[str, Any]]:
    qs = urllib.parse.urlencode({"artist_id": artist_id, "limit": 200})
    resp = bridge_request(plugin_cfg, "GET", f"/catalog/artist_albums?{qs}")
    items = resp.get("items")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def _bridge_catalog_tracks(plugin_cfg: Config, album_id: str, timeout_secs: float | None = None) -> list[dict[str, Any]]:
    qs = urllib.parse.urlencode({"album_id": album_id})
    if timeout_secs is not None and timeout_secs < plugin_cfg.timeout_secs:
        orig_timeout = plugin_cfg.timeout_secs
        try:
            # Shallow clone with bounded timeout so one slow album never breaches Yuki's 30s plugin timeout.
            sub_cfg = Config({"config": {
                "bridge_url": plugin_cfg.bridge_url,
                "bridge_token": plugin_cfg.bridge_token,
                "search_country": plugin_cfg.search_country,
                "default_quality": plugin_cfg.default_quality,
                "timeout_secs": max(3.0, timeout_secs),
            }})
            resp = bridge_request(sub_cfg, "GET", f"/catalog/album_tracks?{qs}")
        finally:
            _ = orig_timeout
    else:
        resp = bridge_request(plugin_cfg, "GET", f"/catalog/album_tracks?{qs}")
    items = resp.get("items")
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []


def _filter_studio_albums(
    albums: list[dict[str, Any]],
    include_singles: bool,
    *,
    skip_soundtracks: bool = True,
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for album in albums:
        album_id = str(album.get("album_id") or "").strip()
        name = clean_text(album.get("name"), 300)
        if not album_id or album_id in seen_ids or not name or _is_non_studio(name):
            continue
        if skip_soundtracks and _is_soundtrack(name):
            continue
        if album.get("is_compilation"):
            continue
        if album.get("is_single") and not include_singles:
            continue
        seen_ids.add(album_id)
        kept.append(album)
    return kept[:SUBSCRIPTION_PAGE_LIMIT]


def _sync_artist(
    conn: sqlite3.Connection,
    plugin_cfg: Config,
    artist_id: str,
    include_singles: bool,
    *,
    artist_name: str = "",
    skip_soundtracks: bool = True,
    artist_match_only: bool = True,
    batch_albums: int = SYNC_DEFAULT_BATCH_ALBUMS,
    time_budget_secs: float = SYNC_TIME_BUDGET_SECS,
    force: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    now = int(time.time())
    albums = _bridge_catalog_albums(plugin_cfg, artist_id)
    kept_albums = _filter_studio_albums(albums, include_singles, skip_soundtracks=skip_soundtracks)
    total_albums = len(kept_albums)

    if force:
        already_synced: set[str] = set()
    else:
        already_synced = {
            str(r[0])
            for r in conn.execute("SELECT album_id FROM synced_albums WHERE artist_id=?", (artist_id,)).fetchall()
        }

    pending_albums = [
        a for a in kept_albums
        if str(a.get("album_id") or "").strip() not in already_synced
    ]
    to_fetch = pending_albums[: clamp_int(batch_albums, SYNC_DEFAULT_BATCH_ALBUMS, 1, 40)]

    # Fetch album tracks concurrently in small waves while staying strictly inside the time budget.
    fetched_by_id: dict[str, list[dict[str, Any]]] = {}
    per_req_timeout = min(plugin_cfg.timeout_secs, 10.0)
    if to_fetch:
        with ThreadPoolExecutor(max_workers=min(SYNC_MAX_WORKERS, len(to_fetch))) as pool:
            for offset in range(0, len(to_fetch), SYNC_MAX_WORKERS):
                if offset > 0 and (time.monotonic() - started) >= time_budget_secs:
                    break
                wave = to_fetch[offset : offset + SYNC_MAX_WORKERS]
                futs = {
                    pool.submit(_bridge_catalog_tracks, plugin_cfg, str(a["album_id"]).strip(), per_req_timeout): str(a["album_id"]).strip()
                    for a in wave
                }
                for fut, aid_key in futs.items():
                    try:
                        fetched_by_id[aid_key] = fut.result()
                    except Exception:  # noqa: BLE001
                        continue

    existing_rows = conn.execute(
        "SELECT ref_id, isrc, title, album FROM tracks WHERE artist_id=?", (artist_id,)
    ).fetchall()
    existing_refs = {str(r[0]) for r in existing_rows}
    seen_isrc = {str(r[1]) for r in existing_rows if r[1]}
    seen_title_key = {
        (clean_text(r[2], 300).lower() + "|" + clean_text(r[3], 300).lower())
        for r in existing_rows
        if not r[1] and r[2]
    }

    added = 0
    batch_synced = 0
    with conn:
        for album in to_fetch:
            album_id = str(album.get("album_id") or "").strip()
            if album_id not in fetched_by_id:
                continue
            batch_synced += 1
            tracks = fetched_by_id[album_id]
            for track in tracks:
                title = clean_text(track.get("title"), 300)
                if not title or _is_non_studio(title) or _has_any(title, REMIX_WORDS):
                    continue
                if skip_soundtracks and _is_soundtrack(title):
                    continue
                c_artist = clean_text(track.get("artist"), 200)
                if artist_match_only and artist_name and not _artist_matches(artist_name, c_artist):
                    continue
                ref_id = str(track.get("ref_id") or "").strip()
                if not ref_id:
                    continue
                isrc = clean_text(track.get("isrc"), 32)
                album_name = clean_text(track.get("album") or album.get("name"), 300)
                title_key = title.lower() + "|" + clean_text(album.get("name"), 300).lower()
                c_release = clean_text(track.get("release_date") or album.get("release_date"), 10)
                c_single = 1 if album.get("is_single") else 0
                c_dur = clamp_int(track.get("duration_ms"), 0, 0, 86_400_000)
                c_tno = clamp_int(track.get("track_no"), 0, 0, 999)
                c_dno = clamp_int(track.get("disc_no"), 0, 0, 99)
                c_traits = json.dumps(track.get("audio_traits") or [], ensure_ascii=False)
                c_cover = str(track.get("cover_url") or album.get("cover_url") or "")

                if ref_id in existing_refs:
                    conn.execute(
                        "UPDATE tracks SET title=?, artist=?, album=?, album_id=?, release_date=?, is_single=?,"
                        " isrc=?, duration_ms=?, track_no=?, disc_no=?, audio_traits=?, cover_url=?, updated_at=?"
                        " WHERE ref_id=?",
                        (
                            title, c_artist, album_name, album_id, c_release, c_single,
                            isrc, c_dur, c_tno, c_dno, c_traits, c_cover, now, ref_id,
                        ),
                    )
                    continue
                if isrc and isrc in seen_isrc:
                    continue
                if not isrc and title_key in seen_title_key:
                    continue
                if isrc:
                    seen_isrc.add(isrc)
                else:
                    seen_title_key.add(title_key)
                existing_refs.add(ref_id)
                conn.execute(
                    "INSERT INTO tracks (ref_id, artist_id, track_id, title, artist, album, album_id, release_date,"
                    " is_single, isrc, duration_ms, track_no, disc_no, audio_traits, cover_url, state, added_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ref_id, artist_id, str(track.get("track_id") or ""), title, c_artist, album_name, album_id,
                        c_release, c_single, isrc, c_dur, c_tno, c_dno, c_traits, c_cover, "pending", now, now,
                    ),
                )
                added += 1
            conn.execute(
                "INSERT OR REPLACE INTO synced_albums (artist_id, album_id, synced_at) VALUES (?,?,?)",
                (artist_id, album_id, now),
            )
            already_synced.add(album_id)

        remaining_albums = sum(
            1 for a in kept_albums if str(a.get("album_id") or "").strip() not in already_synced
        )
        if remaining_albums == 0:
            conn.execute(
                "UPDATE subs SET last_sync_at=?, last_error=NULL WHERE artist_id=?",
                (now, artist_id),
            )
        else:
            conn.execute(
                "UPDATE subs SET last_error=NULL WHERE artist_id=?",
                (artist_id,),
            )

    _prune_non_studio_pending(conn, artist_id)

    total_tracks = conn.execute(
        "SELECT COUNT(*) FROM tracks WHERE artist_id=?", (artist_id,)
    ).fetchone()[0]
    pending = conn.execute(
        "SELECT COUNT(*) FROM tracks WHERE artist_id=? AND state IN ('pending','failed')", (artist_id,)
    ).fetchone()[0]
    synced_albums = max(0, total_albums - remaining_albums)
    return {
        "artist_id": artist_id,
        "catalog_tracks": total_tracks,
        "new_tracks": added,
        "pending": pending,
        "total_albums": total_albums,
        "synced_albums": synced_albums,
        "batch_synced": batch_synced,
        "remaining_albums": remaining_albums,
        "done": remaining_albums == 0,
    }


def _row_to_track(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "ref_id": row["ref_id"],
        "track_id": row["track_id"],
        "plugin_id": PLUGIN_ID,
        "title": row["title"],
        "artist": row["artist"],
        "artists": [a for a in (row["artist"] or "").split("; ") if a] or ["未知艺人"],
        "album": row["album"],
        "album_id": row["album_id"],
        "release_date": row["release_date"],
        "is_single": bool(row["is_single"]),
        "isrc": row["isrc"],
        "duration_ms": row["duration_ms"],
        "track_no": row["track_no"],
        "disc_no": row["disc_no"],
        "cover_url": row["cover_url"],
        "platform": "apple_music",
        "platform_label": "Apple Music",
        "state": row["state"],
    }


def _list_subscriptions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    _prune_non_studio_pending(conn)
    out: list[dict[str, Any]] = []
    rows = conn.execute("SELECT * FROM subs ORDER BY created_at ASC").fetchall()
    for sub in rows:
        counts = dict(
            conn.execute(
                "SELECT state, COUNT(*) FROM tracks WHERE artist_id=? GROUP BY state", (sub["artist_id"],)
            ).fetchall()
        )
        skipped = counts.get("skipped", 0)
        total = sum(v for k, v in counts.items() if k != "skipped")
        out.append(
            {
                "artist_id": sub["artist_id"],
                "name": sub["name"],
                "country": sub["country"],
                "include_singles": bool(sub["include_singles"]),
                "skip_soundtracks": bool(1 if sub["skip_soundtracks"] is None else sub["skip_soundtracks"]),
                "artist_match_only": bool(1 if sub["artist_match_only"] is None else sub["artist_match_only"]),
                "enabled": bool(sub["enabled"]),
                "created_at": sub["created_at"],
                "last_sync_at": sub["last_sync_at"],
                "last_error": sub["last_error"],
                "total": total,
                "pending": counts.get("pending", 0) + counts.get("failed", 0),
                "pending_fresh": counts.get("pending", 0),
                "failed": counts.get("failed", 0),
                "queued": counts.get("queued", 0),
                "imported": counts.get("imported", 0),
                "skipped": skipped,
            }
        )
    return out


def _subscription_tracks(conn: sqlite3.Connection, artist_id: str | None, state: str | None, limit: int) -> list[dict[str, Any]]:
    if state in (None, "pending", "pending_only"):
        _prune_non_studio_pending(conn, artist_id)
    sql = "SELECT * FROM tracks WHERE 1=1"
    args: list[Any] = []
    if artist_id:
        sql += " AND artist_id=?"
        args.append(artist_id)
    if state:
        if state == "pending":
            sql += " AND state IN ('pending','failed')"
        elif state == "pending_only":
            sql += " AND state='pending'"
        else:
            sql += " AND state=?"
            args.append(state)
    sql += (
        " ORDER BY CASE WHEN state='pending' THEN 0 ELSE 1 END,"
        " is_single ASC, release_date ASC, disc_no ASC, track_no ASC, title ASC LIMIT ?"
    )
    args.append(limit)
    rows = conn.execute(sql, args).fetchall()
    return [_row_to_track(r) for r in rows]


def handle_subscriptions(plugin_cfg: Config, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    conn = _db()
    try:
        if action == "subscriptions.search_artists":
            query = clean_text(payload.get("query") or payload.get("q"), 100)
            if not query:
                raise PluginError("invalid_request", "请输入歌手名")
            items = _bridge_catalog_artists(plugin_cfg, query, clamp_int(payload.get("limit"), 15, 1, 25))
            return ok({"items": items, "country": plugin_cfg.search_country})

        if action == "subscriptions.albums":
            aid = _artist_id(payload.get("artist_id") or payload.get("id"))
            return ok({"artist_id": aid, "items": _bridge_catalog_albums(plugin_cfg, aid)})

        if action == "subscriptions.list":
            return ok({"items": _list_subscriptions(conn)})

        if action == "subscriptions.add":
            aid = _artist_id(payload.get("artist_id") or payload.get("id"))
            name = clean_text(payload.get("name"), 200)
            include_singles = payload.get("include_singles")
            include_singles = True if include_singles is None else bool(include_singles)
            skip_soundtracks = payload.get("skip_soundtracks")
            skip_soundtracks = True if skip_soundtracks is None else bool(skip_soundtracks)
            artist_match_only = payload.get("artist_match_only")
            artist_match_only = True if artist_match_only is None else bool(artist_match_only)
            existing = conn.execute("SELECT * FROM subs WHERE artist_id=?", (aid,)).fetchone()
            now = int(time.time())
            if not name:
                artists = _bridge_catalog_artists(plugin_cfg, aid, 25)
                match = next((a for a in artists if str(a.get("artist_id")) == aid), None)
                name = clean_text((match or {}).get("name"), 200) or aid
            with conn:
                if existing:
                    conn.execute(
                        "UPDATE subs SET name=?, include_singles=?, skip_soundtracks=?, artist_match_only=?, enabled=1"
                        " WHERE artist_id=?",
                        (
                            name,
                            1 if include_singles else 0,
                            1 if skip_soundtracks else 0,
                            1 if artist_match_only else 0,
                            aid,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO subs (artist_id, name, country, include_singles, skip_soundtracks, artist_match_only,"
                        " enabled, created_at) VALUES (?,?,?,?,?,?,1,?)",
                        (
                            aid,
                            name,
                            plugin_cfg.search_country,
                            1 if include_singles else 0,
                            1 if skip_soundtracks else 0,
                            1 if artist_match_only else 0,
                            now,
                        ),
                    )
            batch_albums = clamp_int(payload.get("batch_albums"), SYNC_DEFAULT_BATCH_ALBUMS, 1, 40)
            result = _sync_artist(
                conn,
                plugin_cfg,
                aid,
                include_singles,
                artist_name=name,
                skip_soundtracks=skip_soundtracks,
                artist_match_only=artist_match_only,
                batch_albums=batch_albums,
            )
            result["name"] = name
            return ok(result)

        if action == "subscriptions.remove":
            aid = _artist_id(payload.get("artist_id") or payload.get("id"))
            with conn:
                conn.execute("DELETE FROM subs WHERE artist_id=?", (aid,))
                conn.execute("DELETE FROM tracks WHERE artist_id=?", (aid,))
                conn.execute("DELETE FROM synced_albums WHERE artist_id=?", (aid,))
            return ok({"removed": aid})

        if action == "subscriptions.toggle":
            aid = _artist_id(payload.get("artist_id") or payload.get("id"))
            enabled = 1 if payload.get("enabled", True) else 0
            with conn:
                changed = conn.execute("UPDATE subs SET enabled=? WHERE artist_id=?", (enabled, aid)).rowcount
            if not changed:
                raise PluginError("not_found", "未找到该歌手订阅")
            return ok({"artist_id": aid, "enabled": bool(enabled)})

        if action == "subscriptions.sync_now":
            aid = _artist_id(payload.get("artist_id") or payload.get("id"))
            sub = conn.execute("SELECT * FROM subs WHERE artist_id=?", (aid,)).fetchone()
            if not sub:
                raise PluginError("not_found", "未找到该歌手订阅")
            batch_albums = clamp_int(payload.get("batch_albums"), SYNC_DEFAULT_BATCH_ALBUMS, 1, 40)
            force = bool(payload.get("force"))
            skip_ost = bool(1 if sub["skip_soundtracks"] is None else sub["skip_soundtracks"])
            match_artist = bool(1 if sub["artist_match_only"] is None else sub["artist_match_only"])
            result = _sync_artist(
                conn,
                plugin_cfg,
                aid,
                bool(sub["include_singles"]),
                artist_name=str(sub["name"] or ""),
                skip_soundtracks=skip_ost,
                artist_match_only=match_artist,
                batch_albums=batch_albums,
                force=force,
            )
            result["name"] = sub["name"]
            return ok(result)

        if action == "subscriptions.tracks":
            aid = payload.get("artist_id")
            aid = _artist_id(aid) if aid else None
            state = clean_text(payload.get("state"), 20) or None
            limit = clamp_int(payload.get("limit"), 200, 1, 1000)
            return ok({"items": _subscription_tracks(conn, aid, state, limit)})

        if action == "subscriptions.mark":
            ref_ids = payload.get("ref_ids")
            new_state = clean_text(payload.get("state"), 20) or "queued"
            if new_state not in ("pending", "queued", "imported", "failed", "skipped"):
                raise PluginError("invalid_request", "无效的曲目状态")
            if not isinstance(ref_ids, list) or not ref_ids:
                raise PluginError("invalid_request", "ref_ids 必须是非空数组")
            now = int(time.time())
            with conn:
                for ref in ref_ids[:1000]:
                    conn.execute(
                        "UPDATE tracks SET state=?, updated_at=? WHERE ref_id=?",
                        (new_state, now, str(ref)),
                    )
            return ok({"updated": min(len(ref_ids), 1000), "state": new_state})

        if action == "schedule.tick":
            refresh_after = int(plugin_cfg.subscription_refresh_hours * 3600)
            now = int(time.time())
            due = conn.execute(
                "SELECT artist_id, name, include_singles, skip_soundtracks, artist_match_only FROM subs WHERE enabled=1"
                " AND (last_sync_at IS NULL OR last_sync_at <= ?) ORDER BY last_sync_at ASC LIMIT 3",
                (now - refresh_after,),
            ).fetchall()
            checked = 0
            new_tracks = 0
            errors: list[str] = []
            for row in due:
                aid = str(row["artist_id"])
                include_singles = bool(row["include_singles"])
                skip_ost = bool(1 if row["skip_soundtracks"] is None else row["skip_soundtracks"])
                match_artist = bool(1 if row["artist_match_only"] is None else row["artist_match_only"])
                try:
                    result = _sync_artist(
                        conn,
                        plugin_cfg,
                        aid,
                        include_singles,
                        artist_name=str(row["name"] or ""),
                        skip_soundtracks=skip_ost,
                        artist_match_only=match_artist,
                    )
                    new_tracks += int(result.get("new_tracks") or 0)
                    checked += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{aid}: {plugin_cfg.redact(clean_text(exc, 160))}")
                    with conn:
                        conn.execute(
                            "UPDATE subs SET last_sync_at=?, last_error=? WHERE artist_id=?",
                            (now, clean_text(exc, 200), aid),
                        )
            return ok({"checked": checked, "new_tracks": new_tracks, "errors": errors})

        raise PluginError("unsupported_action", f"不支持的订阅动作 '{action}'")
    finally:
        conn.close()


def handle_search(plugin_cfg: Config, payload: dict[str, Any]) -> dict[str, Any]:
    query = clean_text(payload.get("query") or payload.get("q"), 200)
    if not query:
        raise PluginError("invalid_request", "搜索关键词不能为空")
    limit = clamp_int(payload.get("limit"), 10, 1, 30)
    qs = urllib.parse.urlencode({"q": query, "limit": limit, "country": plugin_cfg.search_country})
    resp = bridge_request(plugin_cfg, "GET", f"/search?{qs}")
    raw_items = resp.get("items")
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for raw in raw_items:
            cand = normalize_candidate(raw)
            if cand:
                items.append(cand)
            if len(items) >= limit:
                break
    platforms = resp.get("platforms")
    if not isinstance(platforms, list) or not platforms:
        platforms = [{"id": "apple_music", "label": "Apple Music"}]
    return ok({"items": items, "platforms": platforms, "errors": resp.get("errors") if isinstance(resp.get("errors"), list) else []})


def handle_resolve(plugin_cfg: Config, payload: dict[str, Any]) -> dict[str, Any]:
    ref = str(
        payload.get("ref_id")
        or payload.get("source_ref")
        or payload.get("id")
        or payload.get("url")
        or ""
    ).strip()
    title = clean_text(payload.get("title") or payload.get("name"), 300)
    if not ref and not title:
        raise PluginError("invalid_request", "source.resolve 缺少 ref_id 或 title")
    preferred = str(payload.get("preferred_quality") or "").strip().lower()
    if not preferred:
        preferred = plugin_cfg.default_quality
    purpose = str(payload.get("purpose") or "").strip().lower()
    preview_mode = bool(
        payload.get("preview_only") is True
        or preferred in ("standard", "preview")
        or purpose in ("preview", "stream")
    )
    if not purpose:
        purpose = "preview" if preview_mode else "download"
    artists = _artists_of(payload)
    body: dict[str, Any] = {
        "ref_id": ref,
        "title": title,
        "artist": artists[0] if artists else clean_text(payload.get("artist"), 200),
        "artists": artists,
        "album": clean_text(payload.get("album"), 300),
        "duration_ms": clamp_int(payload.get("duration_ms"), 0, 0, 86_400_000),
        "preferred_quality": preferred,
        "min_quality_floor": str(payload.get("min_quality_floor") or "").strip(),
        "purpose": purpose,
        "preview_only": preview_mode,
        "force_online": bool(payload.get("force_online") is True),
    }
    resp = bridge_request(plugin_cfg, "POST", "/resolve", body)
    data = resp.get("data")
    if not isinstance(data, dict) or not data:
        raise PluginError("upstream_error", "Hiro Bridge 的 resolve 响应缺少 data 对象")
    download_url = str(data.get("download_url") or "").strip()
    if not download_url or not re.match(r"^https?://", download_url, re.IGNORECASE):
        raise PluginError("upstream_error", "Hiro Bridge 未返回有效的 download_url")
    data["download_url"] = download_url
    data["resolved_by_plugin_id"] = PLUGIN_ID
    if not data.get("stream_url"):
        data["stream_url"] = download_url
    if not data.get("platform"):
        data["platform"] = "apple_music"
    if not data.get("platform_label"):
        data["platform_label"] = "Apple Music"
    return ok(data)


def dispatch(req: dict[str, Any]) -> dict[str, Any]:
    action = str(req.get("action") or "").strip()
    payload = req.get("payload") if isinstance(req.get("payload"), dict) else {}
    plugin_cfg = Config(req)
    try:
        if action in ("source.health", "health", "ping"):
            return handle_health(plugin_cfg)
        if action == "source.search":
            return handle_search(plugin_cfg, payload)
        if action == "source.resolve":
            return handle_resolve(plugin_cfg, payload)
        if action.startswith("subscriptions.") or action == "schedule.tick":
            return handle_subscriptions(plugin_cfg, action, payload)
        return make_error("unsupported_action", f"Hiro Apple Music 插件不支持动作 '{action}'")
    except PluginError as exc:
        return make_error(exc.code, plugin_cfg.redact(exc.message), exc.retryable)
    except Exception as exc:  # noqa: BLE001
        return make_error("internal", plugin_cfg.redact(f"插件内部错误：{exc}"))


def main() -> int:
    try:
        buf = getattr(sys.stdin, "buffer", None)
        raw = buf.read(MAX_STDIN_BYTES + 1) if buf is not None else sys.stdin.read(MAX_STDIN_BYTES + 1).encode("utf-8")
        if len(raw) > MAX_STDIN_BYTES:
            out = make_error("invalid_request", f"stdin 请求超过 {MAX_STDIN_BYTES} 字节上限")
        elif not raw.strip():
            out = make_error("invalid_request", "空的 stdin 请求")
        else:
            try:
                req = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                out = make_error("invalid_request", f"JSON 请求解析失败：{exc}")
            else:
                out = dispatch(req) if isinstance(req, dict) else make_error("invalid_request", "请求根节点必须是 JSON 对象")
    except Exception as exc:  # noqa: BLE001
        out = make_error("internal", f"插件内部错误：{exc}")
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
