"""P7（四仓合并审计 20261106）·O 仓隔离故障补证（非生产；tempdir + 真实故障注入）。

审计只给了静态缺口，按执行指令先补真实故障证据、再核现有消费者，不新增机制：

1. 直接 DELETE 失败（对象删除 OSError）：意图是否持久、读取/任务是否被阻断、
   重入是否收口（现有消费者=request_delete 幂等重入，由 E→O 删除重试链驱动）。
2. ingest 写库崩溃（意图已登记、资产行未落）：写前意图行是否可被 cleanup_orphans
   消费（现有消费者=下次上传的自愈清扫，带 300s 宽限）。
3. 真实进程中断：子进程登记意图后写入中途 SIGKILL——父进程用同一库/目录复算，
   验证孤儿文件可被现有 cleanup_orphans 枚举回收，无需新增启动清扫。
"""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from oido.config import OidoConfig
from oido.service.assets import AssetService
from oido.service.ingest import IngestService
from oido.storage.db import migrate, open_db
from oido.storage.objects import ObjectStore


class FaultyObjectStore(ObjectStore):
    """故障注入：对指定 key 的 delete 抛 OSError（真实 IO 错误形状，不 mock 业务）。"""

    def __init__(self, root, fail_keys: set[str]):
        super().__init__(root)
        self.fail_keys = fail_keys

    def delete(self, key: str) -> None:
        if key in self.fail_keys:
            raise OSError(5, "injected I/O error")
        super().delete(key)


def _make(tmp_path, store=None):
    conn = open_db(tmp_path / "metadata" / "oido.sqlite3")
    migrate(conn)
    st = store or ObjectStore(tmp_path)
    return conn, st, AssetService(conn, st), IngestService(conn, AssetService(conn, st))


def test_delete_io_failure_intent_survives_and_reentry_completes(tmp_path):
    """直接 DELETE 失败：deletion_requested_pending_cleanup + 幂等重入收口。"""
    conn, objects, assets, ingest = _make(tmp_path)
    created = ingest.ingest(principal="est", audio_ref="est:a", data=b"payload-a")
    aid = created["audio_id"]
    original_key = f"originals/{aid}"
    faulty = FaultyObjectStore(tmp_path, fail_keys={original_key})
    assets_faulty = AssetService(conn, faulty)

    state = assets_faulty.request_delete(aid, principal="est")
    assert state == "deletion_requested_pending_cleanup", "进入目标故障分支（对象删除 OSError）"
    row = conn.execute("SELECT lifecycle FROM audio_assets WHERE audio_id=?", (aid,)).fetchone()
    assert row["lifecycle"] == "deletion_requested", "意图持久化（不假装 tombstoned）"
    assert (tmp_path / original_key).exists(), "失败对象字节仍在（索引保留，重试可枚举）"
    with pytest.raises(Exception):
        assets.get(aid, principal="est"),  # 读取已被第 1 步阻断

    # 重入（现有消费者：E 删除重试链 → DELETE 幂等重入）
    state2 = assets.request_delete(aid, principal="est")
    assert state2 == "tombstoned", "同身份重入收口"
    assert not (tmp_path / original_key).exists(), "字节最终删除"
    conn.close()


def test_ingest_db_crash_orphan_consumed_by_existing_cleanup(tmp_path):
    """写库崩溃补偿失败（文件留下、意图行留下）：cleanup_orphans 可回收。"""
    conn, objects, assets, _ing = _make(tmp_path)
    # 复刻“意图已提交、资产事务失败且补偿 delete 抛 OSError”的现场
    key = "originals/aud_crash1"
    conn.execute("INSERT INTO orphan_objects(object_key, audio_id, owner, created_at) VALUES (?,?,?,?)",
                 (key, "aud_crash1", "est", "2020-01-01T00:00:00Z"))
    conn.commit()
    objects.put_bytes(key, b"orphaned-bytes")
    assert (tmp_path / key).exists()

    out = assets.cleanup_orphans("est", min_age_seconds=0)
    assert out["candidates"] >= 1 and out["resolved"] >= 1, "现有消费者回收登记过的孤儿"
    assert not (tmp_path / key).exists()
    conn.close()


def test_real_sigkill_mid_ingest_orphan_recovered(tmp_path):
    """真实进程中断：子进程登记写前意图、写文件中途被 SIGKILL——父进程用现有
    cleanup_orphans 枚举回收。证明静态缺口有既有消费者，无需启动清扫。"""
    db_path = tmp_path / "metadata" / "oido.sqlite3"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    child = (
        "import os, signal, sys, pathlib\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2] / 'src')!r})\n"
        "from oido.storage.db import open_db\n"
        f"conn = open_db(pathlib.Path({str(db_path)!r}))\n"
        'key = "originals/aud_kill1"\n'
        'conn.execute("INSERT INTO orphan_objects(object_key, audio_id, owner, created_at)"'
        ' " VALUES (?,?,?,?)", (key, "aud_kill1", "est", "2020-01-01T00:00:00Z"))\n'
        "conn.commit()\n"
        f"target = os.path.join({str(tmp_path)!r}, key)\n"
        "os.makedirs(os.path.dirname(target), exist_ok=True)\n"
        "with open(target, \"wb\") as f:\n"
        "    f.write(b\"partial\"); f.flush()\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    proc = subprocess.run([sys.executable, "-c", child], capture_output=True, timeout=15)
    assert proc.returncode == -signal.SIGKILL, f"子进程确实被 SIGKILL（{proc.returncode}）：{proc.stderr[-200:]}"
    assert (tmp_path / "originals" / "aud_kill1").exists(), "半写文件残留（进入目标故障分支）"

    conn = open_db(db_path)
    assets = AssetService(conn, ObjectStore(tmp_path))
    out = assets.cleanup_orphans("est", min_age_seconds=0)
    assert out["resolved"] >= 1, "现有写前意图行 + cleanup_orphans 收口（无需新增启动清扫）"
    assert not (tmp_path / "originals" / "aud_kill1").exists()
    row = conn.execute("SELECT resolved_at FROM orphan_objects WHERE object_key=?",
                       ("originals/aud_kill1",)).fetchone()
    assert row["resolved_at"] is not None, "恢复依据保留（resolved 标记，不清记录）"
    conn.close()
