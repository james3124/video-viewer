"""Universal fallback extractor — pattern families, never host names.

A fixed six-stage pipeline, run in order:

  A fetch    browser-TLS page fetch (server.py supplies the transport)
  B unwrap   entities, \\/ and \\u escapes, <noscript>, lazy frame attributes
  C discover  og / JSON-LD / HTML5 / player config / iframes / anchors
  D decode   urlencoded + base64 wrappers (nested), player payload relays,
             and a player's own constant site→CDN routing table
  E resolve  direct files, HLS masters expanded into renditions
  F verify   Range HEAD on the top candidates; a verified candidate beats an
             unverified one, and the page URL itself is never served as media

D is what used to need a bespoke adapter per host: a WordPress player with
`player-x.php?q=<base64>` and a client-side router like player.sulasok.sh now
resolve here. Anything that needs real JS (signatures, wasm, POST token flows)
still belongs in an explicit `_PLAYER_SITES` adapter — this module reads
constant tables, it does not execute scripts.

The output is the same info-dict shape the explicit adapters produce, so
`browsable_formats`, `resolve_target` and the proxy need no changes.

Scope: public streams only. Login, paywall, DRM and geo blocks are refused
with a clear reason; the user's own cookies remain the only session. The media
redirect guard in server.py is never relaxed here: only an explicit adapter
may name a CDN hop.

Trigger: after yt-dlp and the explicit adapters have failed (see
`server.py:_extract_sniffed`). Adding a site decoder stays a deliberate
`_PLAYER_SITES` entry — this file learns patterns, not hosts.

Env:
  VIEWER_UNIVERSAL        0 disables the whole layer (default on)
  VIEWER_UNIVERSAL_VERIFY 1 HEAD-checks the top candidates (default on)
  VIEWER_UNIVERSAL_TIMEOUT overall deadline in seconds (default 6)
  VIEWER_UNIVERSAL_MAX_FETCH max page fetches, including iframes (default 3)
"""

from __future__ import annotations

import base64
import html as _html
import json
import re
import time
import urllib.parse

VERSION_SNAPSHOT = 1

# --------------------------------------------------------------------------
# tunables (env, read once)
# --------------------------------------------------------------------------

import os  # noqa: E402


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


_UNIVERSAL_ENABLED = _env_int("VIEWER_UNIVERSAL", 1) != 0
_VERIFY = _env_int("VIEWER_UNIVERSAL_VERIFY", 1) != 0
_DEADLINE_S = max(1, _env_int("VIEWER_UNIVERSAL_TIMEOUT", 6))
_MAX_FETCHES = max(1, _env_int("VIEWER_UNIVERSAL_MAX_FETCH", 3))
_VERIFY_N = 3

# --------------------------------------------------------------------------
# evidence words that end the search with a reason instead of a stream
# --------------------------------------------------------------------------

_LOGIN_MARKERS = (
    "login to watch", "log in to watch", "sign in to watch",
    "must be logged in", "premium members", "subscribe to watch",
    "members only", "paywall", "buy this video",
)
_DRM_MARKERS = ("widevine", "fairplay", "playready", "drm license", "drm/")
# Tracker/ad slots: ranking demotes them, never serves them.
_AD_HOSTS = ("doubleclick", "googlesyndication", "juicyads", "ads.", ".ad.")

_PAGE_FETCH_MAX = 2 << 20     # matches server._fetch_html
_MANIFEST_FETCH_MAX = 256 << 10

_URL = re.compile(r"https?://[^\s\"'<>)\]]", re.I)
# Local/LAN/userinfo fragments are never usable media URLs.
_BAD_URL_TOKEN = re.compile(r"(localhost|127\.|192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.|[^\@/]*@)", re.I)

_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_META_CONTENT_RE = re.compile(r"content\s*=\s*['\"]([^'\"]+)['\"]", re.I)
_META_NAME_RE = re.compile(
    r"(?:property|name)\s*=\s*['\"]([^'\"]+)['\"]", re.I)
_LD_JSON_RE = re.compile(
    r"<script[^>]*type\s*=\s*['\"]application/ld\+json['\"][^>]*>(.*?)</script>",
    re.S | re.I)
_VIDEO_TAG_RE = re.compile(r"<video\b[^>]*>", re.I)
_SOURCE_TAG_RE = re.compile(r"<source\b[^>]*>", re.I)
_SRC_RE = re.compile(r"\bsrc\s*=\s*['\"]([^'\"]+)['\"]", re.I)
_SRC_DAT_RE = re.compile(
    r"\bdata-(?:src|media-src|video-src|hls|file|mp4|m3u8)\s*=\s*['\"]([^'\"]+)['\"]", re.I)
_TYPE_RE = re.compile(r"\btype\s*=\s*['\"]([^'\"]+)['\"]", re.I)
_IFRAME_RE = re.compile(r"<iframe\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", re.I)
_OG_VIDEO_NAMES = (
    "og:video", "og:video:secure_url", "og:video:url",
    "twitter:player:stream", "twitter:player:stream:content_type",
)
# Player-config arrays — kept narrow on purpose: pattern families, not
# per-site selectors. `sources:` is the JW Player/Vimeo shape, `file:` the
# Video.js/Plyr one, `src:` a strays-only fallback in video.js `<source>`
# strings embedded in JS.
_CONFIG_RE = re.compile(
    r"(?:sources?\s*:|file\s*:)\s*(\[.*?\])", re.S)
_SRC_ARRAY_RE = re.compile(
    r"src\s*:\s*['\"](https?://[^'\"]+\.(?:m3u8|mp4|webm|m4v)(?:\?[^'\"]*)?)['\"]", re.I)
_MEDIA_ANCHOR_RE = re.compile(
    r"""["'`](https?://[^"'`\s<>{}]{6,500}?\.(?:m3u8|mp4|webm|m4v|mov)(?:\?[^"'`\s<>{}]{0,300})?)["'`]""",
    re.I)
_HEIGHT_RE = re.compile(r"_(\d{3,4})p(?:[_.\-]|$|/)|[-_](\d{3,4})p(?:[_.\-]|$|/)|"
                        r"(\d{3,4})\s*[pP]\b|/(\d{3,4})p/", re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# -- stage B/C/D: wrappers, lazy frames, payloads, client-side routers ------ #
_NOSCRIPT_RE = re.compile(r"<noscript\b[^>]*>(.*?)</noscript>", re.S | re.I)
_ESCAPE_U_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_ESCAPE_X_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_TAG_RE = re.compile(r"<(iframe|embed|object|video|source)\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
# Attribute order is a priority order, not a set: a page that ships
# `src="about:blank"` plus a lazy attribute means the lazy one is the player.
_URL_ATTRS = ("src", "data-litespeed-src", "data-src", "data-lazy-src",
              "data-original", "data-url", "data-iframe", "data-video",
              "data-media-src", "data-video-src", "data-hls", "data-file")
_PLACEHOLDER_ATTRS = ("", "about:blank", "javascript:", "javascript:void(0)",
                      "#", "data:,")
_PAYLOAD_PARAM_RE = re.compile(r"[?&]([A-Za-z0-9_\-\[\]]+)=([^&#]*)")
_PAYLOAD_KEYS = ("q", "tag", "data", "file", "url", "src", "payload")
_B64_TEXT_RE = re.compile(r"^[A-Za-z0-9+/_\-=\s]{16,}$")
_HTTP_URL_RE = re.compile(r"""https?://[^\s"'<>\\]+""", re.I)
_BARE_MEDIA_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?\.(?:m3u8|mp4|webm|m4v|mov)(?:\?[^\s"'<>\\]*)?\)?""",
    re.I)
# `else if (first === 'sulasok') { … finalSrc = `https://cdn…/${code}/…` }`
_ROUTER_IF_RE = re.compile(
    r"""(?:first|site|name|type)\s*===\s*['"]([A-Za-z0-9_\-]+)['"]"""
    r""".{0,400}?(?:finalSrc|src|url|file)\s*=\s*[`'"]([^`'"]*\{[^`'"]*)[`'"]""",
    re.S)
# `{ "sulasok": "https://cdn…/{code}/master.m3u8", … }`
_ROUTER_MAP_RE = re.compile(
    r"""['"]([A-Za-z0-9_\-]+)['"]\s*:\s*['"`]"""
    r"""(https?://[^'"`]*\{(?:code|id)\}[^'"`]*)['"`]""")
_VARIANT_RE = re.compile(r"#EXT-X-STREAM-INF:([^\n]*)\r?\n([^\n#]+)", re.I)
_RES_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.I)



def _clean(text: str) -> str:
    return _WS_RE.sub(" ", _html.unescape(_TAG_STRIP_RE.sub("", text or ""))).strip()


def _height_of(url: str, label: str = "") -> int | None:
    for candidate in (label, url):
        m = _HEIGHT_RE.search(candidate or "")
        if m:
            digits = next((g for g in m.groups() if g), None)
            if digits:
                value = int(digits)
                if 120 <= value <= 4320:
                    return value
    return None


def _ext_of(url: str) -> str:
    path = urllib.parse.urlparse(url).path.rsplit(".", 1)[-1].lower() if "." in urllib.parse.urlparse(url).path else ""
    return path or "mp4"


def _is_ad_host(host: str) -> bool:
    host = (host or "").lower()
    return any(token in host for token in _AD_HOSTS)


def usable_media_url(raw: str, page: str) -> str | None:
    """One candidate in, a vetted absolute URL or None."""
    if not raw or not page:
        return None
    raw = _html.unescape(str(raw).replace("\\/", "/")).strip()
    if not raw:
        return None
    try:
        joined = urllib.parse.urljoin(page, raw)
    except Exception:  # noqa: BLE001
        return None
    parsed = urllib.parse.urlparse(joined)
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in ("http", "https"):
        return None
    if parsed.scheme == "http" and parsed.netloc != host and "@" in parsed.netloc:
        return None
    if host in ("localhost",) or host.startswith(("127.", "0.", "10.", "192.168.",
                                                  "172.16.", "172.17.", "172.18.",
                                                  "172.19.", "172.20.", "172.21.",
                                                  "172.22.", "172.23.", "172.24.",
                                                  "172.25.", "172.26.", "172.27.",
                                                  "172.28.", "172.29.", "172.30.",
                                                  "172.31.", "[::1]", "::1")):
        return None
    if "@" in (parsed.netloc or "") and parsed.username:
        return None
    if _BAD_URL_TOKEN.search(host) or _BAD_URL_TOKEN.search(urllib.parse.unquote(parsed.path)):
        return None
    if _is_ad_host(host):
        return None
    return joined


class Candidate:
    __slots__ = ("url", "kind", "ext", "height", "label", "probe",
                 "page", "confidence", "ad")

    def __init__(self, url, kind, ext, height, label, probe, page, confidence,
                 ad=False):
        self.url = url
        self.kind = kind
        self.ext = ext
        self.height = height
        self.label = label
        self.probe = probe
        self.page = page
        self.confidence = confidence
        self.ad = ad

    def __repr__(self):  # pragma: no cover - debug aid
        return f"<Candidate {self.probe} {self.kind} {self.height}p {self.url[:70]}>"


def _same_host(a: str, b: str) -> bool:
    try:
        return (urllib.parse.urlparse(a).hostname or "").lower() == \
               (urllib.parse.urlparse(b).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------
# probes
# --------------------------------------------------------------------------

def _meta_urls(html: str):
    replay = html or ""
    for tag in _META_RE.finditer(replay):
        attrs = tag.group(0)
        name = _META_NAME_RE.search(attrs)
        if not name:
            continue
        key = name.group(1).strip().lower()
        if key not in _OG_VIDEO_NAMES:
            continue
        content = _META_CONTENT_RE.search(attrs)
        if content:
            yield content.group(1), key


def _ld_json_urls(html: str):
    for block in _LD_JSON_RE.findall(html or ""):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        yield from _walk_json_media(data)


_LD_MEDIA_EXT_RE = re.compile(r"\.(?:mp4|m4v|webm|mov|m3u8|mpd|ts)(?:\?|#|$)", re.I)


def _walk_json_media(obj, depth: int = 0):
    if depth > 6:
        return
    if isinstance(obj, dict):
        # contentURL/file/src name the media itself; a bare `url` in JSON-LD is
        # usually the page (or its author), so only trust it with an extension.
        for key in ("contentURL", "contentUrl", "src", "file"):
            value = obj.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                yield value, key
        page_like = obj.get("url")
        if (isinstance(page_like, str)
                and page_like.startswith(("http://", "https://"))
                and _LD_MEDIA_EXT_RE.search(page_like)):
            yield page_like, "url"
        for value in obj.values():
            yield from _walk_json_media(value, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_json_media(item, depth + 1)


def _media_tag_urls(html: str):
    for tag in _VIDEO_TAG_RE.finditer(html or ""):
        text = tag.group(0)
        for regex in (_SRC_RE, _SRC_DAT_RE):
            found = regex.search(text)
            if found:
                yield found.group(1), "video-src"
        break
    for tag in _SOURCE_TAG_RE.finditer(html or ""):
        text = tag.group(0)
        found = _SRC_RE.search(text) or _SRC_DAT_RE.search(text)
        if found:
            yield found.group(1), "source-src"


def _config_urls(html: str):
    for match in _CONFIG_RE.finditer(html or ""):
        snippet = match.group(1)
        # Normalise JPEG-style escaped slashes and HTML entities, then read
        # the array of {file, label, type} objects.
        snippet = snippet.replace("\\/", "/")
        try:
            data = json.loads(snippet)
        except ValueError:
            for token in _SRC_ARRAY_RE.finditer(match.group(0)):
                yield token.group(1), "src"
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict):
                for key in ("file", "src", "url"):
                    if isinstance(item.get(key), str):
                        yield item[key], str(item.get("label") or "")
                        break
            elif isinstance(item, str):
                yield item, ""


# --------------------------------------------------------------------------
# stage B — unwrap, stage C/D helpers — tags, payloads, routers
# --------------------------------------------------------------------------

def unwrap(text: str) -> str:
    """Undo the wrappers a CMS/theme puts around player markup."""
    text = _html.unescape(text or "")
    text = text.replace("\\/", "/")
    text = _ESCAPE_U_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _ESCAPE_X_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    # Some themes hide the frame in <noscript>; that markup is the real page.
    text = _NOSCRIPT_RE.sub(lambda m: m.group(1), text)
    return text


def _attrs(tag: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for match in _ATTR_RE.finditer(tag or ""):
        key = match.group(1).lower()
        if key in found:
            continue
        value = match.group(2) if match.group(2) is not None else match.group(3)
        found[key] = _html.unescape(value or "")
    return found


def _pick_url(attrs: dict[str, str]) -> str | None:
    """The player URL of a tag, lazy attributes included (priority order)."""
    for key in _URL_ATTRS:
        value = (attrs.get(key) or "").strip()
        if not value or value.lower() in _PLACEHOLDER_ATTRS:
            continue
        if value.startswith("//"):
            value = "https:" + value
        if value.startswith(("http://", "https://", "/")) or "." in value:
            return value
    return None


def _tag_urls(html: str, names: tuple[str, ...] = ("iframe", "embed", "object",
                                                   "video", "source")):
    for match in _TAG_RE.finditer(html or ""):
        if match.group(1).lower() not in names:
            continue
        url = _pick_url(_attrs(match.group(0)))
        if url:
            yield match.group(1).lower(), url


def _looks_media(url: str) -> bool:
    return bool(re.search(r"\.(?:m3u8|mp4|webm|m4v|mov)(?:[?#]|$)", url or "",
                          re.I))


def _printable(text: str) -> bool:
    if not text:
        return False
    ok = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
    return ok >= len(text) * 0.85


def _b64_text(raw: str) -> str | None:
    """Decode a base64 payload when the result looks like markup or a query."""
    compact = re.sub(r"\s+", "", raw or "")
    if len(compact) < 16 or not _B64_TEXT_RE.match(compact):
        return None
    compact = compact.replace("-", "+").replace("_", "/").rstrip("=")
    try:
        data = base64.b64decode(compact + "=" * (-len(compact) % 4))
        text = data.decode("utf-8")
    except Exception:  # noqa: BLE001 - not base64 after all
        return None
    if len(text) < 6 or not _printable(text):
        return None
    # Random binary sometimes decodes to printable noise; require a
    # wrapper-shaped marker before trusting it.
    if not re.search(r"[=<&/]|https?://|\.(?:mp4|m3u8)", text):
        return None
    return text


def decode_payload(raw: str, depth: int = 0, seen: set[str] | None = None):
    """Yield (text, method) for wrappers that hide a player URL.

    Covers the shapes the bespoke adapters had to decode by hand:
    urlencoded markup, base64 payloads, and the two nested (base64 → query →
    urlencoded html). Depth is capped so a hostile page cannot loop us.
    """
    if not raw or depth > 3:
        return
    seen = seen if seen is not None else set()
    variants: list[tuple[str, str]] = []
    if "%" in raw:
        once = urllib.parse.unquote(raw)
        if once != raw:
            variants.append((urllib.parse.unquote(once) if "%" in once else once,
                             "url"))
    decoded = _b64_text(raw)
    if decoded and decoded != raw:
        variants.append((decoded, "b64"))
    if "\\/" in raw or "\\u" in raw or "&#" in raw:
        unescaped = unwrap(raw)
        if unescaped != raw:
            variants.append((unescaped, "unescape"))
    for text, method in variants:
        if not text or text in seen:
            continue
        seen.add(text)
        yield text, method
        yield from decode_payload(text, depth + 1, seen)


def _media_in_text(text: str):
    """Media URLs inside a decoded payload (tag markup, bare URLs, anchors)."""
    found: list[str] = []
    for _name, url in _tag_urls(text):
        if _looks_media(url):
            found.append(url)
    for match in _BARE_MEDIA_RE.finditer(text or ""):
        found.append(match.group(0).rstrip(").,;"))
    for match in _MEDIA_ANCHOR_RE.finditer(text or ""):
        found.append(match.group(1))
    return found


def _looks_playery(url: str) -> bool:
    low = (url or "").lower()
    return any(hint in low for hint in
               ("player", "embed", "/e/", "clean-tube", "video", "stream",
                "watch")) or any(f"?{key}=" in low or f"&{key}=" in low
                                 for key in _PAYLOAD_KEYS)


def probe_payloads(ctx):
    """Decode player URLs whose query carries an encoded payload."""
    urls: list[str] = []
    for _name, raw in _tag_urls(ctx.html):
        joined = urllib.parse.urljoin(ctx.url, raw)
        if joined not in urls:
            urls.append(joined)
    for match in _HTTP_URL_RE.finditer(ctx.html or ""):
        url = _html.unescape(match.group(0)).replace("\\/", "/").rstrip(").,;")
        if url != ctx.url and url not in urls and any(
                f"?{key}=" in url or f"&{key}=" in url for key in _PAYLOAD_KEYS):
            urls.append(url)
    for player_url in urls[:40]:
        if not _looks_playery(player_url):
            continue
        for key, value in _PAYLOAD_PARAM_RE.findall(player_url):
            if key.lower() not in _PAYLOAD_KEYS or not value:
                continue
            for text, _method in decode_payload(urllib.parse.unquote(value)):
                for raw in _media_in_text(text):
                    url = urllib.parse.urljoin(player_url, raw)
                    if not _looks_media(url):
                        continue
                    is_hls = ".m3u8" in url.lower()
                    ctx.offer(url, "hls" if is_hls else "direct",
                              "m3u8" if is_hls else _ext_of(url),
                              _height_of(url), "", "payload", 84)


def _router_pairs(html: str) -> dict[str, str]:
    """`name → template` pairs from a player's own routing code.

    Two constant shapes are read: `if (first === 'x') { … = `https://…` }`
    and an object literal `{ "x": "https://…" }`. Anything computed at runtime
    is out of scope — that stays a bespoke adapter.
    """
    pairs: dict[str, str] = {}
    for match in _ROUTER_IF_RE.finditer(html or ""):
        pairs.setdefault(match.group(1), match.group(2))
    for match in _ROUTER_MAP_RE.finditer(html or ""):
        pairs.setdefault(match.group(1), match.group(2))
    return pairs


def _router_fill(template: str, first: str, code: str) -> str | None:
    values = {"first": first, "site": first, "code": code, "id": code,
              "serverStr": "2", "dramaCode": code, "epCode": ""}
    for key, value in values.items():
        template = template.replace("${" + key + "}", value)
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    if "${" in template or re.search(r"\{[A-Za-z][A-Za-z0-9_]*\}", template):
        return None
    return template


def probe_router(ctx):
    """`/<site>/<code>` player frame → its own site→CDN template table."""
    segments = [s for s in urllib.parse.urlparse(ctx.url).path.split("/") if s]
    if len(segments) < 2:
        return
    pairs = dict(ctx.router) if ctx.router else _router_pairs(ctx.html)
    # An explicit profile trusts its one-row table; a discovered one needs a
    # real table (≥2 entries) before we treat it as a router.
    if not pairs or (not ctx.router and len(pairs) < 2):
        return
    first, code = segments[-2], segments[-1]
    template = pairs.get(first) or pairs.get(first.lower())
    if not template:
        return
    variants = [(code, 80)]
    decoded = _b64_text(code)
    if decoded and decoded != code:
        variants.append((decoded, 60))
    for candidate_code, confidence in variants:
        url = _router_fill(template, first, candidate_code)
        if not url:
            continue
        is_hls = ".m3u8" in url.lower()
        ctx.offer(url, "hls" if is_hls else "direct",
                  "m3u8" if is_hls else _ext_of(url),
                  None, first, "router", confidence)


# --------------------------------------------------------------------------
# ctx / probe runner
# --------------------------------------------------------------------------

class Context:
    def __init__(self, url, html, deadline, fetch, referer_hint="", router=None):
        self.url = url
        # `fetch_html` caps pages at 2 MB, but callers may hand us a body
        # directly (tests, WSGI). Bound it here too: regex probes must never
        # be handed an unbounded document.
        self.html = (html or "")[:_PAGE_FETCH_MAX]
        self.origin = "/".join(url.split("/")[:3]) if url else ""
        self.deadline = deadline
        self.fetch = fetch
        self.referer = referer_hint or self.origin + "/"
        # A profile can pin the player's site→CDN table instead of us parsing
        # it out of JavaScript on every request.
        self.router = dict(router or {})
        self.candidates: list[Candidate] = []
        self.trace: list[str] = []
        self.frames: list[str] = []

    def offer(self, raw, kind, ext, height, label, probe, confidence,
              page=None):
        url = usable_media_url(raw, page or self.url)
        if not url:
            return False
        if ext not in ("m3u8", "mp4", "webm", "m4v", "mov", "mpd"):
            ext = "m3u8" if url.split("?")[0].lower().endswith(".m3u8") else _ext_of(url)
        if ext not in ("m3u8", "mp4", "webm", "m4v", "mov", "mpd"):
            return False
        self.candidates.append(Candidate(
            url, kind, ext, height, label, probe, page or self.url,
            confidence))
        return True

    def time_left(self) -> float:
        return max(0.0, self.deadline - time.time())


def run_probe(name, fn, ctx: Context) -> None:
    if ctx.time_left() <= 0:
        return
    before = len(ctx.candidates)
    try:
        fn(ctx)
        added = len(ctx.candidates) - before
        if added:
            ctx.trace.append(f"{name}:{added}")
    except Exception as exc:  # noqa: BLE001 - one probe must not kill the rest
        ctx.trace.append(f"{name}:error {type(exc).__name__}")


def probe_meta(ctx):
    for raw, key in _meta_urls(ctx.html):
        if not _looks_media(raw):
            # `og:video` is routinely the watch page itself (sulasok does
            # exactly that); serving it as a file produces an empty player.
            continue
        ctx.offer(raw, "hls" if ".m3u8" in raw.lower() else "direct",
                  "m3u8" if ".m3u8" in raw.lower() else _ext_of(raw),
                  _height_of(raw), "", "og", 90)


def probe_jsonld(ctx):
    for raw, key in _ld_json_urls(ctx.html):
        if not _looks_media(raw):
            continue
        ctx.offer(raw, "hls" if ".m3u8" in raw.lower() else "direct",
                  "m3u8" if ".m3u8" in raw.lower() else _ext_of(raw),
                  _height_of(raw), "", "jsonld", 82)


def probe_media_tags(ctx):
    for raw, label in _media_tag_urls(ctx.html):
        ctx.offer(raw, "hls" if ".m3u8" in raw.lower() else "direct",
                  "m3u8" if ".m3u8" in raw.lower() else _ext_of(raw),
                  _height_of(raw), "", "html5", 88)


def probe_player_config(ctx):
    for raw, label in _config_urls(ctx.html):
        lowered = raw.lower()
        is_hls = ".m3u8" in lowered
        ctx.offer(raw, "hls" if is_hls else "direct",
                  "m3u8" if is_hls else _ext_of(raw),
                  _height_of(raw, label), label, "player-config", 86)


def probe_iframes(ctx):
    for _name, src in _tag_urls(ctx.html, ("iframe", "embed", "object")):
        src = _html.unescape(src).replace("\\/", "/")
        if _is_ad_host(urllib.parse.urlparse(
                urllib.parse.urljoin(ctx.url, src)).hostname or ""):
            continue
        if any(hint in src.lower() for hint in ("player", "embed", "/e/",
                                                "watch", "stream", "jwplayer",
                                                "kt_player", "clean-tube",
                                                "media", "html5")):
            joined = urllib.parse.urljoin(ctx.url, src)
            if usable_media_url(joined, ctx.url) and \
                    joined not in ctx.frames:
                ctx.frames.append(joined)


def probe_media_anchors(ctx):
    for match in _MEDIA_ANCHOR_RE.finditer(ctx.html):
        ctx.offer(match.group(1), "direct", _ext_of(match.group(1)),
                  _height_of(match.group(1)), "", "anchor", 62)


PROBE_REGISTRY = (
    ("og", probe_meta),
    ("jsonld", probe_jsonld),
    ("html5", probe_media_tags),
    ("player-config", probe_player_config),
    ("payload", probe_payloads),
    ("iframe", probe_iframes),
    ("router", probe_router),
    ("anchor", probe_media_anchors),
)

STAGES = {name: fn for name, fn in PROBE_REGISTRY}
_STAGE_ALIASES = {"lazy-frame": "iframe", "frame": "iframe",
                  "player": "player-config", "meta": "og"}


def stages_to_probes(names) -> list[tuple[str, object]]:
    """A profile's `pipeline` → the probe functions it names, in order."""
    out: list[tuple[str, object]] = []
    for name in names or ():
        name = _STAGE_ALIASES.get(name, name)
        if name in STAGES and name not in {n for n, _ in out}:
            out.append((name, STAGES[name]))
    return out


def _ranked(candidates: list[Candidate], page: str):
    best: dict[str, Candidate] = {}
    for c in candidates:
        key = (c.url, c.kind)
        if key not in best or c.confidence > best[key].confidence:
            best[key] = c
    ordered = sorted(best.values(), key=lambda c: (
        c.ad,
        not _same_host(c.page, page),
        c.kind == "hls",
        -(c.height or 0),
        -c.confidence,
    ))
    return ordered


# --------------------------------------------------------------------------
# verification / manifests
# --------------------------------------------------------------------------

def _verify(candidate, http_head, deadline: float):
    """HEAD then a 0-byte range. Returns (size, content_type) or None."""
    headers = {"Range": "bytes=0-0"}
    try:
        status, hdrs = http_head(candidate.url, headers, candidate.page,
                                 timeout=max(1, deadline - time.time()))
    except Exception:  # noqa: BLE001
        return None
    if status not in (200, 206):
        return None
    ctype = (hdrs.get("Content-Type") or "").split(";")[0].lower()
    if ctype in ("text/html", "application/xhtml+xml", "application/json"):
        return None
    header_value = hdrs.get("Content-Range") or ""
    size = None
    m = re.search(r"/(\d+)\s*$", header_value)
    if m:
        size = int(m.group(1))
    elif hdrs.get("Content-Length", "").isdigit():
        size = int(hdrs["Content-Length"])
    return size, ctype


# --------------------------------------------------------------------------
# materialise
# --------------------------------------------------------------------------

def _format_entry(candidate, height, probe_name, index, variant=None):
    height = height if height is not None else candidate.height
    fid = (f"uni-{height}p-{index}" if height
           else f"uni-{candidate.ext}-{index}")
    entry = {
        "format_id": fid,
        "url": candidate.url,
        "ext": candidate.ext,
        "protocol": "m3u8_native" if candidate.kind == "hls" else "https",
        "height": height,
        "width": None,
        "fps": None,
        "vcodec": None,
        "acodec": None,
        "_sniffed": True,
        "_universal": {"probe": probe_name},
        "http_headers": {"Referer": candidate.page},
    }
    if variant:
        entry["_universal"]["variant"] = variant
    return entry


def _hls_variants(manifest_url, text):
    """Renditions in an HLS master, highest first."""
    out = []
    for attrs, target in _VARIANT_RE.findall(text or ""):
        target = target.strip()
        if not target or target.startswith("#"):
            continue
        url = urllib.parse.urljoin(manifest_url, target)
        height = None
        match = _RES_RE.search(attrs)
        if match:
            height = int(match.group(2))
        if not height:
            height = _height_of(url)
        out.append((url, height))
    out.sort(key=lambda item: -(item[1] or 0))
    return out[:8]


def _info_from_candidates(page, title, candidates, probe_name, fetch=None,
                          deadline=None):
    formats = []
    seen = set()
    expanded = False
    page_key = (page or "").rstrip("/")
    for c in candidates:
        if (c.url or "").rstrip("/") == page_key:
            continue                       # a page is not a video file
        key = (c.url, c.kind)
        if key in seen:
            continue
        seen.add(key)
        # One master expansion: enough to expose 720/480/360, cheap when the
        # CDN refuses (the master below is still a playable format).
        if (c.kind == "hls" and not expanded and fetch is not None
                and c.url.lower().split("?")[0].endswith(".m3u8")
                and (deadline is None or time.time() < deadline)):
            expanded = True
            variants = []
            try:
                got = fetch(c.url)
                if got:
                    _final, text = got
                    if text.lstrip().startswith("#EXTM3U"):
                        variants = _hls_variants(c.url, text)
            except Exception:  # noqa: BLE001 - keep the master itself
                variants = []
            for url, height in variants:
                if url in seen:
                    continue
                seen.add(url)
                clone = Candidate(url, "hls", "m3u8", height or c.height,
                                  c.label, c.probe, c.page, c.confidence)
                formats.append(_format_entry(clone, height, probe_name,
                                             len(formats), variant=height))
        formats.append(_format_entry(c, c.height, probe_name, len(formats)))
    return {
        "title": title,
        "extractor_key": f"universal:{probe_name}",
        "formats": formats,
        "webpage_url": page,
    }


def _title(html: str, fallback: str | None = None):
    h1 = _H1_RE.search(html or "")
    title = _TITLE_RE.search(html or "")
    return (_clean(h1.group(1))[:160]
            if h1 else (_clean(title.group(1))[:160] if title else fallback)) or None


def refusal_reason(html: str):
    low = (html or "").lower()
    if any(marker in low for marker in _LOGIN_MARKERS):
        return ("this page wants a login before it shows a stream — "
                "public media only, add cookies (VIEWER_COOKIES_B64)")
    if any(marker in low for marker in _DRM_MARKERS):
        return "this stream is DRM-protected — the viewer cannot play it"
    return None


def universal_extract(url, fetch_html, http_head, html=None, ua="",
                      note=None, stages=None, router=None, referer=None):
    """Run every probe (or a profile's `stages`), verify, return info or None.

    `fetch_html(url) -> (final_url, html) | None` and
    `http_head(url, headers, page, timeout) -> (status, headers)` come from
    server.py so this module stays free of HTTP plumbing. A profile narrows
    the stage set and may pin `router` and `referer` instead of discovering
    them from the page.
    """
    if not _UNIVERSAL_ENABLED:
        return None
    deadline = time.time() + _DEADLINE_S
    fetched = 0
    refetch = html
    probe_set = stages_to_probes(stages) if stages else PROBE_REGISTRY
    forced_referer = referer if referer and referer not in ("page", "self") else None

    initial_reason = refusal_reason(refetch or "")
    if initial_reason:
        raise RuntimeError(initial_reason)

    if refetch is None:
        page = fetch_html(url)
        if not page:
            return None
        fetched += 1
        final_url, refetch = page
    else:
        final_url = url

    ctx = Context(final_url, refetch, deadline, None, final_url, router=router)
    for name, fn in probe_set:
        run_probe(name, fn, ctx)

    # Follow one player frame. Its own markup is where routing tables and
    # wrapped payloads live, so the full probe set runs on it too.
    if ctx.frames and fetched < _MAX_FETCHES and ctx.time_left() > 0:
        frame = ctx.frames[0]
        try:
            frame_page = fetch_html(frame)
        except Exception:  # noqa: BLE001
            frame_page = None
        if frame_page:
            fetched += 1
            frame_final, frame_html = frame_page
            if not refusal_reason(frame_html):
                nested = Context(frame_final, frame_html, deadline, None,
                                 frame_final, router=router)
                nested.trace = []
                for name, fn in probe_set:
                    run_probe(name, fn, nested)
                for cand in nested.candidates:
                    cand.page = forced_referer or frame_final
                    ctx.candidates.append(cand)

    if not ctx.candidates:
        return None
    if forced_referer:
        for cand in ctx.candidates:
            cand.page = forced_referer

    ranked = _ranked(ctx.candidates, final_url)

    if _VERIFY:
        checked, remaining = [], []
        for cand in ranked[:_VERIFY_N]:
            verdict = _verify(cand, http_head, deadline)
            if verdict is None:
                remaining.append(cand)
            else:
                checked.append(cand)
        for cand in ranked[_VERIFY_N:]:
            remaining.append(cand)
        # When something actually verified, serve only that. Falling back to
        # unverified candidates is for CDNs that refuse HEAD but allow GET —
        # not for a page URL that answered text/html.
        ranked = checked or remaining

    title = _title(refetch, final_url)
    probe_name = ranked[0].probe if ranked else "none"
    if note:
        note(f"[universal] resolved via {probe_name}: "
             f"{len(ranked)} candidate(s) ({ctx.trace and ' | '.join(ctx.trace) or 'no trace'})")
    return _info_from_candidates(final_url, title, ranked, probe_name,
                                 fetch=fetch_html, deadline=deadline)
