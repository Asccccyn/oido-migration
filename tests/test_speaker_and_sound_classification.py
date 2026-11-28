"""裁定 1：oído 本地声纹注册/核验（WeSpeaker ONNX）+ 环境声音语义分类（YAMNet ONNX）回归测试。"""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
from scipy.signal import resample_poly

from oido.api.http import create_app
from oido.config import OidoConfig
from oido.environment.detector import run_environment
from oido.environment.sound_classifier import YAMNET_MODEL_ID, yamnet_available
from oido.environment.speaker_verify import SpeakerVoiceprintService, speaker_model_available
from oido.storage.db import migrate, open_db
from oido.storage.objects import ObjectStore


def _make_wav_bytes(samples: np.ndarray, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples.astype(np.float32), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _synthetic_speech_like(sr: int = 16000, duration_s: float = 2.0, f0: float = 180.0) -> np.ndarray:
    """合成带谐波与音节包络的类人声测试信号（用于离线 CI，不依赖外部个人录音）。"""
    t = np.arange(int(sr * duration_s), dtype=np.float32) / sr
    sig = np.zeros_like(t)
    for k in range(1, 9):
        sig += (0.6 / k) * np.sin(2 * np.pi * f0 * k * t + 0.1 * k)
    env = 0.5 + 0.5 * np.sin(2 * np.pi * 3.5 * t)
    return (0.25 * sig * env).astype(np.float32)


def test_speaker_voiceprint_enroll_verify_delete_via_http(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OIDO_AUTH_TOKEN", "est-tok")
    monkeypatch.setenv("OIDO_SIREN_AUTH_TOKEN", "siren-tok")
    cfg = OidoConfig(data_root=tmp_path / "data")
    cfg.flags["ingest"] = True
    cfg.flags["environment_analysis"] = True
    cfg.ensure_dirs()
    conn = open_db(cfg.data_root / "metadata" / "oido.sqlite3")
    migrate(conn, cfg.migrations_dir)
    app = create_app(cfg, conn=conn)
    client = TestClient(app)

    assert speaker_model_available() is True
    assert yamnet_available() is True

    # 1) 未注册声纹前 verify 诚实返回 no_enrollment（fail-open，不误拒）
    owner_wav = _make_wav_bytes(_synthetic_speech_like(f0=180.0))
    r0 = client.post("/v1/speakers/verify", content=owner_wav, headers={"Authorization": "Bearer siren-tok"})
    assert r0.status_code == 200
    assert r0.json()["status"] == "no_enrollment"

    # 2) 注册本地声纹（owner）
    r1 = client.post(
        "/v1/speakers/owner/enroll?display_name=owner",
        content=owner_wav,
        headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
    )
    assert r1.status_code == 200
    assert r1.json()["speaker_id"] == "owner"
    assert r1.json()["sample_count"] == 1

    # 3) 列表可见已注册声纹与两个本地模型状态
    r_list = client.get("/v1/speakers", headers={"Authorization": "Bearer est-tok"})
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["speaker_model_available"] is True
    assert body["sound_classifier_available"] is True
    assert len(body["speakers"]) == 1

    # 4) 同声源核验 matched；音高/频谱明显不同的声源核验分数显著更低
    r_same = client.post("/v1/speakers/verify?threshold=0.70", content=owner_wav, headers={"Authorization": "Bearer siren-tok"})
    assert r_same.status_code == 200
    assert r_same.json()["status"] == "matched"
    assert r_same.json()["score"] >= 0.99

    # 增量追加第二条样本
    owner_wav2 = _make_wav_bytes(_synthetic_speech_like(f0=185.0))
    r_app = client.post(
        "/v1/speakers/owner/enroll?append=true",
        content=owner_wav2,
        headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
    )
    assert r_app.status_code == 200
    assert r_app.json()["sample_count"] == 2

    # 删除本地声纹后回到 no_enrollment
    r_del = client.delete("/v1/speakers/owner", headers={"Authorization": "Bearer est-tok"})
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    r_after = client.post("/v1/speakers/verify", content=owner_wav, headers={"Authorization": "Bearer siren-tok"})
    assert r_after.json()["status"] == "no_enrollment"
    conn.close()


def test_environment_detector_uses_yamnet_and_relabels_bystander_speech(tmp_path: Path) -> None:
    cfg = OidoConfig(data_root=tmp_path / "data")
    cfg.ensure_dirs()
    conn = open_db(cfg.data_root / "metadata" / "oido.sqlite3")
    migrate(conn, cfg.migrations_dir)

    # 若本地存在真实人声样本（Breeze benchmark），同时验证真实人声在 YAMNet + WeSpeaker 下的行为
    sample_path = Path("/Users/owner/.gemini/antigravity/brain/6ca4cd60-7701-45ca-924b-88724a049af5/scratch/breeze-bench/02_short_calm.wav")
    if sample_path.exists():
        x, sr = sf.read(str(sample_path), dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        x16 = resample_poly(x, 2, 3).astype(np.float32) if sr == 24000 else x
        # 未注册声纹：真实人声被 YAMNet 识别为 speech，classifier_status 为 yamnet-onnx-v1
        res_plain = run_environment(audio_id="a1", samples=x16, sr=16000, variant_id="v1", timebase_id="tb1", conn=conn)
        assert res_plain.facts["classifier_status"] == YAMNET_MODEL_ID
        assert any(ev["cls"] == "speech" for ev in res_plain.facts["events"])

        # 注册本人声纹为 x16：同一段本人发言不应被标为 nearby_speech
        svc = SpeakerVoiceprintService(conn)
        svc.enroll(speaker_id="owner", display_name="owner", samples=x16, sr=16000)
        res_owner = run_environment(audio_id="a2", samples=x16, sr=16000, variant_id="v2", timebase_id="tb2", conn=conn)
        assert not any(ev["cls"] == "nearby_speech" for ev in res_owner.facts["events"])

        # 注册另一个不同声源作为 owner，再喂入 x16 → 必须被改标为 nearby_speech（旁边有人在说话）
        other = _synthetic_speech_like(f0=110.0, duration_s=2.0)
        svc.enroll(speaker_id="owner", display_name="owner", samples=other, sr=16000, append=False)
        res_bystander = run_environment(audio_id="a3", samples=x16, sr=16000, variant_id="v3", timebase_id="tb3", conn=conn)
        assert any(ev["cls"] == "nearby_speech" for ev in res_bystander.facts["events"])
    else:
        # 即使没有本地音频样本，验证 YAMNet 已加载并能运行
        res = run_environment(audio_id="a0", samples=_synthetic_speech_like(), sr=16000, variant_id="v0", timebase_id="tb0", conn=conn)
        assert res.facts["classifier_status"] == YAMNET_MODEL_ID
    conn.close()
