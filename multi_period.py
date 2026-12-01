# -*- coding: utf-8 -*-
"""多周期评分体系 V5.0：年 / 月 / 日 三维共振模型。

设计目标
--------
V4.x 只有一个「综合风险评分」，把长周期背景与盘中噪音混在同一个数字里：
丙午年的结构性高压会被一个平静的下午稀释，短线跳水的恐慌也会被长期背景
拉平。V5.0 把评分拆成三个独立的时间尺度，再按固定权重合成：

    宏观年度分（40%）  流年干支火象 + 10 年期美债水位/历史分位 + 危机年份同构
    中观月度分（30%）  流月节气临界 + 金银比水位与分位 + VIX 30 日均线 + 流月五行
    微观日度分（30%）  实时金融压力 + VIX 日涨幅 + VIX 水位 + 纳指日变动 + 盘中异动

三个分数各自 0~100，合成 `0.4×年 + 0.3×月 + 0.3×日`。UI 在 C 位并排展示三个
小仪表盘，并据三维组合生成文字结论：

- 年 / 月 / 日 全部 > 70 -> 「多维共振危机！极大概率变盘！」（大红）
- 年分 ≥ 70 但日分 ≤ 45 -> 「宏观高压，短线震荡，切勿盲目抄底」（黄）

工程约束
--------
- 纯本地计算，不联网；历史分位与 30 日均线只读已有日线缓存（180 天走势 /
  250 日回测快照），缓存缺失时该项按中性 50 参与并标注 ``available=False``。
- 所有分项都带 ``available`` / ``detail``，前端可解释「为什么是这个分」。
- 任何异常都由 ``build_multi_period_payload`` 兜住，返回字段齐备的结构。
- 评分是启发式规则分，不是概率；玄学部分为传统历法时间标记，与金融市场
  没有因果关系，不构成投资建议。
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
PERIOD_WEIGHTS: dict[str, float] = {"year": 0.40, "month": 0.30, "day": 0.30}
PERIOD_LABELS: dict[str, str] = {"year": "年", "month": "月", "day": "日"}
PERIOD_TITLES: dict[str, str] = {
    "year": "宏观年度分", "month": "中观月度分", "day": "微观日度分",
}

RESONANCE_AT = 70.0          # 三维共振阈值（严格大于）
MACRO_PRESSURE_YEAR_AT = 70.0
MACRO_PRESSURE_DAY_AT = 45.0
SCORE_CRITICAL_AT = 75.0
SCORE_HIGH_AT = 55.0
SCORE_MEDIUM_AT = 35.0

RESONANCE_TEXT = "多维共振危机！极大概率变盘！"
MACRO_PRESSURE_TEXT = "宏观高压，短线震荡，切勿盲目抄底"

SERIES_TTL_SECONDS = 1800.0
MA_WINDOW = 30
PCT_WINDOW = 250
MIN_SERIES = 30

DISCLAIMER = (
    "三维共振评分是「长期背景 + 中期结构 + 当日盘面」的启发式规则分，"
    "不是危机发生概率；干支与节气属于传统历法时间标记，与金融市场没有因果关系，"
    "不构成投资建议。"
)


# ---------------------------------------------------------------------------
# 历史日线（只读缓存，不发网络请求）
# ---------------------------------------------------------------------------
@dataclass
class _Series:
    """评分用的归一化日线序列。"""

    key: str
    values: list[float] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)
    source: str = ""
    is_mock: bool = False


_SERIES_LOCK = threading.Lock()
_SERIES_CACHE: dict[str, _Series] = {}
_SERIES_AT = 0.0


def _safe_number(value: Any) -> float | None:
    """把任意值安全转成有限浮点数。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _clamp(value: Any, low: float = 0.0, high: float = 100.0) -> float:
    """裁剪到闭区间；坏值返回下界。"""
    number = _safe_number(value)
    if number is None:
        return low
    return max(low, min(high, number))


def _scale(value: Any, low: float, high: float) -> float | None:
    """线性映射到 0~100；缺值或区间非法返回 None。"""
    number = _safe_number(value)
    if number is None or high == low:
        return None
    return _clamp((number - low) / (high - low) * 100.0)


def _pct_rank(current: float | None, values: Sequence[float]) -> float | None:
    """当前值在样本中的百分位（0~100）；样本不足返回 None。"""
    if current is None or len(values) < MIN_SERIES:
        return None
    below = sum(1 for v in values if v <= current)
    return _clamp(below / len(values) * 100.0)


def _recent(values: Sequence[Any], dates: Sequence[Any] | None = None,
            window: int = PCT_WINDOW) -> list[float]:
    """取近期窗口；回测快照跨 1996-2010 与近期段时只保留 2011 年之后。"""
    pairs: list[tuple[str, float]] = []
    has_dates = dates is not None and len(dates) == len(values)
    for index, raw in enumerate(values):
        number = _safe_number(raw)
        if number is None or number <= 0:
            continue
        if has_dates:
            text = str(dates[index])  # type: ignore[index]
            if text <= "2010-12-31":
                continue
            pairs.append((text, number))
        else:
            pairs.append((str(index).zfill(6), number))
    pairs.sort(key=lambda item: item[0])
    return [value for _, value in pairs[-max(MIN_SERIES, int(window)):]]


def load_series_map(force: bool = False, series_map: Mapping[str, Any] | None = None
                    ) -> dict[str, _Series]:
    """读取评分所需的历史日线。

    优先使用调用方注入的序列（单测），否则按 30 分钟缓存读取 180 天走势缓存
    与 250 日回测快照。两条缓存都没有时返回空字典，调用方按中性分处理。

    Args:
        force: True 时忽略本模块缓存重新读盘。
        series_map: 注入序列，元素需有 ``values`` / ``dates`` 属性。

    Returns:
        key -> _Series。
    """
    global _SERIES_CACHE, _SERIES_AT
    if series_map is not None:
        result: dict[str, _Series] = {}
        for key, series in series_map.items():
            values = _recent(getattr(series, "values", []) or [],
                             getattr(series, "dates", []) or [])
            if len(values) >= MIN_SERIES:
                result[str(key)] = _Series(
                    key=str(key), values=values,
                    dates=list(getattr(series, "dates", []) or []),
                    source=str(getattr(series, "source", "注入序列")),
                    is_mock=bool(getattr(series, "is_mock", False)),
                )
        return result

    with _SERIES_LOCK:
        if (not force and _SERIES_CACHE
                and time.monotonic() - _SERIES_AT < SERIES_TTL_SECONDS):
            return dict(_SERIES_CACHE)

    result = {}
    try:
        from history import load_cache

        for key, series in load_cache().items():
            values = _recent(series.values, list(getattr(series, "dates", []) or []))
            if len(values) >= MIN_SERIES:
                result[str(key)] = _Series(
                    key=str(key), values=values,
                    dates=list(series.dates), source=str(series.source),
                    is_mock=bool(series.is_mock),
                )
    except Exception:  # noqa: BLE001 - 缓存损坏时退回回测快照
        pass

    if len(result) < 2:
        try:
            from backtest import load_snapshot

            for key, series in load_snapshot().items():
                if key in result:
                    continue
                values = _recent(series.values, list(getattr(series, "dates", []) or []))
                if len(values) >= MIN_SERIES:
                    result[str(key)] = _Series(
                        key=str(key), values=values,
                        dates=list(series.dates), source=f"{series.source} · 近期段",
                        is_mock=not series.is_snapshot,
                    )
        except Exception:  # noqa: BLE001
            pass

    with _SERIES_LOCK:
        _SERIES_CACHE = dict(result)
        _SERIES_AT = time.monotonic()
    return result


# ---------------------------------------------------------------------------
# 分项合成
# ---------------------------------------------------------------------------
def _part(key: str, label: str, score: Any, weight: float,
          detail: str = "", available: bool = True) -> dict[str, Any]:
    """构造一个分项。

    Args:
        key: 分项标识。
        label: 中文名。
        score: 0~100 分值；None 表示缺数据。
        weight: 固定权重。
        detail: 说明文字。
        available: 数据是否可用。

    Returns:
        分项字典；缺数据时按中性 50 计。
    """
    number = _safe_number(score)
    if number is None:
        available = False
        number = 50.0
    return {
        "key": key,
        "label": label,
        "score": round(_clamp(number), 1),
        "weight": float(weight),
        "available": bool(available),
        "detail": detail,
    }


def _blend(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """按固定权重合成 0~100 分，返回分数、覆盖度与逐项明细。"""
    total_weight = sum(p["weight"] for p in parts)
    if total_weight <= 0:
        return {"score": 0.0, "parts": [], "coverage": 0.0, "reliable": False}
    score = sum(p["score"] * p["weight"] for p in parts) / total_weight
    coverage = sum(p["weight"] for p in parts if p["available"]) / total_weight
    return {
        "score": round(_clamp(score), 1),
        "parts": list(parts),
        "coverage": round(coverage, 3),
        "reliable": coverage >= 0.5,
    }


def _level(score: float) -> str:
    """把 0~100 分映射到四级风险标签。"""
    if score >= SCORE_CRITICAL_AT:
        return "critical"
    if score >= SCORE_HIGH_AT:
        return "high"
    if score >= SCORE_MEDIUM_AT:
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# 年：流年干支 + 长期宏观 + 历史极端年份
# ---------------------------------------------------------------------------
def compute_year_score(
    cards: Sequence[Mapping[str, Any]] | None,
    wuxing: Mapping[str, Any] | None,
    anchors: Sequence[Mapping[str, Any]] | None,
    series: Mapping[str, _Series],
) -> dict[str, Any]:
    """计算宏观年度分（0~100）。

    四项：流年火象 28%、10Y 水位 32%、10Y 历史分位 18%、危机年份同构 22%。
    10 年期美债是最直接的长周期贴现率水位，因此权重最高；干支只作为民俗
    周期标记参与，且最高不超过 28 分权重。

    Args:
        cards: 实时行情卡片（取 tnx）。
        wuxing: ``crisis_radar.analyze_wuxing`` 的结果。
        anchors: ``crisis_radar.match_anchors`` 的结果。
        series: 历史日线。

    Returns:
        ``_blend`` 的结果，附带 ``tnx`` / ``fire`` 摘要。
    """
    lookup = {str(c.get("key")): c for c in (cards or []) if isinstance(c, Mapping)}
    tnx = _safe_number((lookup.get("tnx") or {}).get("raw_value"))
    fire_score = _safe_number((wuxing or {}).get("fire_score"))
    fire_level = str((wuxing or {}).get("fire_level") or "--")

    tnx_series = series.get("tnx")
    tnx_pct = (_pct_rank(tnx, tnx_series.values) if tnx_series and tnx is not None
               else None)

    top_affinity = max((_safe_number(a.get("affinity")) or 0.0 for a in (anchors or [])),
                       default=0.0)

    parts = [
        _part("fire", "流年火象", fire_score, 0.28,
              f"流年 {((wuxing or {}).get('year') or {}).get('ganzhi', '--')} · {fire_level}",
              available=fire_score is not None),
        _part("tnx_level", "10Y 美债水位", _scale(tnx, 2.0, 5.5), 0.32,
              "--" if tnx is None else f"{tnx:.2f}%（2.0→0 / 5.5→100）",
              available=tnx is not None),
        _part("tnx_pct", "10Y 历史分位", tnx_pct, 0.18,
              ("近 250 日分位 --" if tnx_pct is None
               else f"近 250 日分位 {tnx_pct:.0f}%"),
              available=tnx_pct is not None),
        _part("anchor", "危机年份同构", top_affinity * 100.0, 0.22,
              "最高锚点亲和度 "
              + (f"{top_affinity * 100:.0f}%" if anchors else "--"),
              available=bool(anchors)),
    ]
    blended = _blend(parts)
    blended.update({"tnx": tnx, "tnx_pct": round(tnx_pct, 1) if tnx_pct is not None else None,
                    "fire_level": fire_level, "top_affinity": round(top_affinity, 3)})
    return blended


# ---------------------------------------------------------------------------
# 月：流月节气 + 金银比 + VIX 30 日均线
# ---------------------------------------------------------------------------
def _month_element_score(ganzhi_payload: Mapping[str, Any] | None) -> tuple[float, str]:
    """按流月干支五行给出月度风险 0~100（民俗周期标记，仅作一档权重）。"""
    month = str((ganzhi_payload or {}).get("month_ganzhi") or "")
    if len(month) < 2:
        return 35.0, "流月干支不可用"
    stem, branch = month[0], month[1]
    branch_map = {"火": 85.0, "木": 60.0, "土": 45.0, "金": 35.0, "水": 25.0}
    stem_map = {"火": 100.0, "木": 70.0, "土": 52.0, "金": 40.0, "水": 30.0}
    from crisis_radar import DI_ZHI_WU_XING, TIAN_GAN_WU_XING

    branch_score = branch_map.get(DI_ZHI_WU_XING.get(branch, ""), 35.0)
    stem_score = stem_map.get(TIAN_GAN_WU_XING.get(stem, ""), 35.0)
    score = _clamp(branch_score * 0.65 + stem_score * 0.35)
    return score, f"流月 {month} · {TIAN_GAN_WU_XING.get(stem, '--')}{DI_ZHI_WU_XING.get(branch, '--')}"


def compute_month_score(
    cards: Sequence[Mapping[str, Any]] | None,
    ganzhi_payload: Mapping[str, Any] | None,
    term_risk: Mapping[str, Any] | None,
    series: Mapping[str, _Series],
) -> dict[str, Any]:
    """计算中观月度分（0~100）。

    五项：节气临界 22%、金银比水位 30%、金银比历史分位 12%、
    VIX 30 日均线 30%、流月五行 6%。金银比与 VIX 均线都是月度级别的
    结构性指标，因此合计占 72%；流月五行只保留 6% 的民俗标记权重。

    Args:
        cards: 实时行情卡片。
        ganzhi_payload: 干支时间轴 payload（取流月干支）。
        term_risk: ``crisis_radar.compute_term_risk`` 的结果。
        series: 历史日线。

    Returns:
        ``_blend`` 的结果，附带 ``vix_ma`` / ``ratio`` 摘要。
    """
    lookup = {str(c.get("key")): c for c in (cards or []) if isinstance(c, Mapping)}
    ratio = _safe_number((lookup.get("gold_silver_ratio") or {}).get("raw_value"))
    vix = _safe_number((lookup.get("vix") or {}).get("raw_value"))

    ratio_series = series.get("gold_silver_ratio")
    ratio_pct = (_pct_rank(ratio, ratio_series.values)
                 if ratio_series and ratio is not None else None)

    vix_series = series.get("vix")
    vix_ma: float | None = None
    vix_ma_source = "实时 VIX 代替（无 30 日均线）"
    if vix_series and len(vix_series.values) >= MA_WINDOW:
        recent = vix_series.values[-MA_WINDOW:]
        vix_ma = sum(recent) / len(recent)
        vix_ma_source = f"近 {len(recent)} 日均线"
    elif vix is not None:
        vix_ma = vix

    term_score = _safe_number((term_risk or {}).get("score"))
    month_element, month_detail = _month_element_score(ganzhi_payload)

    parts = [
        _part("term", "流月节气临界", term_score, 0.22,
              str((term_risk or {}).get("detail") or "节气日历不可用"),
              available=term_score is not None),
        _part("ratio_level", "金银比水位", _scale(ratio, 60.0, 110.0), 0.30,
              "--" if ratio is None else f"{ratio:.2f}（60→0 / 110→100）",
              available=ratio is not None),
        _part("ratio_pct", "金银比历史分位", ratio_pct, 0.12,
              ("近 250 日分位 --" if ratio_pct is None
               else f"近 250 日分位 {ratio_pct:.0f}%"),
              available=ratio_pct is not None),
        _part("vix_ma", "VIX 30 日均线", _scale(vix_ma, 15.0, 32.0), 0.30,
              ("--" if vix_ma is None
               else f"{vix_ma:.2f}（{vix_ma_source}；15→0 / 32→100）"),
              available=vix_ma is not None),
        _part("month_element", "流月五行", month_element, 0.06,
              month_detail, available=bool(ganzhi_payload)),
    ]
    blended = _blend(parts)
    blended.update({
        "vix_ma": round(vix_ma, 2) if vix_ma is not None else None,
        "vix_ma_source": vix_ma_source,
        "ratio": ratio,
        "ratio_pct": round(ratio_pct, 1) if ratio_pct is not None else None,
        "month_ganzhi": str((ganzhi_payload or {}).get("month_ganzhi") or ""),
    })
    return blended


# ---------------------------------------------------------------------------
# 日：当天盘面 + VIX 日涨幅
# ---------------------------------------------------------------------------
def compute_day_score(
    cards: Sequence[Mapping[str, Any]] | None,
    market: Mapping[str, Any] | None,
    anomalies: Mapping[str, Any] | Sequence[Any] | None = None,
) -> dict[str, Any]:
    """计算微观日度分（0~100）。

    五项：实时金融压力 40%、VIX 日涨幅 22%、VIX 水位 16%、纳指日变动 12%、
    盘中异动条数 10%。异动缺失时按 0 计（不虚增风险）。

    Args:
        cards: 实时行情卡片。
        market: ``crisis_radar.compute_market_stress`` 的结果。
        anomalies: ``intraday.detect_anomalies`` 的结果或异动条数。

    Returns:
        ``_blend`` 的结果，附带 ``vix_change`` / ``anomaly_count``。
    """
    lookup = {str(c.get("key")): c for c in (cards or []) if isinstance(c, Mapping)}
    vix = _safe_number((lookup.get("vix") or {}).get("raw_value"))
    vix_change = _safe_number((lookup.get("vix") or {}).get("raw_change_pct"))
    ndx_change = _safe_number((lookup.get("ndx") or {}).get("raw_change_pct"))

    if isinstance(anomalies, Mapping):
        reasons = anomalies.get("reasons") or []
        anomaly_count = len(reasons) if isinstance(reasons, Sequence) else 0
    elif isinstance(anomalies, Sequence) and not isinstance(anomalies, (str, bytes)):
        anomaly_count = len(anomalies)
    else:
        anomaly_count = 0
    anomaly_score = {0: 0.0, 1: 55.0, 2: 80.0}.get(anomaly_count, 100.0)

    spike_score = _scale(max(0.0, vix_change), 0.0, 8.0) if vix_change is not None else None
    ndx_score = _scale(-ndx_change, -3.0, 5.0) if ndx_change is not None else None

    parts = [
        _part("market", "实时金融压力", (market or {}).get("score"), 0.40,
              str((market or {}).get("note") or "--"),
              available=(market or {}).get("score") is not None),
        _part("vix_spike", "VIX 日涨幅", spike_score, 0.22,
              ("--" if vix_change is None
               else f"{vix_change:+.2f}%（0→0 / +8%→100）"),
              available=spike_score is not None),
        _part("vix_level", "VIX 绝对水位", _scale(vix, 12.0, 40.0), 0.16,
              "--" if vix is None else f"{vix:.2f}（12→0 / 40→100）",
              available=vix is not None),
        _part("ndx_move", "纳指日变动", ndx_score, 0.12,
              "--" if ndx_change is None else f"{ndx_change:+.2f}%（跌 5%→100 / 涨 3%→0）",
              available=ndx_score is not None),
        _part("anomaly", "盘中异动",
              anomaly_score if anomalies is not None else None, 0.10,
              f"{anomaly_count} 条异动" if anomalies is not None else "无异动数据"),
    ]
    blended = _blend(parts)
    blended.update({
        "vix": vix,
        "vix_change": round(vix_change, 2) if vix_change is not None else None,
        "anomaly_count": anomaly_count,
    })
    return blended


# ---------------------------------------------------------------------------
# 结论
# ---------------------------------------------------------------------------
def build_verdict(year: float, month: float, day: float, score: float) -> dict[str, str]:
    """按三维组合生成文字结论。

    Args:
        year: 年度分。
        month: 月度分。
        day: 日度分。
        score: 加权合成分。

    Returns:
        含 ``code`` / ``tone`` / ``text`` 的字典；``tone`` 为 crit / warn / info。
    """
    if year > RESONANCE_AT and month > RESONANCE_AT and day > RESONANCE_AT:
        return {"code": "resonance", "tone": "crit", "text": RESONANCE_TEXT}
    if year >= MACRO_PRESSURE_YEAR_AT and day <= MACRO_PRESSURE_DAY_AT:
        return {"code": "macro_pressure", "tone": "warn", "text": MACRO_PRESSURE_TEXT}
    if year >= MACRO_PRESSURE_YEAR_AT and month >= RESONANCE_AT:
        return {"code": "macro_month", "tone": "warn",
                "text": "宏观与中观同时高压，变盘窗口临近，控制仓位等待日线确认"}
    if score >= SCORE_CRITICAL_AT:
        return {"code": "critical", "tone": "crit",
                "text": "综合风险极高，全面戒备，避免追高与高杠杆"}
    if score >= SCORE_HIGH_AT:
        return {"code": "high", "tone": "warn",
                "text": "风险抬升，尚未共振，降低仓位并观察日线确认"}
    if score >= SCORE_MEDIUM_AT:
        return {"code": "medium", "tone": "info",
                "text": "风险中性，结构性压力存在，保持常态纪律"}
    return {"code": "low", "tone": "info", "text": "低风险 · 常态：暂未出现多维共振"}


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def _unavailable(reason: str) -> dict[str, Any]:
    """返回字段齐备的降级结果，结构与其他路径一致。"""
    zero = {"score": 0.0, "level": "unknown", "weight": 0.0,
            "parts": [], "coverage": 0.0, "reliable": False}
    return {
        "available": False,
        "reason": reason,
        "date": "",
        "score": 0.0,
        "level": "unknown",
        "weights": dict(PERIOD_WEIGHTS),
        "periods": {"year": dict(zero), "month": dict(zero), "day": dict(zero)},
        "resonance": False,
        "verdict": {"code": "unavailable", "tone": "info", "text": "三维评分暂不可用"},
        "headline": "三维共振评分暂不可用",
        "history": {"available": False, "keys": [], "is_mock": False},
        "is_demo": False,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "disclaimer": DISCLAIMER,
    }


def build_multi_period_payload(
    cards: Sequence[Mapping[str, Any]] | None = None,
    ganzhi_payload: Mapping[str, Any] | None = None,
    backtest: Mapping[str, Any] | None = None,
    radar: Mapping[str, Any] | None = None,
    anomalies: Mapping[str, Any] | Sequence[Any] | None = None,
    series_map: Mapping[str, Any] | None = None,
    force_resonance: bool = False,
    day: date | datetime | str | None = None,
) -> dict[str, Any]:
    """构建年 / 月 / 日三维评分与结论。

    Args:
        cards: 实时行情卡片（含 ``raw_value`` / ``raw_change_pct``）。
        ganzhi_payload: 干支时间轴；None 时按 ``day`` 现算。
        backtest: 回测 payload（当前仅用于历史来源说明）。
        radar: 已算好的危机雷达分项（market / term_risk / wuxing / anchors），
            避免重复计算；None 时按卡片与干支自行计算。
        anomalies: 盘中异动结果，用于日度分第五项。
        series_map: 注入历史序列（单测），传入时不读磁盘缓存。
        force_resonance: 试演用，强制三维全部 ≥72 并输出共振结论。
        day: 目标日期，仅在需要自行构建干支时生效。

    Returns:
        可直接 JSON 序列化的字典。
    """
    try:
        from crisis_radar import (
            analyze_wuxing,
            build_ganzhi_payload,
            compute_market_stress,
            compute_term_risk,
            match_anchors,
        )

        gz = dict(ganzhi_payload) if ganzhi_payload else build_ganzhi_payload(day)
        target = str(gz.get("date") or day or date.today())
        series = load_series_map(series_map=series_map)

        if radar:
            market = dict(radar.get("market") or {})
            term_risk = dict(radar.get("term_risk") or {})
            wuxing = dict(radar.get("wuxing") or {})
            anchors = list(radar.get("anchors") or [])
            if not market:
                market = compute_market_stress(cards)
            if not wuxing:
                wuxing = analyze_wuxing(gz.get("year_ganzhi", ""),
                                        gz.get("month_ganzhi", ""),
                                        gz.get("day_ganzhi", ""))
            if not anchors:
                anchors = match_anchors(wuxing)
            if not term_risk:
                term_risk = compute_term_risk(gz)
        else:
            market = compute_market_stress(cards)
            term_risk = compute_term_risk(gz)
            wuxing = analyze_wuxing(gz.get("year_ganzhi", ""),
                                    gz.get("month_ganzhi", ""),
                                    gz.get("day_ganzhi", ""))
            anchors = match_anchors(wuxing)

        year = compute_year_score(cards, wuxing, anchors, series)
        month = compute_month_score(cards, gz, term_risk, series)
        day_part = compute_day_score(cards, market, anomalies)

        score = _clamp(
            PERIOD_WEIGHTS["year"] * year["score"]
            + PERIOD_WEIGHTS["month"] * month["score"]
            + PERIOD_WEIGHTS["day"] * day_part["score"]
        )

        if force_resonance:
            for item in (year, month, day_part):
                item["score"] = max(float(item["score"]), 72.0)
            score = max(score, 72.0)

        periods = {
            "year": {"key": "year", "label": PERIOD_LABELS["year"],
                     "title": PERIOD_TITLES["year"], "weight": PERIOD_WEIGHTS["year"],
                     "score": year["score"], "level": _level(year["score"]),
                     "parts": year["parts"], "coverage": year["coverage"],
                     "reliable": year["reliable"], **{
                         k: v for k, v in year.items()
                         if k in ("tnx", "tnx_pct", "fire_level", "top_affinity")}},
            "month": {"key": "month", "label": PERIOD_LABELS["month"],
                      "title": PERIOD_TITLES["month"], "weight": PERIOD_WEIGHTS["month"],
                      "score": month["score"], "level": _level(month["score"]),
                      "parts": month["parts"], "coverage": month["coverage"],
                      "reliable": month["reliable"], **{
                          k: v for k, v in month.items()
                          if k in ("vix_ma", "vix_ma_source", "ratio", "ratio_pct",
                                   "month_ganzhi")}},
            "day": {"key": "day", "label": PERIOD_LABELS["day"],
                    "title": PERIOD_TITLES["day"], "weight": PERIOD_WEIGHTS["day"],
                    "score": day_part["score"], "level": _level(day_part["score"]),
                    "parts": day_part["parts"], "coverage": day_part["coverage"],
                    "reliable": day_part["reliable"], **{
                        k: v for k, v in day_part.items()
                        if k in ("vix", "vix_change", "anomaly_count")}},
        }

        verdict = build_verdict(periods["year"]["score"], periods["month"]["score"],
                                periods["day"]["score"], score)
        resonance = bool(
            periods["year"]["score"] > RESONANCE_AT
            and periods["month"]["score"] > RESONANCE_AT
            and periods["day"]["score"] > RESONANCE_AT
        )
        if force_resonance:
            resonance = True
            verdict = {"code": "resonance", "tone": "crit", "text": RESONANCE_TEXT}
        if resonance and verdict["code"] != "resonance":
            verdict = {"code": "resonance", "tone": "crit", "text": RESONANCE_TEXT}
        if not resonance and verdict["code"] == "resonance":
            verdict = build_verdict(periods["year"]["score"], periods["month"]["score"],
                                    periods["day"]["score"], score)

        level = _level(score)
        headline = (
            f"三维共振 {periods['year']['score']:.0f} / {periods['month']['score']:.0f}"
            f" / {periods['day']['score']:.0f} · 合成 {score:.0f}/100"
            + (" · " + verdict["text"] if verdict["code"] == "resonance" else "")
        )
        mock_keys = sorted(key for key, item in series.items() if item.is_mock)
        history = {
            "available": bool(series),
            "keys": sorted(series),
            "is_mock": bool(series) and len(mock_keys) == len(series),
            "mock_keys": mock_keys,
            "source": next(iter(series.values())).source if series else "",
            "backtest_available": bool((backtest or {}).get("available")),
        }
        return {
            "available": True,
            "reason": "",
            "date": target,
            "score": round(score, 1),
            "level": level,
            "weights": dict(PERIOD_WEIGHTS),
            "periods": periods,
            "resonance": resonance,
            "verdict": verdict,
            "headline": headline,
            "history": history,
            "is_demo": bool(force_resonance),
            "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "disclaimer": DISCLAIMER,
        }
    except Exception as exc:  # noqa: BLE001 - 最外层保险：绝不让看板崩
        return _unavailable(f"三维评分计算异常：{type(exc).__name__}: {exc}")


def multi_period_summary(payload: Mapping[str, Any] | None) -> list[str]:
    """生成命令行诊断用的多行文本。

    Args:
        payload: ``build_multi_period_payload`` 的结果。

    Returns:
        可直接逐行打印的字符串列表。
    """
    if not payload or not payload.get("available"):
        return [f"三维评分暂不可用：{(payload or {}).get('reason', '')}"]
    periods = payload.get("periods") or {}
    lines = [
        f"三维共振评分：年 {periods.get('year', {}).get('score', 0):.1f}"
        f" · 月 {periods.get('month', {}).get('score', 0):.1f}"
        f" · 日 {periods.get('day', {}).get('score', 0):.1f}"
        f"  → 合成 {payload.get('score', 0):.1f}/100 [{payload.get('level')}]",
        f"结论：{payload.get('verdict', {}).get('text', '--')}"
        + ("（试演）" if payload.get("is_demo") else ""),
        "-" * 88,
    ]
    for key in ("year", "month", "day"):
        item = periods.get(key) or {}
        lines.append(f"[{item.get('label', '')}] {item.get('title', '')}"
                     f" {item.get('score', 0):.1f} 分 · 权重 {item.get('weight', 0):.0%}"
                     f" · 数据覆盖 {item.get('coverage', 0):.0%}")
        for part in item.get("parts") or []:
            flag = "" if part.get("available") else "（缺数据，按中性 50 计）"
            lines.append(f"    {part.get('label', ''):<14}{part.get('score', 0):>6.1f}"
                         f" × {part.get('weight', 0):.0%}  {part.get('detail', '')}{flag}")
    lines.append("-" * 88)
    if payload.get("history", {}).get("available"):
        lines.append(
            f"历史样本：{', '.join(payload['history'].get('keys', []))}"
            + ("（模拟序列，仅作演示）" if payload["history"].get("is_mock") else "")
        )
    else:
        lines.append("历史样本：无（VIX 30 日均线与历史分位按中性 50 计）")
    lines.append(str(payload.get("disclaimer", "")))
    return lines
