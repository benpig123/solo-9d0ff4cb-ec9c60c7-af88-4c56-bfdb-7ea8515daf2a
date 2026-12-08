"""存储层核心语义的离线单元测试（不启动 HTTP 服务）。

运行：.venv/bin/pytest -q
"""

from __future__ import annotations

import io
import os

import pytest

from app.storage import (
    JOB_COMMITTED,
    JOB_STREAMING,
    JOURNAL_PREPARED,
    TEMP_PREFIX,
    TEMP_SUFFIX,
    Storage,
    StorageError,
)


@pytest.fixture()
def storage(tmp_path):
    s = Storage(tmp_path / "volume")
    yield s
    s.close()


def _upload(storage: Storage, path: str, data: bytes) -> dict:
    return storage.save_upload(path, io.BytesIO(data))


def test_upload_claim_download_roundtrip(storage: Storage):
    data = "原件内容-中文-🔥".encode()
    up = _upload(storage, "top/dir/f.txt", data)
    assert up["size"] == len(data)
    assert up["replaced"] is False

    claimed = storage.claim_handle("top/dir/f.txt")
    row = storage.get_handle_row(claimed["handle"])
    target = storage.resolve_download(row)
    assert target.read_bytes() == data
    assert target.relative_to(storage.archive_root).as_posix() == "top/dir/f.txt"


def test_upload_job_marked_committed_and_no_streaming_left(storage: Storage):
    _upload(storage, "top/a.txt", b"hello")
    with storage._lock:
        states = [
            r["state"]
            for r in storage._db.execute("SELECT state FROM upload_jobs").fetchall()
        ]
    assert states == [JOB_COMMITTED]


def test_temp_named_published_original_is_listed_and_downloadable(storage: Storage):
    """回归：成功上传后原件在盘上仍叫 .pickup-tmp-*.part 时，必须按当前路径列出，
    且能领句柄、凭句柄下载（旧实现按文件名前缀跳过并在重启时误删）。"""
    data = b"published-but-still-temp-named\n" * 4
    up = _upload(storage, "keep/demo.txt", data)
    target = storage.archive_root / "keep" / "demo.txt"
    # 模拟旧版本/异常留下的盘上事实：原件被改名成临时命名（内容/inode 不变）。
    temp_named = storage.archive_root / "keep" / f"{TEMP_PREFIX}deadbeef{TEMP_SUFFIX}"
    os.rename(target, temp_named)
    ino = temp_named.stat().st_ino
    assert up["ino"] == ino

    listing = storage.list_paths()
    rel = "keep/" + temp_named.name
    listed = {f["path"] for f in listing["files"]}
    assert rel in listed  # 不再按文件名漏掉

    claimed = storage.claim_handle(rel)
    row = storage.get_handle_row(claimed["handle"])
    downloaded = storage.resolve_download(row)
    assert downloaded.read_bytes() == data
    assert downloaded.stat().st_ino == ino


def test_in_flight_temp_fragment_is_hidden_and_not_claimable(storage: Storage):
    """尚未发布到归档路径的上传：残片不能列出、不能领句柄。"""
    target_rel = "inflight/pending.bin"
    target = storage.archive_root / target_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{TEMP_PREFIX}abc123{TEMP_SUFFIX}"
    tmp.write_bytes(b"partial-bytes")
    tmp_rel = tmp.relative_to(storage.archive_root).as_posix()

    with storage._lock:
        storage._db.execute(
            "INSERT INTO upload_jobs(tmp_rel, target_rel, state, created_at) "
            "VALUES (?, ?, ?, 't')",
            (tmp_rel, target_rel, JOB_STREAMING),
        )
        storage._db.commit()

    listed = {f["path"] for f in storage.list_paths()["files"]}
    assert tmp_rel not in listed
    assert target_rel not in listed
    with pytest.raises(StorageError) as ei:
        storage.claim_handle(tmp_rel)
    assert ei.value.status == 409
    assert ei.value.code == "UPLOAD_IN_PROGRESS"


def test_recovery_keeps_published_upload_after_crash_before_response(storage: Storage):
    """进程在 os.replace 生效后、置 committed/回响应前退出：重启保留原件。"""
    target_rel = "crash/published.txt"
    payload = b"already-on-disk-at-target"
    target = storage.archive_root / target_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{TEMP_PREFIX}pub1{TEMP_SUFFIX}"
    tmp.write_bytes(payload)
    tmp_rel = tmp.relative_to(storage.archive_root).as_posix()
    with storage._lock:
        cur = storage._db.execute(
            "INSERT INTO upload_jobs(tmp_rel, target_rel, state, created_at) "
            "VALUES (?, ?, ?, 't')",
            (tmp_rel, target_rel, JOB_STREAMING),
        )
        job_id = int(cur.lastrowid)
        storage._db.commit()
    # 模拟原子发布已落盘（tmp 已被 replace 带走）
    os.replace(tmp, target)
    assert not tmp.exists()

    actions = storage.recover()
    act = next(a for a in actions if a.get("job_id") == job_id)
    assert act["decision"] == "committed_after_restart"
    assert target.is_file() and target.read_bytes() == payload
    with storage._lock:
        state = storage._db.execute(
            "SELECT state FROM upload_jobs WHERE id = ?", (job_id,)
        ).fetchone()["state"]
    assert state == JOB_COMMITTED

    # 恢复后可按当前路径列出、领句柄、下载
    assert target_rel in {f["path"] for f in storage.list_paths()["files"]}
    h = storage.claim_handle(target_rel)["handle"]
    _row, got = storage.resolve_handle_for_download(h)
    assert got.read_bytes() == payload


def test_recovery_removes_unpublished_fragment(storage: Storage):
    """尚未发布的上传：重启清掉残片、作业 aborted，路径不可见。"""
    target_rel = "crash/unpublished.bin"
    target = storage.archive_root / target_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{TEMP_PREFIX}frag1{TEMP_SUFFIX}"
    tmp.write_bytes(b"only-partial")
    tmp_rel = tmp.relative_to(storage.archive_root).as_posix()
    with storage._lock:
        cur = storage._db.execute(
            "INSERT INTO upload_jobs(tmp_rel, target_rel, state, created_at) "
            "VALUES (?, ?, ?, 't')",
            (tmp_rel, target_rel, JOB_STREAMING),
        )
        job_id = int(cur.lastrowid)
        storage._db.commit()

    actions = storage.recover()
    act = next(a for a in actions if a.get("job_id") == job_id)
    assert act["decision"] == "aborted_unpublished"
    assert act["fragment_removed"] is True
    assert not tmp.exists()
    assert not target.exists()
    assert tmp_rel not in {f["path"] for f in storage.list_paths()["files"]}
    with storage._lock:
        state = storage._db.execute(
            "SELECT state FROM upload_jobs WHERE id = ?", (job_id,)
        ).fetchone()["state"]
    assert state == "aborted"


def test_legacy_temp_named_original_confirmed_by_audit_is_kept(storage: Storage):
    """旧卷：.part 文件能凭 audit 成功上传记录确认（inode 一致）→ 保留并列出。"""
    rel = "legacy/keep-me.txt"
    target = storage.archive_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = b"legacy confirmed original"
    target.write_bytes(payload)
    ino = target.stat().st_ino
    # 旧版审计记录（成功上传凭据）
    storage.audit("upload", path=rel, size=len(payload), ino=ino, replaced=False)
    # 原件后来仍以临时命名留在盘上（旧实现重启会误删）
    temp_named = storage.archive_root / "legacy" / f"{TEMP_PREFIX}old{TEMP_SUFFIX}"
    os.rename(target, temp_named)
    temp_rel = temp_named.relative_to(storage.archive_root).as_posix()

    actions = storage.recover()
    sweep = [a for a in actions if a.get("kind") == "legacy_temp_sweep"]
    assert sweep and temp_rel in sweep[0]["kept"]
    assert temp_named.is_file()  # 原件保住了
    assert temp_rel in {f["path"] for f in storage.list_paths()["files"]}
    h = storage.claim_handle(temp_rel)["handle"]
    _row, got = storage.resolve_handle_for_download(h)
    assert got.read_bytes() == payload


def test_legacy_unconfirmed_temp_fragment_is_removed(storage: Storage):
    """旧卷：没有任何成功上传记录可确认的 .part 残片 → 重启删除。"""
    d = storage.archive_root / "legacy"
    d.mkdir(parents=True, exist_ok=True)
    frag = d / f"{TEMP_PREFIX}orphan{TEMP_SUFFIX}"
    frag.write_bytes(b"no-success-record")
    frag_rel = frag.relative_to(storage.archive_root).as_posix()

    actions = storage.recover()
    sweep = [a for a in actions if a.get("kind") == "legacy_temp_sweep"]
    assert sweep and frag_rel in sweep[0]["removed"]
    assert not frag.exists()


def test_rename_keeps_handle_and_rewrites_clean_path(storage: Storage):
    _upload(storage, "oldtop/sub/a.bin", b"abc" * 100)
    h = storage.claim_handle("oldtop/sub/a.bin")
    row = storage.get_handle_row(h["handle"])

    result = storage.rename_top_dir("oldtop", "newtop")
    assert result["handles_updated"] == 1

    row = storage.get_handle_row(h["handle"])
    # 路径提示必须是干净的单斜杠，不能出现 new//sub
    assert row["path"] == "newtop/sub/a.bin"
    assert row["status"] == "active"

    target = storage.resolve_download(row)
    assert target.read_bytes() == b"abc" * 100
    assert not (storage.archive_root / "oldtop").exists()
    assert (storage.archive_root / "newtop" / "sub" / "a.bin").is_file()


def test_identical_content_replacement_revokes_old_handle(storage: Storage):
    payload = b"same bytes no matter what"
    _upload(storage, "repl/d.txt", payload)
    h_old = storage.claim_handle("repl/d.txt")["handle"]
    assert storage.resolve_download(storage.get_handle_row(h_old)).read_bytes() == payload

    # 同路径、同字节再次上传
    up2 = _upload(storage, "repl/d.txt", payload)
    assert up2["replaced"] is True
    assert up2["revoked_handles"] == 1

    row = storage.get_handle_row(h_old)
    assert row["status"] == "revoked"
    with pytest.raises(StorageError) as ei:
        storage.resolve_handle_for_download(h_old)
    assert ei.value.status == 410
    assert ei.value.code == "HANDLE_REVOKED"

    h_new = storage.claim_handle("repl/d.txt")["handle"]
    _row, target = storage.resolve_handle_for_download(h_new)
    assert target.read_bytes() == payload


def test_reupload_creates_new_inode(storage: Storage):
    _upload(storage, "x/f", b"v1")
    ino1 = (storage.archive_root / "x/f").stat().st_ino
    _upload(storage, "x/f", b"v1")  # 同内容也必须换 inode
    ino2 = (storage.archive_root / "x/f").stat().st_ino
    assert ino1 != ino2


def test_path_traversal_rejected(storage: Storage):
    with pytest.raises(StorageError) as ei:
        storage.resolve_path("../../etc/passwd")
    assert ei.value.status == 400
    with pytest.raises(StorageError):
        storage.claim_handle("/etc/passwd")


def test_rename_validation(storage: Storage):
    _upload(storage, "t/f", b"x")
    with pytest.raises(StorageError) as e1:
        storage.rename_top_dir("missing", "x")
    assert e1.value.status == 404
    with pytest.raises(StorageError) as e2:
        storage.rename_top_dir("t", "a/b")
    assert e2.value.status == 400
    _upload(storage, "other/f", b"y")
    with pytest.raises(StorageError) as e3:
        storage.rename_top_dir("t", "other")
    assert e3.value.status == 409


def _prepare_journal(storage: Storage, old: str, new: str) -> int:
    with storage._lock:
        cur = storage._db.execute(
            "INSERT INTO rename_journal(old_name, new_name, state, created_at) "
            "VALUES (?, ?, ?, 't')",
            (old, new, JOURNAL_PREPARED),
        )
        storage._db.commit()
        return int(cur.lastrowid)


def test_recovery_finalizes_effective_rename(storage: Storage):
    """模拟进程死在 os.rename 之后、收尾事务之前：盘上已是新名。"""
    _upload(storage, "mid/sub/f.txt", b"mid")
    h = storage.claim_handle("mid/sub/f.txt")["handle"]
    jid = _prepare_journal(storage, "mid", "mid2")
    os.rename(storage.archive_root / "mid", storage.archive_root / "mid2")

    actions = storage.recover()
    action = next(
        a for a in actions
        if a.get("kind") == "rename_recovery" and a["journal_id"] == jid
    )
    assert action["decision"] == "finalized_effective_rename"
    assert action["handles_updated"] == 1

    row = storage.get_handle_row(h)
    assert row["path"] == "mid2/sub/f.txt"
    assert storage.resolve_download(row).read_bytes() == b"mid"


def test_recovery_aborts_rename_never_on_disk(storage: Storage):
    """模拟进程死在 journal 之后、os.rename 之前：盘上仍是旧名。"""
    _upload(storage, "pre/f.txt", b"pre")
    h = storage.claim_handle("pre/f.txt")["handle"]
    jid = _prepare_journal(storage, "pre", "pre2")

    actions = storage.recover()
    action = next(
        a for a in actions
        if a.get("kind") == "rename_recovery" and a["journal_id"] == jid
    )
    assert action["decision"] == "aborted_before_rename"

    row = storage.get_handle_row(h)
    assert row["path"] == "pre/f.txt"  # 未被改写
    assert storage.resolve_download(row).read_bytes() == b"pre"
    assert (storage.archive_root / "pre" / "f.txt").is_file()
    assert not (storage.archive_root / "pre2").exists()


def test_startup_sweeps_stale_temp_files(storage: Storage):
    """无 upload_jobs 跟踪、也无成功记录的残片仍会在启动时清掉。"""
    stale = storage.archive_root / "top" / f"{TEMP_PREFIX}deadbeef{TEMP_SUFFIX}"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"partial")
    storage.recover()
    assert not stale.exists()
