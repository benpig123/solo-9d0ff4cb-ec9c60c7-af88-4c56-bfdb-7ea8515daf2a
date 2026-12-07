#!/usr/bin/env bash
# 归档取件服务 · curl 演示脚本（对任意已运行的服务执行）
#
# 用法：
#   docker compose up -d --build        # 或本地：.venv/bin/uvicorn app.main:app --port 8000
#   BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
#
# 流程：上传 → 按路径领句柄 → 凭句柄下载比对 → 顶层目录改名 →
#       原句柄仍可用 → 旧路径放新文件 → 同位置同内容替换 → 旧句柄 410 → 新句柄可用。

set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
RUN="$(date +%m%d%H%M%S)"
TOP="demo-${RUN}"
TOP_FINAL="${TOP}-final"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

json_field() {
  python3 -c 'import sys, json; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

echo "== 等待服务 ${BASE_URL}/healthz =="
for _ in $(seq 1 40); do
  curl -sf "${BASE_URL}/healthz" >/dev/null 2>&1 && break
  sleep 0.5
done
curl -sS "${BASE_URL}/healthz"; echo

echo
echo "== 1) 上传原件到 ${TOP}/notes/report.txt =="
printf '归档盘演示原件 run=%s\n' "${RUN}" > "${WORK}/report.txt"
curl -sS -F "path=${TOP}/notes/report.txt" \
  -F "file=@${WORK}/report.txt;filename=report.txt" \
  "${BASE_URL}/api/uploads"; echo

echo
echo "== 2) 按路径领取句柄 =="
CLAIM="$(curl -sS -X POST "${BASE_URL}/api/handles" \
  -H 'Content-Type: application/json' \
  -d "{\"path\":\"${TOP}/notes/report.txt\"}")"
echo "${CLAIM}"
H="$(printf '%s' "${CLAIM}" | json_field handle)"

echo
echo "== 3) 凭句柄下载并逐字节比对 =="
curl -sS -o "${WORK}/downloaded.txt" "${BASE_URL}/api/download/${H}"
cmp "${WORK}/report.txt" "${WORK}/downloaded.txt" && echo "✔ 下载内容与原件一致"

echo
echo "== 4) 顶层目录改名 ${TOP} -> ${TOP_FINAL} =="
curl -sS -X POST "${BASE_URL}/api/directories/rename" \
  -H 'Content-Type: application/json' \
  -d "{\"old_name\":\"${TOP}\",\"new_name\":\"${TOP_FINAL}\"}"; echo

echo
echo "== 5) 改名后用手里的原句柄再下载 =="
curl -sS -o "${WORK}/after-rename.txt" "${BASE_URL}/api/download/${H}"
cmp "${WORK}/report.txt" "${WORK}/after-rename.txt" && echo "✔ 改名后原句柄仍读到同一原件"

echo
echo "== 6) 旧路径 ${TOP} 已腾出，放一个新文件 =="
printf '这是放进旧路径的新文件\n' > "${WORK}/new.txt"
curl -sS -F "path=${TOP}/new-at-old-path.txt" \
  -F "file=@${WORK}/new.txt;filename=new.txt" \
  "${BASE_URL}/api/uploads"; echo

echo
echo "== 7) 在原件当前位置（${TOP_FINAL}/notes/report.txt）上传【字节完全相同】的替换件 =="
curl -sS -F "path=${TOP_FINAL}/notes/report.txt" \
  -F "file=@${WORK}/report.txt;filename=report.txt" \
  "${BASE_URL}/api/uploads"; echo

echo
echo "== 8) 再用旧句柄下载（期望 HTTP 410 HANDLE_REVOKED） =="
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' "${BASE_URL}/api/download/${H}" || true

echo
echo "== 9) 按当前路径重新领句柄并下载 =="
CLAIM2="$(curl -sS -X POST "${BASE_URL}/api/handles" \
  -H 'Content-Type: application/json' \
  -d "{\"path\":\"${TOP_FINAL}/notes/report.txt\"}")"
H2="$(printf '%s' "${CLAIM2}" | json_field handle)"
curl -sS -o "${WORK}/replaced.txt" "${BASE_URL}/api/download/${H2}"
cmp "${WORK}/report.txt" "${WORK}/replaced.txt" && \
  echo "✔ 新句柄可下载替换件（字节相同，但已是新文件世代，旧句柄失效）"

echo
echo "== 10) 盘上实际路径一览（节选） =="
curl -sS "${BASE_URL}/api/paths" | python3 -m json.tool | \
  python3 -c 'import sys,json; d=json.load(sys.stdin); print("top_dirs:", d["top_dirs"]); [print(" -", f["path"], f["size"]) for f in d["files"] if "demo-'"${RUN}"'" in f["path"]]'

echo
echo "=================================================="
echo "演示完成。交互式文档：${BASE_URL}/docs"
echo "中断-重启演练：.venv/bin/python scripts/full_verify.py"
echo "=================================================="
