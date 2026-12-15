"""AI production tasks: an external AI takes a pending asset, makes the model and hands it in.

A task is an asset that is still 待制作. Only API keys with the produce scope may work on
tasks, and only through these functions: list, read, claim, get upload links, complete or
report a failure. They cannot edit or delete anything else. server/mcp.py offers the same
functions as MCP tools.

A claim is a lease of CLAIM_HOURS. Claiming again renews it. When it runs out, another AI
may take the task. Files are uploaded straight to storage with a signed form; the asset only
changes when the task is completed.
"""
from __future__ import annotations

from datetime import timedelta
from functools import wraps

from flask import Blueprint, g, jsonify, request

from . import config, storage
from .ai import absolute, project_names, storage_cfg
from .audit import log_action
from .auth import ApiError, body
from .db import IS_PG, get_db
from .projects import require_project

bp = Blueprint("tasks", __name__, url_prefix="/api")

CLAIM_HOURS = 2
PAGE_SIZE = 24
ERROR_LIMIT = 500
AI_TOOL_LIMIT = 80
UPLOAD_KINDS = {"glb": "task_upload_glb", "enhanced": "task_upload_enhanced"}
PENDING = "deleted_at IS NULL AND status = '待制作' AND (glb_key IS NULL OR glb_key = '')"


def produce_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        check_produce()
        return view(*args, **kwargs)

    return wrapper


def check_produce() -> None:
    user = g.get("user")
    if not user:
        raise ApiError("API 密钥无效", 401)
    if user.get("key_scope") != "produce":
        raise ApiError("这个 API 密钥没有制作权限，请让管理员创建一个有制作权限的密钥", 403)


def _expires() -> str:
    return (config.now_dt() + timedelta(hours=CLAIM_HOURS)).strftime("%Y-%m-%d %H:%M:%S")


def _claimed(row: dict) -> bool:
    return bool(row["task_key_id"]) and (row["task_expires_at"] or "") > config.now_text()


def _mine(row: dict) -> bool:
    return _claimed(row) and row["task_key_id"] == g.user["key_id"]


def _task_id(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError("任务 ID 无效")


def _load(task_id, *, lock: bool = False) -> dict:
    """The pending task, locked for a change when lock is set."""
    db = get_db()
    task_id = _task_id(task_id)
    if lock and not IS_PG:
        db.execute("UPDATE assets SET id = id WHERE id = ?", (task_id,))  # SQLite: take the write lock first
    row = db.one(f"SELECT * FROM assets WHERE id = ? AND deleted_at IS NULL{' FOR UPDATE' if lock and IS_PG else ''}", (task_id,))
    if row is None:
        raise ApiError(f"任务 {task_id} 不存在", 404)
    if row["status"] != "待制作" or row["glb_key"]:
        raise ApiError(f"任务 {task_id} 已经完成，不需要再制作", 409)
    return row


def _load_mine(task_id) -> dict:
    row = _load(task_id, lock=True)
    if not _mine(row):
        raise ApiError(f"请先领取任务 {row['id']}（claim_task），或领取已过期需要重新领取", 409)
    return row


def _claim_info(row: dict) -> dict:
    if _mine(row):
        return {"state": "claimed_by_you", "expires_at": row["task_expires_at"]}
    if _claimed(row):
        return {"state": "claimed_by_other", "expires_at": row["task_expires_at"]}
    return {"state": "open"}


def task_info(row: dict, projects: dict[int, str], *, detail: bool = False) -> dict:
    info = {
        "id": row["id"],
        "name": row["name"],
        "code": row["code"],
        "category": row["category"],
        "tags": [tag.strip() for tag in (row["tags"] or "").replace("，", ",").split(",") if tag.strip()],
        "requirements": row["description"],
        "project": projects.get(row["project_id"], ""),
        "has_photo": bool(row["photo_key"]),
        "claim": _claim_info(row),
        "attempts": int(row["task_attempts"] or 0),
    }
    if row["task_error"]:
        info["last_error"] = {"reason": row["task_error"], "at": row["task_error_at"], "retryable": not row["task_failed"]}
    if detail:
        cfg = storage_cfg()
        info["photo_url"] = absolute(storage.file_url(cfg, row["photo_key"])) if row["photo_key"] else ""
        info["created_at"] = row["created_at"]
        info["creator"] = row["creator"]
        if _mine(row):
            info["uploaded"] = {"glb": bool(row["task_upload_glb"]), "enhanced": bool(row["task_upload_enhanced"])}
    return info


# ------------------------------------------------------------------ functions shared by REST and MCP

def list_tasks(project=None, page=1, include_claimed=False, include_failed=False) -> dict:
    db = get_db()
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        raise ApiError("分页参数无效")
    clauses, params = [PENDING], []
    if project not in (None, ""):
        clauses.append("project_id = ?")
        params.append(require_project(project)["id"])
    if not include_claimed:
        clauses.append("(task_key_id IS NULL OR task_expires_at <= ? OR task_key_id = ?)")
        params += [config.now_text(), g.user["key_id"]]
    if not include_failed:
        clauses.append("task_failed = 0")
    where = " AND ".join(clauses)
    total = int(db.scalar(f"SELECT COUNT(*) AS n FROM assets WHERE {where}", params) or 0)
    pages = max(1, -(-total // PAGE_SIZE))
    page = max(1, min(page, pages))
    rows = db.all(
        f"SELECT * FROM assets WHERE {where} ORDER BY created_at, id LIMIT {PAGE_SIZE} OFFSET {(page - 1) * PAGE_SIZE}",
        params,
    )
    projects = project_names(db)
    return {"page": page, "pages": pages, "total": total, "tasks": [task_info(row, projects) for row in rows]}


def task_detail(task_id) -> tuple[dict, dict]:
    row = _load(task_id)
    return task_info(row, project_names(get_db()), detail=True), row


def claim(task_id) -> dict:
    row = _load(task_id, lock=True)
    if _claimed(row) and not _mine(row):
        raise ApiError(f"任务 {row['id']} 已被其他 AI 领取，到 {row['task_expires_at']} 前不能领取", 409)
    renew = _mine(row)
    expires = _expires()
    db = get_db()
    if renew:
        db.execute("UPDATE assets SET task_expires_at = ? WHERE id = ?", (expires, row["id"]))
    else:
        # A new claim starts clean: files another AI uploaded and never handed in are dropped.
        old = [row["task_upload_glb"], row["task_upload_enhanced"]]
        db.execute(
            "UPDATE assets SET task_key_id = ?, task_claimed_at = ?, task_expires_at = ?, task_upload_glb = NULL, "
            "task_upload_glb_name = NULL, task_upload_enhanced = NULL, task_upload_enhanced_name = NULL WHERE id = ?",
            (g.user["key_id"], config.now_text(), expires, row["id"]),
        )
        db.commit()
        storage.delete_unreferenced(db, storage_cfg(), old)
        log_action("task.claim", f"asset:{row['id']}", row["name"])
    db.commit()
    return {
        "id": row["id"],
        "name": row["name"],
        "claimed": True,
        "renewed": renew,
        "expires_at": expires,
        "hint": f"领取 {CLAIM_HOURS} 小时内有效，再次 claim_task 可以续期。",
    }


def upload_link(task_id, kind: str, filename) -> dict:
    """A signed form for uploading one result file straight to storage."""
    if kind not in UPLOAD_KINDS:
        raise ApiError("kind 只能是 glb 或 enhanced")
    filename = str(filename or "").strip()[:200]
    if not filename:
        raise ApiError("请提供文件名，例如 model.glb 或 enhanced.png")
    row = _load_mine(task_id)
    cfg = storage_cfg()
    try:
        form = storage.presign_upload(cfg, kind, filename)
    except storage.StorageError as error:
        raise ApiError(str(error)) from error
    column = UPLOAD_KINDS[kind]
    db = get_db()
    db.execute(f"UPDATE assets SET {column} = ?, {column}_name = ? WHERE id = ?", (form["key"], filename, row["id"]))
    db.commit()
    storage.delete_unreferenced(db, cfg, [row[column]])  # an earlier upload of the same kind is replaced

    url = absolute(form["url"])
    fields = form["fields"]
    curl = " ".join(
        ["curl -sS -f -X POST", f"'{url}'"]
        + [f"-F '{name}={value}'" for name, value in fields.items()]
        + ["-F 'file=@<path to your file>'"]
    )
    return {
        "id": row["id"],
        "kind": kind,
        "filename": filename,
        "upload": {
            "method": "POST",
            "url": url,
            "fields": fields,
            "file_field": "file",
            "max_bytes": form["maxSize"],
            "expires_in_seconds": 3600,
        },
        "curl": curl,
        "next": "Send a multipart/form-data POST with every field in the order given and the file last "
        "(the curl line does this). Then call complete_task.",
    }


def _uploaded(cfg: dict, key: str | None, kind: str) -> int | None:
    if not key:
        return None
    try:
        size = storage.head_size(cfg, key)
    except storage.StorageError as error:
        raise ApiError(str(error)) from error
    if size is None:
        return None
    if size == 0 or size > storage.max_size(kind):
        raise ApiError(f"上传的{'GLB' if kind == 'glb' else '高清处理图'}大小无效，请重新上传")
    return size


def complete(task_id, ai_tool=None) -> dict:
    row = _load_mine(task_id)
    cfg = storage_cfg()
    glb_size = _uploaded(cfg, row["task_upload_glb"], "glb")
    if glb_size is None:
        raise ApiError("还没有收到 GLB 文件：请先用 upload_glb 拿到上传地址并上传成功")
    enhanced_key = row["task_upload_enhanced"] if _uploaded(cfg, row["task_upload_enhanced"], "enhanced") else None
    now = config.now_text()
    tool = str(ai_tool or "").strip()[:AI_TOOL_LIMIT] or row["ai_tool"]
    old_enhanced = row["enhanced_key"] if enhanced_key else None
    db = get_db()
    db.execute(
        """
        UPDATE assets SET
            status = '已完成', glb_key = ?, glb_name = ?, glb_size = ?,
            enhanced_key = ?, enhanced_name = ?, method = 'ai', ai_tool = ?, maker = ?,
            completed_at = ?, updated_at = ?, updated_by = NULL,
            task_key_id = NULL, task_claimed_at = NULL, task_expires_at = NULL,
            task_upload_glb = NULL, task_upload_glb_name = NULL,
            task_upload_enhanced = NULL, task_upload_enhanced_name = NULL,
            task_error = '', task_error_at = NULL, task_failed = 0
        WHERE id = ?
        """,
        (
            row["task_upload_glb"],
            row["task_upload_glb_name"] or f"asset-{row['id']}.glb",
            glb_size,
            enhanced_key or row["enhanced_key"],
            row["task_upload_enhanced_name"] if enhanced_key else row["enhanced_name"],
            tool,
            row["maker"] or g.user["display_name"],
            now,
            now,
            row["id"],
        ),
    )
    db.commit()
    unused = [old_enhanced] + ([row["task_upload_enhanced"]] if not enhanced_key else [])
    storage.delete_unreferenced(db, cfg, unused)
    log_action("task.complete", f"asset:{row['id']}", f"{row['name']} 上传 GLB{' 和高清处理图' if enhanced_key else ''}")
    return {
        "id": row["id"],
        "name": row["name"],
        "status": "已完成",
        "glb_bytes": glb_size,
        "enhanced_image_saved": bool(enhanced_key),
        "completed_at": now,
    }


def report_error(task_id, reason, retryable=True) -> dict:
    reason = str(reason or "").strip()[:ERROR_LIMIT]
    if not reason:
        raise ApiError("请写明失败原因")
    if not isinstance(retryable, bool):
        raise ApiError("retryable 只能是 true 或 false")
    row = _load_mine(task_id)
    now = config.now_text()
    db = get_db()
    db.execute(
        "UPDATE assets SET task_error = ?, task_error_at = ?, task_attempts = task_attempts + 1, task_failed = ?, "
        "task_key_id = NULL, task_claimed_at = NULL, task_expires_at = NULL, task_upload_glb = NULL, "
        "task_upload_glb_name = NULL, task_upload_enhanced = NULL, task_upload_enhanced_name = NULL WHERE id = ?",
        (reason, now, 0 if retryable else 1, row["id"]),
    )
    db.commit()
    storage.delete_unreferenced(db, storage_cfg(), [row["task_upload_glb"], row["task_upload_enhanced"]])
    log_action("task.error", f"asset:{row['id']}", f"{row['name']}：{reason}"[:300])
    return {
        "id": row["id"],
        "recorded": True,
        "attempts": int(row["task_attempts"] or 0) + 1,
        "retryable": retryable,
        "note": "任务已释放，可以稍后重试。" if retryable else "任务已标记为失败，默认不再出现在待制作列表中。",
    }


def release_key_tasks(key_id: int) -> None:
    """A deleted key gives its claims back at once, and its unfinished uploads are dropped."""
    db = get_db()
    rows = db.all("SELECT task_upload_glb, task_upload_enhanced FROM assets WHERE task_key_id = ?", (key_id,))
    db.execute(
        "UPDATE assets SET task_key_id = NULL, task_claimed_at = NULL, task_expires_at = NULL, task_upload_glb = NULL, "
        "task_upload_glb_name = NULL, task_upload_enhanced = NULL, task_upload_enhanced_name = NULL WHERE task_key_id = ?",
        (key_id,),
    )
    db.commit()
    storage.delete_unreferenced(db, storage_cfg(), [key for row in rows for key in row.values()])


# ------------------------------------------------------------------ REST routes

@bp.get("/ai/tasks")
@produce_required
def rest_list():
    args = request.args
    return jsonify(
        list_tasks(
            args.get("project_id"),
            args.get("page"),
            args.get("include_claimed") == "1",
            args.get("include_failed") == "1",
        )
    )


@bp.get("/ai/tasks/<int:task_id>")
@produce_required
def rest_detail(task_id: int):
    return jsonify(task_detail(task_id)[0])


@bp.post("/ai/tasks/<int:task_id>/claim")
@produce_required
def rest_claim(task_id: int):
    return jsonify(claim(task_id))


@bp.post("/ai/tasks/<int:task_id>/uploads")
@produce_required
def rest_upload(task_id: int):
    data = body()
    return jsonify(upload_link(task_id, str(data.get("kind") or ""), data.get("filename")))


@bp.post("/ai/tasks/<int:task_id>/complete")
@produce_required
def rest_complete(task_id: int):
    return jsonify(complete(task_id, body().get("ai_tool")))


@bp.post("/ai/tasks/<int:task_id>/error")
@produce_required
def rest_error(task_id: int):
    data = body()
    return jsonify(report_error(task_id, data.get("reason"), data.get("retryable", True)))
