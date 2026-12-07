"""
Remote MCP server (streamable HTTP, stateless JSON responses) for Yarn clips.

Add it to Claude as a custom connector using the URL:
    https://<your-service>.onrender.com/mcp/<MCP_TOKEN>
(or point at /mcp and send  Authorization: Bearer <MCP_TOKEN>).

Tools
  yarn_search(query, page?, limit?)  -> clips matching a quote
  yarn_clip_info(clip)               -> title, video_url, thumbnail_url
  yarn_download(clip, filename?)     -> saves the mp4 on this server, returns a download link

Environment
  MCP_TOKEN        Required. Secret that protects the server.
  PUBLIC_URL       Public base URL (falls back to Render's RENDER_EXTERNAL_URL).
  DOWNLOAD_DIR     Where mp4 files are stored (see app.py).
  FILE_TTL_HOURS   Delete saved clips older than this (default 24).
"""
import hashlib
import hmac
import json
import os
import time
from urllib.parse import quote_plus

from flask import Flask, Response, abort, jsonify, request, send_from_directory

import app as yarn  # reuses the scraping/downloading helpers

MCP_TOKEN = os.environ.get("MCP_TOKEN", "")
if not MCP_TOKEN:
    raise RuntimeError("MCP_TOKEN environment variable is required")
FILE_TTL_HOURS = float(os.environ.get("FILE_TTL_HOURS", "24"))

SERVER_INFO = {"name": "yarn-clips", "version": "1.0.0"}
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

mcp_app = Flask(__name__)

# --------------------------------------------------------------------------
# Tool definitions
# --------------------------------------------------------------------------
TOOLS = [
    {
        "name": "yarn_search",
        "title": "Search Yarn clips",
        "description": "Search yarn.co for movie/TV clips by a line of dialogue or quote. "
                       "Returns clip ids, captions, page URLs and direct video URLs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Quote or dialogue to search for"},
                "page": {"type": "integer", "minimum": 0, "description": "Result page, starting at 0"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30,
                          "description": "Max results to return (default 10)"},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "yarn_clip_info",
        "title": "Get Yarn clip details",
        "description": "Get title, description, direct mp4 URL and thumbnail for one Yarn clip.",
        "inputSchema": {
            "type": "object",
            "properties": {"clip": {"type": "string",
                                    "description": "Clip id (UUID) or a yarn-clip URL"}},
            "required": ["clip"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
    },
    {
        "name": "yarn_download",
        "title": "Download a Yarn clip",
        "description": "Download a Yarn clip as .mp4 onto the server and return a temporary "
                       "download link for the file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "clip": {"type": "string", "description": "Clip id (UUID) or a yarn-clip URL"},
                "filename": {"type": "string", "description": "Optional file name (no extension)"},
            },
            "required": ["clip"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    },
]


def _sig(name):
    return hmac.new(MCP_TOKEN.encode(), name.encode(), hashlib.sha256).hexdigest()[:32]


def _base_url():
    return (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
            or request.host_url).rstrip("/")


def _purge_old_files():
    cutoff = time.time() - FILE_TTL_HOURS * 3600
    for f in yarn.DOWNLOAD_DIR.glob("*.mp4"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def tool_search(args):
    q = (args.get("query") or "").strip()
    if not q:
        raise yarn.YarnError("query is required", 400)
    page = max(int(args.get("page") or 0), 0)
    limit = min(max(int(args.get("limit") or 10), 1), 30)
    url = f"{yarn.YARN_BASE}/yarn-find?text={quote_plus(q)}" + (f"&p={page}" if page else "")
    results = yarn.parse_search_results(yarn._get(url).text)[:limit]
    return {"query": q, "page": page, "count": len(results), "results": results}


def tool_clip_info(args):
    return yarn.fetch_clip(yarn.parse_clip_id(args.get("clip")))


def tool_download(args):
    _purge_old_files()
    info = yarn.download_to_disk(yarn.parse_clip_id(args.get("clip")), args.get("filename"))
    name = info["filename"]
    return {
        "title": info["title"],
        "filename": name,
        "bytes": info["bytes"],
        "download_url": f"{_base_url()}/files/{_sig(name)}/{name}",
        "expires_in_hours": FILE_TTL_HOURS,
        "source_video_url": info["video_url"],
    }


TOOL_FUNCS = {"yarn_search": tool_search, "yarn_clip_info": tool_clip_info,
              "yarn_download": tool_download}


def call_tool(name, args):
    func = TOOL_FUNCS.get(name)
    if not func:
        return None
    try:
        data = func(args or {})
        return {"content": [{"type": "text", "text": json.dumps(data, indent=2)}], "isError": False}
    except yarn.YarnError as exc:
        return {"content": [{"type": "text", "text": f"Error: {exc.message}"}], "isError": True}
    except (ValueError, TypeError) as exc:
        return {"content": [{"type": "text", "text": f"Invalid arguments: {exc}"}], "isError": True}
    except Exception as exc:  # keep the connector alive on unexpected failures
        mcp_app.logger.exception("tool failed")
        return {"content": [{"type": "text", "text": f"Unexpected error: {type(exc).__name__}"}],
                "isError": True}


# --------------------------------------------------------------------------
# JSON-RPC handling
# --------------------------------------------------------------------------
def _rpc_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_message(msg):
    """Return a response dict, or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method, req_id, params = msg["method"], msg.get("id"), msg.get("params") or {}

    if "id" not in msg:  # notification (e.g. notifications/initialized)
        return None

    if method == "initialize":
        wanted = params.get("protocolVersion")
        version = wanted if wanted in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": "Search yarn.co movie/TV clips by quote and download them as mp4. "
                            "Use yarn_search first, then yarn_download with a clip id.",
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        result = call_tool(params.get("name"), params.get("arguments"))
        if result is None:
            return _rpc_error(req_id, -32602, f"Unknown tool: {params.get('name')}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    return _rpc_error(req_id, -32601, f"Method not found: {method}")


def _authorized(path_token):
    supplied = path_token or ""
    if not supplied:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            supplied = header[7:].strip()
    return bool(supplied) and hmac.compare_digest(supplied, MCP_TOKEN)


@mcp_app.route("/mcp", defaults={"token": ""}, methods=["POST", "GET", "DELETE"])
@mcp_app.route("/mcp/<path:token>", methods=["POST", "GET", "DELETE"])  # path: tokens may contain "/"
def mcp_endpoint(token):
    if not _authorized(token):
        return jsonify(error="Unauthorized"), 401
    if request.method != "POST":
        # No server-initiated SSE stream and no sessions in this stateless server.
        return Response(status=405, headers={"Allow": "POST"})

    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify(_rpc_error(None, -32700, "Parse error")), 400

    if isinstance(payload, list):
        responses = [r for r in (handle_message(m) for m in payload) if r is not None]
        if not responses:
            return Response(status=202)
        return jsonify(responses)

    response = handle_message(payload)
    if response is None:
        return Response(status=202)
    return jsonify(response)


# --------------------------------------------------------------------------
# File downloads + health
# --------------------------------------------------------------------------
@mcp_app.get("/files/<sig>/<path:name>")
def files(sig, name):
    if not name.endswith(".mp4") or not hmac.compare_digest(sig, _sig(name)):
        abort(404)
    return send_from_directory(yarn.DOWNLOAD_DIR, name, mimetype="video/mp4", as_attachment=True)


@mcp_app.get("/health")
def health():
    return jsonify(status="ok")


@mcp_app.get("/")
def index():
    return jsonify(name=SERVER_INFO["name"], mcp_endpoint="/mcp/<MCP_TOKEN>")


if __name__ == "__main__":
    mcp_app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))
