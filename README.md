# 归档取件服务（Pickup Service）

值班员整理归档盘时，取件脚本需要“手里的句柄”稳定读到原件。本项目用 **FastAPI** 实现一个
取件服务：原件保存在**本地持久卷**的真实目录树上，支持上传、按路径领句柄、凭句柄下载、
顶层目录改名，并保证以下语义：

| 需求 | 实现保证 |
| --- | --- |
| 改名后原句柄仍可用 | 句柄绑定文件身份（随机令牌 → 库内 `path + inode`）；顶层改名是原子 `rename(2)`，inode 不变；改名事务批量改写句柄路径提示，下载时另有 inode 全树回扫兜底 |
| 腾出的旧路径可放新文件 | 路径访问以盘上目录树为唯一事实来源；旧顶层目录被改名移走后，向旧路径上传会重新创建目录 |
| 同位置上传替换件，即使内容相同，原句柄也失效 | 每次上传都是新文件世代（新临时文件 + `os.replace` → 新 inode）；换件前把该路径所有 active 句柄置 `revoked/replaced`，旧句柄下载返回 **410 `HANDLE_REVOKED`** |
| 改名中途进程退出，重启按盘上实际目录名提供访问 | 改名采用 `journal(prepared) → 原子 rename → DB 事务收尾`；启动 `recover()` 按盘上实际名称结算日志：新名在/旧名不在→补收尾；旧名在/新名不在→标记 aborted |
| 仍在的原件可凭原句柄下载 | 恢复只修元数据，不动文件；句柄库与归档树都在同一持久卷，重启后句柄照常解析到原件 |
| Docker Compose 启动，`/docs` 演示 | 提供 `Dockerfile` + `docker-compose.yml`（命名卷 `pickup-data:/data`），FastAPI 自带 Swagger UI 于 `/docs` |

## 目录结构

```
.
├── app/
│   ├── main.py            # FastAPI 路由、错误码、/docs、门户页、崩溃钩子
│   └── storage.py         # 持久卷布局、SQLite 句柄库、改名日志、原子上传、启动恢复
├── tests/
│   └── test_storage.py    # 存储层 9 个离线单测（含两种崩溃窗口恢复）
├── scripts/
│   ├── e2e_check.py       # 37 项 HTTP 端到端断言（可对任意运行中的服务执行）
│   ├── full_verify.py     # 全流程编排：自启 4 代进程 + 功能/崩溃/重启/外部 kill（63 项）
│   └── demo.sh            # 给评审用的 curl 走查脚本
├── docs/
│   ├── TEST_REPORT.md     # 实测报告（环境、过程、结果、证据、余项）
│   ├── verification-output.txt   # full_verify 最终完整输出（63/63）
│   ├── demo-output.txt           # demo.sh 最终 curl 实录
│   └── unit-test-output.txt     # pytest 输出（9 passed）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt       # 运行时依赖（版本即实测版本）
├── requirements-dev.txt   # 测试依赖
├── pyproject.toml
└── .dockerignore
```

## 快速开始（Docker Compose，推荐）

```bash
docker compose up -d --build
# 等待健康检查
curl -s http://127.0.0.1:8000/healthz
# 浏览器打开交互式文档演示
open http://localhost:8000/docs        # 或直接访问 http://localhost:8000/docs
```

- 服务端口：`8000`；容器内数据根目录 `/data`，由命名卷 `pickup-data` 持久化
  （`/data/archive` 是归档目录树，`/data/state/pickup.db` 是句柄与改名日志）。
- 常用命令：`docker compose logs -f pickup`、`docker compose restart pickup`、
  `docker compose down`（保留卷）；`docker compose down -v` 会删除持久卷（谨慎）。
- Compose 默认设置 `PICKUP_ENABLE_TEST_HOOKS=1`，开放仅用于演练的故障注入端点
  `POST /_test/crash-rename`（生产可在 compose 中改为 `"0"`）。

### 在 /docs 里演示的推荐顺序

1. `POST /api/uploads`：填 `path=demo/notes/a.txt`，选择本地文件，Execute。
2. `POST /api/handles`：body `{"path":"demo/notes/a.txt"}`，复制返回的 `handle`。
3. `GET /api/download/{handle}`：填入句柄，Execute 下载原件。
4. `POST /api/directories/rename`：`{"old_name":"demo","new_name":"demo-renamed"}`。
5. 再次用第 2 步的旧句柄调 `GET /api/download/{handle}` —— 仍 200 下载同一原件。
6. `POST /api/uploads` 到 `path=demo/new.txt` —— 旧顶层名已腾出，可放新文件。
7. 对 `demo-renamed/notes/a.txt` 再次上传**相同内容**的替换件，然后用旧句柄下载
   —— 返回 `410 HANDLE_REVOKED`；按新路径重新领句柄则可下载。

也可以直接跑 curl 脚本（对 compose 栈）：

```bash
BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
```

## 本地运行（无 Docker 时的等价方式，本仓库实测即此方式）

```bash
python3 -m venv .venv            # 若系统缺 ensurepip，见 docs/TEST_REPORT.md 的引导方式
.venv/bin/pip install -r requirements.txt
PICKUP_DATA_DIR=$PWD/.runtime/volume \
PICKUP_ENABLE_TEST_HOOKS=1 \
  .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本交付环境（Debian 12 沙箱）没有 Docker 引擎且无 sudo，因此 Compose 未在该机实际
> build/up；但应用以 Dockerfile 中**完全相同的 uvicorn 命令**和同一份代码在
> `0.0.0.0:8000` 上完成了全部实测。详见 `docs/TEST_REPORT.md` 的“余项”。

## API 一览

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查；`recovery` 字段带本次启动的崩溃恢复决策 |
| `GET /docs` / `/redoc` | Swagger / ReDoc 文档 |
| `GET /` | 中文门户页与 curl 速查 |
| `POST /api/uploads` | multipart 上传：表单字段 `path`（盘内相对路径）+ `file`；同路径即替换 |
| `POST /api/upload` | 上传别名 |
| `POST /api/handles` | JSON `{"path": "..."}` 按路径领新句柄 |
| `GET /api/handles/by-path?path=...` | GET 方式领句柄（便于在 /docs 直接试） |
| `GET /api/handles/{handle}` | 查询句柄状态与盘上可解析路径 |
| `GET /api/handles` | 最近句柄列表 |
| `GET /api/download/{handle}` | 凭句柄下载（另有 `/download/{handle}`、`/api/handles/{h}/download` 别名） |
| `POST /api/directories/rename` | JSON `{"old_name","new_name"}`，仅改顶层单段目录名 |
| `GET /api/paths?prefix=` | **直接扫描盘上真实目录树**，返回 `top_dirs` 与文件清单 |
| `GET /api/audit` | 上传/领柄/改名审计记录 |
| `POST /_test/crash-rename` | 测试钩子：`{"old_name","new_name","phase":"after_journal\|after_fs_rename"}`，在指定窗口 SIGKILL 进程 |

错误响应统一为 `{"error":{"code": "...", "message": "..."}}`，关键状态码：
`404 PATH_NOT_FOUND / TOP_DIR_NOT_FOUND / HANDLE_NOT_FOUND`、
`409 TOP_DIR_EXISTS / PATH_NOT_FILE`、
**`410 HANDLE_REVOKED`（替换作废）/ `HANDLE_FILE_MISSING`（原件已不在盘上）**、
`400 PATH_ESCAPE / TOP_NAME_INVALID / RENAME_SAME_NAME`。

## 崩溃-重启演练

一键编排（自动创建临时持久卷、启停 4 代进程、断言并落盘报告）：

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python scripts/full_verify.py
# 控制台末尾：== FULL VERIFY SUMMARY: 63 passed, 0 failed, 63 total ==
# 完整输出：docs/verification-output.txt；结构化结果：.runtime/full-verify/summary.json
```

编排覆盖三个中断场景：

- **场景 A（改名已落盘、收尾前死）**：钩子在 `after_fs_rename` 自我 SIGKILL
  （rc=-9）→ 盘上只见新名 → 重启后 `/healthz.recovery` 为
  `finalized_effective_rename` → 新名路径可访问、原句柄下载逐字节一致、journal=done。
- **场景 B（日志后、rename 前死）**：钩子在 `after_journal` 死亡 → 盘上仍是旧名 →
  重启恢复决策 `aborted_before_rename` → 旧路径与原句柄正常，之后业务改名成功。
- **场景 C（外部 `kill -9` 空闲进程）**：模拟 `docker compose kill` 后重启，
  持久卷上的句柄与文件全部可用。

在 Docker Compose 栈上手工复现等价演练：

```bash
docker compose up -d --build
# 准备文件与句柄（略，见 scripts/demo.sh 的 1-4 步）
curl -s -X POST http://127.0.0.1:8000/_test/crash-rename \
  -H 'Content-Type: application/json' \
  -d '{"old_name":"crash-mid","new_name":"crash-mid-renamed","phase":"after_fs_rename"}'
# curl 会报连接中断——容器内主进程已被 SIGKILL（compose 中 restart:"no"，容器变为 Exited）
docker compose restart pickup        # 或 docker compose up -d
curl -s http://127.0.0.1:8000/healthz | python3 -m json.tool   # 查看 recovery
# 用崩溃前拿到的 ph_ 句柄下载，应仍为原字节
```

## 配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `PICKUP_DATA_DIR` | `/data`（容器）；本地脚本需自行指定 | 持久卷根；其下 `archive/` 与 `state/` |
| `PICKUP_ENABLE_TEST_HOOKS` | `0`（代码默认）；Dockerfile/compose 设 `1` | 启用 `/_test/crash-rename` 故障注入 |

## 测试与核对

```bash
.venv/bin/ruff check app scripts tests     # 静态检查：All checks passed
.venv/bin/python -m pytest tests/ -q       # 9 passed
.venv/bin/python scripts/e2e_check.py functional --base-url http://127.0.0.1:8000  # 37/37
.venv/bin/python scripts/full_verify.py    # 63/63（含崩溃重启）
```

实测细节、过程中发现并修复的双斜杠路径 bug、以及余项见 **[`docs/TEST_REPORT.md`](docs/TEST_REPORT.md)**。

## 设计取舍与余项

- **句柄不存路径权威、只存身份提示**：路径事实归盘上目录树（扫描/解析），句柄归 SQLite
  令牌库并记录领取时的 `path+ino`；改名靠原子 `rename(2)` + journal 收尾，下载有 inode
  回扫兜底。没有依赖 `xattr` 或 `open_by_handle_at`，因此在任意本地文件系统/卷上行为一致。
- **替换即作废是显式状态机**：即使新旧字节完全相同也新生成世代并 revoke 旧句柄；
  不做内容哈希去重，避免“相同内容 = 同一身份”破坏失效语义。
- **单实例、SQLite + 本地卷**：定位为值班员整理归档盘的内网取件服务；未做鉴权/TLS、
  多副本与对象存储适配；上传为单请求流式落盘（1 MiB 块），未实现分片/断点续传。
- **本沙箱无 Docker 引擎**（无 `docker`/`dockerd`/socket、无 sudo），故 Compose 栈未在
  本机实际 `build/up`；已通过 YAML 校验、`ruff`、pytest、以及容器同款 uvicorn 命令下的
  全部 HTTP/崩溃实测。在装有 Docker 的机器上 `docker compose up -d --build` 即可复现。
