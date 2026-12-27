#!/usr/bin/env python3
"""Fake `hiro` executable used by bridge tests (never touches Apple services)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    args = sys.argv[1:]
    if "--version" in args:
        print("hiro fake 0.1.0")
        return 0
    if not args or args[0] != "run":
        print("unsupported fake hiro command", file=sys.stderr)
        return 2
    out = ""
    quality = "alac"
    for i, arg in enumerate(args):
        if arg == "-o" and i + 1 < len(args):
            out = args[i + 1]
        if arg == "--quality" and i + 1 < len(args):
            quality = args[i + 1]
    counter = os.environ.get("FAKE_HIRO_COUNTER")
    if counter:
        with open(counter, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(args, ensure_ascii=False) + "\n")
    log = os.environ.get("FAKE_HIRO_ARGS_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(args, ensure_ascii=False) + "\n")
    fail_file = os.environ.get("FAKE_HIRO_FAIL_FILE")
    if fail_file and Path(fail_file).exists():
        print("fake hiro: simulated login/session failure", file=sys.stderr)
        return 2
    no_hires_file = os.environ.get("FAKE_HIRO_NO_HIRES_FILE")
    if no_hires_file and Path(no_hires_file).exists() and quality == "hi-res":
        print("fake hiro: no variant matches the requested quality (quality=hi-res)", file=sys.stderr)
        return 2
    time.sleep(float(os.environ.get("FAKE_HIRO_SLEEP") or "0.2"))
    if not out:
        print("fake hiro: missing -o", file=sys.stderr)
        return 2
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    src_audio = os.environ.get("FAKE_HIRO_AUDIO_FILE")
    if src_audio and Path(src_audio).is_file():
        payload = Path(src_audio).read_bytes()
    else:
        payload = (b"FAKE-AUDIO-" + quality.encode("utf-8") + b":" + bytes(range(256)) * 80)
    Path(out).write_bytes(payload)
    print(json.dumps({"ok": True, "out": out, "quality": quality, "size": len(payload)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
