# -*- coding: utf-8 -*-
"""宏观玄学周期（天道背景）：三元九运 + 干支流年定性。

设计要点
--------
1. **三元九运**：以 1864 年（甲子）为九运循环起点，每运 20 年、九运 180 年
   一轮回（上元 / 中元 / 下元各三运）。 ``resolve_yun(year)`` 按公历年份取模，
   既精确命中用户指定的 2004-2023「八白艮土运」、2024-2043「九紫离火运」，
   也能对任意年份给出自洽结果，不做硬编码 if-else。
2. **干支复用**：流年 / 流月 / 流日全部委托 ``ganzhi.build_ganzhi_payload``，
   不重复实现历法；本模块只叠加「运」与「定性文案」两层语义。
3. **天道定性**：
   - 九紫离火运 -> 旁注「离火当令：AI、算力、能源大兴，传统土运（房产）退潮」，
     界面用红 / 紫渐变底色高亮（``tone='fire'``）。
   - 丙午流年（如 2026）-> 追加「火旺至极，虚实交替，泡沫高危」。
     这是叠加在九运背景之上的短周期提示，二者独立可共存。
4. **防报错**：日期统一走 ``ganzhi._coerce_day``；历法异常由 ganzhi 内部兜住；
   本模块再包一层保险，任何失败都返回字段齐备、可 JSON 序列化的结构，
   绝不把异常抛给 Web / tkinter / CLI，行情、走势、回测链路完全不受影响。

本模块只做传统历法与民俗周期的时间标记，与金融市场无因果关系，不构成投资建议。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from ganzhi import _coerce_day, build_ganzhi_payload

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

YUN_BASE_YEAR = 1864       # 清同治三年甲子，三元九运一轮的起点
YUN_SPAN = 20              # 每运 20 年
YUN_CYCLE = 180            # 九运一轮 180 年（三元 × 三运）

# 用户指定的定性文案，保持原文，不在别处改写
LI_HUO_NOTE = "离火当令：AI、算力、能源大兴，传统土运（房产）退潮"
BING_WU_NOTE = "火旺至极，虚实交替，泡沫高危"
FIRE_YEAR_GANZHI = "丙午"
FIRE_YUN_NAME = "九紫离火运"
EARTH_YUN_NAME = "八白艮土运"

DISCLAIMER = (
    "三元九运与干支均为传统历法 / 民俗周期的时间标记，与金融市场行情没有因果关系，"
    "文中产业取向仅为民俗说法，不构成投资建议，也不预示任何风险事件。"
)


@dataclass(frozen=True)
class YunInfo:
    """一运的静态定义（20 年）。

    Attributes:
        number: 运序 1~9。
        name: 全称，如「九紫离火运」。
        yuan: 所属元（上元 / 中元 / 下元）。
        gua: 后天八卦卦象。
        element: 五行。
        tone: 界面语义色（fire / earth / water / wood / metal）。
        note: 该运的民俗定性说明。
    """

    number: int
    name: str
    yuan: str
    gua: str
    element: str
    tone: str
    note: str


# 九运静态表：序号即「第几运」，起止年份由 resolve_yun 按循环推算，
# 因此 2004-2023 / 2024-2043 与更早、更晚的循环都用同一套规则。
NINE_YUN: tuple[YunInfo, ...] = (
    YunInfo(1, "一白坎水运", "上元", "坎", "水", "water",
            "坎水当令：流动、信息与风险叙事升温，外部联结增强。"),
    YunInfo(2, "二黑坤土运", "上元", "坤", "土", "earth",
            "坤土当令：承载与积累为主，重稳定、重根基。"),
    YunInfo(3, "三碧震木运", "上元", "震", "木", "wood",
            "震木当令：变动与突破并存，动量与冲突同在。"),
    YunInfo(4, "四绿巽木运", "中元", "巽", "木", "wood",
            "巽木当令：渗透与渐进，文化与传播渐受重视。"),
    YunInfo(5, "五黄中宫运", "中元", "中", "土", "earth",
            "五黄中宫：以中枢为轴，旧序收束、新序酝酿。"),
    YunInfo(6, "六白乾金运", "中元", "乾", "金", "metal",
            "乾金当令：规则与秩序优先，头部与权威受重视。"),
    YunInfo(7, "七赤兑金运", "下元", "兑", "金", "metal",
            "兑金当令：流通与交易活跃，修辞与表现力抬头。"),
    YunInfo(8, "八白艮土运", "下元", "艮", "土", "earth",
            "艮土当令：地产、基建与实体资产为主轴，厚重而守成。"),
    YunInfo(9, FIRE_YUN_NAME, "下元", "离", "火", "fire", LI_HUO_NOTE),
)


# ---------------------------------------------------------------------------
# 三元九运判断
# ---------------------------------------------------------------------------

def resolve_yun(year: int) -> dict[str, Any]:
    """按公历年份判断所属的三元九运。

    以 1864 年为循环起点，``(year - 1864) % 180 // 20`` 得到 0~8 的运序索引，
    因此 2004-2023 命中八白艮土运（第 8 运）、2024-2043 命中九紫离火运（第 9 运），
    更早与更晚的循环同样自洽，不依赖年份白名单。

    Args:
        year: 公历年份，如 2026。

    Returns:
        含运序、名称、元、五行、起止年份、运内进度与定性文案的字典。
    """
    y = int(year)
    offset = (y - YUN_BASE_YEAR) // YUN_CYCLE
    index = ((y - YUN_BASE_YEAR) % YUN_CYCLE) // YUN_SPAN
    info = NINE_YUN[index]
    start = YUN_BASE_YEAR + offset * YUN_CYCLE + index * YUN_SPAN
    end = start + YUN_SPAN - 1
    year_in_yun = y - start + 1
    return {
        "number": info.number,
        "name": info.name,
        "short_name": info.name[:-1] if info.name.endswith("运") else info.name,
        "yuan": info.yuan,
        "gua": info.gua,
        "element": info.element,
        "tone": info.tone,
        "note": info.note,
        "start": start,
        "end": end,
        "range_text": f"{start}—{end}",
        "year_in_yun": year_in_yun,
        "years_in_yun": YUN_SPAN,
        "progress": round(year_in_yun / YUN_SPAN, 4),
        "cycle": offset + 1,
        "is_fire": info.name == FIRE_YUN_NAME,
        "is_earth": info.name == EARTH_YUN_NAME,
    }


# ---------------------------------------------------------------------------
# 兜底
# ---------------------------------------------------------------------------

def _unavailable(day: date, reason: str) -> dict[str, Any]:
    """返回结构完整的「暂不可用」，字段与正常路径一致，绝不编造运或干支。

    Args:
        day: 目标日期。
        reason: 失败原因。

    Returns:
        可直接 JSON 序列化的字典。
    """
    yun = resolve_yun(day.year)
    return {
        "available": False,
        "reason": reason,
        "date": day.isoformat(),
        "date_cn": day.strftime("%Y年%m月%d日"),
        "yun": yun,
        "ganzhi": {
            "available": False, "year_ganzhi": "--", "month_ganzhi": "--",
            "day_ganzhi": "--", "timeline_text": "时间轴：--", "engine": "不可用",
            "is_fallback": True,
        },
        "hero_text": f"{yun['yuan']} · {yun['name']}",
        "axis_text": "时间轴：--",
        "lihuo": {"active": False, "label": "", "note": "", "tone": "neutral"},
        "fire_year": {"active": False, "ganzhi": "", "note": "", "tone": "neutral"},
        "banner_tone": yun["tone"],
        "headline": f"{yun['yuan']} · {yun['name']}",
        "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def build_macro_payload(day: date | datetime | str | None = None) -> dict[str, Any]:
    """构建「宏观玄学周期 · 天道背景」完整数据。

    干支直接复用 ``ganzhi.build_ganzhi_payload``（含正午基准、立春 / 节气界、
    交节预警与三层降级），本模块只叠加三元九运与定性文案。任何异常都会被
    本函数吞掉并转成结构完整的降级结果，调用方无需再包 try-except。

    Args:
        day: 目标日期，支持 date / datetime / ``YYYY-MM-DD`` / None（今天）。

    Returns:
        可直接 JSON 序列化、字段齐备的宏观周期 payload。
    """
    target = _coerce_day(day)
    try:
        yun = resolve_yun(target.year)
        gz = build_ganzhi_payload(target)
        year_gz = gz.get("year_ganzhi", "")
        fire_active = year_gz == FIRE_YEAR_GANZHI
        lihuo_active = yun["is_fire"]

        lihuo = {
            "active": lihuo_active,
            "name": yun["name"] if lihuo_active else "",
            "label": "九紫离火当令" if lihuo_active else "",
            "note": LI_HUO_NOTE if lihuo_active else "",
            "tone": "fire" if lihuo_active else "neutral",
        }
        fire_year = {
            "active": fire_active,
            "ganzhi": year_gz,
            "label": "丙午流年 · 火旺" if fire_active else "",
            "note": BING_WU_NOTE if fire_active else "",
            "tone": "gold" if fire_active else "neutral",
            "reason": "丙午年（60 年一轮，如 2026）" if fire_active else "",
        }

        # 横幅主色：离火运优先红紫，其次是运的五行色
        banner_tone = "fire" if lihuo_active else yun["tone"]
        axis_text = gz.get("timeline_text", "时间轴：--")
        hero_text = f"{yun['yuan']} · {yun['name']}（{yun['range_text']}）"
        headline = hero_text + (" · " + year_gz + "年" if year_gz else "")

        return {
            "available": True,
            "reason": "",
            "date": target.isoformat(),
            "date_cn": target.strftime("%Y年%m月%d日"),
            "yun": yun,
            "ganzhi": {
                "available": bool(gz.get("available")),
                "year_ganzhi": year_gz,
                "month_ganzhi": gz.get("month_ganzhi", ""),
                "day_ganzhi": gz.get("day_ganzhi", ""),
                "timeline_text": axis_text,
                "engine": gz.get("engine", ""),
                "is_fallback": bool(gz.get("is_fallback")),
                "is_demo": bool(gz.get("is_demo")),
            },
            "hero_text": hero_text,
            "axis_text": axis_text,
            "lihuo": lihuo,
            "fire_year": fire_year,
            "banner_tone": banner_tone,
            "headline": headline,
            "disclaimer": DISCLAIMER,
        }
    except Exception as exc:  # noqa: BLE001 - 最外层保险：绝不让看板崩
        return _unavailable(target, f"宏观周期计算异常：{type(exc).__name__}: {exc}")


def macro_summary(day: date | datetime | str | None = None) -> list[str]:
    """生成命令行诊断用的多行文本。

    Args:
        day: 目标日期，None 表示今天。

    Returns:
        可直接逐行打印的字符串列表。
    """
    p = build_macro_payload(day)
    if not p.get("available"):
        return [f"宏观玄学周期暂不可用：{p.get('reason', '')}"]

    yun = p["yun"]
    lines = [
        f"日期：{p['date_cn']}",
        f"三元九运：{yun['yuan']} · {yun['name']}（{yun['range_text']}）"
        f" · 第 {yun['year_in_yun']}/{yun['years_in_yun']} 年"
        f" · 卦象 {yun['gua']} · 五行 {yun['element']}",
        f"  {p['axis_text']}  ·  历法引擎 {p['ganzhi']['engine']}"
        + ("（近似口径）" if p["ganzhi"].get("is_fallback") else ""),
    ]
    lihuo = p["lihuo"]
    if lihuo.get("active"):
        lines += ["", f"  [天道定性·九紫离火] {lihuo['label']}", f"  {lihuo['note']}"]
    else:
        lines += ["", f"  天道定性：非九紫离火运（当前 {yun['name']}）", f"  {yun['note']}"]

    fire = p["fire_year"]
    if fire.get("active"):
        lines += ["", f"  [流年叠加·丙午] {fire['label']}", f"  {fire['note']}"]
    else:
        lines += ["", f"  流年叠加：未触发（当前 {p['ganzhi']['year_ganzhi']}年）"]

    lines += ["", f"  {p['disclaimer']}"]
    return lines
