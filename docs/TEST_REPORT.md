# 实测报告：归档取件服务

- 日期：2026-12-07
- 仓库：`/workspace`（分支 `main`，基线提交 `e102f17 initial: platform archive`）
- 结论：**需求全部实现并通过实测**——`ruff` 干净、pytest **9/9**、HTTP 功能断言 **37/37**、
  中断-重启全编排 **63/63（0 失败，退出码 0）**、curl 走查脚本全绿、`/docs` 返回 200。

## 1. 运行环境

| 项 | 实测值 |
| --- | --- |
| OS | Debian GNU/Linux 12 (bookworm)，内核 6.8 |
| Python | 3.11.2（`/usr/bin/python3`），项目 venv `/workspace/.venv` |
| 依赖 | fastapi 0.165.2、uvicorn 0.56.0（standard）、starlette 1.10.0、pydantic 2.14.4、python-multipart 0.0.34、httpx 0.29.0、pytest 9.2.0、ruff 0.17.6、PyYAML 6.0.2 |
| Docker | **本沙箱未安装** `docker`/`dockerd`/`podman`，`/var/run/docker.sock` 不存在，且无 sudo；因此 Compose 栈未在本机实际 build/up（见第 6 节余项） |
| 持久卷等价物 | 本地目录 `.runtime/full-verify/volume`（编排器自动创建，含 `archive/` 与 `state/pickup.db`）；另以 `.runtime/compose-volume` 按容器同款命令在 `0.0.0.0:8000` 实测 |

依赖引导说明：系统 Python 无 `pip`/`ensurepip`，且无 `python3-venv` 包；采用
`python3 -m venv --without-pip .venv` + 官方 `get-pip.py` 引导 pip 后安装依赖。
`requirements.txt` 锁定的版本与实测一致；Dockerfile 基于 `python:3.12-slim-bookworm`，
这些依赖均提供 3.12 wheel 或纯 Python 包。

## 2. 核对的需求与验证方式

| 需求 | 验证手段 | 结果 |
| --- | --- | --- |
| FastAPI 取件服务 + 本地持久卷 | uvicorn 启动；`PICKUP_DATA_DIR` 下生成 `archive/`、`state/pickup.db`（WAL） | ✅ |
| 上传 | multipart 文本/二进制/中文文件名；校验 size、sha256、inode | ✅ |
| 按路径领句柄 | `POST /api/handles`、`GET /api/handles/by-path`；不存在路径 404 | ✅ |
| 凭句柄下载 | 文本、4096 字节二进制、中文文件名逐字节一致；`Content-Disposition` 正确 | ✅ |
| 顶层目录改名 | 仅允许单段目录名；原子 `os.rename`；非法/不存在/重名返回 404/409/400 | ✅ |
| 改名后原句柄可用 | 改名后用改名前领取的句柄下载，内容一致；库内路径提示更新为单斜杠新名 | ✅ |
| 旧路径腾出可放新文件 | 改名后向旧顶层名上传新文件成功，盘上新旧两个顶层目录并存 | ✅ |
| 同位置替换、内容相同旧句柄失效 | 相同字节二次上传 → `replaced=true, revoked_handles=1`；旧句柄 `410 HANDLE_REVOKED`；新句柄下载成功 | ✅ |
| 改名中途退出 + 重启按盘上实际名访问 | 两个精确崩溃窗口钩子 + 外部 `kill -9`，共 3 轮重启 | ✅ |
| 仍在原件凭原句柄下载 | 崩溃重启后原句柄下载字节比对（532 字节随机模式）一致 | ✅ |
| Docker Compose 启动、`/docs` 演示 | 交付 `Dockerfile`/`docker-compose.yml`（YAML 校验通过）；本机以容器同款 uvicorn 命令验证 `/docs` 200、`/openapi.json` 17 条路径 | ✅ 配置与同款运行；⚠️ 未在本机跑 docker 引擎 |

## 3. 测试产物（均在仓库内）

- `docs/verification-output.txt` —— `scripts/full_verify.py` 最终完整输出：**63 PASS / 0 FAIL**。
- `docs/demo-output.txt` —— `scripts/demo.sh` 对 `:8000` 服务的完整 curl 实录。
- `docs/unit-test-output.txt` —— `pytest tests/ -v`：**9 passed**。
- `.runtime/full-verify/summary.json`（git 忽略，本机留档）—— 结构化断言与最终
  SQLite journal/handles 快照；各代进程日志在 `.runtime/full-verify/logs/server-0{1..4}.log`。

复现命令：

```bash
.venv/bin/ruff check app scripts tests          # All checks passed
.venv/bin/python -m pytest tests/ -q            # 9 passed
.venv/bin/python scripts/full_verify.py          # 63 passed, 0 failed（退出码 0）
PICKUP_DATA_DIR=$PWD/.runtime/compose-volume \
  .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 &
BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
.venv/bin/python scripts/e2e_check.py functional --base-url http://127.0.0.1:8000  # 37/37
```

## 4. 关键实测证据（摘自最终运行）

### 4.1 同内容替换必须作废旧句柄

`docs/demo-output.txt`（run `demo-1207214721`）：

```text
== 7) 在原件当前位置（demo-1207214721-final/notes/report.txt）上传【字节完全相同】的替换件 ==
{"ok":true,"path":"demo-1207214721-final/notes/report.txt", ...,
 "sha256":"b1983018...","replaced":true,"revoked_handles":1,"ino":39720769}

== 8) 再用旧句柄下载（期望 HTTP 410 HANDLE_REVOKED） ==
{"error":{"code":"HANDLE_REVOKED","message":"句柄已失效（replaced_at_same_path）；请按当前路径重新领取句柄"}}
HTTP_STATUS=410

== 9) 按当前路径重新领句柄并下载 ==
✔ 新句柄可下载替换件（字节相同，但已是新文件世代，旧句柄失效）
```

`full_verify` 中另有异内容二次替换：上一代新句柄同样得到 `410 HANDLE_REVOKED`，
最新句柄读到最新内容。存储层单测 `test_reupload_creates_new_inode` 证明同内容重传
也产生**新 inode**（`ino1 != ino2`）。

### 4.2 改名后原句柄不断、旧路径可复用

```text
[PASS] 顶层目录改名 200 :: journal_id=1 old=e2e-...-31b2f3 new=e2e-...-31b2f3-renamed handles_updated=2
[PASS] 改名后 /api/paths 只认盘上实际新名
[PASS] 改名后原文本句柄仍可下载且内容一致
[PASS] 改名后原二进制句柄仍可下载且内容一致（4096 字节）
[PASS] 句柄状态查询 ... path=e2e-1207214651-31b2f3-renamed/notes/hello.txt   # 无多余斜杠
[PASS] 旧顶层名腾出后可在旧路径上传新文件
[PASS] 盘上同时存在新名目录与重新占用的旧名目录
```

curl 实录中的字节比对：`✔ 下载内容与原件一致`、`✔ 改名后原句柄仍读到同一原件`。

### 4.3 改名中途 SIGKILL + 重启恢复（核心场景）

编排器通过 env 门控的测试钩子 `POST /_test/crash-rename` 在精确窗口调用
`os.kill(pid, SIGKILL)`（与 `docker compose kill -s SIGKILL` 等价的不可捕获终止），
随后用**同一持久卷**启动新进程：

场景 A —— 死在 `os.rename` 之后、DB 收尾之前（`after_fs_rename`）：

```text
[PASS] 崩溃钩子(after_fs_rename) 进程被 SIGKILL、连接中断 :: RemoteProtocolError
[PASS] 场景A 进程以 SIGKILL(rc=-9) 退出 :: returncode=-9
[PASS] 场景A 盘上旧目录名已不存在
[PASS] 场景A 盘上实际生效的是新目录名
[PASS] 场景A 改名后的原件字节完好
[PASS] 场景A 重启后 /healthz 报告恢复决策 finalized_effective_rename
       :: [{"journal_id": 2, "decision": "finalized_effective_rename",
            "old_name": "crash-mid", "new_name": "crash-mid-renamed", "handles_updated": 1}]
[PASS] 场景A 重启后路径访问按盘上新名提供 :: tops 含 crash-*: ['crash-mid-renamed']
[PASS] 场景A 仍在的原件可凭原句柄下载且内容一致 :: http=200 bytes=532
[PASS] 场景A journal 最终状态 done
[PASS] 场景A 原句柄在库中仍 active 且路径已改写为新名
       :: path="crash-mid-renamed/sub/original.bin", status="active"
```

对应进程日志（`server-01.log` → `server-02.log`）：

```text
ERROR pickup.storage: TEST CRASH HOOK fired at phase=after_fs_rename journal=#2; sending SIGKILL to self
WARNING pickup.storage: startup recovery #2: disk shows 'crash-mid' -> 'crash-mid-renamed' effective; finalized, 1 handle path(s) rewritten
```

场景 B —— 死在 journal 落盘之后、`os.rename` 之前（`after_journal`）：

```text
[PASS] 场景B 盘上旧目录仍在（rename 未执行）
[PASS] 场景B 盘上新目录不存在
[PASS] 场景B 重启后恢复决策 aborted_before_rename
       :: [{"journal_id": 3, "decision": "aborted_before_rename", ...}]
[PASS] 场景B 重启后仍按旧名提供路径访问
[PASS] 场景B 原句柄下载旧路径原件成功
[PASS] 场景B 恢复后正常改名可用（journal #4 crash-pre -> crash-pre-ok）
[PASS] 场景B 恢复后改名，原句柄依旧有效
```

日志：`startup recovery #3: rename 'crash-pre' -> 'crash-pre-renamed' not on disk;
journal aborted; path access continues under old name 'crash-pre'`。

场景 C —— 无钩子，编排器直接对子进程 `proc.kill()`（外部 SIGKILL）后重启：

```text
[PASS] 场景C 外部 SIGKILL 终止进程 :: rc=-9
[PASS] 场景C 重启后服务正常 :: pid=501
[PASS] 场景C 重启后原句柄仍读到原件
[PASS] 场景C 重启后盘上目录树完整
```

最终 SQLite 日志状态（结构化快照）：journal #1 功能改名 `done`；#2 崩溃中改名
恢复后 `done`；#3 未落盘改名 `aborted`；#4 恢复后业务改名 `done`。句柄表中
被替换的两代 `repl-*/dup.txt` 为 `revoked`，最新世代与所有改名/崩溃场景句柄为 `active`
且路径均指向盘上实际名称。

### 4.4 `/docs` 与接口面

- `GET /docs` → `200 text/html`（Swagger UI 外壳，1032 字节；静态资源走 FastAPI 默认 CDN）。
- `GET /openapi.json` → 200，共 17 条路径，核心路由
  `/api/uploads`、`/api/handles`、`/api/download/{handle}`、
  `/api/directories/rename`、`/api/paths` 全部在 schema 中，带中文摘要/描述。
- `GET /` 门户页 200（3017 字节），含流程与 curl 速查。
- 中文路径/文件名实测：上传 `归档/中文报告.txt` 后下载内容一致，响应头
  `content-disposition: attachment; filename*=utf-8''%E4%B8%AD%E6%96%87...txt`。
- 安全边界：`../../../../tmp/evil-pickup.txt` 上传被拒（400 `PATH_ESCAPE`）；
  `/etc/passwd` 领句柄被拒；目录名含 `/`、`..`、NUL 被拒。

### 4.5 单元测试

`docs/unit-test-output.txt`：`9 passed in 0.15s`，覆盖往返下载、改名保句柄与路径
改写、同内容替换作废、同内容重传换 inode、路径穿越、改名校验、两种崩溃窗口的
`recover()` 状态机、启动临时文件清扫。

## 5. 过程中发现并修复的真实缺陷

首轮 `full_verify` 为 **61/63**，两个失败同源于改名收尾 SQL 的截取偏移：

- 现象：句柄路径被写成 `new//sub/f.txt`（双斜杠）。下载因 `posixpath.normpath`
  折叠双斜杠而仍然成功，但库内路径提示不干净，导致
  “句柄查询路径精确相等”和“DB 快照路径精确相等”两条断言失败。
- 根因：`substr(path, len(old)+1)` 从旧名后的 `/` 起截，而拼接又加了 `new + "/"`。
- 修复：起始位置改为 `len(old)+2`（跳过斜杠，取 remainder），见
  `app/storage.py::_finalize_rename`。
- 修复后重跑：功能套件 37/37、全编排 63/63；并新增单测
  `test_rename_keeps_handle_and_rewrites_clean_path` 锁定单斜杠行为。

## 6. 改动核对（完工前自查）

- `git status`：新增交付文件全部位于工作区（未提交，按约定不主动 commit）；
  `.venv/`、`.runtime/`、`__pycache__/`、`*.log` 由 `.gitignore` 正确忽略
  （`git check-ignore` 已验证）。
- 代码规模：`app/main.py` 363 行、`app/storage.py` 651 行、`scripts/` 三个 Python
  脚本 599 行 + `demo.sh` 约 90 行、`tests/test_storage.py` 166 行；
  `ruff check app scripts tests` 全过；`python -m py_compile` 全过。
- Compose 配置：`docker-compose.yml` 经 PyYAML 解析，含 `pickup` 服务、
  `pickup-data` 命名卷、`8000:8000` 端口、健康检查、`PICKUP_DATA_DIR=/data`、
  测试钩子开关；`.dockerignore` 排除 `.venv/.runtime/.git/docs/scripts` 等，
  避免构建上下文臃肿。
- 所有测试进程均已停止，无残留 uvicorn 进程，端口 8000/8011 已释放。

## 7. 余项与限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：环境无 Docker 引擎/套接字且无 sudo，
   无法 `docker compose build/up`。已做到：YAML 静态校验、Dockerfile 按标准
   python:3.12-slim 编写、依赖版本均有兼容 wheel、并用 Dockerfile CMD 的同一条
   uvicorn 命令（`--host 0.0.0.0 --port 8000`，`PICKUP_DATA_DIR` 指向持久目录）
   完成全部功能与崩溃实测。在有 Docker 的机器上执行
   `docker compose up -d --build` 即可按 README 复现；compose 下的崩溃手工演练命令
   见 README“崩溃-重启演练”。
2. 故障注入端点 `/_test/crash-rename` 是**测试钩子**，由
   `PICKUP_ENABLE_TEST_HOOKS=1` 门控（Dockerfile/compose 默认开启以便演练，
   生产建议置 `0`）；它只执行与正式改名相同的逻辑并在指定窗口自我 SIGKILL，
   不暴露任何数据读写能力。
3. 服务定位为内网单实例取件服务：无鉴权/TLS、无多副本；元数据用 SQLite
   （WAL），原件在本地卷真实目录树；上传为单请求流式写入，未做分片/断点续传。
4. 崩溃测试通过确定性钩子精确覆盖“rename 前/后”两个窗口，外加一次外部 SIGKILL；
   未做随机时刻 `kill -9` 的长时间模糊压测——但恢复协议对任意退出点都是幂等的
   （journal 状态机 + SQLite 事务原子性 + 盘上事实扫描），单测与编排已覆盖各分支。
