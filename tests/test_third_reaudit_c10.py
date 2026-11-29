"""2026-11-29 第三轮联合复审 C10：无用户读写时，空闲周期清扫（purge_temporary_assets）自动物理删除已过期环境摘要行。"""

from __future__ import annotations

import io
import math
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from oido.api.http import create_app
from oido.config import OidoConfig
from oido.service.assets import AssetService
from oido.storage.db import migrate, open_db
from oido.storage.objects import ObjectStore


def _make_env_wav(duration_s: float = 1.5, sr: int = 16000) -> bytes:
    n = int(duration_s * sr)
    samples = bytearray(n * 2)
    for i in range(n):
        t = i / sr
        val = 0.03 * math.sin(2.0 * math.pi * 180.0 * t)
        if 0.4 <= t < 0.8:
            val += 0.35 * math.sin(2.0 * math.pi * 920.0 * t)
        struct.pack_into("<h", samples, i * 2, int(max(-1.0, min(1.0, val)) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(samples))
    return buf.getvalue()


def test_c10_periodic_purge_deletes_expired_environment_summaries_without_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OIDO_AUTH_TOKEN", "est-tok")
    monkeypatch.setenv("OIDO_SIREN_AUTH_TOKEN", "siren-tok")
    cfg = OidoConfig(
        data_root=tmp_path / "data",
        flags={"ingest": True, "offline_analysis": True, "mcp_tools": False, "environment_analysis": True},
    )
    cfg.ensure_dirs()
    conn = open_db(cfg.data_root / "metadata" / "oido.sqlite3")
    migrate(conn, cfg.migrations_dir)
    app = create_app(cfg, conn=conn)
    client = TestClient(app)
    try:
        wav = _make_env_wav()
        ing = client.post(
            "/v1/audio:ingest",
            content=wav,
            headers={
                "Authorization": "Bearer siren-tok",
                "X-Oido-Audio-Ref": "siren:env_c10_1",
                "X-Oido-Mime": "audio/wav",
                "X-Oido-Retention": "temporary",
            },
        )
        assert ing.status_code == 200
        audio_id = ing.json()["audio_id"]

        ana = client.post(
            "/v1/analyses",
            json={"audio_ref": "siren:env_c10_1", "profile": "environment", "wait_ms": 2000},
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert ana.status_code == 200
        analysis_id = ana.json()["analysis_id"]

        # 删除临时原音 → 生成带 TTL 的去原音摘要行
        assert client.delete(f"/v1/audio/{audio_id}", headers={"Authorization": "Bearer siren-tok"}).status_code == 200
        assert conn.execute("SELECT COUNT(*) c FROM environment_evidence_summaries WHERE analysis_id = ?", (analysis_id,)).fetchone()["c"] == 1
        # 有效期内正常读取返回 200
        assert client.get(f"/v1/analyses/{analysis_id}", headers={"Authorization": "Bearer siren-tok"}).status_code == 200

        # 模拟自然过期（不触发任何 GET 读取）
        conn.execute(
            "UPDATE environment_evidence_summaries SET expires_at = '2000-01-01T00:00:00.000Z' WHERE analysis_id = ?",
            (analysis_id,),
        )
        conn.commit()
        assert conn.execute("SELECT COUNT(*) c FROM environment_evidence_summaries").fetchone()["c"] == 1

        # 调用与 executor 相同的周期清扫入口：无需任何读取，过期摘要行必须从 1 → 0
        assets = AssetService(conn, ObjectStore(cfg.data_root))
        res = assets.purge_temporary_assets(max_age_seconds=180, only_terminal=True)
        assert res["pruned_summaries"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM environment_evidence_summaries").fetchone()["c"] == 0
    finally:
        conn.close()
