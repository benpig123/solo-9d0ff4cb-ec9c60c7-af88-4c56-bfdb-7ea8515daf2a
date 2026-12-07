"""存储层核心语义的离线单元测试（不启动 HTTP 服务）。

运行：.venv/bin/pytest -q
"""

from __future__ import annotations

import io
import os

import pytest

from app.storage import (
    JOURNAL_PREPARED,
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
    action = next(a for a in actions if a["journal_id"] == jid)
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
    action = next(a for a in actions if a["journal_id"] == jid)
    assert action["decision"] == "aborted_before_rename"

    row = storage.get_handle_row(h)
    assert row["path"] == "pre/f.txt"  # 未被改写
    assert storage.resolve_download(row).read_bytes() == b"pre"
    assert (storage.archive_root / "pre" / "f.txt").is_file()
    assert not (storage.archive_root / "pre2").exists()


def test_startup_sweeps_stale_temp_files(storage: Storage):
    stale = storage.archive_root / "top" / ".pickup-tmp-deadbeef.part"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"partial")
    storage.recover()
    assert not stale.exists()
