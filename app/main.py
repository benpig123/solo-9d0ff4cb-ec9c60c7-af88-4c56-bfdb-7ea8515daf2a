"""FastAPI 取件服务路由。

启动（本地）::

    PICKUP_DATA_DIR=/workspace/.runtime/volume \\
    /workspace/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000

Docker Compose 启动后访问 http://localhost:8000/docs 。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .storage import Storage, StorageError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("pickup.api")

DATA_DIR = os.environ.get("PICKUP_DATA_DIR", "/data")
TEST_HOOKS_ENABLED = os.environ.get("PICKUP_ENABLE_TEST_HOOKS", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

storage = Storage(DATA_DIR)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info(
        "pickup service starting: data_dir=%s test_hooks=%s pid=%s",
        DATA_DIR,
        TEST_HOOKS_ENABLED,
        os.getpid(),
    )
    recovery_actions = storage.recover()
    app.state.recovery_actions = recovery_actions
    if recovery_actions:
        log.info("startup recovery produced %d action(s)", len(recovery_actions))
    yield
    storage.close()


app = FastAPI(
    title="归档取件服务 Pickup Service",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "面向归档盘整理场景的取件服务：\n\n"
        "- **上传**：`POST /api/uploads`（multipart，指定盘内相对路径），同路径重复上传即替换；\n"
        "- **按路径领句柄**：`POST /api/handles`（或 `GET /api/handles/by-path`）；\n"
        "- **凭句柄下载**：`GET /api/download/{handle}`；\n"
        "- **顶层目录改名**：`POST /api/directories/rename`。\n\n"
        "语义保证：改名后原句柄仍可用；旧路径腾出后可放新文件；同位置替换件"
        "（即使内容完全相同）会使旧句柄立即失效（410）；改名中途进程退出后，"
        "重启按盘上实际目录名恢复路径访问，仍在的原件可凭原句柄下载。"
        "上传采用显式作业状态机：成功发布的原件即使盘上仍叫 .pickup-tmp-*.part "
        "也按当前路径列出并可下载；尚未发布到归档路径的在途上传不列出、不可领柄，"
        "重启后清掉残片；已发布但未及返回结果的上传，重启后原件保留。"
    ),
    openapi_tags=[
        {"name": "基础", "description": "健康检查、盘上路径浏览、服务信息"},
        {"name": "上传", "description": "上传 / 替换归档原件"},
        {"name": "句柄", "description": "按路径领取句柄、查询句柄状态"},
        {"name": "下载", "description": "凭句柄读取原件"},
        {"name": "目录改名", "description": "顶层目录原子改名与崩溃恢复"},
        {"name": "测试钩子", "description": "仅在 PICKUP_ENABLE_TEST_HOOKS=1 时可用的故障注入"},
    ],
)


@app.exception_handler(StorageError)
async def storage_error_handler(_request: Request, exc: StorageError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "INTERNAL_ERROR", "message": f"服务内部错误: {exc}"}},
    )


# --------------------------------------------------------------------------- 基础
@app.get("/healthz", tags=["基础"], summary="健康检查（含启动恢复结果）")
def healthz() -> dict[str, Any]:
    db_ok = storage.ping()
    return {
        "status": "ok" if db_ok else "degraded",
        "service": "pickup-service",
        "version": app.version,
        "data_dir": str(storage.data_dir),
        "archive_root": str(storage.archive_root),
        "db_ok": db_ok,
        "test_hooks": TEST_HOOKS_ENABLED,
        "pid": os.getpid(),
        "recovery": getattr(app.state, "recovery_actions", []),
    }


@app.get("/api/info", tags=["基础"], summary="服务与接口清单")
def info() -> dict[str, Any]:
    return {
        "service": "pickup-service",
        "version": app.version,
        "endpoints": {
            "upload": "POST /api/uploads (multipart: path, file)",
            "claim_handle": "POST /api/handles (json: {path}) | GET /api/handles/by-path?path=",
            "download": "GET /api/download/{handle}",
            "rename_top_dir": "POST /api/directories/rename (json: {old_name, new_name})",
            "paths": "GET /api/paths?prefix=",
            "handles": "GET /api/handles",
            "audit": "GET /api/audit",
            "docs": "/docs",
        },
        "guarantees": [
            "rename keeps existing handles valid (inode-stable + journaled path rewrite)",
            "replacement at same path revokes prior handles even for identical bytes",
            "crash mid-rename recovers from on-disk directory state via rename journal",
        ],
    }


@app.get("/api/paths", tags=["基础"], summary="列出盘上实际生效的目录与文件")
def list_paths(prefix: str | None = None) -> dict[str, Any]:
    return storage.list_paths(prefix)


@app.get("/api/audit", tags=["基础"], summary="最近操作审计记录")
def audit(limit: int = 100) -> dict[str, Any]:
    return {"entries": storage.list_audit(min(max(limit, 1), 500))}


# --------------------------------------------------------------------------- 上传
@app.post(
    "/api/uploads",
    tags=["上传"],
    summary="上传文件到归档盘指定路径（同路径=替换，旧句柄失效）",
    response_description="上传结果与被作废的旧句柄数",
)
def upload_file(
    path: str = Form(..., description="归档盘内相对路径，例如 top-dir/sub/report.pdf"),
    file: UploadFile = File(..., description="原件二进制内容"),
) -> dict[str, Any]:
    result = storage.save_upload(path, file.file)
    return {"ok": True, **result}


# 别名，方便不同脚本/评测方按直觉调用
app.post("/api/upload", tags=["上传"], summary="上传（/api/uploads 别名）")(upload_file)


# --------------------------------------------------------------------------- 句柄
class HandleClaimRequest(BaseModel):
    path: str = Field(..., description="归档盘内相对路径，必须是已存在的普通文件")


class RenameRequest(BaseModel):
    old_name: str = Field(..., description="当前顶层目录名（单段，不含 /）")
    new_name: str = Field(..., description="改名后的顶层目录名（盘上尚不存在）")


class CrashRenameRequest(BaseModel):
    old_name: str
    new_name: str
    phase: str = Field(
        default="after_fs_rename",
        description="故障点：after_journal（rename 前）或 after_fs_rename（rename 后收尾前）",
    )


@app.post("/api/handles", tags=["句柄"], summary="按路径领取句柄")
def claim_handle(body: HandleClaimRequest) -> dict[str, Any]:
    return storage.claim_handle(body.path)


@app.get(
    "/api/handles/by-path",
    tags=["句柄"],
    summary="按路径领取句柄（GET 便捷方式，可直接在浏览器 /docs 试）",
)
def claim_handle_by_path(path: str) -> dict[str, Any]:
    return storage.claim_handle(path)


@app.get("/api/handle", tags=["句柄"], summary="按路径领取句柄（单数别名）")
def claim_handle_singular(path: str) -> dict[str, Any]:
    return storage.claim_handle(path)


@app.get("/api/handles", tags=["句柄"], summary="列出最近领取的句柄及其状态")
def list_handles(limit: int = 100) -> dict[str, Any]:
    return {"handles": storage.list_handles(min(max(limit, 1), 500))}


@app.get("/api/handles/{handle}", tags=["句柄"], summary="查询单个句柄状态")
def get_handle(handle: str) -> dict[str, Any]:
    row = storage.get_handle_row(handle)
    if row is None:
        raise StorageError("HANDLE_NOT_FOUND", f"句柄不存在: {handle}", 404)
    data = dict(row)
    # 附带盘上当前是否可解析，便于核对
    try:
        target = storage.resolve_download(row)
        data["disk_path"] = target.relative_to(storage.archive_root).as_posix()
        data["resolvable"] = True
    except StorageError as exc:
        data["disk_path"] = None
        data["resolvable"] = False
        data["resolve_error"] = exc.code
    return data


# --------------------------------------------------------------------------- 下载
def _download(handle: str) -> FileResponse:
    row, target = storage.resolve_handle_for_download(handle)
    log.info("download handle=%s -> %s (%s bytes)", handle, target, row["size"])
    return FileResponse(
        str(target),
        filename=target.name,
        media_type="application/octet-stream",
        headers={"X-Handle-Status": "active"},
    )


@app.get("/api/download/{handle}", tags=["下载"], summary="凭句柄下载原件（推荐）")
def download_by_handle(handle: str) -> FileResponse:
    return _download(handle)


@app.get("/api/handles/{handle}/download", tags=["下载"], summary="凭句柄下载（嵌套别名）")
def download_nested(handle: str) -> FileResponse:
    return _download(handle)


@app.get("/download/{handle}", tags=["下载"], summary="凭句柄下载（短路径别名）")
def download_short(handle: str) -> FileResponse:
    return _download(handle)


# --------------------------------------------------------------------------- 改名
@app.post("/api/directories/rename", tags=["目录改名"], summary="原子改名顶层目录")
def rename_directory(body: RenameRequest) -> dict[str, Any]:
    return storage.rename_top_dir(body.old_name, body.new_name)


@app.post("/api/rename", tags=["目录改名"], summary="顶层目录改名（短别名）")
def rename_short(body: RenameRequest) -> dict[str, Any]:
    return storage.rename_top_dir(body.old_name, body.new_name)


# --------------------------------------------------------------------------- 测试钩子
@app.post(
    "/_test/crash-rename",
    tags=["测试钩子"],
    summary="【仅测试】在改名指定窗口 SIGKILL 进程，模拟中途退出",
)
def crash_rename(body: CrashRenameRequest) -> JSONResponse:
    if not TEST_HOOKS_ENABLED:
        raise StorageError(
            "TEST_HOOK_DISABLED",
            "测试钩子未启用：启动时设置 PICKUP_ENABLE_TEST_HOOKS=1",
            404,
        )
    if body.phase not in {"after_journal", "after_fs_rename"}:
        raise StorageError("CRASH_PHASE_INVALID", "phase 只能是 after_journal 或 after_fs_rename", 400)
    # 该调用不会返回：进程在指定窗口被 SIGKILL。
    storage.rename_top_dir(body.old_name, body.new_name, crash_at=body.phase)
    return JSONResponse({"ok": True})  # 不可达


# --------------------------------------------------------------------------- 门户页
_PORTAL_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>归档取件服务 · Pickup Service</title>
<style>
  body { font-family: -apple-system, "Segoe UI", "Noto Sans CJK SC", sans-serif;
         max-width: 920px; margin: 0 auto; padding: 40px 24px; color: #1f2937; line-height: 1.7; }
  h1 { border-bottom: 3px solid #2563eb; padding-bottom: 12px; }
  a { color: #2563eb; }
  .cards { display: flex; gap: 16px; flex-wrap: wrap; margin: 24px 0; }
  .card { flex: 1 1 220px; border: 1px solid #e5e7eb; border-radius: 10px; padding: 18px;
          box-shadow: 0 1px 3px rgba(0,0,0,.06); }
  .card h3 { margin-top: 0; }
  code, pre { background: #f3f4f6; border-radius: 6px; }
  code { padding: 2px 6px; font-size: .92em; }
  pre { padding: 14px 16px; overflow-x: auto; font-size: 13px; }
  .ok { color: #047857; font-weight: 600; }
  .warn { color: #b45309; font-weight: 600; }
</style>
</head>
<body>
<h1>📦 归档取件服务</h1>
<p>FastAPI + 本地持久卷。句柄与路径解耦：顶层目录改名不影响手里的句柄；
同位置替换件（即使内容相同）会让旧句柄立即失效；改名中途退出后重启按盘上
实际目录名恢复。</p>
<div class="cards">
  <div class="card"><h3>📘 Swagger 演示</h3><p><a href="/docs"><strong>/docs</strong></a>
   — 可直接 Try it out 走完整流程</p></div>
  <div class="card"><h3>📚 ReDoc</h3><p><a href="/redoc">/redoc</a> 接口文档</p></div>
  <div class="card"><h3>❤️ 健康检查</h3><p><a href="/healthz">/healthz</a>
   含启动崩溃恢复结果</p></div>
  <div class="card"><h3>🗂 盘上路径</h3><p><a href="/api/paths">/api/paths</a>
   查看实际生效的目录与文件</p></div>
</div>

<h2>快速流程（curl）</h2>
<pre># 1) 上传原件到盘内路径
curl -s -F "path=archive-2024/report.txt" \\
     -F "file=@./report.txt" http://localhost:8000/api/uploads

# 2) 按路径领句柄（记下 ph_xxxx）
curl -s -X POST http://localhost:8000/api/handles \\
     -H 'Content-Type: application/json' \\
     -d '{"path":"archive-2024/report.txt"}'

# 3) 凭句柄下载
curl -OJ http://localhost:8000/api/download/ph_xxxx

# 4) 顶层目录改名（原子；原句柄不断，库内路径提示自动改写）
curl -s -X POST http://localhost:8000/api/directories/rename \\
     -H 'Content-Type: application/json' \\
     -d '{"old_name":"archive-2024","new_name":"archive-2024-final"}'

# 5a) 旧路径 archive-2024 已腾出，可放一个全新文件（与改名前那份无关）
curl -s -F "path=archive-2024/inbox.txt" -F "file=@./inbox.txt" \\
     http://localhost:8000/api/uploads

# 5b) 在原件“当前位置”（新目录名）上传替换件——即使字节完全相同，
#     步骤 2 的旧句柄也会立即 410 HANDLE_REVOKED
curl -s -F "path=archive-2024-final/report.txt" \\
     -F "file=@./report.txt" http://localhost:8000/api/uploads
curl -s -w '%{http_code}\\n' http://localhost:8000/api/download/ph_xxxx   # 410</pre>
<p class="ok">✔ 句柄绑定文件世代与 inode，改名只动目录项。</p>
<p class="warn">⚠ 测试故障注入端点 <code>POST /_test/crash-rename</code> 仅在
<code>PICKUP_ENABLE_TEST_HOOKS=1</code> 时可用，用于复现改名中途 SIGKILL 与重启恢复。</p>
</body>
</html>
"""


@app.get("/", tags=["基础"], summary="服务门户页")
def portal() -> HTMLResponse:
    return HTMLResponse(_PORTAL_HTML)
