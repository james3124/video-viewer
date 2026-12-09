"""Baseline: which resolver layer answers for the adapter corpus, and how fast.

    .venv/bin/python tools/universal_baseline.py [--out Plans/universal-baseline.json]

Why: before changing `universal.py`, record what the current ladder actually
does — layer, format count, wall time, failure reason — so the refactor can be
compared with numbers instead of impressions. Reads `tools/adapter_urls.txt`
(host<TAB>url) plus a few recent fixes listed below.

The run is read-only (fetch + extract). Point VIEWER_CACHE_DIR at a scratch
directory to keep it out of the live server's cache.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import server  # noqa: E402

RECENT = [
    ("sulasok.co",
     "https://sulasok.co/watch/18842/nagpaisa-muna-kay-classmate-para-"
     "motivated-mag-aral-si-kate"),
    ("yespornpleasexxx.com",
     "https://yespornpleasexxx.com/indica-marie-ass-in-class-d8e5y/"),
    ("animekhor.org",
     "https://animekhor.org/swallowed-star-season-2-episode-223-249-"
     "subtitles-english-indonesian/"),
    ("sulasokvid.co", "https://sulasokvid.co/watch.php?id=r4a0zdv5g2gg"),
    ("hanime.tv", "https://hanime.tv/videos/hentai/overflow-episode-1"),
    ("kisskh.co", "https://kisskh.co/Drama/True-Beauty/Episode-1?id=1195"),
]


def corpus() -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    path = os.path.join(ROOT, "tools", "adapter_urls.txt")
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.replace("\t", " ").split()
            if len(parts) >= 2:
                rows.append((parts[0], parts[1]))
            elif len(parts) == 1:
                rows.append((server._host_of(parts[0]), parts[0]))
    seen = {r[1] for r in rows}
    rows.extend(r for r in RECENT if r[1] not in seen)
    return rows


def layer_of(info: dict) -> str:
    key = str(info.get("extractor_key") or info.get("ie_key") or "")
    if info.get("profile"):
        return f"profile:{info['profile']}"
    if key.startswith("universal"):
        return "universal"
    if key == "sniffed":
        return "sniff"
    if key == "extra":
        return "extra"
    if key and key not in ("Generic", "generic"):
        return f"adapter:{key}"
    return "yt-dlp"


def probe(item: tuple[str, str]) -> dict:
    host, url = item
    started = time.time()
    row = {"host": host, "url": url}
    try:
        info = server.get_info(url)
        fmts = server.browsable_formats(info)
        row.update({
            "ok": bool(fmts),
            "layer": layer_of(info),
            "key": info.get("extractor_key") or info.get("ie_key") or "",
            "title": (info.get("title") or "")[:120],
            "formats": len(fmts),
            "error": None,
        })
    except Exception as exc:  # noqa: BLE001 - a baseline records failures too
        row.update({
            "ok": False,
            "layer": "error",
            "key": "",
            "title": "",
            "formats": 0,
            "error": server.clean_reason(str(exc))[:220] or type(exc).__name__,
        })
    row["seconds"] = round(time.time() - started, 2)
    return row


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "Plans",
                                                  "universal-baseline.json"))
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--only", default="", help="substring filter on the host")
    args = ap.parse_args(argv[1:])

    rows = corpus()
    if args.only:
        rows = [r for r in rows if args.only in r[0]]
    print(f"probing {len(rows)} urls with {args.workers} worker(s)")

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(probe, row): row for row in rows}
        for i, fut in enumerate(as_completed(futures), 1):
            row = fut.result()
            results.append(row)
            status = "ok " if row["ok"] else "FAIL"
            print(f"[{i}/{len(rows)}] {status} {row['host']:<28} "
                  f"{row['layer']:<22} {row['formats']:>2} fmt "
                  f"{row['seconds']:>5.1f}s"
                  + (f"  {row['error'][:60]}" if row["error"] else ""))

    results.sort(key=lambda r: (r["host"], r["url"]))
    summary = {}
    for row in results:
        key = row["layer"].split(":")[0] or "error"
        summary[key] = summary.get(key, 0) + 1
    payload = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "summary": summary,
        "ok": sum(1 for r in results if r["ok"]),
        "total": len(results),
        "rows": results,
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, ensure_ascii=False)
    print(f"\n{payload['ok']}/{payload['total']} resolved — {summary}")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
