# -*- coding: utf-8 -*-
"""分级刷新 + 缓存保活 + 指数退避（V5.1 数据抓取层）。

背景问题：
    1. DXY / 10Y 的底层数据本身是「日频」（Yahoo 日线、财政部/FRED 日频），
       用 15~30 秒去请求既拿不到新值，又极易被上游限流；
    2. 一旦抓取失败就直接生成模拟值，会把界面上的真实行情「变成假数据」。

本模块的三条规则：
    - 分级节流：fast（金银/BTC/纳指）跟随界面节奏；standard（VIX）不低于
      60 秒；slow（DXY/10Y）固定 300 秒，且放在独立后台线程里请求，
      绝不阻塞界面刷新；
    - 缓存保活：抓取失败时继续展示上一次成功的真实数据，标记
      ``data_mode="cache"``，界面显示「缓存数据 · 更新于 X 分钟前」；
      只有从未成功过（无任何缓存）时才生成模拟值；
    - 连续失败 3 次 → 暂停该指标 600 秒（退避），期间不再发任何请求。

磁盘缓存 ``quote_cache.json`` 让重启后也能先展示上次的真实数据，
不会一开机就满屏「模拟」。所有状态都可在 ``source_health`` 中查看。
"""
from __future__ import annotations

import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from market_data import INDICATORS, BY_KEY, MockEngine, Quote, Snapshot, derive_gold_silver_ratio

CACHE_FILE = Path(__file__).resolve().parent / "quote_cache.json"

# 档位：名称 -> 最小请求间隔（秒）
TIER_SECONDS: dict[str, float] = {"fast": 15.0, "standard": 60.0, "slow": 300.0}
TIER_LABELS: dict[str, str] = {
    "fast": "快速档 · 跟随界面",
    "standard": "标准档 · ≥60 秒",
    "slow": "慢速档 · 固定 5 分钟",
}
# 每个指标的档位：日频数据不跟着 15 秒节奏空转
KEY_TIERS: dict[str, str] = {
    "gold": "fast",
    "silver": "fast",
    "btc": "fast",
    "ndx": "fast",
    "vix": "standard",
    "dxy": "slow",
    "tnx": "slow",
}

BACKOFF_AFTER = 3          # 连续失败多少次后暂停
BACKOFF_SECONDS = 600.0    # 暂停时长（10 分钟）
MIN_FORCE_GAP = 5.0        # 手动刷新对同一指标的最小间隔，防连点
CACHE_VERSION = 1


def tier_of(key: str) -> str:
    """返回指标的档位；未知指标按 standard 处理。

    Args:
        key: 指标键。

    Returns:
        fast / standard / slow。
    """
    return KEY_TIERS.get(key, "standard")


def format_age(seconds: Any) -> str:
    """把秒数格式化成中文的「多久以前」。

    Args:
        seconds: 距今秒数，可为 None / 非法值。

    Returns:
        如「刚刚」「3 分钟前」「2 小时前」「5 天前」；无法判断时返回「--」。
    """
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "--"
    if not math.isfinite(value) or value < 0:
        return "--"
    if value < 60:
        return "刚刚"
    if value < 3600:
        return f"{max(1, int(round(value / 60)))} 分钟前"
    if value < 86400:
        return f"{int(value // 3600)} 小时前"
    return f"{int(value // 86400)} 天前"


@dataclass
class _TierState:
    """单个指标的抓取状态。

    Attributes:
        quote: 最近一次成功的真实行情（永远不会是模拟值）。
        mock: 最近一次生成的模拟行情，仅在毫无缓存时展示。
        mode: 当前展示口径，fresh / cache / mock。
        last_attempt: 上次请求时刻（monotonic）。
        last_success: 上次成功时刻（monotonic）。
        last_success_wall: 上次成功时刻（墙钟，供缓存年龄跨进程计算）。
        failures: 连续失败次数。
        paused_until: 退避截止时刻（monotonic）。
        last_error: 最近一次失败原因。
    """

    quote: Quote | None = None
    mock: Quote | None = None
    mode: str = "mock"
    last_attempt: float = 0.0
    last_success: float = 0.0
    last_success_wall: datetime | None = None
    failures: int = 0
    paused_until: float = 0.0
    last_error: str = ""


class TieredFetcher:
    """按档位抓取行情：缓存兜底、失败退避、慢档独立线程。

    该类只负责「取数与状态」，不做任何界面判断；``refresh()`` 返回
    :class:`~market_data.Snapshot`，并通过 ``Snapshot.meta`` 暴露每个指标的
    档位、缓存年龄、失败次数与暂停剩余时间。

    Args:
        offline: True 时全部使用模拟数据（显式演示模式）。
        engine: 模拟数据引擎。
        tick_seconds: 界面刷新周期（秒），决定 fast 档的实际请求节奏。
        cache_path: 缓存文件路径；None 表示不落盘（单测用）。
        clock: 单调时钟，单测可注入。
        fetch_fn: 取数函数 ``(Indicator) -> Quote | None``，单测可注入。
        background_slow: True 时慢档在独立线程请求，不阻塞本轮刷新。
    """

    def __init__(
        self,
        offline: bool = False,
        engine: MockEngine | None = None,
        tick_seconds: float = 60.0,
        cache_path: Path | str | None = CACHE_FILE,
        clock: Callable[[], float] | None = None,
        fetch_fn: Callable[[Any], Quote | None] | None = None,
        background_slow: bool = True,
    ) -> None:
        self.offline = bool(offline)
        self.engine = engine or MockEngine()
        self.tick_seconds = max(1.0, float(tick_seconds))
        self.cache_path = None if cache_path is None else Path(cache_path)
        self._clock = clock or time.monotonic
        self._fetch_fn = fetch_fn
        self.background_slow = bool(background_slow)
        self._lock = threading.RLock()
        self._states: dict[str, _TierState] = {
            key: _TierState() for key in KEY_TIERS
        }
        self._slow_running = False
        self._last_saved_sig = ""
        self._load_cache()

    # ------------------------------------------------------------------
    # 缓存读写
    # ------------------------------------------------------------------
    def _load_cache(self) -> None:
        """从磁盘恢复上次成功的真实行情；任何损坏都静默跳过。"""
        if self.cache_path is None or not self.cache_path.exists():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return
        if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
            return
        items = raw.get("items")
        if not isinstance(items, dict):
            return
        now_wall = datetime.now()
        for key, record in items.items():
            state = self._states.get(key)
            if state is None or not isinstance(record, dict):
                continue
            try:
                value = float(record.get("value"))
                ts = datetime.fromisoformat(str(record.get("ts")))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value) or value <= 0:
                continue
            previous = record.get("previous")
            try:
                previous = None if previous is None else float(previous)
            except (TypeError, ValueError):
                previous = None
            change = record.get("change_pct")
            try:
                change = None if change is None else float(change)
            except (TypeError, ValueError):
                change = None
            quote = Quote(
                value=value,
                previous=previous,
                change_pct=change,
                source=str(record.get("source") or "缓存"),
                is_mock=False,
                ts=ts,
                note=str(record.get("note") or ""),
                data_mode="cache",
                age_seconds=max(0.0, (now_wall - ts).total_seconds()),
            )
            state.quote = quote
            state.mode = "cache"
            state.last_success_wall = ts
            # monotonic 无法跨进程换算，用「墙钟年龄」反推一个近似值即可
            state.last_success = self._clock() - quote.age_seconds

    def _save_cache(self) -> None:
        """把成功的真实行情写入磁盘（原子替换，写失败不影响看板）。"""
        if self.cache_path is None:
            return
        items: dict[str, Any] = {}
        with self._lock:
            for key, state in self._states.items():
                quote = state.quote
                if quote is None or quote.is_mock:
                    continue
                items[key] = {
                    "value": quote.value,
                    "previous": quote.previous,
                    "change_pct": quote.change_pct,
                    "source": quote.source,
                    "note": quote.note,
                    "ts": quote.ts.isoformat(timespec="seconds"),
                }
        signature = json.dumps(items, sort_keys=True, ensure_ascii=False)
        if signature == self._last_saved_sig:
            return
        payload = {
            "version": CACHE_VERSION,
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "items": items,
        }
        tmp = self.cache_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.cache_path)
            self._last_saved_sig = signature
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------
    def set_tick(self, seconds: float) -> None:
        """更新界面刷新周期（切换「5 分钟 / 1 分钟 / 15 秒」时调用）。

        Args:
            seconds: 新的刷新周期（秒）；非法值忽略。
        """
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value) or value < 1.0:
            return
        self.tick_seconds = value

    def set_offline(self, offline: bool) -> None:
        """切换强制模拟；关闭后仍可继续复用此前的真实缓存。"""
        with self._lock:
            self.offline = bool(offline)
            if self.offline:
                for state in self._states.values():
                    state.mode = "mock"

    def interval_for(self, key: str) -> float:
        """返回该指标在当前界面节奏下的最小请求间隔。

        Args:
            key: 指标键。

        Returns:
            秒数：fast 跟随界面（下限 15s）、standard ≥60s、slow ≥300s。
        """
        tier = tier_of(key)
        base = TIER_SECONDS[tier]
        return max(base, self.tick_seconds)

    def _due(self, key: str, now: float, force: bool) -> tuple[bool, str]:
        """判断某个指标本轮是否应当发请求。

        Args:
            key: 指标键。
            now: 当前单调时钟。
            force: 是否手动刷新。

        Returns:
            (是否请求, 原因)；原因取 paused / fresh / interval / forced。
        """
        state = self._states[key]
        if state.paused_until > now:
            return False, "paused"
        gap = now - state.last_attempt
        if state.last_attempt <= 0:
            return True, "initial"
        if force:
            # 慢档即使手动刷新也不越过 5 分钟节流，这是「防封」的硬约束
            if tier_of(key) == "slow":
                return gap >= TIER_SECONDS["slow"], "interval"
            return gap >= MIN_FORCE_GAP, "forced"
        return gap >= self.interval_for(key), "interval"

    def _attempt(self, keys: Iterable[str]) -> None:
        """登记请求时刻，避免并发触发时重复请求。"""
        now = self._clock()
        with self._lock:
            for key in keys:
                self._states[key].last_attempt = now

    # ------------------------------------------------------------------
    # 抓取
    # ------------------------------------------------------------------
    def _default_fetch(self, ind: Any) -> Quote | None:
        """默认取数：走 market_data 的降级链，但不接受模拟兜底。"""
        from market_data import fetch_one

        return fetch_one(ind, self.engine, self.offline, allow_mock=False)

    def _fetch(self, key: str) -> Quote | None:
        """抓取单个指标；任何异常都转成 None（视为失败）。"""
        ind = BY_KEY.get(key)
        if ind is None:
            return None
        try:
            quote = (self._fetch_fn or self._default_fetch)(ind)
        except Exception:  # noqa: BLE001 - 任何第三方异常都不能中断刷新
            return None
        if quote is None or quote.is_mock:
            return None
        if not math.isfinite(quote.value) or quote.value <= 0:
            return None
        return quote

    def _apply(self, results: Mapping[str, Quote | None]) -> None:
        """把抓取结果写回状态：成功刷新缓存，失败累计退避。"""
        now = self._clock()
        now_wall = datetime.now()
        changed = False
        with self._lock:
            for key, quote in results.items():
                state = self._states[key]
                if quote is not None:
                    quote.data_mode = "live"
                    quote.age_seconds = 0.0
                    state.quote = quote
                    state.mode = "fresh"
                    state.last_success = now
                    state.last_success_wall = now_wall
                    state.failures = 0
                    state.paused_until = 0.0
                    state.last_error = ""
                    changed = True
                    continue
                state.failures += 1
                state.last_error = state.last_error or "全部数据源均未返回有效值"
                if state.failures >= BACKOFF_AFTER:
                    state.paused_until = now + BACKOFF_SECONDS
                if state.quote is not None and not state.quote.is_mock:
                    state.mode = "cache"
                else:
                    state.mode = "mock"
                    state.mock = self.engine.next_quote(BY_KEY[key])
        if changed:
            self._save_cache()

    def _run_now(self, keys: list[str]) -> None:
        """并发抓取一批指标并写回状态。"""
        if not keys:
            return
        self._attempt(keys)
        if self.offline:
            self._apply({key: None for key in keys})
            return
        with ThreadPoolExecutor(max_workers=min(4, len(keys))) as pool:
            quotes = list(pool.map(self._fetch, keys))
        self._apply(dict(zip(keys, quotes)))

    def _kick_slow(self, keys: list[str]) -> None:
        """标准档 / 慢档后台线程：独立定时器，结果在下次快照轮询时出现。"""
        if not keys or self._slow_running:
            return
        self._attempt(keys)
        if self.offline:
            self._apply({key: None for key in keys})
            return

        def runner() -> None:
            """串行请求慢档指标，避免突然并发多个 HTTPS 连接。"""
            try:
                results: dict[str, Quote | None] = {}
                for key in keys:
                    results[key] = self._fetch(key)
                self._apply(results)
            finally:
                with self._lock:
                    self._slow_running = False

        with self._lock:
            self._slow_running = True
        threading.Thread(target=runner, daemon=True, name="slow-tier").start()

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def refresh(self, force: bool = False) -> Snapshot:
        """按档位执行一轮刷新，并返回可直接展示的快照。

        Args:
            force: True 表示手动刷新（快速/标准档立即请求，慢档仍按 5 分钟节流）。

        Returns:
            含 ``meta``（来源健康度）的 Snapshot；任何指标都不会因失败而变成模拟，
            除非它从未成功抓到过真实数据。
        """
        now = self._clock()
        fast_keys: list[str] = []
        bg_keys: list[str] = []
        with self._lock:
            for key in KEY_TIERS:
                due, _reason = self._due(key, now, force)
                if not due:
                    continue
                # 只有 fast 档会阻塞本轮界面刷新；VIX 与慢档都交给后台线程，
                # 否则 yfinance 的 8 秒硬超时会挤占线程池，把 15 秒档拖成 20 秒以上。
                if tier_of(key) == "fast":
                    fast_keys.append(key)
                else:
                    bg_keys.append(key)

        self._run_now(fast_keys)
        if bg_keys:
            if self.background_slow:
                self._kick_slow(bg_keys)
            else:
                self._run_now(bg_keys)

        # 完全离线时给 slow 档也补一次模拟（否则可能永远是 --）
        if self.offline:
            with self._lock:
                for key, state in self._states.items():
                    if state.mock is None or state.mode != "mock":
                        state.mode = "mock"
                        state.mock = self.engine.next_quote(BY_KEY[key])
        return self.compose()

    def compose(self) -> Snapshot:
        """不发起任何请求，仅按当前状态合成快照（启动占位 / 轮询展示用）。

        Returns:
            Snapshot；尚未取过数的指标按模拟值展示并明确标注。
        """
        now_wall = datetime.now()
        quotes: dict[str, Quote] = {}
        with self._lock:
            for key, state in self._states.items():
                ind = BY_KEY[key]
                if state.mode == "fresh" and state.quote is not None:
                    quotes[key] = replace(state.quote, data_mode="live", age_seconds=0.0)
                elif state.mode == "cache" and state.quote is not None:
                    age = max(0.0, (now_wall - state.quote.ts).total_seconds())
                    quotes[key] = replace(
                        state.quote, data_mode="cache", age_seconds=age,
                        source=state.quote.source.split(" · 缓存")[0],
                    )
                else:
                    if state.mock is None:
                        state.mock = self.engine.next_quote(ind)
                    state.mode = "mock"
                    quotes[key] = replace(state.mock, data_mode="mock", age_seconds=None)
        ratio = derive_gold_silver_ratio(quotes["gold"], quotes["silver"])
        quotes["gold_silver_ratio"] = ratio
        return Snapshot(
            quotes=quotes, fetched_at=datetime.now(),
            notes=[f"{BY_KEY[key].name}={quote.source}" for key, quote in quotes.items()],
            meta=self.health(),
        )

    def health(self) -> dict[str, Any]:
        """返回各指标的档位 / 缓存年龄 / 失败次数 / 退避状态。

        Returns:
            可直接 JSON 序列化的 ``source_health`` 字典。
        """
        now = self._clock()
        now_wall = datetime.now()
        items: list[dict[str, Any]] = []
        counts = {"fresh": 0, "cache": 0, "mock": 0}
        paused_count = 0
        with self._lock:
            for key in KEY_TIERS:
                state = self._states[key]
                ind = BY_KEY[key]
                mode = "mock" if state.quote is None else state.mode
                counts[mode] = counts.get(mode, 0) + 1
                paused = state.paused_until > now
                if paused:
                    paused_count += 1
                age = None
                if state.quote is not None:
                    age = max(0.0, (now_wall - state.quote.ts).total_seconds())
                items.append({
                    "key": key,
                    "name": ind.name,
                    "tier": tier_of(key),
                    "tier_label": TIER_LABELS[tier_of(key)],
                    "interval_seconds": self.interval_for(key),
                    "mode": "mock" if self.offline else mode,
                    "age_seconds": None if age is None else round(age, 1),
                    "age_text": format_age(age) if age is not None else "--",
                    "source": state.quote.source if state.quote is not None else "模拟",
                    "failures": state.failures,
                    "paused": paused,
                    "retry_in_seconds": (
                        max(0.0, round(state.paused_until - now, 1)) if paused else 0.0
                    ),
                    "last_error": state.last_error,
                })
        return {
            "tiers": dict(TIER_LABELS),
            "tier_seconds": dict(TIER_SECONDS),
            "items": items,
            "counts": counts,
            "paused_count": paused_count,
            "backoff_after": BACKOFF_AFTER,
            "backoff_seconds": BACKOFF_SECONDS,
            "tick_seconds": self.tick_seconds,
            "offline": self.offline,
            "cache_file": "" if self.cache_path is None else self.cache_path.name,
        }
