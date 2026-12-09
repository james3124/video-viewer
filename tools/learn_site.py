"""Learn a declarative profile for one URL — offline report, human review gate.

    .venv/bin/python tools/learn_site.py <url> [--json] [--out FILE]
    .venv/bin/python tools/learn_site.py <url> --check

Why: the universal stage engine (`universal.py`) resolves a page by trying
patterns; a declarative profile (`sites_extra.SiteRule.pipeline`) runs only
the stages that actually won. This tool runs the discovery pass in trace mode,
prints which stage produced the playable formats, and emits a `SiteRule(...)`
stub. It NEVER edits sites_extra.py — a human commits the row.

`--check` replays a host's existing profile against the live page and reports
PASS/FAIL plus the rule's `verified` date (drift check).

Fixtures stay in backend_check.py: the emitted `fixture="..."` names the
section a maintainer should add, with signed URLs replaced by static hosts.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import server  # noqa: E402
import universal as uni  # noqa: E402
import fixture_replay  # noqa: E402

_SECRET_KEYS = ("token", "sig", "signature", "key", "auth", "expires", "expiry")
_MEDIA_SCRUB = re.compile(
    r"https?://[^\s\"'<>\\]+?\.(?:m3u8|mp4|webm|m4v|mov)(?:\?[^\s\"'<>\\]*)?",
    re.I)
_PLAYER_Q = re.compile(r"(player-x\.php\?q=)([A-Za-z0-9+/=]+)", re.I)
_ANY_URL = re.compile(r"https?://[^\s\"'<>\\]+", re.I)


def scrub(url: str) -> str:
    """Never print a signed URL or a session token in a generated report."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<unparseable>"
    pairs = []
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() in _SECRET_KEYS:
            pairs.append((key, "<redacted>"))
        else:
            pairs.append((key, value[:80]))
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path,
         urllib.parse.urlencode(pairs), ""))


def host_of(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def trace_stages(url: str, html: str, frame_html: str | None):
    """Run every probe on the page and on the player frame, report counts."""
    ctx = uni.Context(url, html, time.time() + uni._DEADLINE_S, None, url)
    for name, fn in uni.PROBE_REGISTRY:
        uni.run_probe(name, fn, ctx)
    rows = [[name, count] for name, count in
            (entry.split(":") for entry in ctx.trace)]
    rows = [[name, int(count)] for name, count in rows if count.isdigit()]
    if frame_html:
        nested = uni.Context(url, frame_html, time.time() + uni._DEADLINE_S,
                             None, url)
        for name, fn in uni.PROBE_REGISTRY:
            uni.run_probe(name, fn, nested)
        for name, count in nested.trace:
            probe, _, n = count.partition(":")
            rows.append([f"frame:{probe}", int(n or 0)])
    return rows


def learn(url: str) -> dict:
    page = server._fetch_html(url)
    if not page:
        raise RuntimeError("the page did not load from this host")
    final_url, html = page
    frame_urls: list[str] = []
    ctx = uni.Context(final_url, html, time.time() + uni._DEADLINE_S, None,
                      final_url)
    uni.run_probe("iframe", uni.probe_iframes, ctx)
    frame_urls = ctx.frames[:1]
    frame_html = None
    if frame_urls:
        got = server._fetch_html(frame_urls[0])
        if got:
            frame_html = got[1]

    notes: list[str] = []
    started = time.time()
    info = uni.universal_extract(final_url, server._fetch_html,
                                 server._universal_head, html=html,
                                 note=notes.append)
    elapsed = round(time.time() - started, 2)
    if not info or not info.get("formats"):
        raise RuntimeError("no stage produced a playable format")
    stage = str(info.get("extractor_key") or "").split(":", 1)[-1]
    router = uni._router_pairs(frame_html or "")
    formats = []
    for f in info["formats"]:
        formats.append({
            "url": scrub(f.get("url") or ""),
            "ext": f.get("ext"),
            "height": f.get("height"),
            "referer": scrub((f.get("http_headers") or {}).get("Referer") or ""),
        })
    return {
        "host": host_of(url),
        "url": url,
        "seconds": elapsed,
        "stage": stage,
        "stages": trace_stages(final_url, html, frame_html),
        "frame": scrub(frame_urls[0]) if frame_urls else None,
        "router": router,
        "formats": formats,
    }


def stub(report: dict) -> str:
    host = report["host"]
    stage = report["stage"]
    router = report["router"]
    today = time.strftime("%Y-%m-%d", time.gmtime())
    needs_frame = bool(report["frame"])
    pipeline: tuple[str, ...] = ("iframe", "router") if (needs_frame and router) \
        else ("payload", "html5") if stage in ("html5", "payload") else (stage,)
    expect = "hls" if any(f["ext"] == "m3u8" for f in report["formats"]) \
        else "mp4" if any(f["ext"] == "mp4" for f in report["formats"]) else ""
    lines = [
        f"# generated by tools/learn_site.py on {today} — human review required",
        f"# {report['url']}",
        f"# stage: {stage} · {len(report['formats'])} format(s) · "
        f"{report['seconds']}s",
    ]
    if report["frame"]:
        lines.append(f"# player frame: {report['frame']}")
    lines.append(f'_r("{host}", pipeline={pipeline!r},')
    if pipeline[-1] == "router" and router:
        lines.append("   router={")
        for key, template in sorted(router.items()):
            value = template.replace("${code}", "{code}")
            lines.append(f"       {key!r}: {value!r},")
        lines.append("   },")
    if expect:
        lines.append(f'   expect="{expect}",')
    lines.append(f'   referer="page", verified="{today}", fixture="{host}",')
    lines.append(f'   note="learned: {stage} → {expect or "media"}")')
    return "\n".join(lines) + "\n"


def scrub_html(text: str) -> str:
    """Replace media URLs with placeholders, including inside b64 payloads."""
    counter = [0]

    def placeholder(match) -> str:
        counter[0] += 1
        ext = match.group(0).split("?")[0].rsplit(".", 1)[-1].lower()
        return f"https://cdn.test/media/{counter[0]}.{ext}"

    text = _MEDIA_SCRUB.sub(placeholder, text or "")

    def payload(match) -> str:
        value = match.group(2)
        try:
            raw = base64.b64decode(
                value + "=" * (-len(value) % 4)).decode("utf-8", "replace")
            parts = urllib.parse.parse_qs(raw, keep_blank_values=True)
        except Exception:  # noqa: BLE001 - leave an unreadable payload alone
            return match.group(0)
        changed = False
        for key, values in list(parts.items()):
            clean = [_MEDIA_SCRUB.sub(placeholder, urllib.parse.unquote(v))
                     for v in values]
            if clean != values:
                parts[key] = clean
                changed = True
        if not changed:
            return match.group(0)
        encoded = urllib.parse.urlencode(parts, doseq=True)
        return match.group(1) + base64.b64encode(encoded.encode()).decode()

    text = _PLAYER_Q.sub(payload, text)

    # Third-party ad/tracker links in a live page often carry a visitor id.
    # Keep only the two URLs the stage engine needs (the encoded player and
    # the `<site>/<code>` player frame); everything else becomes a placeholder.
    urls = [0]

    def scrub_other(match) -> str:
        raw = match.group(0).rstrip(".,;)")
        if raw.startswith("https://cdn.test/"):
            return raw
        if "player-x.php" in raw or "player.sulasok.sh" in raw:
            parts = urllib.parse.urlsplit(raw)
            path = parts.path
            if "player.sulasok.sh" in raw and not path.startswith("/player/"):
                path = "/player" + path
            return urllib.parse.urlunsplit(
                ("https", "site.test", path, parts.query, ""))
        urls[0] += 1
        return f"https://cdn.test/url/{urls[0]}"

    return _ANY_URL.sub(scrub_other, text)


def save_fixture(url: str) -> int:
    """Write a scrubbed structural fixture and verify it replays offline."""
    page = server._fetch_html(url)
    if not page:
        print(f"FAIL {url}: page did not load")
        return 1
    final, html = page
    ctx = uni.Context(final, html, time.time() + uni._DEADLINE_S, None, final)
    uni.run_probe("iframe", uni.probe_iframes, ctx)
    frames: dict[str, str] = {}
    if ctx.frames:
        frame = ctx.frames[0]
        got = server._fetch_html(frame)
        if got:
            marker = urllib.parse.urlparse(frame).hostname or "player"
            frames[marker] = scrub_html(got[1])

    info = uni.universal_extract(final, server._fetch_html,
                                 server._universal_head, html=html,
                                 note=lambda msg: None)
    master = ""
    if info:
        for fmt in info.get("formats") or []:
            media = str(fmt.get("url") or "")
            if fmt.get("ext") == "m3u8" and media.endswith("master.m3u8"):
                text = server._fetch_text(media, {"User-Agent": server.DEFAULT_UA})
                if text:
                    master = _MEDIA_SCRUB.sub(
                        lambda m: "seg.ts" if m.group(0).startswith("http")
                        else m.group(0), text)
                break

    host = host_of(url)
    data = {
        "host": host,
        "url": url,
        "generated": time.strftime("%Y-%m-%d", time.gmtime()),
        "note": "structural fixture generated by learn_site.py — "
                "placeholder CDN, no cookies or live tokens",
        "page_html": scrub_html(html),
        "frames": frames,
        "master": master,
    }
    ok, detail, replayed = fixture_replay.replay(host, data)
    if not ok or not replayed:
        print(f"FAIL {host}: scrubbed fixture does not replay ({detail})")
        return 1
    fmts = replayed.get("formats") or []
    data["expected"] = {
        "stage_any": [str(replayed.get("extractor_key", "")).split(":", 1)[-1]],
        "kinds": sorted({f.get("ext") for f in fmts if f.get("ext")}),
        "formats": len(fmts),
        "heights": [f.get("height") for f in fmts if f.get("height")],
    }
    os.makedirs(fixture_replay.FIXTURE_DIR, exist_ok=True)
    path = os.path.join(fixture_replay.FIXTURE_DIR, host + ".json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    print(f"wrote {path} — {detail}")
    print("human review: commit only after checking no live token survived")
    return 0


def check(url: str) -> int:
    rule = server._extra.rule_for(url) if server._extra else None
    if rule is None or not rule.pipeline:
        print(f"NO PROFILE for {host_of(url)} — run without --check first")
        return 2
    started = time.time()
    try:
        info = server.extra_site_extract(url)
        fmts = server.browsable_formats(info or {})
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL {host_of(url)} — {server.clean_reason(str(exc))[:200]}")
        return 1
    if not fmts:
        print(f"FAIL {host_of(url)} — profile returned no playable formats")
        return 1
    print(f"PASS {host_of(url)} — {len(fmts)} format(s) in "
          f"{time.time() - started:.1f}s · verified={rule.verified or 'never'} · "
          f"stages={', '.join(rule.pipeline)}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("url", nargs="?", help="a single video page")
    ap.add_argument("--json", action="store_true", help="structured report")
    ap.add_argument("--out", help="write the rule stub to this file")
    ap.add_argument("--check", action="store_true",
                    help="replay an existing profile against the live page")
    ap.add_argument("--fixture", metavar="HOST",
                    help="replay a stored fixture offline (no network)")
    ap.add_argument("--save-fixture", action="store_true",
                    help="write a scrubbed structural fixture for URL")
    args = ap.parse_args(argv[1:])
    if args.fixture:
        ok, detail, _ = fixture_replay.replay(args.fixture)
        print(f"{'PASS' if ok else 'FAIL'} {args.fixture} — {detail}")
        return 0 if ok else 1
    if not args.url:
        ap.print_help()
        return 2
    if args.save_fixture:
        return save_fixture(args.url)
    if args.check:
        fixture = os.path.join(fixture_replay.FIXTURE_DIR, host_of(args.url) + ".json")
        if os.path.isfile(fixture):
            ok, detail, _ = fixture_replay.replay(host_of(args.url))
            print(f"{'PASS' if ok else 'FAIL'} {host_of(args.url)} fixture — {detail}")
            if not ok:
                return 1
        return check(args.url)
    try:
        report = learn(args.url)
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL {args.url}: {type(exc).__name__}: {exc}")
        return 1
    body = stub(report)
    if args.json:
        print(json.dumps(report, indent=1, ensure_ascii=False))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(body)
        print(f"wrote {args.out}")
    else:
        print(body)
        if not args.json:
            print("# --- stage trace ------------------------------------------")
            for name, count in report["stages"]:
                print(f"# {name:<24} {count} candidate(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
