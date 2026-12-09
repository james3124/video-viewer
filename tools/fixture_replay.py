"""Replay a profile's structural fixture without touching the network.

Fixtures live in `tools/fixtures/<host>.json`. They store the *shape* of a
video page (lazy frames, an encoded payload, a player router, an HLS master)
with placeholder CDNs — never cookies, tokens or live signed URLs. A replay
proves that a code change still resolves the shape; `learn_site.py --check`
separately proves the live page still has that shape (drift).

Both `tools/learn_site.py` and `tools/backend_check.py` use this module.
"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import server  # noqa: E402

FIXTURE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def load(host: str) -> dict:
    path = os.path.join(FIXTURE_DIR, host + ".json")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def hosts() -> list[str]:
    if not os.path.isdir(FIXTURE_DIR):
        return []
    return sorted(f[:-5] for f in os.listdir(FIXTURE_DIR) if f.endswith(".json"))


def replay(host: str, data: dict | None = None) -> tuple[bool, str, dict | None]:
    """Return (pass, detail, info) for one fixture replay."""
    fx = data if data is not None else load(host)
    page = fx.get("page_html") or ""
    frames = fx.get("frames") or {}
    master = fx.get("master") or ""

    def fixture_fetch(url: str):
        for marker, body in frames.items():
            if marker in url:
                return (url, body)
        if master and "master.m3u8" in url:
            return (url, master)
        return (url, page)

    def fixture_head(url, headers, page_url, timeout=5):
        # A stub: fixtures test extraction shape, not a CDN's current headers.
        return 206, {"Content-Type": "video/mp4", "Content-Length": "1048576"}

    old_fetch, old_head = server._fetch_html, server._universal_head
    old_verify = server._universal._VERIFY if server._universal else None
    try:
        server._fetch_html = fixture_fetch
        server._universal_head = fixture_head
        if server._universal is not None:
            server._universal._VERIFY = True
        info = server.extra_site_extract(fx["url"], html=page)
        if not info:
            return False, "profile returned no info", None
        expected = fx.get("expected") or {}
        formats = info.get("formats") or []
        stage = str(info.get("extractor_key") or "").split(":", 1)[-1]
        problems = []
        if info.get("profile") != fx["host"]:
            problems.append(f"profile={info.get('profile')}")
        stages = expected.get("stage_any") or []
        if stages and stage not in stages:
            problems.append(f"stage={stage}")
        kinds = sorted({str(f.get("ext")) for f in formats})
        if expected.get("kinds") and kinds != sorted(expected["kinds"]):
            problems.append(f"kinds={kinds}")
        if expected.get("formats") and len(formats) != expected["formats"]:
            problems.append(f"formats={len(formats)}")
        heights = [f.get("height") for f in formats if f.get("height")]
        want = expected.get("heights") or []
        if want and heights[:len(want)] != want:
            problems.append(f"heights={heights}")
        if problems:
            return False, ", ".join(problems), info
        return True, f"{stage}: {len(formats)} format(s) {kinds}", info
    finally:
        server._fetch_html = old_fetch
        server._universal_head = old_head
        if server._universal is not None:
            server._universal._VERIFY = old_verify


if __name__ == "__main__":  # pragma: no cover - CLI convenience
    for host in hosts():
        ok, detail, _ = replay(host)
        print(f"{'PASS' if ok else 'FAIL'} {host:28} {detail}")
