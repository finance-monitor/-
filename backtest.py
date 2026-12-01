# -*- coding: utf-8 -*-
"""历史回测相似度模块：把「当前宏观状态」与 2000 / 2008 两次危机逐日比对。

算法链路
--------
1. 四个核心指标：VIX、10Y 美债收益率、金银比、纳斯达克 100。
   长历史来自免费官方源：CBOE VIX 历史 CSV、FRED DGS10、东方财富日线
   （NDX / 现货黄金 XAU / 现货白银 XAG）。金银比按共同交易日 XAU÷XAG 计算。
2. 归一化：每个指标在「过去 250 个交易日」滚动窗口内取百分位排名（0~1），
   消除量纲与长期通胀/指数点位漂移，让 1998 年与 2026 年可直接比较。
3. 滑动窗口：以四维百分位状态向量做逐日欧氏距离召回，再用最近 60 个
   交易日的百分位轨迹做皮尔逊形态相似度精排，两者加权得到综合相似度。
4. 输出：全区间最相似日、两次危机窗口各自的最佳匹配、四维对照与结论句。

工程约束
--------
- 长历史是静态数据：首次抓取后落盘为项目内 backtest_data.json 快照，
  之后启动零网络也能回测；可用 force=True 重新抓取。
- 快照只保留两个必要区间（1996-2010 全区间 + 最近 400 个交易日），
  两段各自独立计算滚动百分位，避免中间空白年造成窗口错位。
- 每一层都有 try-except：单行坏数据只跳过当天，单源失败换下一个源，
  单指标缺失自动降维并在结果中如实标注，任何异常都不会让看板崩溃。
"""
from __future__ import annotations

import bisect
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from market_data import (
    CBOE_VIX_CSV_URL,
    FRED_DGS10_URL,
    USER_AGENT,
    _as_float,
    _http_bytes,
    _ssl_context,
)

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
LOOKBACK_WINDOW = 250          # 用户指定：过去 250 个交易日的百分位排名
PATTERN_WINDOW = 60            # 形态皮尔逊比对窗口（交易日）
MIN_SEARCH_INDEX = 250         # 历史段前 250 天仅作 warm-up，不参与比对
RECENT_KEEP = 400              # 静态快照保留的最近交易日数量（> 250+60）
FETCH_START = "1996-01-01"     # 抓取起点（为 1998 年的窗口留足 warm-up）
HISTORY_END = "2010-12-31"     # 历史段终点
SEARCH_START = "1998-01-01"    # 滑动搜索区间
SEARCH_END = "2010-12-31"
CANDIDATE_POOL = 80            # 欧氏召回后进入皮尔逊精排的候选数
MIN_GAP_DAYS = 12              # Top 榜相邻匹配的最小间隔（交易日），避免连续日期刷屏
TOP_N = 5
STATE_WEIGHT = 0.70            # 综合分：状态欧氏相似度权重
PATTERN_WEIGHT = 0.30          # 综合分：形态皮尔逊相似度权重

METRICS: tuple[str, ...] = ("vix", "tnx", "gold_silver_ratio", "ndx")
METRIC_NAMES: dict[str, str] = {
    "vix": "VIX 恐慌指数",
    "tnx": "10年期美债收益率",
    "gold_silver_ratio": "金银比 G/S",
    "ndx": "纳斯达克 100",
}
METRIC_WEIGHTS: dict[str, float] = {
    "vix": 1.0,
    "tnx": 1.0,
    "gold_silver_ratio": 1.0,
    "ndx": 1.0,
}

CRISIS_WINDOWS: tuple[dict[str, str], ...] = (
    {
        "key": "dotcom",
        "label": "2000 互联网泡沫",
        "start": "1999-01-01",
        "end": "2002-12-31",
        "note": "纳指见顶后持续三年去泡沫，VIX 长期抬升、利率由 6% 级快速下行",
    },
    {
        "key": "gfc",
        "label": "2008 次贷危机",
        "start": "2007-06-01",
        "end": "2009-12-31",
        "note": "雷曼破产前后 VIX 冲高、美债收益率急挫、金银比因白银暴跌而飙升",
    },
)

EASTMONEY_KLINE = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3&fields2=f51,f53"
    "&klt=101&fqt=1&beg=0&end=20500101&lmt={limit}"
)
EASTMONEY_SECID = {
    "ndx": "100.NDX",
    "gold": "122.XAU",     # 现货黄金 / 美元，1992-05 起
    "silver": "122.XAG",   # 现货白银 / 美元，1992-05 起
}
FRED_LONG_URL = FRED_DGS10_URL + "&cosd=" + FETCH_START

DATA_PATH = Path(__file__).resolve().parent / "backtest_data.json"
DATA_VERSION = 1
SNAPSHOT_TTL_DAYS = 7.0       # 主动刷新后的快照有效期；历史段本身永不变

DISCLAIMER = (
    "相似度仅描述四个指标百分位组合的统计接近程度，不代表历史会重演，"
    "不构成投资建议；历史日线为官方免费源的收盘数据。"
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class MacroSeries:
    """一个指标的长历史日线（日期升序、与取值一一对应）。

    Args:
        key: 指标键。
        dates: ISO 日期字符串列表。
        values: 每日收盘价（金银比为无量纲比值）。
        source: 来源名称。
        is_snapshot: 是否来自项目内置的落盘快照（相对实时抓取）。
        fetched_at: 抓取/生成时间。
    """

    key: str
    dates: list[str] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    source: str = "未知"
    is_snapshot: bool = False
    fetched_at: str = ""

    @property
    def points(self) -> int:
        """有效数据点个数。"""
        return len(self.values)

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "dates": self.dates,
            "values": [round(v, 6) for v in self.values],
            "source": self.source,
            "is_snapshot": self.is_snapshot,
            "fetched_at": self.fetched_at,
        }

    @classmethod
    def from_dict(cls, key: str, payload: Any) -> "MacroSeries | None":
        """从快照字典还原，坏数据返回 None。

        Args:
            key: 指标键。
            payload: 快照中的字典。

        Returns:
            MacroSeries；结构异常或点数不足时返回 None。
        """
        try:
            raw_dates = list(payload["dates"])
            raw_values = list(payload["values"])
            pairs: list[tuple[str, float]] = []
            for raw_date, raw_value in zip(raw_dates, raw_values):
                # 逐行校验：任何一天坏数据只跳过当天
                try:
                    date = _parse_date(str(raw_date), "%Y-%m-%d")
                    value = _as_float(raw_value)
                except (TypeError, ValueError, AttributeError):
                    continue
                if date is None or value is None or not math.isfinite(value) or value <= 0:
                    continue
                pairs.append((date, value))
            if len(pairs) < 2:
                return None
            merged: dict[str, float] = {}
            for date, value in pairs:
                merged[date] = value
            ordered = sorted(merged.items())
            return cls(
                key=key,
                dates=[d for d, _ in ordered],
                values=[v for _, v in ordered],
                source=str(payload.get("source", "内置快照")),
                is_snapshot=True,
                fetched_at=str(payload.get("fetched_at", "")),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return None


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _parse_date(text: str, fmt: str) -> str | None:
    """把不同来源的日期统一为 ISO 格式。

    Args:
        text: 原始日期字符串。
        fmt: strptime 格式。

    Returns:
        "YYYY-MM-DD"；解析失败返回 None（调用方跳过这一天）。
    """
    try:
        return datetime.strptime(text.strip(), fmt).strftime("%Y-%m-%d")
    except (ValueError, AttributeError, TypeError):
        return None


SHORT_UA = "Mozilla/5.0"


def _fetch_bytes(
    url: str,
    timeout: float = 15.0,
    retries: int = 3,
    headers: dict[str, str] | None = None,
) -> bytes | None:
    """带重试的 GET；任何失败返回 None 而不抛异常。

    Args:
        url: 完整 URL。
        timeout: 单次超时秒数。
        retries: 尝试次数。
        headers: 自定义请求头；None 时用默认完整 UA。

    Returns:
        响应体字节串；全部失败返回 None。
    """
    for _ in range(max(1, retries)):
        try:
            return _http_bytes(
                url,
                headers or {"User-Agent": USER_AGENT},
                timeout=timeout,
                context=_ssl_context(),
            )
        except (OSError, ValueError):
            continue
    return None


def _make_series(
    key: str,
    dates: Iterable[Any],
    values: Iterable[Any],
    source: str,
) -> MacroSeries | None:
    """把解析结果整理成 MacroSeries；点数不足返回 None。

    逐点独立校验，跳过坏数据；同一天重复时保留最后一条。

    Args:
        key: 指标键。
        dates: 原始日期。
        values: 原始取值。
        source: 来源名称。

    Returns:
        MacroSeries 或 None。
    """
    pairs: list[tuple[str, float]] = []
    for raw_date, raw_value in zip(dates, values):
        try:
            date = _parse_date(str(raw_date), "%Y-%m-%d")
            value = _as_float(raw_value)
        except (TypeError, ValueError, AttributeError):
            continue
        if date is None or value is None or not math.isfinite(value) or value <= 0:
            continue
        pairs.append((date, value))
    if len(pairs) < 300:
        return None
    merged: dict[str, float] = {}
    for date, value in pairs:
        merged[date] = value
    ordered = sorted(merged.items())
    return MacroSeries(
        key=key,
        dates=[d for d, _ in ordered],
        values=[v for _, v in ordered],
        source=source,
        is_snapshot=False,
        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


# ---------------------------------------------------------------------------
# 解析与抓取：每个函数都独立 try-except，坏行只跳过当天
# ---------------------------------------------------------------------------
def parse_cboe_long(text: str) -> tuple[list[str], list[float]]:
    """解析 CBOE VIX 全历史 CSV（DATE,OPEN,HIGH,LOW,CLOSE，MM/DD/YYYY）。

    Args:
        text: CSV 全文。

    Returns:
        (ISO 日期列表, 收盘价列表)。
    """
    dates: list[str] = []
    values: list[float] = []
    for line in text.strip().splitlines()[1:]:
        try:
            parts = line.split(",")
            if len(parts) < 5:
                continue
            date = _parse_date(parts[0], "%m/%d/%Y")
            value = _as_float(parts[4])
            if date is None or value is None or value <= 0:
                continue
            dates.append(date)
            values.append(value)
        except (TypeError, ValueError, AttributeError):
            continue
    return dates, values


def parse_fred_long(text: str) -> tuple[list[str], list[float]]:
    """解析 FRED DGS10 CSV（observation_date,DGS10，缺失值为 "."）。

    Args:
        text: CSV 全文。

    Returns:
        (ISO 日期列表, 收益率列表)。
    """
    dates: list[str] = []
    values: list[float] = []
    for line in text.strip().splitlines()[1:]:
        try:
            parts = line.split(",")
            if len(parts) < 2:
                continue
            date = _parse_date(parts[0], "%Y-%m-%d")
            value = _as_float(parts[1])
            if date is None or value is None or value <= 0:
                continue  # "." 与节假日空行：跳过这一天
            dates.append(date)
            values.append(value)
        except (TypeError, ValueError, AttributeError):
            continue
    return dates, values


def parse_eastmoney_long(payload: Any) -> tuple[list[str], list[float]]:
    """解析东方财富 K 线（klines 每行 "YYYY-MM-DD,close"）。

    Args:
        payload: JSON 反序列化结果。

    Returns:
        (ISO 日期列表, 收盘价列表)。
    """
    dates: list[str] = []
    values: list[float] = []
    try:
        lines = (payload.get("data") or {}).get("klines") or []
    except AttributeError:
        return dates, values
    for line in lines:
        try:
            parts = str(line).split(",")
            if len(parts) < 2:
                continue
            date = _parse_date(parts[0], "%Y-%m-%d")
            value = _as_float(parts[1])
            if date is None or value is None or value <= 0:
                continue
            dates.append(date)
            values.append(value)
        except (TypeError, ValueError, AttributeError):
            continue
    return dates, values


def fetch_long_vix() -> MacroSeries | None:
    """抓取 CBOE VIX 全历史（1990 起）日线。

    Returns:
        MacroSeries；失败返回 None。
    """
    try:
        raw = _fetch_bytes(CBOE_VIX_CSV_URL, timeout=20.0, retries=3)
        if raw is None:
            return None
        dates, values = parse_cboe_long(raw.decode("utf-8", errors="replace"))
        return _make_series("vix", dates, values, "CBOE VIX 日线")
    except Exception:  # noqa: BLE001 - 单源异常不能中断回测
        return None


def fetch_long_tnx() -> MacroSeries | None:
    """抓取 FRED DGS10（10Y 美债收益率）长历史日线。

    Returns:
        MacroSeries；失败返回 None。
    """
    try:
        # FRED 对完整 Chrome UA 会挂起到超时，实测短 UA 可稳定在 3 秒内返回
        raw = _fetch_bytes(
            FRED_LONG_URL, timeout=12.0, retries=3,
            headers={"User-Agent": SHORT_UA},
        )
        if raw is None:
            return None
        dates, values = parse_fred_long(raw.decode("utf-8", errors="replace"))
        return _make_series("tnx", dates, values, "FRED DGS10 日线")
    except Exception:  # noqa: BLE001
        return None


def fetch_long_eastmoney(key: str, secid: str) -> MacroSeries | None:
    """抓取东方财富指定品种的长历史日线。

    Args:
        key: 指标键。
        secid: 东财证券代码。

    Returns:
        MacroSeries；失败返回 None。
    """
    label = {"ndx": "东方财富 NDX 日线", "gold": "东方财富 XAU 日线",
             "silver": "东方财富 XAG 日线"}.get(key, "东方财富 日线")
    try:
        url = EASTMONEY_KLINE.format(secid=secid, limit=12000)
        raw = _fetch_bytes(url, timeout=12.0, retries=2)
        if raw is None:
            return None
        dates, values = parse_eastmoney_long(json.loads(raw.decode("utf-8")))
        return _make_series(key, dates, values, label)
    except Exception:  # noqa: BLE001
        return None


def derive_long_ratio(gold: MacroSeries | None, silver: MacroSeries | None) -> MacroSeries | None:
    """按共同交易日计算金银比 = 现货黄金 / 现货白银。

    白银为 0 / 缺值 / 结果非法的那一天直接跳过。

    Args:
        gold: 黄金长历史。
        silver: 白银长历史。

    Returns:
        金银比 MacroSeries；任一腿缺失返回 None。
    """
    if gold is None or silver is None:
        return None
    try:
        silver_by_date = dict(zip(silver.dates, silver.values))
        dates: list[str] = []
        values: list[float] = []
        for date, gold_value in zip(gold.dates, gold.values):
            try:
                silver_value = silver_by_date.get(date)
                if silver_value is None or silver_value <= 0:
                    continue
                ratio = gold_value / silver_value
                if not math.isfinite(ratio) or ratio <= 0:
                    continue
                dates.append(date)
                values.append(round(ratio, 6))
            except (TypeError, ValueError, ZeroDivisionError):
                continue
        if len(values) < 300:
            return None
        return MacroSeries(
            key="gold_silver_ratio",
            dates=dates,
            values=values,
            source="XAU / XAG 计算",
            is_snapshot=False,
            fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception:  # noqa: BLE001
        return None


def collect_raw_series() -> dict[str, MacroSeries]:
    """联网抓取 5 个原始序列并派生金银比。

    Returns:
        key -> MacroSeries；失败的指标不会出现在字典中。
    """
    from concurrent.futures import ThreadPoolExecutor

    jobs = [
        ("vix", fetch_long_vix, ()),
        ("tnx", fetch_long_tnx, ()),
        ("ndx", fetch_long_eastmoney, ("ndx", EASTMONEY_SECID["ndx"])),
        ("gold", fetch_long_eastmoney, ("gold", EASTMONEY_SECID["gold"])),
        ("silver", fetch_long_eastmoney, ("silver", EASTMONEY_SECID["silver"])),
    ]
    raw: dict[str, MacroSeries] = {}
    # 并发度压到 3：本机走 HTTP 代理，连接过多会触发 502
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(fn, *args): key for key, fn, args in jobs}
        for future, key in futures.items():
            try:
                series = future.result(timeout=45.0)
                if series is not None:
                    raw[key] = series
            except Exception:  # noqa: BLE001
                continue
    ratio = derive_long_ratio(raw.get("gold"), raw.get("silver"))
    if ratio is not None:
        raw["gold_silver_ratio"] = ratio
    return raw


# ---------------------------------------------------------------------------
# 静态快照：只保留「1996-2010 历史段」与「最近 400 交易日」两段
# ---------------------------------------------------------------------------
def _snapshot_slice(series: MacroSeries) -> MacroSeries:
    """把长序列裁剪成两段必要区间，减小快照体积。

    Args:
        series: 原始长序列。

    Returns:
        仅含历史段与最近段的新 MacroSeries。
    """
    kept_dates: list[str] = []
    kept_values: list[float] = []
    for date, value in zip(series.dates, series.values):
        if FETCH_START <= date <= HISTORY_END:
            kept_dates.append(date)
            kept_values.append(value)
    recent = [
        (date, value)
        for date, value in zip(series.dates, series.values)
        if date > HISTORY_END
    ][-RECENT_KEEP:]
    for date, value in recent:
        kept_dates.append(date)
        kept_values.append(value)
    return MacroSeries(
        key=series.key,
        dates=kept_dates,
        values=kept_values,
        source=series.source,
        is_snapshot=True,
        fetched_at=series.fetched_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


def load_snapshot() -> dict[str, MacroSeries]:
    """读取项目内置的历史快照；文件损坏时返回空字典。

    Returns:
        key -> MacroSeries。
    """
    result: dict[str, MacroSeries] = {}
    try:
        payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        if payload.get("version") != DATA_VERSION:
            return result
        for key, item in (payload.get("series") or {}).items():
            series = MacroSeries.from_dict(str(key), item)
            if series is not None:
                result[str(key)] = series
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return {}
    return result


def save_snapshot(series_map: dict[str, MacroSeries]) -> None:
    """原子写入历史快照；失败静默忽略。

    Args:
        series_map: key -> MacroSeries。
    """
    try:
        payload = {
            "version": DATA_VERSION,
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": "真实免费源长历史日线快照；历史段 1996-2010 + 最近 400 个交易日",
            "series": {key: item.to_dict() for key, item in series_map.items()},
        }
        tmp = DATA_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, DATA_PATH)
    except (OSError, ValueError, TypeError):
        return


def _snapshot_fresh() -> bool:
    """判断内置快照是否在主动刷新有效期内。

    Returns:
        新鲜返回 True。历史段本身永不变，这里仅控制是否自动重抓最近段。
    """
    try:
        payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        stamp = datetime.strptime(payload["saved_at"], "%Y-%m-%d %H:%M:%S")
        return datetime.now() - stamp < timedelta(days=SNAPSHOT_TTL_DAYS)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return False


def get_series(force: bool = False, offline: bool = False) -> dict[str, MacroSeries]:
    """取得四个核心指标的历史序列（优先内置快照，可强制联网重抓）。

    Args:
        force: True 时忽略快照，重新联网抓取并覆写。
        offline: True 时完全不发网络请求，只用内置快照。

    Returns:
        key -> MacroSeries，可能少于 4 个（降维由算法层处理）。
    """
    if not force and _snapshot_fresh():
        cached = load_snapshot()
        if all(key in cached for key in METRICS):
            return {key: cached[key] for key in METRICS}
    if offline:
        cached = load_snapshot()
        return {key: cached[key] for key in METRICS if key in cached}

    fetched = collect_raw_series()
    useful = {key: fetched[key] for key in METRICS if key in fetched}
    if not useful:
        cached = load_snapshot()
        return {key: cached[key] for key in METRICS if key in cached}

    # 抓取成功的历史段与旧快照的近期段合并，避免某源临时失败导致维度丢失
    cached = load_snapshot()
    merged: dict[str, MacroSeries] = {}
    for key in METRICS:
        if key in fetched:
            merged[key] = _snapshot_slice(fetched[key])
        elif key in cached:
            merged[key] = cached[key]
    for key, item in merged.items():
        item.is_snapshot = True
    if merged:
        save_snapshot(merged)
        return merged
    return useful


# ---------------------------------------------------------------------------
# 算法：250 日滚动百分位、欧氏距离、皮尔逊形态
# ---------------------------------------------------------------------------
def rolling_percentiles(values: Sequence[float], window: int = LOOKBACK_WINDOW) -> list[float]:
    """计算每个值在「前 window 个交易日（含当日）」中的百分位排名。

    用 bisect 维护有序窗口，单次插入/删除 O(window)，整体 O(n·window)，
    比每天重新排序快得多。并列值取中点排名，常数序列返回 0.5。

    Args:
        values: 按时间升序的收盘价序列。
        window: 滚动窗口大小。

    Returns:
        与输入等长的百分位列表，取值 [0, 1]。
    """
    result: list[float] = []
    ordered: list[float] = []
    for index, value in enumerate(values):
        try:
            if not math.isfinite(value):
                result.append(0.5)
                continue
            bisect.insort(ordered, value)
            if len(ordered) > window:
                old = values[index - window]
                pos = bisect.bisect_left(ordered, old)
                if pos < len(ordered):
                    ordered.pop(pos)
            low = bisect.bisect_left(ordered, value)
            high = bisect.bisect_right(ordered, value)
            result.append((low + high) / (2.0 * len(ordered)))
        except (TypeError, ValueError, IndexError):
            result.append(0.5)
    return result


def pearson(a: Sequence[float], b: Sequence[float]) -> float | None:
    """计算两段等长序列的皮尔逊相关系数。

    Args:
        a: 序列 A。
        b: 序列 B。

    Returns:
        [-1, 1] 的相关系数；长度不足或方差为 0 时返回 None。
    """
    n = min(len(a), len(b))
    if n < 3:
        return None
    try:
        mean_a = sum(a[:n]) / n
        mean_b = sum(b[:n]) / n
        numerator = sum((x - mean_a) * (y - mean_b) for x, y in zip(a[:n], b[:n]))
        denom_a = sum((x - mean_a) ** 2 for x in a[:n])
        denom_b = sum((y - mean_b) ** 2 for y in b[:n])
        if denom_a <= 1e-12 or denom_b <= 1e-12:
            return None
        value = numerator / math.sqrt(denom_a * denom_b)
        return max(-1.0, min(1.0, value))
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def euclidean_similarity(
    current: Sequence[float],
    historic: Sequence[float],
    weights: Sequence[float],
) -> float:
    """四维百分位状态向量的归一化欧氏相似度。

    distance = sqrt(Σ wᵢ(pᵢ - hᵢ)² / Σ wᵢ)，取值 [0, 1]；
    similarity = 1 - distance，完全一致为 1.0。

    Args:
        current: 当前状态向量。
        historic: 历史某日状态向量。
        weights: 各维度权重。

    Returns:
        [0, 1] 的状态相似度。
    """
    try:
        total_weight = sum(weights)
        if total_weight <= 0:
            return 0.5  # 全部维度权重为 0：无信息，返回中性而非虚高的 100%
        squared = sum(
            w * (c - h) ** 2
            for c, h, w in zip(current, historic, weights)
        )
        return max(0.0, min(1.0, 1.0 - math.sqrt(squared / total_weight)))
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def pattern_similarity(
    current_pattern: Sequence[Sequence[float]],
    historic_pct: Sequence[Sequence[float]],
    end_index: int,
    weights: Sequence[float],
    window: int = PATTERN_WINDOW,
) -> float:
    """比较最近 window 日「四维百分位轨迹」的形态相似度。

    对每个指标分别算皮尔逊相关系数，按权重平均后从 [-1,1] 映射到 [0,1]。

    Args:
        current_pattern: 当前形态矩阵，shape (维度数, window)。
        historic_pct: 历史百分位矩阵，shape (维度数, 历史天数)。
        end_index: 历史窗口结束位置（含）。
        weights: 各维度权重。
        window: 形态窗口长度。

    Returns:
        [0, 1] 的形态相似度；无有效维度时返回 0.5（中性）。
    """
    start = end_index - window + 1
    if start < 0:
        return 0.5
    scored: list[tuple[float, float]] = []
    for dim, (cur, weight) in enumerate(zip(current_pattern, weights)):
        try:
            segment = historic_pct[dim][start:end_index + 1]
        except IndexError:
            continue
        if len(segment) < window:
            continue
        r = pearson(cur[-window:], segment)
        if r is not None:
            scored.append((r, weight))
    if not scored:
        return 0.5
    try:
        total = sum(w for _, w in scored) or 1.0
        average = sum(r * w for r, w in scored) / total
        return max(0.0, min(1.0, (average + 1.0) / 2.0))
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.5


def align_segment(
    series_map: dict[str, MacroSeries],
    keys: Sequence[str],
    start: str,
    end: str,
) -> tuple[list[str], list[list[float]]]:
    """把多个指标按「共同交易日」对齐成一个矩阵。

    取日期交集而非前向填充，避免用未来数据或人工插值污染历史比对。

    Args:
        series_map: key -> MacroSeries。
        keys: 参与对齐的指标键顺序。
        start: 区间起点（含）。
        end: 区间终点（含）。

    Returns:
        (共同日期列表, shape=(维度数, 天数) 的取值矩阵)。
    """
    if not keys:
        return [], []
    lookups: list[dict[str, float]] = []
    day_sets: list[set[str]] = []
    for key in keys:
        series = series_map.get(key)
        if series is None:
            return [], []
        lookup = dict(zip(series.dates, series.values))
        lookups.append(lookup)
        day_sets.append({d for d in series.dates if start <= d <= end})
    common = sorted(set.intersection(*day_sets)) if day_sets else []
    matrix = [[lookup[d] for d in common] for lookup in lookups]
    return common, matrix


def _date_cn(date: str) -> str:
    """把 ISO 日期转成中文展示格式。

    Args:
        date: "YYYY-MM-DD"。

    Returns:
        "YYYY年MM月DD日"；格式异常时原样返回。
    """
    parts = date.split("-")
    if len(parts) != 3:
        return date
    return f"{parts[0]}年{parts[1]}月{parts[2]}日"


def _crisis_of(date: str) -> dict[str, str]:
    """判断某日属于哪次危机窗口。

    Args:
        date: ISO 日期。

    Returns:
        危机窗口字典；不属于任何窗口时返回空字典。
    """
    for window in CRISIS_WINDOWS:
        if window["start"] <= date <= window["end"]:
            return window
    return {}


def _unavailable(reason: str) -> dict[str, Any]:
    """构造「回测不可用」的结果，UI 会显示友好提示。

    Args:
        reason: 原因说明。

    Returns:
        结构完整的不可用 payload。
    """
    return {
        "available": False,
        "reason": reason,
        "headline": "历史回测相似度暂不可用",
        "match_date": "",
        "match_date_cn": "",
        "score": None,
        "state_score": None,
        "pattern_score": None,
        "crisis": "",
        "crisis_key": "",
        "crisis_note": "",
        "current_date": "",
        "dimensions": [],
        "dims_used": 0,
        "crisis_best": [],
        "top_matches": [],
        "search_range": f"{SEARCH_START} ~ {SEARCH_END}",
        "search_days": 0,
        "lookback_window": LOOKBACK_WINDOW,
        "pattern_window": PATTERN_WINDOW,
        "sources": {},
        "data_end": "",
        "is_snapshot": True,
        "pricing_mode": "close",
        "live_keys": [],
        "live_at": "",
        "is_demo": False,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "disclaimer": DISCLAIMER,
    }


def sliding_search(
    hist_dates: list[str],
    hist_pct: list[list[float]],
    cur_dates: list[str],
    cur_pct: list[list[float]],
    cur_values: list[float],
    keys: Sequence[str],
    sources: dict[str, str],
    is_snapshot: bool,
    pricing_mode: str = "close",
    live_keys: Sequence[str] = (),
    live_at: str = "",
) -> dict[str, Any]:
    """在历史段上滑动窗口，计算与当前状态最相似的交易日。

    Args:
        hist_dates: 历史段共同交易日。
        hist_pct: 历史四维百分位矩阵。
        cur_dates: 当前段共同交易日。
        cur_pct: 当前四维百分位矩阵。
        cur_values: 当前四个指标的原始值（实时模式下为最新价）。
        keys: 实际参与计算的指标键。
        sources: 各指标来源。
        is_snapshot: 是否使用内置快照。
        pricing_mode: ``close``（日线收盘）或 ``intraday``（实时最新价）。
        live_keys: 已用实时最新价替换末日收盘的指标键。
        live_at: 实时取数时刻，格式 ``YYYY-MM-DD HH:MM:SS``。

    Returns:
        完整回测 payload。
    """
    dims = len(keys)
    if dims < 2 or len(hist_dates) < MIN_SEARCH_INDEX + PATTERN_WINDOW or len(cur_dates) < LOOKBACK_WINDOW:
        return _unavailable("历史或当前交易日样本不足，无法进行 250 日窗口比对")

    weights = [METRIC_WEIGHTS.get(key, 1.0) for key in keys]
    current_vector = [column[-1] for column in cur_pct]
    current_pattern = [column[-PATTERN_WINDOW:] for column in cur_pct]

    # --- 第一轮：全区间逐日欧氏距离召回 ---
    candidates: list[tuple[float, int, str, list[float]]] = []
    for index, date in enumerate(hist_dates):
        try:
            if index < MIN_SEARCH_INDEX or not (SEARCH_START <= date <= SEARCH_END):
                continue
            vector = [column[index] for column in hist_pct]
            sim = euclidean_similarity(current_vector, vector, weights)
            candidates.append((sim, index, date, vector))
        except (IndexError, TypeError, ValueError):
            continue  # 某一天数据异常：跳过这一天
    if not candidates:
        return _unavailable("搜索区间内没有可比对的历史交易日")

    candidates.sort(key=lambda item: item[0], reverse=True)

    # --- 第二轮：对召回候选做 60 日形态皮尔逊精排 ---
    ranked: list[dict[str, Any]] = []
    for state_sim, index, date, vector in candidates[:CANDIDATE_POOL]:
        pattern_sim = pattern_similarity(current_pattern, hist_pct, index, weights)
        composite = STATE_WEIGHT * state_sim + PATTERN_WEIGHT * pattern_sim
        crisis = _crisis_of(date)
        ranked.append({
            "date": date,
            "date_cn": _date_cn(date),
            "score": round(composite * 100.0, 1),
            "state_score": round(state_sim * 100.0, 1),
            "pattern_score": round(pattern_sim * 100.0, 1),
            "crisis": crisis.get("label", ""),
            "crisis_key": crisis.get("key", ""),
            "vector": [round(v, 4) for v in vector],
        })
    ranked.sort(key=lambda item: item["score"], reverse=True)

    # 按最小交易日间隔去重，避免 Top 榜被同一周连续日期占满
    top: list[dict[str, Any]] = []
    used_indices: list[int] = []
    index_by_date = {d: i for i, d in enumerate(hist_dates)}
    for item in ranked:
        idx = index_by_date.get(item["date"], -1)
        if any(abs(idx - used) < MIN_GAP_DAYS for used in used_indices):
            continue
        top.append(item)
        used_indices.append(idx)
        if len(top) >= TOP_N:
            break
    if not top and ranked:
        top = ranked[:1]

    best = top[0]
    crisis = _crisis_of(best["date"])

    # 两次危机窗口各自的最佳匹配（从全部召回结果里挑，不受 Top 去重影响）
    crisis_best: list[dict[str, Any]] = []
    for window in CRISIS_WINDOWS:
        matches = [item for item in ranked if item["crisis_key"] == window["key"]]
        if matches:
            crisis_best.append({
                "key": window["key"],
                "label": window["label"],
                "note": window["note"],
                "date": matches[0]["date"],
                "date_cn": matches[0]["date_cn"],
                "score": matches[0]["score"],
                "state_score": matches[0]["state_score"],
                "pattern_score": matches[0]["pattern_score"],
            })
        else:
            crisis_best.append({
                "key": window["key"], "label": window["label"], "note": window["note"],
                "date": "", "date_cn": "--", "score": None,
                "state_score": None, "pattern_score": None,
            })

    dimensions: list[dict[str, Any]] = []
    for i, key in enumerate(keys):
        dimensions.append({
            "key": key,
            "name": METRIC_NAMES.get(key, key),
            "current_value": round(cur_values[i], 4),
            "current_pct": round(current_vector[i], 4),
            "match_pct": round(best["vector"][i], 4),
            "weight": METRIC_WEIGHTS.get(key, 1.0),
            "source": sources.get(key, "历史日线"),
            "is_live": key in set(live_keys),
        })

    current_date = cur_dates[-1] if cur_dates else ""
    if crisis:
        headline = (
            f"当前宏观环境与 {crisis['label']}期间的 {best['date_cn']} "
            f"相似度高达 {best['score']:.1f}%"
        )
    else:
        headline = f"当前宏观环境与 {best['date_cn']} 的相似度高达 {best['score']:.1f}%"

    return {
        "available": True,
        "reason": "",
        "headline": headline,
        "match_date": best["date"],
        "match_date_cn": best["date_cn"],
        "score": best["score"],
        "state_score": best["state_score"],
        "pattern_score": best["pattern_score"],
        "crisis": crisis.get("label", ""),
        "crisis_key": crisis.get("key", ""),
        "crisis_note": crisis.get("note", ""),
        "current_date": current_date,
        "current_date_cn": _date_cn(current_date),
        "dimensions": dimensions,
        "dims_used": dims,
        "crisis_best": crisis_best,
        "top_matches": [
            {k: v for k, v in item.items() if k != "vector"} for item in top
        ],
        "search_range": f"{SEARCH_START} ~ {SEARCH_END}",
        "search_days": len(candidates),
        "lookback_window": LOOKBACK_WINDOW,
        "pattern_window": PATTERN_WINDOW,
        "state_weight": STATE_WEIGHT,
        "pattern_weight": PATTERN_WEIGHT,
        "sources": sources,
        "data_end": cur_dates[-1] if cur_dates else "",
        "history_end": hist_dates[-1] if hist_dates else "",
        "is_snapshot": is_snapshot,
        "pricing_mode": pricing_mode,
        "live_keys": list(live_keys),
        "live_at": live_at,
        "is_demo": False,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "disclaimer": DISCLAIMER,
    }


def demo_backtest_payload() -> dict[str, Any]:
    """生成一份结构完整的演示结果（内置快照缺失 + 离线时用）。

    明确标注 is_demo=True，不把演示数字冒充真实回测。

    Returns:
        演示 payload。
    """
    payload = _unavailable("内置历史快照不可用，当前展示演示结果")
    payload.update({
        "available": True,
        "reason": "",
        "is_demo": True,
        "headline": "当前宏观环境与 2008年09月15日 的相似度高达 92.3%（演示）",
        "match_date": "2008-09-15",
        "match_date_cn": "2008年09月15日",
        "score": 92.3,
        "state_score": 94.1,
        "pattern_score": 88.2,
        "crisis": "2008 次贷危机",
        "crisis_key": "gfc",
        "crisis_note": CRISIS_WINDOWS[1]["note"],
        "current_date": "演示",
        "current_date_cn": "演示",
        "dimensions": [
            {"key": "vix", "name": METRIC_NAMES["vix"], "current_value": 0,
             "current_pct": 0.78, "match_pct": 0.81, "weight": 1.0, "source": "演示"},
            {"key": "tnx", "name": METRIC_NAMES["tnx"], "current_value": 0,
             "current_pct": 0.62, "match_pct": 0.58, "weight": 1.0, "source": "演示"},
            {"key": "gold_silver_ratio", "name": METRIC_NAMES["gold_silver_ratio"],
             "current_value": 0, "current_pct": 0.71, "match_pct": 0.76,
             "weight": 1.0, "source": "演示"},
            {"key": "ndx", "name": METRIC_NAMES["ndx"], "current_value": 0,
             "current_pct": 0.55, "match_pct": 0.52, "weight": 1.0, "source": "演示"},
        ],
        "dims_used": 4,
        "crisis_best": [
            {"key": "dotcom", "label": CRISIS_WINDOWS[0]["label"],
             "note": CRISIS_WINDOWS[0]["note"], "date": "2000-03-10",
             "date_cn": "2000年03月10日", "score": 84.6,
             "state_score": 86.0, "pattern_score": 81.4},
            {"key": "gfc", "label": CRISIS_WINDOWS[1]["label"],
             "note": CRISIS_WINDOWS[1]["note"], "date": "2008-09-15",
             "date_cn": "2008年09月15日", "score": 92.3,
             "state_score": 94.1, "pattern_score": 88.2},
        ],
        "top_matches": [
            {"date": "2008-09-15", "date_cn": "2008年09月15日", "score": 92.3,
             "state_score": 94.1, "pattern_score": 88.2,
             "crisis": "2008 次贷危机", "crisis_key": "gfc"},
        ],
        "search_days": 0,
        "sources": {key: "演示数据" for key in METRICS},
    })
    return payload


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
_PAYLOAD_LOCK = threading.Lock()
_PAYLOAD_CACHE: dict[str, Any] = {}
_PAYLOAD_AT = 0.0
_PAYLOAD_TTL = 1800.0
# 盘中模式的独立短缓存：行情每 15~30 秒刷新一次，需要用「实时价签名」做键，
# 否则同一份行情在多次快照请求中会被重复滑动搜索。
_LIVE_CACHE: dict[str, Any] = {}
_LIVE_CACHE_SIG = ""
_LIVE_CACHE_AT = 0.0
_LIVE_TTL = 45.0


def _live_signature(live_values: Mapping[str, Any] | None) -> str:
    """把实时价字典序列化成稳定的缓存签名。

    Args:
        live_values: key -> 最新价。

    Returns:
        排序后的 ``key=value`` 串；无有效值时返回空串。
    """
    if not live_values:
        return ""
    parts: list[str] = []
    for key in sorted(live_values):
        try:
            number = float(live_values[key])
            if math.isfinite(number):
                parts.append(f"{key}={number:.6f}")
        except (TypeError, ValueError, OverflowError):
            continue
    return "|".join(parts)


def build_backtest_payload(
    force: bool = False,
    offline: bool = False,
    series_map: dict[str, MacroSeries] | None = None,
    live_values: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建完整的回测相似度结果（看板 / CLI / tkinter 共用）。

    全流程被 try-except 包裹：任何一步异常都返回结构完整的降级结果，
    绝不让异常冒泡到界面线程。

    盘中模式：传入 ``live_values``（如 ``{"vix": 32.4, ...}``）后，当前段
    最后一个交易日的收盘价会被「实时最新价」替换，再重算 250 日百分位与
    滑动相似度；因此 VIX 突然拉升时相似度 / 综合评分会随之实时变动。
    历史段（1996—2010）永远保持日线收盘口径，不受污染。

    Args:
        force: True 时强制联网重抓长历史并忽略内存缓存。
        offline: True 时不发网络请求（只用内置快照）。
        series_map: 直接注入序列（单元测试用），跳过抓取与快照。
        live_values: 盘中实时最新价 key -> 数值；None 表示沿用日线收盘。

    Returns:
        可直接 JSON 序列化的结果字典，含 ``pricing_mode`` / ``live_keys``。
    """
    global _PAYLOAD_AT, _PAYLOAD_CACHE, _LIVE_CACHE, _LIVE_CACHE_SIG, _LIVE_CACHE_AT
    sig = _live_signature(live_values)
    now = time.monotonic()
    with _PAYLOAD_LOCK:
        if sig:
            if (not force and series_map is None and _LIVE_CACHE
                    and _LIVE_CACHE_SIG == sig and now - _LIVE_CACHE_AT < _LIVE_TTL):
                return dict(_LIVE_CACHE)
        elif (not force and series_map is None and _PAYLOAD_CACHE
              and now - _PAYLOAD_AT < _PAYLOAD_TTL):
            return dict(_PAYLOAD_CACHE)

    live_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        data = series_map if series_map is not None else get_series(force=force, offline=offline)
        keys = [key for key in METRICS if key in data and data[key].points >= 300]
        if len(keys) < 2:
            # 数据不足时绝不给出带百分比的「演示」结论，避免被误读为真实回测
            result = _unavailable("四个核心指标中可用维度不足 2 个，无法进行相似度比对")
        else:
            sources = {key: data[key].source for key in keys}
            is_snapshot = any(data[key].is_snapshot for key in keys)

            # 两段独立对齐：历史段 1996-2010（含 1998 前的 warm-up），
            # 当前段 = 快照中 HISTORY_END 之后的所有交易日。
            hist_dates, hist_matrix = align_segment(data, keys, FETCH_START, HISTORY_END)
            cur_dates, cur_matrix = align_segment(data, keys, "2011-01-01", "2999-12-31")
            if len(cur_dates) < LOOKBACK_WINDOW + PATTERN_WINDOW:
                # 静态快照只留了最近 400 天，这里放宽下界但仍要求完整 250 日窗口
                if len(cur_dates) < LOOKBACK_WINDOW:
                    result = _unavailable("最近交易日样本不足 250 天，无法归一化当前状态")
                    with _PAYLOAD_LOCK:
                        if sig:
                            _LIVE_CACHE, _LIVE_CACHE_SIG, _LIVE_CACHE_AT = dict(result), sig, time.monotonic()
                        else:
                            _PAYLOAD_CACHE, _PAYLOAD_AT = dict(result), time.monotonic()
                    return result

            # --- 盘中：用实时最新价替换当前段末日收盘（只动当前段，不动历史段） ---
            live_keys: list[str] = []
            for index, key in enumerate(keys):
                raw = None if not live_values else live_values.get(key)
                try:
                    number = float(raw)
                    if math.isfinite(number) and number > 0:
                        cur_matrix[index][-1] = number
                        live_keys.append(key)
                        sources[key] = "实时最新价"
                except (TypeError, ValueError, OverflowError):
                    continue
            pricing_mode = "intraday" if live_keys else "close"
            if live_keys:
                cur_dates[-1] = datetime.now().strftime("%Y-%m-%d")

            hist_pct = [rolling_percentiles(column, LOOKBACK_WINDOW) for column in hist_matrix]
            cur_pct = [rolling_percentiles(column, LOOKBACK_WINDOW) for column in cur_matrix]
            cur_values = [column[-1] for column in cur_matrix]
            result = sliding_search(
                hist_dates, hist_pct, cur_dates, cur_pct, cur_values,
                keys, sources, is_snapshot,
                pricing_mode=pricing_mode, live_keys=live_keys,
                live_at=live_at if live_keys else "",
            )
    except Exception as exc:  # noqa: BLE001 - 回测任何异常都不能影响看板
        result = _unavailable(f"回测计算异常：{type(exc).__name__}: {exc}")

    with _PAYLOAD_LOCK:
        if sig:
            _LIVE_CACHE, _LIVE_CACHE_SIG, _LIVE_CACHE_AT = dict(result), sig, time.monotonic()
        else:
            _PAYLOAD_CACHE, _PAYLOAD_AT = dict(result), time.monotonic()
    return result


def backtest_summary(offline: bool = False) -> list[str]:
    """返回命令行 --backtest 使用的可读摘要。

    Args:
        offline: True 时不联网。

    Returns:
        摘要文本行列表。
    """
    payload = build_backtest_payload(offline=offline)
    if not payload.get("available"):
        return [f"回测不可用：{payload.get('reason', '未知原因')}"]
    lines = [
        f"结论  {payload['headline']}",
        f"口径  {payload['dims_used']}/4 维 · {payload['lookback_window']} 日百分位 "
        f"· 状态欧氏 {payload['state_score']}% / 形态皮尔逊 {payload['pattern_score']}%",
        f"当前  {payload.get('current_date', '--')}  |  搜索 {payload['search_range']} "
        f"共 {payload['search_days']} 个交易日  |  {'内置快照' if payload['is_snapshot'] else '实时抓取'}",
        "-" * 88,
        f"{'指标':<20}{'当前值':>14}{'当前百分位':>14}{'匹配日百分位':>16}  来源",
    ]
    for dim in payload["dimensions"]:
        lines.append(
            f"{dim['name']:<20}{dim['current_value']:>14.4f}"
            f"{dim['current_pct'] * 100:>13.1f}%{dim['match_pct'] * 100:>15.1f}%  {dim['source']}"
        )
    lines.append("-" * 88)
    for item in payload["crisis_best"]:
        score = "--" if item["score"] is None else f"{item['score']:.1f}%"
        lines.append(f"{item['label']:<20} 最相似 {item['date_cn']}  {score}")
    for i, item in enumerate(payload["top_matches"], 1):
        lines.append(
            f"Top{i}  {item['date']}  {item['score']:>5.1f}%  "
            f"(状态 {item['state_score']:.1f}% / 形态 {item['pattern_score']:.1f}%)  {item['crisis']}"
        )
    lines.append("-" * 88)
    lines.append(payload["disclaimer"])
    return lines
