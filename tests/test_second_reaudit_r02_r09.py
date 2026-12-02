"""2026-11-28 第二轮联合复审 R02（短词声纹核验 + 活跃区间证据）与 R09（短期环境资产删除后 TTL 去原音摘要）回归测试。"""

from __future__ import annotations

import io
import math
import struct
import wave
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient
from scipy.signal import resample_poly

from oido.api.http import create_app
from oido.config import OidoConfig
from oido.environment.speaker_verify import MIN_ENROLL_ACTIVE_MS, MIN_VERIFY_ACTIVE_MS
from oido.storage.db import migrate, open_db
from oido.storage.objects import ObjectStore


def _make_wav_bytes(samples: np.ndarray, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples.astype(np.float32), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _make_env_wav(duration_s: float = 2.0, sr: int = 16000) -> bytes:
    n = int(duration_s * sr)
    samples = bytearray(n * 2)
    for i in range(n):
        t = i / sr
        val = 0.03 * math.sin(2.0 * math.pi * 180.0 * t)
        if 0.6 <= t < 1.0:
            val += 0.35 * math.sin(2.0 * math.pi * 920.0 * t)
        struct.pack_into("<h", samples, i * 2, int(max(-1.0, min(1.0, val)) * 32767))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(samples))
    return buf.getvalue()


def _real_speech_16k(tmp_path: Path) -> np.ndarray:
    sample_path = Path(
        "/Users/owner/.gemini/antigravity/brain/6ca4cd60-7701-45ca-924b-88724a049af5/scratch/breeze-bench/02_short_calm.wav"
    )
    if sample_path.exists():
        x, sr = sf.read(str(sample_path), dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        return resample_poly(x, 2, 3).astype(np.float32) if sr == 24000 else x.astype(np.float32)
    import shutil
    import subprocess
    from math import gcd

    assert shutil.which("say"), "macOS say required when fixture wav missing"
    aiff = tmp_path / "speech.aiff"
    subprocess.run(["say", "-o", str(aiff), "今天天气很好，我们一会儿一起去散步吧。"], check=True, timeout=15)
    x, sr = sf.read(str(aiff), dtype="float32")
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr != 16000:
        g = gcd(sr, 16000)
        x = resample_poly(x, 16000 // g, sr // g).astype(np.float32)
    return x.astype(np.float32)


def _setup_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    return cfg, conn, TestClient(app)


def test_r02_short_240ms_utterance_verified_with_interval_evidence_while_enroll_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R02：240ms 有效短词（如“不对。”）可完成真实声纹核验并附活跃区间与 short_window=True；
    <200ms 仍 too_short；登记门限仍保持 800ms 不放水。"""
    assert MIN_VERIFY_ACTIVE_MS == 200
    assert MIN_ENROLL_ACTIVE_MS == 800
    _, conn, client = _setup_client(tmp_path, monkeypatch)
    try:
        speech = _real_speech_16k(tmp_path)
        # 找一段连续有能量的真实人声切片（300ms 保证有效活跃语音在 240–300ms 之间）
        frame = 320
        rms = np.array([float(np.sqrt(np.mean(speech[i : i + frame] ** 2))) for i in range(0, len(speech) - frame, frame)])
        active_indices = np.where(rms >= 0.015)[0]
        assert active_indices.size >= 16
        start_sample = int(active_indices[0] * frame)
        short_260ms = speech[start_sample : start_sample + int(0.26 * 16000)]

        # 登记仍严格拒绝 260ms 短样本（MIN_ENROLL_ACTIVE_MS = 800ms）
        r_short_enroll = client.post(
            "/v1/speakers/owner/enroll",
            content=_make_wav_bytes(short_260ms),
            headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
        )
        assert r_short_enroll.status_code == 422

        # 用完整人声登记
        r_enroll = client.post(
            "/v1/speakers/owner/enroll?display_name=owner",
            content=_make_wav_bytes(speech),
            headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
        )
        assert r_enroll.status_code == 200

        # 260ms 短词（加前后静音）→ 必须进入真实核验，返回 active_intervals_ms 与 short_window=True
        padded_260 = np.concatenate([np.zeros(8000, dtype=np.float32), short_260ms, np.zeros(8000, dtype=np.float32)])
        r_ver = client.post(
            "/v1/speakers/verify?threshold=0.25",
            content=_make_wav_bytes(padded_260),
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert r_ver.status_code == 200
        body = r_ver.json()
        assert body["status"] in ("matched", "bystander"), f"260ms 短词不应再被 too_short 直接判死: {body}"
        assert body["score"] is not None
        assert 200 <= body["effective_speech_ms"] < 400
        assert body["short_window"] is True
        assert isinstance(body["active_intervals_ms"], list) and len(body["active_intervals_ms"]) >= 1
        assert body["active_intervals_ms"][0][0] >= 400  # 前置 500ms 静音被排除

        # 100ms 极短噪声仍返回 too_short
        short_100ms = speech[start_sample : start_sample + int(0.10 * 16000)]
        r_tiny = client.post(
            "/v1/speakers/verify",
            content=_make_wav_bytes(short_100ms),
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert r_tiny.status_code == 200
        assert r_tiny.json()["status"] == "too_short"
    finally:
        conn.close()


def test_r09_temporary_environment_summary_survives_raw_audio_purge_within_ttl_then_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R09：短期环境原音 DELETE 后立即物理清盘，但去原音证据摘要在 TTL 内可按 analysis_id 复核；
    过期自动返回 404；不同主体不可见；正式 standard 资产删除后仍严格 404（F03 不破）。"""
    cfg, conn, client = _setup_client(tmp_path, monkeypatch)
    try:
        wav = _make_env_wav(2.0)

        # 1) 短期环境资产入库 + 同步分析
        ing = client.post(
            "/v1/audio:ingest",
            content=wav,
            headers={
                "Authorization": "Bearer siren-tok",
                "X-Oido-Audio-Ref": "siren:env_r09_1",
                "X-Oido-Mime": "audio/wav",
                "X-Oido-Retention": "temporary",
            },
        )
        assert ing.status_code == 200
        audio_id = ing.json()["audio_id"]

        ana = client.post(
            "/v1/analyses",
            json={"audio_ref": "siren:env_r09_1", "profile": "environment", "wait_ms": 2000},
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert ana.status_code == 200
        ana_body = ana.json()
        analysis_id = ana_body["analysis_id"]
        assert ana_body["environment"]["method"]
        assert ana_body["environment"]["model_version"]

        # 2) 删除意图先提交；在原音清理故障尚未恢复时，摘要仍是真实的
        # 分析结果，但不能宣称原音已物理删除。
        delete_object=ObjectStore.delete
        def fail_original(self,key):
            if key==f'originals/{audio_id}': raise OSError('synthetic temporary cleanup failure')
            return delete_object(self,key)
        monkeypatch.setattr(ObjectStore,'delete',fail_original)
        pending=client.delete(f'/v1/audio/{audio_id}',headers={'Authorization':'Bearer siren-tok'})
        assert pending.json()['lifecycle']=='deletion_requested_pending_cleanup'
        before=client.get(f'/v1/analyses/{analysis_id}',headers={'Authorization':'Bearer siren-tok'})
        assert before.status_code==200 and before.json()['raw_audio_purged'] is False
        assert (cfg.data_root/'originals'/audio_id).exists()
        monkeypatch.setattr(ObjectStore,'delete',delete_object)
        # 同键 DELETE 恢复后原音与解码变体须物理删除。
        deleted = client.delete(
            f"/v1/audio/{audio_id}",
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert deleted.status_code == 200
        assert deleted.json()["lifecycle"] == "tombstoned"
        assert not (cfg.data_root / "originals" / audio_id).exists()
        assert client.get(f"/v1/audio/{audio_id}", headers={"Authorization": "Bearer siren-tok"}).status_code == 404

        # 3) TTL 内 GET /v1/analyses/{analysis_id} 返回 200 去原音只读证据摘要；/prosody 仍 404
        fetched = client.get(
            f"/v1/analyses/{analysis_id}",
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert fetched.status_code == 200
        summary = fetched.json()
        assert summary["analysis_id"] == analysis_id
        assert summary["profile"] == "environment"
        assert summary["state"] == "ready"
        assert summary["raw_audio_purged"] is True
        assert summary["environment"] == ana_body["environment"]
        assert client.get(f"/v1/analyses/{analysis_id}/prosody", headers={"Authorization": "Bearer siren-tok"}).status_code == 404

        # 4) 其他主体（est）绝对不可读 siren 的摘要
        cross = client.get(
            f"/v1/analyses/{analysis_id}",
            headers={"Authorization": "Bearer est-tok"},
        )
        assert cross.status_code == 404

        # 5) TTL 到期后自动失效返回 404 且行被清除
        conn.execute(
            "UPDATE environment_evidence_summaries SET expires_at = '2000-01-01T00:00:00.000Z' WHERE analysis_id = ?",
            (analysis_id,),
        )
        conn.commit()
        expired = client.get(
            f"/v1/analyses/{analysis_id}",
            headers={"Authorization": "Bearer siren-tok"},
        )
        assert expired.status_code == 404
        assert conn.execute(
            "SELECT COUNT(*) c FROM environment_evidence_summaries WHERE analysis_id = ?",
            (analysis_id,),
        ).fetchone()["c"] == 0

        # 6) 正式 standard 资产删除后不得留存摘要（F03 彻底清除不倒退）
        ing_std = client.post(
            "/v1/audio:ingest",
            content=wav,
            headers={
                "Authorization": "Bearer est-tok",
                "X-Oido-Audio-Ref": "est:std_r09_1",
                "X-Oido-Mime": "audio/wav",
                "X-Oido-Retention": "standard",
            },
        )
        assert ing_std.status_code == 200
        std_audio_id = ing_std.json()["audio_id"]
        ana_std = client.post(
            "/v1/analyses",
            json={"audio_ref": "est:std_r09_1", "profile": "environment", "wait_ms": 2000},
            headers={"Authorization": "Bearer est-tok"},
        )
        assert ana_std.status_code == 200
        std_analysis_id = ana_std.json()["analysis_id"]
        assert client.delete(f"/v1/audio/{std_audio_id}", headers={"Authorization": "Bearer est-tok"}).status_code == 200
        assert client.get(f"/v1/analyses/{std_analysis_id}", headers={"Authorization": "Bearer est-tok"}).status_code == 404
    finally:
        conn.close()
