"""本地环境声音分类器（Google YAMNet ONNX，Apache-2.0，CPU 推理）。

将 AudioSet 521 类帧级打分按锁定类表（models/yamnet_class_map.csv）的稳定 AudioSet MID
聚合为可解释的环境声事件，给出精确起止毫秒区间（start_ms / end_ms）与原始模型打分证据。
模型文件不存在或 onnxruntime 不可用时诚实返回 available=False，由上层退回信号级检测，绝不伪造类别。
"""

from __future__ import annotations

import csv
import os
import threading
from dataclasses import dataclass
from math import gcd
from pathlib import Path
from typing import Any

import numpy as np
from scipy.signal import resample_poly

YAMNET_MODEL_ID = "yamnet-onnx-v1"
YAMNET_SR = 16000
YAMNET_FRAME_MS = 960
YAMNET_HOP_MS = 480

# 复审 D11 修复：全部十组一律用 AudioSet 稳定 mid（绝不硬编码易漂移序号），运行时按
# models/yamnet_class_map.csv 精确解析并校验存在性：
# - 彻底修正 Animal(67)→speech、Writing/Alarm/Telephone(381-383)→keyboard_typing、
#   Scary music(276)/Waterfall(287)/Ocean(288)→rain、Chant(27)→music、generic Tap(354)→door_knock；
# - 补齐 Whispering(12)/Chatter(63)/Crowd(64)、Wind/Thunder(277/279/280/281)、
#   Typing/Typewriter/Computer keyboard(378/379/380)、Singing(24)、Doorbell/Sliding door(349/351)。
CLASS_GROUP_MIDS: dict[str, tuple[float, tuple[str, ...]]] = {
    "cat_meow": (
        0.25,
        (
            "/m/01yrx",    # 76 Cat
            "/m/02yds9",   # 77 Purr
            "/m/07qrkrw",  # 78 Meow
            "/m/07rjwbb",  # 79 Hiss
            "/m/07r81j2",  # 80 Caterwaul
        ),
    ),
    "dog_bark": (
        0.28,
        (
            "/m/0bt9lr",   # 69 Dog
            "/m/05tny_",   # 70 Bark
            "/m/07r_k2n",  # 71 Yip
            "/m/07qf0zm",  # 72 Howl
            "/m/07rc7d9",  # 73 Bow-wow
            "/m/0ghcn6",   # 74 Growling
            "/t/dd00136",  # 75 Whimper (dog)
        ),
    ),
    "speech": (
        0.35,
        (
            "/m/09x0r",    # 0 Speech
            "/m/0ytgt",    # 1 Child speech, kid speaking
            "/m/01h8n0",   # 2 Conversation
            "/m/02qldy",   # 3 Narration, monologue
            "/m/0261r1",   # 4 Babbling
            "/t/dd00135",  # 10 Children shouting
            "/m/02rtxlg",  # 12 Whispering
            "/m/07rkbfh",  # 63 Chatter
            "/m/03qtwd",   # 64 Crowd
            "/m/07qfr4h",  # 65 Hubbub, speech noise, speech babble
        ),
    ),
    "laughter": (
        0.30,
        (
            "/m/01j3sz",   # 13 Laughter
            "/t/dd00001",  # 14 Baby laughter
            "/m/07r660_",  # 15 Giggle
            "/m/07s04w4",  # 16 Snicker
            "/m/07sq110",  # 17 Belly laugh
            "/m/07rgt08",  # 18 Chuckle, chortle
        ),
    ),
    "cough_sneeze": (
        0.30,
        (
            "/m/01b_21",   # 42 Cough
            "/m/0dl9sf8",  # 43 Throat clearing
            "/m/01hsr_",   # 44 Sneeze
            "/m/07ppn3j",  # 45 Sniff
        ),
    ),
    "traffic": (
        0.32,
        (
            "/m/07yv9",    # 294 Vehicle
            "/m/012f08",   # 300 Motor vehicle (road)
            "/m/0k4j",     # 301 Car
            "/m/0912c9",   # 302 Vehicle horn, car horn, honking
            "/t/dd00134",  # 308 Car passing by
            "/m/0ltv",     # 309 Race car, auto racing
            "/m/03j1ly",   # 316 Emergency vehicle
            "/m/04qvtq",   # 317 Police car (siren)
            "/m/012n7d",   # 318 Ambulance (siren)
            "/m/012ndj",   # 319 Fire engine, fire truck (siren)
            "/m/0btp2",    # 321 Traffic noise, roadway noise
            "/m/06d_3",    # 322 Rail transport
            "/m/07jdr",    # 323 Train
            "/m/0k5j",     # 329 Aircraft
        ),
    ),
    "rain": (
        0.32,
        (
            "/m/03m9d0z",  # 277 Wind
            "/t/dd00092",  # 279 Wind noise (microphone)
            "/m/0jb2l",    # 280 Thunderstorm
            "/m/0ngt1",    # 281 Thunder
            "/m/06mb1",    # 283 Rain
            "/m/07r10fb",  # 284 Raindrop
            "/t/dd00038",  # 285 Rain on surface
        ),
    ),
    "music": (
        0.35,
        (
            "/m/015lz1",   # 24 Singing
            "/m/04rlf",    # 132 Music
            "/m/04szw",    # 133 Musical instrument
            "/m/0fx80y",   # 134 Plucked string instrument
            "/m/0342h",    # 135 Guitar
        ),
    ),
    "keyboard_typing": (
        0.32,
        (
            "/m/0316dw",   # 378 Typing
            "/m/0c2wf",    # 379 Typewriter
            "/m/01m2v",    # 380 Computer keyboard
        ),
    ),
    "door_knock": (
        0.30,
        (
            "/m/02dgv",    # 348 Door
            "/m/03wwcy",   # 349 Doorbell
            "/m/07r67yg",  # 350 Ding-dong
            "/m/02y_763",  # 351 Sliding door
            "/m/07r4wb8",  # 353 Knock
        ),
    ),
}


@dataclass
class ClassifiedEvent:
    cls: str
    start_ms: int
    end_ms: int
    duration: str          # "continuous" | "short"
    uncertainty: str       # "low" | "medium" | "high"
    max_score: float       # 原始 YAMNet 帧得分（非校准概率）
    top_label: str
    top_mid: str


def default_models_dir() -> Path:
    env_dir = os.environ.get("OIDO_MODELS_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path(__file__).resolve().parents[3] / "models"


def resolve_class_groups(class_map_path: Path) -> tuple[dict[int, str], dict[int, str], dict[str, tuple[float, list[int]]]]:
    """从锁定的 yamnet_class_map.csv 按稳定 MID 解析出每组实际模型索引，缺失 MID 立即报错。"""
    class_names: dict[int, str] = {}
    class_mids: dict[int, str] = {}
    mid_to_idx: dict[str, int] = {}
    with class_map_path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            idx = int(row["index"])
            mid = row["mid"].strip()
            name = row["display_name"].strip()
            class_names[idx] = name
            class_mids[idx] = mid
            mid_to_idx[mid] = idx

    resolved: dict[str, tuple[float, list[int]]] = {}
    for group_name, (threshold, mids) in CLASS_GROUP_MIDS.items():
        indices: list[int] = []
        for mid in mids:
            if mid not in mid_to_idx:
                raise ValueError(f"YAMNet class map missing mid {mid!r} for group {group_name!r}")
            indices.append(mid_to_idx[mid])
        resolved[group_name] = (threshold, sorted(set(indices)))
    return class_names, class_mids, resolved


class _YamnetRuntime:
    def __init__(self, model_path: Path, class_map_path: Path) -> None:
        import onnxruntime as ort  # type: ignore[import-untyped]

        if not class_map_path.exists():
            raise FileNotFoundError(f"missing yamnet class map: {class_map_path}")
        self.class_names, self.class_mids, self.class_groups = resolve_class_groups(class_map_path)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name

    def predict_frames(self, waveform_16k: np.ndarray) -> np.ndarray:
        wav = np.asarray(waveform_16k, dtype=np.float32).reshape(-1)
        if wav.shape[0] < YAMNET_SR:
            wav = np.pad(wav, (0, YAMNET_SR - wav.shape[0]))
        scores = self.session.run(None, {self.input_name: wav})[0]
        return np.asarray(scores, dtype=np.float32)


_LOCK = threading.Lock()
_CACHE: dict[Path, _YamnetRuntime | None] = {}


def _get_runtime(models_dir: Path | None = None) -> _YamnetRuntime | None:
    mdir = (models_dir or default_models_dir()).resolve()
    with _LOCK:
        if mdir in _CACHE:
            return _CACHE[mdir]
        model_path = mdir / "yamnet.onnx"
        class_map_path = mdir / "yamnet_class_map.csv"
        if not model_path.exists() or not class_map_path.exists():
            _CACHE[mdir] = None
            return None
        try:
            rt = _YamnetRuntime(model_path, class_map_path)
            _CACHE[mdir] = rt
            return rt
        except Exception:
            _CACHE[mdir] = None
            return None


def yamnet_available(models_dir: Path | None = None) -> bool:
    return _get_runtime(models_dir) is not None


def _resample_16k(samples: np.ndarray, sr: int) -> np.ndarray:
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr == YAMNET_SR:
        return x
    g = gcd(sr, YAMNET_SR)
    return resample_poly(x, YAMNET_SR // g, sr // g).astype(np.float32)


def _uncertainty_for(score: float) -> str:
    """将原始模型分档映射为粗粒度不确定度提示（非校准概率）。"""
    if score >= 0.65:
        return "low"
    if score >= 0.42:
        return "medium"
    return "high"


def measure_speech_presence(
    samples: np.ndarray,
    sr: int,
    *,
    models_dir: Path | None = None,
) -> dict[str, Any] | None:
    """用 YAMNet 评估一段音频的人声得分证据（供声纹登记质量门排除纯正弦/非人声用）。"""
    rt = _get_runtime(models_dir)
    if rt is None or sr <= 0:
        return None
    wav = _resample_16k(samples, sr)
    if wav.shape[0] == 0:
        return {"max_speech_score": 0.0, "mean_speech_score": 0.0, "top_label": "empty", "top_score": 0.0}
    scores = rt.predict_frames(wav)
    _, speech_indices = rt.class_groups["speech"]
    speech_sub = scores[:, speech_indices]
    frame_speech = speech_sub.max(axis=1)
    overall_max = scores.max(axis=0)
    top_idx = int(np.argmax(overall_max))
    return {
        "max_speech_score": round(float(frame_speech.max()), 4),
        "mean_speech_score": round(float(frame_speech.mean()), 4),
        "top_label": rt.class_names.get(top_idx, str(top_idx)),
        "top_score": round(float(overall_max[top_idx]), 4),
    }


def classify_environment_audio(
    samples: np.ndarray,
    sr: int,
    *,
    models_dir: Path | None = None,
) -> tuple[bool, list[ClassifiedEvent], dict[str, Any]]:
    """对音频窗口跑 YAMNet 分类，返回 (available, events, meta)。"""
    rt = _get_runtime(models_dir)
    if rt is None:
        return False, [], {"classifier_status": "model_unavailable"}

    wav = _resample_16k(samples, sr)
    total_ms = round(len(wav) * 1000.0 / YAMNET_SR) if len(wav) > 0 else 0
    if total_ms <= 0:
        return True, [], {"classifier_status": YAMNET_MODEL_ID, "frames": 0}

    # 静音快速跳过：避免极底噪随机产生虚高分数
    rms = float(np.sqrt(np.mean(wav.astype(np.float64) ** 2)))
    if rms < 1e-4:
        return True, [], {"classifier_status": YAMNET_MODEL_ID, "frames": 0, "below_floor": True}

    scores = rt.predict_frames(wav)  # shape: [n_frames, 521]
    n_frames = int(scores.shape[0])
    events: list[ClassifiedEvent] = []

    for cls_name, (threshold, idx_list) in rt.class_groups.items():
        valid_indices = [i for i in idx_list if i < scores.shape[1]]
        if not valid_indices:
            continue
        sub = scores[:, valid_indices]
        frame_max = sub.max(axis=1)
        frame_arg = sub.argmax(axis=1)
        active = frame_max >= threshold
        if not np.any(active):
            continue

        spans: list[tuple[int, int]] = []
        in_span = False
        s0 = 0
        for fi, flag in enumerate(active):
            if flag and not in_span:
                in_span = True
                s0 = fi
            elif not flag and in_span:
                spans.append((s0, fi - 1))
                in_span = False
        if in_span:
            spans.append((s0, n_frames - 1))

        merged: list[tuple[int, int]] = []
        for a, b in spans:
            if merged and a - merged[-1][1] <= 2:
                merged[-1] = (merged[-1][0], b)
            else:
                merged.append((a, b))

        for a, b in merged:
            seg_scores = frame_max[a : b + 1]
            best_rel = int(np.argmax(seg_scores))
            best_score = float(seg_scores[best_rel])
            best_idx = valid_indices[int(frame_arg[a + best_rel])]
            start_ms = a * YAMNET_HOP_MS
            end_ms = min(total_ms, b * YAMNET_HOP_MS + YAMNET_FRAME_MS)
            dur_ms = max(0, end_ms - start_ms)
            is_continuous = dur_ms >= 3000 or (total_ms > 0 and dur_ms / total_ms >= 0.55)
            events.append(ClassifiedEvent(
                cls=cls_name,
                start_ms=start_ms,
                end_ms=end_ms,
                duration="continuous" if is_continuous else "short",
                uncertainty=_uncertainty_for(best_score),
                max_score=round(best_score, 4),
                top_label=rt.class_names.get(best_idx, str(best_idx)),
                top_mid=rt.class_mids.get(best_idx, ""),
            ))

    events.sort(key=lambda e: (e.start_ms, -e.max_score))
    return True, events, {
        "classifier_status": YAMNET_MODEL_ID,
        "frames": n_frames,
        "score_kind": "raw_yamnet_frame_score",
    }
