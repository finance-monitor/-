# -*- coding: utf-8 -*-
"""历史走势数据层：近 180 天日收盘价 + 卡片内嵌 Sparkline 折线图。

设计要点:
    1. 数据源优先用 yfinance（period="6mo", interval="1d"）；网络不通时
       自动降级到东方财富 K 线 / CBOE / FRED / 美国财政部 / 币安 klines
       等免费官方源，全部失败才生成「模拟」序列，来源在 UI 如实标注。
    2. 金银比没有直接接口，由黄金与白银的历史序列按日期对齐逐日相除生成。
    3. 每一层都有 try-except：单行坏数据（空值 / NaN / 非法日期）直接跳过
       那一天，单个指标失败不影响其它指标，绘图失败不影响数字卡片。
    4. 历史日线一天只变一次，用磁盘缓存 + 6 小时 TTL，避免 5 分钟一次的
       行情刷新反复拉取 180 天数据；缓存损坏或网络失败时沿用旧数据。
    5. 折线图由 matplotlib（Agg 后端）生成透明背景 PNG，转 base64 data URI；
       matplotlib 缺失时退化为纯标准库生成的 SVG（同样 base64 编码）。

颜色遵循中国市场惯例：区间上涨用红线，下跌用绿线。
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from market_data import (
    BINANCE_BASES,
    BY_KEY,
    CBOE_VIX_CSV_URL,
    FRED_DGS10_URL,
    INDICATORS,
    Indicator,
    TREASURY_CSV_PATH,
    USER_AGENT,
    _as_float,
    _http_bytes,
    _run_with_timeout,
    _ssl_context,
)

HISTORY_DAYS = 180                 # 用户要求：过去 6 个月 ≈ 180 个自然日
MAX_POINTS = 180                  # 最多保留的点数
MIN_POINTS = 8                    # 少于该点数认为数据不足，继续尝试下一个源
CACHE_TTL_HOURS = 6.0             # 历史日线缓存有效期
CACHE_PATH = Path(__file__).resolve().parent / "history_cache.json"
CACHE_VERSION = 1

# 语义色 -> 实际线条颜色。取中间亮度，浅色/深色主题下都能看清。
LINE_COLORS: dict[str, str] = {
    "red": "#e5484d",       # 区间上涨
    "green": "#12a37a",     # 区间下跌
    "neutral": "#8590a2",   # 持平
}

# 每个指标的降级链配置；derived 指标（金银比）不在此表内。
# yfinance 代码 / 东方财富 secid / Yahoo chart 代码 / 其它官方源标记
HISTORY_SOURCES: dict[str, dict[str, str]] = {
    "dxy": {"yfinance": "DX-Y.NYB", "eastmoney": "100.UDI", "yahoo": "DX-Y.NYB"},
    "tnx": {"yfinance": "^TNX", "fred": "DGS10", "treasury": "10 Yr", "yahoo": "^TNX"},
    "vix": {"yfinance": "^VIX", "cboe": "VIX_History.csv", "yahoo": "^VIX"},
    "ndx": {"yfinance": "^NDX", "eastmoney": "100.NDX", "yahoo": "^NDX"},
    "gold": {"yfinance": "GC=F", "eastmoney": "101.GC00Y", "yahoo": "GC=F"},
    "silver": {"yfinance": "SI=F", "eastmoney": "101.SI00Y", "yahoo": "SI=F"},
    "btc": {"yfinance": "BTC-USD", "binance": "BTCUSDT", "yahoo": "BTC-USD"},
}

EASTMONEY_KLINE = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3&fields2=f51,f53"
    "&klt=101&fqt=1&beg=0&end=20500101&lmt={limit}"
)
BINANCE_KLINES = "/api/v3/klines?symbol=BTCUSDT&interval=1d&limit={limit}"


@dataclass
class HistorySeries:
    """一个指标的历史日线序列。

    Args:
        key: 指标键。
        dates: ISO 日期字符串列表，与 values 一一对应。
        values: 每日收盘价（已换算为显示单位）。
        source: 数据来源名称，会显示在卡片上。
        is_mock: 是否为模拟序列。
        fetched_at: 抓取完成时间（ISO 字符串）。
    """

    key: str
    dates: list[str] = field(default_factory=list)
    values: list[float] = field(default_factory=list)
    source: str = "模拟"
    is_mock: bool = True
    fetched_at: str = ""

    @property
    def points(self) -> int:
        """返回有效数据点个数。"""
        return len(self.values)

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典。"""
        return {
            "dates": self.dates,
            "values": self.values,
            "source": self.source,
            "is_mock": self.is_mock,
            "fetched_at": self.fetched_at,
        }

    @classmethod
    def from_dict(cls, key: str, payload: Any) -> "HistorySeries | None":
        """从缓存字典还原序列，坏数据返回 None。

        Args:
            key: 指标键。
            payload: 缓存中的字典。

        Returns:
            HistorySeries；结构异常时返回 None。
        """
        try:
            dates = list(payload["dates"])
            values = [_as_float(v) for v in payload["values"]]
            # 逐日校验：任何一天的数据不合法就跳过那一天，不让整条序列失效
            pairs = [
                (str(d), v)
                for d, v in zip(dates, values)
                if v is not None and math.isfinite(v) and v > 0
            ]
            if len(pairs) < MIN_POINTS:
                return None
            return cls(
                key=key,
                dates=[d for d, _ in pairs],
                values=[v for _, v in pairs],
                source=str(payload.get("source", "缓存")),
                is_mock=bool(payload.get("is_mock", False)),
                fetched_at=str(payload.get("fetched_at", "")),
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            return None


# ---------------------------------------------------------------------------
# 通用工具：字节请求、日期解析、窗口裁剪
# ---------------------------------------------------------------------------
def _get_bytes_retry(
    url: str,
    timeout: float = 10.0,
    retries: int = 2,
    headers: dict[str, str] | None = None,
) -> bytes | None:
    """带重试的 GET，任何失败都返回 None 而不是抛异常。

    Args:
        url: 完整 URL。
        timeout: 单次超时秒数。
        retries: 尝试次数。
        headers: 自定义请求头。

    Returns:
        响应体；全部失败返回 None。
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


def _parse_date(text: str, fmt: str) -> str | None:
    """把各种来源的日期统一成 ISO 格式。

    Args:
        text: 原始日期字符串。
        fmt: strptime 格式。

    Returns:
        "YYYY-MM-DD"；无法解析返回 None（调用方会跳过这一天）。
    """
    try:
        return datetime.strptime(text.strip(), fmt).strftime("%Y-%m-%d")
    except (ValueError, AttributeError, TypeError):
        return None


def _clip_window(dates: list[str], values: list[float]) -> tuple[list[str], list[float]]:
    """裁剪到最近 180 个自然日，并丢弃非法点。

    逐点独立校验：某一天的数据异常只跳过当天，其余日期照常保留。

    Args:
        dates: ISO 日期列表。
        values: 收盘价列表。

    Returns:
        (裁剪后的日期, 裁剪后的数值)，按日期升序。
    """
    cutoff = (datetime.now() - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    pairs: list[tuple[str, float]] = []
    for raw_date, raw_value in zip(dates, values):
        try:
            value = _as_float(raw_value)
            date = _parse_date(str(raw_date), "%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        if date is None or value is None or not math.isfinite(value) or value <= 0:
            continue
        if date < cutoff:
            continue
        pairs.append((date, value))
    # 同一天重复出现时保留最后一条，并按日期升序排列
    merged: dict[str, float] = {}
    for date, value in pairs:
        merged[date] = value
    ordered = sorted(merged.items())[-MAX_POINTS:]
    return [d for d, _ in ordered], [v for _, v in ordered]


def _series(key: str, dates: list[Any], values: list[Any], source: str) -> HistorySeries | None:
    """把解析结果整理成 HistorySeries，点数不足返回 None。

    Args:
        key: 指标键。
        dates: 原始日期列表。
        values: 原始收盘价列表。
        source: 来源名称。

    Returns:
        HistorySeries 或 None。
    """
    clean_dates, clean_values = _clip_window([str(d) for d in dates], values)
    if len(clean_values) < MIN_POINTS:
        return None
    return HistorySeries(
        key=key,
        dates=clean_dates,
        values=clean_values,
        source=source,
        is_mock=False,
        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


# ---------------------------------------------------------------------------
# 数据源 1：yfinance（用户指定的首选）
# ---------------------------------------------------------------------------
_HIST_YF_LOCK = threading.Lock()
_HIST_YF_BLOCKED_UNTIL = 0.0
HIST_YF_BLOCK_SECONDS = 600.0


def _hist_yf_blocked() -> bool:
    """判断历史抓取的 yfinance 是否处于熔断期。"""
    with _HIST_YF_LOCK:
        return time.monotonic() < _HIST_YF_BLOCKED_UNTIL


def _block_hist_yfinance(seconds: float = HIST_YF_BLOCK_SECONDS) -> None:
    """熔断 yfinance 历史请求，避免反复占用代理连接。"""
    global _HIST_YF_BLOCKED_UNTIL
    with _HIST_YF_LOCK:
        _HIST_YF_BLOCKED_UNTIL = max(_HIST_YF_BLOCKED_UNTIL, time.monotonic() + seconds)


def _yf_history(symbol: str, scale: float) -> tuple[list[str], list[float]]:
    """用 yfinance 拉取近 6 个月日收盘价。

    Args:
        symbol: Yahoo 代码。
        scale: 显示值换算系数（^TNX 为 0.1）。

    Returns:
        (ISO 日期列表, 收盘价列表)。

    Raises:
        ValueError: 返回数据为空。
        ImportError: 未安装 yfinance。
    """
    import yfinance as yf

    frame = yf.Ticker(symbol).history(period="6mo", interval="1d", auto_adjust=False)
    dates: list[str] = []
    values: list[float] = []
    for stamp, close in frame["Close"].items():
        try:
            value = _as_float(close)
            if value is None or not math.isfinite(value) or value <= 0:
                continue  # 当天停牌 / 空值：跳过这一天
            dates.append(stamp.strftime("%Y-%m-%d"))
            values.append(value * scale)
        except (AttributeError, TypeError, ValueError):
            continue
    if len(values) < MIN_POINTS:
        raise ValueError(f"yfinance 历史数据不足: {symbol}")
    return dates, values


def _hist_yfinance_available(offline: bool) -> bool:
    """串行预检一次 Yahoo 连通性，失败则熔断本轮所有 yfinance 历史请求。

    只发一个 ^VIX 请求，避免 7 个指标各起一个 curl 连接把本机 HTTP
    代理隧道占满（该环境下会报 CONNECT tunnel failed 502）。

    Args:
        offline: 离线模式直接返回 False。

    Returns:
        True 表示本轮允许使用 yfinance。
    """
    if offline or _hist_yf_blocked():
        return False
    try:
        import yfinance  # noqa: F401
    except ImportError:
        _block_hist_yfinance()
        return False
    probe = _run_with_timeout(lambda: _yf_history("^VIX", 1.0), 9.0)
    if probe is None or len(probe[1]) < MIN_POINTS:
        _block_hist_yfinance()
        return False
    return True


def fetch_yfinance_history(ind: Indicator, allow: bool = True) -> HistorySeries | None:
    """用 yfinance 拉取单个指标的 180 天日线。

    Args:
        ind: 指标定义。
        allow: 预检结果为 False 时跳过，避免重复发起不可达请求。

    Returns:
        HistorySeries；未安装/超时/数据不足时返回 None。
    """
    config = HISTORY_SOURCES.get(ind.key, {})
    symbol = config.get("yfinance")
    if not allow or not symbol or _hist_yf_blocked():
        return None
    try:
        result = _run_with_timeout(
            lambda: _yf_history(symbol, ind.yahoo_scale), 10.0
        )
        if result is None:
            return None
        return _series(ind.key, result[0], result[1], "yfinance 日线")
    except Exception:  # noqa: BLE001 - 第三方库任何异常都视为该源失败
        return None


# ---------------------------------------------------------------------------
# 数据源 2：东方财富历史 K 线（DXY / 纳指100 / 黄金 / 白银）
# ---------------------------------------------------------------------------
def parse_eastmoney_kline(payload: Any) -> tuple[list[str], list[float]]:
    """解析东方财富 K 线响应，逐行跳过坏数据。

    klines 每行形如 "2026-11-27,104.04"（fields2=f51,f53）。

    Args:
        payload: JSON 反序列化后的字典。

    Returns:
        (日期列表, 收盘价列表)。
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
            continue  # 某天数据异常：跳过这一天
    return dates, values


def fetch_eastmoney_history(ind: Indicator) -> HistorySeries | None:
    """从东方财富免费 K 线接口拉取日线。

    Args:
        ind: 指标定义。

    Returns:
        HistorySeries 或 None。
    """
    secid = HISTORY_SOURCES.get(ind.key, {}).get("eastmoney")
    if not secid:
        return None
    try:
        url = EASTMONEY_KLINE.format(secid=secid, limit=MAX_POINTS + 20)
        raw = _get_bytes_retry(url, timeout=8.0, retries=2)
        if raw is None:
            return None
        dates, values = parse_eastmoney_kline(json.loads(raw.decode("utf-8")))
        return _series(ind.key, dates, values, "东方财富 日线")
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 数据源 3：官方日频 CSV（CBOE VIX / FRED 10Y / 美国财政部 10Y）
# ---------------------------------------------------------------------------
def parse_cboe_history(text: str) -> tuple[list[str], list[float]]:
    """解析 CBOE VIX 历史 CSV（DATE,OPEN,HIGH,LOW,CLOSE）。

    Args:
        text: CSV 全文。

    Returns:
        (日期列表, 收盘价列表)；逐行跳过坏数据。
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


def parse_fred_history(text: str) -> tuple[list[str], list[float]]:
    """解析 FRED DGS10 CSV（observation_date,DGS10，缺失值为 "."）。

    Args:
        text: CSV 全文。

    Returns:
        (日期列表, 收益率列表)。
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
                continue
            dates.append(date)
            values.append(value)
        except (TypeError, ValueError, AttributeError):
            continue
    return dates, values


def parse_treasury_history(text: str) -> tuple[list[str], list[float]]:
    """解析美国财政部收益率曲线 CSV 的 "10 Yr" 列。

    Args:
        text: CSV 全文（列名带引号、日期倒序）。

    Returns:
        (日期列表, 收益率列表)。
    """
    import csv

    dates: list[str] = []
    values: list[float] = []
    try:
        reader = csv.reader(io.StringIO(text))
        header = next(reader)
        index = next((i for i, col in enumerate(header) if "10 Yr" in col), None)
        if index is None:
            return dates, values
        for row in reader:
            try:
                if len(row) <= index:
                    continue
                date = _parse_date(row[0], "%m/%d/%Y")
                value = _as_float(row[index])
                if date is None or value is None or value <= 0:
                    continue
                dates.append(date)
                values.append(value)
            except (TypeError, ValueError, AttributeError):
                continue
    except (StopIteration, csv.Error):
        return [], []
    return dates, values


def fetch_cboe_history(ind: Indicator) -> HistorySeries | None:
    """从 CBOE 官方 VIX 历史 CSV 拉取 180 天日线。

    Args:
        ind: 指标定义。

    Returns:
        HistorySeries 或 None。
    """
    if ind.key != "vix":
        return None
    try:
        raw = _get_bytes_retry(CBOE_VIX_CSV_URL, timeout=18.0, retries=3)
        if raw is None:
            return None
        dates, values = parse_cboe_history(raw.decode("utf-8", errors="replace"))
        return _series(ind.key, dates, values, "CBOE 日线")
    except Exception:  # noqa: BLE001
        return None


def fetch_fred_history(ind: Indicator) -> HistorySeries | None:
    """从 FRED 官方 DGS10 序列拉取 180 天日线。

    Args:
        ind: 指标定义。

    Returns:
        HistorySeries 或 None。
    """
    if ind.key != "tnx":
        return None
    try:
        start = (datetime.now() - timedelta(days=HISTORY_DAYS + 10)).strftime("%Y-%m-%d")
        raw = _get_bytes_retry(f"{FRED_DGS10_URL}&cosd={start}", timeout=12.0, retries=3)
        if raw is None:
            return None
        dates, values = parse_fred_history(raw.decode("utf-8", errors="replace"))
        return _series(ind.key, dates, values, "FRED 日线")
    except Exception:  # noqa: BLE001
        return None


def fetch_treasury_history(ind: Indicator) -> HistorySeries | None:
    """从美国财政部官方日频曲线拉取 180 天 10Y 收益率。

    跨年时同时读取上一年，保证窗口完整。

    Args:
        ind: 指标定义。

    Returns:
        HistorySeries 或 None。
    """
    if ind.key != "tnx":
        return None
    dates: list[str] = []
    values: list[float] = []
    try:
        year = datetime.now().year
        for y in (year, year - 1):
            url = TREASURY_CSV_PATH.format(year=y)
            raw = _get_bytes_retry(url, timeout=12.0, retries=2)
            if raw is None:
                continue
            d, v = parse_treasury_history(raw.decode("utf-8", errors="replace"))
            dates.extend(d)
            values.extend(v)
        return _series(ind.key, dates, values, "美国财政部 日线")
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 数据源 4：币安公开 K 线（BTC，无需密钥）
# ---------------------------------------------------------------------------
def parse_binance_klines(payload: Any) -> tuple[list[str], list[float]]:
    """解析币安 klines 响应，取每日收盘价（第 5 列）。

    Args:
        payload: JSON 数组，每行 [openTime, open, high, low, close, ...]。

    Returns:
        (日期列表, 收盘价列表)；逐行跳过坏数据。
    """
    dates: list[str] = []
    values: list[float] = []
    if not isinstance(payload, list):
        return dates, values
    for row in payload:
        try:
            if not isinstance(row, list) or len(row) < 5:
                continue
            stamp = datetime.fromtimestamp(float(row[0]) / 1000.0)
            value = _as_float(row[4])
            if value is None or value <= 0:
                continue
            dates.append(stamp.strftime("%Y-%m-%d"))
            values.append(value)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    return dates, values


def fetch_binance_history(ind: Indicator) -> HistorySeries | None:
    """用币安公开 K 线接口拉取 BTC 180 天日线。

    Args:
        ind: 指标定义。

    Returns:
        HistorySeries 或 None。
    """
    if ind.key != "btc":
        return None
    for base, label in BINANCE_BASES:
        try:
            url = base + BINANCE_KLINES.format(limit=MAX_POINTS)
            raw = _get_bytes_retry(url, timeout=9.0, retries=2)
            if raw is None:
                continue
            dates, values = parse_binance_klines(json.loads(raw.decode("utf-8")))
            series = _series(ind.key, dates, values, f"{label} 日线")
            if series is not None:
                return series
        except Exception:  # noqa: BLE001
            continue
    return None


# ---------------------------------------------------------------------------
# 数据源 5：Yahoo v8 chart（通用兜底，与 yfinance 同一数据源但更轻量）
# ---------------------------------------------------------------------------
def fetch_yahoo_chart_history(ind: Indicator) -> HistorySeries | None:
    """用 Yahoo v8 chart 接口拉取 6 个月日线。

    Args:
        ind: 指标定义。

    Returns:
        HistorySeries 或 None。
    """
    symbol = HISTORY_SOURCES.get(ind.key, {}).get("yahoo")
    if not symbol:
        return None
    from urllib.parse import quote

    try:
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{quote(symbol, safe='')}?interval=1d&range=6mo"
        )
        raw = _get_bytes_retry(url, timeout=7.0, retries=1)
        if raw is None:
            return None
        result = ((json.loads(raw.decode("utf-8")).get("chart") or {}).get("result") or [])
        if not result:
            return None
        stamps = result[0].get("timestamp") or []
        closes = ((result[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        dates: list[str] = []
        values: list[float] = []
        for stamp, close in zip(stamps, closes):
            try:
                value = _as_float(close)
                if value is None or value <= 0:
                    continue  # 当天无收盘：跳过
                dates.append(datetime.fromtimestamp(float(stamp)).strftime("%Y-%m-%d"))
                values.append(value * ind.yahoo_scale)
            except (TypeError, ValueError, OverflowError, OSError):
                continue
        return _series(ind.key, dates, values, "Yahoo 日线")
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 模拟兜底 + 金银比衍生
# ---------------------------------------------------------------------------
def mock_history(ind: Indicator) -> HistorySeries:
    """生成 180 天的有界随机游走序列（明确标注为模拟）。

    Args:
        ind: 指标定义（用 mock_anchor / mock_vol 控制形态）。

    Returns:
        is_mock=True 的 HistorySeries。
    """
    rng = random.Random(1800 + sum(ord(ch) for ch in ind.key))
    anchor = ind.mock_anchor
    value = anchor * 0.94
    dates: list[str] = []
    values: list[float] = []
    today = datetime.now()
    # 用自然日近似交易日，保证 180 天窗口内有连续可画的线
    for offset in range(HISTORY_DAYS, 0, -1):
        date = today - timedelta(days=offset)
        if date.weekday() >= 5:
            continue
        shock = rng.gauss(0.0, ind.mock_vol)
        pull = (anchor - value) / anchor * 0.05
        value = min(max(value * (1.0 + shock + pull), anchor * 0.55), anchor * 1.55)
        dates.append(date.strftime("%Y-%m-%d"))
        values.append(round(value, 6))
    return HistorySeries(
        key=ind.key,
        dates=dates,
        values=values,
        source="模拟走势",
        is_mock=True,
        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


def derive_ratio_history(
    gold: HistorySeries | None,
    silver: HistorySeries | None,
) -> HistorySeries:
    """由黄金 / 白银历史序列逐日计算金银比。

    按共同交易日对齐（取日期交集）；白银为 0、缺值或结果非法的那一天
    直接跳过，不让单日异常影响整条曲线。

    Args:
        gold: 黄金历史序列。
        silver: 白银历史序列。

    Returns:
        金银比 HistorySeries；任一腿为模拟时整体标注为模拟。
    """
    if gold is None or silver is None:
        return mock_history(BY_KEY["gold_silver_ratio"])
    silver_by_date = dict(zip(silver.dates, silver.values))
    dates: list[str] = []
    values: list[float] = []
    for date, gold_value in zip(gold.dates, gold.values):
        try:
            silver_value = silver_by_date.get(date)
            if silver_value is None or silver_value <= 0:
                continue  # 当天缺白银数据：跳过这一天
            ratio = gold_value / silver_value
            if not math.isfinite(ratio) or ratio <= 0:
                continue
            dates.append(date)
            values.append(round(ratio, 6))
        except (TypeError, ValueError, ZeroDivisionError):
            continue
    # gold / silver 各自已经过 MIN_POINTS 校验；日期交集可能变小，
    # 只要还能连成线（>= 2 点）就用真实计算值，不必退回模拟。
    if len(values) < 2:
        return mock_history(BY_KEY["gold_silver_ratio"])
    return HistorySeries(
        key="gold_silver_ratio",
        dates=dates,
        values=values,
        source="金/银 计算" if not (gold.is_mock or silver.is_mock) else "模拟走势",
        is_mock=bool(gold.is_mock or silver.is_mock),
        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


# 每个指标的抓取链，按顺序尝试，命中第一个有效结果即停止。
HISTORY_PROVIDERS: tuple[Callable[[Indicator], HistorySeries | None], ...] = (
    fetch_eastmoney_history,
    fetch_treasury_history,
    fetch_fred_history,
    fetch_cboe_history,
    fetch_binance_history,
    fetch_yahoo_chart_history,
)


def fetch_one_history(ind: Indicator, allow_yfinance: bool, offline: bool) -> HistorySeries:
    """抓取单个指标的 180 天日线，全部失败时回退到模拟序列。

    Args:
        ind: 指标定义。
        allow_yfinance: 是否允许尝试 yfinance（预检结果）。
        offline: 为 True 时跳过所有网络请求。

    Returns:
        一定返回非 None 的 HistorySeries。
    """
    if not offline:
        try:
            quote = fetch_yfinance_history(ind, allow_yfinance)
            if quote is not None:
                return quote
        except Exception:  # noqa: BLE001
            pass
        for provider in HISTORY_PROVIDERS:
            try:
                series = provider(ind)
            except Exception:  # noqa: BLE001 - 单个源异常不能中断看板
                series = None
            if series is not None:
                return series
    return mock_history(ind)


# ---------------------------------------------------------------------------
# 磁盘缓存
# ---------------------------------------------------------------------------
def _cache_fresh(series: HistorySeries) -> bool:
    """判断缓存是否仍在有效期内。

    Args:
        series: 缓存中的序列。

    Returns:
        新鲜且点数充足返回 True。
    """
    if series.points < MIN_POINTS:
        return False
    try:
        stamp = datetime.strptime(series.fetched_at, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return False
    return datetime.now() - stamp < timedelta(hours=CACHE_TTL_HOURS)


def load_cache() -> dict[str, HistorySeries]:
    """读取磁盘缓存；文件不存在或损坏时返回空字典。

    Returns:
        key -> HistorySeries。
    """
    result: dict[str, HistorySeries] = {}
    try:
        payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if payload.get("version") != CACHE_VERSION:
            return result
        for key, item in (payload.get("series") or {}).items():
            series = HistorySeries.from_dict(str(key), item)
            if series is not None:
                result[str(key)] = series
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    return result


def save_cache(series_map: dict[str, HistorySeries]) -> None:
    """原子写入磁盘缓存；任何失败都静默忽略。

    Args:
        series_map: key -> HistorySeries。
    """
    try:
        payload = {
            "version": CACHE_VERSION,
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "series": {key: item.to_dict() for key, item in series_map.items()},
        }
        tmp = CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CACHE_PATH)
    except (OSError, ValueError, TypeError):
        return


# ---------------------------------------------------------------------------
# Sparkline 绘图：matplotlib 生成透明 PNG（缺失时降级为 SVG）
# ---------------------------------------------------------------------------
_MPL_LOCK = threading.Lock()


def trend_tone(values: list[float]) -> str:
    """按 180 天区间首尾涨跌决定线色：涨红、跌绿、平灰。

    Args:
        values: 收盘价序列。

    Returns:
        语义色名 red / green / neutral。
    """
    if len(values) < 2:
        return "neutral"
    first, last = values[0], values[-1]
    if not (math.isfinite(first) and math.isfinite(last)) or first == 0:
        return "neutral"
    delta = (last / first - 1.0) * 100.0
    if delta > 0.05:
        return "red"
    if delta < -0.05:
        return "green"
    return "neutral"


def trend_change_pct(values: list[float]) -> float | None:
    """计算区间涨跌幅百分比。

    Args:
        values: 收盘价序列。

    Returns:
        百分比；数据不足返回 None。
    """
    if len(values) < 2 or not values[0]:
        return None
    return (values[-1] / values[0] - 1.0) * 100.0


def _png_sparkline(values: list[float], color: str) -> str | None:
    """用 matplotlib 绘制透明背景的 Sparkline PNG。

    Args:
        values: 收盘价序列。
        color: 线条颜色（十六进制）。

    Returns:
        "data:image/png;base64,..."；绘图失败返回 None。
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        from matplotlib import pyplot as plt
    except (ImportError, OSError):
        return None
    # matplotlib 的 pyplot 不是线程安全的，历史刷新与页面请求可能并发
    with _MPL_LOCK:
        fig = None
        try:
            clean = [v for v in values if v is not None and math.isfinite(v)]
            if len(clean) < 2:
                return None
            low, high = min(clean), max(clean)
            span = high - low
            if span <= 0:
                span = abs(high) or 1.0
            ys = [0.10 + (v - low) / span * 0.80 for v in clean]
            n = len(ys)
            xs = list(range(n))

            fig = plt.figure(figsize=(2.6, 0.50), dpi=100, facecolor="none")
            ax = fig.add_axes([0, 0, 1, 1])
            ax.set_xlim(0, max(1, n - 1))
            ax.set_ylim(0, 1)
            ax.axis("off")
            ax.fill_between(xs, 0.02, ys, color=color, alpha=0.16, linewidth=0)
            ax.plot(xs, ys, color=color, linewidth=1.7, solid_capstyle="round", alpha=0.92)
            ax.scatter([xs[-1]], [ys[-1]], s=13, color=color, alpha=0.95, zorder=3, edgecolors="none")
            buffer = io.BytesIO()
            fig.savefig(
                buffer, format="png", dpi=100, transparent=True,
                facecolor="none", edgecolor="none", pad_inches=0,
            )
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            return "data:image/png;base64," + encoded
        except Exception:  # noqa: BLE001 - 绘图失败只影响这一张小图
            return None
        finally:
            if fig is not None:
                try:
                    plt.close(fig)
                except Exception:  # noqa: BLE001
                    pass


def _svg_sparkline(values: list[float], color: str) -> str | None:
    """纯标准库生成 Sparkline SVG（matplotlib 不可用时的降级）。

    输出用 base64 编码，避免 SVG 里的特殊字符破坏 HTML 属性。

    Args:
        values: 收盘价序列。
        color: 线条颜色。

    Returns:
        "data:image/svg+xml;base64,..."；失败返回 None。
    """
    try:
        clean = [v for v in values if v is not None and math.isfinite(v)]
        if len(clean) < 2:
            return None
        low, high = min(clean), max(clean)
        span = (high - low) or (abs(high) or 1.0)
        width, height = 260.0, 50.0
        points = [
            (i / (len(clean) - 1) * width, height - (8 + (v - low) / span * 34))
            for i, v in enumerate(clean)
        ]
        line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
        area = f"0,{height:.1f} " + line + f" {width:.1f},{height:.1f}"
        end_x, end_y = points[-1]
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" '
            f'height="{height:.0f}" viewBox="0 0 {width:.0f} {height:.0f}">'
            f'<polygon points="{area}" fill="{color}" fill-opacity="0.16"/>'
            f'<polyline points="{line}" fill="none" stroke="{color}" '
            f'stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" opacity="0.92"/>'
            f'<circle cx="{end_x:.1f}" cy="{end_y:.1f}" r="2.6" fill="{color}"/>'
            f"</svg>"
        )
        return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
    except Exception:  # noqa: BLE001
        return None


def render_sparkline(values: list[float], tone: str | None = None) -> str | None:
    """绘制一张 Sparkline，优先 matplotlib PNG，失败降级 SVG。

    Args:
        values: 收盘价序列。
        tone: 语义色名；None 时按区间涨跌自动判断。

    Returns:
        base64 data URI；数据不足或绘图全失败返回 None。
    """
    color = LINE_COLORS.get(tone or trend_tone(values), LINE_COLORS["neutral"])
    return _png_sparkline(values, color) or _svg_sparkline(values, color)


# ---------------------------------------------------------------------------
# 对外接口：一次拿到全部指标的走势图与元信息
# ---------------------------------------------------------------------------
_SERIES_LOCK = threading.Lock()
_SERIES_CACHE: dict[str, dict[str, HistorySeries]] = {"real": {}, "mock": {}}
_PAYLOAD_CACHE: dict[str, dict[str, dict[str, Any]]] = {"real": {}, "mock": {}}
_PAYLOAD_BUILT_AT: dict[str, float] = {"real": 0.0, "mock": 0.0}
_CACHE_TTL_SECONDS = CACHE_TTL_HOURS * 3600.0


def build_series_map(
    offline: bool = False,
    force: bool = False,
    max_workers: int = 4,
) -> dict[str, HistorySeries]:
    """返回全部指标的 180 天日线序列（含金银比衍生序列）。

    与 :func:`build_sparkline_payload` 的区别：这里返回原始 ``dates`` / ``values``，
    供 Altair / Plotly 等前端图表库直接消费，不必先生成 PNG / SVG 图片。
    命中 6 小时磁盘缓存时不发任何网络请求。

    Args:
        offline: 为 True 时全部使用模拟序列，不发网络请求。
        force: 为 True 时忽略磁盘缓存强制重新抓取。
        max_workers: 并发抓取线程数。

    Returns:
        key -> :class:`HistorySeries`；缺失的指标会补模拟序列，保证 8 个键齐全。
    """
    if offline:
        series_map: dict[str, HistorySeries] = {
            ind.key: mock_history(ind) for ind in INDICATORS if not ind.derived
        }
    else:
        cached = load_cache()
        real_indicators = [ind for ind in INDICATORS if not ind.derived]
        pending = [
            ind for ind in real_indicators
            if force or not _cache_fresh(cached.get(ind.key, HistorySeries(ind.key)))
        ]
        series_map = {
            key: item for key, item in cached.items() if key in HISTORY_SOURCES
        }
        # 缓存全部命中时不发 yfinance 预检（不可达环境下每次要白等 9 秒）
        allow_yfinance = _hist_yfinance_available(False) if pending else False
        if pending:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                results = pool.map(
                    lambda ind: (ind.key, fetch_one_history(ind, allow_yfinance, False)),
                    pending,
                )
                for key, series in results:
                    series_map[key] = series
        # 缺失的指标补模拟序列，保证 8 张卡片永远有图
        for ind in real_indicators:
            if ind.key not in series_map or series_map[ind.key].points < MIN_POINTS:
                series_map[ind.key] = mock_history(ind)
        save_cache(series_map)

    series_map["gold_silver_ratio"] = derive_ratio_history(
        series_map.get("gold"), series_map.get("silver")
    )
    return series_map


def build_sparkline_payload(
    offline: bool = False,
    force: bool = False,
    max_workers: int = 4,
) -> dict[str, dict[str, Any]]:
    """构建全部 8 张卡片的 Sparkline 数据。

    结果按 offline 分两份内存缓存；历史日线有 6 小时磁盘缓存，
    因此 5 分钟一次的行情刷新不会重复拉 180 天数据。

    Args:
        offline: 为 True 时全部使用模拟序列，不发网络请求。
        force: 为 True 时忽略缓存强制重新抓取。
        max_workers: 并发抓取线程数。

    Returns:
        key -> {img, tone, change_pct, change_text, points, source,
                is_mock, start, end, renderer}。
    """
    bucket = "mock" if offline else "real"
    with _SERIES_LOCK:
        fresh = time.monotonic() - _PAYLOAD_BUILT_AT[bucket] < _CACHE_TTL_SECONDS
        cached_payload = _PAYLOAD_CACHE[bucket] if fresh else {}
        if cached_payload and not force:
            return dict(cached_payload)

    series_map = build_series_map(offline=offline, force=force, max_workers=max_workers)

    payload: dict[str, dict[str, Any]] = {}
    for ind in INDICATORS:
        series = series_map.get(ind.key)
        if series is None or series.points < 2:
            payload[ind.key] = {
                "img": None, "tone": "neutral", "change_pct": None,
                "change_text": "--", "points": 0, "source": "无历史数据",
                "is_mock": True, "start": "", "end": "", "renderer": "none",
            }
            continue
        tone = trend_tone(series.values)
        change = trend_change_pct(series.values)
        image = render_sparkline(series.values, tone)
        payload[ind.key] = {
            "img": image,
            "tone": tone,
            "change_pct": change,
            "change_text": "--" if change is None else f"{change:+.2f}%",
            "points": series.points,
            "source": series.source,
            "is_mock": series.is_mock,
            "start": series.dates[0] if series.dates else "",
            "end": series.dates[-1] if series.dates else "",
            "renderer": ("matplotlib" if image and image.startswith("data:image/png")
                         else "svg" if image else "none"),
        }

    with _SERIES_LOCK:
        _SERIES_CACHE[bucket] = series_map
        _PAYLOAD_CACHE[bucket] = payload
        _PAYLOAD_BUILT_AT[bucket] = time.monotonic()
    return dict(payload)


def history_summary(offline: bool = False) -> list[str]:
    """返回每个指标历史序列的摘要，供命令行 --history 诊断使用。

    Args:
        offline: 为 True 时只生成模拟序列，不发网络请求。

    Returns:
        形如 "美元指数 DXY: 127 点 / 东方财富 日线 / +3.21%" 的列表。
    """
    payload = build_sparkline_payload(offline=offline)
    lines: list[str] = []
    for ind in INDICATORS:
        item = payload.get(ind.key, {})
        lines.append(
            f"{ind.name:<20} {item.get('points', 0):>3} 点  "
            f"{item.get('source', '--'):<18} "
            f"6M {item.get('change_text', '--'):>9}  "
            f"{'模拟' if item.get('is_mock') else '真实'}"
        )
    return lines
