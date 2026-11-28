"""P6 环境观察分析测试（信号级检测、低优先级不阻塞深听、排队合并、取消与 Siren 主体隔离）。"""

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
from oido.service.analyses import AnalysisService
from oido.service.assets import AssetService
from oido.service.ingest import IngestService
from oido.service.variants import VariantService
from oido.storage.db import migrate, open_db
from oido.storage.objects import ObjectStore
from oido.workers import analysis_worker


def _make_wav(duration_s: float, *, sr: int = 16000, ambient_amp: float = 0.0, burst: tuple[float, float, float, float] | None = None) -> bytes:
    """合成 16k mono PCM16 WAV：可选持续低频底噪 + 指定起止秒的短促突发音（start, end, freq_hz, amp）。"""
    n = int(duration_s * sr)
    samples = bytearray(n * 2)
    for i in range(n):
        t = i / sr
        val = ambient_amp * math.sin(2.0 * math.pi * 180.0 * t)
        if burst is not None:
            b0, b1, freq, amp = burst
            if b0 <= t < b1:
                val += amp * math.sin(2.0 * math.pi * freq * t)
        clamped = max(-1.0, min(1.0, val))
        struct.pack_into("<h", samples, i * 2, int(clamped * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(samples))
    return buf.getvalue()


def _make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, env_flag: bool = True):
    monkeypatch.setenv("OIDO_AUTH_TOKEN", "est-secret")
    monkeypatch.setenv("OIDO_SIREN_AUTH_TOKEN", "siren-secret")
    cfg = OidoConfig(
        data_root=tmp_path,
        flags={"ingest": True, "offline_analysis": True, "mcp_tools": False, "environment_analysis": env_flag},
    )
    cfg.ensure_dirs()
    conn = open_db(tmp_path / "metadata" / "oido.db")
    migrate(conn, cfg.migrations_dir)
    app = create_app(cfg, conn)
    client = TestClient(app)
    return cfg, conn, client


def test_environment_flag_gating_and_siren_namespace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, conn, client = _make_env(tmp_path, monkeypatch, env_flag=False)
    try:
        wav = _make_wav(1.5, ambient_amp=0.05)
        r = client.post(
            "/v1/audio:ingest",
            content=wav,
            headers={"authorization": "Bearer siren-secret", "x-oido-audio-ref": "siren:env_call1_1", "x-oido-mime": "audio/wav"},
        )
        assert r.status_code == 200
        # flag 关着时明确 503 SERVICE_DISABLED
        denied = client.post(
            "/v1/analyses",
            json={"audio_ref": "siren:env_call1_1", "profile": "environment", "wait_ms": 1000},
            headers={"authorization": "Bearer siren-secret"},
        )
        assert denied.status_code == 503
        # est 主体不能读写 siren 命名空间（即使对已开启的 prosody 也是 404 not_visible）
        forbidden = client.post(
            "/v1/analyses",
            json={"audio_ref": "siren:env_call1_1", "profile": "prosody"},
            headers={"authorization": "Bearer est-secret"},
        )
        assert forbidden.status_code == 404
    finally:
        conn.close()


def test_environment_signal_detection_continuous_and_short_burst(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, conn, client = _make_env(tmp_path, monkeypatch, env_flag=True)
    try:
        # 2 秒窗口：低频持续背景 + 0.8s–1.15s 短促高能量事件（模拟两次汇总之间的短猫叫）
        wav = _make_wav(2.0, ambient_amp=0.03, burst=(0.80, 1.15, 950.0, 0.35))
        ing = client.post(
            "/v1/audio:ingest",
            content=wav,
            headers={"authorization": "Bearer siren-secret", "x-oido-audio-ref": "siren:env_call2_1", "x-oido-mime": "audio/wav"},
        )
        assert ing.status_code == 200

        res = client.post(
            "/v1/analyses",
            json={"audio_ref": "siren:env_call2_1", "profile": "environment", "wait_ms": 2000},
            headers={"authorization": "Bearer siren-secret"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["profile"] == "environment"
        assert body["state"] == "ready"
        env = body["environment"]
        assert env["classifier_status"] in ("signal_level_only", "yamnet-onnx-v1")
        assert 1950 <= env["analyzed_ms"] <= 2050
        events = env["events"]
        cont = [e for e in events if e["duration"] == "continuous"]
        short = [e for e in events if e["duration"] == "short"]
        assert len(cont) == 1
        assert cont[0]["cls"] == "low_freq_ambient"
        assert len(short) == 1
        assert short[0]["cls"] == "short_transient_sound"
        assert 750 <= short[0]["start_ms"] <= 850
        assert 1100 <= short[0]["end_ms"] <= 1220

        # GET /v1/analyses/{id} 返回一致结果；/prosody 明确拒绝
        fetched = client.get(f"/v1/analyses/{body['analysis_id']}", headers={"authorization": "Bearer siren-secret"})
        assert fetched.status_code == 200
        assert fetched.json()["environment"]["events"] == events
        bad_page = client.get(f"/v1/analyses/{body['analysis_id']}/prosody", headers={"authorization": "Bearer siren-secret"})
        assert bad_page.status_code == 422
    finally:
        conn.close()


def test_environment_low_priority_and_coalescing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, conn, client = _make_env(tmp_path, monkeypatch, env_flag=True)
    try:
        wav1 = _make_wav(1.0, ambient_amp=0.04)
        wav2 = _make_wav(1.0, ambient_amp=0.05)
        wav_user = _make_wav(1.0, burst=(0.1, 0.8, 220.0, 0.3))
        for tok, ref, data in [
            ("siren-secret", "siren:env_c3_1", wav1),
            ("siren-secret", "siren:env_c3_2", wav2),
            ("est-secret", "est:user_voice_1", wav_user),
        ]:
            r = client.post("/v1/audio:ingest", content=data, headers={"authorization": f"Bearer {tok}", "x-oido-audio-ref": ref, "x-oido-mime": "audio/wav"})
            assert r.status_code == 200

        # 先排队两个环境窗口（后一个自动合并取消前一个），再排队一条用户深听 prosody
        env1 = client.post("/v1/analyses", json={"audio_ref": "siren:env_c3_1", "profile": "environment", "wait_ms": 0}, headers={"authorization": "Bearer siren-secret"}).json()["analysis_id"]
        env2 = client.post("/v1/analyses", json={"audio_ref": "siren:env_c3_2", "profile": "environment", "wait_ms": 0}, headers={"authorization": "Bearer siren-secret"}).json()["analysis_id"]
        user_run = client.post("/v1/analyses", json={"audio_ref": "est:user_voice_1", "profile": "prosody", "wait_ms": 0}, headers={"authorization": "Bearer est-secret"}).json()["analysis_id"]

        # 验证排队合并：env1 已被新窗口 env2 取消
        s1 = conn.execute("SELECT status FROM analysis_runs WHERE analysis_id = ?", (env1,)).fetchone()["status"]
        assert s1 == "cancelled"

        # worker 领取下一任务：尽管 env2 创建更早，用户深听 user_run 必须先执行！
        objects = ObjectStore(cfg.data_root)
        assets = AssetService(conn, objects)
        analyses = AnalysisService(conn)
        variants = VariantService(conn, objects)
        ingest = IngestService(conn, assets)

        first = analysis_worker.process_one(conn=conn, analyses=analyses, variants=variants, ingest=ingest, objects=objects)
        assert first is not None
        assert first["analysis_id"] == user_run

        second = analysis_worker.process_one(conn=conn, analyses=analyses, variants=variants, ingest=ingest, objects=objects)
        assert second is not None
        assert second["analysis_id"] == env2
        assert second["status"] == "succeeded"
    finally:
        conn.close()
