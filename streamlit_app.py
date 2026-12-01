"""手机优先的 Streamlit 版金融监控驾驶舱。

设计目标
--------
1. **复用桌面版的数据层**：分级抓取、缓存保活、退避、阈值自学习、三维评分、
   危机雷达、干支时间轴全部沿用 ``tiered`` / ``market_data`` / ``crisis_radar``
   等模块，不复制任何一份行情逻辑。
2. **竖屏优先**：单列大卡 + 响应式网格，字号与间距按 375~430px 宽度调过；
   桌面打开时自动居中成 720px 的驾驶舱。
3. **云端可跑**：只依赖 streamlit + pandas + altair + yfinance + certifi，
   不碰 tkinter，也不依赖本地磁盘缓存文件（缓存只作加速，丢失不影响展示）。

运行
----
    streamlit run streamlit_app.py
"""
from __future__ import annotations

import html
import os
import threading
import time
from datetime import datetime
from typing import Any, Mapping

import altair as alt
import pandas as pd
import streamlit as st

from adaptive import anomaly_thresholds, build_thresholds_payload, rules_from_payload, threshold_meta
from crisis_radar import build_radar_payload
from ganzhi import build_ganzhi_payload
from history import build_series_map
from intraday import detect_anomalies, derive_profile, refresh_profile_options
from macro_cycle import build_macro_payload
from market_data import MockEngine, snapshot_to_dict
from tiered import TieredFetcher

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
APP_TITLE = "金融监控驾驶舱"
APP_ICON = "📈"

CORE_KEYS: tuple[str, ...] = ("vix", "tnx", "gold_silver_ratio", "ndx")
MINOR_KEYS: tuple[str, ...] = ("dxy", "gold", "silver", "btc")

OFFLINE = os.environ.get("FM_OFFLINE", "").strip() in {"1", "true", "True"}
THRESHOLD_TTL = 1800.0        # 阈值自学习 30 分钟重算一次即可
BACKTEST_TTL = 300.0          # 历史同构度 5 分钟重算一次（重计算）
SERIES_TTL = 900.0            # 180 天走势 15 分钟重读一次

TONE_CLASS = {
    "red": "bad", "danger": "bad", "crit": "bad",
    "orange": "warn", "warn": "warn", "gold": "gold",
    "purple": "purple", "green": "good", "neutral": "plain", "blue": "accent",
}
TONE_COLOR = {
    "bad": "#e0533d", "warn": "#d1a24a", "gold": "#c9a227",
    "purple": "#a371f7", "good": "#3fa87a", "accent": "#58a6ff", "plain": "#8b949e",
}


def esc(value: Any) -> str:
    """HTML 转义，所有插进模板的动态文本都要过一遍。"""
    return html.escape("" if value is None else str(value))


def tone_class(tone: str | None) -> str:
    """把数据层的语义色名映射成 CSS 类名。"""
    return TONE_CLASS.get(str(tone or "neutral"), "plain")


# ---------------------------------------------------------------------------
# 数据层：单例 + 线程安全
# ---------------------------------------------------------------------------
class CloudState:
    """进程级共享状态：一个分级抓取器 + 各类缓存 + 上一次的异动上下文。

    Streamlit 每次交互都会重跑脚本，若把 ``TieredFetcher`` 放在会话里，每次
    刷新都会重建实例、丢掉退避与缓存状态。这里用 ``st.cache_resource`` 托底，
    同一进程内所有手机 / 电脑会话共享一份抓取器，既省请求也保证节流生效。
    """

    def __init__(self) -> None:
        self.fetcher = TieredFetcher(
            offline=OFFLINE,
            engine=MockEngine(),
            tick_seconds=60.0,
            background_slow=True,
        )
        self.lock = threading.Lock()
        self.prev_cards: dict[str, Any] = {}
        self.prev_score: float | None = None
        self.anomalies: dict[str, Any] = {
            "available": True, "active": False, "level": "none",
            "reasons": [], "headline": "", "is_demo": False,
        }
        self.rules_map: dict[str, Any] = {}
        self.thresholds: dict[str, Any] = {}
        self.threshold_meta: dict[str, str] = {}
        self._threshold_at = 0.0
        self.backtest: dict[str, Any] = {}
        self._backtest_running = False
        self._backtest_at = 0.0
        self._backtest_error = ""
        self._ganzhi: tuple[str, dict[str, Any]] | None = None
        self._macro: tuple[str, dict[str, Any]] | None = None
        self.payload: dict[str, Any] = {}
        self.built_at = 0.0

    # -- 子链路 ------------------------------------------------------------
    def ensure_thresholds(self) -> None:
        """30 分钟内只学习一次阈值，失败时静默退回固定阈值。"""
        if self.thresholds and time.monotonic() - self._threshold_at < THRESHOLD_TTL:
            return
        try:
            payload = build_thresholds_payload(offline=OFFLINE)
            self.thresholds = payload
            self.rules_map = rules_from_payload(payload)
            self.threshold_meta = threshold_meta(payload)
            self._threshold_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001 - 学习失败不能挡住行情
            self.thresholds = {}
            self.rules_map = {}
            self.threshold_meta = {}
            self._threshold_at = time.monotonic()
            st.session_state["_threshold_error"] = f"{type(exc).__name__}: {exc}"

    def ganzhi(self) -> dict[str, Any]:
        """按公历日期缓存干支时间轴（纯本地计算，跨零点自动换新）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if self._ganzhi is not None and self._ganzhi[0] == today:
            return dict(self._ganzhi[1])
        payload = build_ganzhi_payload()
        self._ganzhi = (today, payload)
        return dict(payload)

    def macro(self) -> dict[str, Any]:
        """按公历日期缓存三元九运 + 天道定性。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if self._macro is not None and self._macro[0] == today:
            return dict(self._macro[1])
        payload = build_macro_payload()
        self._macro = (today, payload)
        return dict(payload)

    def refresh_backtest(self, live_values: Mapping[str, Any]) -> None:
        """后台线程重算历史同构度（最多 5 分钟一次），绝不阻塞手机端首屏。"""
        now = time.monotonic()
        if self._backtest_running or now - self._backtest_at < BACKTEST_TTL:
            return
        self._backtest_running = True
        self._backtest_at = now

        def runner() -> None:
            try:
                from backtest import build_backtest_payload

                payload = build_backtest_payload(offline=OFFLINE, live_values=dict(live_values))
                if payload.get("available"):
                    self.backtest = payload
                    self._backtest_error = ""
                else:
                    self._backtest_error = str(payload.get("reason") or "回测暂不可用")
            except Exception as exc:  # noqa: BLE001 - 回测失败只影响折叠区
                self._backtest_error = f"{type(exc).__name__}: {exc}"
            finally:
                self._backtest_running = False

        threading.Thread(target=runner, daemon=True, name="cloud-backtest").start()

    # -- 主链路 ------------------------------------------------------------
    def load(self, seconds: float, force: bool = False) -> dict[str, Any]:
        """抓一轮行情并组装完整展示 payload。

        Args:
            seconds: 当前刷新档位周期，用于给分级抓取器设定 fast 档节奏。
            force: 手动刷新。标准档会立即请求，慢档仍受 300 秒节流保护。

        Returns:
            含 cards / radar / multi_period / ganzhi / macro / health 的字典。
        """
        with self.lock:
            self.fetcher.set_tick(seconds)
            self.ensure_thresholds()
            snapshot = self.fetcher.refresh(force=force)
            data = snapshot_to_dict(snapshot, self.rules_map, self.threshold_meta)
            data["initial"] = False
            data["mode"] = "强制模拟" if OFFLINE else "实时优先"
            data["fetched_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            cards = data.get("cards") or []
            live_values = {
                card["key"]: card["raw_value"]
                for card in cards
                if isinstance(card, dict) and card.get("raw_value") is not None
            }
            self.refresh_backtest(live_values)

            ganzhi = self.ganzhi()
            radar = build_radar_payload(
                cards=cards, backtest=self.backtest, ganzhi_payload=ganzhi
            )
            anomalies = detect_anomalies(
                cards=cards,
                radar=radar,
                previous_cards=self.prev_cards,
                previous_score=self.prev_score,
                thresholds=anomaly_thresholds(self.thresholds),
            )
            self.prev_cards = {
                card["key"]: card.get("raw_value")
                for card in cards
                if isinstance(card, dict) and card.get("raw_value") is not None
            }
            score = radar.get("risk_score")
            self.prev_score = float(score) if score is not None else None
            self.anomalies = anomalies

            data["ganzhi"] = ganzhi
            data["macro"] = self.macro()
            data["crisis_radar"] = radar
            data["multi_period"] = dict(radar.get("periods") or {})
            data["anomalies"] = anomalies
            data["source_health"] = self.fetcher.health()
            data["backtest"] = dict(self.backtest)
            data["backtest_error"] = self._backtest_error
            data["thresholds"] = dict(self.thresholds)
            self.payload = data
            self.built_at = time.monotonic()
            return data


@st.cache_resource(show_spinner=False)
def get_state() -> CloudState:
    """返回进程级单例状态（所有会话共享同一个抓取器）。"""
    return CloudState()


@st.cache_data(ttl=SERIES_TTL, show_spinner=False)
def get_series() -> dict[str, Any]:
    """读取 180 天日线序列（15 分钟缓存，避免每轮重解析历史 JSON）。"""
    return build_series_map(offline=OFFLINE)


# ---------------------------------------------------------------------------
# 样式
# ---------------------------------------------------------------------------
CSS = """
<style>
  .stApp, [data-testid="stAppViewContainer"] { background:#0d1117; }
  header[data-testid="stHeader"] { display:none; }
  .block-container, [data-testid="stMainBlockContainer"] {
    max-width: 720px; padding: 0.7rem 0.9rem 3rem;
  }
  [data-testid="stCaptionContainer"], .stCaption { color:#6b7787 !important; font-size:10.5px; }
  .fm-title { font-size:16px; font-weight:700; letter-spacing:.5px; color:#e6edf3;
    display:flex; align-items:baseline; gap:7px; margin-bottom:8px; }
  .fm-title span.sub { font-size:9.5px; color:#5f6b7a; letter-spacing:1px; font-weight:500; }
  .fm-top { display:flex; flex-wrap:wrap; gap:5px 10px; align-items:baseline;
    color:#8b949e; font-size:11px; margin:4px 0 8px; }
  .fm-top b { color:#e6edf3; font-weight:600; }
  .fm-dot { width:7px; height:7px; border-radius:50%; display:inline-block; margin-right:5px; }
  .fm-dot.live { background:#3fa87a; box-shadow:0 0 6px #3fa87a; }
  .fm-dot.cache { background:#d1a24a; }
  .fm-dot.mock { background:#8b949e; }

  .fm-hero { background:linear-gradient(140deg,#18202d 0%,#101722 70%);
    border:1px solid #2b3444; border-radius:16px; padding:15px 16px 13px; margin-bottom:12px; }
  .fm-hero-top { display:flex; align-items:flex-end; gap:10px; }
  .fm-score { font-size:52px; line-height:1; font-weight:700; letter-spacing:-1px;
    font-variant-numeric:tabular-nums; }
  .fm-score small { font-size:13px; color:#8b949e; font-weight:500; margin-left:4px; }
  .fm-verdict { font-size:13px; line-height:1.55; margin-top:9px; }
  .fm-periods { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:8px; margin-top:13px; }
  .fm-pill { background:#0f1721; border:1px solid #26303f; border-radius:10px; padding:8px 9px; }
  .fm-pill .k { font-size:10.5px; color:#8b949e; display:flex; justify-content:space-between; }
  .fm-pill .v { font-size:20px; font-weight:700; margin-top:3px; font-variant-numeric:tabular-nums; }
  .fm-track { height:3px; background:#222c3a; border-radius:2px; margin-top:6px; overflow:hidden; }
  .fm-track i { display:block; height:100%; border-radius:2px; }

  .fm-grid { display:grid; gap:10px; grid-template-columns:1fr; }
  .fm-grid.two { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .fm-card { background:#141b26; border:1px solid #26303f; border-radius:14px;
    padding:12px 13px 11px; position:relative; }
  .fm-card .hd { display:flex; justify-content:space-between; align-items:center; gap:8px; }
  .fm-card .nm { font-size:12px; color:#c9d4e3; font-weight:600; letter-spacing:.2px; }
  .fm-badge { font-size:9.5px; padding:1px 6px; border-radius:99px; border:1px solid #2b3444;
    color:#8b949e; white-space:nowrap; }
  .fm-badge.live { color:#3fa87a; border-color:rgba(63,168,122,.55); }
  .fm-badge.cache { color:#d1a24a; border-color:rgba(209,162,74,.55); }
  .fm-badge.mock { color:#9aa4b2; border-color:#3a4453; }
  .fm-v { font-size:30px; font-weight:700; line-height:1.15; margin-top:7px;
    font-variant-numeric:tabular-nums; letter-spacing:-.5px; }
  .fm-grid.two .fm-v { font-size:22px; }
  .fm-d { font-size:12.5px; margin-top:2px; font-variant-numeric:tabular-nums; }
  .fm-st { font-size:11px; color:#8b949e; margin-top:5px; }
  .fm-meta { font-size:9.5px; color:#5f6b7a; margin-top:6px; line-height:1.5; }
  .fm-cache { font-size:9.5px; color:#d1a24a; margin-top:5px; display:inline-block;
    border:1px dashed rgba(209,162,74,.45); border-radius:6px; padding:1px 6px; }

  .fm-bad { color:#e0533d; } .fm-good { color:#3fa87a; } .fm-warn { color:#d1a24a; }
  .fm-gold { color:#c9a227; } .fm-purple { color:#a371f7; } .fm-accent { color:#58a6ff; }
  .fm-plain { color:#9aa4b2; }

  .fm-sec { font-size:12px; color:#8b949e; margin:16px 0 8px; letter-spacing:1px;
    display:flex; align-items:center; gap:8px; }
  .fm-sec::after { content:""; flex:1; height:1px; background:#222c3a; }

  .fm-alert { border-radius:12px; padding:11px 13px; margin-bottom:11px; font-size:12px;
    line-height:1.6; border:1px solid rgba(224,83,61,.45); background:rgba(224,83,61,.08); }
  .fm-alert.warn { border-color:rgba(209,162,74,.45); background:rgba(209,162,74,.08); }
  .fm-alert b { color:#e6edf3; }

  .fm-line { background:#141b26; border:1px solid #26303f; border-radius:14px;
    padding:12px 13px; font-size:12px; line-height:1.7; }
  .fm-line .axis { font-size:17px; font-weight:700; color:#c9a227; letter-spacing:1px; }
  .fm-line .sub { color:#8b949e; margin-top:6px; font-size:11.5px; }
  .fm-line .sub b { color:#c9d4e3; }

  .fm-checks { margin-top:4px; }
  .fm-check { display:flex; gap:8px; padding:7px 0; border-bottom:1px dashed #222c3a; font-size:11.5px; }
  .fm-check:last-child { border-bottom:0; }
  .fm-check .flag { flex:0 0 auto; width:14px; text-align:center; }
  .fm-check .txt { color:#8b949e; } .fm-check .txt b { color:#c9d4e3; font-weight:600; }

  .fm-table { width:100%; border-collapse:collapse; font-size:10.5px; }
  .fm-table th, .fm-table td { padding:5px 4px; border-bottom:1px solid #222c3a; text-align:left; }
  .fm-table th { color:#5f6b7a; font-weight:600; }
  .fm-table td { color:#c9d4e3; font-variant-numeric:tabular-nums; }
  .fm-scroll { overflow-x:auto; -webkit-overflow-scrolling:touch; }

  .fm-note { font-size:10px; color:#5f6b7a; line-height:1.7; margin-top:8px; }

  div[data-testid="stVerticalBlock"] { gap: 0.5rem; }
  div[data-testid="stButton"] > button {
    width:auto; min-height:0; padding:4px 13px; font-size:12px; border-radius:8px;
    line-height:1.6;
  }
  div[data-testid="stButton"] { margin: -2px 0 4px; }
  .vega-embed, .vega-embed canvas, .vega-embed svg { background: transparent !important; }
  div[data-testid="stSelectbox"] label { display:none; }
  div[data-testid="stExpander"] details { border-radius:12px; border-color:#26303f; }
  div[data-testid="stExpander"] summary { font-size:12px; }

  @media (max-width: 430px) {
    .block-container, [data-testid="stMainBlockContainer"] { padding: 0.6rem 0.7rem 2.4rem; }
    .fm-score { font-size:46px; }
    .fm-v { font-size:27px; }
    .fm-grid.two .fm-v { font-size:20px; }
    .fm-card { padding:11px 11px 10px; }
  }
  @media (min-width: 560px) {
    .fm-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  }
  footer, #MainMenu { visibility: hidden; }
</style>
"""


def inject_css() -> None:
    """注入移动优先的样式表。"""
    st.markdown(CSS, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# 片段渲染
# ---------------------------------------------------------------------------
def section(title: str) -> None:
    """小标题分隔线。"""
    st.markdown(f'<div class="fm-sec">{esc(title)}</div>', unsafe_allow_html=True)


def card_html(card: Mapping[str, Any], compact: bool = False) -> str:
    """把一张行情卡片渲染成 HTML（含数据口径与缓存年龄）。"""
    mode = str(card.get("data_mode") or ("mock" if card.get("is_mock") else "live"))
    badge_text = {"cache": "缓存", "mock": "模拟"}.get(mode, "实时")
    if card.get("threshold_mode") == "learned":
        badge_text += " · 自适应"
    change_class = tone_class(card.get("change_tone"))
    status_class = tone_class(card.get("tone"))
    cache_html = ""
    if card.get("is_cached"):
        cache_html = f'<div class="fm-cache">◷ {esc(card.get("cache_label") or "缓存数据")}</div>'
    meta_bits: list[str] = []
    if card.get("threshold_source"):
        meta_bits.append(str(card["threshold_source"]))
    elif card.get("source"):
        meta_bits.append(str(card["source"]))
    meta = " · ".join(bit for bit in meta_bits if bit)
    return (
        f'<div class="fm-card">'
        f'<div class="hd"><span class="nm">{esc(card.get("name"))}</span>'
        f'<span class="fm-badge {esc(mode)}">{esc(badge_text)}</span></div>'
        f'<div class="fm-v">{esc(card.get("value"))}</div>'
        f'<div class="fm-d fm-{change_class}">{esc(card.get("change"))}</div>'
        f'<div class="fm-st">{esc(card.get("status"))}</div>'
        f'<div class="fm-meta">{esc(meta)}</div>'
        f"{cache_html}</div>"
    )


def hero_html(periods: Mapping[str, Any], radar: Mapping[str, Any]) -> str:
    """渲染 C 位综合评分 + 年 / 月 / 日三维条。"""
    score = float(periods.get("score") or radar.get("risk_score") or 0.0)
    level = str(periods.get("level") or radar.get("risk_level") or "low")
    color = TONE_COLOR[tone_class({"high": "warn", "crit": "bad"}.get(level, "good"))]
    verdict = periods.get("verdict") or radar.get("verdict") or {}
    verdict_text = str(verdict.get("text") or radar.get("headline") or "")
    tone = tone_class(verdict.get("tone"))

    cells = []
    for key in ("year", "month", "day"):
        item = (periods.get("periods") or {}).get(key) or {}
        value = float(item.get("score") or 0.0)
        cell_color = TONE_COLOR[tone_class(item.get("level"))]
        width = max(2.0, min(100.0, value))
        cells.append(
            f'<div class="fm-pill"><div class="k"><span>{esc(item.get("label") or key)}</span>'
            f'<span>{int(round(float(item.get("weight") or 0) * 100))}%</span></div>'
            f'<div class="v" style="color:{cell_color}">{value:.0f}</div>'
            f'<div class="fm-track"><i style="width:{width:.0f}%;background:{cell_color}"></i></div></div>'
        )
    return (
        f'<div class="fm-hero"><div class="fm-hero-top">'
        f'<div class="fm-score" style="color:{color}">{score:.0f}<small>/100</small></div>'
        f'<div class="fm-verdict fm-{tone}">{esc(verdict_text)}</div></div>'
        f'<div class="fm-periods">{"".join(cells)}</div></div>'
    )


def anomaly_html(anomalies: Mapping[str, Any]) -> str:
    """异动警报条：未命中时返回空串。"""
    if not anomalies.get("active"):
        return ""
    level = "warn" if anomalies.get("level") == "warn" else ""
    lines = []
    for reason in anomalies.get("reasons") or []:
        if isinstance(reason, Mapping):
            label = str(reason.get("label") or "")
            detail = str(reason.get("detail") or "")
            lines.append(esc(f"{label}：{detail}" if detail else label))
        else:
            lines.append(esc(reason))
    body = "<br>".join(line for line in lines if line)
    title = "异动提示 · 留意" if anomalies.get("level") == "warn" else "异动提示 · 关注"
    return (
        f'<div class="fm-alert {level}"><b>{title}</b>'
        f"<div>{body}</div></div>"
    )


def ganzhi_html(ganzhi: Mapping[str, Any], macro: Mapping[str, Any]) -> str:
    """天道背景 + 干支时间轴 + 交节倒计时。"""
    term = ganzhi.get("term") or {}
    term_alert = ganzhi.get("term_alert") or {}
    sub_parts = [esc(term.get("countdown_text") or "")]
    if term_alert.get("active"):
        sub_parts.insert(0, f'<b>{esc(term_alert.get("headline"))}</b>')
    year_alert = ganzhi.get("year_alert") or {}
    if year_alert.get("active"):
        sub_parts.append(f'<b>{esc(year_alert.get("ganzhi"))}年</b> · {esc(year_alert.get("label"))}')
    return (
        f'<div class="fm-line"><div class="axis">{esc(ganzhi.get("timeline_text") or "--")}</div>'
        f'<div class="sub">{esc(macro.get("headline") or "")}</div>'
        f'<div class="sub">{"　·　".join(part for part in sub_parts if part)}</div></div>'
    )


def radar_html(radar: Mapping[str, Any]) -> str:
    """三维共振的三条判定条件。"""
    headline = str(radar.get("headline") or "危机雷达计算中")
    for english, chinese in (("(high)", "（偏高）"), ("(medium)", "（中等）"),
                             ("(low)", "（偏低）"), ("(crit)", "（极高）")):
        headline = headline.replace(english, chinese)
    rows = []
    for item in radar.get("checks") or []:
        hit = bool(item.get("hit") or item.get("passed"))
        color = "#e0533d" if hit else "#3a4453"
        flag = f'<span style="color:{color};font-size:10px">●</span>' if hit else (
            f'<span style="color:{color};font-size:10px">○</span>')
        rows.append(
            f'<div class="fm-check"><span class="flag">{flag}</span>'
            f'<span class="txt"><b>{esc(item.get("label"))}</b> · {esc(item.get("detail"))}</span></div>'
        )
    return (
        f'<div class="fm-line"><div style="font-size:12px;color:#c9d4e3;font-weight:600">'
        f"{esc(headline)}</div>"
        f'<div class="fm-checks">{"".join(rows)}</div>'
        f'<div class="fm-note">{esc(radar.get("disclaimer") or "")}</div></div>'
    )


def health_table(health: Mapping[str, Any]) -> str:
    """数据源健康度：档位 / 口径 / 年龄 / 连续失败。"""
    rows = []
    for item in health.get("items") or []:
        mode = str(item.get("mode") or "mock")
        label = {"fresh": "实时", "cache": "缓存", "mock": "模拟"}.get(mode, mode)
        color = TONE_COLOR["good"] if mode == "fresh" else (
            TONE_COLOR["warn"] if mode == "cache" else TONE_COLOR["plain"])
        paused = f' · 暂停 {int(round((item.get("retry_in_seconds") or 0) / 60))} 分' if item.get("paused") else ""
        rows.append(
            f'<tr><td>{esc(item.get("name"))}</td>'
            f'<td style="color:#5f6b7a">{esc(item.get("tier_label"))}</td>'
            f'<td style="color:{color}">{label}{paused}</td>'
            f'<td>{esc(item.get("age_text"))}</td>'
            f'<td>{int(item.get("failures") or 0)} 次</td></tr>'
        )
    return (
        '<div class="fm-scroll"><table class="fm-table"><thead><tr>'
        '<th>指标</th><th>档位</th><th>口径</th><th>数据年龄</th><th>连续失败</th>'
        f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


def series_chart(series: Any, height: int = 170) -> alt.Chart:
    """把 HistorySeries 画成涨红跌绿的面积图（窄屏只保留 3 个横向刻度）。"""
    frame = pd.DataFrame({
        "日期": pd.to_datetime(series.dates),
        "数值": series.values,
    })
    rising = frame["数值"].iloc[-1] >= frame["数值"].iloc[0]
    color = "#e0533d" if rising else "#3fa87a"   # A 股惯例：涨红跌绿
    base = alt.Chart(frame).encode(
        x=alt.X(
            "日期:T",
            axis=alt.Axis(format="%m月", tickCount=4, title=None, domain=False,
                          ticks=False, grid=False, labelColor="#6b7787",
                          labelFontSize=9, labelPadding=4),
        ),
        y=alt.Y("数值:Q", scale=alt.Scale(zero=False, nice=True),
                axis=alt.Axis(labels=False, ticks=False, title=None, grid=False)),
        tooltip=[alt.Tooltip("日期:T", title="日期", format="%Y-%m-%d"),
                 alt.Tooltip("数值:Q", title="数值", format=",.2f")],
    )
    # 只用折线不用面积：DXY / 10Y 这类窄幅指标用面积填充会变成一整块实心色，
    # 反而看不清波动，折线在手机小屏上更诚实也更清晰。
    return (base.mark_line(color=color, strokeWidth=1.8)
            .properties(height=height).configure_view(strokeOpacity=0))


def show_chart(chart: alt.Chart) -> None:
    """按当前 Streamlit 版本选择「撑满宽度」的写法，避免弃用告警。"""
    try:
        st.altair_chart(chart, width="stretch")
    except TypeError:  # 1.49 之前的版本只认 use_container_width
        st.altair_chart(chart, use_container_width=True)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
def profile_selector() -> dict[str, Any]:
    """顶部的刷新档位选择（默认 1 分钟，支持 ?p=15s 深链）。

    手机上用 ``st.segmented_control`` 一行放下三档；老版本 Streamlit 退回
    横向 radio，功能一致只是占位略高。
    """
    options = refresh_profile_options()
    keys = [item["key"] for item in options]
    # 360px 窄屏上三档必须能放进一行，所以这里只显示「5 分钟 / 1 分钟 / 15 秒」，
    # 「极稳 / 平衡 / 激进」的完整说明保留在数据状态行里。
    short_labels = {"5m": "5 分钟", "1m": "1 分钟", "15s": "15 秒"}
    labels = {item["key"]: short_labels.get(item["key"], item["label"]) for item in options}
    query_key = str(st.query_params.get("p") or "")
    default_key = query_key if query_key in keys else "1m"
    if "profile_key" not in st.session_state or st.session_state["profile_key"] not in keys:
        st.session_state["profile_key"] = default_key

    if hasattr(st, "segmented_control"):
        chosen = st.segmented_control(
            "刷新频率",
            options=keys,
            default=st.session_state["profile_key"],
            format_func=lambda key: labels[key],
            label_visibility="collapsed",
        )
        if chosen is None:                 # 再点一次当前档位会取消选择
            chosen = st.session_state["profile_key"]
    else:
        chosen = st.radio(
            "刷新频率",
            options=keys,
            index=keys.index(st.session_state["profile_key"]),
            format_func=lambda key: labels[key],
            horizontal=True,
            label_visibility="collapsed",
        )
    st.session_state["profile_key"] = chosen
    return derive_profile(chosen)


def topbar(data: Mapping[str, Any], profile: Mapping[str, Any], age: float) -> None:
    """更新时间 / 数据口径计数 / 当前档位。"""
    fresh = int(data.get("fresh_count") or 0)
    cached = int(data.get("cached_count") or 0)
    mock = int(data.get("mock_count") or 0)
    if mock:
        dot, text = "mock", f"模拟 {mock}"
    elif cached:
        dot, text = "cache", f"缓存 {cached}"
    else:
        dot, text = "live", f"实时 {fresh}"
    st.markdown(
        f'<div class="fm-top">'
        f'<span><span class="fm-dot {dot}"></span>{text} / 共 {fresh + cached + mock}</span>'
        f'<span>更新 <b>{esc(data.get("fetched_at", "--"))}</b></span>'
        f'<span>{esc(profile.get("label"))} · {int(profile.get("seconds") or 0)}s</span>'
        f'<span>本轮 {age:.0f}s 前</span></div>',
        unsafe_allow_html=True,
    )


def render_body() -> None:
    """一次完整渲染：抓数 → 顶部 → 卡片 → 图表 → 折叠区。"""
    state = get_state()
    profile = derive_profile(st.session_state.get("profile_key", "1m"))
    force = bool(st.session_state.pop("_force_once", False))

    with st.spinner("正在抓取行情（多数据源 + 缓存保活）…"):
        try:
            data = state.load(float(profile["seconds"]), force=force)
        except Exception as exc:  # noqa: BLE001 - 云端任何异常都要给出可读提示
            st.error(f"行情抓取失败：{type(exc).__name__}: {exc}")
            return

    age = max(0.0, time.monotonic() - state.built_at)
    topbar(data, profile, age)

    if data.get("anomalies"):
        st.markdown(anomaly_html(data["anomalies"]), unsafe_allow_html=True)

    periods = data.get("multi_period") or {}
    radar = data.get("crisis_radar") or {}
    if periods or radar:
        st.markdown(hero_html(periods, radar), unsafe_allow_html=True)

    cards = {card["key"]: card for card in data.get("cards") or [] if isinstance(card, dict)}

    section("核心四指标")
    st.markdown(
        '<div class="fm-grid">'
        + "".join(card_html(cards[key]) for key in CORE_KEYS if key in cards)
        + "</div>",
        unsafe_allow_html=True,
    )

    section("次要指标")
    st.markdown(
        '<div class="fm-grid two">'
        + "".join(card_html(cards[key], compact=True) for key in MINOR_KEYS if key in cards)
        + "</div>",
        unsafe_allow_html=True,
    )

    # --- 180 天走势 -------------------------------------------------------
    section("180 天走势")
    try:
        series_map = get_series()
    except Exception as exc:  # noqa: BLE001 - 走势失败不影响卡片
        series_map = {}
        st.caption(f"走势数据暂不可用：{type(exc).__name__}")
    if series_map:
        names = {key: cards[key]["name"] for key in series_map if key in cards}
        pick = st.selectbox(
            "选择指标", options=list(names.keys()),
            format_func=lambda key: names.get(key, key),
            label_visibility="collapsed",
        )
        series = series_map.get(pick)
        if series is not None and getattr(series, "points", 0) >= 2:
            show_chart(series_chart(series))
            change = (series.values[-1] / series.values[0] - 1) * 100 if series.values[0] else 0.0
            st.caption(
                f"{series.dates[0]} → {series.dates[-1]} · {series.points} 个交易日 · "
                f"区间 {change:+.2f}% · 来源 {series.source}"
                + ("（模拟序列）" if getattr(series, "is_mock", False) else "")
            )
        else:
            st.caption("该指标暂无可用的历史日线")

    # --- 天道背景 ---------------------------------------------------------
    section("天道背景 · 时间轴")
    st.markdown(
        ganzhi_html(data.get("ganzhi") or {}, data.get("macro") or {}),
        unsafe_allow_html=True,
    )

    # --- 危机雷达 ---------------------------------------------------------
    section("跨时空危机雷达")
    st.markdown(radar_html(radar), unsafe_allow_html=True)

    # --- 折叠区 -----------------------------------------------------------
    with st.expander("数据源健康度 · 分级抓取 / 缓存保活 / 退避", expanded=False):
        st.markdown(health_table(data.get("source_health") or {}), unsafe_allow_html=True)
        st.caption(
            "快速档（金银 / BTC / 纳指）跟随界面节奏；VIX 不低于 60 秒；"
            "DXY / 10Y 固定 5 分钟且由后台线程请求。抓取失败沿用上次真实值，"
            "连续失败 3 次暂停 10 分钟。"
        )

    with st.expander("历史同构度 · 与 2000 / 2008 危机逐日比对", expanded=False):
        backtest = data.get("backtest") or {}
        if not backtest.get("available"):
            st.caption(data.get("backtest_error") or "回测计算中，稍后自动出现结果")
        else:
            st.markdown(
                f"**相似度 {float(backtest.get('score') or 0):.1f} / 100** · "
                f"最像 **{esc(backtest.get('match_date_cn'))}**（{esc(backtest.get('crisis'))}）"
            )
            for item in (backtest.get("top_matches") or [])[:3]:
                st.caption(
                    f"{item.get('date_cn')} · 综合 {float(item.get('score') or 0):.1f}"
                    f" · {item.get('crisis')}"
                )
            st.caption(str(backtest.get("disclaimer") or ""))

    with st.expander("阈值自学习 · 分位数标定", expanded=False):
        thresholds = data.get("thresholds") or {}
        items = thresholds.get("items") or []
        if not items:
            st.caption("阈值学习暂不可用，当前使用固定阈值")
        else:
            rows = [
                f"| {item.get('name')} | {item.get('samples', 0)} | "
                f"{item.get('value_text') or item.get('value')} | {'已应用' if item.get('applied') else '未应用'} |"
                for item in items
            ]
            st.markdown("| 指标 | 样本 | 学习阈值 | 状态 |\n| --- | --- | --- | --- |\n" + "\n".join(rows))

    st.markdown(
        '<div class="fm-note">数据来自公开免费接口，可能延迟或缺失；'
        "评分与玄学周期均为启发式提示，不构成投资建议。"
        f"本页 {esc(data.get('mode', '实时优先'))} · 生成于 {esc(data.get('fetched_at', '--'))}</div>",
        unsafe_allow_html=True,
    )


_FRAGMENTS: dict[int, Any] = {}


def _auto_fragment(seconds: int) -> Any:
    """按周期缓存 fragment 包装器，避免每次 rerun 生成新元素导致闪烁。"""
    wrapper = _FRAGMENTS.get(seconds)
    if wrapper is None:
        @st.fragment(run_every=f"{seconds}s")
        def wrapper() -> None:
            render_body()

        _FRAGMENTS[seconds] = wrapper
    return wrapper


def main() -> None:
    """页面入口。"""
    st.set_page_config(
        page_title=APP_TITLE,
        page_icon=APP_ICON,
        layout="centered",
        initial_sidebar_state="collapsed",
    )
    inject_css()

    st.markdown(
        f'<div class="fm-title">{APP_TITLE}<span class="sub">STREAMLIT · V5.1</span></div>',
        unsafe_allow_html=True,
    )

    profile = profile_selector()

    # ?offline=1 强制模拟数据：云端不方便改环境变量时，用链接就能演示离线效果
    if str(st.query_params.get("offline") or "") in {"1", "true", "yes"}:
        get_state().fetcher.set_offline(True)
        st.caption("当前为离线演示模式（?offline=1），所有数值均为模拟。")

    if st.button("↻ 立即刷新", key="force_refresh"):
        st.session_state["_force_once"] = True
        st.rerun()

    if hasattr(st, "fragment"):
        _auto_fragment(int(profile["seconds"]))()
    else:  # 老版本 Streamlit：至少保证能看，需手动刷新
        render_body()
        st.caption("当前 Streamlit 版本不支持自动刷新，请点击「立即刷新」。")


main()
