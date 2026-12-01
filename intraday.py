# -*- coding: utf-8 -*-
"""盘中动态实时监控的调度与异动判定（纯标准库、无网络）。

本模块只负责三类与「时间 / 阈值」相关的计算，不抓取行情：

1. 刷新节奏：手动档位（5 分钟 / 1 分钟 / 15 秒）+ 抓取前的随机 jitter（防封禁）；
2. 实时百分位：把当前最新价放进「过去 250 个交易日」的窗口求百分位；
3. 异动预警：VIX 盘中飙升、金银比突破、综合评分突破；默认阈值
   10% / 85 / 75，可由 adaptive 模块学习到的历史分位数覆盖。

所有函数都被设计为「给什么算什么、异常不抛出」：任一输入异常都会返回
结构完整的降级结果，绝不拖垮看板主线程。结果均可直接 JSON 序列化。
"""
from __future__ import annotations

import bisect
import math
import random
import time
from datetime import datetime
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# 配置：盘中刷新节奏与异动阈值
# ---------------------------------------------------------------------------
REFRESH_MIN_SECONDS = 15.0
REFRESH_MAX_SECONDS = 30.0
JITTER_MIN_SECONDS = 0.4
JITTER_MAX_SECONDS = 1.8
LOOKBACK_WINDOW = 250

# V5.1 手动可选的三档刷新频率：默认「1 分钟（平衡）」
REFRESH_PROFILES: dict[str, dict[str, Any]] = {
    "5m": {"key": "5m", "label": "5分钟（极稳）", "seconds": 300.0},
    "1m": {"key": "1m", "label": "1分钟（平衡）", "seconds": 60.0},
    "15s": {"key": "15s", "label": "15秒（激进）", "seconds": 15.0},
}
DEFAULT_PROFILE = "1m"


def resolve_profile(key: Any) -> dict[str, Any]:
    """把用户选择的档位键解析成完整配置。

    Args:
        key: 5m / 1m / 15s；也接受 ``{"key": ...}`` 形式与中文标签。

    Returns:
        含 key / label / seconds 的字典副本；非法输入回退默认「1 分钟」。
    """
    raw = key.get("key") if isinstance(key, Mapping) else key
    candidate = str(raw or "").strip()
    if candidate in REFRESH_PROFILES:
        return dict(REFRESH_PROFILES[candidate])
    for profile in REFRESH_PROFILES.values():
        if candidate and candidate == profile["label"]:
            return dict(profile)
    return dict(REFRESH_PROFILES[DEFAULT_PROFILE])


def derive_profile(
    key: Any = DEFAULT_PROFILE,
    seconds: float | None = None,
    live_hint: bool = True,
) -> dict[str, Any]:
    """把「档位键 / 显式秒数」归一到统一配置，供 Web 与 tkinter 共用。

    显式 ``seconds`` 优先于档位键（对应 ``--interval N``）：若它恰好等于某个
    档位周期则直接采用该档位；否则借用最接近的档位做调度依据，并把
    ``custom`` 置为 True，让界面显示真实周期而不是档位文案。

    Args:
        key: 档位键 5m / 1m / 15s，或中文标签；非法值回退默认档。
        seconds: 显式刷新周期（秒）；小于 1 或非法时忽略。
        live_hint: 调用方是否要求盘中实时评分。

    Returns:
        含 key / label / seconds / custom / live_mode 的字典。
    """
    profile = resolve_profile(key)
    value = float(profile["seconds"])
    custom = False
    if seconds is not None:
        try:
            candidate = float(seconds)
        except (TypeError, ValueError):
            candidate = 0.0
        if candidate >= 1.0:
            value = candidate
            matched = [p for p in REFRESH_PROFILES.values()
                       if abs(p["seconds"] - candidate) < 0.5]
            if matched:
                profile = dict(matched[0])
            else:
                custom = True
                profile = dict(min(REFRESH_PROFILES.values(),
                                   key=lambda p: abs(p["seconds"] - candidate)))
    return {
        "key": profile["key"],
        "label": profile["label"],
        "seconds": value,
        "custom": custom,
        "live_mode": bool(live_hint) and value <= 60.0,
    }


def refresh_profile_options() -> list[dict[str, Any]]:
    """返回全部刷新档位（按 5m / 1m / 15s 顺序），供下拉框与单选项渲染。

    Returns:
        每项含 key / label / seconds 的字典副本列表。
    """
    return [dict(profile) for profile in REFRESH_PROFILES.values()]


VIX_SPIKE_PCT = 10.0          # VIX 盘中拉升超过 10%
RATIO_BREAK_LEVEL = 85.0      # 金银比瞬间突破 85
SCORE_CRITICAL_LEVEL = 75.0   # 综合风险评分突破 75（极高危）

VIX_KEY = "vix"
RATIO_KEY = "gold_silver_ratio"

VIX_LABEL = "VIX 盘中飙升"
RATIO_LABEL = "金银比突破 85"
SCORE_LABEL = "综合评分极高危"

ALERT_DISCLAIMER = (
    "异动预警来自公开行情阈值与本地启发式规则，仅提示观察，"
    "不预示行情走向、不构成投资建议。"
)


# ---------------------------------------------------------------------------
# 刷新节奏
# ---------------------------------------------------------------------------
def random_refresh_delay(
    low: float = REFRESH_MIN_SECONDS,
    high: float = REFRESH_MAX_SECONDS,
    rng: random.Random | None = None,
) -> float:
    """返回下一次自动刷新的随机等待秒数。

    随机化间隔可以避免多个客户端以完全相同的节奏请求上游接口，
    配合 :func:`random_jitter` 形成双层防封禁抖动。

    Args:
        low: 最小秒数，默认 15。
        high: 最大秒数，默认 30。
        rng: 可选的随机数发生器（单测可注入固定种子）。

    Returns:
        [low, high] 区间内的秒数，保留 3 位小数；参数非法时回退默认值。
    """
    try:
        lo, hi = float(low), float(high)
        if not (math.isfinite(lo) and math.isfinite(hi)) or lo <= 0 or hi < lo:
            lo, hi = REFRESH_MIN_SECONDS, REFRESH_MAX_SECONDS
        source = rng or random
        return round(source.uniform(lo, hi), 3)
    except (TypeError, ValueError, OverflowError):
        return REFRESH_MIN_SECONDS


def random_jitter(
    low: float = JITTER_MIN_SECONDS,
    high: float = JITTER_MAX_SECONDS,
    rng: random.Random | None = None,
) -> float:
    """返回抓取前的随机抖动秒数（``time.sleep`` 的入参）。

    Args:
        low: 最小秒数。
        high: 最大秒数。
        rng: 可选的随机数发生器。

    Returns:
        [low, high] 区间内的秒数；参数非法时回退 0。
    """
    try:
        lo, hi = float(low), float(high)
        if not (math.isfinite(lo) and math.isfinite(hi)) or lo < 0 or hi < lo:
            return 0.0
        source = rng or random
        return round(source.uniform(lo, hi), 3)
    except (TypeError, ValueError, OverflowError):
        return 0.0


# ---------------------------------------------------------------------------
# 实时百分位
# ---------------------------------------------------------------------------
def live_percentile(
    value: Any,
    history: Sequence[Any],
    window: int = LOOKBACK_WINDOW,
    min_samples: int = 20,
) -> float | None:
    """计算「当前最新价」在历史窗口中的百分位（0~1）。

    与 ``backtest.rolling_percentiles`` 的中点排名口径一致：
    并列值取中点，常数序列返回 0.5。这里只取历史末尾 ``window``
    个有效数值，因此最新价的变动会实时改变百分位。

    Args:
        value: 当前实时最新价。
        history: 历史日线序列（时间升序）。
        window: 回看窗口，默认 250 个交易日。
        min_samples: 少于该样本数时返回 None（避免小样本误判）。

    Returns:
        0~1 的百分位；输入无效或样本不足时返回 None。
    """
    try:
        cur = float(value)
        if not math.isfinite(cur):
            return None
        size = max(2, int(window))
        need = max(2, int(min_samples))
        sample: list[float] = []
        for item in list(history)[-size:]:
            number = float(item)
            if math.isfinite(number):
                sample.append(number)
        if len(sample) < need:
            return None
        ordered = sorted(sample)
        low = bisect.bisect_left(ordered, cur)
        high = bisect.bisect_right(ordered, cur)
        return (low + high) / (2.0 * len(ordered))
    except (TypeError, ValueError, OverflowError, IndexError):
        return None


# ---------------------------------------------------------------------------
# 异动预警
# ---------------------------------------------------------------------------
def card_values(cards: Any) -> dict[str, dict[str, float | None]]:
    """从看板卡片中提取异动判定所需的数值字段。

    Args:
        cards: ``snapshot_to_dict`` 的 cards 列表（或可迭代对象）。

    Returns:
        key -> ``{"raw_value": ..., "raw_change_pct": ...}``；坏值记为 None。
    """
    result: dict[str, dict[str, float | None]] = {}
    for card in cards or []:
        if not isinstance(card, Mapping):
            continue
        key = str(card.get("key") or "")
        if not key:
            continue

        def _num(name: str) -> float | None:
            """把卡片字段安全转成有限浮点数。"""
            try:
                number = float(card.get(name))
                return number if math.isfinite(number) else None
            except (TypeError, ValueError, OverflowError):
                return None

        result[key] = {"raw_value": _num("raw_value"),
                       "raw_change_pct": _num("raw_change_pct")}
    return result


def _safe_number(value: Any) -> float | None:
    """把任意值安全转成有限浮点数，失败返回 None。"""
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _reason(key: str, label: str, detail: str, value: Any) -> dict[str, Any]:
    """构造一条异动原因。"""
    return {"key": key, "label": label, "detail": detail, "value": value}


def detect_anomalies(
    cards: Any = None,
    radar: Mapping[str, Any] | None = None,
    previous_cards: Mapping[str, Mapping[str, float | None]] | None = None,
    previous_score: Any = None,
    demo: bool = False,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """检测三类盘中异动并生成可直接展示 / 播放提示音的结果。

    Args:
        cards: 当前看板卡片（含 raw_value / raw_change_pct）。
        radar: ``crisis_radar.build_radar_payload`` 的结果。
        previous_cards: 上一次刷新由 :func:`card_values` 生成的数值快照。
        previous_score: 上一次刷新的综合风险评分。
        demo: True 时强制三条异动全部触发（仅用于界面试演，明确标注）。
        thresholds: 可选的阈值覆盖（来自自适应阈值模块）；缺省值仍为
            VIX 10% / 金银比 85 / 评分 75，旧调用完全兼容。

    Returns:
        含 ``active`` / ``reasons`` / ``headline`` / ``signature`` 的字典。
    """
    values = card_values(cards)
    reasons: list[dict[str, Any]] = []
    spike_level = _safe_number((thresholds or {}).get("vix_spike_pct")) or VIX_SPIKE_PCT
    ratio_level = _safe_number((thresholds or {}).get("ratio_level")) or RATIO_BREAK_LEVEL
    score_level = _safe_number((thresholds or {}).get("score_level")) or SCORE_CRITICAL_LEVEL
    threshold_mode = "learned" if (thresholds or {}).get("mode") == "learned" else "static"

    # --- 1) VIX 盘中飙升：优先用「较上次刷新」的跳涨，缺少时退回日涨跌幅 ---
    vix = values.get(VIX_KEY, {})
    vix_now = vix.get("raw_value")
    vix_prev = None
    if previous_cards and isinstance(previous_cards.get(VIX_KEY), Mapping):
        vix_prev = _safe_number(previous_cards[VIX_KEY].get("raw_value"))
    vix_jump: float | None = None
    vix_basis = "较前收盘"
    if vix_now is not None and vix_prev is not None and vix_prev > 0:
        vix_jump = (vix_now / vix_prev - 1.0) * 100.0
        vix_basis = "较上次刷新"
    elif vix.get("raw_change_pct") is not None:
        vix_jump = vix["raw_change_pct"]
    if demo or (vix_jump is not None and vix_jump > spike_level):
        reasons.append(_reason(
            "vix", VIX_LABEL,
            f"VIX {'' if vix_now is None else format(vix_now, '.2f')} · "
            f"{vix_basis} +{0 if vix_jump is None else max(0.0, vix_jump):.2f}% "
            f"(阈值 +{spike_level:.1f}%)",
            None if vix_jump is None else round(vix_jump, 2),
        ))

    # --- 2) 金银比突破阈值：当前高于阈值即持续告警，首次上穿单独标注 ---
    ratio = values.get(RATIO_KEY, {})
    ratio_now = ratio.get("raw_value")
    ratio_prev = None
    if previous_cards and isinstance(previous_cards.get(RATIO_KEY), Mapping):
        ratio_prev = _safe_number(previous_cards[RATIO_KEY].get("raw_value"))
    if demo or (ratio_now is not None and ratio_now > ratio_level):
        crossed = ratio_prev is None or ratio_prev <= ratio_level
        reasons.append(_reason(
            "ratio", f"金银比突破 {ratio_level:g}",
            f"金银比 {'' if ratio_now is None else format(ratio_now, '.2f')} · "
            + ("瞬间上穿" if crossed else "持续高于")
            + f" {ratio_level:g}",
            None if ratio_now is None else round(ratio_now, 2),
        ))

    # --- 3) 综合评分突破阈值 ---
    score = _safe_number((radar or {}).get("risk_score"))
    score_prev = _safe_number(previous_score)
    if demo or (score is not None and score > score_level):
        crossed = score_prev is None or score_prev <= score_level
        reasons.append(_reason(
            "score", SCORE_LABEL,
            f"综合风险评分 {'' if score is None else format(score, '.1f')}/100 · "
            + ("新突破" if crossed else "持续高于")
            + f" {score_level:g}",
            None if score is None else round(score, 1),
        ))

    if demo:
        # 试演不编造数值，只展示被强制触发的阈值条件
        demo_details = {
            "vix": f"VIX 盘中拉升 > {spike_level:.1f}%（试演强制）",
            "ratio": f"金银比突破 {ratio_level:g}（试演强制）",
            "score": f"综合风险评分 > {score_level:g}（试演强制）",
        }
        for item in reasons:
            item["detail"] = demo_details.get(item["key"], item["detail"])
            item["value"] = None

    active = bool(reasons)
    keys = sorted(item["key"] for item in reasons)
    if demo:
        level = "critical"
    elif "score" in keys or len(keys) >= 2:
        level = "critical"
    else:
        level = "warn"
    headline = "异动预警：" + " · ".join(item["label"] for item in reasons) if active else ""

    return {
        "available": True,
        "active": active,
        "level": level if active else "none",
        "reasons": reasons,
        "headline": headline,
        "signature": "|".join(keys),
        "thresholds": {
            "vix_spike_pct": spike_level,
            "ratio_level": ratio_level,
            "score_level": score_level,
            "mode": threshold_mode,
        },
        "vix_basis": vix_basis,
        "is_demo": bool(demo),
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "disclaimer": ALERT_DISCLAIMER,
    }


def unavailable_anomaly(reason: str) -> dict[str, Any]:
    """返回结构完整的「异动检测不可用」结果。"""
    return {
        "available": False, "active": False, "level": "none", "reasons": [],
        "headline": "", "signature": "", "thresholds": {
            "vix_spike_pct": VIX_SPIKE_PCT, "ratio_level": RATIO_BREAK_LEVEL,
            "score_level": SCORE_CRITICAL_LEVEL, "mode": "static",
        },
        "vix_basis": "--", "is_demo": False, "reason": reason,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "disclaimer": ALERT_DISCLAIMER,
    }


def anomaly_summary(anomaly: Mapping[str, Any]) -> list[str]:
    """生成命令行诊断用的多行文本。"""
    if not anomaly or not anomaly.get("active"):
        return ["异动预警：无（三项阈值均未触发）"]
    lines = [f"{anomaly.get('headline', '') or '异动预警'}  [{anomaly.get('level', '')}]"]
    for item in anomaly.get("reasons") or []:
        lines.append(f"  - {item.get('label', '')}：{item.get('detail', '')}")
    if anomaly.get("is_demo"):
        lines.append("  （试演模式 · 非真实异动）")
    lines.append(f"  {anomaly.get('disclaimer', '')}")
    return lines


def wait_refresh(stop_event: Any, low: float = REFRESH_MIN_SECONDS,
                 high: float = REFRESH_MAX_SECONDS) -> bool:
    """可中断的随机等待；供后台调度线程调用。

    Args:
        stop_event: 带 ``wait(timeout)`` 的事件对象（通常是 threading.Event）。
        low: 最小秒数。
        high: 最大秒数。

    Returns:
        True 表示收到停止信号，False 表示等待完成。
    """
    delay = random_refresh_delay(low, high)
    try:
        return bool(stop_event.wait(delay))
    except (AttributeError, TypeError):
        time.sleep(delay)
        return False
