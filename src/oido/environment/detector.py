"""信号级环境声景检测（执行稿 §13 / 交接单 §2 裁定）。

本阶段只输出可测得的信号级事实：
- 实际分析覆盖时长（analyzed_ms）、噪声底（noise_floor_dbfs）、峰值（peak_dbfs）；
- 持续背景声活动（continuous_ambient_sound / low_freq_ambient）及其不确定度；
- 窗口内短促显著事件（short_transient_sound）的精确起止毫秒（start_ms / end_ms）。

语义细类（猫叫 / 交通声 / 远处人声）需要独立验证过的声音分类器与对应录音样本验证；
本检测器以 classifier_status="signal_level_only" 如实声明边界，绝不伪造语义类别或地点/身份。
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from oido.environment.sound_classifier import YAMNET_MODEL_ID, classify_environment_audio
from oido.environment.speaker_verify import SpeakerVoiceprintService

ENVIRONMENT_METHOD_VERSION = "oido-env-yamnet-1"
FRAME_MS = 20
HOP_MS = 10
SHORT_MIN_MS = 80
SHORT_MAX_MS = 2500
MERGE_GAP_MS = 120
BURST_JUMP_DB = 9.0
BURST_FLOOR_DBFS = -42.0
CONTINUOUS_FLOOR_DBFS = -50.0


@dataclass
class EnvironmentResult:
    status: str
    stages: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)


def _rms_evidence(
    *,
    value: float | None,
    start_sample: int,
    end_sample: int,
    variant_id: str,
    timebase_id: str,
    feature: str = "rms_dbfs",
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "schema_version": "oido.v1",
        "kind": "measurement",
        "feature": feature,
        "value": None if value is None else round(float(value), 3),
        "unit": "dBFS",
        "method": "env_signal_rms_v1",
        "method_version": ENVIRONMENT_METHOD_VERSION,
        "input_variant_id": variant_id,
        "timebase_id": timebase_id,
        "range": {"start_sample": int(start_sample), "end_sample": int(end_sample)},
        "parameters": parameters or {},
        "quality_flags": [],
    }
    if value is None:
        ev["below_floor"] = True
    return ev


def run_environment(
    *,
    audio_id: str,
    samples: np.ndarray,
    sr: int,
    variant_id: str,
    timebase_id: str,
    conn: sqlite3.Connection | None = None,
    models_dir: Path | None = None,
) -> EnvironmentResult:
    """在 16k mono float32 PCM 上执行环境声景分析（YAMNet 语义分类 + 本地声纹旁人区分 + 信号级兜底）。"""
    del audio_id
    total_samples = int(samples.shape[0])
    analyzed_ms = round(total_samples * 1000.0 / sr) if sr > 0 else 0
    if total_samples <= 0 or sr <= 0:
        return EnvironmentResult(
            status="succeeded",
            stages=[{"capability": "environment_signal", "status": "succeeded", "detail": {"analyzed_ms": 0}}],
            evidence=[],
            facts={
                "analyzed_ms": 0,
                "noise_floor_dbfs": None,
                "peak_dbfs": None,
                "classifier_status": "signal_level_only",
                "method": ENVIRONMENT_METHOD_VERSION,
                "model_version": "signal_level_only",
                "events": [],
            },
        )

    frame_len = max(1, int(sr * FRAME_MS / 1000))
    hop_len = max(1, int(sr * HOP_MS / 1000))
    n_frames = max(1, (total_samples - frame_len) // hop_len + 1)

    rms_list: list[float] = []
    centroid_list: list[float] = []
    freqs = np.fft.rfftfreq(frame_len, d=1.0 / sr)
    window = np.hanning(frame_len).astype(np.float64)

    for i in range(n_frames):
        s0 = i * hop_len
        seg = samples[s0 : s0 + frame_len].astype(np.float64)
        if seg.shape[0] < frame_len:
            seg = np.pad(seg, (0, frame_len - seg.shape[0]))
        rms = float(np.sqrt(np.mean(seg * seg)))
        db = 20.0 * math.log10(max(rms, 1e-12)) if rms > 0 else -120.0
        rms_list.append(db)
        mag = np.abs(np.fft.rfft(seg * window))
        total_mag = float(np.sum(mag))
        centroid = float(np.sum(freqs * mag) / total_mag) if total_mag > 1e-12 else 0.0
        centroid_list.append(centroid)

    rms_arr = np.array(rms_list, dtype=np.float64)
    centroid_arr = np.array(centroid_list, dtype=np.float64)
    noise_floor = float(np.percentile(rms_arr, 20))
    peak_db = float(np.max(rms_arr))
    overall_rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    overall_db = 20.0 * math.log10(max(overall_rms, 1e-12)) if overall_rms > 0 else None

    events: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = [
        _rms_evidence(
            value=overall_db if overall_db is not None and overall_db > -110.0 else None,
            start_sample=0,
            end_sample=total_samples,
            variant_id=variant_id,
            timebase_id=timebase_id,
            parameters={"scope": "window", "frame_ms": FRAME_MS, "hop_ms": HOP_MS},
        )
    ]

    # 1) 持续背景声检测：超过一半帧高于底噪门限且稳定存在
    active_mask = rms_arr >= CONTINUOUS_FLOOR_DBFS
    active_ratio = float(np.mean(active_mask))
    if active_ratio >= 0.5:
        median_centroid = float(np.median(centroid_arr[active_mask]))
        cls = "low_freq_ambient" if median_centroid < 600.0 else "continuous_ambient_sound"
        uncertainty = "medium" if noise_floor >= -38.0 else "high"
        events.append({
            "cls": cls,
            "start_ms": 0,
            "end_ms": analyzed_ms,
            "duration": "continuous",
            "uncertainty": uncertainty,
            "median_centroid_hz": round(median_centroid, 1),
            "noise_floor_dbfs": round(noise_floor, 2),
        })

    # 2) 短促显著事件检测：能量相对噪声底明显跃升的有限区间
    burst_threshold = max(noise_floor + BURST_JUMP_DB, BURST_FLOOR_DBFS)
    burst_frames = rms_arr >= burst_threshold
    raw_spans: list[tuple[int, int]] = []
    in_span = False
    span_start = 0
    for idx, flag in enumerate(burst_frames):
        if flag and not in_span:
            in_span = True
            span_start = idx
        elif not flag and in_span:
            raw_spans.append((span_start, idx))
            in_span = False
    if in_span:
        raw_spans.append((span_start, len(burst_frames)))

    # 合并极短间隙
    merged: list[tuple[int, int]] = []
    gap_frames = max(1, MERGE_GAP_MS // HOP_MS)
    for start_f, end_f in raw_spans:
        if merged and start_f - merged[-1][1] <= gap_frames:
            merged[-1] = (merged[-1][0], end_f)
        else:
            merged.append((start_f, end_f))

    for start_f, end_f in merged:
        start_ms = start_f * HOP_MS
        end_ms = min(analyzed_ms, end_f * HOP_MS + FRAME_MS)
        dur_ms = end_ms - start_ms
        if SHORT_MIN_MS <= dur_ms <= SHORT_MAX_MS:
            seg_rms = rms_arr[start_f:end_f]
            seg_cent = centroid_arr[start_f:end_f]
            seg_peak = float(np.max(seg_rms)) if seg_rms.size else noise_floor
            seg_centroid = float(np.median(seg_cent)) if seg_cent.size else 0.0
            events.append({
                "cls": "short_transient_sound",
                "start_ms": int(start_ms),
                "end_ms": int(end_ms),
                "duration": "short",
                "uncertainty": "medium" if seg_peak - noise_floor >= 14.0 else "high",
                "peak_dbfs": round(seg_peak, 2),
                "median_centroid_hz": round(seg_centroid, 1),
            })
            s0 = max(0, int(start_ms * sr // 1000))
            s1 = min(total_samples, max(s0 + 1, int(end_ms * sr // 1000)))
            evidence.append(
                _rms_evidence(
                    value=seg_peak,
                    start_sample=s0,
                    end_sample=s1,
                    variant_id=variant_id,
                    timebase_id=timebase_id,
                    parameters={"scope": "short_transient", "centroid_hz": round(seg_centroid, 1)},
                )
            )

    # 3) YAMNet 本地环境声语义分类（猫叫 / 狗叫 / 人声 / 交通 / 雨声 / 音乐等）+ 本地声纹旁人区分（裁定 1）
    yamnet_ok, classified, yamnet_meta = classify_environment_audio(samples, sr, models_dir=models_dir)
    classifier_status = YAMNET_MODEL_ID if yamnet_ok else "signal_level_only"
    speaker_svc = SpeakerVoiceprintService(conn, models_dir=models_dir) if conn is not None else None
    semantic_events: list[dict[str, Any]] = []
    if yamnet_ok and classified:
        for ev in classified:
            cls_name = ev.cls
            extra: dict[str, Any] = {
                "score": ev.max_score,
                "score_kind": "raw_yamnet_frame_score",
                "top_label": ev.top_label,
                "top_mid": ev.top_mid,
                "source": YAMNET_MODEL_ID,
            }
            if cls_name == "speech" and speaker_svc is not None:
                s0 = max(0, int(ev.start_ms * sr // 1000))
                s1 = min(total_samples, max(s0 + 1, int(ev.end_ms * sr // 1000)))
                ver = speaker_svc.verify(samples=samples[s0:s1], sr=sr, speaker_id="owner")
                extra["speaker_status"] = ver.status
                if ver.score is not None:
                    extra["speaker_score"] = round(float(ver.score), 4)
                if ver.status == "matched":
                    # 确认是本人前台发言：不作为“旁边有人在说话”的背景事件上报
                    continue
                if ver.status == "bystander":
                    cls_name = "nearby_speech"
            semantic_events.append({
                "cls": cls_name,
                "start_ms": int(ev.start_ms),
                "end_ms": int(ev.end_ms),
                "duration": ev.duration,
                "uncertainty": ev.uncertainty,
                **extra,
            })

    # 若 YAMNet 产出有效语义事件，将其置于前部；对未被语义事件覆盖到的短突发/连续背景仍保留信号级兜底
    if semantic_events:
        def _overlaps_semantic(s_ms: int, e_ms: int) -> bool:
            for se in semantic_events:
                if min(e_ms, se["end_ms"]) - max(s_ms, se["start_ms"]) > 100:
                    return True
            return False

        kept_signal = [
            ev for ev in events
            if not _overlaps_semantic(int(ev["start_ms"]), int(ev["end_ms"]))
        ]
        events = semantic_events + kept_signal

    facts = {
        "analyzed_ms": int(analyzed_ms),
        "noise_floor_dbfs": round(noise_floor, 2) if noise_floor > -115.0 else None,
        "peak_dbfs": round(peak_db, 2) if peak_db > -115.0 else None,
        "classifier_status": classifier_status,
        "method": ENVIRONMENT_METHOD_VERSION,
        "model_version": classifier_status,
        "events": events,
    }
    return EnvironmentResult(
        status="succeeded",
        stages=[{
            "capability": "environment_signal",
            "status": "succeeded",
            "detail": {
                "analyzed_ms": int(analyzed_ms),
                "events_detected": len(events),
                "classifier_status": classifier_status,
                "yamnet_frames": yamnet_meta.get("frames", 0),
            },
        }],
        evidence=evidence,
        facts=facts,
    )
