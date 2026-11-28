"""本地说话人声纹注册与核验（WeSpeaker ResNet34-LM ONNX，Apache-2.0，纯本机 CPU 推理）。

裁定 1：
- 用户在 oído 本机建立自己的声纹底库（只存 256 维嵌入向量，绝不上传云端）；
- 通话与环境分析中遇到人声时与本地声纹比对：
  - 匹配本人 → 归属为用户发言；
  - 显著不匹配 → 归为背景音 `nearby_speech`（“旁边有人在说话”），不冒充本人发言；
  - 未注册声纹或音频过短/模型未就绪 → 如实返回 `no_enrollment` / `too_short` / `unavailable`（fail-open，绝不误杀用户）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from math import gcd
from pathlib import Path
from typing import Any

import numpy as np
from scipy.signal import resample_poly

from oido.domain.ids import utc_now_rfc3339
from oido.environment.sound_classifier import default_models_dir

SPEAKER_MODEL_ID = "wespeaker-resnet34-lm-onnx-v1"
SPEAKER_SR = 16000
MAX_WINDOW_SAMPLES = 160000  # 10s @ 16kHz
MASK_FRAMES = 589
MIN_VERIFY_SAMPLES = int(SPEAKER_SR * 0.4)   # <0.4s 声纹信息不足，不做旁人拒判
MIN_ENROLL_SAMPLES = int(SPEAKER_SR * 0.8)   # 注册至少 0.8s 有效声音
MIN_RMS = 1e-3                               # ~ -60 dBFS
DEFAULT_VERIFY_THRESHOLD = 0.42


@dataclass
class VerifyResult:
    status: str           # "matched" | "bystander" | "no_enrollment" | "too_short" | "unavailable"
    matched: bool | None
    score: float | None
    threshold: float
    speaker_id: str
    model_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "matched": self.matched,
            "score": None if self.score is None else round(float(self.score), 4),
            "threshold": round(float(self.threshold), 4),
            "speaker_id": self.speaker_id,
            "model_id": self.model_id,
        }


class _WeSpeakerRuntime:
    def __init__(self, model_path: Path) -> None:
        import onnxruntime as ort  # type: ignore[import-untyped]

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])

    def embed_chunk(self, chunk_16k: np.ndarray) -> np.ndarray | None:
        n = min(int(chunk_16k.shape[0]), MAX_WINDOW_SAMPLES)
        if n <= 0:
            return None
        buf = np.zeros((1, MAX_WINDOW_SAMPLES), dtype=np.float32)
        buf[0, :n] = chunk_16k[:n]
        mask = np.zeros((1, MASK_FRAMES), dtype=np.float32)
        active = max(1, min(MASK_FRAMES, int(round(MASK_FRAMES * n / MAX_WINDOW_SAMPLES))))
        mask[0, :active] = 1.0
        emb = self.session.run(None, {"waveform": buf, "mask": mask})[0][0]
        emb = np.asarray(emb, dtype=np.float32)
        norm = float(np.linalg.norm(emb))
        if norm <= 1e-8 or not np.isfinite(norm):
            return None
        return emb / norm


_LOCK = threading.Lock()
_CACHE: dict[Path, _WeSpeakerRuntime | None] = {}


def _get_runtime(models_dir: Path | None = None) -> _WeSpeakerRuntime | None:
    mdir = (models_dir or default_models_dir()).resolve()
    with _LOCK:
        if mdir in _CACHE:
            return _CACHE[mdir]
        model_path = mdir / "wespeaker.onnx"
        if not model_path.exists():
            _CACHE[mdir] = None
            return None
        try:
            rt = _WeSpeakerRuntime(model_path)
            _CACHE[mdir] = rt
            return rt
        except Exception:
            _CACHE[mdir] = None
            return None


def speaker_model_available(models_dir: Path | None = None) -> bool:
    return _get_runtime(models_dir) is not None


def _resample_16k(samples: np.ndarray, sr: int) -> np.ndarray:
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr == SPEAKER_SR:
        return x
    g = gcd(sr, SPEAKER_SR)
    return resample_poly(x, SPEAKER_SR // g, sr // g).astype(np.float32)


def extract_speaker_embedding(
    samples: np.ndarray,
    sr: int,
    *,
    min_samples: int = MIN_VERIFY_SAMPLES,
    models_dir: Path | None = None,
) -> np.ndarray | None:
    rt = _get_runtime(models_dir)
    if rt is None or sr <= 0:
        return None
    wav = _resample_16k(samples, sr)
    if wav.shape[0] < min_samples:
        return None
    rms = float(np.sqrt(np.mean(wav.astype(np.float64) ** 2)))
    if rms < MIN_RMS:
        return None

    # 超过 10 秒的长段按 10 秒滑窗（步长 5 秒）分块提向量后 L2 平均
    embs: list[np.ndarray] = []
    if wav.shape[0] <= MAX_WINDOW_SAMPLES:
        e = rt.embed_chunk(wav)
        if e is not None:
            embs.append(e)
    else:
        step = MAX_WINDOW_SAMPLES // 2
        for start in range(0, wav.shape[0], step):
            chunk = wav[start : start + MAX_WINDOW_SAMPLES]
            if chunk.shape[0] < min_samples:
                break
            e = rt.embed_chunk(chunk)
            if e is not None:
                embs.append(e)
            if start + MAX_WINDOW_SAMPLES >= wav.shape[0]:
                break

    if not embs:
        return None
    mean_emb = np.mean(np.stack(embs, axis=0), axis=0).astype(np.float32)
    norm = float(np.linalg.norm(mean_emb))
    if norm <= 1e-8:
        return None
    return mean_emb / norm


class SpeakerVoiceprintService:
    """SQLite 本地声纹底库管理与核验服务。"""

    def __init__(self, conn: sqlite3.Connection, models_dir: Path | None = None) -> None:
        self.conn = conn
        self.models_dir = models_dir

    def _table_exists(self) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='speaker_voiceprints'"
        ).fetchone()
        return row is not None

    def list_speakers(self) -> list[dict[str, Any]]:
        if not self._table_exists():
            return []
        rows = self.conn.execute(
            "SELECT speaker_id, display_name, model_id, sample_count, source_refs_json, created_at, updated_at "
            "FROM speaker_voiceprints ORDER BY speaker_id"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append({
                "speaker_id": r["speaker_id"],
                "display_name": r["display_name"],
                "model_id": r["model_id"],
                "sample_count": int(r["sample_count"]),
                "source_refs": json.loads(r["source_refs_json"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            })
        return out

    def get_embedding(self, speaker_id: str) -> tuple[np.ndarray, str] | None:
        if not self._table_exists():
            return None
        row = self.conn.execute(
            "SELECT embedding_json, model_id FROM speaker_voiceprints WHERE speaker_id = ?",
            (speaker_id,),
        ).fetchone()
        if row is None:
            return None
        vec = np.asarray(json.loads(row["embedding_json"]), dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-8:
            return None
        return vec / norm, str(row["model_id"])

    def enroll(
        self,
        *,
        speaker_id: str,
        display_name: str,
        samples: np.ndarray,
        sr: int,
        source_ref: str | None = None,
        append: bool = False,
    ) -> dict[str, Any]:
        if not speaker_model_available(self.models_dir):
            raise RuntimeError("SPEAKER_MODEL_UNAVAILABLE")
        emb = extract_speaker_embedding(samples, sr, min_samples=MIN_ENROLL_SAMPLES, models_dir=self.models_dir)
        if emb is None:
            raise ValueError("AUDIO_TOO_SHORT_OR_SILENT")

        now = utc_now_rfc3339()
        existing = self.conn.execute(
            "SELECT embedding_json, sample_count, source_refs_json, model_id, created_at "
            "FROM speaker_voiceprints WHERE speaker_id = ?",
            (speaker_id,),
        ).fetchone()

        if append and existing is not None and existing["model_id"] == SPEAKER_MODEL_ID:
            prev_emb = np.asarray(json.loads(existing["embedding_json"]), dtype=np.float32)
            prev_count = int(existing["sample_count"])
            combined = (prev_emb * prev_count + emb) / (prev_count + 1)
            norm = float(np.linalg.norm(combined))
            if norm > 1e-8:
                emb = combined / norm
            sample_count = prev_count + 1
            refs = json.loads(existing["source_refs_json"])
            if source_ref and source_ref not in refs:
                refs.append(source_ref)
            created_at = existing["created_at"]
        else:
            sample_count = 1
            refs = [source_ref] if source_ref else []
            created_at = now

        self.conn.execute(
            "INSERT INTO speaker_voiceprints(speaker_id, display_name, model_id, embedding_json, sample_count, source_refs_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(speaker_id) DO UPDATE SET "
            "display_name=excluded.display_name, model_id=excluded.model_id, embedding_json=excluded.embedding_json, "
            "sample_count=excluded.sample_count, source_refs_json=excluded.source_refs_json, updated_at=excluded.updated_at",
            (
                speaker_id,
                display_name,
                SPEAKER_MODEL_ID,
                json.dumps([round(float(v), 6) for v in emb.tolist()]),
                sample_count,
                json.dumps(refs),
                created_at,
                now,
            ),
        )
        self.conn.commit()
        return {
            "speaker_id": speaker_id,
            "display_name": display_name,
            "model_id": SPEAKER_MODEL_ID,
            "sample_count": sample_count,
            "source_refs": refs,
            "updated_at": now,
        }

    def delete(self, speaker_id: str) -> bool:
        if not self._table_exists():
            return False
        cur = self.conn.execute("DELETE FROM speaker_voiceprints WHERE speaker_id = ?", (speaker_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def verify(
        self,
        *,
        samples: np.ndarray,
        sr: int,
        speaker_id: str = "owner",
        threshold: float = DEFAULT_VERIFY_THRESHOLD,
    ) -> VerifyResult:
        if not speaker_model_available(self.models_dir):
            return VerifyResult("unavailable", None, None, threshold, speaker_id, SPEAKER_MODEL_ID)
        enrolled = self.get_embedding(speaker_id)
        if enrolled is None:
            return VerifyResult("no_enrollment", None, None, threshold, speaker_id, SPEAKER_MODEL_ID)
        ref_vec, model_id = enrolled
        if model_id != SPEAKER_MODEL_ID:
            return VerifyResult("unavailable", None, None, threshold, speaker_id, SPEAKER_MODEL_ID)
        probe = extract_speaker_embedding(samples, sr, min_samples=MIN_VERIFY_SAMPLES, models_dir=self.models_dir)
        if probe is None:
            return VerifyResult("too_short", None, None, threshold, speaker_id, SPEAKER_MODEL_ID)
        score = float(np.dot(ref_vec, probe))
        matched = score >= threshold
        return VerifyResult(
            status="matched" if matched else "bystander",
            matched=matched,
            score=score,
            threshold=threshold,
            speaker_id=speaker_id,
            model_id=SPEAKER_MODEL_ID,
        )
