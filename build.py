#!/usr/bin/env python3
"""Build the installable Yuki plugin package for hiro-apple-music (deterministic tar.gz)."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "yuki-plugin"
BUILD = ROOT / "build"
DIST = ROOT / "dist"
PLUGIN_ID = "hiro-apple-music"
IGNORED = {"__pycache__", ".DS_Store", ".pytest_cache"}


def validate_manifest() -> dict:
    manifest = json.loads((SRC / "plugin.json").read_text(encoding="utf-8"))
    required = ["api_version", "id", "name", "version", "description", "runtime", "entrypoint", "capabilities", "requested_scopes"]
    missing = [k for k in required if k not in manifest]
    if missing:
        raise SystemExit(f"plugin.json missing keys: {missing}")
    if manifest["api_version"] != 1:
        raise SystemExit("api_version must be 1")
    if manifest["id"] != PLUGIN_ID or not re.match(r"^[a-z0-9][a-z0-9_-]{1,47}$", manifest["id"]):
        raise SystemExit("invalid plugin id")
    if manifest["runtime"] != "command":
        raise SystemExit("runtime must be command")
    if not (SRC / manifest["entrypoint"]).is_file():
        raise SystemExit("entrypoint not found")
    ui = manifest.get("ui") or {}
    if not (SRC / ui.get("dir", "web") / ui.get("entry", "index.html")).is_file():
        raise SystemExit("UI entry not found")
    if "source" not in manifest["capabilities"]:
        raise SystemExit("source capability required")
    return manifest


def tar_bytes(root: Path, plugin_id: str) -> bytes:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        base = root / plugin_id
        paths = [base] + sorted(base.rglob("*"))
        for path in sorted(paths, key=lambda p: (p != base, str(p.relative_to(root)))):
            rel = path.relative_to(base)
            if any(part in IGNORED for part in rel.parts):
                continue
            if path.suffix in (".pyc", ".pyo"):
                continue
            arcname = str(path.relative_to(root)) + ("/" if path.is_dir() else "")
            info = tarfile.TarInfo(arcname)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if path.is_dir():
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            elif path.is_file():
                data = path.read_bytes()
                info.type = tarfile.REGTYPE
                info.mode = 0o755 if path.name == "main.py" else 0o644
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(tar_buf.getvalue())
    return gz_buf.getvalue()


def write_catalog(manifest: dict, filename: str, digest: str, size: int, repo: str) -> Path:
    repo = repo.strip().strip("/")
    tag = f"v{manifest['version']}"
    dl_url = f"https://github.com/{repo}/releases/download/{tag}/{filename}"
    asset = {
        "url": dl_url,
        "sha256": digest,
        "file": filename,
        "size": size,
    }
    catalog = {
        "schema_version": 1,
        "plugins": [
            {
                "id": PLUGIN_ID,
                "name": manifest["name"],
                "version": manifest["version"],
                "description": manifest["description"],
                "capabilities": manifest["capabilities"],
                "downloads": {
                    "linux-amd64": asset,
                    "linux-arm64": asset,
                },
                "homepage": f"https://github.com/{repo}",
            }
        ],
    }
    out = ROOT / "catalog.json"
    out.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build hiro-apple-music Yuki plugin package.")
    parser.add_argument(
        "--repo",
        default=os.environ.get("HIRO_PLUGIN_REPO", ""),
        help="Optional GitHub repo (owner/repo) to also generate root catalog.json for Yuki custom plugin store.",
    )
    args = parser.parse_args(argv)

    manifest = validate_manifest()
    if BUILD.exists():
        shutil.rmtree(BUILD)
    DIST.mkdir(parents=True, exist_ok=True)
    for old in DIST.glob("*.tar.gz"):
        old.unlink()
    out_dir = BUILD / PLUGIN_ID
    shutil.copytree(SRC, out_dir, ignore=shutil.ignore_patterns(*IGNORED, "*.pyc", "*.pyo"))
    blob = tar_bytes(BUILD, PLUGIN_ID)
    filename = f"{PLUGIN_ID}-{manifest['version']}.tar.gz"
    (DIST / filename).write_bytes(blob)
    digest = hashlib.sha256(blob).hexdigest()
    (DIST / "SHA256SUMS").write_text(f"{digest}  {filename}\n", encoding="utf-8")
    index = {
        "id": PLUGIN_ID,
        "name": manifest["name"],
        "version": manifest["version"],
        "file": filename,
        "sha256": digest,
        "bytes": len(blob),
        "capabilities": manifest["capabilities"],
        "requested_scopes": manifest["requested_scopes"],
        "bridge_protocol": "hiro-bridge/0.1",
    }
    (DIST / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"built {filename}  {len(blob)} bytes  sha256={digest}")
    if args.repo.strip():
        cat_path = write_catalog(manifest, filename, digest, len(blob), args.repo)
        print(f"updated {cat_path.name} -> https://github.com/{args.repo.strip().strip('/')}/releases/download/v{manifest['version']}/{filename}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
