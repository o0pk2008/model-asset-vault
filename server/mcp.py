"""MCP endpoint (Streamable HTTP, stateless) at /api/mcp: the functions of server/ai.py as tools.

Every request is answered with plain JSON; there are no sessions and no server-sent
events, which suits serverless instances that come and go between calls.
"""
from __future__ import annotations

import base64
import json

from flask import Blueprint, current_app, g, jsonify, request

from . import ai
from .auth import ApiError
from .db import get_db

bp = Blueprint("mcp", __name__, url_prefix="/api")

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

INSTRUCTIONS = """\
POLYMODEL-Vault is a library of finished 3D models (GLB) of real objects. This server does not analyse \
images: you compare the pictures yourself. To find the model that matches a picture:
1. Call get_library once to see which tags exist.
2. Look at the target picture, then call search_models with several words for that kind of object \
(Chinese tags work best, e.g. "沙发 双人沙发"). It returns a contact sheet in which each picture is labelled with the model ID.
3. Go through the pages until you have the closest candidates. If nothing fits, try other words, then browse \
without a query: some models have no tags.
4. Call view_models with up to 6 candidate IDs and compare shape, proportions, colour, material and details.
5. Call get_download_link for the model you chose. If none really matches, say so instead of forcing a match."""


def _text(data) -> dict:
    return {"type": "text", "text": json.dumps(data, ensure_ascii=False)}


def _image(data: bytes) -> dict:
    return {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": "image/jpeg"}


# ------------------------------------------------------------------ tools

def get_library(_args: dict) -> list[dict]:
    return [_text(ai.library_overview())]


def search_models(args: dict) -> list[dict]:
    rows, paging = ai.search_rows(args.get("query"), args.get("project_id"), args.get("page"))
    projects = ai.project_names(get_db())
    content = [_text({**paging, "models": [ai.model_info(row, projects) for row in rows]})]
    if rows:
        content.append(_image(ai.contact_sheet(rows)))
    return content


def view_models(args: dict) -> list[dict]:
    ids = args.get("ids")
    if not isinstance(ids, list):
        raise ApiError("参数无效")
    projects = ai.project_names(get_db())
    content = []
    for row in ai.model_rows(ids):
        content += [_text(ai.model_info(row, projects)), _image(ai.model_picture(row))]
    return content


def get_download_link(args: dict) -> list[dict]:
    return [_text(ai.model_download(args.get("id"), args.get("version") or "optimized"))]


def _tool(function, title: str, description: str, properties: dict, required: tuple = ()) -> dict:
    return {
        "function": function,
        "definition": {
            "name": function.__name__,
            "title": title,
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        },
    }


_TOOL_LIST = [
    _tool(
        get_library,
        "查看资产库概况",
        "List the library's tags and categories with model counts, and its project spaces. "
        "Use it first to learn which words to search for.",
        {},
    ),
    _tool(
        search_models,
        "搜索模型",
        "Search 3D models by words. Returns their details and one contact-sheet picture in which every model is "
        "labelled with its ID, so you can compare them with the picture you are matching.",
        {
            "query": {
                "type": "string",
                "description": "Words separated by spaces, Chinese or English. A model matching any word is "
                "returned, those matching most words first. Leave empty to browse every model.",
            },
            "project_id": {
                "type": "integer",
                "description": "Only models of this project space (IDs from get_library).",
            },
            "page": {
                "type": "integer",
                "minimum": 1,
                "description": f"Page number; {ai.PAGE_SIZE} models per page.",
            },
        },
    ),
    _tool(
        view_models,
        "放大对比模型",
        f"Show the reference photo and the rendered model of up to {ai.MAX_VIEW} models at a larger size, "
        "to compare candidates in detail before choosing.",
        {
            "ids": {
                "type": "array",
                "items": {"type": "integer"},
                "minItems": 1,
                "maxItems": ai.MAX_VIEW,
                "description": "Model IDs from search_models.",
            }
        },
        ("ids",),
    ),
    _tool(
        get_download_link,
        "获取下载链接",
        "Get a temporary direct link to the chosen model's GLB file. The link expires, so download the file "
        "right away and do not store the link.",
        {
            "id": {"type": "integer", "description": "Model ID."},
            "version": {
                "type": "string",
                "enum": ["optimized", "original"],
                "description": "optimized (default) has fewer triangles and a smaller file; "
                "the original is returned when no optimized version exists.",
            },
        },
        ("id",),
    ),
]
TOOLS = {tool["definition"]["name"]: tool for tool in _TOOL_LIST}


# ------------------------------------------------------------------ protocol

class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _call_tool(params: dict) -> dict:
    tool = TOOLS.get(str(params.get("name")))
    if tool is None:
        raise RpcError(-32602, f"Unknown tool: {params.get('name')}")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise RpcError(-32602, "arguments must be an object")
    try:
        return {"content": tool["function"](args), "isError": False}
    except ApiError as error:  # the calling model can read this and correct itself
        get_db().rollback()
        return {"content": [{"type": "text", "text": error.message}], "isError": True}


def _dispatch(method: str, params: dict) -> dict:
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return {
            "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "polymodel-vault", "title": "POLYMODEL-Vault", "version": "1.0.0"},
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [tool["definition"] for tool in _TOOL_LIST]}
    if method == "tools/call":
        return _call_tool(params)
    raise RpcError(-32601, f"Method not found: {method}")


def _handle(message) -> dict | None:
    """Answer one JSON-RPC message; notifications and responses get no answer."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in message or "method" not in message:
        return None
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    params = message.get("params") or {}
    try:
        if not isinstance(params, dict):
            raise RpcError(-32602, "params must be an object")
        return {**reply, "result": _dispatch(message["method"], params)}
    except RpcError as error:
        return {**reply, "error": {"code": error.code, "message": error.message}}
    except Exception:
        current_app.logger.exception("MCP request failed")
        get_db().rollback()
        return {**reply, "error": {"code": -32603, "message": "Internal error"}}


@bp.route("/mcp", methods=["GET", "POST", "DELETE"])
def endpoint():
    if request.method != "POST":  # no server-sent stream to open and no session to delete
        return "", 405, {"Allow": "POST"}
    if not g.get("user"):
        return jsonify({"error": "API 密钥无效"}), 401, {"WWW-Authenticate": 'Bearer realm="POLYMODEL-Vault"'}
    message = request.get_json(silent=True)
    if message is None:
        error = {"code": -32700, "message": "Parse error"}
        return jsonify({"jsonrpc": "2.0", "id": None, "error": error}), 400
    if isinstance(message, list):  # protocol version 2025-03-26 allows batches
        replies = [reply for reply in map(_handle, message) if reply is not None]
        return jsonify(replies) if replies else ("", 202)
    reply = _handle(message)
    return jsonify(reply) if reply is not None else ("", 202)
