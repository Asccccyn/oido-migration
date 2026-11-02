# 执行包 GLM_EXECUTION_VOICE_RECALL_20261102 P2 §6.2/§6.4：
# 可读投影 readable_overview —— 只从 facts 派生确定性文字；缺测省略不伪造；
# 不写绝对无声；停顿只给时间区间；低置信对齐不产语速；pitch 不入默认概览。
import pytest

from oido.prosody.projections import evidence_overview, readable_overview


def _facts(**over):
    base = {
        "sr": 48000,
        "duration_s": 5.481,
        "range_ms": [0, 5481],
        "leading_silence_s": 0.0,
        "trailing_silence_s": 2.52,
        "voiced_total_s": 2.14,
        "speech_mean_dbfs": -21.3,
        "pauses": [{"start_s": 2.14, "end_s": 2.96, "duration_ms": 820.0}],
        "units": [],
        "unit_pitch_st": [],
        "pitch_span_st": 6.2,
        "limits": ["unaligned"],
        "alignment_source": "energy_syllable_centers",
    }
    base.update(over)
    return base


def test_typical_facts_readable_lines():
    text = readable_overview(_facts())
    assert text is not None
    assert "录音总长约 5.5 秒" in text
    assert "0.0—3.0 秒之间检测到语音" in text
    assert "语音段平均录音电平约 -21 dBFS" in text
    assert "末尾 2.5 秒未检测到语音（低于检测阈，非绝对无声）" in text
    assert "停顿约 0.8 秒（时间区间，未做逐字定位）" in text
    # §6.4：低质量 pitch 不入默认概览；低置信对齐不产语速
    assert "音高" not in text and "semitone" not in text
    assert "语速" not in text


def test_overview_carries_readable_and_validates():
    facts = _facts()
    overview = evidence_overview(analysis_id="an_t", revision=1, facts=facts)
    assert overview["readable"] == readable_overview(facts)


def test_unvoiced_honest_no_absolute_silence():
    text = readable_overview(_facts(voiced_total_s=0.0, pauses=[]))
    assert "整段未检测到语音（检测阈 −50 dBFS；不能据此断言绝对无声）" in text


def test_missing_level_omits_not_fabricates():
    facts = _facts()
    del facts["speech_mean_dbfs"]  # 旧 facts 无电平键
    text = readable_overview(facts)
    assert text is not None and "电平" not in text


def test_legacy_facts_without_level_keys():
    """历史分析（无 speech_mean_dbfs）重查概览：电平行省略，其余照常。"""
    overview = evidence_overview(
        analysis_id="an_legacy", revision=1, facts=_facts()
        | {"speech_mean_dbfs": None}
    )
    assert "电平" not in overview["readable"]


def test_empty_or_invalid_facts_returns_none():
    assert readable_overview({}) is None
    assert readable_overview({"duration_s": 0}) is None
    assert readable_overview({"duration_s": -1.0}) is None


def test_rate_only_with_reliable_alignment():
    text = readable_overview(
        _facts(alignment_source=None, units=[{"text": "周"}, {"text": "佳"}, {"text": "明"}])
    )
    assert "语速约 1.4 音节/秒" in text


def test_short_pauses_omitted():
    text = readable_overview(
        _facts(pauses=[{"start_s": 1.0, "end_s": 1.3, "duration_ms": 300.0}])
    )
    assert "停顿" not in text
