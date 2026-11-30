"""本地说话人声纹注册与核验（WeSpeaker ResNet34-LM ONNX，Apache-2.0，纯本机 CPU 推理）。

裁定 1 + 复审 D17：
- 用户在 oído 本机建立自己的声纹底库（只存 256 维嵌入向量与模板元数据，绝不上传云端）；
- 登记强制执行有效人声质量门：仅统计非静音有效语音时长（>= 800 ms）、拒绝纯正弦/窄带单音与
  YAMNet 非人声输入，避免非人声信号污染模板；记录登记主体与预处理版本；
- 核验严格只读、不学习 unknown、返回明确来源/模型/预处理版本/音频有效区间与原始余弦相似度（非校准概率），
  支持滑窗间取消检查（cancel_event），供通话硬挂断快速退出。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from math import gcd
from pathlib import Path
from typing import Any

import numpy as np
from scipy.signal import resample_poly

from oido.domain.ids import utc_now_rfc3339
from oido.environment.sound_classifier import default_models_dir, measure_speech_presence

SPEAKER_MODEL_ID = "wespeaker-resnet34-lm-onnx-v1"
PREPROCESS_VERSION = "wespeaker-16k-active-v1"
SPEAKER_SR = 16000
MAX_WINDOW_SAMPLES = 160000  # 10s @ 16kHz
MASK_FRAMES = 589
FRAME_SAMPLES = 320          # 20ms @ 16kHz
MIN_VERIFY_ACTIVE_MS = 200   # R02：支持 200ms+ 有效短词核验（如“不对。”），仍严格剔除静音与极短点击噪声
SHORT_VERIFY_WINDOW_MS = 400 # <400ms 标记 short_window=True，供上游与审计如实知情
MIN_ENROLL_ACTIVE_MS = 800   # 登记有效活跃语音至少 800ms（严格不变）
MIN_FRAME_RMS = 3e-3         # ~ -50 dBFS 单帧活跃门限
MIN_RMS = 1e-3               # ~ -60 dBFS 整段门限
MAX_TONAL_RATIO = 0.80       # 单窄带频率能量占比 >80% 视为纯正弦/机械单音
MIN_ENROLL_SPEECH_SCORE = 0.25
DEFAULT_VERIFY_THRESHOLD = 0.42
MAX_ATTRIBUTION_SAMPLES = 3 * SPEAKER_SR
# Bridge typical short consonant closures while keeping distinct acoustic runs separate.
ATTRIBUTION_PAUSE_MS = 80


@dataclass
class VerifyResult:
    status: str           # "matched" | "bystander" | "no_enrollment" | "too_short" | "unavailable" | "cancelled"
    matched: bool | None
    score: float | None   # 原始 L2 归一化余弦相似度（非校准概率）
    threshold: float
    speaker_id: str
    model_id: str
    preprocess_version: str = PREPROCESS_VERSION
    audio_duration_ms: int = 0
    effective_speech_ms: int = 0
    active_intervals_ms: list[list[int]] = field(default_factory=list)
    short_window: bool = False
    template_owner: str | None = None
    template_sample_count: int | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "matched": self.matched,
            "score": None if self.score is None else round(float(self.score), 4),
            "score_kind": "cosine_similarity",
            "threshold": round(float(self.threshold), 4),
            "speaker_id": self.speaker_id,
            "model_id": self.model_id,
            "preprocess_version": self.preprocess_version,
            "audio_duration_ms": int(self.audio_duration_ms),
            "effective_speech_ms": int(self.effective_speech_ms),
            "active_intervals_ms": [list(iv) for iv in self.active_intervals_ms],
            "short_window": bool(self.short_window),
            "template_owner": self.template_owner,
            "template_sample_count": self.template_sample_count,
            **({"reason": self.reason} if self.reason else {}),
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


def extract_active_audio(wav_16k: np.ndarray) -> tuple[np.ndarray, int, float, list[list[int]]]:
    """抽取非静音活跃帧并计算有效语音时长（ms）、窄带单音占比及活跃区间证据（ms）。"""
    total = int(wav_16k.shape[0])
    if total < FRAME_SAMPLES:
        return np.zeros(0, dtype=np.float32), 0, 1.0, []
    n_frames = total // FRAME_SAMPLES
    trimmed = wav_16k[: n_frames * FRAME_SAMPLES].reshape(n_frames, FRAME_SAMPLES)
    frame_rms = np.sqrt(np.mean(trimmed.astype(np.float64) ** 2, axis=1))
    # 动态门限：不低于底噪下限，同时保留轻声相对峰值的活跃部分
    peak_rms = float(np.max(frame_rms)) if frame_rms.size else 0.0
    dyn_floor = max(MIN_FRAME_RMS, min(0.015, peak_rms * 0.12))
    active_mask = frame_rms >= dyn_floor
    active_count = int(np.sum(active_mask))
    active_ms = active_count * 20
    if active_count == 0:
        return np.zeros(0, dtype=np.float32), 0, 1.0, []

    # 拼出连续活跃语音（保留相邻 1 帧桥接，避免词内爆破音前短停被切碎）
    bridged = active_mask.copy()
    for i in range(1, n_frames - 1):
        if active_mask[i - 1] and active_mask[i + 1]:
            bridged[i] = True
    active_wav = trimmed[bridged].reshape(-1).astype(np.float32)

    # 合并连续活跃帧区间（[start_ms, end_ms]）作为可复核的有效人声区间证据
    active_intervals_ms: list[list[int]] = []
    start_f: int | None = None
    for idx, flag in enumerate(bridged):
        if flag and start_f is None:
            start_f = idx
        elif not flag and start_f is not None:
            active_intervals_ms.append([start_f * 20, idx * 20])
            start_f = None
    if start_f is not None:
        active_intervals_ms.append([start_f * 20, n_frames * 20])

    # 窄带纯音检测：在活跃段上计算 1024 点 FFT，若最窄 ~94Hz（6 bin）占总能量 >80%，则为纯正弦/机械单音
    win_len = min(1024, active_wav.shape[0])
    if win_len >= 256:
        step = max(256, win_len // 2)
        ratios: list[float] = []
        win = np.hanning(win_len).astype(np.float64)
        for s in range(0, active_wav.shape[0] - win_len + 1, step):
            seg = active_wav[s : s + win_len].astype(np.float64) * win
            power = np.abs(np.fft.rfft(seg)) ** 2
            tot = float(np.sum(power))
            if tot <= 1e-12:
                continue
            peak_bin = int(np.argmax(power))
            lo = max(0, peak_bin - 2)
            hi = min(power.shape[0], peak_bin + 3)
            ratios.append(float(np.sum(power[lo:hi]) / tot))
        tonal_ratio = float(np.median(ratios)) if ratios else 1.0
    else:
        tonal_ratio = 0.0
    return active_wav, active_ms, tonal_ratio, active_intervals_ms


def extract_speaker_embedding(
    samples: np.ndarray,
    sr: int,
    *,
    min_active_ms: int = MIN_VERIFY_ACTIVE_MS,
    models_dir: Path | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[np.ndarray | None, dict[str, Any]]:
    """提取 L2 归一化说话人向量，并附带真实活跃时长与质量指标。"""
    rt = _get_runtime(models_dir)
    if rt is None or sr <= 0:
        return None, {"reason": "model_unavailable", "audio_duration_ms": 0, "effective_speech_ms": 0, "active_intervals_ms": []}
    wav = _resample_16k(samples, sr)
    audio_duration_ms = round(int(wav.shape[0]) * 1000.0 / SPEAKER_SR) if wav.shape[0] > 0 else 0
    rms = float(np.sqrt(np.mean(wav.astype(np.float64) ** 2))) if wav.shape[0] > 0 else 0.0
    if wav.shape[0] == 0 or rms < MIN_RMS:
        return None, {"reason": "silent_or_empty", "audio_duration_ms": audio_duration_ms, "effective_speech_ms": 0, "active_intervals_ms": []}

    active_wav, active_ms, tonal_ratio, active_intervals_ms = extract_active_audio(wav)
    meta: dict[str, Any] = {
        "audio_duration_ms": audio_duration_ms,
        "effective_speech_ms": active_ms,
        "active_intervals_ms": active_intervals_ms,
        "tonal_ratio": round(tonal_ratio, 4),
    }
    if active_ms < min_active_ms:
        meta["reason"] = "active_speech_too_short"
        return None, meta

    min_chunk_samples = int(SPEAKER_SR * min_active_ms / 1000)
    embs: list[np.ndarray] = []
    if active_wav.shape[0] <= MAX_WINDOW_SAMPLES:
        if cancel_event is not None and cancel_event.is_set():
            meta["reason"] = "cancelled"
            return None, meta
        e = rt.embed_chunk(active_wav)
        if e is not None:
            embs.append(e)
    else:
        step = MAX_WINDOW_SAMPLES // 2
        for start in range(0, active_wav.shape[0], step):
            if cancel_event is not None and cancel_event.is_set():
                meta["reason"] = "cancelled"
                return None, meta
            chunk = active_wav[start : start + MAX_WINDOW_SAMPLES]
            if chunk.shape[0] < min_chunk_samples:
                break
            e = rt.embed_chunk(chunk)
            if e is not None:
                embs.append(e)
            if start + MAX_WINDOW_SAMPLES >= active_wav.shape[0]:
                break

    if not embs:
        meta["reason"] = "embedding_failed"
        return None, meta
    mean_emb = np.mean(np.stack(embs, axis=0), axis=0).astype(np.float32)
    norm = float(np.linalg.norm(mean_emb))
    if norm <= 1e-8:
        meta["reason"] = "embedding_degenerate"
        return None, meta
    return mean_emb / norm, meta


def _change_candidates(block: np.ndarray) -> list[int]:
    """Propose frame-aligned change points; identity is always checked on both sides."""
    frame = FRAME_SAMPLES
    frames = block[:len(block) // frame * frame].reshape(-1, frame)
    power = np.abs(np.fft.rfft(frames * np.hanning(frame))) ** 2
    edges = np.unique(np.rint(np.geomspace(2, power.shape[1] - 1, 25)).astype(int))
    bands = np.stack([np.log(1e-7 + power[:, a:b].mean(axis=1)) for a, b in zip(edges, edges[1:])], axis=1)
    bands -= bands.mean(axis=1, keepdims=True)
    # Short-time spectral change is a location proposal, never an identity vote.
    minimum = MIN_VERIFY_ACTIVE_MS // 20
    scored = []
    for i in range(minimum, len(frames) - minimum + 1):
        before = bands[i - 4 : i].mean(axis=0)
        after = bands[i : i + 4].mean(axis=0)
        scored.append((float(np.linalg.norm(before - after)), i))
    chosen = []
    for _, i in sorted(scored, reverse=True):
        if all(abs(i - old) >= 4 for old in chosen):
            chosen.append(i)
            if len(chosen) == 3:
                break
    return [i * frame for i in chosen]


def attribute_speaker_ranges(
    samples: np.ndarray,
    sr: int,
    template: np.ndarray,
    threshold: float,
    *,
    cancel_event: threading.Event | None = None,
    models_dir: Path | None = None,
) -> dict[str, Any]:
    """Return evidence in absolute sample offsets within this 16 kHz request."""
    if sr != SPEAKER_SR or samples.ndim != 1 or not 0 < len(samples) <= MAX_ATTRIBUTION_SAMPLES:
        raise ValueError("invalid speaker range input")
    n = len(samples)
    if cancel_event is not None and cancel_event.is_set():
        return {"reason": "cancelled"}
    _, _, _, active = extract_active_audio(samples)
    if not active:
        return {"speaker_ranges": [{"from": 0, "to": n, "status": "quiet"}]}

    # Use the existing acoustic activity intervals independently of the client's
    # turn-ending VAD. Keep short within-syllable gaps together. A verifiable
    # region never borrows voice from across a detectable break in speech.
    bounds = [0]
    for (_, last), (following, _) in zip(active, active[1:]):
        if following - last >= ATTRIBUTION_PAUSE_MS:
            bounds.append((last + following) * (sr // 1000) // 2)
    bounds.append(n)
    cache: dict[tuple[int, int], dict[str, Any]] = {}

    def classify(start: int, end: int) -> dict[str, Any]:
        if (start, end) not in cache:
            probe, meta = extract_speaker_embedding(
                samples[start:end], sr, models_dir=models_dir, cancel_event=cancel_event
            )
            result = {"from": start, "to": end, "status": "unknown"}
            if probe is None:
                result["reason"] = meta.get("reason") or "too_short"
            else:
                score = float(np.dot(template, probe))
                result["status"] = "matched" if score >= threshold else "bystander"
                result["score"] = round(score, 4)
                result["speech_end"] = min(end, start + meta["active_intervals_ms"][-1][1] * (sr // 1000))
            cache[start, end] = result
        return cache[start, end]

    def attribute(start: int, end: int) -> list[dict[str, Any]]:
        support = sr * SHORT_VERIFY_WINDOW_MS // 1000
        if end - start < 2 * support:
            return [classify(start, end)]
        first, last = classify(start, start + support), classify(end - support, end)
        if {first["status"], last["status"]} != {"matched", "bystander"}:
            return [classify(start, end)]
        # Conflicting speaker evidence inside one uninterrupted run. Confirm both
        # sides of a proposed split separately; never average across this change.
        splits = []
        for offset in _change_candidates(samples[start:end]):
            left, right = classify(start, start + offset), classify(start + offset, end)
            if left["status"] == first["status"] and right["status"] == last["status"]:
                splits.append((abs(left["score"] - right["score"]), left, right))
        if splits:
            _, left, right = max(splits, key=lambda row: row[0])
            return [left, right]
        middle = ([{"from": first["to"], "to": last["from"], "status": "unknown", "reason": "speaker_change"}]
                  if first["to"] < last["from"] else [])
        return [first, *middle, last]

    ranges = []
    for left, right in zip(bounds, bounds[1:]):
        # Bound compute even for direct callers; Siren normally sends shorter windows.
        limit = SPEAKER_SR * 3 // 2
        parts = (right - left + limit - 1) // limit
        for index in range(parts):
            if cancel_event is not None and cancel_event.is_set():
                return {"reason": "cancelled"}
            start = left + (right - left) * index // parts
            end = left + (right - left) * (index + 1) // parts
            ranges.extend(attribute(start, end))
    if cancel_event is not None and cancel_event.is_set():
        return {"reason": "cancelled"}
    return {"speaker_ranges": ranges}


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

    def _columns(self) -> set[str]:
        if not self._table_exists():
            return set()
        return {r["name"] for r in self.conn.execute("PRAGMA table_info(speaker_voiceprints)")}

    def list_speakers(self) -> list[dict[str, Any]]:
        if not self._table_exists():
            return []
        cols = self._columns()
        has_v2 = "owner_principal" in cols and "preprocess_version" in cols
        if has_v2:
            rows = self.conn.execute(
                "SELECT speaker_id, owner_principal, display_name, model_id, preprocess_version, "
                "sample_count, effective_speech_ms, quality_meta_json, source_refs_json, created_at, updated_at "
                "FROM speaker_voiceprints ORDER BY speaker_id"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT speaker_id, display_name, model_id, sample_count, source_refs_json, created_at, updated_at "
                "FROM speaker_voiceprints ORDER BY speaker_id"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item: dict[str, Any] = {
                "speaker_id": r["speaker_id"],
                "owner_principal": r["owner_principal"] if has_v2 else "est",
                "display_name": r["display_name"],
                "model_id": r["model_id"],
                "preprocess_version": r["preprocess_version"] if has_v2 else "legacy",
                "sample_count": int(r["sample_count"]),
                "effective_speech_ms": int(r["effective_speech_ms"]) if has_v2 else 0,
                "quality_meta": json.loads(r["quality_meta_json"]) if has_v2 else {},
                "source_refs": json.loads(r["source_refs_json"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            out.append(item)
        return out

    def get_template(self, speaker_id: str) -> dict[str, Any] | None:
        if not self._table_exists():
            return None
        cols = self._columns()
        has_v2 = "owner_principal" in cols and "preprocess_version" in cols
        if has_v2:
            row = self.conn.execute(
                "SELECT embedding_json, model_id, owner_principal, preprocess_version, sample_count "
                "FROM speaker_voiceprints WHERE speaker_id = ?",
                (speaker_id,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT embedding_json, model_id, sample_count FROM speaker_voiceprints WHERE speaker_id = ?",
                (speaker_id,),
            ).fetchone()
        if row is None:
            return None
        vec = np.asarray(json.loads(row["embedding_json"]), dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-8:
            return None
        return {
            "vector": vec / norm,
            "model_id": str(row["model_id"]),
            "owner_principal": str(row["owner_principal"]) if has_v2 else "est",
            "preprocess_version": str(row["preprocess_version"]) if has_v2 else "legacy",
            "sample_count": int(row["sample_count"]),
        }

    def enroll(
        self,
        *,
        speaker_id: str,
        display_name: str,
        samples: np.ndarray,
        sr: int,
        owner_principal: str = "est",
        source_ref: str | None = None,
        append: bool = False,
        require_speech_gate: bool = True,
    ) -> dict[str, Any]:
        if not speaker_model_available(self.models_dir):
            raise RuntimeError("SPEAKER_MODEL_UNAVAILABLE")

        emb, meta = extract_speaker_embedding(
            samples, sr, min_active_ms=MIN_ENROLL_ACTIVE_MS, models_dir=self.models_dir
        )
        if emb is None:
            raise ValueError(f"AUDIO_TOO_SHORT_OR_SILENT:{meta.get('reason', 'unknown')}")

        # D17 质量门：拒绝纯正弦/单音或无真实人声的样本污染本地声纹库
        tonal_ratio = float(meta.get("tonal_ratio", 0.0))
        if tonal_ratio > MAX_TONAL_RATIO:
            raise ValueError(f"NON_SPEECH_AUDIO:tonal_ratio={tonal_ratio:.3f}")

        speech_evidence = measure_speech_presence(samples, sr, models_dir=self.models_dir)
        if require_speech_gate and speech_evidence is not None:
            if float(speech_evidence["max_speech_score"]) < MIN_ENROLL_SPEECH_SCORE:
                raise ValueError(
                    f"NON_SPEECH_AUDIO:speech_score={speech_evidence['max_speech_score']}"
                    f",top={speech_evidence['top_label']}"
                )

        active_ms = int(meta["effective_speech_ms"])
        quality_meta: dict[str, Any] = {
            "last_tonal_ratio": tonal_ratio,
            "last_audio_duration_ms": int(meta["audio_duration_ms"]),
            "last_effective_speech_ms": active_ms,
            **({"speech_gate": speech_evidence} if speech_evidence is not None else {}),
        }

        now = utc_now_rfc3339()
        cols = self._columns()
        has_v2 = "owner_principal" in cols and "preprocess_version" in cols
        if has_v2:
            existing = self.conn.execute(
                "SELECT embedding_json, sample_count, effective_speech_ms, source_refs_json, "
                "model_id, preprocess_version, owner_principal, created_at "
                "FROM speaker_voiceprints WHERE speaker_id = ?",
                (speaker_id,),
            ).fetchone()
        else:
            existing = self.conn.execute(
                "SELECT embedding_json, sample_count, source_refs_json, model_id, created_at "
                "FROM speaker_voiceprints WHERE speaker_id = ?",
                (speaker_id,),
            ).fetchone()

        can_append = (
            append
            and existing is not None
            and existing["model_id"] == SPEAKER_MODEL_ID
            and (not has_v2 or existing["preprocess_version"] == PREPROCESS_VERSION)
            and (not has_v2 or existing["owner_principal"] == owner_principal)
        )
        if can_append:
            prev_emb = np.asarray(json.loads(existing["embedding_json"]), dtype=np.float32)
            prev_count = int(existing["sample_count"])
            combined = (prev_emb * prev_count + emb) / (prev_count + 1)
            norm = float(np.linalg.norm(combined))
            if norm > 1e-8:
                emb = combined / norm
            sample_count = prev_count + 1
            total_speech_ms = (int(existing["effective_speech_ms"]) if has_v2 else 0) + active_ms
            refs = json.loads(existing["source_refs_json"])
            if source_ref and source_ref not in refs:
                refs.append(source_ref)
            created_at = existing["created_at"]
        else:
            sample_count = 1
            total_speech_ms = active_ms
            refs = [source_ref] if source_ref else []
            created_at = now

        if has_v2:
            self.conn.execute(
                "INSERT INTO speaker_voiceprints("
                "speaker_id, owner_principal, display_name, model_id, preprocess_version, "
                "embedding_json, sample_count, effective_speech_ms, quality_meta_json, "
                "source_refs_json, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(speaker_id) DO UPDATE SET "
                "owner_principal=excluded.owner_principal, display_name=excluded.display_name, "
                "model_id=excluded.model_id, preprocess_version=excluded.preprocess_version, "
                "embedding_json=excluded.embedding_json, sample_count=excluded.sample_count, "
                "effective_speech_ms=excluded.effective_speech_ms, quality_meta_json=excluded.quality_meta_json, "
                "source_refs_json=excluded.source_refs_json, updated_at=excluded.updated_at",
                (
                    speaker_id,
                    owner_principal,
                    display_name,
                    SPEAKER_MODEL_ID,
                    PREPROCESS_VERSION,
                    json.dumps([round(float(v), 6) for v in emb.tolist()]),
                    sample_count,
                    total_speech_ms,
                    json.dumps(quality_meta, ensure_ascii=False),
                    json.dumps(refs),
                    created_at,
                    now,
                ),
            )
        else:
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
            "owner_principal": owner_principal,
            "display_name": display_name,
            "model_id": SPEAKER_MODEL_ID,
            "preprocess_version": PREPROCESS_VERSION,
            "sample_count": sample_count,
            "effective_speech_ms": total_speech_ms,
            "quality_meta": quality_meta,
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
        cancel_event: threading.Event | None = None,
    ) -> VerifyResult:
        """只读声纹核验：绝不写库、不自动学习 unknown，返回完整模型/范围/原因证据。"""
        if cancel_event is not None and cancel_event.is_set():
            return VerifyResult("cancelled", None, None, threshold, speaker_id, SPEAKER_MODEL_ID, reason="cancelled")
        if not speaker_model_available(self.models_dir):
            return VerifyResult("unavailable", None, None, threshold, speaker_id, SPEAKER_MODEL_ID, reason="model_unavailable")
        tpl = self.get_template(speaker_id)
        if tpl is None:
            return VerifyResult("no_enrollment", None, None, threshold, speaker_id, SPEAKER_MODEL_ID, reason="no_enrollment")
        if tpl["model_id"] != SPEAKER_MODEL_ID:
            return VerifyResult(
                "unavailable", None, None, threshold, speaker_id, SPEAKER_MODEL_ID,
                template_owner=tpl["owner_principal"], template_sample_count=tpl["sample_count"],
                reason="model_version_mismatch",
            )
        probe, meta = extract_speaker_embedding(
            samples, sr, min_active_ms=MIN_VERIFY_ACTIVE_MS, models_dir=self.models_dir, cancel_event=cancel_event
        )
        audio_dur = int(meta.get("audio_duration_ms", 0))
        active_ms = int(meta.get("effective_speech_ms", 0))
        intervals = list(meta.get("active_intervals_ms") or [])
        short_window = 0 < active_ms < SHORT_VERIFY_WINDOW_MS
        if meta.get("reason") == "cancelled":
            return VerifyResult(
                "cancelled", None, None, threshold, speaker_id, SPEAKER_MODEL_ID,
                audio_duration_ms=audio_dur, effective_speech_ms=active_ms,
                active_intervals_ms=intervals, short_window=short_window,
                template_owner=tpl["owner_principal"], template_sample_count=tpl["sample_count"],
                reason="cancelled",
            )
        if probe is None:
            return VerifyResult(
                "too_short", None, None, threshold, speaker_id, SPEAKER_MODEL_ID,
                audio_duration_ms=audio_dur, effective_speech_ms=active_ms,
                active_intervals_ms=intervals, short_window=short_window,
                template_owner=tpl["owner_principal"], template_sample_count=tpl["sample_count"],
                reason=str(meta.get("reason") or "too_short"),
            )
        score = float(np.dot(tpl["vector"], probe))
        matched = score >= threshold
        return VerifyResult(
            status="matched" if matched else "bystander",
            matched=matched,
            score=score,
            threshold=threshold,
            speaker_id=speaker_id,
            model_id=SPEAKER_MODEL_ID,
            audio_duration_ms=audio_dur,
            effective_speech_ms=active_ms,
            active_intervals_ms=intervals,
            short_window=short_window,
            template_owner=tpl["owner_principal"],
            template_sample_count=tpl["sample_count"],
        )
