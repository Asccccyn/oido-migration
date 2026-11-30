"""裁定 1 + 复审 D11/D12/D17：oído 本地声纹质量门/主体隔离/可取消核验 + YAMNet 锁定类表 + 短期环境资产回归测试。"""

from __future__ import annotations

import io
import shutil
import subprocess
import threading
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi.testclient import TestClient
from scipy.signal import resample_poly

from oido.api.http import create_app
from oido.config import OidoConfig
from oido.environment.detector import run_environment
from oido.environment.sound_classifier import (
    YAMNET_MODEL_ID,
    default_models_dir,
    resolve_class_groups,
    yamnet_available,
)
from oido.environment.speaker_verify import (
    PREPROCESS_VERSION,
    SpeakerVoiceprintService,
    attribute_speaker_ranges,
    extract_active_audio,
    extract_speaker_embedding,
    speaker_model_available,
)
from oido.storage.db import migrate, open_db


def _make_wav_bytes(samples: np.ndarray, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples.astype(np.float32), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _real_speech_16k(tmp_path: Path, text: str = "今天天气很好，我们一会儿一起去散步吧。", voice: str | None = None) -> np.ndarray:
    """获取一段真实人声/语音合成 16k PCM（用于验证真实 YAMNet 人声门禁与 WeSpeaker）。"""
    sample_path = Path(
        "/Users/owner/.gemini/antigravity/brain/6ca4cd60-7701-45ca-924b-88724a049af5/scratch/breeze-bench/02_short_calm.wav"
    )
    if voice is None and sample_path.exists():
        x, sr = sf.read(str(sample_path), dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        return resample_poly(x, 2, 3).astype(np.float32) if sr == 24000 else x.astype(np.float32)
    if shutil.which("say"):
        aiff = tmp_path / f"say_{abs(hash((text, voice)))}.aiff"
        cmd = ["say", "-o", str(aiff)]
        if voice:
            cmd += ["-v", voice]
        cmd.append(text)
        subprocess.run(cmd, check=True, timeout=15)
        x, sr = sf.read(str(aiff), dtype="float32")
        if x.ndim > 1:
            x = x.mean(axis=1)
        if sr != 16000:
            from math import gcd
            g = gcd(sr, 16000)
            x = resample_poly(x, 16000 // g, sr // g).astype(np.float32)
        return x.astype(np.float32)
    raise RuntimeError("No local speech generator available for speech gate test")


def test_yamnet_class_map_resolved_by_stable_mids_no_wrong_labels() -> None:
    """D11：锁定的 yamnet_class_map.csv 十组按稳定 MID 解析，绝无错类映射。"""
    class_map = default_models_dir() / "yamnet_class_map.csv"
    names, _, groups = resolve_class_groups(class_map)
    by_group = {g: {names[i] for i in idxs} for g, (_, idxs) in groups.items()}

    # 明确验证复审 D11 指出的全部错类已被清除
    assert "Animal" not in by_group["speech"]
    assert "Children playing" not in by_group["speech"]
    assert {"Speech", "Whispering", "Chatter", "Crowd"}.issubset(by_group["speech"])

    assert {"Writing", "Alarm", "Telephone"}.isdisjoint(by_group["keyboard_typing"])
    assert by_group["keyboard_typing"] == {"Typing", "Typewriter", "Computer keyboard"}

    assert {"Scary music", "Waterfall", "Ocean"}.isdisjoint(by_group["rain"])
    assert {"Rain", "Raindrop", "Wind", "Thunder"}.issubset(by_group["rain"])

    assert "Chant" not in by_group["music"]
    assert {"Music", "Singing"}.issubset(by_group["music"])
    assert "Tap" not in by_group["door_knock"]
    assert {"Door", "Doorbell", "Knock"}.issubset(by_group["door_knock"])


def test_speaker_voiceprint_quality_gate_principal_and_cancel(tmp_path: Path, monkeypatch) -> None:
    """D17：纯正弦/非人声登记必拒；siren 无权写模板；真实人声可登记/核验/追加/删除；支持取消。"""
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

    # 1) 160 Hz 纯正弦波必须被登记质量门拒绝（D17 复审反例）
    t = np.arange(16000 * 2, dtype=np.float32) / 16000
    sine_wav = _make_wav_bytes(0.25 * np.sin(2 * np.pi * 160.0 * t))
    r_sine = client.post(
        "/v1/speakers/owner/enroll?display_name=owner",
        content=sine_wav,
        headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
    )
    assert r_sine.status_code == 422
    assert r_sine.json()["code"] == "NON_SPEECH_AUDIO"

    # 2) siren 主体无权登记或删除声纹模板（只读核验）
    speech = _real_speech_16k(tmp_path)
    owner_wav = _make_wav_bytes(speech)
    r_forbid = client.post(
        "/v1/speakers/owner/enroll",
        content=owner_wav,
        headers={"Authorization": "Bearer siren-tok", "Content-Type": "audio/wav"},
    )
    assert r_forbid.status_code == 403
    r_del_forbid = client.delete("/v1/speakers/owner", headers={"Authorization": "Bearer siren-tok"})
    assert r_del_forbid.status_code == 403

    # 3) 未登记前 verify 诚实返回 no_enrollment
    r0 = client.post("/v1/speakers/verify", content=owner_wav, headers={"Authorization": "Bearer siren-tok"})
    assert r0.status_code == 200
    assert r0.json()["status"] == "no_enrollment"

    # 4) est 主体用真实语音登记，返回完整元数据
    r1 = client.post(
        "/v1/speakers/owner/enroll?display_name=owner",
        content=owner_wav,
        headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
    )
    assert r1.status_code == 200
    e1 = r1.json()
    assert e1["speaker_id"] == "owner"
    assert e1["owner_principal"] == "est"
    assert e1["preprocess_version"] == PREPROCESS_VERSION
    assert e1["sample_count"] == 1
    assert e1["effective_speech_ms"] >= 800

    # 5) 核验只读返回完整证据（含原始 cosine_similarity 与有效语音时长）
    r_same = client.post("/v1/speakers/verify?threshold=0.70", content=owner_wav, headers={"Authorization": "Bearer siren-tok"})
    assert r_same.status_code == 200
    v_same = r_same.json()
    assert v_same["status"] == "matched"
    assert v_same["score_kind"] == "cosine_similarity"
    assert v_same["score"] >= 0.99
    assert v_same["effective_speech_ms"] >= 400
    assert v_same["template_owner"] == "est"

    # 通话按位置取证。已登记的长前缀不能让停顿后的 80ms 短音借到它的身份。
    active, _, _, _ = extract_active_audio(speech)
    candidate = np.concatenate([active[:16000], np.zeros(3200, dtype=np.float32), active[:1280]])
    headers = {"Authorization": "Bearer siren-tok"}
    ranged_url = "/v1/speakers/verify?range_evidence=1"
    evidence = client.post(ranged_url, content=_make_wav_bytes(candidate), headers=headers)
    assert evidence.status_code == 200
    window = evidence.json()
    assert window["status"] == "attributed" and window["sample_rate_hz"] == 16000
    assert window["sample_count"] == len(candidate) and 0 < window["lookahead_samples"] < len(candidate)
    regions = window["ranges"]
    assert regions[0]["from"] == 0 and regions[-1]["to"] == len(candidate)
    assert all(a["to"] == b["from"] for a, b in zip(regions, regions[1:]))
    assert any(row["status"] == "matched" for row in regions)
    assert regions[-1]["status"] == "unknown" and regions[-1]["reason"] == "active_speech_too_short"
    assert client.post(ranged_url, content=_make_wav_bytes(candidate, sr=8000), headers=headers).status_code == 422

    # 6) 纯静音 + 极短 100ms 语音 → 活跃时长不足返回 too_short（不被静音凑长度）
    padded_short = np.concatenate([np.zeros(16000, dtype=np.float32), speech[:1600], np.zeros(16000, dtype=np.float32)])
    r_short = client.post(
        "/v1/speakers/verify",
        content=_make_wav_bytes(padded_short),
        headers={"Authorization": "Bearer siren-tok"},
    )
    assert r_short.status_code == 200
    assert r_short.json()["status"] == "too_short"

    # 7) 取消事件可立即中止滑窗提取
    ev = threading.Event()
    ev.set()
    emb, meta = extract_speaker_embedding(speech, 16000, cancel_event=ev)
    assert emb is None
    assert meta["reason"] == "cancelled"
    template = SpeakerVoiceprintService(conn).get_template("owner")["vector"]
    assert attribute_speaker_ranges(candidate, 16000, template, 0.42, cancel_event=ev) == {"reason": "cancelled"}

    # 8) 追加与删除
    r_app = client.post(
        "/v1/speakers/owner/enroll?append=true",
        content=owner_wav,
        headers={"Authorization": "Bearer est-tok", "Content-Type": "audio/wav"},
    )
    assert r_app.status_code == 200
    assert r_app.json()["sample_count"] == 2

    r_del = client.delete("/v1/speakers/owner", headers={"Authorization": "Bearer est-tok"})
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    conn.close()


def test_attribution_corroborates_a_change_inside_one_continuous_sound(monkeypatch) -> None:
    """Exercise boundary selection independently of speaker-model accuracy."""
    from oido.environment import speaker_verify

    class DistinguishableVoices:
        def embed_chunk(self, pcm):
            power = np.abs(np.fft.rfft(pcm)) ** 2
            low = np.fft.rfftfreq(len(pcm), 1 / 16000) < 500
            return np.array([1, 0] if power[low].sum() > power[~low].sum() else [0, 1], dtype=np.float32)

    monkeypatch.setattr(speaker_verify, "_get_runtime", lambda _: DistinguishableVoices())
    def tone(hz, samples):
        return (0.2 * np.sin(2 * np.pi * hz * np.arange(samples) / 16000)).astype(np.float32)

    left, right = tone(260, 10240), tone(930, 6400)
    result = attribute_speaker_ranges(np.concatenate([left, right]), 16000, np.array([1, 0]), 0.42)
    assert [(r["from"], r["to"], r["status"]) for r in result["speaker_ranges"]] == [
        (0, len(left), "matched"), (len(left), len(left) + len(right), "bystander")
    ]


def test_environment_detector_uses_yamnet_and_relabels_bystander_speech(tmp_path: Path) -> None:
    cfg = OidoConfig(data_root=tmp_path / "data")
    cfg.ensure_dirs()
    conn = open_db(cfg.data_root / "metadata" / "oido.sqlite3")
    migrate(conn, cfg.migrations_dir)

    x16 = _real_speech_16k(tmp_path)
    res_plain = run_environment(audio_id="a1", samples=x16, sr=16000, variant_id="v1", timebase_id="tb1", conn=conn)
    assert res_plain.facts["classifier_status"] == YAMNET_MODEL_ID
    assert any(ev["cls"] == "speech" for ev in res_plain.facts["events"])

    # 注册本人声纹为 x16：同一段本人发言不应被标为 nearby_speech
    svc = SpeakerVoiceprintService(conn)
    svc.enroll(speaker_id="owner", display_name="owner", samples=x16, sr=16000)
    res_owner = run_environment(audio_id="a2", samples=x16, sr=16000, variant_id="v2", timebase_id="tb2", conn=conn)
    assert not any(ev["cls"] == "nearby_speech" for ev in res_owner.facts["events"])

    # 将 owner 声纹替换为明显不同的声源（变调模拟另一说话人）→ x16 必须被改标为 nearby_speech
    shifted = resample_poly(x16, 4, 3).astype(np.float32)
    svc.enroll(speaker_id="owner", display_name="owner", samples=shifted, sr=16000, append=False, require_speech_gate=False)
    res_bystander = run_environment(audio_id="a3", samples=x16, sr=16000, variant_id="v3", timebase_id="tb3", conn=conn)
    assert any(ev["cls"] == "nearby_speech" for ev in res_bystander.facts["events"])
    conn.close()


def test_environment_temporary_retention_scope_coalesce_and_cancel_by_key(tmp_path: Path, monkeypatch) -> None:
    """D12：环境窗口走 temporary 短期资产、不同通话 scope 不互删、cancel-by-key 原子取消并清原音/变体、正式 standard 资产受保护。"""
    monkeypatch.setenv("OIDO_AUTH_TOKEN", "est-tok")
    monkeypatch.setenv("OIDO_SIREN_AUTH_TOKEN", "siren-tok")
    cfg = OidoConfig(data_root=tmp_path / "data")
    cfg.flags["ingest"] = True
    cfg.flags["offline_analysis"] = True
    cfg.flags["environment_analysis"] = True
    cfg.ensure_dirs()
    conn = open_db(cfg.data_root / "metadata" / "oido.sqlite3")
    migrate(conn, cfg.migrations_dir)
    app = create_app(cfg, conn=conn)
    client = TestClient(app)

    wav = _make_wav_bytes(_real_speech_16k(tmp_path))

    # 1) 正式 est 音频保持 retention='standard'
    r_std = client.post(
        "/v1/audio:ingest",
        content=wav,
        headers={"Authorization": "Bearer est-tok", "X-Oido-Audio-Ref": "est:formal_msg_1", "X-Oido-Mime": "audio/wav"},
    )
    assert r_std.status_code == 200
    std_id = r_std.json()["audio_id"]
    std_row = conn.execute("SELECT retention, lifecycle FROM audio_assets WHERE audio_id = ?", (std_id,)).fetchone()
    assert std_row["retention"] == "standard"
    assert std_row["lifecycle"] == "active"

    # 2) 两通不同电话（call_a / call_b）的 siren:env_* 均落 retention='temporary'，排队环境任务互不取消
    r_a1 = client.post(
        "/v1/audio:ingest",
        content=wav,
        headers={"Authorization": "Bearer siren-tok", "X-Oido-Audio-Ref": "siren:env_calla_w1", "X-Oido-Mime": "audio/wav"},
    )
    r_b1 = client.post(
        "/v1/audio:ingest",
        content=wav,
        headers={"Authorization": "Bearer siren-tok", "X-Oido-Audio-Ref": "siren:env_callb_w1", "X-Oido-Mime": "audio/wav"},
    )
    a1_id = r_a1.json()["audio_id"]
    b1_id = r_b1.json()["audio_id"]
    assert conn.execute("SELECT retention FROM audio_assets WHERE audio_id = ?", (a1_id,)).fetchone()["retention"] == "temporary"

    ana_a1 = client.post(
        "/v1/analyses",
        json={"audio_ref": "siren:env_calla_w1", "profile": "environment", "idempotency_key": "env:calla:1", "scope_key": "call:calla:cap:1", "wait_ms": 0},
        headers={"Authorization": "Bearer siren-tok"},
    )
    ana_b1 = client.post(
        "/v1/analyses",
        json={"audio_ref": "siren:env_callb_w1", "profile": "environment", "idempotency_key": "env:callb:1", "scope_key": "call:callb:cap:1", "wait_ms": 0},
        headers={"Authorization": "Bearer siren-tok"},
    )
    assert ana_a1.status_code == 200 and ana_b1.status_code == 200
    # call_b 不得取消 call_a
    st_a1 = conn.execute("SELECT status FROM analysis_runs WHERE analysis_id = ?", (ana_a1.json()["analysis_id"],)).fetchone()["status"]
    assert st_a1 == "queued"

    # 3) 同一通电话 call_a 来新窗口 → 取消旧 queued 并清理旧临时原音，不影响 call_b
    r_a2 = client.post(
        "/v1/audio:ingest",
        content=wav,
        headers={"Authorization": "Bearer siren-tok", "X-Oido-Audio-Ref": "siren:env_calla_w2", "X-Oido-Mime": "audio/wav"},
    )
    assert r_a2.status_code == 200
    ana_a2 = client.post(
        "/v1/analyses",
        json={"audio_ref": "siren:env_calla_w2", "profile": "environment", "idempotency_key": "env:calla:2", "scope_key": "call:calla:cap:1", "wait_ms": 0},
        headers={"Authorization": "Bearer siren-tok"},
    )
    assert ana_a2.status_code == 200
    assert conn.execute("SELECT status FROM analysis_runs WHERE analysis_id = ?", (ana_a1.json()["analysis_id"],)).fetchone()["status"] == "cancelled"
    assert conn.execute("SELECT lifecycle FROM audio_assets WHERE audio_id = ?", (a1_id,)).fetchone()["lifecycle"] == "tombstoned"
    assert conn.execute("SELECT status FROM analysis_runs WHERE analysis_id = ?", (ana_b1.json()["analysis_id"],)).fetchone()["status"] == "queued"

    # 4) 未知 analysis_id 时按 idempotency_key / scope_key 取消（硬挂断场景）→ 立刻 fence 并清临时资产
    r_cancel = client.post(
        "/v1/analyses:cancel-by-key",
        json={"idempotency_key": "env:calla:2", "purge_temporary": True},
        headers={"Authorization": "Bearer siren-tok"},
    )
    assert r_cancel.status_code == 200
    assert r_cancel.json()["purged_temporary_assets"] >= 1
    assert conn.execute("SELECT status FROM analysis_runs WHERE analysis_id = ?", (ana_a2.json()["analysis_id"],)).fetchone()["status"] == "cancelled"
    assert conn.execute("SELECT lifecycle FROM audio_assets WHERE audio_id = ?", (r_a2.json()["audio_id"],)).fetchone()["lifecycle"] == "tombstoned"

    # 5) 正式 est standard 资产始终完好无损
    assert conn.execute("SELECT lifecycle FROM audio_assets WHERE audio_id = ?", (std_id,)).fetchone()["lifecycle"] == "active"
    assert conn.execute("SELECT lifecycle FROM audio_assets WHERE audio_id = ?", (b1_id,)).fetchone()["lifecycle"] == "active"
    conn.close()
