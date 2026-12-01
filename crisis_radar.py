# -*- coding: utf-8 -*-
"""跨时空危机预警系统 V4.0：实时行情 × 干支玄学 × 历史危机锚点。

模块职责
--------
1. **玄学时间轴**：复用 ``ganzhi`` / ``macro_cycle``，不重复实现历法；本模块
   在其之上做「天干地支五行」分析（纯火 / 火旺 / 非火）。
2. **历史危机锚点**：内置静态字典（1637 郁金香、1929 大萧条、1987 黑色星期一、
   2000 互联网泡沫、2008 次贷危机），包含干支、月份与用户给定的特征标签，
   不发任何网络请求。
3. **跨时空同构**：把当前干支五行与锚点做亲和度匹配，叠加 ``backtest`` 的
   统计相似度；四个分项（实时金融压力 / 干支危险 / 节气临界 / 历史同构）
   加权成「综合风险评分 0-100」。
4. **多维共振**：仅当「实时指标极度恶化」+「处于高危节气交界（±3 天）」+
   「干支被判定为高危险周期」三条**同时**成立，才输出共振预警与弹窗指令。

工程约束
--------
- 全链路 try-except：任何一步异常都返回字段齐备、可 JSON 序列化的结构，
  行情、走势、回测、时间轴四条链路完全不受影响。
- 所有评分都是**启发式规则分**，不是概率；玄学部分为传统民俗时间标记，
  与金融市场没有因果关系，不构成投资建议。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Sequence

from ganzhi import _coerce_day, build_ganzhi_payload

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

TIAN_GAN_WU_XING: dict[str, str] = {
    "甲": "木", "乙": "木", "丙": "火", "丁": "火", "戊": "土",
    "己": "土", "庚": "金", "辛": "金", "壬": "水", "癸": "水",
}
DI_ZHI_WU_XING: dict[str, str] = {
    "子": "水", "丑": "土", "寅": "木", "卯": "木", "辰": "土", "巳": "火",
    "午": "火", "未": "土", "申": "金", "酉": "金", "戌": "土", "亥": "水",
}
WU_XING_TONE: dict[str, str] = {
    "木": "wood", "火": "fire", "土": "earth", "金": "metal", "水": "water",
}

# 综合分权重（四项之和为 1）
COMPOSITE_WEIGHTS: dict[str, float] = {
    "market": 0.40,       # 实时金融指标压力
    "ganzhi": 0.25,       # 干支玄学危险度
    "term": 0.15,         # 节气交界临界度
    "isomorphism": 0.20,  # 历史同构度
}
# 共振触发阈值
MARKET_EXTREME_AT = 70.0
GANZHI_DANGER_AT = 70.0
TERM_CRITICAL_DAYS = 3

RESONANCE_HEADLINE = "多维共振危机预警：当前极可能处于雷曼时刻前夕！"
FIRE_NOTE_TEMPLATE = (
    "当前五行火极旺，与{years}年玄学背景高度相似，极易重演虚火熔金的泡沫破裂。"
)
TERM_WARNING_TEMPLATE = (
    "当前处于{name}节气交接期，天地磁场易动荡，谨防市场剧烈变盘"
)

DISCLAIMER = (
    "跨时空危机预警为「传统干支历法 + 民俗标签 + 公开行情启发式规则」的组合演示，"
    "玄学部分与金融市场没有因果关系，评分不代表危机发生概率、不预示历史重演，"
    "不构成投资建议。"
)


# ---------------------------------------------------------------------------
# 历史危机锚点（内置静态字典，无需 API）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CrisisAnchor:
    """一次历史危机的干支与特征标签。

    Attributes:
        key: 英文标识。
        label: 中文名称。
        year: 公历年份。
        anchor_date: 标志性事件日（用于展示与回测窗口对照）。
        year_ganzhi: 该年流年干支（立春界）。
        month_ganzhi: 事件当月干支，空串表示未强调。
        theme: 用户给定的玄学定性标签。
        feature: 对应的市场特征描述。
        backtest_key: 关联 ``backtest.CRISIS_WINDOWS`` 的 key，空串表示无对应日线段。
        severity: 危机烈度 0~1，仅用于同构排序。
    """

    key: str
    label: str
    year: int
    anchor_date: str
    year_ganzhi: str
    month_ganzhi: str
    theme: str
    feature: str
    backtest_key: str
    severity: float


CRISIS_ANCHORS: tuple[CrisisAnchor, ...] = (
    CrisisAnchor(
        "tulip", "1637年郁金香泡沫", 1637, "1637-02-04",
        "丁丑", "", "虚火狂热，资金链断裂",
        "价格脱离基本面、杠杆与接盘资金断裂后急跌", "", 0.55,
    ),
    CrisisAnchor(
        "depression", "1929年大萧条", 1929, "1929-10-29",
        "己巳", "甲戌", "火旺熔金，虚火克真金",
        "美股崩盘后进入长期通缩与失业周期", "", 1.0,
    ),
    CrisisAnchor(
        "black_monday", "1987年黑色星期一", 1987, "1987-10-19",
        "丁卯", "", "木火交战，恐慌踩踏",
        "程序化交易与流动性缺口放大单日跌幅", "", 0.85,
    ),
    CrisisAnchor(
        "dotcom", "2000年互联网泡沫", 2000, "2000-03-10",
        "庚辰", "", "金水太旺，泡沫破裂",
        "纳指见顶后三年去泡沫，VIX 长期抬升", "dotcom", 0.80,
    ),
    CrisisAnchor(
        "gfc", "2008年次贷危机", 2008, "2008-09-15",
        "戊子", "", "金水泛滥，流动性枯竭",
        "雷曼破产前后 VIX 冲高、金银比飙升", "gfc", 1.0,
    ),
)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    """把数值裁剪到指定闭区间。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return low
    if n != n:  # NaN
        return low
    return max(low, min(high, n))


def _element(ganzhi: str, position: str) -> str:
    """取一个干支串的天干或地支五行。

    Args:
        ganzhi: 两位干支，如「丙午」。
        position: ``stem`` 取天干，``branch`` 取地支。

    Returns:
        五行中文名；输入异常返回空串。
    """
    text = str(ganzhi or "")
    if len(text) < 1:
        return ""
    ch = text[0] if position == "stem" else (text[1] if len(text) > 1 else "")
    table = TIAN_GAN_WU_XING if position == "stem" else DI_ZHI_WU_XING
    return table.get(ch, "")


def _scale(value: Any, low: float, high: float) -> float | None:
    """把原始值线性映射到 0~100；缺值返回 None。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n != n or high == low:
        return None
    return _clamp((n - low) / (high - low) * 100.0)


def _safe_float(value: Any) -> float | None:
    """安全转 float，失败返回 None。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return None if n != n else n


# ---------------------------------------------------------------------------
# 五行 / 火旺判定
# ---------------------------------------------------------------------------
def analyze_wuxing(
    year_ganzhi: str,
    month_ganzhi: str = "",
    day_ganzhi: str = "",
) -> dict[str, Any]:
    """分析流年 / 流月 / 流日的干支五行，判定「纯火 / 火旺 / 非火」。

    用户示例中的「丁未」天干为丁火、地支为未土，按严格地支五行并非纯火，
    但属于「火土同气」的高火象年份，这里与「丙午」一同归入 ``fire_dominant``，
    并用 ``pure_fire`` 单独区分最纯粹的丙午 / 丁巳。

    Args:
        year_ganzhi: 流年干支。
        month_ganzhi: 流月干支。
        day_ganzhi: 流日干支。

    Returns:
        含三级五行明细与火旺评分的字典。
    """
    year = str(year_ganzhi or "")
    y_stem = _element(year, "stem")
    y_branch = _element(year, "branch")
    pure_fire = y_stem == "火" and y_branch == "火"
    fire_stem = y_stem == "火"
    fire_branch = y_branch == "火"
    # 火干 + 未/戌（火之余气、火库）也视作火土同气的高火象
    fire_repository = fire_stem and year[1:2] in ("未", "戌")
    fire_dominant = pure_fire or fire_stem or fire_branch or fire_repository
    if pure_fire:
        fire_score, fire_level = 100.0, "纯火"
    elif fire_dominant:
        fire_score, fire_level = 78.0, "火旺"
    else:
        fire_score, fire_level = 25.0, "非火"

    def _one(text: str) -> dict[str, str]:
        """构造单条干支的五行明细。"""
        return {
            "ganzhi": str(text or ""),
            "stem": str(text or "")[:1],
            "branch": str(text or "")[1:2],
            "stem_element": _element(text, "stem"),
            "branch_element": _element(text, "branch"),
        }

    note = (
        f"流年 {year}：天干{_element(year, 'stem') or '--'}、地支"
        f"{_element(year, 'branch') or '--'}；判定为「{fire_level}」。"
    )
    if fire_repository:
        note += "丁未等火土同气年份按火象参与高危险周期判定。"
    return {
        "year": _one(year),
        "month": _one(month_ganzhi),
        "day": _one(day_ganzhi),
        "pure_fire": pure_fire,
        "fire_dominant": fire_dominant,
        "fire_level": fire_level,
        "fire_score": fire_score,
        "same_element": bool(y_stem and y_stem == y_branch),
        "note": note,
    }


def _fire_affinity(anchor: CrisisAnchor, wuxing: dict[str, Any]) -> float:
    """计算当前干支与某一历史锚点的「玄学亲和度」0~1。

    规则：锚点天干属火 +0.5、地支属火 +0.5、地支属木（木生火）+0.15、
    事件月地支属火 +0.15、定性含「熔金/交战」的极端火象 +0.25；
    当前流年干支与锚点完全相同额外 +0.6，流月完全相同再 +0.2。

    Args:
        anchor: 历史危机锚点。
        wuxing: ``analyze_wuxing`` 的结果。

    Returns:
        0~1 的亲和度。
    """
    score = 0.0
    if _element(anchor.year_ganzhi, "stem") == "火":
        score += 0.50
    if _element(anchor.year_ganzhi, "branch") == "火":
        score += 0.50
    if _element(anchor.year_ganzhi, "branch") == "木":
        score += 0.15  # 木生火
    if anchor.month_ganzhi and _element(anchor.month_ganzhi, "branch") == "火":
        score += 0.15
    if "熔金" in anchor.theme or "交战" in anchor.theme:
        score += 0.25
    current_year = (wuxing.get("year") or {}).get("ganzhi", "")
    current_month = (wuxing.get("month") or {}).get("ganzhi", "")
    if anchor.year_ganzhi == current_year:
        score += 0.60
    if anchor.month_ganzhi and anchor.month_ganzhi == current_month:
        score += 0.20
    return _clamp(score, 0.0, 1.0)


def match_anchors(wuxing: dict[str, Any]) -> list[dict[str, Any]]:
    """把当前干支与全部历史危机锚点做亲和度匹配并降序排列。

    Args:
        wuxing: ``analyze_wuxing`` 的结果。

    Returns:
        每个锚点带 ``affinity`` / ``year_exact`` / ``month_exact`` 的字典列表。
    """
    current_year = (wuxing.get("year") or {}).get("ganzhi", "")
    current_month = (wuxing.get("month") or {}).get("ganzhi", "")
    result: list[dict[str, Any]] = []
    for anchor in CRISIS_ANCHORS:
        affinity = _fire_affinity(anchor, wuxing)
        result.append({
            "key": anchor.key,
            "label": anchor.label,
            "year": anchor.year,
            "anchor_date": anchor.anchor_date,
            "year_ganzhi": anchor.year_ganzhi,
            "month_ganzhi": anchor.month_ganzhi,
            "theme": anchor.theme,
            "feature": anchor.feature,
            "backtest_key": anchor.backtest_key,
            "severity": anchor.severity,
            "affinity": round(affinity, 4),
            "affinity_pct": round(affinity * 100, 1),
            "year_exact": bool(anchor.year_ganzhi == current_year),
            "month_exact": bool(anchor.month_ganzhi and anchor.month_ganzhi == current_month),
        })
    result.sort(key=lambda item: (item["affinity"], item["severity"]), reverse=True)
    return result


# ---------------------------------------------------------------------------
# 四个风险分项
# ---------------------------------------------------------------------------
def compute_market_stress(cards: Sequence[dict[str, Any]] | None) -> dict[str, Any]:
    """由实时行情卡片计算「金融压力分」0~100。

    四项指标按权重合成：VIX 34%（12→0、40→100）、金银比 26%（60→0、110→100）、
    10Y 美债 20%（2%→0、5.5%→100）、纳指日涨跌 20%（跌 5%→100、涨 3%→0）。
    缺失维度自动降权；全部缺失时返回 0 并标注 ``data_live=0``。

    Args:
        cards: ``snapshot_to_dict`` 的 cards 列表（含 ``raw_value`` /
            ``raw_change_pct`` 数值字段）。

    Returns:
        含 ``score`` / ``parts`` / ``data_live`` 的字典。
    """
    lookup = {str(c.get("key")): c for c in (cards or []) if isinstance(c, dict)}

    def _raw(key: str, field: str) -> Any:
        """取某个指标的数值字段。"""
        return _safe_float((lookup.get(key) or {}).get(field))

    specs: tuple[tuple[str, str, float, float, float], ...] = (
        # key, 字段, 下限, 上限, 权重
        ("vix", "raw_value", 12.0, 40.0, 0.34),
        ("gold_silver_ratio", "raw_value", 60.0, 110.0, 0.26),
        ("tnx", "raw_value", 2.0, 5.5, 0.20),
    )
    parts: list[dict[str, Any]] = []
    for key, field, low, high, weight in specs:
        value = _raw(key, field)
        score = _scale(value, low, high)
        if score is not None:
            parts.append({"key": key, "value": value, "score": round(score, 1), "weight": weight})

    # 纳指：下跌才是压力，故把涨跌幅取负后映射（-5%→100、+3%→0）
    ndx_change = _raw("ndx", "raw_change_pct")
    if ndx_change is not None:
        ndx_score = _scale(-ndx_change, -3.0, 5.0)
        if ndx_score is not None:
            parts.append({
                "key": "ndx", "value": ndx_change,
                "score": round(ndx_score, 1), "weight": 0.20,
            })

    total_weight = sum(p["weight"] for p in parts)
    score = (
        _clamp(sum(p["score"] * p["weight"] for p in parts) / total_weight)
        if total_weight > 0 else 0.0
    )
    data_live = sum(1 for c in (cards or []) if isinstance(c, dict) and not c.get("is_mock"))
    return {
        "score": round(score, 1),
        "parts": parts,
        "data_live": data_live,
        "data_total": len(cards or []),
        "extreme": score >= MARKET_EXTREME_AT,
        "note": (
            f"{len(parts)}/4 维实时指标参与；真实行情 {data_live}/{len(cards or [])}。"
            + ("" if data_live else "全部为模拟数据，仅作演示。")
        ),
    }


def compute_ganzhi_risk(
    wuxing: dict[str, Any], matches: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """计算「干支危险分」0~100。

    两条路径取高者：火象路径 = 0.6×火旺分 + 30×最高锚点亲和度；
    同支路径 = 流年干支与任一危机锚点完全相同则为 85。流月与锚点事件月
    完全相同再加 5 分（1929 年的甲戌月）。

    Args:
        wuxing: ``analyze_wuxing`` 的结果。
        matches: ``match_anchors`` 的结果。

    Returns:
        含 ``score`` / ``exact`` / ``top`` 的字典。
    """
    top = max((m.get("affinity", 0.0) for m in matches), default=0.0)
    exact = [m for m in matches if m.get("year_exact")]
    month_exact = [m for m in matches if m.get("month_exact")]
    fire_path = 0.6 * float(wuxing.get("fire_score") or 0) + 30.0 * float(top)
    score = max(fire_path, 85.0 if exact else 0.0)
    if month_exact:
        score += 5.0
    score = _clamp(score)
    return {
        "score": round(score, 1),
        "fire_path": round(fire_path, 1),
        "exact": bool(exact),
        "exact_labels": [m["label"] for m in exact],
        "month_exact": bool(month_exact),
        "month_exact_labels": [m["label"] for m in month_exact],
        "top_affinity": round(float(top), 4),
        "danger": score >= GANZHI_DANGER_AT,
        "note": wuxing.get("note", ""),
    }


def compute_term_risk(ganzhi_payload: dict[str, Any] | None) -> dict[str, Any]:
    """计算「节气临界分」0~100，并给出 ±3 天交节警告文案。

    距离上一个 / 下一个节气取绝对值较小者：当天 100、1 天 88、2 天 74、
    3 天 60，之后每远一天递减 6 分（最低 8）。

    Args:
        ganzhi_payload: ``ganzhi.build_ganzhi_payload`` 的结果。

    Returns:
        含 ``score`` / ``nearest_days`` / ``critical`` / ``warning_text`` 的字典。
    """
    payload = ganzhi_payload or {}
    term = payload.get("term") or {}
    alert = payload.get("term_alert") or {}
    nxt = term.get("next") or {}
    prev = term.get("prev") or {}
    distances = [d for d in (nxt.get("days_ahead"), prev.get("days_ago"))
                 if isinstance(d, int)]
    nearest = min(distances) if distances else None

    if nearest is None:
        score = 20.0
    elif nearest == 0:
        score = 100.0
    elif nearest == 1:
        score = 88.0
    elif nearest == 2:
        score = 74.0
    elif nearest == 3:
        score = 60.0
    else:
        score = _clamp(45.0 - (nearest - 4) * 6.0, 8.0, 100.0)

    critical = nearest is not None and nearest <= TERM_CRITICAL_DAYS
    name = (
        (alert.get("name") or term.get("today"))
        or (nxt.get("name") if nearest == nxt.get("days_ahead") else "")
        or prev.get("name") or ""
    )
    warning_text = TERM_WARNING_TEMPLATE.format(name=name) if critical and name else ""
    if critical and nearest == 0:
        detail = f"今日交「{name}」"
    elif critical:
        detail = f"距「{name}」{nearest} 天（前或后）"
    elif nearest is not None:
        detail = f"距最近节气「{name}」{nearest} 天"
    else:
        detail = "节气日历暂不可用"
    return {
        "score": round(score, 1),
        "nearest_days": nearest,
        "critical": critical,
        "name": name,
        "detail": detail,
        "warning_text": warning_text,
        "threshold_days": TERM_CRITICAL_DAYS,
    }


def compute_isomorphism(
    backtest: dict[str, Any] | None, matches: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """计算「历史同构分」0~100 = 60% 统计相似 + 40% 干支亲和。

    统计相似优先取两次危机窗口中的最高分；无危机窗口匹配时退化为回测总分
    乘以 0.6 的折减（避免把「像某个平静日」当成危机信号）。

    Args:
        backtest: ``backtest.build_backtest_payload`` 的结果。
        matches: ``match_anchors`` 的结果。

    Returns:
        含 ``score`` / ``stat_score`` / ``ganzhi_score`` 的字典。
    """
    bt = backtest or {}
    crisis_scores = [
        _safe_float(item.get("score"))
        for item in (bt.get("crisis_best") or [])
        if isinstance(item, dict)
    ]
    crisis_scores = [s for s in crisis_scores if s is not None]
    stat = max(crisis_scores) if crisis_scores else 0.0
    if not crisis_scores and bt.get("available"):
        total = _safe_float(bt.get("score")) or 0.0
        stat = total * (1.0 if bt.get("crisis_key") else 0.6)

    top = max((m.get("affinity", 0.0) for m in matches), default=0.0)
    ganzhi_part = top * 100.0
    score = _clamp(0.6 * stat + 0.4 * ganzhi_part)
    return {
        "score": round(score, 1),
        "stat_score": round(stat, 1),
        "ganzhi_score": round(ganzhi_part, 1),
        "match_date_cn": (bt.get("match_date_cn") or ""),
        "crisis": (bt.get("crisis") or ""),
        "available": bool(bt.get("available")),
    }


# ---------------------------------------------------------------------------
# 定性文案
# ---------------------------------------------------------------------------
def _fire_note(matches: Sequence[dict[str, Any]]) -> str:
    """生成火旺定性文案，年份按时间升序拼接（1929/1987）。"""
    fire_matches = [m for m in matches if m.get("affinity", 0) >= 0.5]
    years = sorted({int(m["year"]) for m in fire_matches[:2] if str(m.get("year", "")).isdigit()})
    if not years:
        return ""
    return FIRE_NOTE_TEMPLATE.format(years="/".join(str(y) for y in years))


def _resonance_checks(
    market: dict[str, Any], term: dict[str, Any], ganzhi: dict[str, Any],
) -> list[dict[str, Any]]:
    """生成三条共振前置条件的勾选清单。"""
    return [
        {
            "key": "market",
            "label": "实时指标极度恶化",
            "ok": bool(market.get("extreme")),
            "detail": f"金融压力 {market.get('score', 0)} / 阈值 {MARKET_EXTREME_AT:.0f}",
        },
        {
            "key": "term",
            "label": "处于高危节气交界",
            "ok": bool(term.get("critical")),
            "detail": term.get("detail", "--") + f" / ±{TERM_CRITICAL_DAYS} 天",
        },
        {
            "key": "ganzhi",
            "label": "干支判定为高危险周期",
            "ok": bool(ganzhi.get("danger")),
            "detail": f"干支危险 {ganzhi.get('score', 0)} / 阈值 {GANZHI_DANGER_AT:.0f}",
        },
    ]


# ---------------------------------------------------------------------------
# 兜底
# ---------------------------------------------------------------------------
def _unavailable(reason: str) -> dict[str, Any]:
    """返回结构完整的「预警暂不可用」，字段与正常路径一致。"""
    return {
        "available": False,
        "reason": reason,
        "date": "",
        "date_cn": "",
        "wuxing": {"year": {}, "month": {}, "day": {}, "pure_fire": False,
                   "fire_dominant": False, "fire_level": "--", "fire_score": 0.0,
                   "note": ""},
        "anchors": [],
        "market": {"score": 0.0, "parts": [], "data_live": 0, "data_total": 0,
                   "extreme": False, "note": reason},
        "ganzhi_risk": {"score": 0.0, "exact": False, "exact_labels": [],
                        "month_exact": False, "month_exact_labels": [],
                        "top_affinity": 0.0, "danger": False, "note": ""},
        "term_risk": {"score": 0.0, "nearest_days": None, "critical": False,
                      "name": "", "detail": "--", "warning_text": "",
                      "threshold_days": TERM_CRITICAL_DAYS},
        "isomorphism": {"score": 0.0, "stat_score": 0.0, "ganzhi_score": 0.0,
                        "match_date_cn": "", "crisis": "", "available": False},
        "risk_score": 0.0,
        "risk_level": "unknown",
        "legacy_score": 0.0,
        "components": {},
        "checks": [],
        "resonance": False,
        "resonance_headline": "",
        "periods": {},
        "verdict": {"code": "unavailable", "tone": "info", "text": "三维评分暂不可用"},
        "fire_note": "",
        "term_warning": "",
        "headline": "跨时空危机预警暂不可用",
        "is_demo": False,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def build_radar_payload(
    cards: Sequence[dict[str, Any]] | None = None,
    backtest: dict[str, Any] | None = None,
    ganzhi_payload: dict[str, Any] | None = None,
    day: date | datetime | str | None = None,
    force_resonance: bool = False,
    anomalies: Any = None,
    series_map: Any = None,
) -> dict[str, Any]:
    """构建跨时空危机预警的完整 payload。

    V5.0 起，``risk_score`` 由「年 40% + 月 30% + 日 30%」的三维评分合成；
    V4.0 的四维加权分保留在 ``legacy_score`` / ``components`` 中，供高级面板
    对照，不再作为主评分。

    Args:
        cards: 实时行情卡片（``snapshot_to_dict`` 的 cards）。
        backtest: 历史回测相似度 payload。
        ganzhi_payload: 干支时间轴 payload；None 时按 ``day`` 现算。
        day: 目标日期，仅当 ``ganzhi_payload`` 为 None 时生效。
        force_resonance: True 时强制三维全部 ≥72 并输出共振结论，用于界面试演
            （结果会标注 ``is_demo=True``，绝不冒充真实预警）。
        anomalies: 盘中异动结果，用于日度分第五项；None 时不虚增风险。
        series_map: 注入历史日线（单测用），None 时只读本地缓存。

    Returns:
        可直接 JSON 序列化、字段齐备的字典。
    """
    try:
        gz = ganzhi_payload or build_ganzhi_payload(day)
        target = _coerce_day(day) if day else _coerce_day(gz.get("date") or None)
        year_gz = gz.get("year_ganzhi", "")
        month_gz = gz.get("month_ganzhi", "")
        day_gz = gz.get("day_ganzhi", "")

        wuxing = analyze_wuxing(year_gz, month_gz, day_gz)
        matches = match_anchors(wuxing)
        market = compute_market_stress(cards)
        ganzhi_risk = compute_ganzhi_risk(wuxing, matches)
        term_risk = compute_term_risk(gz)
        iso = compute_isomorphism(backtest, matches)

        score = _clamp(
            COMPOSITE_WEIGHTS["market"] * market["score"]
            + COMPOSITE_WEIGHTS["ganzhi"] * ganzhi_risk["score"]
            + COMPOSITE_WEIGHTS["term"] * term_risk["score"]
            + COMPOSITE_WEIGHTS["isomorphism"] * iso["score"]
        )
        if score >= 75:
            level = "critical"
        elif score >= 55:
            level = "high"
        elif score >= 35:
            level = "medium"
        else:
            level = "low"

        checks = _resonance_checks(market, term_risk, ganzhi_risk)
        legacy_resonance = all(item["ok"] for item in checks)
        if force_resonance:
            for item in checks:
                item["ok"] = True
                item["demo_forced"] = True

        # V5.0 三维评分：年 / 月 / 日 重新合成主评分；失败时自动退回 V4.0 口径
        try:
            from multi_period import build_multi_period_payload

            periods = build_multi_period_payload(
                cards=cards, ganzhi_payload=gz, backtest=backtest,
                radar={"market": market, "term_risk": term_risk,
                       "wuxing": wuxing, "anchors": matches},
                anomalies=anomalies, series_map=series_map,
                force_resonance=force_resonance,
            )
        except Exception as exc:  # noqa: BLE001 - 三维失败不影响原有雷达
            periods = {
                "available": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "score": round(score, 1), "level": level,
                "periods": {}, "resonance": False,
                "verdict": {"code": "fallback", "tone": "info",
                            "text": "三维评分暂不可用，沿用 V4.0 综合分"},
            }

        primary = periods.get("score") if periods.get("available") else None
        risk_score = round(float(primary), 1) if primary is not None else round(score, 1)
        risk_level = (periods.get("level") if periods.get("available") else level) or level
        resonance = bool(legacy_resonance or periods.get("resonance"))
        if force_resonance:
            resonance = True
        fire_note = _fire_note(matches) if wuxing.get("fire_dominant") else ""
        term_warning = term_risk["warning_text"]
        verdict = periods.get("verdict") or {
            "code": "legacy", "tone": "info", "text": "沿用 V4.0 综合评分口径",
        }
        if legacy_resonance:
            resonance_headline = RESONANCE_HEADLINE
        elif resonance:
            resonance_headline = str(verdict.get("text") or RESONANCE_HEADLINE)
        else:
            resonance_headline = ""
        parts_text = ""
        if periods.get("available"):
            ps = periods.get("periods") or {}
            parts_text = (
                f" · 年{ps.get('year', {}).get('score', 0):.0f}"
                f"/月{ps.get('month', {}).get('score', 0):.0f}"
                f"/日{ps.get('day', {}).get('score', 0):.0f}"
            )
        headline = (
            f"跨时空危机预警：综合风险 {risk_score:.0f}/100（{risk_level}）"
            + parts_text
            + (" · 多维共振" if resonance else "")
        )

        return {
            "available": True,
            "reason": "",
            "date": target.isoformat(),
            "date_cn": target.strftime("%Y年%m月%d日"),
            "wuxing": wuxing,
            "anchors": matches,
            "market": market,
            "ganzhi_risk": ganzhi_risk,
            "term_risk": term_risk,
            "isomorphism": iso,
            "risk_score": risk_score,
            "risk_level": risk_level,
            "legacy_score": round(score, 1),
            "periods": periods,
            "verdict": verdict,
            "components": {
                "market": {"score": market["score"], "weight": COMPOSITE_WEIGHTS["market"],
                           "label": "实时金融压力"},
                "ganzhi": {"score": ganzhi_risk["score"], "weight": COMPOSITE_WEIGHTS["ganzhi"],
                           "label": "干支玄学危险"},
                "term": {"score": term_risk["score"], "weight": COMPOSITE_WEIGHTS["term"],
                         "label": "节气交界临界"},
                "isomorphism": {"score": iso["score"],
                                "weight": COMPOSITE_WEIGHTS["isomorphism"],
                                "label": "历史同构度"},
            },
            "checks": checks,
            "resonance": bool(resonance),
            "resonance_headline": resonance_headline,
            "fire_note": fire_note,
            "term_warning": term_warning,
            "headline": headline,
            "is_demo": bool(force_resonance),
            "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "disclaimer": DISCLAIMER,
        }
    except Exception as exc:  # noqa: BLE001 - 最外层保险：绝不让看板崩
        return _unavailable(f"危机预警计算异常：{type(exc).__name__}: {exc}")


def radar_summary(
    cards: Sequence[dict[str, Any]] | None = None,
    backtest: dict[str, Any] | None = None,
    day: date | datetime | str | None = None,
    force_resonance: bool = False,
) -> list[str]:
    """生成命令行诊断用的多行文本。

    Args:
        cards: 实时行情卡片。
        backtest: 回测 payload。
        day: 目标日期。
        force_resonance: 试演共振。

    Returns:
        可直接逐行打印的字符串列表。
    """
    p = build_radar_payload(cards=cards, backtest=backtest, day=day,
                            force_resonance=force_resonance)
    if not p.get("available"):
        return [f"跨时空危机预警暂不可用：{p.get('reason', '')}"]
    w = p["wuxing"]
    lines = [
        f"日期：{p['date_cn']}",
        f"综合风险评分：{p['risk_score']:.1f}/100  [{p['risk_level']}]"
        + ("（试演共振）" if p.get("is_demo") else ""),
    ]
    periods = p.get("periods") or {}
    if periods.get("available"):
        ps = periods.get("periods") or {}
        lines += [
            f"  三维共振：年 {ps.get('year', {}).get('score', 0):.1f}"
            f" · 月 {ps.get('month', {}).get('score', 0):.1f}"
            f" · 日 {ps.get('day', {}).get('score', 0):.1f}"
            f"（权重 40% / 30% / 30%）",
            f"  结论：{periods.get('verdict', {}).get('text', '--')}",
        ]
    lines += [
        f"  V4.0 四维分（参考）：{p.get('legacy_score', p['risk_score']):.1f}/100 · "
        + " · ".join(
            f"{item['label']} {item['score']:.1f}×{item['weight']:.0%}"
            for item in p["components"].values()
        ),
        f"  五行：{w['year'].get('ganzhi', '--')}年 → "
        f"{w['fire_level']}（火旺分 {w['fire_score']:.0f}）",
    ]
    if p["fire_note"]:
        lines += ["", f"  [定性] {p['fire_note']}"]
    if p["term_warning"]:
        lines += ["", f"  [交节警告] {p['term_warning']}"]
    lines += ["", "  历史危机锚点同构（按亲和度降序）："]
    for anchor in p["anchors"]:
        mark = " ★" if anchor["affinity"] >= 0.5 else ""
        lines.append(
            f"    {anchor['label']:<18} {anchor['year_ganzhi']}年"
            f"{anchor['month_ganzhi'] or '  '}月  亲和 {anchor['affinity_pct']:>5.1f}%"
            f"  {anchor['theme']}{mark}"
        )
    lines += ["", "  多维共振前置条件："]
    for item in p["checks"]:
        lines.append(f"    [{'✓' if item['ok'] else '✗'}] {item['label']} — {item['detail']}")
    if p["resonance"]:
        lines += ["", f"  ★ {p['resonance_headline']}"]
    lines += ["", f"  {p['disclaimer']}"]
    return lines
