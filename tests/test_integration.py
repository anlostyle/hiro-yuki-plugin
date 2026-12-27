#!/usr/bin/env python3
"""Integration tests: fake iTunes + fake Hiro CLI + real bridge subprocess + plugin subprocess."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
PLUGIN_DIR = "hiro-apple-music"
PLUGIN_ID = "hiro-apple-music"
TOKEN = "test-bridge-token-0123456789abcdef"


def setUpModule() -> None:
    proc = subprocess.run([sys.executable, str(ROOT / "build.py")], cwd=str(ROOT), capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"build failed: {proc.stderr}\n{proc.stdout}")
    os.chmod(ROOT / "tests" / "fake_hiro.py", 0o755)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeItunes:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.amp_songs = [
            {
                "id": "1721450037",
                "type": "songs",
                "attributes": {
                    "name": "七里香",
                    "artistName": "周杰伦",
                    "albumName": "七里香",
                    "durationInMillis": 297200,
                    "url": "https://music.apple.com/us/album/qi-li-xiang/1721450027?i=1721450037&l=zh-Hans-CN",
                    "previews": [{"url": f"{self.base}/preview/1721450037.m4a"}],
                    "artwork": {
                        "width": 3000,
                        "height": 3000,
                        "url": "https://is1-ssl.mzstatic.com/image/thumb/Music126/abc/23UM1IM57281.rgb.jpg/{w}x{h}bb.jpg",
                    },
                    "genreNames": ["Mandopop"],
                    "audioLocale": "zh-Hans-CN",
                },
            },
            {
                "id": "1721454114",
                "type": "songs",
                "attributes": {
                    "name": "发如雪",
                    "artistName": "周杰伦",
                    "albumName": "11月的萧邦",
                    "durationInMillis": 297000,
                    "url": "https://music.apple.com/us/album/hair-like-snow/1721453716?i=1721454114&l=zh-Hans-CN",
                    "previews": [],
                    "artwork": {
                        "width": 3000,
                        "height": 3000,
                        "url": "https://is1-ssl.mzstatic.com/image/thumb/Music126/def/23UM1IM57770.rgb.jpg/{w}x{h}bb.jpg",
                    },
                    "genreNames": ["Mandopop"],
                },
            },
        ]
        self.tracks = [
            {
                "wrapperType": "track",
                "kind": "song",
                "trackId": 1122782283,
                "trackName": "Yellow",
                "artistName": "Coldplay",
                "collectionName": "Parachutes",
                "trackTimeMillis": 266000,
                "trackViewUrl": "https://music.apple.com/us/album/yellow/1122782080?i=1122782283&uo=4",
                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/abc/100x100bb.jpg",
                "previewUrl": f"{self.base}/preview/1122782283.m4a",
                "country": "USA",
                "primaryGenreName": "Alternative",
            },
            {
                "wrapperType": "track",
                "kind": "song",
                "trackId": 535824738,
                "trackName": "晴天",
                "artistName": "周杰倫",
                "collectionName": "葉惠美",
                "trackTimeMillis": 269000,
                "trackViewUrl": "https://music.apple.com/tw/album/%E6%99%B4%E5%A4%A9/535824731?i=535824738&uo=4",
                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/jay/100x100bb.jpg",
                "previewUrl": f"{self.base}/preview/535824738.m4a",
                "country": "TWN",
                "primaryGenreName": "Mandopop",
            },
            {
                "wrapperType": "track",
                "kind": "song",
                "trackId": 1122782299,
                "trackName": "Fix You",
                "artistName": "Coldplay",
                "collectionName": "X&Y",
                "trackTimeMillis": 295000,
                "trackViewUrl": "https://music.apple.com/us/album/fix-you/1122782081?i=1122782299&uo=4",
                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/fix/100x100bb.jpg",
                "previewUrl": f"{self.base}/preview/1122782299.m4a",
                "country": "USA",
                "primaryGenreName": "Alternative",
            },
            {"wrapperType": "collection", "collectionId": 1, "collectionName": "not a song"},
        ]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send_json(self, status, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path.startswith("/preview/"):
                    body = b"FAKE-PREVIEW:" + parsed.path.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                parent.requests.append({"path": parsed.path, "query": {k: v[0] for k, v in qs.items()}})
                if parsed.path == "/ampweb/":
                    body = b'<html><script src="/assets/index~fake123.js"></script></html>'
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/ampweb/assets/index~fake123.js":
                    body = b'const x="eyJhbGciOiJFUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTl9.c2lnbmF0dXJl";'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path.startswith("/amp/v1/catalog/") and parsed.path.endswith("/search"):
                    if self.headers.get("Authorization") != "Bearer eyJhbGciOiJFUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTl9.c2lnbmF0dXJl":
                        self._send_json(401, {"error": "unauthorized"})
                        return
                    term = (qs.get("term", [""])[0] or "")
                    songs = parent.amp_songs
                    if "coldplay" in term.lower():
                        songs = []
                    self._send_json(200, {"results": {"songs": {"data": songs}}})
                    return
                if parsed.path.startswith("/amp/v1/catalog/") and "/songs/" in parsed.path:
                    if self.headers.get("Authorization") != "Bearer eyJhbGciOiJFUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTl9.c2lnbmF0dXJl":
                        self._send_json(401, {"error": "unauthorized"})
                        return
                    sid = parsed.path.rsplit("/songs/", 1)[-1].strip("/")
                    matched = [s for s in parent.amp_songs if str(s.get("id")) == sid]
                    if not matched:
                        self._send_json(404, {"errors": [{"status": "404"}]})
                        return
                    self._send_json(200, {"data": matched})
                    return
                if parsed.path == "/search":
                    term = (qs.get("term", [""])[0] or "").lower()
                    limit = int(qs.get("limit", ["10"])[0])
                    tracks = [t for t in parent.tracks if t.get("kind") == "song"]
                    if "coldplay" in term:
                        tracks = [t for t in tracks if t.get("artistName") == "Coldplay"]
                    elif "周杰倫" in term or "晴天" in term:
                        tracks = [t for t in tracks if t.get("trackId") == 535824738]
                    self._send_json(200, {"resultCount": min(limit, len(tracks)), "results": tracks[:limit]})
                    return
                if parsed.path == "/lookup":
                    tid = str(qs.get("id", [""])[0])
                    found = [t for t in parent.tracks if str(t.get("trackId")) == tid]
                    self._send_json(200, {"resultCount": len(found), "results": found})
                    return
                self._send_json(404, {"error": "not found"})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class BridgeHandle:
    def __init__(self, proc: subprocess.Popen, base: str, token: str, tmp: Path, env: dict) -> None:
        self.proc = proc
        self.base = base
        self.token = token
        self.tmp = tmp
        self.env = env
        self.counter = tmp / "hiro-counter.jsonl"
        self.args_log = tmp / "hiro-args.jsonl"
        self.state_dir = tmp / "state"
        self.cache_dir = tmp / "cache"

    def invocation_count(self) -> int:
        if not self.counter.is_file():
            return 0
        lines = [l for l in self.counter.read_text(encoding="utf-8").splitlines() if l.strip()]
        return len(lines)

    def invocations(self) -> list[list[str]]:
        if not self.args_log.is_file():
            return []
        return [json.loads(l) for l in self.args_log.read_text(encoding="utf-8").splitlines() if l.strip()]

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)


class IntegrationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)
        self.itunes = FakeItunes()
        self.addCleanup(self.itunes.close)

    def start_bridge(
        self,
        *,
        subdir: str = "bridge",
        max_attempts: int = 2,
        fail: bool = False,
        no_hires: bool = False,
        search_country: str = "US",
        amp_search: bool = False,
        output_format: str = "source",
        fake_audio_file: Path | None = None,
    ) -> BridgeHandle:
        tmp = self.tmp / subdir
        tmp.mkdir(parents=True, exist_ok=True)
        port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HIRO_", "FAKE_HIRO_"))}
        fail_flag = tmp / "fail.flag"
        if fail:
            fail_flag.write_text("1", encoding="utf-8")
        no_hires_flag = tmp / "no-hires.flag"
        if no_hires:
            no_hires_flag.write_text("1", encoding="utf-8")
        env.update(
            {
                "HIRO_BRIDGE_BIND": "127.0.0.1",
                "HIRO_BRIDGE_PORT": str(port),
                "HIRO_BRIDGE_TOKEN": TOKEN,
                "HIRO_PUBLIC_BASE_URL": f"http://127.0.0.1:{port}",
                "HIRO_STATE_DIR": str(tmp / "state"),
                "HIRO_CACHE_DIR": str(tmp / "cache"),
                "HIRO_BIN": str(ROOT / "tests" / "fake_hiro.py"),
                "HIRO_ITUNES_BASE": self.itunes.base,
                "HIRO_ITUNES_TIMEOUT": "5",
                "HIRO_SEARCH_COUNTRY": search_country,
                "HIRO_SEARCH_LANG": "",
                "HIRO_AMP_SEARCH": "1" if amp_search else "0",
                "HIRO_AMP_API_BASE": self.itunes.base + "/amp",
                "HIRO_AMP_WEB_BASE": self.itunes.base + "/ampweb",
                "HIRO_AMP_LANG": "zh-Hans-CN",
                "HIRO_QUALITY": "alac",
                "HIRO_OUTPUT_FORMAT": output_format,
                "HIRO_WORKERS": "1",
                "HIRO_FILE_WAIT_SECS": "10",
                "HIRO_JOB_TIMEOUT_SECS": "20",
                "HIRO_MAX_ATTEMPTS": str(max_attempts),
                "HIRO_CACHE_MAX_GB": "0.1",
                "HIRO_CACHE_TTL_HOURS": "72",
                "FAKE_HIRO_COUNTER": str(tmp / "hiro-counter.jsonl"),
                "FAKE_HIRO_ARGS_LOG": str(tmp / "hiro-args.jsonl"),
                "FAKE_HIRO_FAIL_FILE": str(fail_flag),
                "FAKE_HIRO_NO_HIRES_FILE": str(no_hires_flag),
                "FAKE_HIRO_SLEEP": "0.15",
                "PYTHONUNBUFFERED": "1",
            }
        )
        if fake_audio_file is not None:
            env["FAKE_HIRO_AUDIO_FILE"] = str(fake_audio_file)
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "bridge" / "bridge.py")],
            cwd=str(ROOT / "bridge"),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        handle = BridgeHandle(proc, f"http://127.0.0.1:{port}", TOKEN, tmp, env)
        self.addCleanup(handle.stop)
        deadline = time.time() + 8
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate()
                self.fail(f"bridge exited early ({proc.returncode}): {err}\n{out}")
            try:
                status, _headers, body = http_request("GET", handle.base + "/")
                if status == 200 and body.get("ok"):
                    return handle
            except Exception:
                time.sleep(0.1)
        out, err = proc.communicate(timeout=3) if proc.poll() is not None else ("", "")
        self.fail(f"bridge did not become ready: {err}\n{out}")

    def plugin_req(self, bridge: BridgeHandle, action: str, payload: dict | None = None, *, token: str | None = None, extra_config: dict | None = None) -> dict:
        config = {
            "bridge_url": bridge.base,
            "bridge_token": TOKEN if token is None else token,
            "search_country": "US",
            "default_quality": "alac",
            "timeout_secs": 15,
        }
        if extra_config:
            config.update(extra_config)
        req = {"action": action, "payload": payload or {}, "config": config}
        return self.run_plugin(req)

    def run_plugin(self, req: dict | None = None, *, raw_input: str | None = None) -> dict:
        payload = raw_input if raw_input is not None else json.dumps(req or {}, ensure_ascii=False)
        proc = subprocess.run(
            [sys.executable, str(BUILD / PLUGIN_DIR / "main.py")],
            input=payload.encode("utf-8"),
            capture_output=True,
            cwd=str(BUILD / PLUGIN_DIR),
            timeout=45,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return json.loads(proc.stdout.decode("utf-8"))


def http_request(method: str, url: str, *, token: str | None = None, body: dict | bytes | None = None, headers: dict | None = None, timeout: float = 20.0):
    hdrs = dict(headers or {})
    data = None
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    elif isinstance(body, (bytes, bytearray)):
        data = bytes(body)
    if token:
        hdrs["X-Hiro-Bridge-Token"] = token
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
        resp_headers = {k.lower(): v for k, v in exc.headers.items()}
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw[:1] in (b"{", b"[") else None
    except Exception:
        parsed = None
    return status, resp_headers, parsed if parsed is not None else raw


class PackageTests(IntegrationTestCase):
    def test_package_and_manifest(self) -> None:
        index = json.loads((DIST / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["id"], PLUGIN_ID)
        blob = (DIST / index["file"]).read_bytes()
        self.assertEqual(hashlib.sha256(blob).hexdigest(), index["sha256"])
        sums = (DIST / "SHA256SUMS").read_text(encoding="utf-8").strip().split("  ", 1)
        self.assertEqual(sums[0], index["sha256"])
        with tarfile.open(DIST / index["file"], "r:gz") as tf:
            names = tf.getnames()
            self.assertIn("hiro-apple-music/plugin.json", names)
            self.assertIn("hiro-apple-music/main.py", names)
            self.assertIn("hiro-apple-music/web/index.html", names)
            self.assertIn("hiro-apple-music/web/app.js", names)
            self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))
            manifest = json.loads(tf.extractfile("hiro-apple-music/plugin.json").read().decode("utf-8"))
            self.assertEqual(manifest["id"], PLUGIN_ID)
            self.assertEqual(manifest["runtime"], "command")
            self.assertIn("source", manifest["capabilities"])
            self.assertIn("source.search", manifest["supported_actions"])
            self.assertIn("source.resolve", manifest["supported_actions"])
            # 0.3.0 added artist-subscription actions and their scopes.
            self.assertEqual(
                manifest["requested_scopes"],
                ["library:read", "jobs:create", "intents:propose", "sources:resolve"],
            )
            self.assertTrue(manifest["auto_grant_scopes"])
            self.assertIn("bridge_url", manifest["config_schema"]["properties"])
            self.assertTrue(manifest["config_schema"]["properties"]["bridge_token"]["secret"])


class AuthAndHealthTests(IntegrationTestCase):
    def test_auth_and_health(self) -> None:
        bridge = self.start_bridge()
        status, _headers, body = http_request("GET", bridge.base + "/health")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")
        status, _headers, body = http_request("GET", bridge.base + "/health", token=TOKEN)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["service"], "hiro-bridge")
        self.assertEqual(body["hiro_version"], "hiro fake 0.1.0")
        self.assertFalse(body["state_ready"])
        self.assertEqual(body["search_country"], "US")
        bridge.state_dir.mkdir(parents=True, exist_ok=True)
        (bridge.state_dir / "session.json").write_text("{}", encoding="utf-8")
        status, _headers, body = http_request("GET", bridge.base + "/health", token=TOKEN)
        self.assertTrue(body["state_ready"])

        status, _headers, body = http_request("POST", bridge.base + "/resolve", body={"ref_id": "itunes:1122782283"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")

        out = self.plugin_req(bridge, "source.health")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["plugin_id"], PLUGIN_ID)
        self.assertEqual(out["data"]["bridge"]["service"], "hiro-bridge")
        self.assertTrue(out["data"]["bridge"]["hiro_available"])
        self.assertTrue(out["data"]["bridge"]["state_ready"])

    def test_auto_storefront_detection_from_hiro_session(self) -> None:
        bridge = self.start_bridge(subdir="auto-country", search_country="auto")
        bridge.state_dir.mkdir(parents=True, exist_ok=True)
        (bridge.state_dir / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")
        status, _headers, body = http_request("GET", bridge.base + "/health", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["search_country"], "US")
        self.assertEqual(body["search_country_mode"], "auto")
        self.assertEqual(body["account_storefront"], "US")
        out = self.plugin_req(
            bridge,
            "source.search",
            {"query": "Coldplay", "limit": 2},
            extra_config={"search_country": "auto"},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.itunes.requests[-1]["query"].get("country"), "US")
        self.assertEqual(out["data"]["items"][0]["ref_id"], "itunes:1122782283")

    def test_plugin_config_errors_and_redaction(self) -> None:
        bridge = self.start_bridge()
        wrong = "wrong-secret-token-should-not-leak"
        out = self.plugin_req(bridge, "source.search", {"query": "Coldplay"}, token=wrong)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "unauthorized")
        self.assertNotIn(wrong, json.dumps(out, ensure_ascii=False))

        out = self.run_plugin({"action": "source.search", "payload": {"query": "x"}, "config": {}})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "invalid_config")

        out = self.plugin_req(bridge, "nope")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "unsupported_action")

        out = self.run_plugin(raw_input="{bad json")
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "invalid_request")


class SearchTests(IntegrationTestCase):
    def test_source_search_mapping(self) -> None:
        bridge = self.start_bridge()
        out = self.plugin_req(bridge, "source.search", {"query": "Coldplay", "limit": 2})
        self.assertTrue(out["ok"], out)
        data = out["data"]
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["platforms"][0]["id"], "apple_music")
        first = data["items"][0]
        self.assertEqual(first["ref_id"], "itunes:1122782283")
        self.assertEqual(first["plugin_id"], PLUGIN_ID)
        self.assertEqual(first["title"], "Yellow")
        self.assertEqual(first["artist"], "Coldplay")
        self.assertEqual(first["artists"], ["Coldplay"])
        self.assertEqual(first["album"], "Parachutes")
        self.assertEqual(first["duration_ms"], 266000)
        self.assertEqual(first["platform"], "apple_music")
        self.assertEqual(first["platform_label"], "Apple Music")
        self.assertTrue(first["cover_url"].endswith("600x600bb.jpg"))
        self.assertIn("alac", first["qualities"])
        self.assertIn("hi-res", first["qualities"])
        last = self.itunes.requests[-1]
        self.assertEqual(last["path"], "/search")
        self.assertEqual(last["query"].get("term"), "Coldplay")
        self.assertEqual(last["query"].get("country"), "US")
        self.assertEqual(last["query"].get("entity"), "song")
        self.assertEqual(last["query"].get("limit"), "2")

    def test_limit_country_and_empty_query(self) -> None:
        bridge = self.start_bridge()
        out = self.plugin_req(bridge, "source.search", {"query": "Coldplay", "limit": 1})
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["data"]["items"]), 1)
        out = self.plugin_req(bridge, "source.search", {"query": "晴天"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["items"][0]["title"], "晴天")
        self.assertEqual(out["data"]["items"][0]["artist"], "周杰倫")
        out = self.plugin_req(bridge, "source.search", {"query": "   "})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "invalid_request")


class AmpSearchTests(IntegrationTestCase):
    def test_amp_api_search_used_when_enabled(self) -> None:
        bridge = self.start_bridge(subdir="amp-search", amp_search=True)
        out = self.plugin_req(bridge, "source.search", {"query": "周杰伦", "limit": 2})
        self.assertTrue(out["ok"], out)
        items = out["data"]["items"]
        self.assertEqual([i["title"] for i in items], ["七里香", "发如雪"])
        self.assertEqual(items[0]["artist"], "周杰伦")
        self.assertEqual(items[0]["album"], "七里香")
        self.assertEqual(items[0]["ref_id"], "itunes:1721450037")
        self.assertEqual(items[0]["duration_ms"], 297200)
        self.assertTrue(items[0]["cover_url"].startswith("https://is1-ssl.mzstatic.com/"))
        amp_reqs = [r for r in self.itunes.requests if r["path"] == "/amp/v1/catalog/US/search"]
        self.assertEqual(len(amp_reqs), 1)
        self.assertEqual(amp_reqs[0]["query"].get("types"), "songs")
        self.assertEqual(amp_reqs[0]["query"].get("l"), "zh-Hans-CN")
        self.assertEqual(amp_reqs[0]["query"].get("term"), "周杰伦")
        # iTunes Search API must not be touched when amp-api succeeds.
        self.assertFalse(any(r["path"] == "/search" for r in self.itunes.requests))
        status, _headers, body = http_request("GET", bridge.base + "/health", token=TOKEN)
        self.assertEqual(body["search_engine"], "amp-api")
        self.assertEqual(body["amp_lang"], "zh-Hans-CN")

    def test_amp_api_successful_empty_result_does_not_hit_itunes(self) -> None:
        bridge = self.start_bridge(subdir="amp-empty", amp_search=True)
        out = self.plugin_req(bridge, "source.search", {"query": "Coldplay", "limit": 2})
        self.assertTrue(out["ok"], out)
        # amp-api answered successfully with no songs; that is a real answer,
        # so the iTunes fallback must not run (it would return unrelated noise).
        self.assertEqual(out["data"]["items"], [])
        self.assertFalse(any(r["path"] == "/search" for r in self.itunes.requests))

    def test_amp_disabled_uses_itunes(self) -> None:
        bridge = self.start_bridge(subdir="amp-off", amp_search=False)
        out = self.plugin_req(bridge, "source.search", {"query": "Coldplay", "limit": 2})
        self.assertTrue(out["ok"], out)
        self.assertFalse(any(r["path"].startswith("/amp/") for r in self.itunes.requests))
        status, _headers, body = http_request("GET", bridge.base + "/health", token=TOKEN)
        self.assertEqual(body["search_engine"], "itunes")


class ResolveTests(IntegrationTestCase):
    def test_preview_uses_public_itunes_clip_without_hiro(self) -> None:
        bridge = self.start_bridge()
        out = self.plugin_req(bridge, "source.resolve", {"ref_id": "itunes:1122782283", "title": "Yellow", "preferred_quality": "standard"})
        self.assertTrue(out["ok"], out)
        data = out["data"]
        self.assertEqual(data["mode"], "preview")
        self.assertEqual(data["quality"], "standard")
        self.assertTrue(data["download_url"].startswith(self.itunes.base + "/preview/1122782283.m4a"))
        self.assertEqual(data["stream_url"], data["download_url"])
        self.assertEqual(data["mime_hint"], "audio/mp4")
        self.assertEqual(data["resolved_by_plugin_id"], PLUGIN_ID)
        status, headers, raw = http_request("GET", data["stream_url"])
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "audio/mp4")
        self.assertTrue(raw.startswith(b"FAKE-PREVIEW:"))
        self.assertEqual(bridge.invocation_count(), 0)

    def test_download_resolve_file_range_and_cache(self) -> None:
        bridge = self.start_bridge()
        out = self.plugin_req(
            bridge,
            "source.resolve",
            {"ref_id": "itunes:1122782283", "title": "Yellow", "artist": "Coldplay", "preferred_quality": "flac", "min_quality_floor": "lossless"},
        )
        self.assertTrue(out["ok"], out)
        data = out["data"]
        self.assertEqual(data["mode"], "download")
        self.assertEqual(data["quality"], "hi-res")
        self.assertTrue(data["download_url"].startswith(bridge.base + "/file/"))
        self.assertNotIn(TOKEN, data["download_url"])
        self.assertEqual(data["mime_hint"], "audio/mp4")
        self.assertEqual(data["resolved_by_plugin_id"], PLUGIN_ID)
        expected = b"FAKE-AUDIO-hi-res:" + bytes(range(256)) * 80

        status, headers, raw = http_request("GET", data["download_url"])
        self.assertEqual(status, 200, raw)
        self.assertEqual(headers.get("content-type"), "audio/mp4")
        self.assertEqual(headers.get("accept-ranges"), "bytes")
        self.assertEqual(int(headers.get("content-length")), len(expected))
        self.assertEqual(raw, expected)

        status, headers, raw = http_request("GET", data["download_url"], headers={"Range": "bytes=0-9"})
        self.assertEqual(status, 206, raw)
        self.assertEqual(raw, expected[:10])
        self.assertEqual(headers.get("content-range"), f"bytes 0-9/{len(expected)}")
        self.assertEqual(int(headers.get("content-length")), 10)

        status, headers, raw = http_request("HEAD", data["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(int(headers.get("content-length")), len(expected))
        self.assertEqual(raw, b"")

        invocations = bridge.invocations()
        self.assertEqual(len(invocations), 1)
        args = invocations[0]
        self.assertEqual(args[0], "run")
        self.assertIn("https://music.apple.com/us/album/yellow/1122782080?i=1122782283&uo=4", args)
        self.assertIn("--quality", args)
        self.assertEqual(args[args.index("--quality") + 1], "hi-res")
        self.assertIn("--state", args)
        self.assertEqual(args[args.index("--state") + 1], str(bridge.state_dir))
        self.assertIn("--overwrite", args)
        self.assertIn("--no-sidecars", args)

        again = self.plugin_req(bridge, "source.resolve", {"ref_id": "itunes:1122782283", "preferred_quality": "flac"})
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["data"]["download_url"], data["download_url"])
        status, _headers, raw2 = http_request("GET", again["data"]["download_url"])
        self.assertEqual(status, 200)
        self.assertEqual(raw2, expected)
        self.assertEqual(bridge.invocation_count(), 1)

    def test_hires_mapping_and_url_ref(self) -> None:
        bridge = self.start_bridge()
        out = self.plugin_req(bridge, "source.resolve", {"ref_id": "itunes:535824738", "preferred_quality": "hires"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["quality"], "hi-res")
        status, _headers, raw = http_request("GET", out["data"]["download_url"])
        self.assertEqual(status, 200)
        self.assertTrue(raw.startswith(b"FAKE-AUDIO-hi-res:"))
        self.assertEqual(out["data"]["title"], "晴天")
        self.assertEqual(out["data"]["artist"], "周杰倫")

        direct = self.plugin_req(
            bridge,
            "source.resolve",
            {"ref_id": "https://music.apple.com/us/album/fix-you/1122782081?i=1122782299", "preferred_quality": "aac"},
        )
        self.assertTrue(direct["ok"], direct)
        self.assertEqual(direct["data"]["quality"], "aac")
        self.assertEqual(direct["data"]["title"], "Fix You")

    def test_hires_request_falls_back_to_alac_when_track_has_no_hires(self) -> None:
        bridge = self.start_bridge(subdir="no-hires", no_hires=True)
        out = self.plugin_req(
            bridge,
            "source.resolve",
            {"ref_id": "itunes:535824738", "preferred_quality": "flac"},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["quality"], "hi-res")
        status, _headers, raw = http_request("GET", out["data"]["download_url"])
        self.assertEqual(status, 200, raw)
        self.assertTrue(bytes(raw).startswith(b"FAKE-AUDIO-alac:"))
        invocations = bridge.invocations()
        self.assertEqual([inv[inv.index("--quality") + 1] for inv in invocations], ["hi-res", "alac"])
        saved = json.loads((bridge.cache_dir / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(list(saved.values())[0]["effective_quality"], "alac")


class SecurityAndFailureTests(IntegrationTestCase):
    def test_rejects_non_apple_urls_and_unknown_ids(self) -> None:
        bridge = self.start_bridge()
        before = bridge.invocation_count()
        out = self.plugin_req(bridge, "source.resolve", {"ref_id": "https://evil.example/audio.m4a", "preferred_quality": "alac"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "invalid_request")
        out = self.plugin_req(bridge, "source.resolve", {"ref_id": "itunes:999999999", "preferred_quality": "alac"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "not_found")
        self.assertEqual(bridge.invocation_count(), before)

        status, _headers, body = http_request("GET", bridge.base + "/file/../../etc/passwd")
        self.assertEqual(status, 404)
        status, _headers, body = http_request("GET", bridge.base + "/file/" + "0" * 32)
        self.assertEqual(status, 404)

    def test_hiro_failure_surfaces_and_retries_are_bounded(self) -> None:
        bridge = self.start_bridge(subdir="fail-bridge", max_attempts=1, fail=True)
        out = self.plugin_req(bridge, "source.resolve", {"ref_id": "itunes:1122782283", "preferred_quality": "aac"})
        self.assertTrue(out["ok"], out)
        url = out["data"]["download_url"]
        status, _headers, raw = http_request("GET", url)
        self.assertEqual(status, 502, raw)
        self.assertEqual(raw["error"]["code"], "download_failed")
        self.assertIn("simulated", raw["error"]["message"])
        self.assertNotIn(TOKEN, json.dumps(raw, ensure_ascii=False))

        out2 = self.plugin_req(bridge, "source.resolve", {"ref_id": "itunes:1122782283", "preferred_quality": "aac"})
        self.assertFalse(out2["ok"])
        self.assertEqual(out2["error"]["code"], "download_failed")
        self.assertNotIn(TOKEN, json.dumps(out2, ensure_ascii=False))
        self.assertEqual(bridge.invocation_count(), 1)


class FlacLocalizedTagTests(IntegrationTestCase):
    """Verify ffmpeg writes Apple official localized tags on transcode and retags cached FLACs."""

    @staticmethod
    def _has_ffmpeg() -> bool:
        import shutil
        return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

    @staticmethod
    def _probe_tags(path: Path) -> dict[str, str]:
        proc = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        fmt = json.loads(proc.stdout).get("format") or {}
        tags = fmt.get("tags") or {}
        return {str(k).lower(): str(v) for k, v in tags.items()}

    def test_flac_transcode_overwrites_us_english_tags_with_chinese(self) -> None:
        if not self._has_ffmpeg():
            self.skipTest("ffmpeg/ffprobe not installed")
        src_m4a = self.tmp / "us-english.m4a"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2",
                "-c:a", "alac",
                "-metadata", "title=Common Jasmin Orange",
                "-metadata", "artist=Jay Chou",
                "-metadata", "album=Common Jasmin Orange",
                "-metadata", "album_artist=Jay Chou",
                str(src_m4a),
            ],
            check=True,
        )
        bridge = self.start_bridge(
            subdir="flac-tags",
            amp_search=True,
            output_format="flac",
            fake_audio_file=src_m4a,
        )
        # Resolve directly by amp-api song ID without searching first (tests lookup_song too).
        out = self.plugin_req(
            bridge,
            "source.resolve",
            {"ref_id": "itunes:1721450037", "preferred_quality": "flac"},
        )
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["title"], "七里香")
        self.assertEqual(out["data"]["artist"], "周杰伦")
        status, headers, raw = http_request("GET", out["data"]["download_url"])
        self.assertEqual(status, 200, raw)
        self.assertEqual(headers.get("content-type"), "audio/flac")
        downloaded = self.tmp / "downloaded.flac"
        downloaded.write_bytes(raw)
        tags = self._probe_tags(downloaded)
        self.assertEqual(tags.get("title"), "七里香")
        self.assertEqual(tags.get("artist"), "周杰伦")
        self.assertEqual(tags.get("album"), "七里香")
        self.assertEqual(tags.get("album_artist"), "周杰伦")

    def test_cached_english_flac_is_retagged_without_reinvoking_hiro(self) -> None:
        if not self._has_ffmpeg():
            self.skipTest("ffmpeg/ffprobe not installed")
        tmp_dir = self.tmp / "retag-cache"
        files_dir = tmp_dir / "cache" / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        url = "https://music.apple.com/us/album/qi-li-xiang/1721450027?i=1721450037"
        key = hashlib.sha256(f"{url}\nhi-res".encode("utf-8")).hexdigest()[:24]
        cached_flac = files_dir / f"{key}.flac"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2",
                "-c:a", "flac",
                "-metadata", "title=Common Jasmin Orange",
                "-metadata", "artist=Jay Chou",
                "-metadata", "album=Common Jasmin Orange",
                "-metadata", "album_artist=Jay Chou",
                str(cached_flac),
            ],
            check=True,
        )
        # Pre-seed an old v0.1.0 ready job (no tagged_meta field).
        (tmp_dir / "cache" / "jobs.json").write_text(
            json.dumps(
                {
                    key: {
                        "key": key,
                        "url": url,
                        "quality": "hi-res",
                        "ref_id": "itunes:1721450037",
                        "title": "Common Jasmin Orange",
                        "artist": "Jay Chou",
                        "album": "Common Jasmin Orange",
                        "filename": "Jay Chou - Common Jasmin Orange.flac",
                        "status": "ready",
                        "attempts": 1,
                        "error": None,
                        "file": cached_flac.name,
                        "size": cached_flac.stat().st_size,
                        "mime": "audio/flac",
                        "created_at": time.time(),
                        "updated_at": time.time(),
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        bridge = self.start_bridge(subdir="retag-cache", amp_search=True, output_format="flac")
        out = self.plugin_req(
            bridge,
            "source.resolve",
            {"ref_id": "itunes:1721450037", "preferred_quality": "flac"},
        )
        self.assertTrue(out["ok"], out)
        status, headers, raw = http_request("GET", out["data"]["download_url"])
        self.assertEqual(status, 200, raw)
        self.assertEqual(headers.get("content-type"), "audio/flac")
        # Hiro must NOT be invoked because the cached FLAC was retagged in place via -c:a copy.
        self.assertEqual(bridge.invocation_count(), 0)
        retagged_dl = self.tmp / "retagged.flac"
        retagged_dl.write_bytes(raw)
        tags = self._probe_tags(retagged_dl)
        self.assertEqual(tags.get("title"), "七里香")
        self.assertEqual(tags.get("artist"), "周杰伦")
        self.assertEqual(tags.get("album"), "七里香")
        self.assertEqual(tags.get("album_artist"), "周杰伦")
        saved = json.loads((bridge.cache_dir / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(saved[key]["tagged_meta"]["title"], "七里香")

    def test_direct_file_get_retags_cached_english_flac_without_resolve(self) -> None:
        """Simulates Yuki's Retry button calling GET /file/<token> directly without POST /resolve."""
        if not self._has_ffmpeg():
            self.skipTest("ffmpeg/ffprobe not installed")
        import hmac

        tmp_dir = self.tmp / "retag-direct-get"
        files_dir = tmp_dir / "cache" / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        url = "https://music.apple.com/us/album/qi-li-xiang/1721450027?i=1721450037"
        key = hashlib.sha256(f"{url}\nhi-res".encode("utf-8")).hexdigest()[:24]
        file_token = hmac.new(TOKEN.encode("utf-8"), f"file:{key}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
        cached_flac = files_dir / f"{key}.flac"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2",
                "-c:a", "flac",
                "-metadata", "title=Common Jasmin Orange",
                "-metadata", "artist=Jay Chou",
                "-metadata", "album=Common Jasmin Orange",
                "-metadata", "album_artist=Jay Chou",
                str(cached_flac),
            ],
            check=True,
        )
        (tmp_dir / "cache" / "jobs.json").write_text(
            json.dumps(
                {
                    key: {
                        "key": key,
                        "url": url,
                        "quality": "hi-res",
                        "ref_id": "itunes:1721450037",
                        "title": "Common Jasmin Orange",
                        "artist": "Jay Chou",
                        "album": "Common Jasmin Orange",
                        "filename": "Jay Chou - Common Jasmin Orange.flac",
                        "status": "ready",
                        "attempts": 1,
                        "error": None,
                        "file": cached_flac.name,
                        "size": cached_flac.stat().st_size,
                        "mime": "audio/flac",
                        "created_at": time.time(),
                        "updated_at": time.time(),
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        bridge = self.start_bridge(subdir="retag-direct-get", amp_search=True, output_format="flac")
        # Hit /file/<token> directly — NO /resolve call!
        status, headers, raw = http_request("GET", f"{bridge.base}/file/{file_token}")
        self.assertEqual(status, 200, raw)
        self.assertEqual(headers.get("content-type"), "audio/flac")
        self.assertEqual(bridge.invocation_count(), 0)
        retagged_dl = self.tmp / "retagged-direct.flac"
        retagged_dl.write_bytes(raw)
        tags = self._probe_tags(retagged_dl)
        self.assertEqual(tags.get("title"), "七里香")
        self.assertEqual(tags.get("artist"), "周杰伦")
        self.assertEqual(tags.get("album"), "七里香")
        self.assertEqual(tags.get("album_artist"), "周杰伦")


class SubscriptionTests(IntegrationTestCase):
    """Subscriptions use the fake bridge's /catalog/* endpoints (not fake iTunes)."""

    def _fake_bridge(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        albums = [
            {"album_id": "a1", "name": "叶惠美", "is_single": False, "is_compilation": False, "release_date": "2003-07-31"},
            {"album_id": "a2", "name": "2004无与伦比演唱会 (Live)", "is_single": False, "is_compilation": False, "release_date": "2004-11-01"},
            {"album_id": "a3", "name": "说好不哭 - Single", "is_single": True, "is_compilation": False, "release_date": "2019-09-16"},
            {"album_id": "a4", "name": "不能说的秘密电影原声带", "is_single": False, "is_compilation": False, "release_date": "2007-08-13"},
        ]
        tracks = {
            "a1": [
                {"ref_id": "itunes:1", "track_id": "1", "title": "晴天", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 269000, "track_no": 3, "disc_no": 1, "isrc": "X1"},
                {"ref_id": "itunes:2", "track_id": "2", "title": "晴天 (Live)", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 269000, "track_no": 4, "disc_no": 1, "isrc": "X2"},
                {"ref_id": "itunes:5", "track_id": "5", "title": "以父之名", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 342000, "track_no": 1, "disc_no": 1, "isrc": "X5"},
                {"ref_id": "itunes:6", "track_id": "6", "title": "轨迹 (Kala)", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 325000, "track_no": 6, "disc_no": 1, "isrc": "X6"},
                {"ref_id": "itunes:7", "track_id": "7", "title": "断了的弦 (卡拉OK)", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 290000, "track_no": 7, "disc_no": 1, "isrc": "X7"},
                {"ref_id": "itunes:8", "track_id": "8", "title": "晴天 (Piano Version)", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 260000, "track_no": 8, "disc_no": 1, "isrc": "X8"},
                {"ref_id": "itunes:10", "track_id": "10", "title": "夜曲 (纯音乐)", "artist": "周杰伦", "album": "叶惠美", "duration_ms": 226000, "track_no": 9, "disc_no": 1, "isrc": "X10"},
                {"ref_id": "itunes:11", "track_id": "11", "title": "Guest Interlude", "artist": "เทิดศักดิ์ จันทร์ปาน", "album": "叶惠美", "duration_ms": 120000, "track_no": 10, "disc_no": 1, "isrc": "X11"},
            ],
            "a2": [{"ref_id": "itunes:9", "track_id": "9", "title": "以父之名 (Live)", "artist": "周杰伦", "album": "2004无与伦比演唱会 (Live)", "isrc": "X9"}],
            "a3": [{"ref_id": "itunes:4", "track_id": "4", "title": "说好不哭", "artist": "周杰伦 & 阿信", "album": "说好不哭 - Single", "duration_ms": 337000, "track_no": 1, "disc_no": 1, "isrc": "X4"}],
            "a4": [
                {"ref_id": "itunes:41", "track_id": "41", "title": "Opening", "artist": "เทิดศักดิ์ จันทร์ปาน", "album": "不能说的秘密电影原声带", "duration_ms": 152000, "track_no": 1, "disc_no": 1, "isrc": "X41"},
                {"ref_id": "itunes:42", "track_id": "42", "title": "脚踏车", "artist": "周杰伦 & เทิดศักดิ์ จันทร์ปาน", "album": "不能说的秘密电影原声带", "duration_ms": 135000, "track_no": 2, "disc_no": 1, "isrc": "X42"},
            ],
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _j(self, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                u = urllib.parse.urlsplit(self.path)
                q = urllib.parse.parse_qs(u.query)
                if u.path == "/health":
                    return self._j({"ok": True, "service": "hiro-bridge", "search_country": "US"})
                if u.path == "/catalog/artists":
                    return self._j({"items": [{"artist_id": "300117743", "name": "周杰伦", "genre": "国语流行"}], "country": "US"})
                if u.path == "/catalog/artist_albums":
                    return self._j({"items": albums, "artist_id": "300117743", "country": "US"})
                if u.path == "/catalog/album_tracks":
                    aid = q.get("album_id", [""])[0]
                    return self._j({"items": tracks.get(aid, []), "album_id": aid, "country": "US"})
                return self._j({"ok": False, "error": {"code": "not_found", "message": "x"}})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _call(self, base: str, data_dir: Path, action: str, payload: dict | None = None, extra: dict | None = None) -> dict:
        cfg = {"bridge_url": base, "bridge_token": TOKEN, "search_country": "US", "subscriptions_enabled": True}
        if extra:
            cfg.update(extra)
        env = dict(os.environ)
        env["YUKI_PLUGIN_DATA_DIR"] = str(data_dir)
        proc = subprocess.run(
            [sys.executable, str(BUILD / PLUGIN_DIR / "main.py")],
            input=json.dumps({"action": action, "payload": payload or {}, "config": cfg}, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            cwd=str(BUILD / PLUGIN_DIR),
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return json.loads(proc.stdout.decode("utf-8"))

    def test_subscription_add_filters_live_and_dedupes(self) -> None:
        base = self._fake_bridge()
        data_dir = self.tmp / "subs-data"
        out = self._call(base, data_dir, "subscriptions.add", {"artist_id": "300117743", "name": "周杰伦", "include_singles": True})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["catalog_tracks"], 3)  # 晴天 / 以父之名 (Live skipped) / 说好不哭
        self.assertEqual(out["data"]["pending"], 3)

        listed = self._call(base, data_dir, "subscriptions.list")
        self.assertEqual(listed["data"]["items"][0]["total"], 3)
        self.assertEqual(listed["data"]["items"][0]["pending"], 3)

        tracks = self._call(base, data_dir, "subscriptions.tracks", {"state": "pending"})
        titles = [t["title"] for t in tracks["data"]["items"]]
        self.assertEqual(titles, ["以父之名", "晴天", "说好不哭"])  # sorted by track_no
        self.assertTrue(any(t["is_single"] for t in tracks["data"]["items"]))

        # Marking one queued removes it from the pending bucket.
        self._call(base, data_dir, "subscriptions.mark", {"ref_ids": ["itunes:4"], "state": "queued"})
        listed = self._call(base, data_dir, "subscriptions.list")
        self.assertEqual(listed["data"]["items"][0]["queued"], 1)
        self.assertEqual(listed["data"]["items"][0]["pending"], 2)

        # Removing the subscription clears its rows.
        self._call(base, data_dir, "subscriptions.remove", {"artist_id": "300117743"})
        self.assertEqual(self._call(base, data_dir, "subscriptions.list")["data"]["items"], [])

    def test_subscription_without_singles_skips_single_albums(self) -> None:
        base = self._fake_bridge()
        data_dir = self.tmp / "subs-data-2"
        out = self._call(base, data_dir, "subscriptions.add", {"artist_id": "300117743", "include_singles": False})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["data"]["catalog_tracks"], 2)  # 叶惠美 only
        tracks = self._call(base, data_dir, "subscriptions.tracks", {"state": "pending"})
        self.assertEqual([t["title"] for t in tracks["data"]["items"]], ["以父之名", "晴天"])

    def test_subscription_batched_incremental_sync(self) -> None:
        base = self._fake_bridge()
        data_dir = self.tmp / "subs-data-3"
        first = self._call(base, data_dir, "subscriptions.add", {"artist_id": "300117743", "include_singles": True, "batch_albums": 1})
        self.assertTrue(first["ok"], first)
        self.assertFalse(first["data"]["done"])
        self.assertEqual(first["data"]["total_albums"], 2)
        self.assertEqual(first["data"]["synced_albums"], 1)
        self.assertEqual(first["data"]["remaining_albums"], 1)
        self.assertEqual(first["data"]["catalog_tracks"], 2)

        second = self._call(base, data_dir, "subscriptions.sync_now", {"artist_id": "300117743", "batch_albums": 1})
        self.assertTrue(second["ok"], second)
        self.assertTrue(second["data"]["done"])
        self.assertEqual(second["data"]["synced_albums"], 2)
        self.assertEqual(second["data"]["remaining_albums"], 0)
        self.assertEqual(second["data"]["catalog_tracks"], 3)
        self.assertEqual(second["data"]["new_tracks"], 1)

        # Third sync skips already-synced albums immediately with 0 new tracks.
        third = self._call(base, data_dir, "subscriptions.sync_now", {"artist_id": "300117743"})
        self.assertTrue(third["ok"], third)
        self.assertTrue(third["data"]["done"])
        self.assertEqual(third["data"]["batch_synced"], 0)
        self.assertEqual(third["data"]["new_tracks"], 0)
        self.assertEqual(third["data"]["catalog_tracks"], 3)

    def test_subscription_prunes_legacy_kala_pending_rows(self) -> None:
        import sqlite3

        base = self._fake_bridge()
        data_dir = self.tmp / "subs-data-prune"
        out = self._call(base, data_dir, "subscriptions.add", {"artist_id": "300117743", "include_singles": False})
        self.assertTrue(out["ok"], out)
        # Simulate pre-0.4.3 DB that already had a Kala track in pending state.
        conn = sqlite3.connect(str(data_dir / "subscriptions.sqlite"))
        with conn:
            conn.execute(
                "INSERT INTO tracks (ref_id, artist_id, track_id, title, artist, album, album_id, state, added_at, updated_at)"
                " VALUES ('itunes:999', '300117743', '999', '轨迹 (Kala)', '周杰伦', '寻找周杰伦', 'a1', 'pending', 1, 1)"
            )
            conn.execute(
                "INSERT INTO tracks (ref_id, artist_id, track_id, title, artist, album, album_id, state, added_at, updated_at)"
                " VALUES ('itunes:998', '300117743', '998', 'Kalashnikov', '周杰伦', 'Ghost Stories', 'a1', 'pending', 1, 1)"
            )
            conn.execute(
                "INSERT INTO tracks (ref_id, artist_id, track_id, title, artist, album, album_id, state, added_at, updated_at)"
                " VALUES ('itunes:997', '300117743', '997', 'Opening', 'เทิดศักดิ์ จันทร์ปาน', '不能说的秘密电影原声带', 'a4', 'pending', 1, 1)"
            )
        conn.close()
        tracks = self._call(base, data_dir, "subscriptions.tracks", {"state": "pending"})
        titles = [t["title"] for t in tracks["data"]["items"]]
        self.assertNotIn("轨迹 (Kala)", titles)
        self.assertNotIn("Opening", titles)
        self.assertIn("Kalashnikov", titles)  # 'Ghost' must not trigger OST regex; 'Kalashnikov' must not trigger Kala regex
        listed = self._call(base, data_dir, "subscriptions.list")
        self.assertEqual(listed["data"]["items"][0]["pending"], 3)  # 以父之名, 晴天, Kalashnikov
        self.assertEqual(listed["data"]["items"][0]["skipped"], 2)  # 轨迹 (Kala) + Opening (OST/non-artist)
        self.assertEqual(listed["data"]["items"][0]["total"], 3)  # excludes skipped

        # Pending rows must be ordered ahead of failed rows so auto-batch never loops on failures.
        self._call(base, data_dir, "subscriptions.mark", {"ref_ids": ["itunes:5"], "state": "failed"})
        ordered = self._call(base, data_dir, "subscriptions.tracks", {"state": "pending"})
        self.assertEqual(ordered["data"]["items"][-1]["ref_id"], "itunes:5")
        self.assertEqual(ordered["data"]["items"][-1]["state"], "failed")

    def test_subscription_optional_include_soundtrack_still_filters_other_artist(self) -> None:
        base = self._fake_bridge()
        data_dir = self.tmp / "subs-data-ost"
        out = self._call(
            base,
            data_dir,
            "subscriptions.add",
            {"artist_id": "300117743", "name": "周杰伦", "include_singles": False, "skip_soundtracks": False, "artist_match_only": True},
        )
        self.assertTrue(out["ok"], out)
        tracks = self._call(base, data_dir, "subscriptions.tracks", {"state": "pending"})
        titles = [t["title"] for t in tracks["data"]["items"]]
        # Keeps 脚踏车 (周杰伦 & เทิดศักดิ์ จันทร์ปาน) because skip_soundtracks=False and artist matches 周杰伦,
        # but still drops Opening and Guest Interlude (non-Jay-Chou artist).
        self.assertIn("脚踏车", titles)
        self.assertNotIn("Opening", titles)
        self.assertNotIn("Guest Interlude", titles)


if __name__ == "__main__":
    unittest.main(verbosity=2)
