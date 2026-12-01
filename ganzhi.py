# -*- coding: utf-8 -*-
"""玄学周期（时间轴）：干支历 + 二十四节气交节预警。

设计要点
--------
1. 干支历由 ``lunar_python`` 计算（中国传统历法库，内置精确节气时刻）：
   - 流年 **以立春为界**（``getYearInGanZhiByLiChun``），这是八字/干支历口径；
     ``getYearInGanZhi()`` 是农历正月初一界，只作为对照字段一并返回。
   - 流月 **以节气为界**（``getMonthInGanZhi``），另附精确到交节时刻的
     ``getMonthInGanZhiExact`` 供对照；两者在交节当天可能不同，界面会说明。
   - 流日取 ``getDayInGanZhi``。
2. **正午基准**：一律用「当天 12:00:00」构造 Solar。lunar_python 在
   23:00 之后按「晚子时」把日干支算到次日（``getDayInGanZhiExact`` 尤其明显），
   固定正午可以彻底规避子时交界、跨日抖动与节气时刻临界，保证同一天
   任意时刻打开看板结果完全一致，也不会因为时钟/时区边界抛异常。
3. **交节预警**：自行合并相邻三年的 ``getJieQiTable()`` 得到连续节气日历
   （该表混有 ``DA_XUE`` 之类拼音常量 key、且跨年，必须按中文名白名单清洗）。
   当天恰逢节气 -> 亮灯 + 自动弹窗；距下一节气 <= 3 天 -> 亮灯提示「临近交节」。
   十二「节」与十二「中气」都覆盖，用户点名的立春/惊蛰/清明/立夏会特别标注。
4. **流年预警**：丙午年（60 年一轮，如 2026）主时间轴显示黄色并标注
   「虚火极旺，危机酝酿」。
5. **绝不崩**：库未安装 / 版本 API 变动 / 任何单点异常，都会先降级到内置的
   纯标准库近似算法，再不行才返回结构完整的「暂不可用」；所有字段恒定存在，
   调用方可以直接 JSON 序列化，行情、走势、回测三条链路完全不受影响。

本模块只做传统历法展示，与金融市场无因果关系，不构成投资建议。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 二十四节气，按一个节气年（小寒 -> 冬至）的时间顺序
SOLAR_TERMS: tuple[str, ...] = (
    "小寒", "大寒", "立春", "雨水", "惊蛰", "春分", "清明", "谷雨",
    "立夏", "小满", "芒种", "夏至", "小暑", "大暑", "立秋", "处暑",
    "白露", "秋分", "寒露", "霜降", "立冬", "小雪", "大雪", "冬至",
)

# 十二「节」（月首，干支月的分界）与十二「中气」
JIE_TERMS: tuple[str, ...] = (
    "立春", "惊蛰", "清明", "立夏", "芒种", "小暑",
    "立秋", "白露", "寒露", "立冬", "大雪", "小寒",
)
QI_TERMS: tuple[str, ...] = (
    "雨水", "春分", "谷雨", "小满", "夏至", "大暑",
    "处暑", "秋分", "霜降", "小雪", "冬至", "大寒",
)

# 用户特别点名的四个交节，UI 会额外高亮
FEATURED_TERMS: tuple[str, ...] = ("立春", "惊蛰", "清明", "立夏")

# 交节预警：当天为强触发（弹窗），提前 N 天为弱触发（亮灯）
TERM_ALERT_DAYS = 3

# 流年预警：丙午年
ALERT_YEAR_GANZHI = "丙午"
ALERT_YEAR_LABEL = "虚火极旺，危机酝酿"
ALERT_YEAR_NOTE = (
    "丙午为火气偏亢之年，天干丙火、地支午火同气，传统上称「虚火极旺」。"
    "此处仅作周期标记与风险提示，不代表任何市场预测。"
)

TIAN_GAN = "甲乙丙丁戊己庚辛壬癸"
DI_ZHI = "子丑寅卯辰巳午未申酉戌亥"

WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

DISCLAIMER = (
    "玄学周期仅为传统干支历法与节气的时间标记，与金融市场行情没有因果关系，"
    "不构成投资建议，也不预示任何风险事件。"
)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _coerce_day(day: date | datetime | str | None) -> date:
    """把各种传入形式统一成 date；任何异常都退回「今天」。

    Args:
        day: date / datetime / ``YYYY-MM-DD`` 字符串 / None。

    Returns:
        目标公历日期。
    """
    try:
        if day is None:
            return datetime.now().date()
        if isinstance(day, datetime):
            return day.date()
        if isinstance(day, date):
            return day
        return datetime.strptime(str(day).strip()[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError, OverflowError):
        return datetime.now().date()


def _ganzhi(index: int) -> str:
    """把 0~59 的六十甲子序号转成干支名。

    Args:
        index: 甲子为 0 的序号，可为负数。

    Returns:
        两位干支，如「丙午」。
    """
    n = index % 60
    return TIAN_GAN[n % 10] + DI_ZHI[n % 12]


def _term_kind(name: str) -> str:
    """判断是「节」还是「中气」。

    Args:
        name: 节气名。

    Returns:
        「节」/「中气」/ 空串。
    """
    if name in JIE_TERMS:
        return "节"
    if name in QI_TERMS:
        return "中气"
    return ""


# ---------------------------------------------------------------------------
# 节气日历
# ---------------------------------------------------------------------------

def _term_calendar(day: date) -> list[tuple[date, str]]:
    """构造覆盖目标日期前后各一年的连续节气日历。

    ``Lunar.getJieQiTable()`` 返回 31 项：24 个中文名 key（从上一年的冬至到
    当年的大雪）加 7 个拼音常量 key（下一年开头）。只收中文名并按日期排序，
    合并 y-1 / y / y+1 三年即可得到无缝连续序列。

    Args:
        day: 目标日期。

    Returns:
        升序的 ``(日期, 节气名)`` 列表。
    """
    merged: dict[date, str] = {}
    for year in (day.year - 1, day.year, day.year + 1):
        try:
            from lunar_python import Solar

            lunar = Solar.fromDate(datetime(year, 6, 15, 12, 0, 0)).getLunar()
            table = lunar.getJieQiTable()
            for key, value in table.items():
                if key not in SOLAR_TERMS:  # 过滤 DA_XUE / DONG_ZHI 等拼音 key
                    continue
                try:
                    text = value.toYmd()  # 'YYYY-MM-DD'
                    term_day = datetime.strptime(text[:10], "%Y-%m-%d").date()
                except (AttributeError, ValueError, TypeError):
                    continue
                merged[term_day] = key
        except Exception:  # noqa: BLE001 - 单年表失败不影响其它年份
            continue
    return sorted(merged.items())


def _term_context(day: date, calendar: list[tuple[date, str]]) -> dict[str, Any]:
    """从节气日历里取今天的节气、上一个节气、下一个节气。

    Args:
        day: 目标日期。
        calendar: ``_term_calendar`` 的结果。

    Returns:
        节气上下文字典。
    """
    today_name = ""
    prev_item: dict[str, Any] | None = None
    next_item: dict[str, Any] | None = None

    for term_day, name in calendar:
        if term_day == day:
            today_name = name
        if term_day <= day:
            prev_item = {
                "name": name,
                "date": term_day.isoformat(),
                "days_ago": (day - term_day).days,
                "kind": _term_kind(name),
            }
        elif next_item is None:
            next_item = {
                "name": name,
                "date": term_day.isoformat(),
                "days_ahead": (term_day - day).days,
                "kind": _term_kind(name),
            }

    if today_name:
        countdown = f"今日交{'节' if _term_kind(today_name) == '节' else '气'} · {today_name}"
    elif next_item:
        countdown = f"距「{next_item['name']}」还有 {next_item['days_ahead']} 天"
    else:
        countdown = "节气日历暂不可用"

    return {
        "today": today_name,
        "is_term_day": bool(today_name),
        "kind": _term_kind(today_name),
        "is_featured": today_name in FEATURED_TERMS,
        "prev": prev_item,
        "next": next_item,
        "countdown_text": countdown,
        "calendar_days": len(calendar),
    }


def _build_term_alert(day: date, term: dict[str, Any]) -> dict[str, Any]:
    """根据节气上下文生成交节预警（亮灯 / 弹窗）指令。

    Args:
        day: 目标日期。
        term: ``_term_context`` 的结果。

    Returns:
        预警字典，``level`` 为 today / soon / none。
    """
    base: dict[str, Any] = {
        "level": "none",
        "active": False,
        "should_popup": False,
        "name": "",
        "kind": "",
        "date": "",
        "days_ahead": None,
        "is_featured": False,
        "headline": "",
        "detail": "",
        "alert_days": TERM_ALERT_DAYS,
    }

    if term.get("is_term_day"):
        name = term["today"]
        kind = term.get("kind") or "节气"
        featured = bool(term.get("is_featured"))
        base.update({
            "level": "today",
            "active": True,
            "should_popup": True,
            "name": name,
            "kind": kind,
            "date": day.isoformat(),
            "days_ahead": 0,
            "is_featured": featured,
            "headline": f"今日交{kind} · {name}",
            "detail": (
                f"{day.strftime('%Y年%m月%d日')} 正值「{name}」，干支月自本节起切换。"
                "传统历法视交节为气场转换节点，可留意周期节奏变化。"
                + ("（重点交节）" if featured else "")
            ),
        })
        return base

    nxt = term.get("next") or {}
    ahead = nxt.get("days_ahead")
    if isinstance(ahead, int) and 0 < ahead <= TERM_ALERT_DAYS:
        name = nxt.get("name", "")
        base.update({
            "level": "soon",
            "active": True,
            "should_popup": False,  # 临近阶段只亮灯，避免连续多天反复弹窗
            "name": name,
            "kind": nxt.get("kind", ""),
            "date": nxt.get("date", ""),
            "days_ahead": ahead,
            "is_featured": name in FEATURED_TERMS,
            "headline": f"交节临近 · {ahead} 天后「{name}」",
            "detail": (
                f"距 {nxt.get('date', '--')} 的「{name}」还有 {ahead} 天，"
                "干支月将在交节时切换，提前亮灯提示。"
            ),
        })
    return base


# ---------------------------------------------------------------------------
# 主路径：lunar_python
# ---------------------------------------------------------------------------

def _build_with_library(day: date) -> dict[str, Any] | None:
    """用 lunar_python 生成干支核心字段，失败返回 None 交给降级路径。

    Args:
        day: 目标公历日期（只取日期，时刻固定为正午 12:00）。

    Returns:
        含干支字段的字典；库不可用或抛异常时返回 None。
    """
    try:
        from lunar_python import Solar
    except ImportError:
        return None
    try:
        # 固定正午：规避 23:00 晚子时跨日、节气精确时刻临界等交界问题
        solar = Solar.fromDate(datetime(day.year, day.month, day.day, 12, 0, 0))
        lunar = solar.getLunar()
        year_gz = lunar.getYearInGanZhiByLiChun()  # 立春界（干支历口径）
        month_gz = lunar.getMonthInGanZhi()        # 节气界
        day_gz = lunar.getDayInGanZhi()
        if not (year_gz and month_gz and day_gz):
            return None
        result: dict[str, Any] = {
            "engine": "lunar_python",
            "is_fallback": False,
            "lunar_date": lunar.toString(),
            "year_ganzhi": year_gz,
            "month_ganzhi": month_gz,
            "day_ganzhi": day_gz,
            "year_ganzhi_lunar": "",
            "month_ganzhi_exact": "",
            "month_note": "",
        }
        # 以下对照字段是可选的，任何版本差异都不能影响主字段
        try:
            result["year_ganzhi_lunar"] = lunar.getYearInGanZhi()  # 农历正月初一界
        except Exception:  # noqa: BLE001
            pass
        try:
            exact = lunar.getMonthInGanZhiExact()  # 精确到交节时刻
            result["month_ganzhi_exact"] = exact
            if exact and exact != month_gz:
                result["month_note"] = (
                    f"注：按交节精确时刻为 {exact}月，本栏按节气「日界」显示 {month_gz}月"
                )
        except Exception:  # noqa: BLE001
            pass
        return result
    except Exception:  # noqa: BLE001 - 库内部任何异常都转入降级
        return None


# ---------------------------------------------------------------------------
# 降级路径：纯标准库近似算法（仅在 lunar_python 缺失/异常时启用）
# ---------------------------------------------------------------------------

# 每月「节」「中气」的常见日期（近似，个别年份可能差 1 天）
_APPROX_TERM_DAYS: tuple[tuple[int, int], ...] = (
    (5, 20),   # 1 月 小寒 / 大寒
    (4, 19),   # 2 月 立春 / 雨水
    (5, 20),   # 3 月 惊蛰 / 春分
    (5, 20),   # 4 月 清明 / 谷雨
    (5, 21),   # 5 月 立夏 / 小满
    (5, 21),   # 6 月 芒种 / 夏至
    (7, 22),   # 7 月 小暑 / 大暑
    (7, 23),   # 8 月 立秋 / 处暑
    (7, 23),   # 9 月 白露 / 秋分
    (8, 23),   # 10 月 寒露 / 霜降
    (7, 22),   # 11 月 立冬 / 小雪
    (7, 21),   # 12 月 大雪 / 冬至
)

# 五虎遁：年干 -> 寅月（正月）月干序号
_WU_HU_DUN = {"甲": 2, "己": 2, "乙": 4, "庚": 4, "丙": 6,
              "辛": 6, "丁": 8, "壬": 8, "戊": 0, "癸": 0}

# 日干支基准：2026-11-29 为六十甲子序号 43（丁未），日干支连续 60 天循环
_DAY_BASE = date(2026, 11, 29)
_DAY_BASE_INDEX = 43


def _approx_calendar(day: date) -> list[tuple[date, str]]:
    """生成近似的节气日历，仅供降级时展示与预警。

    Args:
        day: 目标日期。

    Returns:
        升序的 ``(日期, 节气名)`` 列表。
    """
    result: list[tuple[date, str]] = []
    for year in (day.year - 1, day.year, day.year + 1):
        for month in range(1, 13):
            jie_day, qi_day = _APPROX_TERM_DAYS[month - 1]
            jie_name, qi_name = SOLAR_TERMS[(month - 1) * 2], SOLAR_TERMS[(month - 1) * 2 + 1]
            for dd, name in ((jie_day, jie_name), (qi_day, qi_name)):
                try:
                    result.append((date(year, month, dd), name))
                except ValueError:
                    continue
    return sorted(result)


def _build_fallback(day: date) -> dict[str, Any]:
    """纯标准库近似降级：年/日干支可精确，月干支与节气为近似。

    Args:
        day: 目标日期。

    Returns:
        含干支字段的字典，``is_fallback=True``。
    """
    # 流年：立春（约 2/4）为界，1984 年为甲子
    li_chun = date(day.year, 2, 4)
    ganzhi_year = day.year if day >= li_chun else day.year - 1
    year_index = (ganzhi_year - 1984) % 60
    year_gz = _ganzhi(year_index)

    # 流日：以已知基准日连续推算，精度与主路径一致
    day_index = _DAY_BASE_INDEX + (day - _DAY_BASE).days
    day_gz = _ganzhi(day_index)

    # 流月：五虎遁 + 节气月序（近似）
    month_gz = ""
    try:
        jie_day = _APPROX_TERM_DAYS[day.month - 1][0]
        # 寅月起始于立春，月份序号 = (公历月 - 2) % 12
        offset = (day.month - 2) % 12
        if day.day < jie_day:
            offset = (offset - 1) % 12
        stem = (_WU_HU_DUN[year_gz[0]] + offset) % 10
        branch = (2 + offset) % 12  # 寅 = 2
        month_gz = TIAN_GAN[stem] + DI_ZHI[branch]
    except (KeyError, IndexError, ValueError):
        month_gz = ""

    if not (year_gz and month_gz and day_gz):
        return _unavailable(day, "内置近似历法计算失败")

    return {
        "engine": "内置近似算法（未安装 lunar_python）",
        "is_fallback": True,
        "lunar_date": "农历日期不可用",
        "year_ganzhi": year_gz,
        "month_ganzhi": month_gz,
        "day_ganzhi": day_gz,
        "year_ganzhi_lunar": "",
        "month_ganzhi_exact": "",
        "month_note": "近似口径：节气日期按常年均值估算，可能偏差 1 天；建议安装 lunar_python 获取精确历法。",
    }


# ---------------------------------------------------------------------------
# 兜底 + 对外入口
# ---------------------------------------------------------------------------

def _unavailable(day: date, reason: str) -> dict[str, Any]:
    """返回结构完整的「暂不可用」，绝不编造干支。

    Args:
        day: 目标日期。
        reason: 原因。

    Returns:
        字段齐备、可直接 JSON 序列化的字典。
    """
    return {
        "available": False,
        "reason": reason,
        "engine": "不可用",
        "is_fallback": True,
        "date": day.isoformat(),
        "date_cn": day.strftime("%Y年%m月%d日"),
        "weekday": WEEKDAY_CN[day.weekday()],
        "basis": "当日 12:00（正午基准）",
        "lunar_date": "--",
        "year_ganzhi": "--",
        "month_ganzhi": "--",
        "day_ganzhi": "--",
        "year_ganzhi_lunar": "--",
        "month_ganzhi_exact": "--",
        "month_note": "",
        "timeline_text": "时间轴：暂不可用",
        "year_alert": {
            "active": False, "ganzhi": "", "tone": "neutral",
            "label": "", "note": "", "reason": reason,
        },
        "term": {
            "today": "", "is_term_day": False, "kind": "",
            "is_featured": False, "prev": None, "next": None,
            "countdown_text": "节气日历暂不可用", "calendar_days": 0,
        },
        "term_alert": {
            "level": "none", "active": False, "should_popup": False,
            "name": "", "kind": "", "date": "", "days_ahead": None,
            "is_featured": False, "headline": "", "detail": reason,
            "alert_days": TERM_ALERT_DAYS,
        },
        "disclaimer": DISCLAIMER,
    }


def build_ganzhi_payload(day: date | datetime | str | None = None) -> dict[str, Any]:
    """构建「玄学周期（时间轴）」完整数据。

    全程分层兜异常，任何情况下都返回字段齐备、可 JSON 序列化的字典，
    调用方（Web 服务 / tkinter / CLI）可以直接渲染，不需要再包 try-except。

    Args:
        day: 目标日期，支持 date / datetime / ``YYYY-MM-DD`` / None（今天）。
             Web 的「试演交节」与命令行 ``--date`` 用它预览任意一天。

    Returns:
        时间轴 payload。
    """
    target = _coerce_day(day)
    try:
        core = _build_with_library(target)
        calendar = _term_calendar(target)
        if not calendar:
            calendar = _approx_calendar(target)
        if core is None:
            core = _build_fallback(target)
            # 库缺失时近似日历与近似干支配套，避免混用两套口径
            calendar = _approx_calendar(target)

        year_gz = core["year_ganzhi"]
        month_gz = core["month_ganzhi"]
        day_gz = core["day_ganzhi"]

        year_alert_active = year_gz == ALERT_YEAR_GANZHI
        year_alert = {
            "active": year_alert_active,
            "ganzhi": ALERT_YEAR_GANZHI if year_alert_active else year_gz,
            "tone": "gold" if year_alert_active else "neutral",
            "label": ALERT_YEAR_LABEL if year_alert_active else "",
            "note": ALERT_YEAR_NOTE if year_alert_active else "",
            "reason": "丙午年（60 年一轮，如 2026）" if year_alert_active else "",
        }

        term = _term_context(target, calendar)
        term_alert = _build_term_alert(target, term)

        return {
            "available": True,
            "reason": "",
            "engine": core["engine"],
            "is_fallback": bool(core["is_fallback"]),
            "date": target.isoformat(),
            "date_cn": target.strftime("%Y年%m月%d日"),
            "weekday": WEEKDAY_CN[target.weekday()],
            "basis": "当日 12:00（正午基准，规避子时交界）",
            "solar_time": f"{target.isoformat()} 12:00:00",
            "lunar_date": core["lunar_date"],
            "year_ganzhi": year_gz,
            "month_ganzhi": month_gz,
            "day_ganzhi": day_gz,
            "year_ganzhi_lunar": core["year_ganzhi_lunar"],
            "month_ganzhi_exact": core["month_ganzhi_exact"],
            "month_note": core["month_note"],
            "year_boundary": "立春",
            "month_boundary": "节气",
            "timeline_text": f"时间轴：{year_gz}年 {month_gz}月 {day_gz}日",
            "year_alert": year_alert,
            "term": term,
            "term_alert": term_alert,
            "disclaimer": DISCLAIMER,
        }
    except Exception as exc:  # noqa: BLE001 - 最外层保险：绝不让看板崩
        return _unavailable(target, f"历法计算异常：{type(exc).__name__}: {exc}")


def next_term_date(day: date | datetime | str | None = None) -> str:
    """返回下一个节气的日期，供「试演交节」按钮使用。

    Args:
        day: 起始日期，None 表示今天。

    Returns:
        ``YYYY-MM-DD``；无可用日历时返回明天。
    """
    target = _coerce_day(day)
    try:
        calendar = _term_calendar(target) or _approx_calendar(target)
        for term_day, _name in calendar:
            if term_day > target:
                return term_day.isoformat()
    except Exception:  # noqa: BLE001
        pass
    return (target + timedelta(days=1)).isoformat()


def ganzhi_summary(day: date | datetime | str | None = None) -> list[str]:
    """生成命令行诊断用的多行文本。

    Args:
        day: 目标日期，None 表示今天。

    Returns:
        可直接逐行打印的字符串列表。
    """
    p = build_ganzhi_payload(day)
    if not p.get("available"):
        return [f"玄学周期暂不可用：{p.get('reason', '')}"]

    lines = [
        f"日期：{p['date_cn']} {p['weekday']}  ·  基准 {p['basis']}",
        f"农历：{p['lunar_date']}  ·  历法引擎 {p['engine']}"
        + ("（近似口径）" if p.get("is_fallback") else ""),
        "",
        f"  {p['timeline_text']}",
        f"  流年以立春为界：{p['year_ganzhi']}（农历正月初一界：{p['year_ganzhi_lunar'] or '--'}）",
        f"  流月以节气为界：{p['month_ganzhi']}"
        + (f"（精确交节时刻：{p['month_ganzhi_exact']}）" if p.get("month_ganzhi_exact") else ""),
    ]
    if p.get("month_note"):
        lines.append(f"  {p['month_note']}")

    ya = p["year_alert"]
    if ya.get("active"):
        lines += ["", f"  [流年预警·黄色] {ya['label']}", f"  {ya['note']}"]
    else:
        lines += ["", f"  流年预警：未触发（当前 {p['year_ganzhi']}年）"]

    term = p["term"]
    lines += [
        "",
        f"  节气：{term['countdown_text']}",
        f"  上一节气：{(term.get('prev') or {}).get('name', '--')}"
        f" ({(term.get('prev') or {}).get('date', '--')})"
        f"  ·  下一节气：{(term.get('next') or {}).get('name', '--')}"
        f" ({(term.get('next') or {}).get('date', '--')})",
        f"  节气日历覆盖 {term['calendar_days']} 个节点 · 十二「节」与十二「中气」均参与预警",
    ]
    alert = p["term_alert"]
    if alert.get("active"):
        lines += ["", f"  [交节预警·亮灯] {alert['headline']}",
                  f"  自动弹窗：{'是' if alert.get('should_popup') else '否（仅临近提示）'}",
                  f"  {alert['detail']}"]
    else:
        lines += ["", "  交节预警：未触发"]
    lines += ["", f"  {p['disclaimer']}"]
    return lines
