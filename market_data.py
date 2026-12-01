# -*- coding: utf-8 -*-
"""行情数据层：指标配置、多源抓取、模拟回退与阈值评估。

本模块不依赖任何 GUI 库；yfinance 为可选依赖，缺失时自动跳过该数据源，
其余数据源与模拟兜底不受影响，便于单独测试与复用。

数据源优先级（逐标的独立降级，任一成功即停止）:
    DXY / ^TNX / ^VIX : yfinance(Yahoo) -> 官方免费日频源 -> Yahoo chart -> 新浪 -> 模拟
    BTC               : 币安公开 API(主域名/官方数据域名) -> Yahoo -> Coinbase -> 模拟
    黄金 / 白银 / 纳指 : Yahoo chart -> 新浪 -> 模拟
所有结果都在 Quote.source / Quote.is_mock 中如实标注，UI 必须显示该标注。
"""
from __future__ import annotations

import csv
import io
import json
import math
import queue
import random
import ssl
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Literal, Mapping, Sequence, TypeVar

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
HTTP_TIMEOUT = 4.0
YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
SINA_REFERER = "https://finance.sina.com.cn/"
COINBASE_SPOT = "https://api.coinbase.com/v2/prices/BTC-USD/spot"

# --- 用户指定的两个主数据源 ---
# yfinance 只用于 DXY / ^TNX / ^VIX；yfinance 底层仍访问 Yahoo，网络不通时由下方源兜底。
YFINANCE_KEYS = frozenset({"dxy", "tnx", "vix"})
YFINANCE_TIMEOUT = 8.0
# 币安主域名 + 币安官方公共行情数据域名（同一 API，后者常能绕过主域名的地域限制）
BINANCE_BASES = (
    ("https://api.binance.com", "币安"),
    ("https://data-api.binance.vision", "币安·数据域名"),
)
BINANCE_PRICE_PATH = "/api/v3/ticker/price?symbol=BTCUSDT"
BINANCE_24H_PATH = "/api/v3/ticker/24hr?symbol=BTCUSDT"
# 快速档的墙钟预算：每个候选源最多等 2.5 秒，最坏情况 3 个源 ≈ 7.5 秒，
# 仍然小于 15 秒档的间隔，避免一个不可达的源把整轮刷新拖长。
FAST_SOURCE_TIMEOUT = 2.5

# --- 官方免费兜底源（日频，非实时逐笔；来源会在 UI 明确标注） ---
EASTMONEY_DXY_URL = (
    "https://push2.eastmoney.com/api/qt/stock/get"
    "?secid=100.UDI&fields=f43,f57,f58,f60,f169,f170"
)
FRED_DGS10_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
TREASURY_CSV_PATH = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates"
    "/daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
    "&field_tdr_date_value={year}&page&_format=csv"
)
CBOE_VIX_CSV_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"

# 语义色名，实际色值由界面层按主题解析；数据层不硬编码颜色。
TONES = ("neutral", "red", "green", "purple", "orange", "gold", "blue")
_T = TypeVar("_T")


@dataclass(frozen=True)
class Rule:
    """一条阈值规则。

    Args:
        op: 比较运算符，gt / gte / lt / lte。
        bound: 阈值。
        tone: 命中后使用的语义色名。
        label: 命中后显示的状态文字。
    """

    op: Literal["gt", "gte", "lt", "lte"]
    bound: float
    tone: str
    label: str


@dataclass(frozen=True)
class Indicator:
    """一个被监控指标的定义。

    Args:
        key: 内部唯一键，也是 Quote 字典的键。
        name: 界面显示名称。
        ticker: Yahoo Finance 代码；衍生指标为空串。
        section: 所属板块序号（0-3）。
        unit: 数值后缀，如 "%"。
        decimals: 小数位数。
        thousands: 是否使用千分位。
        yahoo_scale: Yahoo 原始值到显示值的换算系数（^TNX 为 0.1）。
        basis: 阈值比较依据，value（绝对值）或 change_pct（日涨跌幅）。
        change_style: 变动的显示形式，pct（百分比）或 bp（基点）。
        sina_code: 新浪行情代码，None 表示该标的不走新浪源。
        sina_kind: 新浪返回格式，hf（外盘期货）或 gb（美股/指数）。
        spot_url: 第三备选现价接口，仅 BTC 使用。
        rules: 阈值规则，按优先级从前到后匹配，命中第一条即返回。
        mock_anchor: 模拟数据的均值锚点（非真实行情）。
        mock_vol: 模拟数据每步高斯扰动的标准差。
        mock_band: 模拟值相对锚点的上下界，防止随机游走失控。
        derived: 是否由其它指标计算得到（不参与网络抓取）。
    """

    key: str
    name: str
    ticker: str
    section: int
    unit: str = ""
    decimals: int = 2
    thousands: bool = False
    yahoo_scale: float = 1.0
    basis: Literal["value", "change_pct"] = "value"
    change_style: Literal["pct", "bp"] = "pct"
    sina_code: str | None = None
    sina_kind: Literal["hf", "gb"] | None = None
    spot_url: str | None = None
    rules: tuple[Rule, ...] = ()
    mock_anchor: float = 100.0
    mock_vol: float = 0.004
    mock_band: tuple[float, float] = (0.75, 1.35)
    derived: bool = False


@dataclass
class Quote:
    """一次取数结果。

    Args:
        value: 换算后的显示值。
        previous: 前收盘 / 前值，可能为 None。
        change_pct: 相对 previous 的百分比变化，可能为 None。
        source: 来源名称，如 Yahoo / 新浪 / Coinbase / 模拟 / 计算值。
        is_mock: 是否为模拟数据（含部分模拟的衍生指标也为 True）。
        ts: 抓取完成时间。
        note: 补充说明，如 ticker 或降级原因。
        data_mode: 数据口径，live（本轮真实抓取）/ cache（上次成功的真实数据）
            / mock（模拟）。缓存数据 is_mock 仍为 False，界面按需标注「缓存」。
        age_seconds: 距上次成功抓取的秒数；仅 cache 口径有值。
    """

    value: float
    previous: float | None
    change_pct: float | None
    source: str
    is_mock: bool
    ts: datetime
    note: str = ""
    data_mode: str = "live"
    age_seconds: float | None = None


@dataclass
class Evaluation:
    """阈值评估结果。

    Args:
        tone: 语义色名。
        label: 状态文字。
    """

    tone: str
    label: str


@dataclass
class Snapshot:
    """一次完整刷新产生的全部行情。

    Args:
        quotes: key -> Quote。
        fetched_at: 本次刷新完成时间。
        notes: 每个标的的来源摘要，用于状态栏日志。
        meta: 附加元信息（分级刷新的来源健康度），默认为空。
    """

    quotes: dict[str, Quote]
    fetched_at: datetime
    notes: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def live_count(self) -> int:
        """返回非模拟的标的个数（含缓存数据，沿用旧口径）。"""
        return sum(1 for q in self.quotes.values() if not q.is_mock)

    @property
    def fresh_count(self) -> int:
        """返回本轮真实抓取成功的标的个数。"""
        return sum(1 for q in self.quotes.values()
                   if not q.is_mock and getattr(q, "data_mode", "live") == "live")

    @property
    def cached_count(self) -> int:
        """返回展示缓存数据的标的个数。"""
        return sum(1 for q in self.quotes.values()
                   if not q.is_mock and getattr(q, "data_mode", "live") == "cache")

    @property
    def mock_count(self) -> int:
        """返回模拟数据的标的个数。"""
        return sum(1 for q in self.quotes.values() if q.is_mock)


# ---------------------------------------------------------------------------
# 指标定义：改这张表即可增删指标 / 调整阈值，界面层无需改动
# ---------------------------------------------------------------------------
INDICATORS: tuple[Indicator, ...] = (
    Indicator(
        key="dxy",
        name="美元指数 DXY",
        ticker="DX-Y.NYB",  # Yahoo 上美元指数的代码，不是字面量 "DXY"
        section=0,
        decimals=2,
        basis="value",
        # 新浪 hf_DINIW / gb_$vix 已实测返回空串，故不再作为 DXY/VIX 的兜底，
        # 改由东方财富 100.UDI 提供真实数据。
        mock_anchor=103.5,
        mock_vol=0.0025,
        mock_band=(0.90, 1.12),
        rules=(
            Rule("gt", 105, "red", "强美元 · 压力区"),
            Rule("gt", 102, "orange", "偏强"),
            Rule("lt", 97, "green", "弱美元"),
            Rule("lt", 100, "blue", "偏弱"),
        ),
    ),
    Indicator(
        key="tnx",
        name="10年期美债收益率",
        ticker="^TNX",  # Yahoo 返回值是收益率的 10 倍，例如 42.5 表示 4.25%
        section=0,
        unit="%",
        decimals=2,
        yahoo_scale=0.1,
        basis="value",
        change_style="bp",
        mock_anchor=4.25,
        mock_vol=0.006,
        mock_band=(0.65, 1.45),
        rules=(
            Rule("gt", 4.5, "red", "高利率 · 压制估值"),
            Rule("gt", 4.0, "orange", "偏紧"),
            Rule("lt", 3.0, "green", "低利率"),
            Rule("lt", 3.5, "blue", "偏松"),
        ),
    ),
    Indicator(
        key="vix",
        name="VIX 恐慌指数",
        ticker="^VIX",
        section=1,
        decimals=2,
        basis="value",
        mock_anchor=18.5,
        mock_vol=0.022,
        mock_band=(0.50, 2.20),
        rules=(
            Rule("gt", 30, "red", "极度恐慌"),
            Rule("gt", 20, "orange", "避险升温"),
            Rule("lt", 12, "green", "极度平静"),
            Rule("lt", 16, "blue", "低波动"),
        ),
    ),
    Indicator(
        key="ndx",
        name="纳斯达克 100",
        ticker="^NDX",
        section=1,
        decimals=2,
        thousands=True,
        basis="change_pct",
        sina_code="gb_$ndx",
        sina_kind="gb",
        mock_anchor=24500.0,
        mock_vol=0.006,
        mock_band=(0.80, 1.25),
        rules=(
            Rule("gt", 2.0, "red", "显著上涨"),
            Rule("lt", -2.0, "green", "显著回调"),
            Rule("gt", 0.8, "orange", "走强"),
            Rule("lt", -0.8, "blue", "走弱"),
        ),
    ),
    Indicator(
        key="gold",
        name="COMEX 黄金",
        ticker="GC=F",
        section=2,
        decimals=2,
        thousands=True,
        basis="change_pct",
        sina_code="hf_GC",
        sina_kind="hf",
        mock_anchor=4120.0,
        mock_vol=0.005,
        mock_band=(0.75, 1.30),
        rules=(
            Rule("gt", 2.0, "red", "显著上涨"),
            Rule("lt", -2.0, "green", "显著回调"),
            Rule("gt", 0.8, "orange", "走强"),
            Rule("lt", -0.8, "blue", "走弱"),
        ),
    ),
    Indicator(
        key="silver",
        name="COMEX 白银",
        ticker="SI=F",
        section=2,
        decimals=3,
        basis="change_pct",
        sina_code="hf_SI",
        sina_kind="hf",
        mock_anchor=45.0,
        mock_vol=0.009,
        mock_band=(0.70, 1.40),
        rules=(
            Rule("gt", 3.0, "red", "显著上涨"),
            Rule("lt", -3.0, "green", "显著回调"),
            Rule("gt", 1.0, "orange", "走强"),
            Rule("lt", -1.0, "blue", "走弱"),
        ),
    ),
    Indicator(
        key="gold_silver_ratio",
        name="金银比 G/S",
        ticker="",
        section=3,
        decimals=2,
        basis="value",
        derived=True,
        mock_anchor=91.5,
        rules=(
            Rule("gt", 90, "purple", "历史高位区"),
            Rule("gt", 85, "orange", "偏高"),
            Rule("lt", 65, "green", "低位"),
            Rule("lt", 75, "blue", "偏低"),
        ),
    ),
    Indicator(
        key="btc",
        name="比特币 BTC/USD",
        ticker="BTC-USD",
        section=3,
        decimals=2,
        thousands=True,
        basis="change_pct",
        spot_url=COINBASE_SPOT,
        mock_anchor=92500.0,
        mock_vol=0.012,
        mock_band=(0.55, 1.70),
        rules=(
            Rule("gt", 5.0, "red", "急涨"),
            Rule("lt", -5.0, "green", "急跌"),
            Rule("gt", 2.0, "orange", "走强"),
            Rule("lt", -2.0, "blue", "走弱"),
        ),
    ),
)

SECTION_TITLES: tuple[str, ...] = (
    "01 / 美元与利率",
    "02 / 风险情绪与权益",
    "03 / 贵金属",
    "04 / 比价与数字资产",
)

BY_KEY: dict[str, Indicator] = {ind.key: ind for ind in INDICATORS}

# 演示配色用锚点：让 red / orange / purple / green 同时出现在界面上
DEMO_ANCHORS: dict[str, float] = {
    "dxy": 106.2,
    "tnx": 4.72,
    "vix": 32.4,
    "ndx": 24300.0,
    "gold": 4190.0,
    "silver": 44.0,
    "btc": 94800.0,
}


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _as_float(value: Any) -> float | None:
    """把接口返回值安全地转成有限浮点数。

    Args:
        value: 任意原始值。

    Returns:
        转换后的 float；不可转换、None、NaN、Inf 时返回 None。
    """
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _change_pct(value: float, previous: float | None) -> float | None:
    """计算百分比变化。

    Args:
        value: 当前值。
        previous: 前值。

    Returns:
        百分比数值（如 1.23 表示 +1.23%），前值缺失或为 0 时返回 None。
    """
    if previous is None or previous == 0 or not math.isfinite(previous):
        return None
    return (value / previous - 1.0) * 100.0


def _http_bytes(
    url: str,
    headers: dict[str, str],
    timeout: float = HTTP_TIMEOUT,
    context: ssl.SSLContext | None = None,
) -> bytes:
    """发起一次带超时的 GET 请求。

    Args:
        url: 完整 URL。
        headers: 请求头。
        timeout: 超时秒数。
        context: 可选 SSL 上下文；某些站点的证书链需要用 certifi 的 CA 才能校验通过。

    Returns:
        响应体字节串。

    Raises:
        OSError: 网络不可达、超时或 HTTP 错误。
    """
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
        return response.read()


def _ssl_context() -> ssl.SSLContext | None:
    """构造使用 certifi CA 的 SSL 上下文。

    yfinance 会带上 certifi 依赖；缺失时退回系统默认上下文，
    绝不关闭证书校验（关闭校验会让行情数据面临中间人篡改风险）。

    Returns:
        SSLContext 或 None（表示使用 urllib 默认上下文）。
    """
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except (ImportError, OSError):
        return None


def _run_with_timeout(func: Callable[[], _T], timeout: float) -> _T | None:
    """在 daemon 线程中执行函数并设置硬超时。

    yfinance 内部的请求超时不可控（crumb / cookie / 行情多次重试可能拖到几十秒），
    用守护线程 + 队列实现硬超时；超时后线程自行结束，不会阻塞进程退出。

    Args:
        func: 无参函数。
        timeout: 最长等待秒数。

    Returns:
        函数返回值；超时或抛异常时返回 None。
    """
    box: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def runner() -> None:
        """在子线程执行并把结果或异常投递回队列。"""
        try:
            box.put((True, func()))
        except Exception as exc:  # noqa: BLE001 - 任何第三方库异常都视为抓取失败
            box.put((False, exc))

    threading.Thread(target=runner, daemon=True, name="yf-fetcher").start()
    try:
        ok, payload = box.get(timeout=timeout)
    except queue.Empty:
        return None
    return payload if ok else None


def _get_json(
    url: str,
    context: ssl.SSLContext | None = None,
    timeout: float = HTTP_TIMEOUT,
) -> dict[str, Any] | None:
    """请求一个 JSON 接口并解析为字典。

    Args:
        url: 完整 URL。
        context: 可选 SSL 上下文。
        timeout: 单次请求超时秒数。

    Returns:
        解析后的字典；请求或解析失败返回 None。
    """
    try:
        raw = _http_bytes(url, {"User-Agent": USER_AGENT, "Accept": "application/json"},
                          context=context, timeout=timeout)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _get_text(
    url: str,
    context: ssl.SSLContext | None = None,
    retries: int = 3,
    timeout: float = 7.0,
) -> str | None:
    """请求一个文本/CSV 接口，失败时立即重试。

    FRED / CBOE 这类站点在当前网络下会偶发首字节挂起（同样配置有时
    1.4 秒返回、有时一直等到超时），单次请求成功率不稳定，因此用
    「短超时 + 多次重试」而不是「一次长等待」，整体耗时更可控。

    Args:
        url: 完整 URL。
        context: 可选 SSL 上下文。
        retries: 最大尝试次数。
        timeout: 每次尝试的超时秒数。

    Returns:
        文本内容；全部尝试失败返回 None。
    """
    for _ in range(max(1, retries)):
        try:
            raw = _http_bytes(url, {"User-Agent": USER_AGENT}, context=context, timeout=timeout)
            return raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return None


def _make_quote(
    value: float,
    previous: float | None,
    source: str,
    note: str = "",
) -> Quote:
    """构造一条真实行情 Quote。

    Args:
        value: 当前值。
        previous: 前值。
        source: 来源名称。
        note: 补充说明。

    Returns:
        Quote 实例。
    """
    return Quote(
        value=value,
        previous=previous,
        change_pct=_change_pct(value, previous),
        source=source,
        is_mock=False,
        ts=datetime.now(),
        note=note,
    )


# ---------------------------------------------------------------------------
# 数据源实现
# ---------------------------------------------------------------------------
def fetch_yahoo(ind: Indicator) -> Quote | None:
    """从 Yahoo Finance v8 chart API 抓取单个标的。

    v8 chart 接口无需 crumb/cookie，比 v7 quote 更适合无登录场景；
    query1 失败时自动重试 query2。

    Args:
        ind: 指标定义。

    Returns:
        成功返回 Quote；两个域名均失败或数据不完整时返回 None。
    """
    if ind.derived or not ind.ticker or _yahoo_blocked():
        return None
    symbol = urllib.parse.quote(ind.ticker, safe="")  # ^TNX -> %5ETNX, GC=F -> GC%3DF
    for host in YAHOO_HOSTS:
        url = f"https://{host}/v8/finance/chart/{symbol}?interval=1d&range=5d"
        try:
            raw = _http_bytes(url, {"User-Agent": USER_AGENT, "Accept": "application/json"})
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        chart = (payload or {}).get("chart") or {}
        if chart.get("error"):
            continue
        results = chart.get("result") or []
        if not results:
            continue
        meta = results[0].get("meta") or {}
        price = _as_float(meta.get("regularMarketPrice"))
        if price is None or price <= 0:
            continue
        previous_raw = _as_float(meta.get("chartPreviousClose"))
        if previous_raw is None:
            previous_raw = _as_float(meta.get("previousClose"))
        value = price * ind.yahoo_scale
        previous = previous_raw * ind.yahoo_scale if previous_raw else None
        return _make_quote(value, previous, "Yahoo", ind.ticker)
    # 两个域名都拿不到数据（网络不可达 / 被限流）：熔断 5 分钟，避免每轮白等 8 秒
    _block_yahoo()
    return None


def fetch_sina(ind: Indicator) -> Quote | None:
    """从新浪财经 hq.sinajs.cn 抓取单个标的。

    新浪要求 Referer，且响应为 GBK 编码的 JS 变量赋值语句。
    hf_ (外盘期货) 与 gb_ (美股/指数) 是两套不同的字段布局，需分别解析。

    Args:
        ind: 指标定义，需带 sina_code。

    Returns:
        成功返回 Quote；无代码、被拒绝或字段异常时返回 None。
    """
    if not ind.sina_code or ind.sina_kind is None:
        return None
    url = "https://hq.sinajs.cn/list=" + urllib.parse.quote(ind.sina_code, safe="$_")
    try:
        raw = _http_bytes(url, {"User-Agent": USER_AGENT, "Referer": SINA_REFERER})
        text = raw.decode("gbk", errors="replace")
    except (OSError, UnicodeDecodeError):
        return None
    if '="' not in text:
        return None
    body = text.split('="', 1)[1].rsplit('"', 1)[0]
    parts = body.split(",")
    if len(parts) < 3:
        return None

    previous: float | None = None
    if ind.sina_kind == "hf":
        value = _as_float(parts[0])
        candidate = _as_float(parts[7]) if len(parts) > 7 else None
        # 不同品种字段含义有差异，昨结字段明显不合理时宁可留空，不臆造涨跌
        if value and candidate and candidate > 0 and abs(value / candidate - 1.0) < 0.5:
            previous = candidate
    else:
        value = _as_float(parts[1])
        change = _as_float(parts[2])
        if value and change is not None and abs(change) < 100:
            previous = value / (1.0 + change / 100.0)

    if value is None or value <= 0:
        return None
    return _make_quote(value, previous, "新浪", ind.sina_code)


def fetch_spot(ind: Indicator) -> Quote | None:
    """从 Coinbase 公开现价接口抓取（目前仅 BTC 兜底）。

    该接口只给现价、不给前收，因此 change_pct 为 None，界面显示 "--"。

    Args:
        ind: 指标定义，需带 spot_url。

    Returns:
        成功返回 Quote；失败返回 None。
    """
    if not ind.spot_url:
        return None
    try:
        raw = _http_bytes(ind.spot_url, {"User-Agent": USER_AGENT, "Accept": "application/json"},
                          timeout=FAST_SOURCE_TIMEOUT)
        payload = json.loads(raw.decode("utf-8"))
        value = _as_float((payload.get("data") or {}).get("amount"))
    except (OSError, ValueError, AttributeError, UnicodeDecodeError):
        return None
    if value is None or value <= 0:
        return None
    return _make_quote(value, None, "Coinbase", "仅现价")


# ---------------------------------------------------------------------------
# 新增数据源：yfinance(DXY/10Y/VIX) 与币安公开 API(BTC)
# ---------------------------------------------------------------------------
def parse_binance_price(payload: dict[str, Any]) -> float | None:
    """解析币安 ticker/price 响应。

    Args:
        payload: 形如 {"symbol": "BTCUSDT", "price": "59320.64"} 的字典。

    Returns:
        现价；字段缺失或非法时返回 None。
    """
    value = _as_float((payload or {}).get("price"))
    return value if value and value > 0 else None


def fetch_binance(ind: Indicator) -> Quote | None:
    """用币安公开 API 抓取 BTC 现价（用户指定的主数据源）。

    主域名 api.binance.com 不可达时，自动尝试币安官方公共行情域名
    data-api.binance.vision（同一套 API，无需密钥）。拿到现价后再请求
    24hr ticker 补涨跌幅，该请求失败不影响现价本身。

    Args:
        ind: 指标定义，仅处理 key == "btc"。

    Returns:
        成功返回 Quote；两个域名都失败返回 None。
    """
    if ind.key != "btc":
        return None
    context = _ssl_context()
    for base, label in BINANCE_BASES:
        value = parse_binance_price(
            _get_json(base + BINANCE_PRICE_PATH, context, FAST_SOURCE_TIMEOUT) or {}
        )
        if value is None:
            continue
        previous: float | None = None
        stats = _get_json(base + BINANCE_24H_PATH, context, FAST_SOURCE_TIMEOUT)
        change = _as_float((stats or {}).get("priceChangePercent"))
        if change is not None and abs(change) < 100:
            previous = value / (1.0 + change / 100.0)
        return _make_quote(value, previous, label, "BTCUSDT")
    return None


_YF_BLOCKED_UNTIL: float = 0.0
_YF_LOCK = threading.Lock()
YF_BLOCK_SECONDS = 300.0

# Yahoo chart 通用兜底的熔断：两个域名都失败后 5 分钟内不再尝试。
# 否则每一轮 15 秒刷新都要为金银/纳指各等 2×4 秒超时，节奏被拖到 20 秒以上。
_YAHOO_BLOCKED_UNTIL: float = 0.0
_YAHOO_LOCK = threading.Lock()
YAHOO_BLOCK_SECONDS = 300.0


def _yahoo_blocked() -> bool:
    """判断 Yahoo chart 通用兜底是否处于熔断期。

    Returns:
        True 表示本轮跳过 Yahoo chart。
    """
    with _YAHOO_LOCK:
        return time.monotonic() < _YAHOO_BLOCKED_UNTIL


def _block_yahoo(seconds: float = YAHOO_BLOCK_SECONDS) -> None:
    """在一段时间内停用 Yahoo chart 通用兜底。

    Args:
        seconds: 熔断时长（秒）。
    """
    global _YAHOO_BLOCKED_UNTIL
    with _YAHOO_LOCK:
        _YAHOO_BLOCKED_UNTIL = max(_YAHOO_BLOCKED_UNTIL, time.monotonic() + seconds)


def _yfinance_blocked() -> bool:
    """判断 yfinance 是否处于熔断期。

    Returns:
        True 表示暂不尝试 yfinance。
    """
    with _YF_LOCK:
        return time.monotonic() < _YF_BLOCKED_UNTIL


def _block_yfinance(seconds: float = YF_BLOCK_SECONDS) -> None:
    """在一段时间内停用 yfinance，避免反复占用代理连接。

    Args:
        seconds: 熔断时长（秒）。
    """
    global _YF_BLOCKED_UNTIL
    with _YF_LOCK:
        _YF_BLOCKED_UNTIL = max(_YF_BLOCKED_UNTIL, time.monotonic() + seconds)


def _yfinance_preflight(offline: bool) -> bool:
    """串行探测一次 yfinance 可用性，失败则熔断。

    只发一个 ^VIX 请求，避免一轮刷新里三个指标各起一个 curl 连接把
    HTTP 代理隧道占满（该环境下会报 CONNECT tunnel failed 502）。

    Args:
        offline: 离线模式直接返回 False。

    Returns:
        True 表示本轮允许使用 yfinance。
    """
    if offline or _yfinance_blocked():
        return False
    try:
        import yfinance  # noqa: F401
    except ImportError:
        _block_yfinance()
        return False
    if _run_with_timeout(lambda: _yf_close_pair("^VIX"), YFINANCE_TIMEOUT) is None:
        _block_yfinance()
        return False
    return True


def _yf_close_pair(symbol: str) -> tuple[float, float | None]:
    """用 yfinance 取最近两个日收盘价。

    Args:
        symbol: Yahoo 代码，如 "^VIX"。

    Returns:
        (最新收盘价, 前一收盘价)。

    Raises:
        ValueError: 历史数据为空。
        ImportError: 未安装 yfinance。
    """
    import yfinance as yf  # 可选依赖：未安装时由 _run_with_timeout 转成抓取失败

    history = yf.Ticker(symbol).history(period="5d", interval="1d", auto_adjust=False)
    closes = [float(value) for value in history["Close"].dropna().tolist()]
    if not closes:
        raise ValueError(f"yfinance 无收盘数据: {symbol}")
    return closes[-1], closes[-2] if len(closes) > 1 else None


def fetch_yfinance(ind: Indicator) -> Quote | None:
    """用 yfinance 抓取 DXY / ^TNX / ^VIX（用户指定的主数据源）。

    yfinance 内部会自行重试 cookie/crumb 与行情请求，可能耗时几十秒，
    因此用守护线程加 8 秒硬超时，超时即让位给后续数据源。

    Args:
        ind: 指标定义，仅处理 YFINANCE_KEYS 中的三个 key。

    Returns:
        成功返回 Quote；未装库、超时、无数据时返回 None。
    """
    if ind.key not in YFINANCE_KEYS or not ind.ticker:
        return None
    if _yfinance_blocked():
        return None
    pair = _run_with_timeout(lambda: _yf_close_pair(ind.ticker), YFINANCE_TIMEOUT)
    if pair is None:
        _block_yfinance()
        return None
    price, previous_raw = pair
    if price <= 0:
        return None
    # ^TNX 指数本身就是收益率的 10 倍，yfinance 取到的同样是 4x.xx，需换算成百分比
    value = price * ind.yahoo_scale
    previous = previous_raw * ind.yahoo_scale if previous_raw else None
    return _make_quote(value, previous, "yfinance", ind.ticker)


# ---------------------------------------------------------------------------
# 官方免费兜底源：主数据源不可达时仍尽量给出真实数据，而不是直接落模拟
# ---------------------------------------------------------------------------
def parse_eastmoney_dxy(payload: dict[str, Any]) -> tuple[float, float | None] | None:
    """解析东方财富 push2 行情（美元指数 100.UDI）。

    f43 为现价、f60 为昨收，均为放大 100 倍的整数。

    Args:
        payload: 接口返回的字典。

    Returns:
        (现价, 昨收)；数据无效返回 None。
    """
    data = (payload or {}).get("data") or {}
    current = _as_float(data.get("f43"))
    if current is None or current <= 0:
        return None
    previous = _as_float(data.get("f60"))
    return current / 100.0, (previous / 100.0 if previous and previous > 0 else None)


def fetch_eastmoney_dxy(ind: Indicator) -> Quote | None:
    """从东方财富免费行情接口抓取美元指数。

    Args:
        ind: 指标定义，仅处理 key == "dxy"。

    Returns:
        成功返回 Quote，否则 None。
    """
    if ind.key != "dxy":
        return None
    parsed = parse_eastmoney_dxy(_get_json(EASTMONEY_DXY_URL, _ssl_context()) or {})
    if parsed is None:
        return None
    value, previous = parsed
    return _make_quote(value, previous, "东方财富", "100.UDI")


def parse_fred_csv(text: str) -> tuple[float, float | None] | None:
    """解析 FRED DGS10 CSV 的最后两个有效观测值。

    缺失值在 FRED 中写作 "."，会被 _as_float 过滤掉。

    Args:
        text: CSV 全文。

    Returns:
        (最新值, 前一值)，单位为百分比；无有效数据返回 None。
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    values: list[float] = []
    for line in lines[1:]:  # 跳过 observation_date,DGS10 表头
        parts = line.split(",")
        if len(parts) < 2:
            continue
        value = _as_float(parts[1])
        if value is not None:
            values.append(value)
    if not values:
        return None
    return values[-1], values[-2] if len(values) > 1 else None


def _fred_recent_url() -> str:
    """构造近 60 天的 FRED CSV 地址。

    FRED 不加 cosd 会返回 1990 年至今的 269KB 全历史；加起始日期后
    只返回几百字节，既快又能保证窗口内有至少两个有效观测值。

    Returns:
        带 cosd 参数的完整 URL。
    """
    start = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    return f"{FRED_DGS10_URL}&cosd={start}"


def fetch_fred_tnx(ind: Indicator) -> Quote | None:
    """从 FRED 官方日频序列 DGS10 抓取 10 年期美债收益率。

    Args:
        ind: 指标定义，仅处理 key == "tnx"。

    Returns:
        成功返回 Quote（来源标注为 FRED 日频），否则 None。
    """
    if ind.key != "tnx":
        return None
    parsed = parse_fred_csv(_get_text(_fred_recent_url(), _ssl_context()) or "")
    if parsed is None:
        return None
    value, previous = parsed
    return _make_quote(value, previous, "FRED 日频", "DGS10 · 官方日频收盘")


def _treasury_csv_url() -> str:
    """构造当年美国财政部收益率曲线 CSV 地址。

    Returns:
        带当前年份的完整 URL；跨年后自动跟随新年份，无需改代码。
    """
    year = datetime.now().year
    return TREASURY_CSV_PATH.format(year=year)


def parse_treasury_csv(text: str) -> tuple[float, float | None] | None:
    """解析美国财政部收益率曲线 CSV 的 "10 Yr" 列。

    数据按日期倒序排列（最新在第一行），列名带引号，故用 csv 模块解析。

    Args:
        text: CSV 全文。

    Returns:
        (最新 10Y 收益率, 前一交易日值)，单位为百分比；无有效数据返回 None。
    """
    try:
        reader = csv.reader(io.StringIO(text))
        header = next(reader)
    except (StopIteration, csv.Error):
        return None
    index = next((i for i, column in enumerate(header) if "10 Yr" in column), None)
    if index is None:
        return None
    values: list[float] = []
    for row in reader:
        if len(row) <= index:
            continue
        value = _as_float(row[index])
        if value is not None:
            values.append(value)
        if len(values) >= 2:
            break
    if not values:
        return None
    return values[0], values[1] if len(values) > 1 else None


def fetch_treasury_tnx(ind: Indicator) -> Quote | None:
    """从美国财政部官方日频曲线抓取 10 年期美债收益率。

    该源比 FRED 更新更及时、当前网络下也更稳定，因此排在 FRED 之前。

    Args:
        ind: 指标定义，仅处理 key == "tnx"。

    Returns:
        成功返回 Quote（来源标注为美国财政部 日频），否则 None。
    """
    if ind.key != "tnx":
        return None
    parsed = parse_treasury_csv(_get_text(_treasury_csv_url(), _ssl_context()) or "")
    if parsed is None:
        return None
    value, previous = parsed
    return _make_quote(value, previous, "美国财政部 日频", "Daily Treasury Yield Curve · 10 Yr")


def parse_cboe_vix_csv(text: str) -> tuple[float, float | None] | None:
    """解析 CBOE VIX 历史 CSV 的最后两个收盘价。

    CSV 列为 DATE,OPEN,HIGH,LOW,CLOSE。

    Args:
        text: CSV 全文。

    Returns:
        (最新收盘, 前一收盘)；无有效数据返回 None。
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    values: list[float] = []
    for line in lines[1:]:
        parts = line.split(",")
        if len(parts) < 5:
            continue
        value = _as_float(parts[4])
        if value is not None and value > 0:
            values.append(value)
    if not values:
        return None
    return values[-1], values[-2] if len(values) > 1 else None


def fetch_cboe_vix(ind: Indicator) -> Quote | None:
    """从 CBOE 官方 VIX 历史 CSV 抓取最新收盘值。

    Args:
        ind: 指标定义，仅处理 key == "vix"。

    Returns:
        成功返回 Quote（来源标注为 CBOE 日频），否则 None。
    """
    if ind.key != "vix":
        return None
    parsed = parse_cboe_vix_csv(_get_text(CBOE_VIX_CSV_URL, _ssl_context()) or "")
    if parsed is None:
        return None
    value, previous = parsed
    return _make_quote(value, previous, "CBOE 日频", "VIX_History.csv · 官方日频收盘")


class MockEngine:
    """带均值回归的有界随机游走模拟器。

    保持跨次刷新的连续性（上一轮值作为下一轮起点），避免每次刷新数值乱跳；
    所有产出都标记 is_mock=True，界面必须显示「模拟」徽标。
    """

    def __init__(self, seed: int | None = None, demo_alert: bool = False) -> None:
        """初始化模拟器。

        Args:
            seed: 随机种子，便于复现；None 表示使用系统随机源。
            demo_alert: 为 True 时使用 DEMO_ANCHORS，让各阈值配色同时触发。
        """
        self._rng = random.Random(seed)
        self._last: dict[str, float] = {}
        self._anchors: dict[str, float] = {
            ind.key: DEMO_ANCHORS.get(ind.key, ind.mock_anchor) if demo_alert else ind.mock_anchor
            for ind in INDICATORS
            if not ind.derived
        }

    def next_quote(self, ind: Indicator) -> Quote:
        """生成该指标的下一个模拟值。

        Args:
            ind: 指标定义。

        Returns:
            标记为「模拟」的 Quote。

        Raises:
            KeyError: 传入了衍生指标（衍生指标应由真实值计算）。
        """
        if ind.key not in self._anchors:
            raise KeyError(f"衍生指标不支持模拟: {ind.key}")
        anchor = self._anchors[ind.key]
        previous = self._last.get(ind.key, anchor * (1.0 - ind.mock_vol))
        shock = self._rng.gauss(0.0, ind.mock_vol)
        pull = (anchor - previous) / anchor * 0.12  # 弱均值回归，防止长期漂移
        value = previous * (1.0 + shock + pull)
        low, high = anchor * ind.mock_band[0], anchor * ind.mock_band[1]
        value = min(max(value, low), high)
        self._last[ind.key] = value
        return Quote(
            value=value,
            previous=previous,
            change_pct=_change_pct(value, previous),
            source="模拟",
            is_mock=True,
            ts=datetime.now(),
            note="随机游走 · 非真实行情",
        )


def derive_gold_silver_ratio(gold: Quote, silver: Quote) -> Quote:
    """由黄金 / 白银计算金银比。

    涨跌幅按 (1+g)/(1+s)-1 近似；任一腿为模拟数据时，整个比值标记为「含模拟」。
    任一腿来自缓存时，比值同样按缓存口径标注，避免界面把旧值当成本轮实时值。

    Args:
        gold: 黄金行情。
        silver: 白银行情。

    Returns:
        金银比 Quote；白银为 0 或数据非法时返回 value=NaN 的 Quote。
    """
    value = gold.value / silver.value if silver.value else float("nan")
    change: float | None = None
    if gold.change_pct is not None and silver.change_pct is not None:
        change = ((1 + gold.change_pct / 100) / (1 + silver.change_pct / 100) - 1) * 100
    contaminated = gold.is_mock or silver.is_mock
    modes = {getattr(gold, "data_mode", "live"), getattr(silver, "data_mode", "live")}
    if contaminated:
        mode = "mock"
    elif "cache" in modes:
        mode = "cache"
    else:
        mode = "live"
    ages = [x for x in (getattr(gold, "age_seconds", None),
                        getattr(silver, "age_seconds", None)) if x is not None]
    return Quote(
        value=value,
        previous=None,
        change_pct=change,
        # 缓存口径由 data_mode / 卡片小标签表达，source 保持「计算值」避免重复
        source="含模拟" if contaminated else "计算值",
        is_mock=contaminated,
        ts=datetime.now(),
        note="黄金 / 白银",
        data_mode=mode,
        age_seconds=(max(ages) if mode == "cache" and ages else None),
    )


# 统一的降级链：每个 provider 自行判断是否适用于该指标，不适用即返回 None。
# 顺序即优先级，命中第一个成功结果就停止，全部失败才落到模拟数据。
PROVIDERS: tuple[Callable[[Indicator], Quote | None], ...] = (
    fetch_yfinance,       # 用户指定：DXY / ^TNX / ^VIX
    fetch_binance,        # 用户指定：BTC（币安公开 API，主域名 + 官方数据域名）
    fetch_eastmoney_dxy,  # 官方免费兜底：美元指数
    fetch_treasury_tnx,   # 官方免费兜底：10Y 美债（美国财政部，比 FRED 更及时稳定）
    fetch_fred_tnx,       # 官方免费兜底：10Y 美债（FRED 二次兜底）
    fetch_cboe_vix,       # 官方免费兜底：VIX
    fetch_yahoo,          # 原有通用兜底：Yahoo chart
    fetch_sina,           # 原有通用兜底：新浪财经
    fetch_spot,           # 原有通用兜底：Coinbase
)


def fetch_one(
    ind: Indicator,
    engine: MockEngine,
    offline: bool,
    allow_yfinance: bool = True,
    allow_mock: bool = True,
) -> Quote | None:
    """按优先级抓取单个标的，全部失败时按需回退到模拟数据。

    Args:
        ind: 指标定义。
        engine: 模拟数据引擎。
        offline: 为 True 时跳过所有网络请求，直接生成模拟数据。
        allow_yfinance: 预检失败或熔断期内为 False，本轮跳过 yfinance。
        allow_mock: False 时抓取失败返回 None，交由分级抓取层决定
            「沿用缓存」还是「才落模拟」，避免失败就覆盖真实数据。

    Returns:
        Quote 实例；``allow_mock=False`` 且全部失败时返回 None。
    """
    if not offline:
        for provider in PROVIDERS:
            if provider is fetch_yfinance and not allow_yfinance:
                continue
            try:
                quote = provider(ind)
            except Exception:  # noqa: BLE001 - 任何第三方接口异常都不能中断看板
                quote = None
            if quote is not None:
                quote.data_mode = "live"
                return quote
    return engine.next_quote(ind) if allow_mock else None


def fetch_snapshot(
    offline: bool = False,
    engine: MockEngine | None = None,
    max_workers: int = 4,
) -> Snapshot:
    """并发抓取全部指标并合成一次快照。

    并发度刻意控制在 4：本机走 HTTP 代理，过多并发 HTTPS 连接会打满
    代理隧道（curl 报 CONNECT tunnel failed 502），反而拖垮 FRED 等源。
    yfinance 先做一次串行预检，失败即熔断，避免每轮刷新都白等 8 秒。

    Args:
        offline: 强制使用模拟数据，便于离线演示与测试。
        engine: 模拟数据引擎；None 时新建。
        max_workers: 并发线程数。

    Returns:
        Snapshot 实例。
    """
    mock_engine = engine or MockEngine()
    allow_yfinance = _yfinance_preflight(offline)
    real = [ind for ind in INDICATORS if not ind.derived]
    quotes: dict[str, Quote] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = pool.map(
            lambda ind: (ind.key, fetch_one(ind, mock_engine, offline, allow_yfinance)),
            real,
        )
        for key, quote in results:
            quotes[key] = quote
    quotes["gold_silver_ratio"] = derive_gold_silver_ratio(quotes["gold"], quotes["silver"])
    notes = [f"{BY_KEY[key].name}={quote.source}" for key, quote in quotes.items()]
    return Snapshot(quotes=quotes, fetched_at=datetime.now(), notes=notes)


# ---------------------------------------------------------------------------
# 评估与格式化
# ---------------------------------------------------------------------------
def _match(rule: Rule, target: float) -> bool:
    """判断单个阈值规则是否命中。

    Args:
        rule: 规则。
        target: 被比较的数值。

    Returns:
        命中返回 True。
    """
    if rule.op == "gt":
        return target > rule.bound
    if rule.op == "gte":
        return target >= rule.bound
    if rule.op == "lt":
        return target < rule.bound
    return target <= rule.bound


def _coerce_rule(rule: Any) -> Rule | None:
    """把 Rule / 字典形式的规则统一成 Rule；坏规则返回 None。"""
    if isinstance(rule, Rule):
        return rule
    if isinstance(rule, dict):
        try:
            return Rule(
                op=rule["op"], bound=float(rule["bound"]),
                tone=str(rule["tone"]), label=str(rule["label"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
    return None


def evaluate(
    ind: Indicator,
    quote: Quote,
    rules: Sequence[Rule | Mapping[str, Any]] | None = None,
) -> Evaluation:
    """按规则优先级评估指标应显示的颜色与状态。

    Args:
        ind: 指标定义。
        quote: 行情。
        rules: 可选的覆盖规则（来自自适应阈值模块）；None 时使用静态规则。
            支持 Rule 对象与 ``{"op","bound","tone","label"}`` 字典。

    Returns:
        Evaluation；未命中任何规则时返回 neutral / 常态区间。
    """
    if ind.basis == "change_pct":
        target = quote.change_pct if quote.change_pct is not None else 0.0
    else:
        target = quote.value
    if not math.isfinite(target):
        return Evaluation("neutral", "数据异常")
    effective = ind.rules if rules is None else tuple(
        item for item in (_coerce_rule(rule) for rule in rules) if item is not None
    )
    if not effective and rules is not None:
        effective = ind.rules  # 外部规则全坏时退回静态规则，不让卡片失去配色
    for rule in effective:
        if _match(rule, target):
            return Evaluation(rule.tone, rule.label)
    return Evaluation("neutral", "常态区间")


def format_value(ind: Indicator, quote: Quote) -> str:
    """格式化主数值。

    Args:
        ind: 指标定义。
        quote: 行情。

    Returns:
        带单位与千分位的字符串；数值非法时返回 "--"。
    """
    if not math.isfinite(quote.value):
        return "--"
    spec = f",.{ind.decimals}f" if ind.thousands else f".{ind.decimals}f"
    return f"{quote.value:{spec}}{ind.unit}"


def format_change(ind: Indicator, quote: Quote) -> str:
    """格式化变动幅度。

    Args:
        ind: 指标定义。
        quote: 行情。

    Returns:
        如 "+1.23%"、"+5.0 bp" 或 "--"。
    """
    if ind.change_style == "bp":
        if quote.previous is None:
            return "变动 --"
        return f"{(quote.value - quote.previous) * 100:+.1f} bp"
    if quote.change_pct is None:
        return "日变动 --"
    return f"{quote.change_pct:+.2f}%"


def change_tone(quote: Quote, ind: Indicator) -> str:
    """按中国市场惯例给变动幅度着色：涨红、跌绿、平灰。

    Args:
        quote: 行情。
        ind: 指标定义（用于区分 bp 与百分比）。

    Returns:
        语义色名 red / green / neutral。
    """
    if ind.change_style == "bp":
        delta = None if quote.previous is None else quote.value - quote.previous
    else:
        delta = quote.change_pct
    if delta is None or delta == 0:
        return "neutral"
    return "red" if delta > 0 else "green"


def cache_age_text(seconds: Any) -> str:
    """把缓存年龄格式化成中文短标签（界面小标签用）。

    Args:
        seconds: 秒数，可为 None。

    Returns:
        如「刚刚」「3 分钟前」「2 小时前」；无有效值时返回空串。
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(value) or value < 0:
        return ""
    if value < 60:
        return "刚刚"
    if value < 3600:
        return f"{max(1, int(round(value / 60)))} 分钟前"
    if value < 86400:
        return f"{int(value // 3600)} 小时前"
    return f"{int(value // 86400)} 天前"


def snapshot_to_dict(
    snapshot: Snapshot,
    rules_map: Mapping[str, Sequence[Rule | Mapping[str, Any]]] | None = None,
    threshold_meta: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """把快照序列化成 Web 看板所需的 JSON 结构。

    Args:
        snapshot: 快照。
        rules_map: 可选的自适应规则字典；未提供时使用各指标的静态阈值。
        threshold_meta: 可选的阈值来源说明，仅用于界面标注。

    Returns:
        可直接 json.dumps 的字典，含全部展示所需字段。
    """
    cards: list[dict[str, Any]] = []
    for ind in INDICATORS:
        quote = snapshot.quotes[ind.key]
        rules = None if rules_map is None else rules_map.get(ind.key)
        result = evaluate(ind, quote, rules)
        data_mode = "mock" if quote.is_mock else getattr(quote, "data_mode", "live")
        age = getattr(quote, "age_seconds", None)
        cards.append(
            {
                "key": ind.key,
                "name": ind.name,
                "section": ind.section,
                "value": format_value(ind, quote),
                "change": format_change(ind, quote),
                # 数值字段：供「跨时空危机预警」按阈值计算实时金融压力分，
                # 与展示用的格式化字符串并存，不影响任何既有渲染逻辑。
                "raw_value": quote.value,
                "raw_previous": quote.previous,
                "raw_change_pct": quote.change_pct,
                "change_style": ind.change_style,
                "change_tone": change_tone(quote, ind),
                "tone": result.tone,
                "status": result.label,
                # 阈值口径：界面用极小的标签提示「自学习 / 固定」，不改变主视觉
                "threshold_mode": "learned" if rules else "static",
                "threshold_source": "" if threshold_meta is None else threshold_meta.get(ind.key, ""),
                "source": quote.source,
                "is_mock": quote.is_mock,
                # 数据口径：live 本轮实时 / cache 上次成功的真实数据 / mock 模拟
                "data_mode": data_mode,
                "is_cached": data_mode == "cache",
                "cache_age_seconds": (
                    None if data_mode != "cache" or age is None else round(float(age), 1)
                ),
                "cache_label": (
                    "缓存数据 · 更新于 " + cache_age_text(age)
                    if data_mode == "cache" else ""
                ),
                "previous": (
                    None
                    if quote.previous is None
                    else f"{quote.previous:,.{ind.decimals}f}{ind.unit}"
                ),
            }
        )
    out = {
        "fetched_at": snapshot.fetched_at.strftime("%Y-%m-%d %H:%M:%S"),
        "live_count": snapshot.live_count,
        "fresh_count": snapshot.fresh_count,
        "cached_count": snapshot.cached_count,
        "mock_count": snapshot.mock_count,
        "notes": snapshot.notes,
        "cards": cards,
        "section_titles": list(SECTION_TITLES),
    }
    if snapshot.meta:
        out["source_health"] = dict(snapshot.meta)
    return out
