"""Sandbox entrypoint for predicted-crypto-race-02.

Runs offline with no secrets: copies the repo-root PREDICTED.json
(the bind receipt produced by the bind step) byte-for-byte to
$MAKEFUN_OUTPUT_DIR/PREDICTED.json, or /output/PREDICTED.json when
MAKEFUN_OUTPUT_DIR is unset. The live trading bot is python/bot.py and
runs outside the sandbox on the entrant's own machine.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    src = Path(__file__).resolve().parent / "PREDICTED.json"
    if not src.is_file():
        print(f"PREDICTED.json not found next to entrypoint: {src}", file=sys.stderr)
        return 1
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output")
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / "PREDICTED.json"
    shutil.copyfile(src, dest)
    # Read-back guard: the output must be byte-identical to the source and
    # parse as a bind receipt {handle, order, receipt}. Fail loudly rather
    # than hand the grader a truncated or malformed copy.
    src_bytes = src.read_bytes()
    dest_bytes = dest.read_bytes()
    if hashlib.sha256(src_bytes).digest() != hashlib.sha256(dest_bytes).digest():
        print(f"read-back mismatch: {dest} differs from {src}", file=sys.stderr)
        return 1
    try:
        doc = json.loads(dest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"PREDICTED.json is not valid JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(doc, dict) or not doc.get("handle") \
            or not isinstance(doc.get("order"), dict) \
            or not isinstance(doc.get("receipt"), dict):
        print("PREDICTED.json must be {handle, order, receipt}", file=sys.stderr)
        return 1
    if "PLACEHOLDER" in str(doc["handle"]):
        print("WARNING: PREDICTED.json is still the placeholder; "
              "replace it with the real bind receipt before submit",
              file=sys.stderr)
    print(f"copied {src} -> {dest} ({dest.stat().st_size} bytes, verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
