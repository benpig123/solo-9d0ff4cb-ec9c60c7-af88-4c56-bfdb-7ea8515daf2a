#!/usr/bin/env python3
"""完整演练编排：启动服务 → 功能语义校验 → 改名中途崩溃 → 重启恢复 → 外部 kill 重启。

用法（在仓库根目录）::

    .venv/bin/python scripts/full_verify.py

产物：
- .runtime/full-verify/volume/        持久卷（archive 目录树 + state/pickup.db）
- .runtime/full-verify/logs/*.log      各代进程日志（含 recovery 记录）
- .runtime/full-verify/summary.json     全部断言结果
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
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).parent))

from e2e_check import run_functional

RUNTIME = ROOT / ".runtime" / "full-verify"
VOLUME = RUNTIME / "volume"
LOGDIR = RUNTIME / "logs"
PORT = int(os.environ.get("VERIFY_PORT", "8011"))
BASE_URL = f"http://127.0.0.1:{PORT}"
PY = sys.executable

results: list[dict[str, Any]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ::  {detail}" if detail else ""), flush=True)
    return bool(ok)


class Server:
    def __init__(self, generation: int, *, hooks: bool = True) -> None:
        self.generation = generation
        self.log_path = LOGDIR / f"server-{generation:02d}.log"
        # 日志句柄生命周期与子进程绑定，在 stop()/wait_process_dead() 中关闭
        self.log_f = open(self.log_path, "wb")  # noqa: SIM115
        env = os.environ.copy()
        env["PICKUP_DATA_DIR"] = str(VOLUME)
        env["PICKUP_ENABLE_TEST_HOOKS"] = "1" if hooks else "0"
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "info"],
            cwd=str(ROOT),
            env=env,
            stdout=self.log_f,
            stderr=subprocess.STDOUT,
        )

    def wait_health(self, timeout: float = 40.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        last_err = ""
        with httpx.Client(timeout=2.0) as cli:
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(
                        f"server gen{self.generation} exited early rc={self.proc.returncode}; "
                        f"see {self.log_path}"
                    )
                try:
                    r = cli.get(f"{BASE_URL}/healthz")
                    if r.status_code == 200 and r.json().get("status") == "ok":
                        return r.json()
                except httpx.HTTPError as exc:
                    last_err = repr(exc)
                time.sleep(0.3)
        raise RuntimeError(f"health wait timeout gen{self.generation}: {last_err}; log={self.log_path}")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log_f.close()


def crash_via_hook(phase: str, old: str, new: str) -> None:
    """调用故障钩子，预期连接被对端 SIGKILL 打断。"""
    try:
        with httpx.Client(timeout=8.0) as cli:
            cli.post(
                f"{BASE_URL}/_test/crash-rename",
                json={"old_name": old, "new_name": new, "phase": phase},
            )
        check(f"崩溃钩子({phase}) 应导致连接中断", False, "请求竟正常返回")
    except httpx.HTTPError as exc:
        check(f"崩溃钩子({phase}) 进程被 SIGKILL、连接中断", True, f"{type(exc).__name__}")


def wait_process_dead(srv: Server, timeout: float = 15.0) -> int:
    try:
        rc = srv.proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        srv.proc.kill()
        rc = srv.proc.wait()
    srv.log_f.close()
    return rc


def db_snapshot() -> dict[str, Any]:
    db = VOLUME / "state" / "pickup.db"
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    journals = [dict(r) for r in con.execute(
        "SELECT id, old_name, new_name, state FROM rename_journal ORDER BY id")]
    handles = [dict(r) for r in con.execute(
        "SELECT handle, path, status, reason FROM handles ORDER BY rowid")]
    con.close()
    return {"db": str(db), "journals": journals, "handles": handles}


def http_get_bytes(path: str) -> tuple[int, bytes, dict[str, str]]:
    with httpx.Client(timeout=20.0, follow_redirects=True) as cli:
        r = cli.get(f"{BASE_URL}{path}")
        return r.status_code, r.content, dict(r.headers)


def http_json(method: str, path: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    with httpx.Client(timeout=20.0) as cli:
        r = cli.request(method, f"{BASE_URL}{path}", **kwargs)
        try:
            return r.status_code, r.json()
        except Exception:  # noqa: BLE001
            return r.status_code, {"_raw": r.text[:300]}


def upload(path: str, content: bytes, filename: str | None = None) -> dict[str, Any]:
    with httpx.Client(timeout=30.0) as cli:
        r = cli.post(
            f"{BASE_URL}/api/uploads",
            data={"path": path},
            files={"file": (filename or Path(path).name, content, "application/octet-stream")},
        )
        assert r.status_code == 200, f"upload {path} failed: {r.status_code} {r.text[:300]}"
        return r.json()


def claim(path: str) -> str:
    code, body = http_json("POST", "/api/handles", json={"path": path})
    assert code == 200, f"claim {path} failed: {code} {body}"
    return body["handle"]


def main() -> int:
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    LOGDIR.mkdir(parents=True, exist_ok=True)
    VOLUME.mkdir(parents=True, exist_ok=True)

    print(f"== full verify start; runtime={RUNTIME}; base={BASE_URL}; python={PY}", flush=True)

    # ---------------------------------------------------------- 代 1：功能
    s1 = Server(1)
    try:
        hz = s1.wait_health()
        check("代1 服务启动 /healthz ok", hz["status"] == "ok", f"pid={hz.get('pid')}")
        func_checks = run_functional(BASE_URL)
        for c in func_checks:
            results.append({"name": f"functional: {c.name}", "ok": c.ok, "detail": c.detail})
        print(f"-- functional suite: {sum(c.ok for c in func_checks)}/{len(func_checks)} passed",
              flush=True)

        # --------------------------------------------- 崩溃场景 A：rename 已落盘
        mid_old, mid_new = "crash-mid", "crash-mid-renamed"
        mid_rel = f"{mid_old}/sub/original.bin"
        mid_bytes = b"MID-RENAME-ORIGINAL-" + bytes(range(256)) * 2
        upload(mid_rel, mid_bytes)
        h_mid = claim(mid_rel)
        # 同目录再放一个文件，确认整目录一起改名
        upload(f"{mid_old}/notes.txt", b"notes-before-crash\n")
        check("场景A 准备：句柄已领取", h_mid.startswith("ph_"), h_mid[:18])

        crash_via_hook("after_fs_rename", mid_old, mid_new)
        rc = wait_process_dead(s1)
        check("场景A 进程以 SIGKILL(rc=-9) 退出", rc == -9, f"returncode={rc}")
        # 盘上实际生效的目录名
        old_on_disk = (VOLUME / "archive" / mid_old).exists()
        new_file = VOLUME / "archive" / mid_new / "sub" / "original.bin"
        new_on_disk = (VOLUME / "archive" / mid_new).is_dir()
        check("场景A 盘上旧目录名已不存在", not old_on_disk)
        check("场景A 盘上实际生效的是新目录名", new_on_disk)
        check("场景A 改名后的原件字节完好", new_file.is_file() and new_file.read_bytes() == mid_bytes)

        # --------------------------------------------- 代 2：重启 + 恢复
        s2 = Server(2)
        hz2 = s2.wait_health()
        rec2 = hz2.get("recovery", [])
        hit = [a for a in rec2 if a.get("journal_id") and a.get("old_name") == mid_old]
        check("场景A 重启后 /healthz 报告恢复决策 finalized_effective_rename",
              bool(hit) and hit[0].get("decision") == "finalized_effective_rename",
              json.dumps(hit, ensure_ascii=False))

        code, paths = http_json("GET", "/api/paths")
        tops = paths.get("top_dirs", []) if code == 200 else []
        check("场景A 重启后路径访问按盘上新名提供",
              mid_new in tops and mid_old not in tops, f"tops 含 crash-*: {[t for t in tops if t.startswith('crash')]}")

        sc, body, _ = http_get_bytes(f"/api/download/{h_mid}")
        check("场景A 仍在的原件可凭原句柄下载且内容一致",
              sc == 200 and body == mid_bytes, f"http={sc} bytes={len(body)}")

        h_mid_new_path = claim(f"{mid_new}/sub/original.bin")
        sc, body, _ = http_get_bytes(f"/api/download/{h_mid_new_path}")
        check("场景A 按新路径领新句柄亦可下载", sc == 200 and body == mid_bytes, f"http={sc}")

        snap = db_snapshot()
        j_mid = [j for j in snap["journals"] if j["old_name"] == mid_old]
        check("场景A journal 最终状态 done", bool(j_mid) and j_mid[-1]["state"] == "done",
              json.dumps(j_mid, ensure_ascii=False))
        hrow = [h for h in snap["handles"] if h["handle"] == h_mid]
        check("场景A 原句柄在库中仍 active 且路径已改写为新名",
              bool(hrow) and hrow[0]["status"] == "active" and hrow[0]["path"] == f"{mid_new}/sub/original.bin",
              json.dumps(hrow, ensure_ascii=False))

        # --------------------------------------------- 崩溃场景 B：rename 前死亡
        pre_old, pre_new = "crash-pre", "crash-pre-renamed"
        pre_rel = f"{pre_old}/file.txt"
        pre_bytes = b"PRE-RENAME-CRASH-CONTENT\n" * 3
        upload(pre_rel, pre_bytes)
        h_pre = claim(pre_rel)

        crash_via_hook("after_journal", pre_old, pre_new)
        rc = wait_process_dead(s2)
        check("场景B 进程以 SIGKILL(rc=-9) 退出", rc == -9, f"returncode={rc}")
        check("场景B 盘上旧目录仍在（rename 未执行）",
              (VOLUME / "archive" / pre_old / "file.txt").is_file())
        check("场景B 盘上新目录不存在", not (VOLUME / "archive" / pre_new).exists())

        # --------------------------------------------- 代 3：重启 + 恢复
        s3 = Server(3)
        hz3 = s3.wait_health()
        rec3 = hz3.get("recovery", [])
        hit3 = [a for a in rec3 if a.get("old_name") == pre_old]
        check("场景B 重启后恢复决策 aborted_before_rename",
              bool(hit3) and hit3[0].get("decision") == "aborted_before_rename",
              json.dumps(hit3, ensure_ascii=False))

        code, paths = http_json("GET", "/api/paths")
        tops = paths.get("top_dirs", []) if code == 200 else []
        check("场景B 重启后仍按旧名提供路径访问", pre_old in tops and pre_new not in tops,
              f"crash tops={[t for t in tops if t.startswith('crash')]}")
        sc, body, _ = http_get_bytes(f"/api/download/{h_pre}")
        check("场景B 原句柄下载旧路径原件成功", sc == 200 and body == pre_bytes, f"http={sc}")

        # 恢复后业务可继续：正常改名一次
        code, body = http_json("POST", "/api/directories/rename",
                               json={"old_name": pre_old, "new_name": "crash-pre-ok"})
        check("场景B 恢复后正常改名可用", code == 200 and body.get("new_name") == "crash-pre-ok",
              f"http={code} {body}")
        sc, body, _ = http_get_bytes(f"/api/download/{h_pre}")
        check("场景B 恢复后改名，原句柄依旧有效", sc == 200 and body == pre_bytes, f"http={sc}")

        # --------------------------------------------- 场景 C：外部 kill -9 后重启
        kill_top = "external-kill"
        kill_rel = f"{kill_top}/a.txt"
        kill_bytes = b"external SIGKILL persistence check\n"
        upload(kill_rel, kill_bytes)
        h_kill = claim(kill_rel)
        s3.proc.kill()  # 等价 docker compose kill / kill -9
        rc = s3.proc.wait(timeout=10)
        s3.log_f.close()
        check("场景C 外部 SIGKILL 终止进程", rc == -9, f"rc={rc}")

        s4 = Server(4)
        hz4 = s4.wait_health()
        check("场景C 重启后服务正常", hz4["status"] == "ok", f"pid={hz4.get('pid')}")
        sc, body, _ = http_get_bytes(f"/api/download/{h_kill}")
        check("场景C 重启后原句柄仍读到原件", sc == 200 and body == kill_bytes, f"http={sc}")
        code, paths = http_json("GET", "/api/paths")
        check("场景C 重启后盘上目录树完整", kill_top in paths.get("top_dirs", []), "")

        s4.stop()
    finally:
        for s in (s1, s2, s3, s4 if 's4' in dir() else None):
            if s is not None and s.proc.poll() is None:
                s.stop()

    # ---------------------------------------------------------- 汇总落盘
    passed = sum(1 for r in results if r["ok"])
    failed = len(results) - passed
    summary = {
        "base_url": BASE_URL,
        "runtime": str(RUNTIME),
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "checks": results,
        "db_snapshot": db_snapshot(),
    }
    (RUNTIME / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    print(f"\n== FULL VERIFY SUMMARY: {passed} passed, {failed} failed, {len(results)} total ==",
          flush=True)
    print(f"summary written: {RUNTIME / 'summary.json'}", flush=True)
    print(f"server logs: {LOGDIR}", flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
