"""Read-only access for external AI clients: API keys, model search, contact sheets, downloads.

The platform runs no AI itself. A calling model looks at the pictures returned here,
compares them with its own image and picks the asset. server/mcp.py offers the same
functions as MCP tools.
"""
from __future__ import annotations

import hashlib
import io
import re
import secrets
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from flask import Blueprint, Response, g, jsonify, redirect, request

from . import config, storage
from .audit import log_action
from .auth import ApiError, admin_required, body, login_required
from .db import Database, get_db
from .projects import project_rows, require_project

bp = Blueprint("ai", __name__, url_prefix="/api")

KEY_PREFIX = "mvk_"
KEY_NAME_LIMIT = 60
# API keys are accepted only here. The local file route exists in development only.
KEY_PATHS = ("/api/ai/", "/api/mcp", "/api/local-storage/files/", "/api/local-storage/upload")
# read: search, view and download models. produce: also take production tasks and upload their results.
KEY_SCOPES = ("read", "produce")

PAGE_SIZE = 24
MAX_TERMS = 12
MAX_VIEW = 6
HAS_MODEL = "deleted_at IS NULL AND glb_key IS NOT NULL AND glb_key != ''"
SEARCH_FIELDS = ("name", "code", "category", "tags", "description")


# ------------------------------------------------------------------ keys

def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def is_key_request() -> bool:
    return request.path.startswith(KEY_PATHS) and "Authorization" in request.headers


def load_key_user() -> None:
    """Sign the request in as the API key. It never gets the create/edit/delete rights of a user:
    a produce key may only change pending tasks through server/tasks.py."""
    g.user = None
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token.startswith(KEY_PREFIX):
        return
    db = get_db()
    row = db.one("SELECT id, name, scope, last_used_at FROM api_keys WHERE key_hash = ?", (hash_key(token),))
    if row is None:
        return
    now = config.now_text()
    if (row["last_used_at"] or "")[:16] != now[:16]:  # at most one write per minute
        db.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now, row["id"]))
        db.commit()
    g.user = {
        "id": None,
        "username": f"AI · {row['name']}",
        "display_name": row["name"],
        "role": "ai",
        "can_create": 0,
        "can_edit": 0,
        "can_delete": 0,
        "key_id": row["id"],
        "key_scope": row["scope"] if row["scope"] in KEY_SCOPES else "read",
    }


@bp.get("/admin/api-keys")
@admin_required
def list_keys():
    rows = get_db().all("SELECT id, name, scope, hint, created_at, last_used_at FROM api_keys ORDER BY id DESC")
    return jsonify({"items": rows})


@bp.post("/admin/api-keys")
@admin_required
def create_key():
    data = body()
    name = str(data.get("name") or "").strip()[:KEY_NAME_LIMIT]
    if not name:
        raise ApiError("请填写密钥名称")
    scope = str(data.get("scope") or "read")
    if scope not in KEY_SCOPES:
        raise ApiError("密钥权限无效")
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    key_id = get_db().insert(
        "INSERT INTO api_keys (name, scope, key_hash, hint, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (name, scope, hash_key(key), f"{key[:8]}…{key[-4:]}", g.user["id"], config.now_text()),
    )
    log_action("admin.api_key_create", f"api_key:{key_id}", f"{name} ({'制作' if scope == 'produce' else '只读'})")
    # The only time the full key is ever returned; the database keeps just its hash.
    return jsonify({"id": key_id, "name": name, "scope": scope, "key": key}), 201


@bp.delete("/admin/api-keys/<int:key_id>")
@admin_required
def delete_key(key_id: int):
    db = get_db()
    row = db.one("SELECT name FROM api_keys WHERE id = ?", (key_id,))
    if row is None:
        raise ApiError("密钥不存在", 404)
    from .tasks import release_key_tasks

    release_key_tasks(key_id)
    db.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
    log_action("admin.api_key_delete", f"api_key:{key_id}", row["name"])
    return jsonify({"success": True})


# ------------------------------------------------------------------ search

def storage_cfg() -> dict:
    if "storage_cfg" not in g:
        g.storage_cfg = storage.load_config(get_db())
    return g.storage_cfg


def base_url() -> str:
    return f"{'https' if config.ON_VERCEL else request.scheme}://{request.host}"


def absolute(url: str) -> str:
    return base_url() + url if url.startswith("/") else url


def split_tags(text: str | None) -> list[str]:
    return [tag.strip() for tag in re.split(r"[,，]", text or "") if tag.strip()]


def project_names(db: Database) -> dict[int, str]:
    return {row["id"]: row["name"] for row in db.all("SELECT id, name FROM projects")}


def model_info(row: dict, projects: dict[int, str], *, urls: bool = False) -> dict:
    """What an AI needs to judge and use a model."""
    info = {
        "id": row["id"],
        "name": row["name"],
        "code": row["code"],
        "category": row["category"],
        "tags": split_tags(row["tags"]),
        "description": row["description"],
        "project": projects.get(row["project_id"], ""),
        "glb_bytes": int(row["glb_size"] or 0),
        "optimized_glb_bytes": int(row["glb_opt_size"] or 0) if row["glb_opt_key"] else None,
    }
    if row["glb_opt_key"] and row["tri_before"]:
        info["triangles"] = {"original": row["tri_before"], "optimized": row["tri_after"]}
    if urls:
        cfg = storage_cfg()
        info["photo_url"] = absolute(storage.file_url(cfg, row["photo_key"]))
        info["render_url"] = absolute(storage.file_url(cfg, row["screenshot_key"]))
    return info


def search_rows(query="", project=None, page=1) -> tuple[list[dict], dict]:
    """Models matching any of the query's words, those matching most words first."""
    db = get_db()
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        raise ApiError("分页参数无效")
    clauses, params = [HAS_MODEL], []
    if project not in (None, ""):
        clauses.append("project_id = ?")
        params.append(require_project(project)["id"])

    words = [word for word in dict.fromkeys(re.split(r"[\s,，、;；]+", str(query or "").lower())) if word]
    scores, score_params = [], []
    for word in words[:MAX_TERMS]:
        # English words also find the Chinese tags and categories they translate.
        terms = db.all(
            "SELECT term FROM term_translations WHERE en != '' AND LOWER(en) LIKE ? LIMIT 20", (f"%{word}%",)
        )
        likes = [f"%{term}%" for term in dict.fromkeys([word, *(row["term"].lower() for row in terms)])]
        matches = " OR ".join(f"LOWER({field}) LIKE ?" for _ in likes for field in SEARCH_FIELDS)
        scores.append(f"CASE WHEN {matches} THEN 1 ELSE 0 END")
        score_params += [like for like in likes for _ in SEARCH_FIELDS]

    score = " + ".join(scores)
    if scores:
        clauses.append(f"({score}) > 0")
        params += score_params
    where = " AND ".join(clauses)
    total = int(db.scalar(f"SELECT COUNT(*) AS n FROM assets WHERE {where}", params) or 0)
    pages = max(1, -(-total // PAGE_SIZE))
    page = max(1, min(page, pages))
    order = f"({score}) DESC, id DESC" if scores else "id DESC"
    rows = db.all(
        f"SELECT * FROM assets WHERE {where} ORDER BY {order} LIMIT {PAGE_SIZE} OFFSET {(page - 1) * PAGE_SIZE}",
        params + score_params,
    )
    return rows, {"page": page, "pages": pages, "total": total}


def model_rows(ids) -> list[dict]:
    """The requested models in the given order; fails if one does not exist."""
    try:
        wanted = list(dict.fromkeys(int(i) for i in ids))
    except (TypeError, ValueError):
        raise ApiError("参数无效")
    if not 1 <= len(wanted) <= MAX_VIEW:
        raise ApiError(f"一次请指定 1 到 {MAX_VIEW} 个模型")
    rows = get_db().all(
        f"SELECT * FROM assets WHERE {HAS_MODEL} AND id IN ({', '.join('?' for _ in wanted)})", wanted
    )
    found = {row["id"]: row for row in rows}
    missing = [str(i) for i in wanted if i not in found]
    if missing:
        raise ApiError(f"模型不存在：{', '.join(missing)}", 404)
    return [found[i] for i in wanted]


def library_overview() -> dict:
    db = get_db()
    tags: Counter = Counter()
    categories: Counter = Counter()
    rows = db.all(f"SELECT tags, category FROM assets WHERE {HAS_MODEL}")
    for row in rows:
        tags.update(set(split_tags(row["tags"])))
        if row["category"]:
            categories[row["category"]] += 1
    english = {row["term"]: row["en"] for row in db.all("SELECT term, en FROM term_translations WHERE en != ''")}

    def counted(counter: Counter) -> list[dict]:
        items = []
        for name, count in counter.most_common():
            item = {"name": name, "count": count}
            if english.get(name, name) != name:
                item["en"] = english[name]
            items.append(item)
        return items

    return {
        "total_models": len(rows),
        "untagged_models": sum(1 for row in rows if not split_tags(row["tags"])),
        "tags": counted(tags),
        "categories": counted(categories),
        "projects": [{"id": p["id"], "name": p["name"], "description": p["description"]} for p in project_rows()],
    }


def model_download(asset_id, version: str = "optimized") -> dict:
    """A temporary direct link to the GLB. Optimized falls back to the original when there is none."""
    if version not in ("optimized", "original"):
        raise ApiError("version 只能是 optimized 或 original")
    row = model_rows([asset_id])[0]
    optimized = version == "optimized" and bool(row["glb_opt_key"])
    filename = row["glb_name"] or f"asset-{row['id']}.glb"
    if optimized:
        base = filename[:-4] if filename.lower().endswith(".glb") else filename
        filename = f"{base}-optimized.glb"
    key = row["glb_opt_key"] if optimized else row["glb_key"]
    try:
        url = absolute(storage.download_url(storage_cfg(), key, filename))
    except storage.StorageError as error:
        raise ApiError(str(error)) from error
    log_action("asset.download", f"asset:{row['id']}", f"{row['name']}{' (优化版)' if optimized else ''}")
    return {
        "id": row["id"],
        "name": row["name"],
        "version": "optimized" if optimized else "original",
        "filename": filename,
        "bytes": int((row["glb_opt_size"] if optimized else row["glb_size"]) or 0),
        "url": url,
    }


# ------------------------------------------------------------------ pictures

SHEET_COLUMNS = 6
TILE = 240
LABEL = 26
VIEW_TILE = 640
CACHE_LIMIT = 600

_tiles: dict[str, bytes] = {}  # storage key -> small JPEG; stored files never change in place
_tiles_lock = threading.Lock()


def _open_fitted(cfg: dict, key: str | None, size: int):
    """The stored picture on white, at most size×size, or None if it cannot be read."""
    from PIL import Image, ImageOps

    if not key:
        return None
    try:
        with Image.open(io.BytesIO(storage.read_bytes(cfg, key))) as source:
            source.draft("RGB", (size * 2, size * 2))
            image = ImageOps.exif_transpose(source).convert("RGBA")
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
    except Exception:  # one broken picture must not fail the whole sheet
        return None
    canvas = Image.new("RGB", image.size, "white")
    canvas.paste(image, mask=image.getchannel("A"))
    return canvas


def _jpeg(image) -> bytes:
    output = io.BytesIO()
    image.save(output, "JPEG", quality=85)
    return output.getvalue()


def _tile(cfg: dict, row: dict) -> bytes | None:
    """The rendered model, or the reference photo when there is no render."""
    for key in (row["screenshot_key"], row["photo_key"]):
        with _tiles_lock:
            data = _tiles.get(key)
        if data:
            return data
        image = _open_fitted(cfg, key, TILE)
        if image is None:
            continue
        data = _jpeg(image)
        with _tiles_lock:
            if len(_tiles) >= CACHE_LIMIT:
                _tiles.clear()
            _tiles[key] = data
        return data
    return None


def _paste_centered(sheet, image, x: int, y: int, size: int) -> None:
    sheet.paste(image, (x + (size - image.width) // 2, y + (size - image.height) // 2))


def contact_sheet(rows: list[dict]) -> bytes:
    """One JPEG with every model's picture, each labelled with its ID."""
    from PIL import Image, ImageDraw, ImageFont

    cfg = storage_cfg()
    with ThreadPoolExecutor(max_workers=8) as pool:
        tiles = list(pool.map(lambda row: _tile(cfg, row), rows))
    columns = min(SHEET_COLUMNS, len(rows))
    width, height = TILE + 8, TILE + LABEL + 8
    sheet = Image.new("RGB", (columns * width, -(-len(rows) // columns) * height), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=20)
    for index, (row, tile) in enumerate(zip(rows, tiles)):
        x, y = index % columns * width, index // columns * height
        draw.rectangle((x, y, x + width - 1, y + height - 1), outline="#b8b8b8")
        draw.rectangle((x, y, x + width - 1, y + LABEL), fill="#111111")
        draw.text((x + 8, y + 1), f"ID {row['id']}", fill="white", font=font)
        if tile:
            _paste_centered(sheet, Image.open(io.BytesIO(tile)), x + 4, y + LABEL + 4, TILE)
        else:
            draw.text((x + 80, y + 130), "no image", fill="#666666", font=font)
    return _jpeg(sheet)


def model_picture(row: dict) -> bytes:
    """Reference photo (left) and rendered model (right) of one asset, large enough to compare details."""
    from PIL import Image, ImageDraw, ImageFont

    cfg = storage_cfg()
    parts = [
        (label, _open_fitted(cfg, row[key], VIEW_TILE))
        for label, key in (("photo", "photo_key"), ("render", "screenshot_key"))
    ]
    parts = [part for part in parts if part[1] is not None] or [("no image", None)]
    sheet = Image.new("RGB", (len(parts) * (VIEW_TILE + 8), VIEW_TILE + LABEL + 8), "white")
    draw = ImageDraw.Draw(sheet)
    draw.rectangle((0, 0, sheet.width, LABEL), fill="#111111")
    font = ImageFont.load_default(size=20)
    for index, (label, image) in enumerate(parts):
        x = index * (VIEW_TILE + 8)
        draw.text((x + 8, 1), f"ID {row['id']} - {label}", fill="white", font=font)
        if image is not None:
            _paste_centered(sheet, image, x + 4, LABEL + 4, VIEW_TILE)
    return _jpeg(sheet)


# ------------------------------------------------------------------ REST routes

def _search_args() -> tuple:
    return request.args.get("query"), request.args.get("project_id"), request.args.get("page")


def _image_response(data: bytes) -> Response:
    return Response(data, mimetype="image/jpeg")


@bp.get("/ai/library")
@login_required
def rest_library():
    return jsonify(library_overview())


@bp.get("/ai/models")
@login_required
def rest_models():
    rows, paging = search_rows(*_search_args())
    projects = project_names(get_db())
    return jsonify({**paging, "models": [model_info(row, projects, urls=True) for row in rows]})


@bp.get("/ai/models/sheet")
@login_required
def rest_sheet():
    rows, _paging = search_rows(*_search_args())
    if not rows:
        raise ApiError("没有找到模型", 404)
    return _image_response(contact_sheet(rows))


@bp.get("/ai/models/<int:asset_id>")
@login_required
def rest_model(asset_id: int):
    return jsonify(model_info(model_rows([asset_id])[0], project_names(get_db()), urls=True))


@bp.get("/ai/models/<int:asset_id>/image")
@login_required
def rest_model_image(asset_id: int):
    return _image_response(model_picture(model_rows([asset_id])[0]))


@bp.get("/ai/models/<int:asset_id>/download")
@login_required
def rest_download(asset_id: int):
    info = model_download(asset_id, request.args.get("version") or "optimized")
    if request.args.get("redirect") == "1":
        return redirect(info["url"], code=302)
    return jsonify(info)


@bp.get("/ai/openapi.json")
def openapi():
    """Public on purpose: AI platforms import this description before they have a key. It holds no data."""

    def operation(name: str, summary: str, params=(), *, image: bool = False) -> dict:
        if image:
            content = {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}}
        else:
            content = {"application/json": {"schema": {"type": "object", "properties": {}}}}
        return {
            "get": {
                "operationId": name,
                "summary": summary,
                "parameters": list(params),
                "responses": {"200": {"description": "OK", "content": content}},
            }
        }

    def post(name: str, summary: str, properties: dict | None = None, required: tuple = ()) -> dict:
        operation_body = {
            "operationId": name,
            "summary": summary + " (needs an API key with the produce scope)",
            "parameters": [task_id],
            "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": {"type": "object"}}}}},
        }
        if properties:
            operation_body["requestBody"] = {
                "required": bool(required),
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "properties": properties, "required": list(required)}
                    }
                },
            }
        return {"post": operation_body}

    def query(name: str, description: str, kind: str = "string", **extra) -> dict:
        return {"name": name, "in": "query", "description": description, "schema": {"type": kind, **extra}}

    search = (
        query(
            "query",
            "Words separated by spaces, Chinese or English. A model matching any word is returned, "
            "best matches first. Leave empty to list every model.",
        ),
        query("project_id", "Only models of this project space.", "integer"),
        query("page", f"Page number, {PAGE_SIZE} models per page.", "integer", minimum=1),
    )
    model_id = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
    task_id = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}, "description": "Task (asset) ID"}
    task_list = (
        query("project_id", "Only tasks of this project space.", "integer"),
        query("page", "Page number, 24 tasks per page.", "integer", minimum=1),
        query("include_claimed", "1 also lists tasks another AI is working on.", enum=["1"]),
        query("include_failed", "1 also lists tasks marked as failed for good.", enum=["1"]),
    )
    download = (
        model_id,
        query("version", "optimized (default) has fewer triangles; the original is returned when there is none.",
              enum=["optimized", "original"]),
        query("redirect", "1 redirects straight to the GLB file.", enum=["1"]),
    )
    return jsonify(
        {
            "openapi": "3.1.0",
            "info": {
                "title": "POLYMODEL-Vault AI API",
                "version": "1.0.0",
                "description": "Find a 3D model by comparing pictures: read the library tags, search, look at the "
                "contact sheet, compare the best candidates at full size, then get the GLB download link.",
            },
            "servers": [{"url": base_url()}],
            "components": {"securitySchemes": {"apiKey": {"type": "http", "scheme": "bearer"}}},
            "security": [{"apiKey": []}],
            "paths": {
                "/api/ai/library": operation("getLibrary", "Tags, categories and project spaces with model counts"),
                "/api/ai/models": operation("searchModels", "Search models (JSON with picture links)", search),
                "/api/ai/models/sheet": operation(
                    "getContactSheet",
                    "Same search as one picture in which each model is labelled with its ID",
                    search,
                    image=True,
                ),
                "/api/ai/models/{id}": operation("getModel", "Details of one model", (model_id,)),
                "/api/ai/models/{id}/image": operation(
                    "getModelImage", "Reference photo and render of one model side by side", (model_id,), image=True
                ),
                "/api/ai/models/{id}/download": operation(
                    "getDownloadLink", "Temporary download link of the GLB file", download
                ),
                "/api/ai/tasks": operation(
                    "listPendingTasks", "Pending assets that still need a model (needs the produce scope)", task_list
                ),
                "/api/ai/tasks/{id}": operation(
                    "getTaskDetail", "Reference photo link, name and requirements of one task (produce scope)", (task_id,)
                ),
                "/api/ai/tasks/{id}/claim": post("claimTask", "Claim the task for 2 hours; claim again to renew"),
                "/api/ai/tasks/{id}/uploads": post(
                    "getUploadForm",
                    "Signed form to upload the GLB or the enhanced image; send it as multipart/form-data, file last",
                    {"kind": {"type": "string", "enum": ["glb", "enhanced"]}, "filename": {"type": "string"}},
                    ("kind", "filename"),
                ),
                "/api/ai/tasks/{id}/complete": post(
                    "completeTask",
                    "Save the uploaded files to the asset and mark it 已完成",
                    {"ai_tool": {"type": "string", "description": "Tool or model that made the GLB"}},
                ),
                "/api/ai/tasks/{id}/error": post(
                    "reportTaskError",
                    "Record why the task failed and release it",
                    {"reason": {"type": "string"}, "retryable": {"type": "boolean", "default": True}},
                    ("reason",),
                ),
            },
        }
    )
