"""MCP endpoint (Streamable HTTP, stateless) at /api/mcp: the functions of server/ai.py as tools.

Every request is answered with plain JSON; there are no sessions and no server-sent
events, which suits serverless instances that come and go between calls.
"""
from __future__ import annotations

import base64
import json

from flask import Blueprint, current_app, g, jsonify, request

from . import ai, tasks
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

PRODUCE_INSTRUCTIONS = """

This API key may also make models for pending tasks (待制作):
1. list_pending_tasks shows tasks nobody is working on. get_task_detail shows the reference photo and the requirements.
2. claim_task before you start, so no other AI makes the same model. A claim lasts 2 hours; claim again to renew it.
3. Make an enhanced high-resolution version of the photo, then the GLB model.
4. upload_enhanced_image and upload_glb each return a signed upload form; send the file with it (a curl line is included).
5. complete_task saves the uploaded files and marks the asset 已完成. The GLB is required, the enhanced image is optional.
6. If you cannot finish, call report_task_error with the reason. retryable=false only when the task can never work, \
e.g. the photo shows no usable object. This releases the task."""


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


def list_pending_tasks(args: dict) -> list[dict]:
    return [
        _text(
            tasks.list_tasks(
                args.get("project_id"),
                args.get("page"),
                bool(args.get("include_claimed")),
                bool(args.get("include_failed")),
            )
        )
    ]


def get_task_detail(args: dict) -> list[dict]:
    info, row = tasks.task_detail(args.get("id"))
    content = [_text(info)]
    image = ai._open_fitted(ai.storage_cfg(), row["photo_key"], TASK_PHOTO_SIZE)
    if image is not None:
        content.append(_image(ai._jpeg(image)))
    return content


def claim_task(args: dict) -> list[dict]:
    return [_text(tasks.claim(args.get("id")))]


def upload_enhanced_image(args: dict) -> list[dict]:
    return [_text(tasks.upload_link(args.get("id"), "enhanced", args.get("filename")))]


def upload_glb(args: dict) -> list[dict]:
    return [_text(tasks.upload_link(args.get("id"), "glb", args.get("filename")))]


def complete_task(args: dict) -> list[dict]:
    return [_text(tasks.complete(args.get("id"), args.get("ai_tool")))]


def report_task_error(args: dict) -> list[dict]:
    return [_text(tasks.report_error(args.get("id"), args.get("reason"), args.get("retryable", True)))]


TASK_PHOTO_SIZE = 1024


def _tool(
    function, title: str, description: str, properties: dict, required: tuple = (), *, produce: bool = False,
    idempotent: bool = False,
) -> dict:
    annotations = {"readOnlyHint": not produce, "openWorldHint": False}
    if produce:
        annotations.update(destructiveHint=False, idempotentHint=idempotent)
    return {
        "function": function,
        "produce": produce,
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
            "annotations": annotations,
        },
    }


TASK_ID = {"id": {"type": "integer", "description": "Task ID (the asset ID) from list_pending_tasks."}}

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
    _tool(
        list_pending_tasks,
        "待制作任务列表",
        "List pending assets that still need a 3D model, oldest first. By default only tasks nobody else is "
        "working on and that have not failed for good.",
        {
            "project_id": {"type": "integer", "description": "Only tasks of this project space (IDs from get_library)."},
            "page": {"type": "integer", "minimum": 1, "description": f"Page number; {tasks.PAGE_SIZE} tasks per page."},
            "include_claimed": {"type": "boolean", "description": "Also list tasks another AI is working on."},
            "include_failed": {"type": "boolean", "description": "Also list tasks marked as failed for good."},
        },
        produce=True,
        idempotent=True,
    ),
    _tool(
        get_task_detail,
        "任务详情",
        "Show one task: its reference photo (also as a full-size photo_url), asset ID, name and requirements.",
        TASK_ID,
        ("id",),
        produce=True,
        idempotent=True,
    ),
    _tool(
        claim_task,
        "领取任务",
        f"Claim a task before working on it, so no other AI makes the same model. The claim lasts "
        f"{tasks.CLAIM_HOURS} hours; call again to renew it.",
        TASK_ID,
        ("id",),
        produce=True,
        idempotent=True,
    ),
    _tool(
        upload_enhanced_image,
        "上传高清处理图",
        "Get a signed form to upload the enhanced high-resolution image of a claimed task (png, jpg, webp). "
        "It is saved when you call complete_task.",
        {**TASK_ID, "filename": {"type": "string", "description": "File name with extension, e.g. enhanced.png."}},
        ("id", "filename"),
        produce=True,
    ),
    _tool(
        upload_glb,
        "上传 GLB",
        "Get a signed form to upload the GLB model of a claimed task. It is saved when you call complete_task.",
        {**TASK_ID, "filename": {"type": "string", "description": "File name ending in .glb."}},
        ("id", "filename"),
        produce=True,
    ),
    _tool(
        complete_task,
        "完成任务",
        "Save the uploaded GLB (required) and enhanced image (optional) to the asset and mark it 已完成.",
        {**TASK_ID, "ai_tool": {"type": "string", "description": "The tool or model that made the GLB, e.g. Hunyuan3D."}},
        ("id",),
        produce=True,
    ),
    _tool(
        report_task_error,
        "报告失败",
        "Record why a claimed task failed and release it. Uploaded files that were not handed in are dropped.",
        {
            **TASK_ID,
            "reason": {"type": "string", "description": "What went wrong, in a sentence or two."},
            "retryable": {
                "type": "boolean",
                "description": "true (default) if trying again later may work; false if the task can never work.",
            },
        },
        ("id", "reason"),
        produce=True,
    ),
]
TOOLS = {tool["definition"]["name"]: tool for tool in _TOOL_LIST}


# ------------------------------------------------------------------ protocol

class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _can_produce() -> bool:
    return g.user.get("key_scope") == "produce"


def _call_tool(params: dict) -> dict:
    tool = TOOLS.get(str(params.get("name")))
    if tool is None or (tool["produce"] and not _can_produce()):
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
            "instructions": INSTRUCTIONS + (PRODUCE_INSTRUCTIONS if _can_produce() else ""),
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [tool["definition"] for tool in _TOOL_LIST if _can_produce() or not tool["produce"]]}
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
