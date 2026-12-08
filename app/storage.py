"""持久化存储层。

磁盘布局（``PICKUP_DATA_DIR`` 指向本地持久卷，容器内默认 ``/data``）::

    $DATA_DIR/
      archive/                 # 归档盘本体：真实顶层目录，改名单元就是这里的一级目录
        <top-dir>/<...>/<file> # 原件始终是盘上的真实文件
      state/
        pickup.db              # SQLite：句柄、改名日志、审计

设计要点
--------
1. 路径访问以盘上真实目录树为唯一事实来源：``GET /api/paths`` 与按路径领句柄
   都直接扫描/解析 ``archive/``，不依赖数据库里的路径缓存。
2. 句柄是不透明随机令牌，绑定一次“领取时的文件身份”（相对路径 + inode）。
   顶层目录改名只是一次原子的 ``rename(2)``，文件 inode 不变，因此原句柄
   仍可经 inode 回扫定位原件；改名事务的最后一步会把句柄里的路径提示批量改写。
3. 同路径上传替换件时，无论内容是否相同，都先把该路径上所有 active 句柄
   置为 ``revoked/replaced``，再用同目录临时文件 + ``os.replace`` 原子换件，
   保证旧句柄必然报失效（410），且新件是新 inode、新一次上传世代。
4. 改名采用“先写 journal(prepared) → 原子 rename → 事务收尾”的顺序。
   进程在任意窗口退出后，启动时 ``recover()`` 按盘上实际生效的目录名决策：
   新名在、旧名不在 → 改名已生效，补做句柄路径收尾；旧名在、新名不在 →
   改名未落盘，journal 置 aborted；两者状态歧义则置 ambiguous 并记录。
5. 临时文件名（``.pickup-tmp-*.part``）只是**命名约定，不是状态**：一次上传
   成功换件后，原件在盘上的名字完全可能仍带此前缀/后缀。因此“在途上传”由
   ``upload_jobs`` 表显式登记，路径扫描与 inode 回扫只跳过未确认的在途作业，
   绝不按文件名过滤。启动恢复凭 upload_jobs（新卷）与 audit 成功记录（旧卷）
   区分“已确认的原件”与“尚未发布的残片”：前者按当前路径列出、保留可下载，
   后者一律清除。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import secrets
import signal
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO

log = logging.getLogger("pickup.storage")

HANDLE_PREFIX = "ph_"
TEMP_PREFIX = ".pickup-tmp-"
TEMP_SUFFIX = ".part"

ACTIVE = "active"
REVOKED = "revoked"

JOURNAL_PREPARED = "prepared"
JOURNAL_DONE = "done"
JOURNAL_ABORTED = "aborted"
JOURNAL_AMBIGUOUS = "ambiguous"
JOURNAL_FAILED = "failed"

# 上传作业状态：streaming=临时文件在途（尚未发布到归档路径）；
# committed=已 os.replace 到目标路径、上传成功（行保留为成功凭据，直至被
# 同路径的下一次作业取代或被启动恢复结算后清理）。
JOB_STREAMING = "streaming"
JOB_COMMITTED = "committed"


class StorageError(Exception):
    """业务错误，由 API 层转成 JSON 错误响应。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def utc_now_iso() -> str:
    """UTC 时间戳（秒 + 毫秒），仅用于审计展示。"""
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


def normalize_relpath(rel: str) -> str:
    """把 API 传入的路径归一化为 archive 根内的 POSIX 相对路径。

    拒绝绝对路径、NUL、``..`` 逃逸；折叠重复的 ``/`` 与 ``.`` 段。
    """
    if not isinstance(rel, str) or not rel.strip():
        raise StorageError("PATH_INVALID", "path 不能为空", 422)
    if "\x00" in rel:
        raise StorageError("PATH_INVALID", "path 含非法字符 NUL", 400)
    if rel.startswith("/"):
        raise StorageError("PATH_ABSOLUTE", "path 必须是归档盘内的相对路径", 400)
    if "\\" in rel:
        # 本服务以 POSIX 路径为契约；反斜杠不是分隔符，明确拒绝以免歧义。
        raise StorageError("PATH_INVALID", "path 请使用 POSIX 风格的 / 分隔符", 400)
    normalized = posixpath.normpath(rel)
    if normalized in (".", "") or normalized == ".." or normalized.startswith("../"):
        raise StorageError("PATH_ESCAPE", "path 不允许逃逸归档根目录", 400)
    return normalized


def validate_top_name(name: str) -> str:
    """校验顶层目录名（改名的 old_name/new_name 都必须是单段目录名）。"""
    if not isinstance(name, str) or not name:
        raise StorageError("TOP_NAME_INVALID", "顶层目录名不能为空", 422)
    if "\x00" in name or "/" in name or "\\" in name:
        raise StorageError("TOP_NAME_INVALID", "顶层目录名不能包含 / 或 NUL", 400)
    if name in (".", ".."):
        raise StorageError("TOP_NAME_INVALID", "顶层目录名不能是 . 或 ..", 400)
    if len(name.encode("utf-8")) > 255:
        raise StorageError("TOP_NAME_INVALID", "顶层目录名过长（UTF-8 最多 255 字节）", 400)
    return name


class Storage:
    """封装持久卷上的全部状态与操作。线程安全（同一连接 + 锁串行化）。"""

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.data_dir = Path(data_dir)
        self.archive_root = (self.data_dir / "archive").resolve()
        self.state_dir = self.data_dir / "state"
        self.db_path = self.state_dir / "pickup.db"
        self.archive_root.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        # autocommit 模式；需要原子性的多语句单元显式 BEGIN IMMEDIATE。
        self._db = sqlite3.connect(
            str(self.db_path), check_same_thread=False, isolation_level=None
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        log.info("storage ready: data_dir=%s archive_root=%s db=%s",
                 self.data_dir, self.archive_root, self.db_path)

    # ------------------------------------------------------------------ schema
    def _init_schema(self) -> None:
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS handles (
                    handle     TEXT PRIMARY KEY,
                    path       TEXT NOT NULL,
                    ino        INTEGER NOT NULL,
                    size       INTEGER NOT NULL DEFAULT 0,
                    status     TEXT NOT NULL DEFAULT 'active',
                    reason     TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_handles_path   ON handles(path);
                CREATE INDEX IF NOT EXISTS idx_handles_status ON handles(status);

                CREATE TABLE IF NOT EXISTS rename_journal (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    old_name     TEXT NOT NULL,
                    new_name     TEXT NOT NULL,
                    state        TEXT NOT NULL,
                    created_at   TEXT NOT NULL,
                    finalized_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_journal_state ON rename_journal(state);

                CREATE TABLE IF NOT EXISTS upload_jobs (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    tmp_rel      TEXT NOT NULL,
                    target_rel   TEXT NOT NULL,
                    state        TEXT NOT NULL,
                    created_at   TEXT NOT NULL,
                    updated_at   TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_upload_jobs_state ON upload_jobs(state);
                CREATE INDEX IF NOT EXISTS idx_upload_jobs_tmp   ON upload_jobs(tmp_rel);

                CREATE TABLE IF NOT EXISTS audit (
                    id      INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts      TEXT NOT NULL,
                    action  TEXT NOT NULL,
                    detail  TEXT
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def ping(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1").fetchone() is not None

    def audit(self, action: str, **detail: Any) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO audit(ts, action, detail) VALUES(?, ?, ?)",
                (utc_now_iso(), action, json.dumps(detail, ensure_ascii=False, default=str)),
            )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, ts, action, detail FROM audit ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ paths
    def resolve_path(self, rel: str) -> tuple[str, Path]:
        """归一化相对路径并确保解析结果仍在 archive 根内。"""
        rel_norm = normalize_relpath(rel)
        target = (self.archive_root / rel_norm).resolve(strict=False)
        if target != self.archive_root and not target.is_relative_to(self.archive_root):
            raise StorageError("PATH_ESCAPE", f"路径越界: {rel}", 400)
        return rel_norm, target

    def list_paths(self, prefix: str | None = None) -> dict[str, Any]:
        prefix_norm = None
        if prefix:
            prefix_norm = normalize_relpath(prefix).rstrip("/")

        top_dirs: list[str] = []
        for child in self.archive_root.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                top_dirs.append(child.name)
        top_dirs = sorted(top_dirs)

        # 只排除“尚未发布到归档路径”的在途上传临时文件。注意：不能按文件名
        # 前缀/后缀排除——成功上传的原件在盘上完全可能仍叫 .pickup-tmp-*.part，
        # 那种文件是已确认的原件，必须照常列出。
        in_flight = self._in_flight_temp_rels()

        files: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(self.archive_root):
            dirnames.sort()
            filenames.sort()
            for name in filenames:
                p = Path(dirpath) / name
                rel = p.relative_to(self.archive_root).as_posix()
                if rel in in_flight:
                    continue  # 上传中的临时分片不计入盘上路径
                try:
                    st = p.stat()
                except OSError:
                    continue
                if prefix_norm and rel != prefix_norm and not rel.startswith(prefix_norm + "/"):
                    continue
                files.append(
                    {
                        "path": rel,
                        "top_dir": rel.split("/", 1)[0] if "/" in rel else None,
                        "size": st.st_size,
                        "mtime": int(st.st_mtime),
                    }
                )
        return {
            "archive_root": str(self.archive_root),
            "top_dirs": top_dirs,
            "file_count": len(files),
            "files": files,
        }

    def _in_flight_temp_rels(self) -> set[str]:
        """返回所有未确认（streaming）上传作业的临时文件相对路径集合。"""
        with self._lock:
            rows = self._db.execute(
                "SELECT tmp_rel FROM upload_jobs WHERE state = ?", (JOB_STREAMING,)
            ).fetchall()
        return {r["tmp_rel"] for r in rows}

    def _is_in_flight(self, rel_norm: str) -> bool:
        """该相对路径是否属于尚未发布的在途上传临时文件。"""
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM upload_jobs WHERE state = ? AND tmp_rel = ? LIMIT 1",
                (JOB_STREAMING, rel_norm),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------ upload
    def save_upload(self, rel: str, stream: BinaryIO) -> dict[str, Any]:
        """把上传流原子落到 ``archive/<rel>``；同路径已有文件则先作废旧句柄再换件。

        作业状态机（``upload_jobs`` 表）：

        1. 建临时文件前先登记 ``streaming`` 作业（tmp 相对路径 + 目标相对路径），
           该临时文件随即被路径扫描与 inode 回扫排除，不可被列出或领取句柄；
        2. 流式写盘 + fsync；同路径换件前先作废旧句柄；``os.replace`` 原子发布；
        3. 发布成功后把作业置 ``committed``——这是“上传成功”的持久凭据。
           进程在任何窗口退出，启动 ``recover()`` 都能据盘上事实结算：
           目标文件已在 → 补记 committed 并保留；只有临时残片 → 清除。
        """
        rel_norm, target = self.resolve_path(rel)
        if target.exists() and not target.is_file():
            raise StorageError(
                "PATH_NOT_FILE", f"目标路径已存在且不是普通文件: {rel_norm}", 409
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f"{TEMP_PREFIX}{uuid.uuid4().hex}{TEMP_SUFFIX}"
        tmp_rel = tmp.relative_to(self.archive_root).as_posix()
        now = utc_now_iso()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO upload_jobs(tmp_rel, target_rel, state, created_at) "
                "VALUES (?, ?, ?, ?)",
                (tmp_rel, rel_norm, JOB_STREAMING, now),
            )
            job_id = int(cur.lastrowid)
            self._db.commit()

        sha = hashlib.sha256()
        size = 0
        try:
            with open(tmp, "wb") as out:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    sha.update(chunk)
                    size += len(chunk)
                out.flush()
                os.fsync(out.fileno())

            replaced = target.is_file()
            revoked = 0
            if replaced:
                # 关键语义：换件前先把该路径当前所有 active 句柄作废。
                # 与内容是否相同无关——每次上传都是新的文件世代。
                revoked = self._revoke_path(rel_norm, reason="replaced_at_same_path")

            os.replace(tmp, target)  # 同目录 → 同文件系统，原子替换（新 inode）
            self._fsync_dir(target.parent)
            st = target.stat()
        except StorageError:
            self._fail_upload_job(job_id, tmp)
            raise
        except OSError as exc:
            self._fail_upload_job(job_id, tmp)
            log.exception("upload failed at %s", rel_norm)
            raise StorageError("UPLOAD_FAILED", f"文件写入失败: {exc}", 500) from exc

        # 发布已落盘；即使进程在这条事务前退出，重启恢复也会凭盘上目标文件补记。
        # tmp_rel 同步为最终目标路径：若目标本身就带 .part 命名，启动清扫才能把
        # 它识别为“已跟踪文件”，而不是需要反复确认的遗留临时文件。
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute(
                    "UPDATE upload_jobs SET state = ?, tmp_rel = ?, updated_at = ? "
                    "WHERE id = ?",
                    (JOB_COMMITTED, rel_norm, utc_now_iso(), job_id),
                )
                # 同一路径更早的作业已被本次取代，只保留当前一条成功凭据。
                self._db.execute(
                    "DELETE FROM upload_jobs WHERE target_rel = ? AND id != ?",
                    (rel_norm, job_id),
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

        self.audit(
            "upload",
            path=rel_norm,
            size=size,
            sha256=sha.hexdigest(),
            replaced=replaced,
            revoked_handles=revoked,
            ino=st.st_ino,
        )
        log.info(
            "upload ok path=%s size=%s sha256=%s replaced=%s revoked=%s ino=%s",
            rel_norm, size, sha.hexdigest()[:12], replaced, revoked, st.st_ino,
        )
        return {
            "path": rel_norm,
            "top_dir": rel_norm.split("/", 1)[0] if "/" in rel_norm else None,
            "size": size,
            "sha256": sha.hexdigest(),
            "replaced": replaced,
            "revoked_handles": revoked,
            "ino": st.st_ino,
        }

    def _fail_upload_job(self, job_id: int, tmp: Path) -> None:
        """上传写盘失败：删残片并把作业置 aborted（行不再参与在途过滤）。"""
        self._unlink_quiet(tmp)
        with self._lock:
            try:
                self._db.execute(
                    "UPDATE upload_jobs SET state = 'aborted', updated_at = ? WHERE id = ?",
                    (utc_now_iso(), job_id),
                )
                self._db.commit()
            except sqlite3.Error:
                log.exception("failed to mark upload job %s aborted", job_id)

    def _revoke_path(self, rel_norm: str, *, reason: str) -> int:
        now = utc_now_iso()
        with self._lock:
            cur = self._db.execute(
                "UPDATE handles SET status = ?, reason = ?, updated_at = ? "
                "WHERE path = ? AND status = ?",
                (REVOKED, reason, now, rel_norm, ACTIVE),
            )
            self._db.commit()
            return cur.rowcount

    # ------------------------------------------------------------------ handles
    def claim_handle(self, rel: str) -> dict[str, Any]:
        rel_norm, target = self.resolve_path(rel)
        if not target.exists():
            raise StorageError("PATH_NOT_FOUND", f"盘上找不到路径: {rel_norm}", 404)
        if not target.is_file():
            raise StorageError("PATH_IS_DIRECTORY", f"路径是目录而不是文件: {rel_norm}", 409)
        if self._is_in_flight(rel_norm):
            # 上传尚未发布到指定归档路径：不能领取句柄。
            raise StorageError(
                "UPLOAD_IN_PROGRESS",
                f"该路径的上传尚未完成发布，暂不可领取句柄: {rel_norm}",
                409,
            )
        st = target.stat()
        handle = HANDLE_PREFIX + secrets.token_urlsafe(24)
        now = utc_now_iso()
        with self._lock:
            self._db.execute(
                "INSERT INTO handles(handle, path, ino, size, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (handle, rel_norm, st.st_ino, st.st_size, ACTIVE, now),
            )
            self._db.commit()
        self.audit("claim_handle", handle=handle, path=rel_norm, ino=st.st_ino)
        log.info("handle claimed %s -> %s (ino=%s)", handle, rel_norm, st.st_ino)
        return {
            "handle": handle,
            "path": rel_norm,
            "size": st.st_size,
            "ino": st.st_ino,
            "status": ACTIVE,
            "created_at": now,
            "download_url": f"/api/download/{handle}",
        }

    def get_handle_row(self, handle: str) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(
                "SELECT * FROM handles WHERE handle = ?", (handle,)
            ).fetchone()

    def resolve_handle_for_download(self, handle: str) -> tuple[sqlite3.Row, Path]:
        """下载入口的完整句柄校验：不存在→404；已作废→410；否则解析到当前原件。"""
        row = self.get_handle_row(handle)
        if row is None:
            raise StorageError("HANDLE_NOT_FOUND", f"句柄不存在: {handle}", 404)
        if row["status"] != ACTIVE:
            raise StorageError(
                "HANDLE_REVOKED",
                f"句柄已失效（{row['reason'] or row['status']}）；请按当前路径重新领取句柄",
                410,
            )
        target = self.resolve_download(row)
        return row, target

    def list_handles(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT handle, path, ino, size, status, reason, created_at, updated_at "
                "FROM handles ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_download(self, row: sqlite3.Row) -> Path:
        """把句柄解析到盘上当前原件路径。

        优先用“路径提示 + inode”快路径；目录改名后提示可能滞后，
        则全树按 inode 回扫（改名不改变 inode），找到后回写提示。
        替换件是新 inode，旧 inode 已从目录树摘除，回扫失败 → 410。
        """
        handle = row["handle"]
        rel_hint = row["path"]
        expected_ino = row["ino"]

        try:
            _, hinted = self.resolve_path(rel_hint)
            if hinted.is_file() and hinted.stat().st_ino == expected_ino:
                return hinted
        except StorageError:
            pass

        found = self._find_by_ino(expected_ino)
        if found is not None:
            with self._lock:
                self._db.execute(
                    "UPDATE handles SET path = ?, updated_at = ? WHERE handle = ?",
                    (found, utc_now_iso(), handle),
                )
                self._db.commit()
            log.info("handle %s relocated by inode %s -> %s", handle, expected_ino, found)
            return self.archive_root / found

        raise StorageError(
            "HANDLE_FILE_MISSING",
            "句柄对应的原件已不在归档盘上（可能已被替换或删除）",
            410,
        )

    def _find_by_ino(self, ino: int) -> str | None:
        # 不能按临时文件名跳过：成功上传的原件可能仍带 .pickup-tmp-*.part 名字。
        # 只排除未确认的在途作业残片。
        in_flight = self._in_flight_temp_rels()
        for dirpath, _dirnames, filenames in os.walk(self.archive_root):
            for name in filenames:
                p = Path(dirpath) / name
                rel = p.relative_to(self.archive_root).as_posix()
                if rel in in_flight:
                    continue
                try:
                    if p.stat().st_ino == ino:
                        return rel
                except OSError:
                    continue
        return None

    # ------------------------------------------------------------------ rename
    def rename_top_dir(
        self,
        old_name: str,
        new_name: str,
        *,
        crash_at: str | None = None,
    ) -> dict[str, Any]:
        """原子改名顶层目录，带 write-ahead 日志与崩溃恢复。

        crash_at 仅测试钩子使用：``after_journal``（日志落盘后、rename 前）
        或 ``after_fs_rename``（rename 生效后、DB 收尾前）调用 SIGKILL 自杀。
        """
        old_name = validate_top_name(old_name)
        new_name = validate_top_name(new_name)
        if old_name == new_name:
            raise StorageError("RENAME_SAME_NAME", "新旧顶层目录名相同", 400)

        old_dir = self.archive_root / old_name
        new_dir = self.archive_root / new_name
        if not old_dir.is_dir():
            raise StorageError("TOP_DIR_NOT_FOUND", f"顶层目录不存在: {old_name}", 404)
        if new_dir.exists():
            raise StorageError("TOP_DIR_EXISTS", f"目标顶层目录已存在: {new_name}", 409)

        now = utc_now_iso()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO rename_journal(old_name, new_name, state, created_at) "
                "VALUES (?, ?, ?, ?)",
                (old_name, new_name, JOURNAL_PREPARED, now),
            )
            journal_id = int(cur.lastrowid)
            self._db.commit()
        log.info("rename journal #%s prepared: %r -> %r", journal_id, old_name, new_name)

        if crash_at == "after_journal":
            self._crash_via_signal(journal_id, "after_journal")

        try:
            os.rename(old_dir, new_dir)  # POSIX 目录改名本身是原子操作
        except OSError as exc:
            with self._lock:
                self._db.execute(
                    "UPDATE rename_journal SET state = ?, finalized_at = ? WHERE id = ?",
                    (JOURNAL_FAILED, utc_now_iso(), journal_id),
                )
                self._db.commit()
            raise StorageError("RENAME_FAILED", f"目录改名失败: {exc}", 500) from exc
        self._fsync_dir(self.archive_root)
        log.info("rename filesystem effect committed: #%s %r -> %r",
                 journal_id, old_name, new_name)

        if crash_at == "after_fs_rename":
            self._crash_via_signal(journal_id, "after_fs_rename")

        handles_updated = self._finalize_rename(journal_id, old_name, new_name)
        self.audit(
            "rename_top_dir",
            journal_id=journal_id,
            old_name=old_name,
            new_name=new_name,
            handles_updated=handles_updated,
        )
        return {
            "journal_id": journal_id,
            "old_name": old_name,
            "new_name": new_name,
            "handles_updated": handles_updated,
            "message": "顶层目录已改名；原有句柄继续有效",
        }

    def _finalize_rename(self, journal_id: int, old_name: str, new_name: str) -> int:
        """把句柄路径提示的旧顶层前缀批量改写，并把 journal 置 done（一个事务）。"""
        # 路径形如 ``old_name/remainder``：old_name 占 1..len 个字符，
        # 第 len+1 位是 '/'，第 len+2 位起是 remainder（不含前导斜杠）。
        remainder_start = len(old_name) + 2
        now = utc_now_iso()
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                cur = self._db.execute(
                    "UPDATE handles SET path = ? || substr(path, ?), updated_at = ? "
                    "WHERE path = ? OR path LIKE ?",
                    (
                        new_name + "/",
                        remainder_start,
                        now,
                        old_name,
                        old_name + "/%",
                    ),
                )
                updated = int(cur.rowcount)
                self._db.execute(
                    "UPDATE rename_journal SET state = ?, finalized_at = ? WHERE id = ?",
                    (JOURNAL_DONE, now, journal_id),
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return updated

    def recover(self) -> list[dict[str, Any]]:
        """启动恢复：先结算在途上传，再结算改名日志。

        顺序很重要：上传恢复先于改名恢复，保证盘上文件身份先稳定下来。
        返回的每个 action 都带 ``kind`` 字段（``upload_recovery`` /
        ``rename_recovery`` / ``legacy_temp_sweep``），``/healthz`` 原样透出。
        """
        actions: list[dict[str, Any]] = []
        actions.extend(self._recover_upload_jobs())
        actions.extend(self._sweep_legacy_temp_files())

        with self._lock:
            rows = self._db.execute(
                "SELECT id, old_name, new_name, state FROM rename_journal "
                "WHERE state = ? ORDER BY id",
                (JOURNAL_PREPARED,),
            ).fetchall()

        for row in rows:
            jid, old_name, new_name = row["id"], row["old_name"], row["new_name"]
            old_exists = (self.archive_root / old_name).is_dir()
            new_exists = (self.archive_root / new_name).exists()

            if new_exists and not old_exists:
                # 改名 syscall 已生效，只是收尾事务没做完 → 补收尾。
                updated = self._finalize_rename(jid, old_name, new_name)
                action = {
                    "kind": "rename_recovery",
                    "journal_id": jid,
                    "decision": "finalized_effective_rename",
                    "old_name": old_name,
                    "new_name": new_name,
                    "handles_updated": updated,
                }
                log.warning(
                    "startup recovery #%s: disk shows %r -> %r effective; "
                    "finalized, %s handle path(s) rewritten",
                    jid, old_name, new_name, updated,
                )
            elif old_exists and not new_exists:
                # 进程死在 rename 之前（或 rename 未生效）→ 旧名仍是盘上事实。
                with self._lock:
                    self._db.execute(
                        "UPDATE rename_journal SET state = ?, finalized_at = ? WHERE id = ?",
                        (JOURNAL_ABORTED, utc_now_iso(), jid),
                    )
                    self._db.commit()
                action = {
                    "kind": "rename_recovery",
                    "journal_id": jid,
                    "decision": "aborted_before_rename",
                    "old_name": old_name,
                    "new_name": new_name,
                }
                log.warning(
                    "startup recovery #%s: rename %r -> %r not on disk; journal aborted; "
                    "path access continues under old name %r",
                    jid, old_name, new_name, old_name,
                )
            else:
                with self._lock:
                    self._db.execute(
                        "UPDATE rename_journal SET state = ?, finalized_at = ? WHERE id = ?",
                        (JOURNAL_AMBIGUOUS, utc_now_iso(), jid),
                    )
                    self._db.commit()
                action = {
                    "kind": "rename_recovery",
                    "journal_id": jid,
                    "decision": "ambiguous",
                    "old_name": old_name,
                    "new_name": new_name,
                    "old_exists": old_exists,
                    "new_exists": new_exists,
                }
                log.error(
                    "startup recovery #%s ambiguous state: old_exists=%s new_exists=%s; "
                    "leaving path access to disk scan",
                    jid, old_exists, new_exists,
                )
            actions.append(action)
        return actions

    def _recover_upload_jobs(self) -> list[dict[str, Any]]:
        """结算所有未确认（streaming）的上传作业。

        对每个在途作业按盘上事实决策：

        - 目标路径已是普通文件 → ``os.replace`` 已生效（进程没来得及置 committed
          或回响应就退出）：补记 committed，**原件保留**，按当前路径提供访问；
        - 目标路径没有文件 → 上传尚未发布：删除临时残片，作业置 aborted，
          该上传不会被列出、也不可领取句柄。
        """
        actions: list[dict[str, Any]] = []
        with self._lock:
            rows = self._db.execute(
                "SELECT id, tmp_rel, target_rel FROM upload_jobs "
                "WHERE state = ? ORDER BY id",
                (JOB_STREAMING,),
            ).fetchall()

        for row in rows:
            jid = int(row["id"])
            tmp_rel, target_rel = row["tmp_rel"], row["target_rel"]
            tmp_path = self.archive_root / tmp_rel
            target_path = self.archive_root / target_rel

            if target_path.is_file():
                # 发布已落盘：只补元数据，绝不动盘上原件。
                with self._lock:
                    self._db.execute(
                        "UPDATE upload_jobs SET state = ?, updated_at = ? WHERE id = ?",
                        (JOB_COMMITTED, utc_now_iso(), jid),
                    )
                    self._db.commit()
                self._unlink_quiet(tmp_path)  # replace 成功后 tmp 通常已不存在
                action = {
                    "kind": "upload_recovery",
                    "job_id": jid,
                    "decision": "committed_after_restart",
                    "path": target_rel,
                    "kept": True,
                }
                log.warning(
                    "startup recovery: upload job #%s already published at %r; "
                    "marked committed, original kept",
                    jid, target_rel,
                )
            else:
                # 尚未发布：残片清掉，作业作废。
                removed = self._unlink_quiet(tmp_path)
                with self._lock:
                    self._db.execute(
                        "UPDATE upload_jobs SET state = 'aborted', updated_at = ? WHERE id = ?",
                        (utc_now_iso(), jid),
                    )
                    self._db.commit()
                action = {
                    "kind": "upload_recovery",
                    "job_id": jid,
                    "decision": "aborted_unpublished",
                    "path": target_rel,
                    "tmp_rel": tmp_rel,
                    "fragment_removed": removed,
                }
                log.warning(
                    "startup recovery: upload job #%s never published to %r; "
                    "temp fragment removed (existed=%s)",
                    jid, target_rel, removed,
                )
            actions.append(action)
        return actions

    def _sweep_legacy_temp_files(self) -> list[dict[str, Any]]:
        """兼容旧卷：处理没有 upload_jobs 记录的 ``.pickup-tmp-*.part`` 文件。

        旧版本只凭文件名前缀把临时文件排除在列表之外，并在重启时无条件删除——
        会误删“上传成功但原件仍带临时名”的文件。这里以**成功上传记录**为凭据：

        - 文件 (inode, size) 与某条 upload 审计记录一致，或 inode 与已 committed
          作业的目标文件一致 → 是已确认的原件，保留并按当前路径列出/可领句柄；
        - 否则是未发布残片，删除。

        用 inode+size 双重匹配而不是只看路径：原件可能已被改名/移动，记录中的
        路径在盘上已不存在，但文件身份（inode）不变；size 同时用于降低 inode
        复用语境下的误判。
        """
        legacy = [
            p
            for p in self.archive_root.rglob(f"{TEMP_PREFIX}*{TEMP_SUFFIX}")
            if p.is_file()
        ]
        if not legacy:
            return []

        # 已被 upload_jobs 跟踪的临时文件由 _recover_upload_jobs 处理，不重复决策。
        with self._lock:
            tracked = {
                r["tmp_rel"]
                for r in self._db.execute(
                    "SELECT tmp_rel FROM upload_jobs"
                ).fetchall()
            }
        audit_identities, committed_inos = self._confirmed_upload_identities()

        kept: list[str] = []
        removed: list[str] = []
        adopted: list[str] = []  # 首次确认、需登记为 committed 的旧卷 .part 路径
        for p in legacy:
            rel = p.relative_to(self.archive_root).as_posix()
            if rel in tracked:
                continue
            try:
                st = p.stat()
            except OSError:
                self._unlink_quiet(p)
                removed.append(rel)
                continue
            confirmed = (
                (st.st_ino, st.st_size) in audit_identities
                or st.st_ino in committed_inos
            )
            if confirmed:
                # 成功上传记录可确认的原件：保留，路径扫描不再按名字跳过它。
                kept.append(rel)
                adopted.append(rel)
                log.warning(
                    "legacy temp-named file %r confirmed by successful upload record "
                    "(ino=%s size=%s); kept and listed at its current path",
                    rel, st.st_ino, st.st_size,
                )
            else:
                self._unlink_quiet(p)
                removed.append(rel)
                log.info("legacy unpublished temp fragment %r removed on startup", rel)

        # 首次确认的旧卷原件登记为 committed 作业（目标=当前路径），
        # 之后重启它就属于“已跟踪文件”，不再重复触发清扫动作。
        if adopted:
            now = utc_now_iso()
            with self._lock:
                for rel in adopted:
                    self._db.execute(
                        "INSERT INTO upload_jobs(tmp_rel, target_rel, state, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (rel, rel, JOB_COMMITTED, now, now),
                    )
                self._db.commit()

        if not kept and not removed:
            return []
        return [
            {
                "kind": "legacy_temp_sweep",
                "decision": "confirmed_kept_and_fragments_removed",
                "kept": kept,
                "removed": removed,
            }
        ]

    def _confirmed_upload_identities(self) -> tuple[set[tuple[int, int]], set[int]]:
        """返回成功上传凭据：``(audit 中的 (ino, size) 集合, committed 目标 ino 集合)``。

        - audit 表的 upload 记录是旧卷唯一可用的成功凭据，直接采信其中的
          ino/size（原件改名后记录路径可能已失效，故不要求路径仍存在）；
        - upload_jobs 中 committed 作业的目标文件若仍在盘上，采集其当前 inode。
        """
        audit_identities: set[tuple[int, int]] = set()
        with self._lock:
            audit_rows = self._db.execute(
                "SELECT detail FROM audit WHERE action = 'upload'"
            ).fetchall()
            job_rows = self._db.execute(
                "SELECT target_rel FROM upload_jobs WHERE state = ?",
                (JOB_COMMITTED,),
            ).fetchall()

        for r in audit_rows:
            try:
                detail = json.loads(r["detail"])
            except (ValueError, TypeError):
                continue
            ino = detail.get("ino")
            size = detail.get("size")
            if isinstance(ino, int) and isinstance(size, int):
                audit_identities.add((ino, size))

        committed_inos: set[int] = set()
        for r in job_rows:
            try:
                p = self.archive_root / r["target_rel"]
                if p.is_file():
                    committed_inos.add(p.stat().st_ino)
            except OSError:
                continue
        return audit_identities, committed_inos

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _fsync_dir(d: Path) -> None:
        try:
            fd = os.open(str(d), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    @staticmethod
    def _unlink_quiet(p: Path) -> bool:
        """删除文件；返回是否实际删除了一个存在的文件。"""
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    @staticmethod
    def _crash_via_signal(journal_id: int, phase: str) -> None:
        """测试钩子：模拟进程在改名中途被 SIGKILL 终止（不可捕获）。"""
        log.error(
            "TEST CRASH HOOK fired at phase=%s journal=#%s; sending SIGKILL to self",
            phase, journal_id,
        )
        try:
            logging.shutdown()
        except Exception:  # noqa: BLE001, S110  # 马上 SIGKILL，日志收尾失败可忽略
            pass
        os.kill(os.getpid(), signal.SIGKILL)
        # 理论上不会到达；兜底退出。
        time.sleep(2)
        os._exit(137)
