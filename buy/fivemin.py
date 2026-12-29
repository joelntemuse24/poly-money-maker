"""Isolated BTC 5-minute policy; no mintbot import or import-time I/O."""
from __future__ import annotations

import inspect
import json
from contextlib import contextmanager
from copy import deepcopy
import math
import time
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from buy.fivemin_tape import RECORD_EVENTS
from buy.hotpath import TickEffects
from buy.mint_sell import empty_fak_status
from buy.protocol import classify_position, remember_market

DEFAULTS = {
    "fivemin_book_ws": False, "fivemin_book_ws_stale_s": 1.0, "fivemin_poll_s": 0.2, "fivemin_active_window_s": 130,
    "fivemin_book_record": True, "fivemin_book_record_window_s": 150,
    "fivemin_enabled": False, "fivemin_series_slug": "btc-up-or-down-5m",
    "fivemin_binance_url": "wss://stream.binance.com:9443/ws/btcusdt@aggTrade",
    "fivemin_loser_empty_as_zero": True,
    "fivemin_nofill_retry_s": 2.0, "fivemin_max_attempts_per_market": 3,
    "fivemin_shares": 10, "fivemin_buy_limit": 0.99, "fivemin_gate_k": 1.0,
    "fivemin_gap_source": "twap", "fivemin_ttm_min_s": 0.0,
    "sniper_5m_enabled": False,
    "sniper_jump_usd": 25.0,
    "sniper_window_ms": 500,
    "sniper_min_gap_usd": 20.0,
    "sniper_max_ask": 0.97,
    "sniper_min_ask": 0.50,
    "sniper_ttm_min_s": 15,
    "sniper_ttm_max_s": 240,
    "sniper_shares": 10,
    "sniper_use_offset": True,
    "sniper_event_driven": True,
    "sniper_futures_ws_enabled": False,
    "sniper_futures_ws_url": "wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/btcusdt@bookTicker",
    "sniper_extra_ws_enabled": True,
    "sniper_extra_ws_urls": [
        "wss://stream.binance.com:9443/ws/btcusdt@bookTicker",
        "wss://fstream.binance.com/ws/btcusdt@bookTicker",
        "wss://stream.bybit.com/v5/public/linear",
        "wss://ws-feed.exchange.coinbase.com",
        "wss://www.deribit.com/ws/api/v2",
        "wss://ws.kraken.com/v2",
        "wss://ws.bitstamp.net",
    ],
    "sniper_trigger_sources": None,
    "sniper_max_book_age_ms": 1500.0,
    # Gap estimator for the sniper min-gap gate. "e3" anchors each feed's price
    # to the live Chainlink print; "legacy" keeps spot_now + row offset.
    "sniper_gap_estimator": "e3",
    # Live reference for the 5m sniper strike, gap and Chainlink guard.
    # "gamma_binance": Gamma priceToBeat plus Binance spot anchored at the open.
    # "rtds": the previous RTDS strike, E3 gap and live Chainlink guard.
    "sniper_ref_source": "gamma_binance",
    "sniper_e3_feeds": ["binance_spot", "coinbase", "bybit"],
    "sniper_e3_halflife_s": 15.0,
    "sniper_e3_lag_s": 0.5,
    "sniper_e3_max_age_s": 2.0,
    "sniper_e3_offset_max_age_s": 30.0,
    # Pre-order Chainlink side guard: refuses a side whose live RTDS print is
    # already on the other side of the strike. Off by default (fully skipped).
    "sniper_cl_guard": False,
    "sniper_cl_guard_mode": "raw",
    "sniper_cl_max_age_s": 5.0,
    "sniper_cl_min_gap_usd": 0.0,
    # Judge the side by the projected 60s settlement average (not spot) inside
    # the last averaging minute. Default on; false restores the spot guard.
    "sniper_cl_twap_guard": True,
    # Refuse a side whose window move disagrees with it: a spike-and-retrace
    # inside the 500ms window otherwise fires the opposite side.
    "sniper_jump_direction_check": True,
    # Refuse a trigger older than this when it reaches the scan (0 = disabled).
    "sniper_max_trigger_lag_ms": 0.0,
    "rust_hotpath": False,
    "gc_freeze_hotpath": False,
    "gc_hotpath_gen0_threshold": 0, "gc_hotpath_gen2_threshold": 0,
    "gc_hotpath_boundary_collect": False, "gc_hotpath_boundary_offset_s": 2.0,
    "thread_switch_interval_s": 0.0, "tick_lock_short": False,
    "feed_process": False, "feed_process_trigger_ttl_ms": 250,
    "feed_process_status_s": 5.0,
    "fivemin_side98_enabled": False, "fivemin_side98_shares": 20, "fivemin_side98_price": 0.98,
    "fivemin_side98_min_gap_usd": 15.0, "fivemin_side98_max_ttc_s": 60,
    "fivemin_side98_max_adverse_30s_usd": 5.0,
    "fivemin_momentum_block_enabled": False, "fivemin_momentum_max_adverse_30s_usd": 15.0,
    "fivemin_momentum_gate_aware": False,
    "fivemin_loser_max": 0.10, "fivemin_loser_min": 0.01, "fivemin_fav_min": 0.90,
    "fivemin_max_ttm_s": 120, "fivemin_persist_s": 2.0, "fivemin_persist_last_s": 1.0,
    "fivemin_persist_last_window_s": 90, "fivemin_dump_held_below": 0.20,
    "fivemin_dump_other_min": 0.60, "fivemin_dump_persist_s": 3.0,
    "fivemin_dump_limit_offset": 0.20, "fivemin_dump_limit_floor": 0.05,
    "fivemin_min_notional_usd": 1.0, "fivemin_daily_stop_usd": -150.0,
    "fivemin_btc_max_age_s": 3.0, "fivemin_rtds_silent_s": 20.0,
    "fivemin_cash_buffer_usd": 5.0, "fivemin_book_stale_s": 30.0, "fivemin_dry_run": None,
    "fivemin_min_fill_px": 0.95, "fivemin_low_fill_exit": True,
}
EPS = 1e-9
STRIKE_GRACE_S = 5.0
# (slug, side) diagnostic notes kept in memory by ``Strategy._sniper_note``.
SNIPER_NOTE_ENTRIES = 64
# Marks "caller did not supply an ask" for ``_sniper_gate_reject``. Side gates
# always pass one (None when the book is missing), so the field is present
# there; scan-level gates without a side leave it out.
_BEST_ASK_UNSET = object()
# Empty-loser signal valid only if favoured side shows asks at <= cap, where the cap is the
# configured fivemin_buy_limit; #286 fired 5x live into empty asks, FAK rejected.
FIVEMIN_LOSER_EMPTY_MIN_ASK_SHARES = 1.0


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **cfg}


def dry_run(cfg: dict) -> bool:
    value = cfg.get("fivemin_dry_run")
    return bool(cfg.get("dry_run", True) if value is None else value)


def twap60(grid, g_end: int) -> Optional[float]:
    fast = getattr(grid, "twap60", None)
    if callable(fast):
        return fast(g_end)
    values = [grid.price_at(int(g_end) - 10 * j) for j in range(60)]
    return None if any(v is None for v in values) else sum(values) / 60


def market_offset(grid, start: float, strike: float) -> Optional[float]:
    value = twap60(grid, int(round(start * 10)))
    return None if value is None else strike - value


def proxy_price(grid, now: float, offset: Optional[float]) -> Optional[float]:
    if offset is None:
        return None
    value = twap60(grid, math.floor(now * 10) - 5)
    return None if value is None else value + offset


def gate_ratio(proxy: Optional[float], strike: float, favoured: str, ttm: float) -> Optional[float]:
    if proxy is None:
        return None
    return (1 if favoured == "up" else -1) * (proxy - strike) / max(ttm, 0.1)


def local_day(now: float) -> str:
    return datetime.fromtimestamp(now, ZoneInfo("Europe/Dublin")).date().isoformat()


def run_ready(since: Optional[float], ok: bool, now: float, need: float):
    if not ok:
        return None, False
    since = now if since is None else since
    return since, now - since + EPS >= max(0.0, need - 0.1)


def cash_free(balance: Optional[float], sampled_at: Optional[float], now: float,
              reserved: float, spends: list[dict]) -> Optional[float]:
    if balance is None or sampled_at is None or not 0 <= now - sampled_at <= 60:
        return None
    spent = sum(float(row["cost"]) for row in spends if float(row["ts"]) >= sampled_at)
    return balance - reserved - spent


def ask_levels(book: dict) -> list[list[float]]:
    levels = []
    for level in book.get("asks", []):
        if isinstance(level, dict):
            price, size = float(level["price"]), float(level["size"])
        else:
            price, size = map(float, level)
        if math.isfinite(price) and math.isfinite(size) and price > 0 and size > 0:
            levels.append([price, size])
    return sorted(levels, key=lambda level: level[0])


def ask_depth(book: dict, cap: float = 0.99) -> dict:
    levels = [level for level in ask_levels(book) if level[0] <= cap + EPS]
    cum = sum(size for price, size in levels)
    return {"asks_depth": levels,
            "cum_098": sum(size for price, size in levels if price <= 0.98),
            "cum_099": cum}


def _epoch_s(value) -> Optional[float]:
    """Convert epoch milliseconds to epoch seconds; ``None`` passes through."""
    try:
        out = float(value) / 1000.0
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _trigger_lag_ms(info: dict) -> Optional[float]:
    """How old the trigger is at the scan: recv wall stamp minus exchange stamp.

    Both stamps are epoch ms. Returns ``None`` when either is missing, which
    makes the caller skip the cutoff instead of guessing.
    """
    try:
        recv_ms = float(info.get("recv_wall_ms"))
        exchange_ms = float(info.get("ts_ms"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(recv_ms) and math.isfinite(exchange_ms)):
        return None
    return recv_ms - exchange_ms


def order_latency_fields(prepared: dict, result: Optional[dict] = None, *,
                         error: Optional[str] = None,
                         feed_recv: Optional[dict] = None,
                         first_feed: Optional[str] = None) -> dict:
    """Structured per-order latency breakdown for one sniper order (fill, nofill or error)."""
    row, quotes, fav = prepared["row"], prepared["quotes"], prepared["fav"]
    meta = prepared.get("post_meta") or {}
    result = result if isinstance(result, dict) else {}
    timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}

    def _ts(value):
        try:
            out = float(value)
        except (TypeError, ValueError):
            return None
        return out if math.isfinite(out) else None

    def _delta(end, start):
        if end is None or start is None:
            return None
        return round((end - start) * 1000.0, 3)

    # Only the epoch capture is usable here; ``decision_time`` may be perf_counter-based.
    decision_ts = _ts(meta.get("decision_ts"))
    send_ts = _ts(meta.get("send_start_ts"))
    complete_ts = _ts(meta.get("resp_complete_ts"))
    trigger_exchange_ts = _ts(prepared.get("trigger_exchange_ts"))
    trigger_recv_ts = _ts(prepared.get("trigger_recv_ts"))
    filled = float(result.get("shares") or 0.0)
    book_fields = decision_book_fields(quotes.get(fav, {}), prepared["limit"])
    first_seen_ts = _ts(prepared.get("first_seen_ts"))
    fire_event_recv_ts = _ts(prepared.get("fire_event_recv_ts"))
    return {
        "slug": row.get("slug"), "side": fav,
        "feed": prepared.get("trigger_source"),
        "trigger_exchange_ts": trigger_exchange_ts,
        "trigger_recv_ts": trigger_recv_ts,
        "fire_path": prepared.get("fire_path"),
        "fire_event_source": prepared.get("fire_event_source"),
        "fire_event_recv_ts": fire_event_recv_ts,
        "first_seen_ts": first_seen_ts,
        "first_reject_gate": prepared.get("first_reject_gate"),
        "first_reject_detail": prepared.get("first_reject_detail"),
        "first_seen_to_decision_ms": _delta(decision_ts, first_seen_ts),
        "fire_event_to_decision_ms": _delta(decision_ts, fire_event_recv_ts),
        "decision_ts": decision_ts,
        "sign_done_ts": _ts(meta.get("sign_done_ts")),
        "presign_hit": meta.get("presign_hit"),
        "send_start_ts": send_ts,
        "resp_first_byte_ts": _ts(meta.get("resp_first_byte_ts")),
        "resp_complete_ts": complete_ts,
        "server_date": meta.get("server_date"),
        "server_body_ts": meta.get("server_body_ts"),
        "http_status": meta.get("http_status"),
        "recv_to_decision_ms": _delta(decision_ts, trigger_recv_ts),
        "trigger_exchange_to_decision_ms": _delta(decision_ts, trigger_exchange_ts),
        "decision_to_send_ms": _delta(send_ts, decision_ts),
        "send_to_complete_ms": _delta(complete_ts, send_ts),
        "trigger_exchange_to_complete_ms": _delta(complete_ts, trigger_exchange_ts),
        "recv_to_complete_ms": _delta(complete_ts, trigger_recv_ts),
        "transport_ms": timing.get("post"),
        "ask_seen": book_fields.get("decision_best_ask"),
        "limit": prepared["limit"],
        "fill_price": result.get("price"),
        "filled_shares": filled,
        "user_ws_match_ts": prepared.get("user_ws_match_ts"),
        "status": result.get("status") if error is None else f"error:{error}",
        "dry_run": prepared.get("is_dry"),
        "feed_recv": feed_recv,
        "first_feed": first_feed,
        "ttfb_ms": _delta(_ts(meta.get("resp_first_byte_ts")), send_ts),
        "body_ms": _delta(complete_ts, _ts(meta.get("resp_first_byte_ts"))),
        "conn_reused": meta.get("conn_reused"),
        "http_version": meta.get("http_version"),
        "server_timing": meta.get("server_timing"),
        "x_response_time": meta.get("x_response_time"),
        "cf_ray": meta.get("cf_ray"),
        "x_request_id": meta.get("x_request_id"),
        "cf_cache_status": meta.get("cf_cache_status"),
    }


#: Feeds E3 anchors to the live Chainlink print. All three already have a tick
#: ring slot (``buy/feed_process.SOURCE_NAMES``); the config list may add more
#: later without touching the shared-memory layout.
E3_FEED_NAMES = ("binance_spot", "coinbase", "bybit")
#: How far back the lag lookup may walk. ``sniper_e3_lag_s`` is under a second,
#: so a few seconds bounds the shared-ring scan without changing the sample.
E3_LOOKUP_WINDOW_S = 5.0


GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events"
GAMMA_5M_SLUG_PREFIX = "btc-updown-5m-"
SNIPER_REF_GAMMA_BINANCE = "gamma_binance"
SNIPER_REF_RTDS = "rtds"


def uses_gamma_binance(cfg: dict) -> bool:
    source = str(cfg.get("sniper_ref_source") or SNIPER_REF_GAMMA_BINANCE).strip().lower()
    return source != SNIPER_REF_RTDS


def gamma_5m_slug(start) -> str:
    return f"{GAMMA_5M_SLUG_PREFIX}{int(float(start))}"


def parse_gamma_price_to_beat(payload) -> Optional[float]:
    """``eventMetadata.priceToBeat`` from a Gamma ``/events?slug=`` body.

    A missing event, a null ``eventMetadata``, or a cached body with no
    ``priceToBeat`` returns None so the caller keeps polling.
    """
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode()
        except Exception:
            return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    if not isinstance(payload, dict):
        return None
    meta = payload.get("eventMetadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except json.JSONDecodeError:
            return None
    if not isinstance(meta, dict):
        return None
    value = meta.get("priceToBeat")
    if value is None or isinstance(value, bool):
        return None
    number = _finite_float(value)
    if number is None or number <= 0:
        return None
    return number


def gamma_price_to_beat_params(slug: str, now: Optional[float] = None) -> dict:
    stamp = int((time.time() if now is None else float(now)) * 1000.0)
    return {"slug": str(slug), "_": str(stamp)}


def fetch_gamma_price_to_beat(slug: str, *, timeout: float = 5.0,
                              gamma_url: str = GAMMA_EVENTS_URL,
                              now: Optional[float] = None) -> Optional[float]:
    """GET Gamma with a cache-busting query so a cached null is not reused."""
    base = str(gamma_url).rstrip("/")
    if not base.endswith("/events"):
        base = base + "/events"
    query = urllib.parse.urlencode(gamma_price_to_beat_params(slug, now))
    request = urllib.request.Request(
        f"{base}?{query}",
        headers={
            "User-Agent": "poly-money-maker-fivemin/1.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    return parse_gamma_price_to_beat(body)


# Spot bookTicker has no event time, and both Binance feeds write a tick only
# when the price changes. The open price is the last print at or before the
# window start, which can sit outside a 5s window on a quiet book. The ring
# holds 4096 ticks, enough to cover that print for a live 5m window.
BINANCE_OPEN_WINDOW_MS = 900_000.0


def _binance_source_now(grid, source: str, now: float, max_age_s: float) -> Optional[float]:
    tick_fn = getattr(grid, "latest_source_tick", None)
    if not callable(tick_fn):
        return None
    try:
        tick = tick_fn(source)
    except Exception:
        return None
    if not tick or len(tick) < 3:
        return None
    price = _finite_float(tick[2])
    stamp_ms = _finite_float(tick[1] if tick[1] is not None else tick[0])
    if price is None or price <= 0 or stamp_ms is None:
        return None
    if max_age_s > 0 and (float(now) * 1000.0 - stamp_ms) / 1000.0 > max_age_s:
        return None
    return price


def _binance_source_open(grid, source: str, start: float) -> Optional[float]:
    lookup = getattr(grid, "source_price_at", None)
    if not callable(lookup):
        return None
    target_ms = float(start) * 1000.0
    price = None
    try:
        price = lookup(source, target_ms, window_ms=BINANCE_OPEN_WINDOW_MS)
    except TypeError:
        try:
            price = lookup(source, target_ms)
        except Exception:
            price = None
    except Exception:
        price = None
    number = _finite_float(price)
    if number is not None and number > 0:
        return number
    return None


def _cached_binance_open(grid, source: str, start: float, cache) -> Optional[float]:
    """Open price for ``source``. The print at the window start does not change."""
    if isinstance(cache, dict) and source in cache:
        number = _finite_float(cache.get(source))
        if number is not None and number > 0:
            return number
    opened = _binance_source_open(grid, source, start)
    if isinstance(cache, dict) and opened is not None:
        cache[source] = opened
    return opened


def binance_anchor_legs(grid, now: float, start: float, max_age_s: float,
                        open_by_source=None) -> tuple[Optional[float], Optional[float]]:
    """Open and live Binance prices from one source.

    ``binance_spot`` wins only when both legs are usable. A latest tick alone
    is not enough: that source can miss the open print or fail the live age
    check while ``primary`` still has both. ``open_by_source`` holds the
    already-seen open print so a later scan only reads the latest tick.
    """
    incomplete: tuple[Optional[float], Optional[float]] = (None, None)
    for name in ("binance_spot", "primary"):
        opened = _cached_binance_open(grid, name, start, open_by_source)
        spot = _binance_source_now(grid, name, now, max_age_s)
        if opened is not None and spot is not None:
            return opened, spot
        if incomplete == (None, None) and (opened is not None or spot is not None):
            incomplete = (opened, spot)
    return incomplete


def binance_anchor_source(grid) -> Optional[str]:
    """One feed for both anchor legs: ``binance_spot`` when it has a tick, else ``primary``."""
    tick_fn = getattr(grid, "latest_source_tick", None)
    if not callable(tick_fn):
        return None
    for name in ("binance_spot", "primary"):
        try:
            tick = tick_fn(name)
        except Exception:
            tick = None
        if tick is not None:
            return name
    return None


def binance_spot_now(grid, now: float, max_age_s: float) -> Optional[float]:
    source = binance_anchor_source(grid)
    if source is None:
        return None
    return _binance_source_now(grid, source, now, max_age_s)


def binance_spot_at_open(grid, start: float) -> Optional[float]:
    source = binance_anchor_source(grid)
    if source is None:
        return None
    return _binance_source_open(grid, source, start)


def anchored_binance_est(binance_now, price_to_beat, binance_open) -> Optional[float]:
    """``Binance_now + (priceToBeat - Binance_open)``. None if any input is missing."""
    now_px = _finite_float(binance_now)
    strike = _finite_float(price_to_beat)
    open_px = _finite_float(binance_open)
    if now_px is None or strike is None or open_px is None:
        return None
    if now_px <= 0 or strike <= 0 or open_px <= 0:
        return None
    return now_px + (strike - open_px)


def signed_side_gap(side: str, price: float, strike: float) -> float:
    return (1.0 if side == "up" else -1.0) * (float(price) - float(strike))


def gamma_binance_decision(side: str, est: Optional[float], strike: Optional[float], *,
                           min_gap: float = 20.0, guard_on: bool = True,
                           min_cl_gap: float = 0.0) -> tuple[str, Optional[float]]:
    """Gap and guard verdict for the Gamma/Binance substitute.

    Returns ``(reason, gap)`` where reason is ``take``, ``min_gap``,
    ``cl_wrong_side`` or ``est``.
    """
    if est is None or strike is None:
        return "est", None
    gap = signed_side_gap(side, est, strike)
    if gap + EPS < float(min_gap):
        return "min_gap", gap
    if guard_on and gap + EPS < float(min_cl_gap):
        return "cl_wrong_side", gap
    return "take", gap


def _finite_float(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class SniperGapEstimator:
    """E3 gap estimator: per-feed EWMA of ``chainlink - feed(lag)``.

    ``offset_f`` maps each feed onto the Chainlink basis, so the estimate is
    ``mean(latest_price_f + offset_f)`` over fresh feeds. Updates happen only
    when a new Chainlink live sample (new ``obs_ts``) arrives; the hot path only
    reads the cached offsets and the grid's per-source latest tick (O(1)).
    """

    def __init__(self) -> None:
        self._obs_ts: Optional[float] = None
        # feed -> {"offset": float, "obs_ts": float, "wall": float}
        self._offsets: dict[str, dict] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._obs_ts = None
            self._offsets.clear()

    def offsets(self) -> dict:
        """Copy of the per-feed state, for tests and diagnostics."""
        with self._lock:
            return {feed: dict(state) for feed, state in self._offsets.items()}

    @staticmethod
    def aliases(feed: str) -> tuple[str, ...]:
        """``binance_spot`` falls back to ``primary`` when its extra feed is dark."""
        return ("binance_spot", "primary") if feed == "binance_spot" else (feed,)

    @staticmethod
    def feeds(cfg) -> list[str]:
        raw = cfg.get("sniper_e3_feeds")
        if not raw:
            return list(E3_FEED_NAMES)
        if isinstance(raw, str):
            raw = [raw]
        return [str(name) for name in raw if str(name)]

    def update(self, cfg, live, grid, now: float) -> bool:
        """Fold one new Chainlink live sample into every feed's offset.

        Returns True when a new sample was consumed. A sample whose price is
        missing at ``obs_ts - lag`` leaves that feed's offset untouched.
        """
        if live is None or grid is None:
            return False
        obs = _finite_float(getattr(live, "obs_ts", None))
        price = _finite_float(getattr(live, "price", None))
        if obs is None or price is None:
            return False
        if self._obs_ts is not None and obs <= self._obs_ts:
            return False
        lookup = getattr(grid, "source_price_at", None)
        if not callable(lookup):
            return False
        halflife = max(1e-3, float(cfg.get("sniper_e3_halflife_s", 15.0)))
        lag = max(0.0, float(cfg.get("sniper_e3_lag_s", 0.5)))
        target_ms = (obs - lag) * 1000.0
        wall = _finite_float(getattr(live, "recv_ts", None))
        wall = float(now) if wall is None else wall
        feeds = self.feeds(cfg)
        # Look the prices up before taking the state lock: the grid has its own,
        # and the sniper read must never wait behind a grid scan.
        samples = {}
        for feed in feeds:
            for name in self.aliases(feed):
                try:
                    px = _finite_float(lookup(name, target_ms,
                                              window_ms=E3_LOOKUP_WINDOW_S * 1000.0))
                except Exception:
                    px = None
                if px is not None:
                    samples[feed] = price - px
                    break
        with self._lock:
            if self._obs_ts is not None and obs <= self._obs_ts:
                return False
            for feed, sample in samples.items():
                state = self._offsets.get(feed)
                if state is None:
                    self._offsets[feed] = {"offset": sample, "obs_ts": obs, "wall": wall}
                    continue
                dt = obs - float(state["obs_ts"])
                if dt <= 0:
                    continue
                alpha = 1.0 - 0.5 ** (dt / halflife)
                state["offset"] = float(state["offset"]) + alpha * (sample - float(state["offset"]))
                state["obs_ts"] = obs
                state["wall"] = wall
            self._obs_ts = obs
        return True

    def estimate(self, cfg, grid, now: float):
        """``(est_e3, feeds)``; ``est_e3`` is None when no feed qualifies."""
        if grid is None:
            return None, ()
        tick_fn = getattr(grid, "latest_source_tick", None)
        if not callable(tick_fn):
            return None, ()
        max_age = float(cfg.get("sniper_e3_max_age_s", 2.0))
        offset_age = float(cfg.get("sniper_e3_offset_max_age_s", 30.0))
        now_ms = float(now) * 1000.0
        with self._lock:
            offsets = {feed: float(state["offset"]) for feed, state in self._offsets.items()
                       if offset_age <= 0 or float(now) - float(state["wall"]) <= offset_age}
        total = 0.0
        used: list[str] = []
        for feed in self.feeds(cfg):
            offset = offsets.get(feed)
            if offset is None:
                continue
            tick = None
            for name in self.aliases(feed):
                try:
                    tick = tick_fn(name)
                except Exception:
                    tick = None
                if tick is not None:
                    break
            if tick is None:
                continue
            exchange_ms, recv_wall_ms, px = tick
            stamp_ms = exchange_ms if recv_wall_ms is None else recv_wall_ms
            px = _finite_float(px)
            stamp_ms = _finite_float(stamp_ms)
            if px is None or stamp_ms is None:
                continue
            if max_age > 0 and (now_ms - stamp_ms) / 1000.0 > max_age:
                continue
            total += px + offset
            used.append(feed)
        if not used:
            return None, ()
        return total / len(used), tuple(used)


def rtds_compare_fields(prepared: dict) -> dict:
    """Live RTDS/Chainlink print next to the sniper's offset-adjusted estimate.

    Diagnostics only, built after the POST returned. Every field degrades to
    ``None`` and the helper never raises.
    """
    out = {"rtds_price": None, "rtds_obs_ts": None, "rtds_recv_ts": None,
           "rtds_age_ms": None, "offset": None, "est_price": None,
           "rtds_gap_usd": None, "est_minus_rtds_usd": None}
    try:
        prepared = prepared if isinstance(prepared, dict) else {}
        live = prepared.get("rtds_live")
        meta = prepared.get("post_meta") or {}
        row = prepared.get("row") or {}

        def _num(value):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return number if math.isfinite(number) else None

        def _usd(value):
            return None if value is None else round(value, 2)

        price = _num(getattr(live, "price", None))
        obs_ts = _num(getattr(live, "obs_ts", None))
        recv_ts = _num(getattr(live, "recv_ts", None))
        # row["offset"] is set once per market before any sniper decision, so reading
        # it after the POST equals the value the decision used.
        offset = _num(prepared["offset"] if "offset" in prepared else row.get("offset"))
        spot_now = _num(prepared.get("spot_now"))
        strike = _num(row.get("strike"))
        decision_ts = _num(meta.get("decision_ts"))
        fav = prepared.get("fav")
        sign = 1.0 if fav == "up" else -1.0 if fav == "down" else None

        out["rtds_price"] = _usd(price)
        out["rtds_obs_ts"] = obs_ts
        out["rtds_recv_ts"] = recv_ts
        # Echoed unrounded so ``spot_now + offset`` reproduces ``est_price``.
        out["offset"] = offset
        age_ts = recv_ts if recv_ts is not None else obs_ts
        if decision_ts is not None and age_ts is not None:
            out["rtds_age_ms"] = round((decision_ts - age_ts) * 1000.0, 1)
        est_price = None if offset is None or spot_now is None else spot_now + offset
        out["est_price"] = _usd(est_price)
        if price is not None and strike is not None and sign is not None:
            out["rtds_gap_usd"] = _usd(sign * (price - strike))
        if est_price is not None and price is not None:
            out["est_minus_rtds_usd"] = _usd(est_price - price)
    except Exception:
        return {key: None for key in out}
    return out


# Shared constant for gate metadata when ``sniper_cl_guard`` is off, so the
# disabled path only does one dict merge per side.
CL_GUARD_OFF_META = {"cl_gap_usd": None, "cl_age_s": None,
                     "cl_guard_mode": None, "cl_guard_decision": "off",
                     "cl_twap_mode": None, "cl_twap_covered_s": None}

# A settlement average needs the whole 60s window; the feed must retain at
# least that much for a window that opened ~60s ago to still be covered.
SETTLE_WINDOW_S = 60.0
# Retention for the RTDS live prints the projection reads. The guard only needs
# the last averaging window; the spare 30s absorbs a late first print.
SETTLE_HISTORY_S = 90.0
# A first tick later than this inside the window means the feed missed part of
# the elapsed span; the guard then fails open instead of averaging a short slice.
TWAP_COVER_GRACE_S = 5.0


def projected_settlement_average(feed, now_wall: float, ttm: float, spot_now: float):
    """Projected 60s settlement average for a window ending in ``ttm`` seconds.

    Takes the time-weighted mean of the recorded Chainlink prints over the part
    of the averaging window already elapsed and holds ``spot_now`` for the rest.
    Returns ``(avg, covered_s)`` or None when the feed has no usable history.
    """
    window_start = float(now_wall) + float(ttm) - SETTLE_WINDOW_S
    history_fn = getattr(feed, "live_average", None)
    if not callable(history_fn):
        return None
    try:
        result = history_fn(window_start, now_wall)
    except Exception:
        return None
    if not result:
        return None
    avg, _ticks, first_obs, _last_obs, covered = result
    if first_obs > window_start + TWAP_COVER_GRACE_S:
        return None
    remaining = max(0.0, float(ttm))
    total = avg * covered + float(spot_now) * remaining
    span = covered + remaining
    if span <= 0:
        return None
    return total / span, covered


def chainlink_guard_reading(cfg: dict, grid, live, now_wall: float, *,
                            ttm: Optional[float] = None, feed=None) -> dict:
    """Pre-order Chainlink reference for the side guard; computed once per scan.

    ``live`` is ``rtds_feed._live`` (``.price``, ``.obs_ts`` in epoch seconds).
    The helper never raises and only reads cached grid ticks and feed history.

    Inside the last ``SETTLE_WINDOW_S`` seconds before expiry the reference is
    the projected 60s settlement average when ``sniper_cl_twap_guard`` is on:
    markets settle on that average, so a spot print on our side can still lose.
    Outside that window, and with the flag off, the reference is the spot print
    (or its projected nowcast in ``projected`` mode) as before.
    """
    reading = {"cl_spot": None, "cl_ref": None, "cl_age_s": None,
               "cl_guard_mode": None, "cl_guard_decision": "off",
               "cl_twap_mode": None, "cl_twap_covered_s": None}
    if not cfg.get("sniper_cl_guard", False):
        return reading
    try:
        mode = str(cfg.get("sniper_cl_guard_mode") or "raw").strip().lower()
        if mode not in ("raw", "projected"):
            mode = "raw"
        reading["cl_guard_mode"] = mode
        price = _finite_float(getattr(live, "price", None))
        obs_ts = _finite_float(getattr(live, "obs_ts", None))
        if price is None or obs_ts is None:
            reading["cl_guard_decision"] = "fail_open_missing"
            return reading
        age_s = float(now_wall) - obs_ts
        reading["cl_spot"] = price
        reading["cl_age_s"] = age_s
        max_age_s = cfg.get("sniper_cl_max_age_s")
        max_age_s = 5.0 if max_age_s is None else float(max_age_s)
        if age_s > max_age_s:
            reading["cl_guard_decision"] = "fail_open_stale"
            return reading
        ref = price
        if mode == "projected":
            tick = lookup = None
            try:
                if grid is not None:
                    tick = grid.latest_source_tick("coinbase")
                    lookup = grid.source_price_at("coinbase", obs_ts * 1000.0, window_ms=10000.0)
            except Exception:
                tick = lookup = None
            cb_now = _finite_float(tick[2]) if tick else None
            cb_then = _finite_float(lookup)
            if cb_now is None or cb_then is None:
                # No coinbase anchor: keep the raw print but say so in the logs.
                reading["cl_guard_mode"] = "projected_fallback_raw"
            else:
                ref = price + (cb_now - cb_then)
        if ttm is not None and 0 <= float(ttm) < SETTLE_WINDOW_S:
            if not cfg.get("sniper_cl_twap_guard", True):
                reading["cl_twap_mode"] = "off"
            else:
                projected = projected_settlement_average(feed, now_wall, float(ttm), price)
                if projected is None:
                    # Never saw the averaging window: keep the old reference and
                    # say so, like the other fail-open paths.
                    reading["cl_twap_mode"] = "fallback_spot"
                else:
                    ref, covered = projected
                    reading["cl_twap_mode"] = "settlement"
                    reading["cl_twap_covered_s"] = round(covered, 3)
        reading["cl_ref"] = ref
        reading["cl_guard_decision"] = "ok"
    except Exception:
        reading = {"cl_spot": None, "cl_ref": None, "cl_age_s": None,
                   "cl_guard_mode": None, "cl_guard_decision": "fail_open_missing",
                   "cl_twap_mode": None, "cl_twap_covered_s": None}
    return reading


def side_best_ask(quotes: dict, side: str) -> Optional[float]:
    """Top ask of one side's book, for the reject log; ``None`` when absent.

    Only called on a reject path, so the small sort in ``ask_levels`` never
    runs on a scan that fires.
    """
    book = quotes.get(side) or {}
    levels = ask_levels(book)
    value = levels[0][0] if levels else book.get("ask")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def decision_book_fields(book: dict, limit: float) -> dict:
    levels = ask_levels(book)
    return {"book_age_ms": book.get("age_ms"),
            "book_src": book.get("src", "rest"),
            "decision_ask_depth": round(sum(size for px, size in levels if px <= limit + EPS), 6),
            "decision_best_ask": levels[0][0] if levels else None}


def dry_fill(book: dict, shares: float, limit: float) -> dict:
    filled = notional = fees = 0.0
    for price, size in ask_levels(book):
        if price > limit or filled >= shares:
            break
        take = min(size, shares - filled)
        filled += take
        notional += take * price
        fees += take * 0.07 * price * (1 - price)
    return {"shares": filled, "cost": notional + fees, "fees": fees,
            "price": notional / filled if filled else 0.0,
            "status": "matched" if filled >= shares else "partial" if filled else "unfilled"}


def settlement_pnl(position: dict, winner: str) -> float:
    return float(position.get("proceeds", 0)) + (
        float(position.get("shares", 0)) if position["side"] == winner else 0.0
    ) - float(position.get("cost", 0))


def positions(row):
    return [p for p in (row.get("position"), (row.get("side98") or {}).get("position"),
                        (row.get("sniper_5m") or {}).get("position")) if p]


def pending_position(row):
    return any(not p.get("settled") or (
        p.get("shares", 0) > 0 and not p.get("redeem_enqueued") and not p.get("dry_run")
    ) for p in positions(row))


@dataclass
class FiveMinIO:
    buy: Callable
    sell: Callable
    reserves: Callable
    redeem: Callable
    save: Callable
    log: Callable = lambda *_a, **_k: None
    alert: Callable = lambda *_a, **_k: None
    gamma_winner: Callable = lambda *_a: None
    durable: Callable = lambda: True
    clock: Optional[Callable] = None
    label: Callable = lambda start: str(start)
    warmup: Optional[Callable] = None
    rest_book: Optional[Callable] = None
    live_book: Optional[Callable] = None


class Strategy:
    def __init__(self, io: FiveMinIO, state: Optional[dict] = None, *, startup_ts: Optional[float] = None):
        self.io = io
        self.startup_ts = time.time() if startup_ts is None else float(startup_ts)
        self._last_save = None
        self._save_dirty = False
        self._tick_now = None
        self._last_prune = 0.0
        self._last_btc_stale = 0.0
        self.state = state if state is not None else {}
        self.state.setdefault("markets", {})
        self.state.setdefault("day", "")
        self.state.setdefault("realized", 0.0)
        self.state.setdefault("paused_until_day", None)
        self.boundaries: dict[int, float] = {}
        self._near_boundaries: dict[int, tuple[float, float]] = {}
        self._active = set()
        for cid, row in list(self.state["markets"].items()):
            if row.get("skip_reason") == "startup" and row.get("end", 0) < self.startup_ts - 600 and not positions(row):
                del self.state["markets"][cid]
                self._save_dirty = True
                continue
            if float(row.get("start") or 0) < self.startup_ts and not positions(row):
                row["entered"] = True
                row.setdefault("skip_reason", "startup")
                self.io.log("fivemin_skip_startup_market", condition_id=cid,
                            slug=row.get("slug"), start=row.get("start"))
            protocol = str(row.get("protocol") or "") or classify_position(row.get("up_token"), cid)
            row["protocol"] = protocol
            remember_market(cid, row.get("up_token"), row.get("dn_token"), protocol)
            if not positions(row) or pending_position(row):
                self._active.add(cid)
        self.runs: dict[str, dict] = {}
        self.balance = None
        self.sampled_at = None
        self.spends: list[dict] = []
        self._cached_reserves: Optional[float] = None
        self._twap_cache = {}
        self._refetch_threads: list[threading.Thread] = []
        self._buy_post_meta_ok: Optional[tuple[Callable, bool]] = None
        self._order_in_flight = 0
        # Diagnostics only: per (slug, side) first sighting of a qualifying jump
        # and the gates already journaled (at most once per gate per slug/side).
        self._sniper_notes: dict[tuple, dict] = {}
        # Diagnostics only: live RTDS/Chainlink feed, wired by ``Runner`` when present.
        self.rtds_feed = None
        # E3 gap estimator state; offsets update off the hot path (see Runner).
        self.sniper_e3 = SniperGapEstimator()
        # Gamma priceToBeat values keyed by ``btc-updown-5m-<start>``.
        self.gamma_strikes: dict[str, float] = {}

    def _save_time(self):
        if self.io.clock is not None:
            return self.io.clock()
        return self._tick_now if self._tick_now is not None else time.time()

    @contextmanager
    def _order_scope(self):
        """Mark an order (buy or sell) in flight for the GC safe point."""
        self._order_in_flight += 1
        try:
            yield
        finally:
            self._order_in_flight -= 1

    def save(self, force=False):
        self._save_dirty = True
        now = self._save_time()
        if force or self._last_save is None or now - self._last_save >= 1.0:
            self.io.save(self.state)
            self._last_save = now
            self._save_dirty = False

    def alert(self, text: str, cfg: dict, kind: str):
        try:
            self.io.alert(("[DRY] " if dry_run(cfg) else "") + text, kind=kind)
        except Exception:
            pass

    def boundary_samples(self, samples):
        for sample in samples:
            try:
                obs = float(sample.obs_ts)
                stamp = round(obs)
                value = float(sample.twap)
                if not math.isfinite(value):
                    continue
                if abs(obs - stamp) <= 0.0005 and stamp % 300 == 0:
                    self.boundaries.setdefault(stamp, value)
                boundary = round(obs / 300) * 300
                diff = abs(obs - boundary)
                if diff <= 1.0 and (
                    boundary not in self._near_boundaries or diff < self._near_boundaries[boundary][0]
                ):
                    self._near_boundaries[boundary] = (diff, value)
            except (TypeError, ValueError, AttributeError):
                continue
        for cache in (self.boundaries, self._near_boundaries):
            for key in sorted(cache)[:-32]:
                del cache[key]

    def roll_day(self, now):
        day = local_day(now)
        if self.state["day"] != day:
            self.state.update(day=day, realized=0.0, paused_until_day=None)
            self.save()

    def sample_cash(self, now, balance):
        self.balance, self.sampled_at = float(balance), now
        self.spends = [row for row in self.spends if row["ts"] >= now]

    def add_market(self, market, now=None):
        now = time.time() if now is None else now
        try:
            start = int(str(market.slug).rsplit("-", 1)[1])
        except (IndexError, TypeError, ValueError):
            return
        if start + 300 <= now:
            return
        cid = str(market.condition_id)
        if cid not in self.state["markets"]:
            skipped = start < self.startup_ts
            protocol = str(getattr(market, "protocol", "v1") or "v1")
            self.state["markets"][cid] = {
                "condition_id": cid, "slug": market.slug, "start": start, "end": start + 300,
                "up_token": str(market.up_token), "dn_token": str(market.dn_token),
                "protocol": protocol,
                "entered": skipped, "position": None,
            }
            remember_market(cid, market.up_token, market.dn_token, protocol)
            self._active.add(cid)
            if skipped:
                self.state["markets"][cid]["skip_reason"] = "startup"
                self.io.log("fivemin_skip_startup_market", condition_id=cid, slug=market.slug, start=start)
            self.save()

    def _prune(self, now):
        if now - self._last_prune < 60:
            return
        self._last_prune = now
        removed = False
        for cid, row in list(self.state["markets"].items()):
            if row.get("end", 0) >= now - 600:
                continue
            if not pending_position(row):
                if not row.get("entered"):
                    self._eval(row, "skip", self.runs.get(cid, {}).get("last_reason", "never_in_window"), now - row.get("end", now), {})
                slug = row.get("slug")
                self.state["markets"].pop(cid, None)
                self._active.discard(cid)
                self.runs.pop(cid, None)
                for key in [key for key in self._sniper_notes if key[0] == slug]:
                    self._sniper_notes.pop(key, None)
                removed = True
        if removed:
            self.save()

    def _sniper_allowed_sources(self, cfg) -> Optional[frozenset]:
        """Feed keys the 5m sniper may trigger on; ``None`` means every source.

        Config names are matched against ``feed_name_for_url`` so a raw WS URL
        entry restricts the same feed as its short name.
        """
        raw = cfg.get("sniper_trigger_sources")
        if not raw:
            return None
        if isinstance(raw, str):
            raw = [raw]
        key = tuple(raw)
        if getattr(self, "_sniper_sources_raw", None) == key:
            return self._sniper_sources_set
        from buy.binance_trades import feed_name_for_url

        names = {str(n) for n in raw}
        allowed = {feed_name_for_url(n) for n in names}
        for url in list(DEFAULTS["sniper_extra_ws_urls"]) + list(cfg.get("sniper_extra_ws_urls") or []):
            if feed_name_for_url(url) in names:
                allowed.add(url)
                allowed.add(feed_name_for_url(url))
        result = frozenset(allowed)
        self._sniper_sources_raw = key
        self._sniper_sources_set = result
        return result

    def _sniper_note(self, row, side=None) -> dict:
        """Diagnostic note for ``(slug, side)``; bounded to the newest few slugs.

        Holds the first tick that saw a qualifying jump for the slug/side, the
        first gate that then blocked it, and the gates already journaled. Never
        read by a trading decision.
        """
        slug = row.get("slug")
        key = (slug, side)
        notes = self._sniper_notes
        note = notes.get(key)
        if note is not None:
            return note
        note = notes[key] = {"slug": slug, "side": side, "first_seen_ts": None,
                             "first_reject_gate": None, "first_reject_detail": None,
                             "logged_gates": set()}
        while len(notes) > SNIPER_NOTE_ENTRIES:
            notes.pop(next(iter(notes)), None)
        return note

    def _sniper_direction_decision(self, cfg, grid, info: dict, sign: float,
                                   cache: dict) -> str:
        """``pass`` / ``reject_both`` / ``reject_net`` / ``unavailable``.

        A spike-and-retrace inside the jump window makes both ``up_jump`` and
        ``down_jump`` clear the threshold, so the side loop would trade the
        retrace against a window that net moved the other way. Reject when both
        magnitudes qualify, or when the net move from the window's opening tick
        to the current spot points at the other side.

        Only runs after one side's jump already cleared ``sniper_jump_usd``.
        The open-price lookup walks the window's ticks once per scan (cached in
        ``cache``), and every unavailable input fails open as ``unavailable``.
        """
        cache.setdefault("net_usd", None)
        up_j = _finite_float(info.get("up_jump"))
        down_j = _finite_float(info.get("down_jump"))
        threshold = float(cfg["sniper_jump_usd"])
        # ``+ EPS`` matches the side loop's jump gate, so a magnitude that only
        # clears the threshold within rounding still counts as tripped here.
        both = (up_j is not None and down_j is not None
                and up_j + EPS >= threshold and down_j + EPS >= threshold)
        # Logged with the reject either way: for a spike-and-retrace the net
        # move is the evidence that the other side's jump is the real story.
        net = self._sniper_window_net(grid, info, cache)
        if both:
            return "reject_both"
        if net is None:
            return "unavailable"
        return "reject_net" if sign * net <= 0 else "pass"

    @staticmethod
    def _sniper_window_net(grid, info: dict, cache: dict) -> Optional[float]:
        """``raw_spot - window open price``, or ``None`` when an input is missing."""
        if "net_px" in cache:
            return cache["net_px"]
        cache["net_px"] = None
        raw_spot = _finite_float(info.get("raw_spot"))
        lower_ms = _finite_float(info.get("win_lower_ms"))
        upper_ms = _finite_float(info.get("win_ref_ms"))
        open_fn = getattr(grid, "window_open_price", None) if grid is not None else None
        if raw_spot is None or lower_ms is None or upper_ms is None or not callable(open_fn):
            return None
        try:
            open_px = _finite_float(open_fn(str(info.get("source") or "primary"),
                                            lower_ms, upper_ms))
        except Exception:
            open_px = None
        if open_px is None:
            return None
        net = raw_spot - open_px
        cache["net_px"] = net
        cache["net_usd"] = round(net, 2)
        return net

    def _sniper_gate_reject(self, cfg, row, side, gate, *, now, detail=None,
                            jump_usd=None, gap_usd=None, info=None, pending=None,
                            gap_meta=None, best_ask=_BEST_ASK_UNSET) -> None:
        """Journal one ``sniper_gate_reject`` per gate per slug/side.

        With ``pending`` the payload is queued for the caller to write after its
        fire decision, so no journal write can land before an order POST. The
        rate limit lives in the note and is claimed before either path writes,
        so a replayed tick cannot log twice.
        """
        note = self._sniper_note(row, side)
        if note["first_reject_gate"] is None:
            note["first_reject_gate"] = gate
            note["first_reject_detail"] = detail
        logged = note["logged_gates"]
        if gate in logged:
            return
        logged.add(gate)
        fields = {"slug": row.get("slug"), "side": side, "gate": gate,
                  "detail": detail,
                  "ttm": None if now is None else round(float(row["end"]) - now, 3),
                  "jump_usd": None if jump_usd is None else round(float(jump_usd), 2),
                  "gap_usd": None if gap_usd is None else round(float(gap_usd), 2),
                  "source": None if info is None else str(info.get("source") or "primary"),
                  "first_seen_ts": note["first_seen_ts"]}
        if best_ask is not _BEST_ASK_UNSET:
            fields["best_ask"] = best_ask
        if gap_meta:
            fields.update(gap_meta)
        if pending is not None:
            pending.append(fields)
            return
        try:
            self.io.log("sniper_gate_reject", **fields)
        except Exception:
            pass

    def _proxy(self, grid, now, row, cfg):
        source = cfg.get("fivemin_gap_source", "twap")
        g = math.floor(now * 10) - 5
        if g not in self._twap_cache:
            self._twap_cache = {g: (twap60(grid, g), grid.price_at(g))}
        twap, spot = self._twap_cache[g]
        latest = getattr(grid, "latest_exchange_ms", lambda: None)()
        max_age = float(cfg.get("fivemin_btc_max_age_s", 3.0))
        if latest is None or now * 1000.0 - latest > max_age * 1000.0:
            if now - self._last_btc_stale >= 60:
                self._last_btc_stale = now
                self.io.log("fivemin_btc_stale", age_s=None if latest is None else now - latest / 1000.0)
            return None
        if source == "strike":
            return spot
        if row.get("offset") is None or (source == "twap" and twap is None):
            return None
        return (spot if source == "spot" else twap) + row["offset"]

    def _eval(self, row, decision, reason, ttm, bids, ratio=None, **extra):
        run = self.runs.setdefault(row["condition_id"], {})
        if run.get("eval_logged"):
            return
        run["eval_logged"] = True
        depth = run.get("depth", ask_depth({}))
        self.io.log("fivemin_eval", slug=row["slug"], decision=decision,
                    reason=reason, ttm=round(ttm, 3), bids=bids, ratio=ratio,
                    **depth, max_cum_098=run.get("max_cum_098", 0),
                    max_cum_099=run.get("max_cum_099", 0), **extra)

    def tick(self, cfg: dict, now: float, grid, books: dict):
        self._tick_now = now
        if self._save_dirty:
            self.save()
        cfg = settings(cfg)
        self._prune(now)
        self.roll_day(now)
        try:
            self._cached_reserves = float(self.io.reserves(cfg))
        except Exception:
            pass
        if self.state["realized"] <= cfg["fivemin_daily_stop_usd"] and self.state.get("paused_until_day") != self.state["day"]:
            self.state["paused_until_day"] = self.state["day"]
            self.save()
            self.io.log("fivemin_daily_stop", day=self.state["day"], pnl=self.state["realized"])
            self.alert(f"5m daily stop {self.state['day']}: {self.state['realized']:.2f}", cfg, "fivemin_daily_stop")
        for cid in list(self._active):
            row = self.state["markets"][cid]
            if row.get("start_twap") is None and now >= row["start"]:
                start_twap = twap60(grid, int(row["start"] * 10))
                if start_twap is not None:
                    row["start_twap"] = start_twap
                    self.save()
            strike = row.get("strike")
            if uses_gamma_binance(cfg):
                if strike is None and now >= row["start"]:
                    got = self.gamma_strikes.get(gamma_5m_slug(row["start"]))
                    if got is not None:
                        row["strike"] = strike = float(got)
                        row["strike_source"] = "gamma_price_to_beat"
                        self.save()
                if now >= row["start"]:
                    cache = row.get("binance_open_by_source")
                    if not isinstance(cache, dict):
                        cache = {}
                        row["binance_open_by_source"] = cache
                    missing = [name for name in ("binance_spot", "primary") if name not in cache]
                    if missing or row.get("binance_open") is None:
                        for name in missing:
                            _cached_binance_open(grid, name, row["start"], cache)
                        opened, _spot = binance_anchor_legs(
                            grid, now, row["start"],
                            float(cfg.get("fivemin_btc_max_age_s", 3.0)),
                            open_by_source=cache)
                        if opened is not None and row.get("binance_open") is None:
                            row["binance_open"] = opened
                            self.save()
            elif strike is None and row["start"] in self.boundaries:
                row["strike"] = strike = self.boundaries[row["start"]]
                row["strike_source"] = "rtds_boundary"
                self.save()
            elif strike is None and now >= row["start"] + STRIKE_GRACE_S and row["start"] in self._near_boundaries:
                diff, strike = self._near_boundaries[row["start"]]
                row.update(strike=strike, strike_source="rtds_near")
                self.io.log("fivemin_strike_fallback", slug=row["slug"], diff_s=diff)
                self.save()
            if strike is not None and row.get("offset") is None:
                offset = strike - row["start_twap"] if row.get("start_twap") is not None else None
                if offset is not None:
                    row["offset"] = offset
                    self.save()
            position = row.get("position")
            held = positions(row)
            if now >= row["end"] and any(not p.get("settled") for p in held):
                winner, source = self._winner(now, row)
                if winner in ("up", "down"):
                    for p in held:
                        if not p.get("settled"):
                            self._settle(cfg, now, row, winner, source, p)
            if any(p.get("settled") for p in held):
                self._redeem_remainder(cfg, now, row)
            if held and not pending_position(row) and (
                now >= row["end"] or row.get("side98") or not cfg["fivemin_side98_enabled"]
            ) and (row.get("sniper_5m") or not cfg.get("sniper_5m_enabled", False)):
                self._active.discard(cid)
                continue
            if not held and now >= row["end"]:
                if not row.get("entered"):
                    run = self.runs.get(cid, {})
                    self._eval(row, "skip", run.get("last_reason", "never_in_window"),
                               run.get("last_ttm", row["end"] - now), run.get("last_bids", {}),
                               run.get("last_ratio"), close_ttm=round(row["end"] - now, 3),
                               in_window_ticks=run.get("in_window_ticks", 0), book_ticks=run.get("book_ticks", 0),
                               band_ticks=run.get("band_ticks", 0), persist_max_s=round(run.get("persist_max_s", 0), 3),
                               best_ratio=run.get("best_ratio"), blocked_btc_stale=run.get("blocked_btc_stale", 0),
                               blocked_no_strike=run.get("blocked_no_strike", 0), blocked_no_bid=run.get("blocked_no_bid", 0),
                               blocked_gate_below_k=run.get("blocked_gate_below_k", 0),
                               loser_empty_as_zero=run.get("loser_empty_as_zero", 0),
                               loser_empty_no_ask=run.get("loser_empty_no_ask", 0),
                               nofill_count=row.get("nofill_count", 0), main_attempts=row.get("main_attempts", 0),
                               miss=run.get("miss", {"up": {}, "down": {}}))
                if not pending_position(row):
                    self._active.discard(cid)
                continue
            if position and not position.get("settled") and now < row["end"]:
                self._manage(cfg, now, row, books.get(cid, {}))
            # With feed_process the trigger path is authoritative: the shared grid
            # only knows the child's last trigger, so a poll here would fire off a
            # stale verdict instead of a fresh scan.
            if (cfg.get("sniper_5m_enabled", False) and not row.get("sniper_5m")
                    and row["start"] <= now < row["end"]
                    and row.get("strike") is not None
                    and row.get("skip_reason") != "startup"
                    and not getattr(grid, "trigger_only", False)):
                self._sniper_check(cfg, now, row, books.get(cid, {}), grid, row["end"] - now,
                                   fire_path="poll")
            if row["entered"] or not row["start"] <= now < row["end"]:
                if (row["entered"] and row["start"] <= now < row["end"]
                        and row.get("strike") is not None
                        and row.get("skip_reason") != "startup"
                        and cfg["fivemin_side98_enabled"] and not row.get("side98")):
                    self._side98_check(cfg, now, row, books.get(cid, {}), grid, row["end"] - now)
                continue
            if strike is None:
                run = self.runs.setdefault(cid, {})
                run["last_reason"] = "no_strike"
                ttm = row["end"] - now
                if ttm <= cfg["fivemin_max_ttm_s"]:
                    run["blocked_no_strike"] = run.get("blocked_no_strike", 0) + 1
                if now >= row["start"] + STRIKE_GRACE_S and not row.get("no_strike_logged"):
                    row["no_strike_logged"] = True
                    self.io.log("fivemin_no_strike", slug=row["slug"], condition_id=cid)
                    self.save()
                continue
            ttm = row["end"] - now
            quotes = books.get(cid, {})
            bids = {side: quotes.get(side, {}).get("bid") for side in ("up", "down")}
            run = self.runs.setdefault(cid, {})
            if ttm > cfg["fivemin_max_ttm_s"] or ttm <= cfg["fivemin_ttm_min_s"]:
                if cfg["fivemin_side98_enabled"] and not row.get("side98"):
                    self._side98_check(cfg, now, row, quotes, grid, ttm)
                continue
            fav = max((side for side in bids if bids[side] is not None),
                      key=lambda side: bids[side], default=None)
            run["depth"] = ask_depth(quotes.get(fav, {}))
            run.update(last_bids=bids, last_ttm=ttm, last_ratio=None)
            run["in_window_ticks"] = run.get("in_window_ticks", 0) + 1
            run["book_ticks"] = run.get("book_ticks", 0) + int(all(bid is not None for bid in bids.values()))
            run["blocked_no_bid"] = run.get("blocked_no_bid", 0) + int(any(bid is None for bid in bids.values()))
            missing = run.setdefault("miss", {"up": {}, "down": {}})
            for side in ("up", "down"):
                if bids[side] is None:
                    reason = quotes.get(side, {}).get("miss", "missing")
                    missing[side][reason] = missing[side].get(reason, 0) + 1
            empty_zero = {
                side for side, other in (("up", "down"), ("down", "up"))
                if cfg.get("fivemin_loser_empty_as_zero", True)
                and bids[side] is None
                and quotes.get(side, {}).get("miss") == "empty"
                and bids[other] is not None
                and bids[other] + EPS >= cfg["fivemin_fav_min"]
            }
            gate_bids = dict(bids)
            for side in empty_zero:
                gate_bids[side] = 0.0
            if empty_zero:
                run["loser_empty_as_zero"] = run.get("loser_empty_as_zero", 0) + 1
            prefilter = any(
                gate_bids[loser] is not None and gate_bids[fav] is not None and
                (loser in empty_zero or cfg["fivemin_loser_min"] - EPS <= gate_bids[loser] <= cfg["fivemin_loser_max"] + EPS) and
                gate_bids[fav] + EPS >= cfg["fivemin_fav_min"]
                for loser, fav in (("up", "down"), ("down", "up"))
            )
            if not prefilter:
                run["last_reason"] = "book_outside"
                if cfg["fivemin_side98_enabled"] and not row.get("side98"):
                    self._side98_check(cfg, now, row, quotes, grid, ttm)
                continue
            run["band_ticks"] = run.get("band_ticks", 0) + 1
            need = cfg["fivemin_persist_last_s"] if ttm <= cfg["fivemin_persist_last_window_s"] else cfg["fivemin_persist_s"]
            proxy = self._proxy(grid, now, row, cfg)
            signals = []
            blocked_btc_stale = blocked_gate_below_k = False
            for loser, fav in (("up", "down"), ("down", "up")):
                bid, other = gate_bids[loser], gate_bids[fav]
                ok = bid is not None and other is not None and (
                    (loser in empty_zero or cfg["fivemin_loser_min"] - EPS <= bid <= cfg["fivemin_loser_max"] + EPS)
                    and other + EPS >= cfg["fivemin_fav_min"]
                    and cfg["fivemin_ttm_min_s"] < ttm <= cfg["fivemin_max_ttm_s"] + EPS)
                run[loser], persisted = run_ready(run.get(loser), ok, now, need)
                ratio = gate_ratio(proxy, strike, fav, ttm)
                if ok:
                    run["depth"] = ask_depth(quotes.get(fav, {}), cap=float(cfg["fivemin_buy_limit"]))
                    for key in ("cum_098", "cum_099"):
                        run["max_" + key] = max(run.get("max_" + key, 0), run["depth"][key])
                    run["persist_max_s"] = max(run.get("persist_max_s", 0), now - run[loser])
                    run["last_ratio"] = ratio
                    if ratio is not None:
                        run["best_ratio"] = ratio if run.get("best_ratio") is None else max(run["best_ratio"], ratio)
                if ok and persisted:
                    blocked_btc_stale |= ratio is None
                    blocked_gate_below_k |= ratio is not None and ratio < cfg["fivemin_gate_k"]
                if persisted and ratio is not None and ratio + EPS >= cfg["fivemin_gate_k"]:
                    signals.append((run[loser], loser, fav, ratio))
                elif not persisted:
                    run["last_reason"] = "not_persisted"
                elif ratio is None:
                    run["last_reason"] = "btc_stale"
                else:
                    run["last_reason"] = "gate_below_k"
            run["blocked_btc_stale"] = run.get("blocked_btc_stale", 0) + int(blocked_btc_stale)
            run["blocked_gate_below_k"] = run.get("blocked_gate_below_k", 0) + int(blocked_gate_below_k and not signals)
            if signals:
                since, loser, fav, ratio = min(signals)
                momentum = self._btc_mom30(cfg, now, grid, fav)
                mom30 = None if momentum is None else momentum[1]
                adverse_exceeded = (cfg["fivemin_momentum_block_enabled"] and mom30 is not None
                                    and mom30 < -cfg["fivemin_momentum_max_adverse_30s_usd"] - EPS)
                blocked, headroom = adverse_exceeded, None
                if adverse_exceeded and cfg.get("fivemin_momentum_gate_aware", False):
                    # gate_ratio * ttm is the favoured-side proxy-minus-strike gap in USD.
                    gate_t = max(ttm, 0.1)
                    gate_gap = ratio * gate_t
                    headroom = gate_gap - (-mom30) - cfg["fivemin_gate_k"] * gate_t
                    blocked = headroom < 0
                if blocked:
                    run["last_reason"] = "momentum_block"
                    run["blocked_momentum"] = run.get("blocked_momentum", 0) + 1
                    if not row.get("momentum_block_logged"):
                        row["momentum_block_logged"] = True
                        spot, _ = momentum
                        offset = row.get("offset")
                        sign = 1 if fav == "up" else -1
                        self.io.log("fivemin_momentum_block", slug=row["slug"], condition_id=row["condition_id"],
                                    side=fav, adverse_30s_usd=-mom30,
                                    gap_usd=None if offset is None else sign * (spot + offset - strike),
                                    gate_ratio=ratio, ttc_s=ttm)
                    signals = []
                elif headroom is not None:
                    if not row.get("momentum_pass_headroom_logged"):
                        row["momentum_pass_headroom_logged"] = True
                        spot, _ = momentum
                        offset = row.get("offset")
                        sign = 1 if fav == "up" else -1
                        self.io.log("fivemin_momentum_pass_headroom", slug=row["slug"], condition_id=row["condition_id"],
                                    side=fav, adverse_30s_usd=-mom30,
                                    gap_usd=None if offset is None else sign * (spot + offset - strike),
                                    gate_ratio=ratio, ttc_s=ttm, headroom=headroom)
                else:
                    # Missing momentum data allows entry to preserve prior behavior.
                    if cfg["fivemin_momentum_block_enabled"] and mom30 is None and not row.get("momentum_data_missing_logged"):
                        row["momentum_data_missing_logged"] = True
                        self.io.log("fivemin_momentum_data_missing", slug=row["slug"], condition_id=row["condition_id"], side=fav)
            if signals:
                if loser in empty_zero:
                    depth = ask_depth(quotes.get(fav, {}), cap=float(cfg["fivemin_buy_limit"]))
                    if depth["cum_099"] < FIVEMIN_LOSER_EMPTY_MIN_ASK_SHARES:
                        run["loser_empty_no_ask"] = run.get("loser_empty_no_ask", 0) + 1
                        run["last_reason"] = "loser_empty_no_ask"
                        if cfg["fivemin_side98_enabled"] and not row.get("side98"):
                            self._side98_check(cfg, now, row, quotes, grid, ttm)
                        continue
                if row.get("main_attempts", 0) >= cfg["fivemin_max_attempts_per_market"]:
                    run["last_reason"] = "max_attempts"
                    if cfg["fivemin_side98_enabled"] and not row.get("side98"):
                        self._side98_check(cfg, now, row, quotes, grid, ttm)
                    continue
                if row.get("nofill_count", 0) and now - row.get("last_main_attempt_ts", float("-inf")) < cfg["fivemin_nofill_retry_s"]:
                    run["last_reason"] = "nofill_cooldown"
                    if cfg["fivemin_side98_enabled"] and not row.get("side98"):
                        self._side98_check(cfg, now, row, quotes, grid, ttm)
                    continue
                if loser in empty_zero:
                    self._eval(row, "enter", "signal_loser_empty_as_zero", ttm, bids, ratio,
                               loser_empty_as_zero=True)
                else:
                    self._eval(row, "enter", "signal", ttm, bids, ratio)
                self._enter(cfg, now, row, quotes, loser, fav, ratio, proxy, now - since, mom30)
            elif cfg["fivemin_side98_enabled"] and not row.get("side98"):
                self._side98_check(cfg, now, row, quotes, grid, ttm)

    def _btc_mom30(self, cfg, now, grid, fav):
        latest = getattr(grid, "latest_exchange_ms", lambda: None)()
        if latest is None or now * 1000 - latest > cfg["fivemin_btc_max_age_s"] * 1000:
            return None
        g = math.floor(now * 10) - 5
        spot, past = grid.price_at(g), grid.price_at(g - 300)
        if spot is None or past is None:
            return None
        sign = 1 if fav == "up" else -1
        return spot, sign * (spot - past)

    def _min_fill_blocked(self, cfg, row, quotes, side, kind) -> bool:
        floor = float(cfg.get("sniper_min_ask" if kind == "sniper_5m" else "fivemin_min_fill_px", 0))
        if floor <= 0:
            return False
        levels = ask_levels(quotes.get(side, {}))
        if not levels:
            return False
        best = levels[0][0]
        if best < floor - EPS:
            logged = self.runs.setdefault(row["condition_id"], {}).setdefault("min_fill_logged", {})
            if kind not in logged:
                logged[kind] = True
                self.io.log("fivemin_min_fill_skip", slug=row["slug"], condition_id=row["condition_id"],
                            side=side, kind=kind, best_ask=best, floor=floor,
                            depth=round(sum(size for _, size in levels), 6))
            return True
        return False

    def _side98_check(self, cfg, now, row, quotes, grid, ttm):
        if not 0 < ttm <= cfg["fivemin_side98_max_ttc_s"] + EPS:
            return
        if row.get("strike") is None or row.get("offset") is None:
            return
        fav = max((side for side in ("up", "down") if quotes.get(side, {}).get("bid") is not None),
                  key=lambda side: quotes[side]["bid"], default=None)
        levels = ask_levels(quotes.get(fav, {}))
        if not levels or abs(levels[0][0] - cfg["fivemin_side98_price"]) > EPS:
            return
        momentum = self._btc_mom30(cfg, now, grid, fav)
        if momentum is None:
            return
        spot, mom30 = momentum
        sign = 1 if fav == "up" else -1
        gap = sign * (spot + row["offset"] - row["strike"])
        if gap < cfg["fivemin_side98_min_gap_usd"] - EPS or mom30 < -cfg["fivemin_side98_max_adverse_30s_usd"] - EPS:
            return
        if self._min_fill_blocked(cfg, row, quotes, fav, "side98"):
            return
        self._side98_enter(cfg, now, row, quotes, fav, gap, mom30)

    def _side98_enter(self, cfg, now, row, quotes, fav, gap, mom30):
        decision_time = self.io.clock() if self.io.clock is not None else time.perf_counter()
        sent_now = decision_time if self.io.clock is not None else now
        row["side98"] = {"attempted": True, "side": fav, "attempted_at": now,
                         "gap": gap, "mom30": mom30}
        self.save(force=True)
        reason = None
        if sent_now >= row["end"]:
            reason = "expired"
        elif not cfg["fivemin_enabled"]:
            reason = "disabled"
        elif self.state.get("paused_until_day") == self.state["day"]:
            reason = "daily_stop"
        shares, limit = float(cfg["fivemin_side98_shares"]), float(cfg["fivemin_side98_price"])
        if reason is None:
            free = cash_free(self.balance, self.sampled_at, sent_now,
                             self.io.reserves(cfg) + cfg["fivemin_cash_buffer_usd"], self.spends)
            if free is None or free + EPS < shares * limit:
                reason = "cash"
        if reason:
            self.io.log("fivemin_side98_blocked", slug=row["slug"], reason=reason)
            return
        token = row["up_token"] if fav == "up" else row["dn_token"]
        is_dry = dry_run(cfg)
        try:
            with self._order_scope():
                result = self.io.buy(token, shares, limit, is_dry)
        except Exception as exc:
            self.io.log("fivemin_side98_order_error", slug=row["slug"], side=fav,
                        limit=limit, error=str(exc))
            self.alert(f"5m 98 SIDE ORDER {self.io.label(row['start'])} {fav.upper()} order error @ {limit:.4f}: {exc}",
                       cfg, "fivemin_side98_order_error")
            return
        response_time = self.io.clock() if self.io.clock is not None else time.perf_counter()
        latency_ms = (response_time - decision_time) * 1000
        if is_dry:
            result = dry_fill(quotes.get(fav, {}), shares, limit)
        filled = float(result.get("shares", 0))
        cost = float(result.get("cost", filled * limit))
        avg = result["price"] if is_dry else cost / filled if filled else 0.0
        row["side98"]["position"] = {
            "token": token, "side": fav, "shares": filled, "cost": cost, "avg_px": avg,
            "dumped": False, "proceeds": 0.0, "settled": False, "pnl": None,
            "status": result.get("status", "posted"), "dry_run": is_dry,
            "filled_at": now, "kind": "side98",
        }
        if cost > 0 and not is_dry:
            self.spends.append({"ts": now, "cost": cost})
        self.save(force=True)
        kind = "fivemin_side98_nofill" if filled == 0 and not is_dry else "fivemin_side98_fill"
        self.io.log(kind, slug=row["slug"], condition_id=row["condition_id"],
                    price=avg, size=filled, usdc=cost, status=result.get("status"),
                    fees=result.get("fees"), dry_run=is_dry, latency_ms=latency_ms,
                    timing=result.get("timing"), gap=gap, mom30=mom30, ttm=row["end"] - now,
                    **decision_book_fields(quotes.get(fav, {}), limit))
        if kind == "fivemin_side98_nofill":
            self._schedule_post_reject(row, fav, token, limit)
        tag = f"no fill @ {limit:.4f}" if kind == "fivemin_side98_nofill" else f"fill {filled:g} @ {avg:.4f}"
        self.alert(f"5m 98 SIDE ORDER {self.io.label(row['start'])} {fav.upper()} {tag}; ttm={row['end']-now:.1f}s gap=${gap:.2f} mom30=${mom30:.2f}",
                   cfg, kind)
        if filled > 0:
            self._low_fill_exit(cfg, now, row, row["side98"]["position"], quotes, "side98")

    def _flush_gate_rejects(self, queue) -> None:
        """Write queued ``sniper_gate_reject`` payloads; one failure never escapes."""
        while queue:
            fields = queue.pop(0)
            try:
                self.io.log("sniper_gate_reject", **fields)
            except Exception:
                pass

    def _sniper_check(self, cfg, now, row, quotes, grid, ttm, *, defer_buy: bool = False,
                      fire_path: str = "poll", gate_rejects: Optional[list] = None):
        """One sniper evaluation.

        ``gate_rejects`` (optional) collects the reject lines for the caller to
        write after its order POST. Without it the lines are written here, which
        is still after the POST for the in-tick path because ``_sniper_scan``
        executes the order before returning.
        """
        queue = gate_rejects if gate_rejects is not None else []
        try:
            return self._sniper_scan(cfg, now, row, quotes, grid, ttm, defer_buy=defer_buy,
                                     fire_path=fire_path, queue=queue)
        finally:
            if gate_rejects is None:
                self._flush_gate_rejects(queue)

    def _sniper_scan(self, cfg, now, row, quotes, grid, ttm, *, defer_buy: bool,
                     fire_path: str, queue: list):
        if not cfg.get("sniper_5m_enabled", False):
            return None if defer_buy else False
        if row.get("sniper_5m"):
            return None if defer_buy else False
        if row.get("strike") is None:
            return None if defer_buy else False
        if row.get("skip_reason") == "startup":
            return None if defer_buy else False
        if not (float(cfg["sniper_ttm_min_s"]) - EPS <= ttm <= float(cfg["sniper_ttm_max_s"]) + EPS):
            # Pre-side gate: the note key has no side, so it is one line per slug.
            self._sniper_gate_reject(cfg, row, None, "ttm", now=now, pending=queue,
                                     detail={"ttm": round(ttm, 3),
                                             "min": cfg["sniper_ttm_min_s"],
                                             "max": cfg["sniper_ttm_max_s"]})
            return None if defer_buy else False
        best_fn = getattr(grid, "best_jump_in_window", None) if cfg.get("sniper_extra_ws_enabled", True) else None
        jump_fn = getattr(grid, "jump_in_window", None)
        info = None
        if callable(best_fn):
            # Ticks are keyed by ``time.monotonic()`` receive ms, so anchor the window
            # on that clock. ``now`` is wall clock and misses the ticks, which made each
            # source anchor on its own newest tick and kept an old jump in window.
            info = best_fn(float(cfg["sniper_window_ms"]), now_ms=now * 1000.0,
                           recv_now_ms=time.monotonic() * 1000.0,
                           sources=self._sniper_allowed_sources(cfg))
        if info is None and callable(jump_fn):
            # ``jump_in_window`` only reads the primary feed, so a source
            # allow-list without ``primary`` must not fall back to it.
            sources = self._sniper_allowed_sources(cfg)
            if sources is None or "primary" in sources:
                info = jump_fn(float(cfg["sniper_window_ms"]), now_ms=now * 1000.0)
        if info is None:
            return None if defer_buy else False
        if now * 1000.0 - float(info["ts_ms"]) > float(cfg["fivemin_btc_max_age_s"]) * 1000.0 + EPS:
            return None if defer_buy else False
        spot_now = float(info["spot"])
        trigger_source = str(info.get("source") or "primary")
        free_ref = uses_gamma_binance(cfg)
        est_free = None
        binance_now = None
        binance_open = None
        # E3 reads only cached offsets plus each feed's latest tick, so the hot path
        # stays O(1); the offsets themselves are folded in off-path (Runner tick).
        estimator = str(cfg.get("sniper_gap_estimator") or "e3").strip().lower()
        use_offset = bool(cfg.get("sniper_use_offset", True))
        est_e3, e3_feeds = (None, ())
        if free_ref:
            cache = row.get("binance_open_by_source")
            if not isinstance(cache, dict):
                cache = {}
                row["binance_open_by_source"] = cache
            binance_open, binance_now = binance_anchor_legs(
                grid, now, row["start"], float(cfg.get("fivemin_btc_max_age_s", 3.0)),
                open_by_source=cache)
            if binance_open is not None:
                row["binance_open"] = binance_open
            est_free = anchored_binance_est(binance_now, row.get("strike"), binance_open)
            if est_free is None:
                self._sniper_gate_reject(cfg, row, None, "est", now=now, info=info,
                                         pending=queue, detail={
                                             "strike": row.get("strike"),
                                             "strike_source": row.get("strike_source"),
                                             "binance_open": binance_open,
                                             "binance_spot": binance_now,
                                             "est": None,
                                         })
                return None if defer_buy else False
            # One line per window. The est reject above is already deduped, and a
            # successful estimate otherwise stays silent until a later side gate.
            note = self._sniper_note(row, None)
            if "est_ok" not in note["logged_gates"]:
                note["logged_gates"].add("est_ok")
                ok_fields = {
                    "slug": row.get("slug"), "side": None, "gate": "est",
                    "detail": {
                        "strike": row.get("strike"),
                        "strike_source": row.get("strike_source"),
                        "binance_open": binance_open,
                        "binance_spot": binance_now,
                        "est": round(float(est_free), 4),
                    },
                    "ttm": None if now is None else round(float(row["end"]) - now, 3),
                    "jump_usd": None, "gap_usd": None,
                    "source": None if info is None else str(info.get("source") or "primary"),
                    "first_seen_ts": note["first_seen_ts"],
                }
                if queue is not None:
                    queue.append(ok_fields)
                else:
                    try:
                        self.io.log("sniper_gate_reject", **ok_fields)
                    except Exception:
                        pass
            offset = 0.0
            use_e3 = False
        else:
            if estimator == "e3" and use_offset:
                est_e3, e3_feeds = self.sniper_e3.estimate(cfg, grid, now)
            use_e3 = est_e3 is not None
            row_offset = row.get("offset")
            if use_offset:
                # Legacy drives the gap (and its gates) when E3 has no fresh feed; with
                # a usable E3 estimate a missing row offset no longer blocks the sniper.
                if row_offset is None and not use_e3:
                    self._sniper_gate_reject(cfg, row, None, "offset", now=now, info=info,
                                             pending=queue, detail={"offset": None})
                    return None if defer_buy else False
                latest_fn = getattr(grid, "latest_exchange_ms", None)
                if callable(latest_fn) and not use_e3:
                    latest_ms = latest_fn()
                    if latest_ms is None or not (0 <= now * 1000.0 - latest_ms <= float(cfg["fivemin_btc_max_age_s"]) * 1000.0):
                        self._sniper_gate_reject(cfg, row, None, "offset", now=now, info=info,
                                                 pending=queue, detail={"stale_ms": None if latest_ms is None
                                                         else round(now * 1000.0 - latest_ms, 1)})
                        return None if defer_buy else False
                offset = None if row_offset is None else float(row_offset)
            else:
                offset = 0.0
        legacy_gap_meta = {
            "gap_estimator": ("gamma_binance" if free_ref else
                              ("legacy" if estimator != "e3" else ("e3" if use_e3 else "fallback"))),
            "est_e3": None if est_e3 is None else round(est_e3, 2),
            "e3_feeds": list(e3_feeds),
            "e3_feed_count": len(e3_feeds),
            "strike": None if row.get("strike") is None else float(row["strike"]),
            "strike_source": row.get("strike_source"),
            "binance_open": None if binance_open is None else float(binance_open),
            "binance_spot": None if binance_now is None else float(binance_now),
            "est": None if est_free is None else round(float(est_free), 4),
        }
        # Trigger lag and the wrong-side guard context ride with every decision
        # line for this scan. Both are read once here; only the net move needs
        # the window open price, which is fetched lazily and at most once.
        lag_ms = _trigger_lag_ms(info)
        max_lag_ms = 0.0 if cfg.get("sniper_max_trigger_lag_ms") is None else float(cfg["sniper_max_trigger_lag_ms"])
        dir_check_on = bool(cfg.get("sniper_jump_direction_check", True))
        legacy_gap_meta.update({
            "trigger_lag_ms": None if lag_ms is None else round(lag_ms, 1),
            "max_trigger_lag_ms": max_lag_ms,
            "jump_dir_check": dir_check_on,
            "jump_dir_decision": None if dir_check_on else "off",
            "jump_net_usd": None,
            "jump_up_usd": round(float(info["up_jump"]), 2),
            "jump_down_usd": round(float(info["down_jump"]), 2),
        })
        dir_cache: dict = {}
        strike = float(row["strike"])
        cl_guard_on = bool(cfg.get("sniper_cl_guard", False))
        # One Chainlink read per scan; the side loop only derives the signed gap.
        # Inside the last minute the reference is the projected 60s settlement
        # average, so the read needs the market end and the recorded ticks.
        cl_reading = None
        if cl_guard_on and not free_ref:
            cl_reading = chainlink_guard_reading(
                cfg, grid, getattr(self.rtds_feed, "_live", None), time.time(),
                ttm=float(row["end"]) - now, feed=self.rtds_feed)
        for side, jump_key, sign in (("up", "up_jump", 1.0), ("down", "down_jump", -1.0)):
            jump_usd = float(info[jump_key])
            gap_legacy = None if offset is None else sign * (spot_now + offset - strike)
            gap_e3 = None if est_e3 is None else sign * (est_e3 - strike)
            if free_ref:
                gap_usd = sign * (float(est_free) - strike)
            else:
                gap_usd = gap_e3 if use_e3 else gap_legacy
            gap_meta = dict(legacy_gap_meta, gap_legacy_usd=None if gap_legacy is None else round(gap_legacy, 2),
                            gap_e3_usd=None if gap_e3 is None else round(gap_e3, 2))
            cl_gap = None
            if not cl_guard_on:
                gap_meta.update(CL_GUARD_OFF_META)
            elif free_ref:
                cl_gap = gap_usd
                gap_meta.update({
                    "cl_gap_usd": None if cl_gap is None else round(cl_gap, 2),
                    "cl_age_s": None,
                    "cl_guard_mode": "gamma_binance",
                    "cl_guard_decision": "ok",
                    "cl_twap_mode": None,
                    "cl_twap_covered_s": None,
                    "cl_guard_value": None if est_free is None else round(float(est_free), 2),
                })
            else:
                cl_ref = cl_reading["cl_ref"]
                cl_gap = None if cl_ref is None else sign * (cl_ref - strike)
                gap_meta.update({
                    "cl_gap_usd": None if cl_gap is None else round(cl_gap, 2),
                    "cl_age_s": None if cl_reading["cl_age_s"] is None else round(cl_reading["cl_age_s"], 3),
                    "cl_guard_mode": cl_reading["cl_guard_mode"],
                    "cl_guard_decision": cl_reading["cl_guard_decision"],
                    "cl_twap_mode": cl_reading["cl_twap_mode"],
                    "cl_twap_covered_s": cl_reading["cl_twap_covered_s"],
                    # The value the decision used: the projected settlement
                    # average in the last minute, else the spot / nowcast ref.
                    "cl_guard_value": None if cl_ref is None else round(cl_ref, 2),
                })
            if jump_usd + EPS < float(cfg["sniper_jump_usd"]):
                continue
            note = self._sniper_note(row, side)
            if note["first_seen_ts"] is None:
                seen = _epoch_s(info.get("recv_wall_ms"))
                note["first_seen_ts"] = now if seen is None else seen
                note["first_seen_source"] = trigger_source
            if dir_check_on:
                decision = self._sniper_direction_decision(
                    cfg, grid, info, sign, dir_cache)
                gap_meta.update({"jump_dir_decision": decision,
                                 "jump_net_usd": dir_cache.get("net_usd")})
                if decision in ("reject_both", "reject_net"):
                    self._sniper_gate_reject(
                        cfg, row, side, "direction", now=now, info=info, pending=queue,
                        jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                        best_ask=side_best_ask(quotes, side),
                        detail={"decision": decision,
                                "net_usd": dir_cache.get("net_usd"),
                                "up_jump": gap_meta["jump_up_usd"],
                                "down_jump": gap_meta["jump_down_usd"]})
                    continue
            if lag_ms is not None and max_lag_ms > 0 and lag_ms > max_lag_ms + EPS:
                self._sniper_gate_reject(
                    cfg, row, side, "trigger_lag", now=now, info=info, pending=queue,
                    jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                    best_ask=side_best_ask(quotes, side),
                    detail={"lag_ms": round(lag_ms, 1), "max_lag_ms": max_lag_ms})
                continue
            if gap_usd + EPS < float(cfg["sniper_min_gap_usd"]):
                self._sniper_gate_reject(cfg, row, side, "min_gap", now=now, info=info, pending=queue,
                                         jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                                         best_ask=side_best_ask(quotes, side),
                                         detail={"gap_usd": round(gap_usd, 2),
                                                 "min_gap_usd": cfg["sniper_min_gap_usd"],
                                                 **gap_meta})
                continue
            if cl_gap is not None:
                # Pre-order side guard: a live Chainlink print already past the
                # strike on the other side blocks the order before it is sent.
                min_cl_gap = cfg.get("sniper_cl_min_gap_usd")
                min_cl_gap = 0.0 if min_cl_gap is None else float(min_cl_gap)
                if cl_gap + EPS < min_cl_gap:
                    gap_meta["cl_guard_decision"] = "reject"
                    # The blocked trade's ask, so a guard block can be audited
                    # against the price that would have been paid.
                    blocked_ask = side_best_ask(quotes, side)
                    self._sniper_gate_reject(
                        cfg, row, side, "cl_wrong_side", now=now, info=info, pending=queue,
                        jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                        best_ask=blocked_ask,
                        detail={"min_gap_usd": min_cl_gap, "best_ask": blocked_ask,
                                **gap_meta})
                    continue
                gap_meta["cl_guard_decision"] = "pass"
            side_quote = quotes.get(side, {})
            age_ms = side_quote.get("age_ms")
            max_age_ms = float(cfg.get("sniper_max_book_age_ms", 1500.0))
            if age_ms is not None and max_age_ms > 0 and float(age_ms) > max_age_ms + EPS:
                self._sniper_gate_reject(cfg, row, side, "book_age", now=now, info=info, pending=queue,
                                         jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                                         best_ask=side_best_ask(quotes, side),
                                         detail={"age_ms": round(float(age_ms), 1), "max_age_ms": max_age_ms})
                continue
            levels = ask_levels(side_quote)
            best_ask = levels[0][0] if levels else side_quote.get("ask")
            if best_ask is None:
                self._sniper_gate_reject(cfg, row, side, "ask_range", now=now, info=info, pending=queue,
                                         jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                                         best_ask=None,
                                         detail={"ask": None})
                continue
            best_ask = float(best_ask)
            if not (float(cfg["sniper_min_ask"]) - EPS <= best_ask <= float(cfg["sniper_max_ask"]) + EPS):
                self._sniper_gate_reject(cfg, row, side, "ask_range", now=now, info=info, pending=queue,
                                         jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                                         best_ask=best_ask,
                                         detail={"ask": best_ask, "min": cfg["sniper_min_ask"],
                                                 "max": cfg["sniper_max_ask"]})
                continue
            if self._min_fill_blocked(cfg, row, quotes, side, "sniper_5m"):
                self._sniper_gate_reject(cfg, row, side, "min_fill", now=now, info=info, pending=queue,
                                         jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                                         best_ask=best_ask,
                                         detail={"ask": best_ask, "floor": cfg["sniper_min_ask"]})
                continue
            prepared = self._sniper_prepare(
                cfg, now, row, quotes, side, jump_usd, gap_usd, spot_now, trigger_source=trigger_source,
                gap_meta=gap_meta,
                trigger_exchange_ts=_epoch_s(info.get("ts_ms")),
                trigger_recv_ts=_epoch_s(info.get("recv_wall_ms")), grid=grid,
                fire_path=fire_path, fire_event_source=trigger_source,
                fire_event_recv_ts=_epoch_s(info.get("recv_wall_ms")),
            )
            if defer_buy:
                return prepared
            if prepared is not None:
                self._sniper_execute(prepared)
            return True
        return None if defer_buy else False

    def _sniper_prepare(self, cfg, now, row, quotes, fav, jump_usd, gap_usd, spot_now, *,
                        trigger_source: str = "primary",
                        gap_meta: Optional[dict] = None,
                        trigger_exchange_ts: Optional[float] = None,
                        trigger_recv_ts: Optional[float] = None,
                        grid=None,
                        fire_path: str = "poll",
                        fire_event_source: Optional[str] = None,
                        fire_event_recv_ts: Optional[float] = None):
        decision_time = self.io.clock() if self.io.clock is not None else time.perf_counter()
        decision_ts = time.time()
        sent_now = decision_time if self.io.clock is not None else now
        gap_meta = {} if gap_meta is None else dict(gap_meta)
        row["sniper_5m"] = {"attempted": True, "side": fav, "attempted_at": now,
                            "jump_usd": jump_usd, "gap_usd": gap_usd, "spot": spot_now,
                            "trigger_source": trigger_source, **gap_meta}
        reason = None
        if sent_now >= row["end"]:
            reason = "expired"
        elif not cfg["fivemin_enabled"] and not cfg.get("sniper_5m_enabled"):
            reason = "disabled"
        elif self.state.get("paused_until_day") == self.state["day"]:
            reason = "daily_stop"
        shares, limit = float(cfg["sniper_shares"]), float(cfg["sniper_max_ask"])
        if reason is None:
            reserves_val = (
                self._cached_reserves
                if self._cached_reserves is not None
                else float(self.io.reserves(cfg))
            )
            free = cash_free(self.balance, self.sampled_at, sent_now,
                             reserves_val + cfg["fivemin_cash_buffer_usd"], self.spends)
            if free is None or free + EPS < shares * limit:
                reason = "cash"
        if reason:
            self._sniper_gate_reject(cfg, row, fav, reason, now=now,
                                     jump_usd=jump_usd, gap_usd=gap_usd, gap_meta=gap_meta,
                                     best_ask=side_best_ask(quotes, fav),
                                     detail={"reason": reason})
            self.save(force=True)
            self.io.log("fivemin_sniper_blocked", slug=row["slug"], reason=reason)
            return None
        token = row["up_token"] if fav == "up" else row["dn_token"]
        is_dry = dry_run(cfg)
        note = self._sniper_note(row, fav)
        return {
            "cfg": cfg, "now": now, "row": row, "quotes": quotes, "fav": fav,
            "jump_usd": jump_usd, "gap_usd": gap_usd, "spot_now": spot_now,
            "gap_meta": gap_meta,
            "trigger_source": trigger_source, "decision_time": decision_time,
            "shares": shares, "limit": limit, "token": token, "is_dry": is_dry,
            "trigger_exchange_ts": trigger_exchange_ts, "trigger_recv_ts": trigger_recv_ts,
            "post_meta": {"decision_ts": decision_ts},
            "grid": grid,
            "fire_path": fire_path,
            "fire_event_source": fire_event_source or trigger_source,
            "fire_event_recv_ts": fire_event_recv_ts,
            "first_seen_ts": note["first_seen_ts"],
            "first_reject_gate": note["first_reject_gate"],
            "first_reject_detail": note["first_reject_detail"],
            # Diagnostics: one reference read of the feed's latest live print; formatted after the POST.
            "rtds_live": getattr(self.rtds_feed, "_live", None),
        }

    def _sniper_execute(self, prepared: dict, *, lock: Optional[threading.RLock] = None):
        cfg = prepared["cfg"]
        now = prepared["now"]
        row = prepared["row"]
        quotes = prepared["quotes"]
        fav = prepared["fav"]
        jump_usd = prepared["jump_usd"]
        gap_usd = prepared["gap_usd"]
        spot_now = prepared["spot_now"]
        trigger_source = prepared.get("trigger_source", "primary")
        decision_time = prepared["decision_time"]
        shares = prepared["shares"]
        limit = prepared["limit"]
        token = prepared["token"]
        is_dry = prepared["is_dry"]
        post_meta = prepared.setdefault("post_meta", {})
        try:
            if self._buy_takes_post_meta():
                with self._order_scope():
                    result = self.io.buy(token, shares, limit, is_dry, post_meta=post_meta)
            else:
                with self._order_scope():
                    result = self.io.buy(token, shares, limit, is_dry)
        except Exception as exc:
            if lock is not None:
                with lock:
                    self.save(force=True)
            else:
                self.save(force=True)
            post_meta.setdefault("resp_complete_ts", time.time())
            self._log_sniper_latency(prepared, error=str(exc))
            self.io.log("fivemin_sniper_order_error", slug=row["slug"], side=fav,
                        limit=limit, error=str(exc))
            self.alert(f"5m SNIPER ORDER {self.io.label(row['start'])} {fav.upper()} order error @ {limit:.4f}: {exc}",
                       cfg, "fivemin_sniper_order_error")
            return
        if post_meta.get("resp_complete_ts") is None:
            post_meta["resp_complete_ts"] = time.time()
        response_time = self.io.clock() if self.io.clock is not None else time.perf_counter()
        latency_ms = (response_time - decision_time) * 1000
        if is_dry:
            result = dry_fill(quotes.get(fav, {}), shares, limit)
        filled = float(result.get("shares", 0))
        cost = float(result.get("cost", filled * limit))
        avg = result["price"] if is_dry else cost / filled if filled else 0.0

        def _commit():
            row["sniper_5m"]["position"] = {
                "token": token, "side": fav, "shares": filled, "cost": cost, "avg_px": avg,
                "dumped": False, "proceeds": 0.0, "settled": False, "pnl": None,
                "status": result.get("status", "posted"), "dry_run": is_dry,
                "filled_at": now, "kind": "sniper_5m",
            }
            if cost > 0 and not is_dry:
                self.spends.append({"ts": now, "cost": cost})
            self.save(force=True)

        if lock is not None:
            with lock:
                _commit()
        else:
            _commit()
        kind = "fivemin_sniper_nofill" if filled == 0 and not is_dry else "fivemin_sniper_fill"
        self._log_sniper_latency(
            prepared, result={"status": result.get("status"), "shares": filled,
                              "price": avg if filled else None,
                              "timing": result.get("timing")},
        )
        self.io.log(kind, slug=row["slug"], condition_id=row["condition_id"], side=fav,
                    price=avg, size=filled, usdc=cost, status=result.get("status"),
                    limit=limit,
                    latency_ms=latency_ms, timing=result.get("timing"),
                    jump_usd=jump_usd, gap_usd=gap_usd, spot=spot_now,
                    trigger_source=trigger_source, ttm=row["end"] - now,
                    **prepared.get("gap_meta", {}),
                    **decision_book_fields(quotes.get(fav, {}), limit),
                    **rtds_compare_fields(prepared))
        if filled > 0:
            if lock is not None:
                with lock:
                    self._low_fill_exit(cfg, now, row, row["sniper_5m"]["position"], quotes, "sniper_5m")
            else:
                self._low_fill_exit(cfg, now, row, row["sniper_5m"]["position"], quotes, "sniper_5m")

    def _buy_takes_post_meta(self) -> bool:
        """True when ``io.buy`` accepts the ``post_meta`` capture keyword."""
        buy = self.io.buy
        cached = self._buy_post_meta_ok
        if cached is not None and cached[0] is buy:
            return cached[1]
        try:
            inspect.signature(buy).bind("tok", 1.0, 0.5, False, post_meta={})
        except (TypeError, ValueError):
            ok = False
        else:
            ok = True
        self._buy_post_meta_ok = (buy, ok)
        return ok

    def _log_sniper_latency(self, prepared: dict, result: Optional[dict] = None, *, error: Optional[str] = None):
        """One JSON line per sniper order; built only after the POST returned."""
        feed_recv = None
        first_feed = None
        try:
            grid = prepared.get("grid")
            snapshot_fn = getattr(grid, "feed_recv_snapshot", None)
            if callable(snapshot_fn):
                # Uses only cached per-source recv stamps, so it stays off the send path.
                snap = snapshot_fn(float(prepared["cfg"].get("sniper_window_ms", 500.0)))
                feed_recv = snap.get("feed_recv") or None
                first_feed = snap.get("first_feed")
        except Exception:
            feed_recv = first_feed = None
        try:
            fields = order_latency_fields(prepared, result, error=error,
                                          feed_recv=feed_recv, first_feed=first_feed)
        except Exception:
            return
        fields.update(rtds_compare_fields(prepared))
        # Gap-estimator context rides with the fill/nofill line for the same decision.
        fields.update(prepared.get("gap_meta") or {})
        self.io.log("sniper_order_latency", **fields)

    def _sniper_enter(self, cfg, now, row, quotes, fav, jump_usd, gap_usd, spot_now, *, trigger_source: str = "primary"):
        prepared = self._sniper_prepare(
            cfg, now, row, quotes, fav, jump_usd, gap_usd, spot_now, trigger_source=trigger_source
        )
        if prepared is not None:
            self._sniper_execute(prepared)

    def _low_fill_exit(self, cfg, now, row, p, quotes, kind):
        if not cfg.get("fivemin_low_fill_exit", True):
            return
        floor = float(cfg.get("sniper_min_ask" if kind == "sniper_5m" else "fivemin_min_fill_px", 0))
        if floor <= 0 or p["shares"] <= 0 or p["dumped"] or p["avg_px"] >= floor - EPS:
            return
        decision = quotes.get(p["side"], {})
        book = decision
        live = getattr(self.io, "live_book", None)
        if live is not None:
            try:
                fresh = live(p["token"])
            except Exception:
                fresh = None
            if fresh and fresh.get("bid") is not None:
                book = fresh
        if book.get("bid") is None:
            self.io.log("fivemin_low_fill_exit_skip", slug=row["slug"], condition_id=row["condition_id"],
                        kind=kind, side=p["side"], reason="no_bid")
            return
        p["dumped"] = True
        p["low_fill_exit"] = True
        self.save(force=True)
        shares = p["shares"]
        try:
            with self._order_scope():
                result = self.io.sell(row, p, book, cfg, now)
        except Exception as exc:
            p["dumped"] = False
            p["low_fill_exit_failed"] = True
            self.save(force=True)
            self.io.log("fivemin_low_fill_exit_error", slug=row["slug"], condition_id=row["condition_id"],
                        kind=kind, side=p["side"], error=str(exc))
            self.alert(f"5m {self.io.label(row['start'])} LOW FILL EXIT {kind} error: {exc}",
                       cfg, "fivemin_low_fill_exit_error")
            return
        sold = min(shares, max(0.0, float(result.get("shares", 0))))
        proceeds = float(result.get("proceeds", sold * float(result.get("price", book["bid"]))))
        p["shares"] -= sold
        p["proceeds"] += proceeds
        remaining = p["shares"]
        if remaining > 0.01:
            p["dumped"] = False
        self.save(force=True)
        pnl = p["proceeds"] - p["cost"]
        self.io.log("fivemin_low_fill_exit", slug=row["slug"], condition_id=row["condition_id"],
                    kind=kind, side=p["side"], avg_fill=p["avg_px"], floor=floor,
                    shares=sold, proceeds=proceeds, remaining=remaining, pnl=pnl,
                    book_src="live" if book is not decision else "decision",
                    status=result.get("status"))
        self.alert(f"5m {self.io.label(row['start'])} LOW FILL EXIT {kind} avg {p['avg_px']:.4f} < {floor:.2f}; "
                   f"sold {sold:g} for {proceeds:.2f}; P&L={pnl:.2f}",
                   {**cfg, "fivemin_dry_run": p.get("dry_run", dry_run(cfg))}, "fivemin_low_fill_exit")

    def _schedule_post_reject(self, row, fav, token, limit):
        fetch = getattr(self.io, "rest_book", None)
        if fetch is None:
            return

        def worker():
            try:
                started = time.perf_counter()
                book = fetch(token)
                refetch_ms = (time.perf_counter() - started) * 1000.0
                all_asks = ask_levels(book or {})
                below = [size for px, size in all_asks if px <= limit + EPS]
                self.io.log("fivemin_post_reject_book", slug=row["slug"],
                            condition_id=row["condition_id"], side=fav, token=token,
                            limit=limit,
                            post_reject_best_ask=all_asks[0][0] if all_asks else None,
                            post_reject_depth=round(sum(below), 6),
                            refetch_ms=round(refetch_ms, 1))
            except Exception:
                return

        thread = threading.Thread(target=worker, daemon=True, name="fivemin-post-reject-book")
        self._refetch_threads.append(thread)
        del self._refetch_threads[:-8]
        try:
            thread.start()
        except Exception:
            self._refetch_threads.remove(thread)

    def _enter(self, cfg, now, row, quotes, loser, fav, ratio, proxy, persisted, mom30=None):
        if self._min_fill_blocked(cfg, row, quotes, fav, "main"):
            return
        decision_time = self.io.clock() if self.io.clock is not None else time.perf_counter()
        row["entered"] = True
        row["main_attempts"] = row.get("main_attempts", 0) + 1
        row["last_main_attempt_ts"] = now
        sent_now = decision_time if self.io.clock is not None else now

        def record_signal():
            self.save(force=True)

            def fields():
                log_books = deepcopy({side: quotes.get(side) or {} for side in ("up", "down")})
                for book in log_books.values():
                    book["bids"] = book.get("bids", [])[:3]
                    book["asks"] = ask_levels(book)[:3]
                return {"ts": now, "slug": row["slug"], "condition_id": row["condition_id"],
                        "attempt": row["main_attempts"],
                        "ttm": row["end"] - now, "gate_ratio": ratio, "proxy": proxy,
                        "strike": row["strike"], "offset": row.get("offset"),
                        "books": log_books, "loser": loser, "persisted_s": persisted,
                        **ask_depth(quotes.get(fav, {}))}

            # ask_depth/deepcopy are pure; with tick_lock_short they run at flush.
            log_fields = getattr(self.io.log, "log_fields", None)
            if callable(log_fields):
                log_fields("fivemin_signal", fields)
            else:
                self.io.log("fivemin_signal", **fields())

        reason = None
        if sent_now >= row["end"]:
            reason = "expired"
        elif not cfg["fivemin_enabled"]:
            reason = "disabled"
        elif self.state.get("paused_until_day") == self.state["day"]:
            reason = "daily_stop"
        if reason:
            if reason == "daily_stop":
                self.runs.setdefault(row["condition_id"], {})["last_reason"] = "daily_stop"
            record_signal()
            self.io.log("fivemin_signal_blocked", slug=row["slug"], reason=reason)
            return
        shares, limit = float(cfg["fivemin_shares"]), float(cfg["fivemin_buy_limit"])
        reserved = self.io.reserves(cfg)
        free = cash_free(self.balance, self.sampled_at, sent_now, reserved + cfg["fivemin_cash_buffer_usd"], self.spends)
        if free is None or free + EPS < shares * limit:
            record_signal()
            self.io.log("fivemin_cash_skip", slug=row["slug"], free=free, required=shares * limit)
            return
        token = row["up_token"] if fav == "up" else row["dn_token"]
        is_dry = dry_run(cfg)
        error = None
        try:
            with self._order_scope():
                result = self.io.buy(token, shares, limit, is_dry)
        except Exception as exc:
            error = str(exc)
        response_time = self.io.clock() if self.io.clock is not None else time.perf_counter()
        latency_ms = (response_time - decision_time) * 1000
        if error is not None:
            record_signal()
            self.io.log("fivemin_order_error", slug=row["slug"], side=fav, limit=limit,
                        error=error, latency_ms=latency_ms)
            self.alert(f"5m {row['slug']} {fav.upper()} order error @ {limit:.4f}: {error}",
                       cfg, "fivemin_order_error")
            return
        if is_dry:
            result = dry_fill(quotes.get(fav, {}), shares, limit)
        filled = float(result.get("shares", 0))
        cost = float(result.get("cost", filled * limit))
        avg = result["price"] if is_dry else cost / filled if filled else 0.0
        status = result.get("status")
        retryable = (filled == 0 and not is_dry and isinstance(status, str)
                     and status.lower().startswith("reject:") and empty_fak_status(status))
        if filled == 0 and not is_dry:
            row["nofill_count"] = row.get("nofill_count", 0) + 1
        if retryable:
            row["entered"] = False
            self.runs.setdefault(row["condition_id"], {})["eval_logged"] = False
        else:
            row["position"] = {
                "token": token, "side": fav, "shares": filled, "cost": cost, "avg_px": avg,
                "dumped": False, "proceeds": 0.0, "settled": False, "pnl": None,
                "status": result.get("status", "posted"), "dry_run": is_dry,
                "filled_at": now,
            }
        if cost > 0 and not is_dry:
            self.spends.append({"ts": now, "cost": cost})
        record_signal()
        self.io.log("fivemin_fill", slug=row["slug"], condition_id=row["condition_id"],
                    attempt=row["main_attempts"],
                    price=avg, size=filled, usdc=cost, status=result.get("status"),
                    fees=result.get("fees"), dry_run=is_dry, latency_ms=latency_ms,
                    timing=result.get("timing"), btc_mom30_usd=mom30,
                    **decision_book_fields(quotes.get(fav, {}), limit))
        if filled == 0 and not is_dry:
            self.io.log("fivemin_signal_nofill", slug=row["slug"], side=fav, limit=limit,
                        attempt=row["main_attempts"], retryable=retryable,
                        latency_ms=latency_ms, timing=result.get("timing"), btc_mom30_usd=mom30,
                        **decision_book_fields(quotes.get(fav, {}), limit))
            self._schedule_post_reject(row, fav, token, limit)
            if row["nofill_count"] == 1:
                self.alert(f"5m {row['slug']} {fav.upper()} no fill @ {limit:.4f}", cfg, "fivemin_signal_nofill")
            self.save(force=True)
            return
        else:
            tag = f"realistic fill {filled:g} @ {avg:.4f} (of {shares:g}, book walk, fee {float(result.get('fees') or 0):.2f})" if is_dry else f"fill {filled:g} @ {avg:.4f}; {latency_ms:.0f}ms"
            self.alert(f"5m {self.io.label(row['start'])} {fav.upper()} {tag}; ttm={row['end']-now:.1f}s gate={ratio:.3f}", cfg, "fivemin_fill")
        if filled > 0:
            self._low_fill_exit(cfg, now, row, row["position"], quotes, "main")

    def _winner(self, now, row):
        winner = None
        source = "rtds_boundary"
        if row.get("strike") is not None and row["end"] in self.boundaries:
            winner = "up" if self.boundaries[row["end"]] >= row["strike"] else "down"
        elif row["end"] + 120 <= now <= row["end"] + 3600 and now >= row.get("gamma_next", 0):
            row["gamma_next"] = now + 30
            try:
                winner = self.io.gamma_winner(row["slug"])
            except Exception:
                winner = None
            source = "gamma_outcomePrices"
        return winner, source

    def _manage(self, cfg, now, row, quotes):
        p = row["position"]
        if now >= row["end"]:
            winner, source = self._winner(now, row)
            if winner in ("up", "down"):
                self._settle(cfg, now, row, winner, source)
            return
        if p["dumped"] or p["shares"] <= 0:
            return
        held, other = p["side"], "down" if p["side"] == "up" else "up"
        bid = quotes.get(held, {}).get("bid")
        opposite = quotes.get(other, {}).get("bid")
        ok = bid is not None and opposite is not None and bid < cfg["fivemin_dump_held_below"] - EPS and opposite + EPS >= cfg["fivemin_dump_other_min"]
        run = self.runs.setdefault(row["condition_id"], {})
        run["dump"], ready = run_ready(run.get("dump"), ok, now, cfg["fivemin_dump_persist_s"])
        if not ready:
            return
        if p["shares"] * bid + EPS < cfg["fivemin_min_notional_usd"]:
            if not p.get("notional_logged"):
                p["notional_logged"] = True
                self.io.log("fivemin_dump_skip_notional", slug=row["slug"], shares=p["shares"], bid=bid)
                self.save(force=True)
            return
        p["dumped"] = True
        self.save(force=True)
        if self.io.clock is not None and self.io.clock() >= row["end"]:
            return
        with self._order_scope():
            result = self.io.sell(row, p, quotes[held], cfg, now)
        sold = min(p["shares"], max(0.0, float(result.get("shares", 0))))
        proceeds = float(result.get("proceeds", sold * float(result.get("price", bid))))
        p["shares"] -= sold
        p["proceeds"] += proceeds
        self.save(force=True)
        self.io.log("fivemin_dump", slug=row["slug"], condition_id=row["condition_id"],
                    shares=sold, price=proceeds / sold if sold else None,
                    proceeds=proceeds, pnl=p["proceeds"] - p["cost"], status=result.get("status"))
        self.alert(f"5m {self.io.label(row['start'])} dump {sold:g} @ {proceeds/sold if sold else 0:.4f}; P&L={p['proceeds']-p['cost']:.2f}",
                   {**cfg, "fivemin_dry_run": p.get("dry_run", dry_run(cfg))}, "fivemin_dump")

    def _settle(self, cfg, now, row, winner, source, position=None):
        p = row["position"] if position is None else position
        if p.get("settled"):
            return
        pnl = settlement_pnl(p, winner)
        p.update(settled=True, pnl=pnl)
        self.state["realized"] += pnl
        stopped = self.state["realized"] <= cfg["fivemin_daily_stop_usd"] and self.state.get("paused_until_day") != self.state["day"]
        if stopped:
            self.state["paused_until_day"] = self.state["day"]
        self.save(force=True)
        if not self.io.durable():
            raise OSError("fivemin settlement not durable")
        kind = p.get("kind")
        event = ("fivemin_side98_settle" if kind == "side98"
                 else "fivemin_sniper_settle" if kind == "sniper_5m" else "fivemin_settle")
        self.io.log(event, slug=row["slug"], condition_id=row["condition_id"], winner=winner, source=source, pnl=pnl)
        self._redeem_remainder(cfg, now, row)
        if stopped:
            self.io.log("fivemin_daily_stop", day=self.state["day"], pnl=self.state["realized"])
            self.alert(f"5m daily stop {self.state['day']}: {self.state['realized']:.2f}", cfg, "fivemin_daily_stop")

    def _redeem_remainder(self, cfg, now, row):
        eligible = [p for p in positions(row) if p.get("settled") and p.get("shares", 0) > 0
                    and not p.get("dry_run") and not p.get("redeem_enqueued")]
        if not eligible:
            return
        if cfg.get("redeem_enabled"):
            if not any(p.get("redeem_enqueued") for p in positions(row)):
                self.io.redeem(row, now)
            for p in eligible:
                p["redeem_enqueued"] = True
            self.save(force=True)
        else:
            for p in eligible:
                if not p.get("redeem_disabled_logged"):
                    p["redeem_disabled_logged"] = True
                    self.io.log("fivemin_redeem_disabled", slug=row["slug"])
                    self.save(force=True)


class Runner:
    """Own discovery, feeds and cash polling on the isolated 5m loop."""
    def __init__(self, strategy: Strategy, cfg: Callable, gateway, chain, funder: str,
                 grid, binance, rtds, book_feed, *, clock=time.time, tape=None):
        self.strategy, self.cfg = strategy, cfg
        self.tape = tape
        self.gateway, self.chain, self.funder = gateway, chain, funder
        self.grid, self.binance, self.rtds, self.books = grid, binance, rtds, book_feed
        try:
            self.strategy.rtds_feed = rtds
        except Exception:
            pass
        self.clock = clock
        self.next_discover = 0.0
        self.next_cash = 0.0
        self.current = None
        self._last_markets = None
        self._last_poll = {}
        self._warmup_tokens = frozenset()
        self._io_stop = threading.Event()
        self._io_thread = None
        self._io_lock = threading.Lock()
        self._tick_lock = threading.RLock()
        self.hotpath_gc = None
        self._order_in_flight = 0
        self.feed_process = None
        self.local_grid = None
        self._markets = []
        self._balance = None
        self._gamma_pending = set()
        self._gamma_results = {}
        self.gamma_fetch = None
        self.gamma_strike_fetch = None
        self._gamma_strike_poll = {}
        self._rtds_started = False
        self.rtds_last_sample = self.clock()
        self.rtds_last_reconnect = 0.0
        try:
            if hasattr(self.binance, "_on_tick") and getattr(self.binance, "_on_tick", None) is None:
                self.binance._on_tick = self.on_binance_tick
        except Exception:
            pass
        try:
            self.strategy.io.rest_book = self._rest_refetch_book
            self.strategy.io.live_book = self._live_book
            if tape is not None:
                orig = self.strategy.io.log

                def tee(event, **fields):
                    orig(event, **fields)
                    if event in RECORD_EVENTS:
                        try:
                            tape.event(event, fields)
                        except Exception:
                            pass

                self.strategy.io.log = tee
        except Exception:
            pass

    def on_binance_tick(self, exchange_ms: float, price: float):
        """In-process feed wake-up: run the jump scan on this thread's grid."""
        cfg = settings(self.cfg())
        if not self._sniper_wants_trigger(cfg):
            return
        best_fn = getattr(self.grid, "best_jump_in_window", None) if cfg.get("sniper_extra_ws_enabled", True) else None
        jump_fn = getattr(self.grid, "jump_in_window", None)
        if not callable(best_fn) and not callable(jump_fn):
            return
        try:
            info = best_fn(float(cfg["sniper_window_ms"])) if callable(best_fn) else None
            if info is None and callable(jump_fn):
                info = jump_fn(float(cfg["sniper_window_ms"]))
        except Exception:
            return
        self._sniper_on_jump(cfg, info)

    def on_feed_trigger(self, trigger: dict) -> None:
        """feed_process wake-up: the child already ran the scan, so trust its verdict.

        ``recv_wall_ms`` here is the child's local arrival stamp, i.e. the same
        per-feed receive time the in-process path records in the tick ring, so
        ``recv_to_decision_ms`` and ``sniper_order_latency`` keep their meaning.
        """
        cfg = settings(self.cfg())
        if not self._sniper_wants_trigger(cfg):
            return
        from buy.feed_process import trigger_to_jump_info

        self._sniper_on_jump(cfg, trigger_to_jump_info(trigger))

    def _sniper_wants_trigger(self, cfg) -> bool:
        if not cfg.get("sniper_5m_enabled", False) or not cfg.get("sniper_event_driven", True):
            return False
        row = self.current
        if row is None or row.get("sniper_5m") or row.get("strike") is None:
            return False
        now = self.clock()
        return bool(row["start"] <= now < row["end"] and row.get("skip_reason") != "startup")

    def _sniper_on_jump(self, cfg, info) -> None:
        now = self.clock()
        row = self.current
        if info is None or row is None:
            return
        threshold = float(cfg["sniper_jump_usd"]) - EPS
        if float(info["up_jump"]) < threshold and float(info["down_jump"]) < threshold:
            return
        if not self._tick_lock.acquire(timeout=0.05):
            self._log_sniper_lock_miss(now)
            return
        prepared = None
        effects = None
        rejects: list[dict] = []
        try:
            if row.get("sniper_5m"):
                return
            sides = {}
            source_fn = getattr(self.books, "source", None)
            for side, token in (("up", row["up_token"]), ("down", row["dn_token"])):
                try:
                    top = self.books.usable(token)
                except Exception:
                    top = None
                if top is not None:
                    raw_src = source_fn(token) if callable(source_fn) else None
                    src = raw_src if isinstance(raw_src, str) else "live"
                    age_val = getattr(top, "age", None)
                    age_ms = round(float(age_val) * 1000.0, 1) if isinstance(age_val, (int, float)) else None
                    sides[side] = {"bid": top.bid, "ask": top.ask, "bids": top.bids, "asks": top.asks,
                                   "src": src, "age_ms": age_ms}
            with self._defer_effects(cfg) as effects:
                prepared = self.strategy._sniper_check(
                    cfg, now, row, sides, self.grid, row["end"] - now, defer_buy=True,
                    fire_path="tick", gate_rejects=rejects,
                )
        except Exception as exc:
            self._on_error("fivemin_sniper_tick_error", exc)
        finally:
            self._tick_lock.release()
            if effects is not None:
                # A blocked-jump line is journal-only; it must not delay the POST.
                effects.flush()
        if prepared is not None:
            try:
                self.strategy._sniper_execute(prepared, lock=self._tick_lock)
            except Exception as exc:
                self._on_error("fivemin_sniper_tick_error", exc)
        # Gate-reject journal lines are written only after any order POST.
        self.strategy._flush_gate_rejects(rejects)

    def _log_sniper_lock_miss(self, now: float) -> None:
        """A trigger arrived while another thread held the lock (throttled)."""
        last = getattr(self, "_lock_miss_logged_at", None)
        if last is not None and now - last < 30.0:
            return
        self._lock_miss_logged_at = now
        self._on_error("fivemin_sniper_lock_miss", "tick_lock busy for 50ms")

    def _live_book(self, token):
        try:
            ws = getattr(self.books, "ws", None)
            src = ws if ws is not None else self.books
            top = src.usable(token)
        except Exception:
            return None
        if top is None or top.bid is None:
            return None
        return {"bid": top.bid, "ask": top.ask, "bids": top.bids, "asks": top.asks, "src": "live"}

    def _rest_refetch_book(self, token):
        rest = getattr(self.books, "rest", None)
        fetch = getattr(rest if rest is not None else self.books, "fetch_pair", None)
        if fetch is None:
            return None
        row = next((r for r in self.strategy.state["markets"].values()
                    if token in (r.get("up_token"), r.get("dn_token"))), None)
        if row is None:
            return None
        fail = {}
        up_tok, dn_tok = row.get("up_token"), row.get("dn_token")
        try:
            accepts_fail = inspect.signature(fetch).bind(None, None, fail={}) is not None
        except (TypeError, ValueError):
            accepts_fail = False
        try:
            rows = fetch(up_tok, dn_tok, fail=fail) if accepts_fail else fetch(up_tok, dn_tok)
        except Exception:
            return None
        if not isinstance(rows, (tuple, list)) or len(rows) < 2 or fail.get("failed"):
            return None
        entry = rows[0] if token == up_tok else rows[1]
        if isinstance(entry, dict) and entry.get("failed"):
            return None
        try:
            _bid, _size, bids, _ask, _ask_size, asks, _age = entry
        except (TypeError, ValueError):
            return None
        return {"bids": bids, "asks": asks}

    def start(self):
        self._io_stop.clear()
        if not self._start_feed_process():
            self.binance.start()
        if not uses_gamma_binance(settings(self.cfg())):
            self.rtds.start()
            self._rtds_started = True
        self.books.start()
        self._io_thread = threading.Thread(target=self._io_run, name="mintbot-fivemin-io", daemon=True)
        self._io_thread.start()

    # -- feed process (``feed_process``) ---------------------------------
    def _start_feed_process(self) -> bool:
        """Start the child feed detector; False means "use in-process feeds".

        The flag defaults off, so the default path is exactly the old one: the
        Binance feed runs here and ``on_binance_tick`` drives the sniper.
        """
        cfg = settings(self.cfg())
        if not cfg.get("feed_process", False):
            return False
        from buy.feed_process import FeedProcessClient

        client = FeedProcessClient(cfg, on_trigger=self.on_feed_trigger, log=self._feedproc_log,
                                   on_fallback=self._feedproc_fallback)
        if not client.start():
            self._feedproc_log("feed_process_unavailable", fallback="in_process")
            return False
        self.feed_process = client
        # Reads (twap60 / price_at / latest_exchange_ms / window scans) come from
        # the child's ring and never touch the wire. ``self.local_grid`` keeps the
        # in-process grid for the fallback below.
        self.local_grid = self.grid
        if client.grid is not None:
            self.grid = client.grid
        self._feedproc_log("feed_process_grid", mode="shared_ring")
        return True

    def _feedproc_log(self, event: str, **fields) -> None:
        try:
            self.strategy.io.log(event, **fields)
        except Exception:
            pass

    def _feedproc_fallback(self, reason: str) -> None:
        """The child died or went silent: take the feeds back in this process."""
        try:
            self.binance.start()
        except Exception as exc:
            self._feedproc_log("feed_process_fallback_start_fail", error=str(exc)[:200],
                               reason=reason)
            return
        if self.feed_process is not None:
            try:
                self.feed_process.stop()
            except Exception:
                pass
            self.feed_process = None
        if self.local_grid is not None:
            self.grid = self.local_grid
        self._feedproc_log("feed_process_fallback_ready", reason=reason, mode="in_process")

    def _stop_feed_process(self) -> None:
        if self.feed_process is not None:
            try:
                self.feed_process.stop()
            except Exception:
                pass
            self.feed_process = None

    def stop(self):
        self._io_stop.set()
        if self._io_thread is not None:
            self._io_thread.join(timeout=5)
        self._stop_feed_process()
        self.binance.stop()
        if self._rtds_started:
            self.rtds.stop()
        self.books.stop()
        if self.tape is not None:
            try:
                self.tape.close()
            except Exception:
                pass

    def request_gamma(self, slug):
        with self._io_lock:
            if slug in self._gamma_results:
                return self._gamma_results.pop(slug)
            self._gamma_pending.add(slug)
        return None

    def _io_run(self):
        while not self._io_stop.is_set():
            self._io_once(self.clock())
            self._io_stop.wait(0.1)

    def _io_once(self, now):
        """One IO-thread pass: discovery, balance, Gamma requests, RTDS watchdog."""
        cfg = settings(self.cfg())
        log_health = getattr(self.binance, "log_health", None)
        if callable(log_health):
            log_health()
        if now >= self.next_discover:
            self.next_discover = now + 20
            try:
                markets = self.gateway.discover([cfg["fivemin_series_slug"]])
                with self._io_lock:
                    self._markets = list(markets)
            except Exception as exc:
                self._on_error("fivemin_discovery_error", exc)
        if now >= self.next_cash:
            self.next_cash = now + 30
            try:
                balance = self.chain.pUSD_balance(cfg["pUSD_address"], self.funder)
                with self._io_lock:
                    self._balance = (now, balance)
            except Exception as exc:
                self._on_error("fivemin_balance_error", exc)
        with self._io_lock:
            requests = list(self._gamma_pending)
            self._gamma_pending.clear()
        for slug in requests:
            try:
                result = self.gamma_fetch(slug) if self.gamma_fetch else None
            except Exception as exc:
                self._on_error("fivemin_gamma_error", exc)
                result = None
            with self._io_lock:
                self._gamma_results[slug] = result
        if uses_gamma_binance(cfg):
            self._poll_gamma_strikes(cfg, now)
        else:
            silent_s = float(cfg["fivemin_rtds_silent_s"])
            if now - self.rtds_last_sample >= silent_s and now - self.rtds_last_reconnect >= silent_s:
                try:
                    self.rtds.reconnect("fivemin_silent")
                except Exception:
                    pass
                self.rtds_last_reconnect = now
                self._on_error("fivemin_rtds_stall", f"fivemin_silent silent_s={silent_s:g}")

    def _poll_gamma_strikes(self, cfg, now):
        """Fetch Gamma priceToBeat for open 5m markets that still lack a strike."""
        pending = []
        for row in self.strategy.state["markets"].values():
            if row.get("strike") is not None:
                continue
            start = float(row.get("start") or 0)
            end = float(row.get("end") or 0)
            if start <= now < end:
                pending.append(gamma_5m_slug(start))
        for slug in pending:
            last = self._gamma_strike_poll.get(slug, 0.0)
            if now - last < 1.0:
                continue
            self._gamma_strike_poll[slug] = now
            try:
                if self.gamma_strike_fetch is not None:
                    value = self.gamma_strike_fetch(slug)
                else:
                    value = fetch_gamma_price_to_beat(slug, now=now)
            except Exception as exc:
                self._on_error("fivemin_gamma_strike_error", exc)
                value = None
            if isinstance(value, bool) or value is None:
                parsed = None
            elif isinstance(value, (int, float)):
                parsed = _finite_float(value)
            else:
                parsed = parse_gamma_price_to_beat(value)
            if parsed is not None and parsed > 0:
                self.strategy.gamma_strikes[slug] = float(parsed)

    def _on_error(self, event, exc):
        try: self.strategy.io.log(event, error=str(exc)[:240])
        except Exception: pass

    def tick(self):
        self._tick_once()

    def _tick_once(self):
        cfg = settings(self.cfg())
        now = self.clock()
        # Lock window 1: read/shared-state prep. Ends before the REST book poll,
        # which is network I/O.
        with self._tick_lock:
            now, chosen, to_poll = self._tick_prepare(cfg, now)
        poll = getattr(self.books, "poll", None)
        if callable(poll):
            for up_tok, dn_tok in to_poll:
                poll(now, up_tok, dn_tok)
        # Lock window 2: books -> quotes -> strategy.tick. The tick mutates the
        # shared rows the feed thread's sniper path also touches, so it stays
        # inside the lock. ``tick_lock_short`` moves only the pure parts out:
        # logging/alerts (json encoding plus the journal write) and, when the
        # books do not change during the tick, nothing else.
        effects = None
        try:
            with self._tick_lock:
                with self._defer_effects(cfg) as effects:
                    quotes = self._tick_decide(cfg, now, chosen)
        finally:
            if effects is not None:
                # Journal write and alert dispatch happen here, with the lock
                # released. Also runs when the tick raised, so nothing logged
                # before the failure is lost.
                effects.flush()
        if self.tape is not None:
            try:
                self.tape.sample(cfg, now, chosen, quotes, self.grid, self.strategy)
                self.tape.prune(now)
            except Exception:
                pass

    @contextmanager
    def _defer_effects(self, cfg):
        """Buffer ``io.log``/``io.alert`` for one tick (``tick_lock_short`` only).

        Both return ``None`` and no decision reads them, so a log line written
        outside the lock is indistinguishable from one written inside it - except
        that json encoding and the journal write no longer block the feed thread.
        ``io.save`` is never buffered: a snapshot must capture the state as it was
        when the mutation happened.
        """
        if not cfg.get("tick_lock_short", False):
            yield None
            return
        io = self.strategy.io
        effects = TickEffects(io)
        original_log, original_alert = io.log, io.alert
        try:
            io.log, io.alert = effects.log, effects.alert
            yield effects
        finally:
            io.log, io.alert = original_log, original_alert

    def _tick_prepare(self, cfg, now):
        """Everything the tick needs from shared state, plus the mutations it owns."""
        # gc_freeze_hotpath safe point: after a 5m boundary, with no order in
        # flight. A no-op when the flag is off.
        if self.hotpath_gc is not None:
            try:
                self.hotpath_gc.maybe_collect(now, self._order_in_flight)
            except Exception:
                pass
        if not uses_gamma_binance(cfg):
            samples = list(self.rtds.drain())
            if samples:
                self.rtds_last_sample = now
            self.strategy.boundary_samples(samples)
            # E3 offsets fold in one Chainlink live sample per new ``obs_ts``, here on
            # the main loop. ``_sniper_scan`` (also the feed-thread path) only reads them.
            latest_live = getattr(self.rtds, "latest_live", None)
            try:
                live = latest_live() if callable(latest_live) else getattr(self.rtds, "_live", None)
            except Exception:
                live = None
            try:
                self.strategy.sniper_e3.update(cfg, live, self.grid, now)
            except Exception:
                pass
        with self._io_lock:
            markets = self._markets
            balance = self._balance
            self._balance = None
        if markets is not self._last_markets:
            self._last_markets = markets
            for market in markets:
                if market.active and not market.closed and not market.neg_risk and str(market.condition_id) not in self.strategy.state["markets"]:
                    self.strategy.add_market(market, now=now)
        if balance is not None:
            self.strategy.sample_cash(*balance)
        self._last_poll = {cid: stamp for cid, stamp in self._last_poll.items()
                           if cid in self.strategy.state["markets"]}
        rows = [self.strategy.state["markets"][cid] for cid in self.strategy._active]
        current = [row for row in rows if row["start"] <= now < row["end"]]
        upcoming = sorted((row for row in rows if row["start"] > now), key=lambda row: row["start"])
        self.current = max(current, key=lambda row: row["start"]) if current else (upcoming[0] if upcoming else None)
        chosen = ([self.current] if self.current else []) + [row for row in upcoming if row is not self.current][:1]
        # Restored open positions remain managed outside their entry window.
        for row in rows:
            if self._has_position(row) and row not in chosen:
                chosen.append(row)
        chosen = [row for row in chosen if self._market_active(row, now, cfg)]
        tokens = [token for row in chosen for token in (row["up_token"], row["dn_token"])]
        self.books.set_tokens(tokens)
        if not dry_run(cfg) and self.strategy.io.warmup is not None:
            token_set = frozenset(tokens)
            if token_set != self._warmup_tokens:
                self._warmup_tokens = token_set
                self.strategy.io.warmup(tokens)
        self.books.set_stale_s(cfg["fivemin_book_stale_s"])
        self.books.set_min_size(0.0)
        to_poll = []
        if getattr(self.books, "poll", None) is not None:
            for row in chosen:
                cid = row["condition_id"]
                if now - self._last_poll.get(cid, float("-inf")) + EPS >= float(cfg["fivemin_poll_s"]):
                    self._last_poll[cid] = now
                    to_poll.append((row["up_token"], row["dn_token"]))
        return now, chosen, to_poll

    def _tick_decide(self, cfg, now, chosen):
        """Books -> quotes -> one strategy tick. Caller holds ``_tick_lock``."""
        quotes = {}
        for row in chosen:
            sides = {}
            for side, token in (("up", row["up_token"]), ("down", row["dn_token"])):
                top = self.books.usable(token)
                if top is not None:
                    source = getattr(self.books, "source", None)
                    src = source(token) if callable(source) else None
                    sides[side] = {"bid": top.bid, "ask": top.ask, "bids": top.bids, "asks": top.asks,
                                   "src": src if isinstance(src, str) else "rest",
                                   "age_ms": None if getattr(top, "age", None) is None
                                   else round(top.age * 1000.0, 1)}
                else:
                    bid_status = getattr(self.books, "reason", None) or getattr(self.books, "bid_status", None)
                    status = bid_status(token) if callable(bid_status) else "missing"
                    sides[side] = {"bid": None, "miss": status}
            quotes[row["condition_id"]] = sides
        self.strategy.io.gamma_winner = self.request_gamma
        self.strategy.tick(cfg, self.clock(), self.grid, quotes)
        return quotes

    @staticmethod
    def _has_position(row):
        return pending_position(row)

    def _active_window_s(self, cfg):
        win = float(cfg["fivemin_active_window_s"])
        if cfg.get("sniper_5m_enabled", False):
            win = max(win, float(cfg.get("sniper_ttm_max_s", 240)) + 60.0)
        return win

    def _market_active(self, row, now, cfg):
        return 0 < row["end"] - now <= self._active_window_s(cfg) or self._has_position(row)

    def sleep_s(self):
        now = self.clock()
        cfg = settings(self.cfg())
        win = self._active_window_s(cfg)
        for cid in self.strategy._active:
            row = self.strategy.state["markets"][cid]
            if self._has_position(row) or 0 < row["end"] - now <= win + 1:
                return max(0.1, float(cfg["fivemin_poll_s"]))
        return 1.0


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict):
        raise ValueError("fivemin state must be an object")
    return state
