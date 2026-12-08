#!/usr/bin/env python3
"""上传中断-重启演练（针对 .pickup-tmp-*.part 缺陷的专项验证）。

场景：
1. 在途上传（未发布）：直接在持久卷构造 streaming 作业 + 临时残片，重启后
   残片被清、/api/paths 不列、领句柄 409/404。
2. 已发布但未回响应：构造 streaming 作业且目标文件已在盘上（os.replace 已生效），
   重启后原件保留、按当前路径列出、可领句柄下载、audit 成功记录存在。
3. 旧卷兼容：盘上 .part 原件 + audit 成功记录（ino+size 一致），重启保留、
   列出、旧句柄可下载；无凭据残片被清。
4. 真实上传冒烟：经 HTTP 上传普通文件与“目标路径本身就是 .part 名字”的文件，
   验证列表/领柄/下载全链路。

用法：python3 scripts/upload_crash_verify.py
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".runtime" / "upload-crash"
VOLUME = RUNTIME / "volume"
PORT = int(os.environ.get("UPLOAD_CRASH_PORT", "8013"))
BASE_URL = f"http://127.0.0.1:{PORT}"
PY = sys.executable

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ::  {detail}" if detail else ""), flush=True)
    return bool(ok)


def start_server() -> subprocess.Popen:
    log = open(RUNTIME / "server.log", "ab")  # noqa: SIM115
    env = os.environ.copy()
    env["PICKUP_DATA_DIR"] = str(VOLUME)
    env["PICKUP_ENABLE_TEST_HOOKS"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [PY, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "info"],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 40
    with httpx.Client(timeout=2.0) as cli:
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited early rc={proc.returncode}")
            try:
                r = cli.get(f"{BASE_URL}/healthz")
                if r.status_code == 200:
                    return proc
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
    raise RuntimeError("health timeout")


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def http(method: str, path: str, **kw):
    with httpx.Client(timeout=20.0) as cli:
        r = cli.request(method, f"{BASE_URL}{path}", **kw)
        try:
            return r.status_code, r.json()
        except Exception:  # noqa: BLE001
            return r.status_code, {"_raw": r.text[:200]}


def db() -> sqlite3.Connection:
    con = sqlite3.connect(str(VOLUME / "state" / "pickup.db"))
    con.row_factory = sqlite3.Row
    return con


def seed_streaming_job(tmp_rel: str, target_rel: str) -> int:
    con = db()
    cur = con.execute(
        "INSERT INTO upload_jobs(tmp_rel, target_rel, state, created_at) "
        "VALUES (?, ?, 'streaming', 't')",
        (tmp_rel, target_rel),
    )
    jid = int(cur.lastrowid)
    con.commit()
    con.close()
    return jid


def main() -> int:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    (VOLUME / "archive").mkdir(parents=True)
    (VOLUME / "state").mkdir(parents=True)

    # 先初始化库表（与服务启动时同一套 schema），再播种崩溃现场。
    sys.path.insert(0, str(ROOT))
    from app.storage import Storage

    bootstrap = Storage(VOLUME)
    bootstrap.close()

    archive = VOLUME / "archive"

    # ---- 场景 1 准备：未发布上传（streaming 作业 + 残片，目标路径不存在）----
    frag_dir = archive / "unpublished"
    frag_dir.mkdir(parents=True)
    frag = frag_dir / ".pickup-tmp-frag.part"
    frag.write_bytes(b"partial bytes never published")
    frag_rel = "unpublished/.pickup-tmp-frag.part"
    target_rel_1 = "unpublished/final.bin"
    jid1 = seed_streaming_job(frag_rel, target_rel_1)

    # ---- 场景 2 准备：已发布但未回响应（目标文件在盘，streaming 作业未结算）----
    pub_dir = archive / "published"
    pub_dir.mkdir(parents=True)
    pub_payload = b"PUBLISHED BEFORE RESPONSE - must survive restart\n" * 2
    pub_target = pub_dir / "report.txt"
    pub_tmp = pub_dir / ".pickup-tmp-pub.part"
    pub_tmp.write_bytes(pub_payload)
    os.replace(pub_tmp, pub_target)  # 模拟原子发布已落盘
    assert not pub_tmp.exists()
    jid2 = seed_streaming_job("published/.pickup-tmp-pub.part", "published/report.txt")

    # ---- 场景 3 准备：旧卷 .part 原件（audit 凭据，ino+size 一致）+ 无凭据残片 ----
    legacy_dir = archive / "legacy"
    legacy_dir.mkdir(parents=True)
    legacy_payload = b"LEGACY ORIGINAL WITH TEMP NAME\n"
    legacy_part = legacy_dir / ".pickup-tmp-legacy.part"
    legacy_part.write_bytes(legacy_payload)
    legacy_ino = legacy_part.stat().st_ino
    orphan = legacy_dir / ".pickup-tmp-orphan.part"
    orphan.write_bytes(b"no success record at all")
    # 旧版 schema 可能没有 upload_jobs，这里直接写 audit 模拟旧库
    con = db()
    con.execute(
        "INSERT INTO audit(ts, action, detail) VALUES(?, 'upload', ?)",
        ("t", json.dumps({
            "path": "legacy/report.txt", "size": len(legacy_payload),
            "sha256": "z", "replaced": False, "revoked_handles": 0,
            "ino": legacy_ino,
        })),
    )
    # 旧句柄：指向成功上传的 inode（路径提示为当初目标名）
    old_handle = "ph_legacy-handle-0001"
    con.execute(
        "INSERT INTO handles(handle, path, ino, size, status, created_at) "
        "VALUES (?, ?, ?, ?, 'active', 't')",
        (old_handle, "legacy/report.txt", legacy_ino, len(legacy_payload)),
    )
    con.commit()
    con.close()

    # ================= 重启（恢复）=================
    proc = start_server()
    try:
        code, hz = http("GET", "/healthz")
        recovery = hz.get("recovery", [])
        check("重启后服务健康", code == 200 and hz["status"] == "ok")
        print("  recovery =", json.dumps(recovery, ensure_ascii=False))

        # 场景 1 断言
        con = db()
        job1 = con.execute("SELECT state FROM upload_jobs WHERE id=?", (jid1,)).fetchone()
        con.close()
        check("场景1 未发布作业重启后标记 aborted", job1["state"] == "aborted", job1["state"])
        check("场景1 残片已从盘上清除", not frag.exists())
        check("场景1 目标路径未被创建", not (archive / "unpublished" / "final.bin").exists())

        code, paths = http("GET", "/api/paths")
        listed = {f["path"] for f in paths.get("files", [])}
        check("场景1 残片不在路径列表", frag_rel not in listed and target_rel_1 not in listed,
              str(sorted(p for p in listed if "unpublished" in p)))
        code, body = http("POST", "/api/handles", json={"path": frag_rel})
        check("场景1 残片路径不可领取句柄", code in (404, 409), f"http={code}")

        # 场景 2 断言
        con = db()
        job2 = con.execute("SELECT state FROM upload_jobs WHERE id=?", (jid2,)).fetchone()
        con.close()
        check("场景2 已发布作业重启后补记 committed", job2["state"] == "committed", job2["state"])
        check("场景2 目标原件保留且字节完好",
              pub_target.is_file() and pub_target.read_bytes() == pub_payload)
        check("场景2 目标路径出现在列表", "published/report.txt" in listed)
        code, body = http("POST", "/api/handles", json={"path": "published/report.txt"})
        check("场景2 可按目标路径领取句柄", code == 200 and body.get("handle", "").startswith("ph_"),
              f"http={code}")
        h2 = body.get("handle")
        with httpx.Client(timeout=20.0) as cli:
            r = cli.get(f"{BASE_URL}/api/download/{h2}")
        check("场景2 凭句柄下载内容一致", r.status_code == 200 and r.content == pub_payload,
              f"http={r.status_code}")

        # 场景 3 断言
        check("场景3 旧卷 .part 原件保留", legacy_part.is_file())
        check("场景3 无凭据残片被清", not orphan.exists())
        legacy_rel = "legacy/.pickup-tmp-legacy.part"
        check("场景3 .part 原件按当前路径列出", legacy_rel in listed, str(sorted(listed)))
        code, body = http("POST", "/api/handles", json={"path": legacy_rel})
        check("场景3 可按 .part 当前路径领新句柄", code == 200, f"http={code}")
        with httpx.Client(timeout=20.0) as cli:
            r = cli.get(f"{BASE_URL}/api/download/{old_handle}")
        check("场景3 旧句柄仍可下载到原件", r.status_code == 200 and r.content == legacy_payload,
              f"http={r.status_code} bytes={len(r.content)}")

        # ---- 场景 4：真实 HTTP 上传冒烟（含目标路径本身为 .part 命名）----
        normal = b"normal upload via http\n"
        code, body = http(
            "POST", "/api/uploads",
            data={"path": "smoke/normal.txt"},
            files={"file": ("normal.txt", normal, "application/octet-stream")},
        )
        check("场景4 普通路径上传 200", code == 200 and body.get("path") == "smoke/normal.txt",
              f"http={code}")
        part_payload = b"target path itself uses temp naming\n"
        part_target = "smoke/.pickup-tmp-direct.part"
        code, body = http(
            "POST", "/api/uploads",
            data={"path": part_target},
            files={"file": ("x.part", part_payload, "application/octet-stream")},
        )
        check("场景4 .part 目标路径上传 200", code == 200 and body.get("path") == part_target,
              f"http={code} {body}")
        code, paths = http("GET", "/api/paths")
        listed = {f["path"] for f in paths.get("files", [])}
        check("场景4 .part 目标文件出现在路径列表", part_target in listed, str(sorted(p for p in listed if "smoke" in p)))
        code, body = http("POST", "/api/handles", json={"path": part_target})
        check("场景4 .part 目标可领句柄", code == 200, f"http={code}")
        with httpx.Client(timeout=20.0) as cli:
            r = cli.get(f"{BASE_URL}/api/download/{body['handle']}")
        check("场景4 .part 目标凭句柄下载一致", r.status_code == 200 and r.content == part_payload)

        # 再次重启：确认稳定状态下不会产生误删/重复动作
    finally:
        stop(proc)

    proc2 = start_server()
    try:
        code, hz = http("GET", "/healthz")
        check("第二次重启健康", code == 200)
        check("第二次重启无新增恢复动作", hz.get("recovery") == [], json.dumps(hz.get("recovery"), ensure_ascii=False))
        code, paths = http("GET", "/api/paths")
        listed = {f["path"] for f in paths.get("files", [])}
        check("二次重启后 .part 原件仍在列表", legacy_rel in listed and part_target in listed)
        with httpx.Client(timeout=20.0) as cli:
            r = cli.get(f"{BASE_URL}/api/download/{old_handle}")
        check("二次重启后旧句柄仍可下载", r.status_code == 200 and r.content == legacy_payload)
    finally:
        stop(proc2)

    passed = sum(1 for _, ok, _ in results if ok)
    failed = len(results) - passed
    print(f"\n== UPLOAD CRASH VERIFY: {passed} passed, {failed} failed, {len(results)} total ==")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
