#!/usr/bin/env python3
"""取件服务端到端功能校验。

既可被 ``scripts/full_verify.py`` 以库形式调用，也可直接对已启动的服务运行：

    .venv/bin/python scripts/e2e_check.py functional --base-url http://127.0.0.1:8000

覆盖：/docs 与 openapi、上传（文本/二进制/sha256）、按路径领句柄、
凭句柄下载、顶层改名后旧句柄仍可用、旧路径重新放文件、同内容替换使旧句柄
410 失效、新句柄可用、参数与路径安全校验、别名路由。
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from dataclasses import dataclass

import httpx


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


class Reporter:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def expect(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name, bool(ok), detail))
        flag = "PASS" if ok else "FAIL"
        print(f"[{flag}] {name}" + (f"  ::  {detail}" if detail else ""), flush=True)
        return bool(ok)

    def summary(self) -> tuple[int, int]:
        passed = sum(1 for c in self.checks if c.ok)
        return passed, len(self.checks) - passed


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_functional(base_url: str, *, timeout: float = 30.0) -> list[Check]:
    rpt = Reporter()
    run_id = time.strftime("%m%d%H%M%S") + "-" + hashlib.md5(str(time.time_ns()).encode()).hexdigest()[:6]
    top = f"e2e-{run_id}"
    renamed = f"e2e-{run_id}-renamed"

    with httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout) as cli:
        # ------------------------------------------------------------ 基础
        r = cli.get("/healthz")
        rpt.expect("healthz 200 且 status=ok", r.status_code == 200 and r.json().get("status") == "ok",
                   f"http={r.status_code}")

        r = cli.get("/docs")
        docs_ok = r.status_code == 200 and "swagger" in r.text.lower()
        rpt.expect("/docs Swagger 页面可访问", docs_ok, f"http={r.status_code} bytes={len(r.content)}")

        r = cli.get("/openapi.json")
        spec_paths = set(r.json().get("paths", {})) if r.status_code == 200 else set()
        required = {"/api/uploads", "/api/handles", "/api/download/{handle}",
                    "/api/directories/rename", "/api/paths"}
        rpt.expect("/openapi.json 暴露全部核心路由", required.issubset(spec_paths),
                   f"missing={sorted(required - spec_paths)}")

        # ------------------------------------------------------------ 上传
        text_content = "你好，归档盘！\nHello archive.\n".encode()
        text_path = f"{top}/notes/hello.txt"
        r = cli.post(
            "/api/uploads",
            data={"path": text_path},
            files={"file": ("hello.txt", text_content, "text/plain")},
        )
        up = r.json() if r.status_code == 200 else {}
        rpt.expect("上传文本原件 200", r.status_code == 200 and up.get("path") == text_path,
                   f"http={r.status_code} body={r.text[:200]}")
        rpt.expect("上传返回 size/sha256 正确",
                   up.get("size") == len(text_content) and up.get("sha256") == _sha(text_content),
                   f"size={up.get('size')} sha={up.get('sha256')}")
        rpt.expect("首次上传 replaced=false", up.get("replaced") is False)

        bin_content = bytes((i * 7 + 3) % 256 for i in range(4096))
        bin_path = f"{top}/data/blob.bin"
        r = cli.post(
            "/api/upload",  # 别名
            data={"path": bin_path},
            files={"file": ("blob.bin", bin_content, "application/octet-stream")},
        )
        rpt.expect("上传二进制原件（/api/upload 别名）200", r.status_code == 200
                   and r.json().get("sha256") == _sha(bin_content),
                   f"http={r.status_code}")

        # ------------------------------------------------------------ 领句柄 + 下载
        r = cli.post("/api/handles", json={"path": text_path})
        h_text = r.json().get("handle", "") if r.status_code == 200 else ""
        rpt.expect("按路径 POST /api/handles 领取句柄", r.status_code == 200
                   and h_text.startswith("ph_"), f"http={r.status_code} handle={h_text[:14]}...")

        r = cli.get("/api/handles/by-path", params={"path": bin_path})
        h_bin = r.json().get("handle", "") if r.status_code == 200 else ""
        rpt.expect("GET /api/handles/by-path 领取二进制句柄",
                   r.status_code == 200 and h_bin.startswith("ph_"), f"http={r.status_code}")

        r = cli.get(f"/api/download/{h_text}")
        rpt.expect("凭句柄下载文本内容逐字节一致",
                   r.status_code == 200 and r.content == text_content,
                   f"http={r.status_code} bytes={len(r.content)}")
        rpt.expect("下载响应带附件文件名",
                   'filename="hello.txt"' in r.headers.get("content-disposition", ""),
                   r.headers.get("content-disposition", ""))

        r = cli.get(f"/download/{h_bin}")  # 短路径别名
        rpt.expect("短别名 /download/{h} 下载二进制逐字节一致",
                   r.status_code == 200 and r.content == bin_content,
                   f"http={r.status_code} bytes={len(r.content)}")

        # 不存在的路径领句柄
        r = cli.post("/api/handles", json={"path": f"{top}/no-such-file.txt"})
        rpt.expect("不存在路径领句柄返回 404 PATH_NOT_FOUND",
                   r.status_code == 404 and r.json()["error"]["code"] == "PATH_NOT_FOUND",
                   f"http={r.status_code}")

        # ------------------------------------------------------------ 顶层改名
        r = cli.post("/api/directories/rename", json={"old_name": top, "new_name": renamed})
        rpt.expect("顶层目录改名 200", r.status_code == 200 and r.json().get("new_name") == renamed,
                   f"http={r.status_code} body={r.text[:200]}")

        r = cli.get("/api/paths")
        paths = r.json() if r.status_code == 200 else {}
        tops = paths.get("top_dirs", [])
        file_paths = [f["path"] for f in paths.get("files", [])]
        rpt.expect("改名后 /api/paths 只认盘上实际新名",
                   renamed in tops and top not in tops
                   and f"{renamed}/notes/hello.txt" in file_paths
                   and f"{top}/notes/hello.txt" not in file_paths,
                   f"tops={tops}")

        r = cli.get(f"/api/download/{h_text}")
        rpt.expect("改名后原文本句柄仍可下载且内容一致",
                   r.status_code == 200 and r.content == text_content,
                   f"http={r.status_code}")
        r = cli.get(f"/api/download/{h_bin}")
        rpt.expect("改名后原二进制句柄仍可下载且内容一致",
                   r.status_code == 200 and r.content == bin_content,
                   f"http={r.status_code}")

        r = cli.get(f"/api/handles/{h_text}")
        hinfo = r.json() if r.status_code == 200 else {}
        rpt.expect("句柄状态查询显示 active 且路径提示已随改名更新",
                   hinfo.get("status") == "active"
                   and hinfo.get("path") == f"{renamed}/notes/hello.txt"
                   and hinfo.get("resolvable") is True,
                   f"status={hinfo.get('status')} path={hinfo.get('path')}")

        # 改名错误：旧目录不存在 / 目标已存在 / 非法名
        r = cli.post("/api/directories/rename", json={"old_name": "does-not-exist-top", "new_name": "x"})
        rpt.expect("改名不存在的顶层目录 → 404 TOP_DIR_NOT_FOUND",
                   r.status_code == 404 and r.json()["error"]["code"] == "TOP_DIR_NOT_FOUND",
                   f"http={r.status_code}")
        r = cli.post("/api/directories/rename", json={"old_name": renamed, "new_name": renamed})
        rpt.expect("新旧同名 → 400 RENAME_SAME_NAME", r.status_code == 400)
        r = cli.post("/api/directories/rename", json={"old_name": renamed, "new_name": "../escape"})
        rpt.expect("含 / 或 .. 的目录名被拒", r.status_code in (400, 422), f"http={r.status_code}")

        # ------------------------------------------------------------ 旧路径腾空放新文件
        freed_path = f"{top}/new-file-at-freed-path.txt"
        new_content = b"old path reused after rename\n"
        r = cli.post("/api/uploads", data={"path": freed_path},
                     files={"file": ("new.txt", new_content, "text/plain")})
        rpt.expect("旧顶层名腾出后可在旧路径上传新文件",
                   r.status_code == 200 and r.json().get("replaced") is False,
                   f"http={r.status_code} body={r.text[:160]}")
        r = cli.post("/api/handles", json={"path": freed_path})
        h_freed = r.json().get("handle", "")
        r = cli.get(f"/api/download/{h_freed}")
        rpt.expect("旧路径新文件可领句柄并下载",
                   r.status_code == 200 and r.content == new_content, f"http={r.status_code}")

        r = cli.get("/api/paths")
        tops = r.json().get("top_dirs", [])
        rpt.expect("盘上同时存在新名目录与重新占用的旧名目录",
                   top in tops and renamed in tops, f"tops={tops}")

        # ---------------------------------------- 同位置替换：内容相同旧句柄也失效
        repl_path = f"repl-{run_id}/dup.txt"
        same_bytes = b"identical-bytes-even-if-reuploaded-0123456789"
        r = cli.post("/api/uploads", data={"path": repl_path},
                     files={"file": ("dup.txt", same_bytes, "text/plain")})
        rpt.expect("替换演练：首次上传", r.status_code == 200 and r.json().get("replaced") is False)
        r = cli.post("/api/handles", json={"path": repl_path})
        h_dup_old = r.json()["handle"]
        r = cli.get(f"/api/download/{h_dup_old}")
        rpt.expect("替换前旧句柄可下载", r.status_code == 200 and r.content == same_bytes)

        # 用完全相同的字节在同一位置再上传一次
        r = cli.post("/api/uploads", data={"path": repl_path},
                     files={"file": ("dup.txt", same_bytes, "text/plain")})
        rep = r.json() if r.status_code == 200 else {}
        rpt.expect("同路径同内容替换 200 且 replaced=true",
                    r.status_code == 200 and rep.get("replaced") is True
                    and rep.get("sha256") == _sha(same_bytes),
                    f"http={r.status_code} replaced={rep.get('replaced')} "
                    f"revoked={rep.get('revoked_handles')}")
        rpt.expect("替换响应报告作废了至少 1 个旧句柄",
                   int(rep.get("revoked_handles", 0)) >= 1,
                   f"revoked_handles={rep.get('revoked_handles')}")

        r = cli.get(f"/api/download/{h_dup_old}")
        code = ""
        try:
            code = r.json().get("error", {}).get("code", "")
        except Exception:  # noqa: BLE001, S110  # 非 JSON 错误体时保持 code=""
            pass
        rpt.expect("【关键】内容相同，旧句柄仍报失效（410 HANDLE_REVOKED）",
                    r.status_code == 410 and code == "HANDLE_REVOKED",
                    f"http={r.status_code} code={code} body={r.text[:160]}")

        r = cli.get(f"/api/handles/{h_dup_old}")
        rpt.expect("旧句柄查询状态为 revoked",
                   r.status_code == 200 and r.json().get("status") == "revoked",
                   f"http={r.status_code} status={r.json().get('status') if r.status_code==200 else '-'}")

        r = cli.post("/api/handles", json={"path": repl_path})
        h_dup_new = r.json()["handle"]
        r = cli.get(f"/api/download/{h_dup_new}")
        rpt.expect("替换后新句柄可下载相同内容（新世代）",
                   r.status_code == 200 and r.content == same_bytes, f"http={r.status_code}")

        # 不同内容再替换一次，旧新句柄（h_dup_new）也应失效
        changed = same_bytes + b"-changed"
        r = cli.post("/api/uploads", data={"path": repl_path},
                     files={"file": ("dup.txt", changed, "text/plain")})
        rpt.expect("异内容再次替换 200", r.status_code == 200 and r.json().get("replaced") is True)
        r = cli.get(f"/api/download/{h_dup_new}")
        rpt.expect("第二次替换后上一代句柄同样 410",
                   r.status_code == 410 and r.json()["error"]["code"] == "HANDLE_REVOKED",
                   f"http={r.status_code}")
        r = cli.post("/api/handles", json={"path": repl_path})
        h_latest = r.json()["handle"]
        r = cli.get(f"/api/download/{h_latest}")
        rpt.expect("最新句柄下载到最新内容", r.status_code == 200 and r.content == changed)

        # ------------------------------------------------------------ 安全
        r = cli.post("/api/uploads", data={"path": "../../../../tmp/evil-pickup.txt"},
                     files={"file": ("evil.txt", b"x", "text/plain")})
        rpt.expect("路径穿越上传被拒（400/422）", r.status_code in (400, 422),
                   f"http={r.status_code}")
        r = cli.post("/api/handles", json={"path": "/etc/passwd"})
        rpt.expect("绝对路径领句柄被拒", r.status_code in (400, 422, 404), f"http={r.status_code}")

        # 审计接口
        r = cli.get("/api/audit", params={"limit": 5})
        rpt.expect("审计接口返回操作记录", r.status_code == 200
                   and len(r.json().get("entries", [])) > 0, f"http={r.status_code}")

    return rpt.checks


def main() -> int:
    ap = argparse.ArgumentParser(description="取件服务端到端校验")
    ap.add_argument("suite", choices=["functional"], default="functional", nargs="?")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    checks = run_functional(args.base_url)
    p = sum(1 for c in checks if c.ok)
    f = len(checks) - p
    print(f"\n=== functional summary: {p} passed, {f} failed, {len(checks)} total ===")
    return 0 if f == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
