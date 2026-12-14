"""项目空间: every asset belongs to one project space. Everyone can browse them; only admins manage them."""
from __future__ import annotations

from flask import Blueprint, g, jsonify

from . import config
from .audit import log_action
from .auth import ApiError, admin_required, body, login_required
from .db import IS_PG, get_db

bp = Blueprint("projects", __name__, url_prefix="/api")

NAME_LIMIT = 60
DESCRIPTION_LIMIT = 300


def parse_project_id(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError("项目空间不存在", 404)


def require_project(value, *, lock: bool = False) -> dict:
    """Load a project or fail with 404. lock=True keeps it from being deleted until commit."""
    suffix = " FOR SHARE" if lock and IS_PG else ""
    project = get_db().one(f"SELECT * FROM projects WHERE id = ?{suffix}", (parse_project_id(value),))
    if project is None:
        raise ApiError("项目空间不存在", 404)
    return project


def default_project_id() -> int:
    return int(get_db().scalar("SELECT MIN(id) AS id FROM projects") or 0)


def project_rows(project_id: int | None = None) -> list[dict]:
    where = " WHERE p.id = ?" if project_id else ""
    rows = get_db().all(
        "SELECT p.id, p.name, p.description, p.created_at, "
        "COALESCE(SUM(CASE WHEN a.id IS NOT NULL AND a.deleted_at IS NULL THEN 1 ELSE 0 END), 0) AS asset_count, "
        "COALESCE(SUM(CASE WHEN a.deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS trash_count "
        f"FROM projects p LEFT JOIN assets a ON a.project_id = p.id{where} "
        "GROUP BY p.id, p.name, p.description, p.created_at ORDER BY p.id",
        (project_id,) if project_id else (),
    )
    for row in rows:
        row["asset_count"] = int(row["asset_count"])
        row["trash_count"] = int(row["trash_count"])
    return rows


def project_fields(data: dict, project_id: int = 0) -> tuple[str, str]:
    name = str(data.get("name") or "").strip()[:NAME_LIMIT]
    if not name:
        raise ApiError("请填写项目空间名称")
    if get_db().one("SELECT id FROM projects WHERE LOWER(name) = LOWER(?) AND id != ?", (name, project_id)):
        raise ApiError("已有同名的项目空间", 409)
    return name, str(data.get("description") or "").strip()[:DESCRIPTION_LIMIT]


@bp.get("/projects")
@login_required
def list_projects():
    return jsonify({"items": project_rows()})


@bp.post("/projects")
@admin_required
def create_project():
    name, description = project_fields(body())
    now = config.now_text()
    project_id = get_db().insert(
        "INSERT INTO projects (name, description, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (name, description, g.user["id"], now, now),
    )
    log_action("admin.project_create", f"project:{project_id}", name)
    return jsonify(project_rows(project_id)[0]), 201


@bp.put("/projects/<int:project_id>")
@admin_required
def update_project(project_id: int):
    existing = require_project(project_id)
    name, description = project_fields(body(), project_id)
    get_db().execute(
        "UPDATE projects SET name = ?, description = ?, updated_at = ? WHERE id = ?",
        (name, description, config.now_text(), project_id),
    )
    detail = name if name == existing["name"] else f"{existing['name']} → {name}"
    log_action("admin.project_update", f"project:{project_id}", detail)
    return jsonify(project_rows(project_id)[0])


@bp.delete("/projects/<int:project_id>")
@admin_required
def delete_project(project_id: int):
    """Only empty project spaces can be deleted, so removing one never removes a model."""
    db = get_db()
    if IS_PG:  # waits for, and blocks, anything adding assets to a project
        db.all("SELECT id FROM projects ORDER BY id FOR UPDATE")
    else:
        db.execute("UPDATE projects SET id = id WHERE id = ?", (project_id,))
    existing = require_project(project_id)
    if db.one("SELECT id FROM assets WHERE project_id = ? LIMIT 1", (project_id,)):
        raise ApiError("项目空间内还有资产（包括回收站），请先移动或彻底删除", 409)
    if int(db.scalar("SELECT COUNT(*) AS n FROM projects") or 0) <= 1:
        raise ApiError("至少需要保留一个项目空间", 409)
    db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    log_action("admin.project_delete", f"project:{project_id}", existing["name"])
    return jsonify({"success": True})
