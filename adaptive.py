# -*- coding: utf-8 -*-
"""阈值自学习：用历史分布自动标定 VIX / 金银比等指标的变色阈值。

为什么不用固定阈值
------------------
固定阈值（如 VIX>30 变红、金银比>90 变紫）在长周期里会失效：
低波动年代的 25 已经很高，高波动年代的 30 可能只是常态。
本模块把「阈值」改为从最近 N 个交易日的历史分布中学出来的分位数：

    VIX          p95 红 / p80 橙 / p10 绿 / p25 蓝
    金银比        p95 紫 / p85 橙 / p05 绿 / p20 蓝
    DXY / 10Y    p95 红 / p80 橙 / 低分位绿蓝
    涨跌幅类指标  p95 红 / p05 绿 / p85 橙 / p15 蓝（沿用涨红跌绿）

工程上的四道保险
----------------
1. 只用真实历史日线学习；历史序列标记为模拟时只展示学习结果、不应用；
2. 学到的分位数会被夹在静态锚点附近（0.5~2 倍），极端数据不会把阈值带偏；
3. 采用 EMA 平滑（默认学习率 0.35），阈值逐日跟随而不是一夜跳变，并落盘持久化；
4. 任何一步失败都返回结构完整的 payload，界面自动退回原来的固定阈值。

数据来源是已有的日线缓存：回测快照（250+ 日）与 180 天走势缓存。本模块
本身不发网络请求；需要重拉历史时先刷新走势/回测，阈值会在下一次快照自动重学。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from market_data import INDICATORS, Rule

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
DEFAULT_WINDOW = 250          # 默认回看交易日，与回测的 250 日百分位口径一致
MIN_SAMPLES = 60              # 少于该样本数不学习，避免小样本误判
DEFAULT_LEARNING_RATE = 0.35  # EMA 学习率：0=完全不动，1=立刻采用新分位数
CACHE_TTL_SECONDS = 1800.0    # 内存缓存 30 分钟
STATE_PATH = Path(__file__).resolve().parent / "thresholds_state.json"
STATE_VERSION = 1

CORE_KEYS: tuple[str, ...] = ("vix", "tnx", "gold_silver_ratio", "ndx")
QUANTILES: tuple[str, ...] = ("p05", "p10", "p15", "p20", "p25", "p50",
                              "p80", "p85", "p95")

# 输出步长，避免阈值出现 27.3846 这种无法阅读的数字
STEP: dict[str, float] = {
    "vix": 0.1,
    "tnx": 0.05,
    "dxy": 0.5,
    "gold_silver_ratio": 0.5,
    "ndx": 0.1,
    "gold": 0.1,
    "silver": 0.1,
    "btc": 0.1,
}
CHANGE_CLAMP = 12.0  # 涨跌幅类指标的阈值夹取范围 ±12%

# 每条规则：(比较符, 分位数, 语义色)。顺序即优先级，保持不变色语义。
LAYOUT_VALUE: dict[str, tuple[tuple[str, str, str], ...]] = {
    "vix": (("gt", "p95", "red"), ("gt", "p80", "orange"),
            ("lt", "p10", "green"), ("lt", "p25", "blue")),
    "gold_silver_ratio": (("gt", "p95", "purple"), ("gt", "p85", "orange"),
                          ("lt", "p05", "green"), ("lt", "p20", "blue")),
    "dxy": (("gt", "p95", "red"), ("gt", "p80", "orange"),
            ("lt", "p05", "green"), ("lt", "p20", "blue")),
    "tnx": (("gt", "p95", "red"), ("gt", "p80", "orange"),
            ("lt", "p10", "green"), ("lt", "p25", "blue")),
}
LAYOUT_CHANGE: tuple[tuple[str, str, str], ...] = (
    ("gt", "p95", "red"), ("lt", "p05", "green"),
    ("gt", "p85", "orange"), ("lt", "p15", "blue"),
)
FALLBACK_LABELS: dict[str, str] = {
    "red": "极高位", "purple": "历史高位区", "orange": "偏高",
    "green": "低位", "blue": "偏低", "neutral": "常态",
}
VIX_SPIKE_CLAMP = (5.0, 25.0)  # VIX 盘中异动阈值允许学习的范围
ALERT_KEYS = ("vix_spike_pct", "ratio_level", "score_level")

DISCLAIMER = (
    "自学习阈值只是历史分位数的统计标定，会随行情变化而移动，"
    "不是预测，也不构成投资建议。"
)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _safe_number(value: Any) -> float | None:
    """把任意值安全转成有限浮点数。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def percentile(values: Sequence[Any], q: float) -> float | None:
    """线性插值分位数（q 为 0~100）。

    Args:
        values: 任意数值序列；NaN / None / 非数值会被跳过。
        q: 分位点，例如 95 表示 p95。

    Returns:
        分位数值；无有效样本时返回 None。
    """
    clean = [v for v in (_safe_number(item) for item in values) if v is not None]
    if not clean:
        return None
    if len(clean) == 1:
        return clean[0]
    clean.sort()
    rank = max(0.0, min(100.0, float(q))) / 100.0 * (len(clean) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return clean[low]
    return clean[low] + (clean[high] - clean[low]) * (rank - low)


def round_step(value: float, step: float) -> float:
    """按给定步长取整，让阈值易读。"""
    if step <= 0:
        return round(float(value), 2)
    return round(round(float(value) / step) * step, 4)


def clamp(value: float, low: float, high: float) -> float:
    """把数值限制在 [low, high] 内。"""
    return max(low, min(high, float(value)))


def _daily_changes(values: Sequence[Any]) -> list[float]:
    """把价格序列转换为每日涨跌幅百分数（跳过非正值）。"""
    result: list[float] = []
    previous: float | None = None
    for raw in values:
        current = _safe_number(raw)
        if current is None or current <= 0:
            previous = None
            continue
        if previous is not None and previous > 0:
            result.append((current / previous - 1.0) * 100.0)
        previous = current
    return result


def _tail(values: Sequence[Any], window: int) -> list[float]:
    """取序列末尾 window 个有效有限数值。"""
    result: list[float] = []
    for raw in list(values)[-max(2, int(window)):]:
        number = _safe_number(raw)
        if number is not None:
            result.append(number)
    return result


def _clamp_bounds(key: str, bounds: dict[str, float], anchor: float,
                  basis: str) -> dict[str, float]:
    """按静态锚点夹取阈值，并修正上下档位的先后顺序。"""
    result: dict[str, float] = {}
    if basis == "change_pct":
        low, high = -CHANGE_CLAMP, CHANGE_CLAMP
    else:
        anchor = abs(anchor) if anchor > 0 else 1.0
        low, high = anchor * 0.5, anchor * 2.0
    for name, value in bounds.items():
        number = _safe_number(value)
        if number is None:
            continue
        result[name] = round_step(clamp(number, low, high), STEP.get(key, 0.01))
    # 夹取后可能出现高档位被压到低档位之下，强制维持优先级顺序
    for high_key, low_key in (("p95", "p85"), ("p85", "p80")):
        if high_key in result and low_key in result and result[high_key] < result[low_key]:
            result[high_key] = result[low_key]
    if "p05" in result and "p15" in result and result["p05"] > result["p15"]:
        result["p05"] = result["p15"]
    if "p10" in result and "p25" in result and result["p10"] > result["p25"]:
        result["p10"] = result["p25"]
    return result


def _labels_for(key: str) -> dict[str, str]:
    """沿用静态规则的状态文案，避免学习后颜色与文字含义脱节。"""
    labels = dict(FALLBACK_LABELS)
    indicator = next((ind for ind in INDICATORS if ind.key == key), None)
    if indicator is not None:
        for rule in indicator.rules:
            labels[rule.tone] = rule.label
    return labels


def _build_rules(key: str, basis: str, bounds: Mapping[str, float]) -> tuple[Rule, ...]:
    """按布局把分位数翻译成 market_data.Rule 规则元组。"""
    layout = LAYOUT_VALUE.get(key, LAYOUT_CHANGE if basis == "change_pct" else ())
    labels = _labels_for(key)
    rules: list[Rule] = []
    for op, quantile, tone in layout:
        bound = bounds.get(quantile)
        if bound is None:
            continue
        rules.append(Rule(op=op, bound=float(bound), tone=tone,
                          label=labels.get(tone, FALLBACK_LABELS.get(tone, tone))))
    return tuple(rules)


# ---------------------------------------------------------------------------
# 历史序列读取（只读已有缓存，不发网络请求）
# ---------------------------------------------------------------------------
@dataclass
class _Series:
    """学习用的归一化日线序列。"""

    key: str
    dates: list[str]
    values: list[float]
    source: str
    is_mock: bool


def _slice_recent(dates: Sequence[Any], values: Sequence[Any], window: int) -> list[float]:
    """取最近窗口的历史值；回测快照跨 1996-2010 与近期两段，只保留近期段。"""
    pairs: list[tuple[str, float]] = []
    for raw_date, raw_value in zip(dates, values):
        date = str(raw_date)
        number = _safe_number(raw_value)
        if number is None or number <= 0 or date <= "2010-12-31":
            continue
        pairs.append((date, number))
    pairs.sort(key=lambda item: item[0])
    return [value for _, value in pairs[-window:]]


def _collect_series(
    offline: bool,
    force: bool,
    series_map: Mapping[str, Any] | None,
) -> dict[str, _Series]:
    """汇总可用的历史日线：优先回测快照的 250 日长段，其次 180 天走势缓存。

    Args:
        offline: 仅用于接口一致性；本函数本身不联网。
        force: True 时忽略本模块的内存缓存重新读盘。
        series_map: 注入的序列（单测用），传入后完全跳过磁盘读取。

    Returns:
        key -> _Series；无可用历史的指标不会出现。
    """
    del offline, force  # 只读取本地缓存，这两个参数由 build 层统一处理
    if series_map is not None:
        result: dict[str, _Series] = {}
        for key, series in series_map.items():
            values = getattr(series, "values", None)
            if values is None:
                continue
            dates = list(getattr(series, "dates", []) or [])
            result[str(key)] = _Series(
                key=str(key),
                dates=dates,
                values=[v for v in (_safe_number(x) for x in values) if v is not None],
                source=str(getattr(series, "source", "注入序列")),
                is_mock=bool(getattr(series, "is_mock", False)),
            )
        return result

    from backtest import load_snapshot as load_backtest_snapshot
    from history import load_cache as load_history_cache

    result = {}
    try:
        bt = load_backtest_snapshot()
    except Exception:  # noqa: BLE001 - 缓存损坏时退回走势缓存
        bt = {}
    try:
        hist = load_history_cache()
    except Exception:  # noqa: BLE001
        hist = {}

    for key in CORE_KEYS:
        series = bt.get(key)
        if series is None:
            continue
        values = _slice_recent(series.dates, series.values, DEFAULT_WINDOW * 2)
        if len(values) >= MIN_SAMPLES:
            # is_snapshot 表示「来自磁盘快照」而非模拟数据；
            # 是否模拟以走势缓存为准，下面会用历史缓存覆盖标记。
            result[key] = _Series(key, list(series.dates), values,
                                  f"{series.source} · 近期段", False)
    for key, series in hist.items():
        values = [v for v in (_safe_number(x) for x in series.values) if v is not None]
        if len(values) < MIN_SAMPLES:
            continue
        result[key] = _Series(key, list(series.dates), values,
                              str(series.source), bool(series.is_mock))
    return result


# ---------------------------------------------------------------------------
# 状态持久化：EMA 平滑后的阈值跨重启保留
# ---------------------------------------------------------------------------
def _load_state() -> dict[str, Any]:
    """读取阈值状态；文件缺失或损坏时返回空字典。"""
    try:
        payload = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}
    if payload.get("version") != STATE_VERSION or not isinstance(payload.get("bounds"), dict):
        return {}
    return payload


def _save_state(bounds: Mapping[str, Mapping[str, float]],
                alerts: Mapping[str, float]) -> None:
    """原子写入学习结果；失败静默忽略，不影响看板。"""
    try:
        payload = {
            "version": STATE_VERSION,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "bounds": dict(bounds),
            "alerts": dict(alerts),
        }
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except (OSError, ValueError, TypeError):
        return


def _smooth(target: Mapping[str, float], previous: Any,
            learning_rate: float) -> dict[str, float]:
    """EMA 平滑：有效值 = (1-a) * 旧值 + a * 新分位数。"""
    result: dict[str, float] = {}
    for name, value in target.items():
        number = _safe_number(value)
        if number is None:
            continue
        old = _safe_number(previous.get(name)) if isinstance(previous, Mapping) else None
        result[name] = number if old is None else (1.0 - learning_rate) * old + learning_rate * number
    return result


# ---------------------------------------------------------------------------
# 对外构建函数
# ---------------------------------------------------------------------------
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {}
_CACHE_AT = 0.0


def build_thresholds_payload(
    offline: bool = False,
    force: bool = False,
    window: int = DEFAULT_WINDOW,
    learning_rate: float = DEFAULT_LEARNING_RATE,
    series_map: Mapping[str, Any] | None = None,
    enabled: bool = True,
    persist: bool | None = None,
) -> dict[str, Any]:
    """从历史日线学习全部指标的自适应阈值。

    Args:
        offline: 保留参数；本模块只读缓存，不会联网。
        force: True 时跳过本模块的内存缓存重新计算。
        window: 回看交易日数量。
        learning_rate: EMA 学习率，0~1。
        series_map: 注入历史序列（单测用），传入时不写状态文件。
        enabled: 是否启用学习结果；False 时仍返回学习明细但不应用到卡片。
        persist: 是否写入状态文件；None 表示「未注入序列时写入」。

    Returns:
        可直接 JSON 序列化的 payload，含 items（每个指标）与 alerts（异动阈值）。
    """
    global _CACHE, _CACHE_AT
    size = max(MIN_SAMPLES, min(1000, int(window)))
    rate = clamp(learning_rate, 0.0, 1.0)
    if series_map is None and not force and _CACHE and time.monotonic() - _CACHE_AT < CACHE_TTL_SECONDS:
        cached = dict(_CACHE)
        cached["enabled"] = bool(enabled)
        return cached

    computed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 注入序列（单测）默认不读取磁盘状态，保证结果可复现；
    # 显式 persist=True 时才把注入序列当作一次真实学习写入/读取状态。
    use_state = persist if persist is not None else (series_map is None)
    state = _load_state() if use_state else {}
    state_bounds = state.get("bounds") or {}
    state_alerts = state.get("alerts") or {}
    series = _collect_series(offline=offline, force=force, series_map=series_map)

    items: list[dict[str, Any]] = []
    bounds_for_state: dict[str, dict[str, float]] = {}
    alerts_for_state: dict[str, float] = {}
    applied = 0

    for ind in INDICATORS:
        item_series = series.get(ind.key)
        static_rules = [
            {"op": r.op, "bound": r.bound, "tone": r.tone, "label": r.label}
            for r in ind.rules
        ]
        base = {
            "key": ind.key, "name": ind.name, "basis": ind.basis,
            "static_rules": static_rules, "window": size,
            "learning_rate": rate, "samples": 0, "source": "",
            "is_mock": True, "applied": False, "bounds": {}, "targets": {},
            "rules": [], "reason": "无可用历史序列，沿用固定阈值",
            "computed_at": computed_at,
        }
        if item_series is None:
            items.append(base)
            continue

        raw = (_daily_changes(item_series.values) if ind.basis == "change_pct"
               else _tail(item_series.values, size))
        sample = _tail(raw, size)
        if len(sample) < MIN_SAMPLES:
            base["reason"] = f"历史样本仅 {len(sample)} 天（需要 ≥{MIN_SAMPLES}），沿用固定阈值"
            base["is_mock"] = item_series.is_mock
            items.append(base)
            continue

        targets: dict[str, float] = {}
        for q in QUANTILES:
            value = percentile(sample, float(q.strip("p")))
            if value is not None:
                targets[q] = round_step(value, STEP.get(ind.key, 0.01))
        if not targets:
            items.append(base)
            continue

        merged = _smooth(targets, state_bounds.get(ind.key), rate)
        # 取静态规则中最接近目标分位的锚点做夹取：高位用红/紫档，低位用绿档
        up_static = next((r.bound for r in ind.rules if r.tone in ("red", "purple")), 100.0)
        down_static = next((r.bound for r in ind.rules if r.tone == "green"), 0.0)
        anchor = (abs(up_static) + abs(down_static)) / 2.0 or 1.0
        bounds = _clamp_bounds(ind.key, merged, anchor, ind.basis)
        rules = _build_rules(ind.key, ind.basis, bounds)

        applied_now = bool(rules) and not item_series.is_mock and enabled
        item = dict(base)
        item.update({
            "samples": len(sample),
            "source": item_series.source,
            "is_mock": item_series.is_mock,
            "bounds": bounds,
            "targets": targets,
            "rules": [{"op": r.op, "bound": r.bound, "tone": r.tone, "label": r.label}
                      for r in rules],
            "applied": applied_now,
            "reason": ("历史序列为模拟数据，仅展示学习结果" if item_series.is_mock
                       else ("已应用" if applied_now else "自学习已关闭，沿用固定阈值")),
        })
        if applied_now:
            applied += 1
            bounds_for_state[ind.key] = bounds
        items.append(item)

    # 盘中异动阈值：VIX 跳涨用 VIX 日涨跌幅 p95；金银比突破用学习后的 p85
    vix_series = series.get("vix")
    default_alerts: dict[str, float] = {
        "vix_spike_pct": 10.0, "ratio_level": 85.0, "score_level": 75.0,
    }
    alerts: dict[str, Any] = {
        "vix_spike_pct": {"value": 10.0, "source": "固定", "samples": 0},
        "ratio_level": {"value": 85.0, "source": "固定", "samples": 0},
        "score_level": {"value": 75.0, "source": "固定", "samples": 0},
    }
    if vix_series is not None and not vix_series.is_mock:
        changes = _tail(_daily_changes(vix_series.values), size)
        if len(changes) >= MIN_SAMPLES:
            spike_target = percentile([c for c in changes if c > 0], 95.0)
            if spike_target is not None:
                spike = _smooth(
                    {"vix_spike_pct": spike_target},
                    state_alerts, rate,
                )["vix_spike_pct"]
                spike = round_step(clamp(spike, *VIX_SPIKE_CLAMP), 0.5)
                if enabled:
                    alerts["vix_spike_pct"] = {
                        "value": spike, "source": vix_series.source,
                        "samples": len(changes),
                    }
                    alerts_for_state["vix_spike_pct"] = spike

    ratio_item = next((item for item in items if item["key"] == "gold_silver_ratio"), None)
    if ratio_item and ratio_item.get("applied") and "p85" in ratio_item["bounds"]:
        level = ratio_item["bounds"]["p85"]
        alerts["ratio_level"] = {
            "value": level, "source": ratio_item["source"],
            "samples": ratio_item["samples"],
        }

    should_persist = persist if persist is not None else (series_map is None)
    if should_persist and bounds_for_state:
        _save_state(bounds_for_state, alerts_for_state)

    payload = {
        "available": True,
        "enabled": bool(enabled),
        "window": size,
        "learning_rate": rate,
        "min_samples": MIN_SAMPLES,
        "learned_count": applied,
        "total_count": len(items),
        "items": items,
        "alerts": alerts,
        "default_alerts": default_alerts,
        "computed_at": computed_at,
        "disclaimer": DISCLAIMER,
    }
    if series_map is None:
        with _CACHE_LOCK:
            _CACHE = dict(payload)
            _CACHE_AT = time.monotonic()
    return payload


def rules_from_payload(payload: Mapping[str, Any] | None) -> dict[str, tuple[Rule, ...]]:
    """把 payload 转换为 market_data.evaluate 可直接使用的规则字典。"""
    if not payload or not payload.get("enabled"):
        return {}
    result: dict[str, tuple[Rule, ...]] = {}
    for item in payload.get("items") or []:
        if not isinstance(item, Mapping) or not item.get("applied"):
            continue
        rules: list[Rule] = []
        for raw in item.get("rules") or []:
            try:
                rules.append(Rule(
                    op=str(raw["op"]), bound=float(raw["bound"]),
                    tone=str(raw["tone"]), label=str(raw["label"]),
                ))
            except (KeyError, TypeError, ValueError):
                continue
        if rules:
            result[str(item.get("key"))] = tuple(rules)
    return result


def threshold_meta(payload: Mapping[str, Any] | None) -> dict[str, str]:
    """生成卡片用的阈值来源说明。"""
    if not payload or not payload.get("enabled"):
        return {}
    result: dict[str, str] = {}
    for item in payload.get("items") or []:
        if not isinstance(item, Mapping) or not item.get("applied"):
            continue
        result[str(item.get("key"))] = (
            f"自学习 {item.get('samples', 0)} 日 · {item.get('source', '')}"
        )
    return result


def anomaly_thresholds(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """把 payload 中的学习结果转成 intraday.detect_anomalies 的阈值参数。"""
    result: dict[str, Any] = {
        "mode": "learned" if payload and payload.get("enabled") else "static",
    }
    for key in ALERT_KEYS:
        default = 10.0 if key == "vix_spike_pct" else (85.0 if key == "ratio_level" else 75.0)
        value = default
        if payload:
            entry = (payload.get("alerts") or {}).get(key)
            if isinstance(entry, Mapping):
                candidate = _safe_number(entry.get("value"))
                if candidate is not None and (payload.get("enabled") or key == "score_level"):
                    value = candidate
        result[key] = value
    return result


def adaptive_summary(payload: Mapping[str, Any] | None) -> list[str]:
    """生成 CLI 诊断用的多行文本。"""
    if not payload:
        return ["阈值自学习：暂不可用，沿用固定阈值"]
    lines = [
        f"阈值自学习：{'已启用' if payload.get('enabled') else '已关闭'} · "
        f"窗口 {payload.get('window')} 交易日 · EMA 学习率 {payload.get('learning_rate')} · "
        f"应用 {payload.get('learned_count')}/{payload.get('total_count')} 个指标",
        "-" * 88,
        f"{'指标':<20}{'样本':>6}{'来源':<24}{'学习到的关键阈值'}",
    ]
    for item in payload.get("items") or []:
        bounds = item.get("bounds") or {}
        parts = []
        for op, quantile in ((">", "p95"), (">", "p85"), ("<", "p05")):
            if quantile in bounds:
                parts.append(f"{op}{bounds[quantile]:g}")
        lines.append(
            f"{item.get('name', ''):<20}{item.get('samples', 0):>6}"
            f"{str(item.get('source', ''))[:22]:<24}"
            f"{' / '.join(parts) or '--'}  [{item.get('reason', '')}]"
        )
    lines.append("-" * 88)
    alerts = payload.get("alerts") or {}
    for key in ALERT_KEYS:
        entry = alerts.get(key) or {}
        lines.append(f"{key:<20}{entry.get('value', '--')}  ({entry.get('source', '--')})")
    lines.append(payload.get("disclaimer", ""))
    return lines


def reset_state() -> bool:
    """清空持久化阈值状态（诊断/调试用）。"""
    try:
        if STATE_PATH.exists():
            STATE_PATH.unlink()
        with _CACHE_LOCK:
            _CACHE.clear()
            _CACHE_AT = 0.0
        return True
    except OSError:
        return False
