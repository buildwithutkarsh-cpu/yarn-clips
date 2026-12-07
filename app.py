"""
Yarn clip downloader API.

Endpoints
  GET  /health
  GET  /search?q=<text>&page=<n>        -> list clips matching a quote
  GET  /clip/<id_or_url>                -> clip metadata (title, video url, thumbnail)
  GET  /clip/<id_or_url>/download       -> stream the .mp4 back to the caller
  POST /download   {"clip": "<id|url>", "filename": "optional"}   -> save on server
  POST /batch      {"clips": ["<id|url>", ...]}                   -> save many on server

Config (environment variables)
  API_KEY        If set, every request except /health needs header X-API-Key.
  DOWNLOAD_DIR   Where server-side downloads go (default: ./downloads).
  YARN_BASE      Site base URL (default: https://getyarn.io).
  MAX_BATCH      Max clips per /batch call (default: 20).
  REQUEST_DELAY  Seconds to wait between upstream requests (default: 1.0).
"""
import hmac
import html
import os
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import requests
from flask import Flask, Response, jsonify, request, stream_with_context
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
YARN_BASE = os.environ.get("YARN_BASE", "https://getyarn.io").rstrip("/")
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "downloads")).resolve()
API_KEY = os.environ.get("API_KEY", "")
MAX_BATCH = int(os.environ.get("MAX_BATCH", "20"))
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "1.0"))

# Only ever talk to these hosts (prevents the API being used as an open proxy / SSRF).
ALLOWED_HOSTS = {"getyarn.io", "www.getyarn.io", "yarn.co", "www.yarn.co", "y.yarn.co"}
if urlparse(YARN_BASE).hostname:
    ALLOWED_HOSTS.add(urlparse(YARN_BASE).hostname)  # allows pointing at a test server

UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
CLIP_PATH_RE = re.compile(rf"/yarn-clip/({UUID_RE})")
MP4_RE = re.compile(rf"https?://[a-z0-9.\-]*yarn\.co/({UUID_RE})\.mp4", re.I)
BARE_ID_RE = re.compile(rf"^{UUID_RE}$")

app = Flask(__name__)
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------------
# HTTP session with retries and a polite delay
# --------------------------------------------------------------------------
_session = requests.Session()
_session.headers.update({
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
})
_retry = Retry(total=3, backoff_factor=1.0,
               status_forcelist=(429, 500, 502, 503, 504),
               allowed_methods=("GET", "HEAD"))
_session.mount("https://", HTTPAdapter(max_retries=_retry))
_session.mount("http://", HTTPAdapter(max_retries=_retry))
_last_request = 0.0


class YarnError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.message, self.status = message, status


def _check_host(url):
    host = urlparse(url).hostname or ""
    if host not in ALLOWED_HOSTS:
        raise YarnError(f"Host not allowed: {host}", 400)


def _get(url, stream=False, timeout=30):
    """GET with host allow-list (also checked after redirects) and rate limiting."""
    global _last_request
    _check_host(url)
    wait = REQUEST_DELAY - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    try:
        resp = _session.get(url, stream=stream, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        raise YarnError(f"Upstream request failed: {exc}") from exc
    finally:
        _last_request = time.time()
    try:
        _check_host(resp.url)
    except YarnError:
        resp.close()
        raise
    if resp.status_code == 404:
        resp.close()
        raise YarnError("Not found on Yarn", 404)
    if resp.status_code >= 400:
        resp.close()
        raise YarnError(f"Yarn returned HTTP {resp.status_code}")
    return resp


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------
def parse_clip_id(value):
    """Accept a bare UUID, a /yarn-clip/<id> page URL, or a y.yarn.co/<id>.mp4 URL."""
    value = (value or "").strip()
    if BARE_ID_RE.match(value):
        return value.lower()
    m = CLIP_PATH_RE.search(value) or MP4_RE.search(value)
    if m:
        return m.group(1).lower()
    raise YarnError("Could not find a clip id in input", 400)


class _MetaParser(HTMLParser):
    """Collects <meta> tags, <title>, and <source>/<video> src attributes."""

    def __init__(self):
        super().__init__()
        self.meta, self.sources, self.title = {}, [], ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = a.get("property") or a.get("name")
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag in ("source", "video") and a.get("src"):
            self.sources.append(a["src"])
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def parse_clip_page(clip_id, page_html):
    p = _MetaParser()
    p.feed(page_html)

    video = None
    # Try strategies in order: og tags, <source>/<video>, any mp4 URL in the page, then the known pattern.
    for key in ("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream"):
        if p.meta.get(key, "").split("?")[0].endswith(".mp4"):
            video = p.meta[key]
            break
    if not video:
        video = next((s for s in p.sources if ".mp4" in s), None)
    if not video:
        m = MP4_RE.search(page_html)
        video = m.group(0) if m else None
    if not video:
        video = f"https://y.yarn.co/{clip_id}.mp4"
    if video.startswith("//"):
        video = "https:" + video

    title = html.unescape(p.meta.get("og:title") or p.title or "").strip()
    return {
        "id": clip_id,
        "title": title,
        "description": html.unescape(p.meta.get("og:description", "")).strip(),
        "page_url": f"{YARN_BASE}/yarn-clip/{clip_id}",
        "video_url": video,
        "thumbnail_url": p.meta.get("og:image") or f"https://y.yarn.co/{clip_id}_screenshot.jpg",
    }


def fetch_clip(clip_id):
    resp = _get(f"{YARN_BASE}/yarn-clip/{clip_id}")
    return parse_clip_page(clip_id, resp.text)


def parse_search_results(page_html):
    seen, results = set(), []
    for m in CLIP_PATH_RE.finditer(page_html):
        cid = m.group(1).lower()
        if cid in seen:
            continue
        seen.add(cid)
        # Use nearby text (alt/title attribute) as a caption if one is present.
        window = page_html[max(0, m.start() - 300): m.end() + 600]
        cap = re.search(r'(?:title|alt)="([^"]{3,200})"', window)
        results.append({
            "id": cid,
            "caption": html.unescape(cap.group(1)).strip() if cap else "",
            "page_url": f"{YARN_BASE}/yarn-clip/{cid}",
            "video_url": f"https://y.yarn.co/{cid}.mp4",
            "thumbnail_url": f"https://y.yarn.co/{cid}_screenshot.jpg",
        })
    return results


# --------------------------------------------------------------------------
# Downloading
# --------------------------------------------------------------------------
def _safe_name(text):
    text = re.sub(r"[^\w\- ]+", "", text or "").strip().replace(" ", "_")
    return text[:80]


def download_to_disk(clip_id, filename=None):
    info = fetch_clip(clip_id)
    name = _safe_name(filename) if filename else _safe_name(info["title"])
    name = f"{name}_{clip_id[:8]}" if name else clip_id
    dest = DOWNLOAD_DIR / f"{name}.mp4"
    tmp = dest.with_suffix(".part")

    resp = _get(info["video_url"], stream=True, timeout=60)
    ctype = resp.headers.get("Content-Type", "")
    if "video" not in ctype and "octet-stream" not in ctype:
        resp.close()
        raise YarnError(f"Unexpected content type from video URL: {ctype}")
    size = 0
    with open(tmp, "wb") as fh:
        for chunk in resp.iter_content(chunk_size=1 << 16):
            fh.write(chunk)
            size += len(chunk)
    tmp.replace(dest)
    return {**info, "file": str(dest), "filename": dest.name, "bytes": size}


# --------------------------------------------------------------------------
# Auth + errors
# --------------------------------------------------------------------------
@app.before_request
def require_key():
    if not API_KEY or request.path == "/health":
        return None
    supplied = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(supplied, API_KEY):
        return jsonify(error="Invalid or missing API key"), 401
    return None


@app.errorhandler(YarnError)
def handle_yarn_error(err):
    return jsonify(error=err.message), err.status


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.get("/health")
def health():
    return jsonify(status="ok")


@app.get("/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        raise YarnError("Missing query parameter q", 400)
    page = max(int(request.args.get("page", 0) or 0), 0)
    url = f"{YARN_BASE}/yarn-find?text={quote_plus(q)}"
    if page:
        url += f"&p={page}"
    results = parse_search_results(_get(url).text)
    return jsonify(query=q, page=page, count=len(results), results=results)


@app.get("/clip/<path:clip>")
def clip_info(clip):
    if clip.endswith("/download"):
        return clip_download(clip[: -len("/download")])
    return jsonify(fetch_clip(parse_clip_id(clip)))


def clip_download(clip):
    info = fetch_clip(parse_clip_id(clip))
    upstream = _get(info["video_url"], stream=True, timeout=60)
    name = f"{_safe_name(info['title']) or info['id']}.mp4"
    headers = {"Content-Disposition": f'attachment; filename="{name}"'}
    if upstream.headers.get("Content-Length"):
        headers["Content-Length"] = upstream.headers["Content-Length"]
    return Response(stream_with_context(upstream.iter_content(1 << 16)),
                    mimetype="video/mp4", headers=headers)


@app.post("/download")
def download():
    body = request.get_json(silent=True) or {}
    if not body.get("clip"):
        raise YarnError('JSON body needs a "clip" field (id or URL)', 400)
    return jsonify(download_to_disk(parse_clip_id(body["clip"]), body.get("filename")))


@app.post("/batch")
def batch():
    body = request.get_json(silent=True) or {}
    clips = body.get("clips")
    if not isinstance(clips, list) or not clips:
        raise YarnError('JSON body needs a non-empty "clips" list', 400)
    if len(clips) > MAX_BATCH:
        raise YarnError(f"Max {MAX_BATCH} clips per batch", 400)
    results = []
    for c in clips:
        try:
            results.append({"input": c, "ok": True, **download_to_disk(parse_clip_id(c))})
        except YarnError as exc:
            results.append({"input": c, "ok": False, "error": exc.message})
    return jsonify(results=results, succeeded=sum(r["ok"] for r in results), total=len(results))


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "8000")))
