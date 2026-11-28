"""本地环境声音分类器（Google YAMNet ONNX，Apache-2.0，CPU 推理）。

将 AudioSet 521 类帧级打分聚合为可解释的环境声事件（猫叫、狗叫、人声、交通、雨声、音乐、笑声、咳嗽、键盘、敲门等），
给出精确的起止毫秒区间（start_ms / end_ms）与不确定度。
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

# 粗类聚合表：将 AudioSet 细类映射为可读、保守的环境声事件类
# (每类附默认触发阈值：短突发类稍低以便捕捉短促猫叫/敲门，持续类略高减少误报)
CLASS_GROUPS: dict[str, tuple[float, set[int]]] = {
    "cat_meow": (0.25, {76, 77, 78, 79, 80}),          # Cat, Purr, Meow, Hiss, Caterwaul
    "dog_bark": (0.28, {69, 70, 71, 72, 73, 74, 75}),  # Dog, Bark, Yip, Howl, Bow-wow, Growling, Whimper
    "speech": (0.35, {0, 1, 2, 3, 4, 10, 65, 66, 67}), # Speech, Child speech, Conversation, Narration, Whispering, Chatter, Crowd
    "laughter": (0.30, {13, 14, 15, 16, 17, 18}),      # Laughter, Baby laughter, Giggle, Snicker, Chuckle
    "cough_sneeze": (0.30, {42, 43, 44, 45}),          # Cough, Throat clearing, Sneeze, Sniff
    "traffic": (0.32, {294, 300, 301, 302, 307, 309, 314, 316, 317, 318, 321, 322, 329}),
    "rain": (0.32, {276, 283, 284, 285, 287, 288}),    # Wind, Rain, Raindrop, Rain on surface, Thunder
    "music": (0.35, {27, 132, 133, 134, 135}),         # Singing, Music, Musical instrument
    "keyboard_typing": (0.32, {381, 382, 383}),        # Typing, Typewriter, Computer keyboard
    "door_knock": (0.30, {348, 350, 353, 354}),        # Door, Doorbell, Knock, Tap
}


@dataclass
class ClassifiedEvent:
    cls: str
    start_ms: int
    end_ms: int
    duration: str          # "continuous" | "short"
    uncertainty: str       # "low" | "medium" | "high"
    max_score: float
    top_label: str


def default_models_dir() -> Path:
    env_dir = os.environ.get("OIDO_MODELS_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path(__file__).resolve().parents[3] / "models"


class _YamnetRuntime:
    def __init__(self, model_path: Path, class_map_path: Path) -> None:
        import onnxruntime as ort  # type: ignore[import-untyped]

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.class_names: dict[int, str] = {}
        if class_map_path.exists():
            with class_map_path.open("r", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    self.class_names[int(row["index"])] = row["display_name"]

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
        if not model_path.exists():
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
    if score >= 0.65:
        return "low"
    if score >= 0.42:
        return "medium"
    return "high"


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
        return True, [], {"classifier_status": "yamnet_onnx_v1", "frames": 0}

    # 静音快速跳过：避免极底噪随机产生虚高分数
    rms = float(np.sqrt(np.mean(wav.astype(np.float64) ** 2)))
    if rms < 1e-4:
        return True, [], {"classifier_status": "yamnet_onnx_v1", "frames": 0, "below_floor": True}

    scores = rt.predict_frames(wav)  # shape: [n_frames, 521]
    n_frames = int(scores.shape[0])
    events: list[ClassifiedEvent] = []

    for cls_name, (threshold, indices) in CLASS_GROUPS.items():
        idx_list = sorted(i for i in indices if i < scores.shape[1])
        if not idx_list:
            continue
        sub = scores[:, idx_list]
        # 该组每帧取最大置信度（避免 AudioSet 父子类互斥稀释）
        frame_max = sub.max(axis=1)
        frame_arg = sub.argmax(axis=1)
        active = frame_max >= threshold
        if not np.any(active):
            continue

        # 合并相邻（间隔 <= 1 帧）的激活区间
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
            best_idx = idx_list[int(frame_arg[a + best_rel])]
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
            ))

    events.sort(key=lambda e: (e.start_ms, -e.max_score))
    return True, events, {"classifier_status": YAMNET_MODEL_ID, "frames": n_frames}
