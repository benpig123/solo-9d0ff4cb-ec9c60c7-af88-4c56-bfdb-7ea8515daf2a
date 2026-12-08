# 实测报告：归档取件服务（`.pickup-tmp-*.part` 缺陷修复）

- 日期：2026-12-08
- 仓库：`/workspace`（分支 `main`）
- 结论：**报告的缺陷已修复并通过实测**——`ruff` 干净、pytest **16/16**、HTTP 功能断言
  **37/37**、改名中断全编排 **63/63**、上传中断专项 **25/25**、curl 走查全绿、`/docs` 返回 200。
  旧 bug 已用修复前代码在同一构造卷上复现（漏列 + 重启误删原件），修复后行为反转。

## 1. 缺陷描述与根因

### 1.1 现象

当上传目标路径的文件名以 `.pickup-tmp-` 开头、以 `.part` 结尾（例如
`case/.pickup-tmp-abc123.part`）时：

1. 上传本身返回成功，但 `GET /api/paths` 的文件清单**漏掉该原件**；
2. 进程重启后，启动恢复把这份**已成功上传的原件当作临时残片删除**。

### 1.2 根因（修复前 `app/storage.py`）

旧代码把“临时文件名约定”误当成“在途状态”：

- `list_paths()` 与 `_find_by_ino()` 都用 `name.startswith(".pickup-tmp-")` 跳过文件；
- 启动恢复 `_sweep_temp_files()` 用 `rglob(".pickup-tmp-*.part")` **无条件 unlink**。

但临时名只是写盘阶段的命名约定：一旦 `os.replace(tmp, target)` 生效，盘上文件的
最终名字就是请求里的目标路径。若目标路径本身就带此前缀/后缀，成功发布的原件在盘上
依然叫 `.pickup-tmp-*.part`，于是被路径扫描漏掉、被重启清扫误删。系统缺少一个
**显式的“上传是否已发布”事实来源**。

### 1.3 修复前代码的复现实测（git HEAD 版本）

在独立构造卷（含一份 audit 成功记录可确认的 `.part` 原件 + 一份无凭据残片）上运行
修复前的 `storage.py`：

```text
== 旧代码 /api/paths 等价扫描结果 ==
  listed: team-a/regular.txt
  -> .part 原件是否被漏列: True
== 旧代码启动 recover()（含无条件清扫）==
  已确认原件是否被误删: True
  残片是否被删: True
```

## 2. 修复方案

核心原则：**临时文件名不是状态，显式作业登记才是状态。**

1. 新增 `upload_jobs` 表（`tmp_rel, target_rel, state, ...`），状态机
   `streaming → committed / aborted`。`save_upload()` 在创建临时文件**之前**先登记
   `streaming` 作业；流式写盘 + `os.replace` 原子发布成功后，在一个事务里置
   `committed` 并把 `tmp_rel` 同步为最终目标路径。
2. `list_paths()` 与 `_find_by_ino()` 不再按文件名过滤，改为只排除 `streaming`
   作业登记的临时文件。成功发布的原件无论盘上叫什么名字都正常列出、可被 inode 回扫命中。
3. `claim_handle()` 增加在途守卫：对 `streaming` 临时文件领柄返回
   **409 `UPLOAD_IN_PROGRESS`**（尚未发布到归档路径的上传不可领取句柄）。
4. 启动 `recover()` 先结算上传作业、再结算改名日志：
   - 目标路径已是普通文件 → 补记 `committed`，**只改元数据、不动原件**（覆盖
     “`os.replace` 已生效但进程没来得及回上传结果就退出”的窗口）；
   - 目标路径不存在 → 删除临时残片、作业置 `aborted`，该上传不列出、不可领柄。
5. 旧卷兼容 `_sweep_legacy_temp_files()`：对没有 `upload_jobs` 记录的遗留 `.part`
   文件，以 `audit` 表 upload 成功记录的 `(inode, size)`（及 committed 目标 inode）
   为凭据——匹配则保留、按当前路径列出并补登记为 committed（后续重启幂等、不再重复
   处理）；不匹配则按残片清除。

## 3. 运行环境

| 项 | 实测值 |
| --- | --- |
| OS | Debian GNU/Linux 12（内核 6.8） |
| Python | 3.11.2（`/usr/bin/python3`） |
| 依赖 | fastapi 0.165.2、uvicorn 0.56.0、python-multipart 0.0.34、httpx 0.29.0、pytest 9.2.0、ruff 0.17.6、PyYAML 6.0.2 |
| Docker | **本沙箱无 `docker`/`dockerd`/套接字、无 sudo**，Compose 未在本机实际 build/up（见第 7 节余项） |
| 依赖引导 | 系统 Python 无 pip/venv 且家目录不可写；用官方 `get-pip.py --target=/workspace/.pylib` 安装到工作区本地目录，运行时 `PYTHONPATH=/workspace/.pylib` |
| 服务启动 | 与 Dockerfile CMD 完全相同的 `uvicorn app.main:app --host 0.0.0.0 --port 8000` |

## 4. 核对的需求与验证方式

| 需求 | 验证手段 | 结果 |
| --- | --- | --- |
| 成功上传的 `.part` 原件按当前路径列出 | HTTP 上传到 `case/.pickup-tmp-abc123.part` 后 `GET /api/paths` 命中；单测 `test_temp_named_published_original_is_listed_and_downloadable` | ✅ |
| 同件可用原句柄下载 | 现场领柄下载逐字节比对；重启后再次比对一致 | ✅ |
| 重启不再误删已确认原件 | 连续两次重启，原件仍在盘上、列表仍含、句柄 200，`recovery` 为空（幂等） | ✅ |
| 未发布上传不列出、不可领柄、重启清残片 | 专项场景 1：残片清除、列表无此路径、领柄 404/409、作业 `aborted` | ✅ |
| 已发布但未回响应的上传重启保留 | 专项场景 2：作业补记 `committed_after_restart`、原件字节完好、可领柄下载 | ✅ |
| 旧卷可凭成功上传记录确认的原件保留 | 专项场景 3：audit `(ino,size)` 匹配的 `.part` 原件保留、旧句柄可下载；无凭据残片清除 | ✅ |
| 旧卷既有功能不回归 | 真实 `.runtime` 卷以新代码启动，路径清单与既有语义正常 | ✅ |
| 改名中断/外部 kill 恢复不回归 | `full_verify.py` 63 项全过（含两个 rename 崩溃窗口 + `kill -9`） | ✅ |
| 同内容替换作废旧句柄（410） | 功能套件 + demo 第 7–9 步 | ✅ |
| Docker Compose 启动、`/docs` 演示 | YAML 校验通过；同款 uvicorn 命令下 `/docs` 200、`/openapi.json` 17 路径 | ✅ 配置与同款运行；⚠️ 未跑 docker 引擎 |

## 5. 测试产物（均在仓库内）

- `docs/unit-test-output.txt` —— `pytest tests/ -v`：**16 passed**。
- `docs/verification-output.txt` —— `scripts/full_verify.py` 完整输出：**63 passed / 0 failed**。
- `docs/upload-crash-output.txt` —— `scripts/upload_crash_verify.py` 完整输出：**25 passed / 0 failed**。
- `docs/demo-output.txt` —— `scripts/demo.sh` 对 `:8000` 服务的完整 curl 实录。
- `.runtime/` 下另留各演练卷、进程日志与 `summary.json`（git 忽略）。

复现命令：

```bash
PYTHONPATH=/workspace/.pylib python3 -m ruff check app scripts tests      # All checks passed
PYTHONPATH=/workspace/.pylib:/workspace python3 -m pytest tests/ -q        # 16 passed
PYTHONPATH=/workspace/.pylib:/workspace python3 scripts/e2e_check.py functional --base-url http://127.0.0.1:8000  # 37/37
PYTHONPATH=/workspace/.pylib:/workspace python3 scripts/full_verify.py     # 63/63
PYTHONPATH=/workspace/.pylib:/workspace python3 scripts/upload_crash_verify.py  # 25/25
```

## 6. 关键实测证据

### 6.1 缺陷现场（目标路径本身为 `.part` 名字）的修复后行为

```text
== 上传到 .pickup-tmp- 开头 .part 结尾的目标路径 ==
{"ok": true, "path": "case/.pickup-tmp-abc123.part", ..., "replaced": false}
== /api/paths 是否列出它（旧 bug：漏掉）==
listed: ['case/.pickup-tmp-abc123.part']
== 领句柄并用原句柄下载 ==
✔ 原句柄下载一致
# 重启 ×2 之后：
healthz.recovery: []
ls: case/.pickup-tmp-abc123.part          # 原件仍在盘上
/api/paths: ['case/.pickup-tmp-abc123.part']
✔ 第二次重启后仍字节一致 (22 bytes)
```

### 6.2 上传中断专项的恢复决策（`docs/upload-crash-output.txt`）

```text
recovery = [
  {"kind": "upload_recovery", "job_id": 1, "decision": "aborted_unpublished",
   "path": "unpublished/final.bin", "fragment_removed": true},
  {"kind": "upload_recovery", "job_id": 2, "decision": "committed_after_restart",
   "path": "published/report.txt", "kept": true},
  {"kind": "legacy_temp_sweep", "decision": "confirmed_kept_and_fragments_removed",
   "kept": ["legacy/.pickup-tmp-legacy.part"], "removed": ["legacy/.pickup-tmp-orphan.part"]}]
[PASS] 场景1 未发布作业重启后标记 aborted / 残片清除 / 不可领柄
[PASS] 场景2 已发布作业重启后补记 committed / 原件保留 / 可领柄下载
[PASS] 场景3 旧卷 .part 原件保留、旧句柄可下载；无凭据残片被清
[PASS] 场景4 .part 目标路径 HTTP 上传后列出、领柄、下载全链路
[PASS] 第二次重启无新增恢复动作（幂等）
== UPLOAD CRASH VERIFY: 25 passed, 0 failed, 25 total ==
```

### 6.3 改名中断与外部 kill 无回归

`full_verify.py` 末尾：`== FULL VERIFY SUMMARY: 63 passed, 0 failed, 63 total ==`，
覆盖 `after_fs_rename`（finalized_effective_rename）、`after_journal`
（aborted_before_rename）两个精确崩溃窗口与外部 SIGKILL 后重启。

### 6.4 单元测试（16 个）

新增/改写的关键用例：

- `test_temp_named_published_original_is_listed_and_downloadable` —— 临时名原件不被漏列；
- `test_in_flight_temp_fragment_is_hidden_and_not_claimable` —— 在途残片隐藏且领柄 409；
- `test_recovery_keeps_published_upload_after_crash_before_response` —— 发布后退出保留；
- `test_recovery_removes_unpublished_fragment` —— 未发布残片清除；
- `test_legacy_temp_named_original_confirmed_by_audit_is_kept` —— 旧卷 audit 凭据保留；
- `test_legacy_unconfirmed_temp_fragment_is_removed` —— 旧卷无凭据残片清除；
- 既有改名/替换/路径安全/rename 崩溃窗口用例全部保留并通过。

## 7. 改动核对（完工自查）

- `app/storage.py`：新增 `upload_jobs` 表与作业状态机；`list_paths`/`_find_by_ino`
  改为按在途作业过滤；`claim_handle` 加在途守卫；`recover()` 拆分为上传恢复 →
  旧卷清扫 → 改名恢复；新增 `_recover_upload_jobs`、`_sweep_legacy_temp_files`、
  `_confirmed_upload_identities`、`_is_in_flight` 等方法。
- `app/main.py`：接口描述补上传中断语义（无路由签名变化，17 条 OpenAPI 路径不变）。
- `tests/test_storage.py`：9 → 16 个用例。
- `scripts/upload_crash_verify.py`：新增 25 项专项演练（可重复执行，自建临时卷）。
- `requirements-dev.txt`：补上实际使用但原先漏写的 `pytest`、`ruff`。
- `ruff check app scripts tests` 全过；`docker-compose.yml` PyYAML 解析通过；
  所有演练进程已停止、端口已释放。

## 8. 余项与限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：环境无 Docker 引擎/套接字且无 sudo。
   已完成 YAML 静态校验、Dockerfile 标准性核对、依赖 wheel 兼容性确认，并用
   Dockerfile CMD 的同一条 uvicorn 命令（`--host 0.0.0.0 --port 8000`、
   `PICKUP_DATA_DIR` 指向持久目录）跑完全部功能与崩溃实测。在有 Docker 的机器上
   `docker compose up -d --build` 后访问 `http://localhost:8000/docs` 即可复现。
2. **工作区自带的 `.runtime` 旧卷是解包产物**：其 SQLite 记录的 inode 与当前盘上
   inode 天然不一致（解包会重新分配 inode），新旧代码都无法仅凭 inode 解析这些卷里
   的旧句柄——这是卷被复制/解包导致的既有事实，非本次回归。真实 Docker 命名卷重启
   不经过复制、inode 稳定；本次所有恢复语义均在 inode 稳定的卷上验证通过。
3. 旧卷确认采用 `(inode, size)` 双匹配而非内容哈希：在本地文件系统上 inode 是文件
   身份的权威标识，叠加 size 降低 inode 复用语境的误判概率；未引入对 `xattr` 的依赖。
4. 故障注入端点 `/_test/crash-rename` 仍由 `PICKUP_ENABLE_TEST_HOOKS=1` 门控，
   生产建议置 `0`。服务仍为内网单实例定位：无鉴权/TLS、无分片/断点续传。
