"""Gamma priceToBeat strike and Binance-anchored sniper estimate."""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace

import json

from buy.binance_trades import BinanceTrades, PriceGrid, parse_agg_trade
from buy.feed_process import (
    FeedWorker,
    Layout,
    SharedBlock,
    SharedPriceGrid,
    write_trigger,
)
from buy.fivemin import (
    DEFAULTS,
    FiveMinIO,
    Runner,
    Strategy,
    anchored_binance_est,
    binance_anchor_legs,
    binance_spot_at_open,
    binance_spot_now,
    gamma_binance_decision,
    gamma_price_to_beat_params,
    parse_gamma_price_to_beat,
    signed_side_gap,
)

import test_fivemin as helpers


# Replayed from live mintbot logs plus Gamma priceToBeat and Binance 1s.
# Gaps match the free-route replay (Binance TWAP-anchor, C = $20 min gap).
REPLAY_ROWS = (
    {
        "name": "fill_take_down",
        "slug": "btc-updown-5m-1793318400",
        "side": "down",
        "price_to_beat": 77777.61916911374,
        "binance_open": 77984.23,
        "binance_now": 77924.45,
        "gap": 59.78,
        "guard_on": False,
        "reason": "take",
    },
    {
        "name": "fill_min_gap",
        "slug": "btc-updown-5m-1793319000",
        "side": "down",
        "price_to_beat": 77883.63978133956,
        "binance_open": 77896.0,
        "binance_now": 77895.75,
        "gap": 0.25,
        "guard_on": False,
        "reason": "min_gap",
    },
    {
        "name": "cl_wrong_side_pass",
        "slug": "btc-updown-5m-1795574400",
        "side": "down",
        "price_to_beat": 59172.489351555625,
        "binance_open": 59299.42,
        "binance_now": 59230.39,
        "gap": 69.03,
        "guard_on": True,
        "reason": "take",
    },
    {
        "name": "cl_wrong_side_skip",
        "slug": "btc-updown-5m-1795572300",
        "side": "down",
        "price_to_beat": 59072.385458034456,
        "binance_open": 59121.17,
        "binance_now": 59139.46,
        "gap": -18.29,
        "guard_on": True,
        "reason": "min_gap",
    },
)


class FakeGrid:
    def __init__(self, *, spot, open_px, exchange_ms):
        self.spot = spot
        self.open_px = open_px
        self.exchange_ms = exchange_ms
        self.info = {
            "spot": spot, "min": spot - 30.0, "max": spot, "up_jump": 0.0,
            "down_jump": 30.0, "ts_ms": exchange_ms, "source": "coinbase",
        }

    def best_jump_in_window(self, window_ms=500.0, now_ms=None, *, sources=None, recv_now_ms=None):
        return self.info

    def latest_exchange_ms(self):
        return self.exchange_ms

    def latest_source_tick(self, source="primary"):
        if source in ("binance_spot", "primary"):
            return (self.exchange_ms, self.exchange_ms, self.spot)
        return None

    def source_price_at(self, source, target_ms, *, window_ms=60000.0):
        if source in ("binance_spot", "primary"):
            return self.open_px
        return None

    def price_at(self, _g):
        return self.spot


class GammaParseTests(unittest.TestCase):
    def test_reads_price_to_beat_from_event_metadata(self):
        body = {"eventMetadata": {"priceToBeat": 77777.61916911374, "finalPrice": None}}
        self.assertAlmostEqual(parse_gamma_price_to_beat(body), 77777.61916911374)
        self.assertAlmostEqual(
            parse_gamma_price_to_beat([body]), 77777.61916911374)

    def test_null_and_cached_empty_bodies_are_missing(self):
        self.assertIsNone(parse_gamma_price_to_beat({"eventMetadata": None}))
        self.assertIsNone(parse_gamma_price_to_beat({"eventMetadata": {"priceToBeat": None}}))
        self.assertIsNone(parse_gamma_price_to_beat([]))
        self.assertIsNone(parse_gamma_price_to_beat("{}"))
        self.assertIsNone(parse_gamma_price_to_beat('{"eventMetadata":null}'))

    def test_cache_bust_param_changes_with_time(self):
        first = gamma_price_to_beat_params("btc-updown-5m-1793318400", now=1000.0)
        second = gamma_price_to_beat_params("btc-updown-5m-1793318400", now=1001.5)
        self.assertEqual(first["slug"], "btc-updown-5m-1793318400")
        self.assertNotEqual(first["_"], second["_"])


class AnchorMathTests(unittest.TestCase):
    def test_estimate_is_binance_plus_open_offset_to_price_to_beat(self):
        est = anchored_binance_est(77924.45, 77777.61916911374, 77984.23)
        self.assertAlmostEqual(est, 77717.83916911374)
        gap = signed_side_gap("down", est, 77777.61916911374)
        self.assertAlmostEqual(gap, 59.78, places=2)

    def test_missing_anchor_or_print_cannot_estimate(self):
        self.assertIsNone(anchored_binance_est(None, 100.0, 99.0))
        self.assertIsNone(anchored_binance_est(100.0, 100.0, None))
        self.assertIsNone(anchored_binance_est(100.0, None, 99.0))

    def test_default_source_is_gamma_binance(self):
        self.assertEqual(DEFAULTS["sniper_ref_source"], "gamma_binance")


class ReplayDecisionTests(unittest.TestCase):
    def test_replayed_rows_match_free_route_take_or_skip(self):
        for row in REPLAY_ROWS:
            est = anchored_binance_est(row["binance_now"], row["price_to_beat"], row["binance_open"])
            reason, gap = gamma_binance_decision(
                row["side"], est, row["price_to_beat"],
                min_gap=20.0, guard_on=row["guard_on"], min_cl_gap=0.0)
            self.assertAlmostEqual(gap, row["gap"], places=2, msg=row["name"])
            self.assertEqual(reason, row["reason"], msg=row["name"])

    def test_sniper_scan_uses_replayed_gap_and_logs_anchor_fields(self):
        row = REPLAY_ROWS[0]
        logs = []
        io = FiveMinIO(
            buy=lambda *a, **k: {"shares": 7.5, "cost": 7.275, "price": 0.97, "status": "matched"},
            sell=lambda *a: {}, reserves=lambda cfg: 0, redeem=lambda *a: None,
            save=lambda state: None, log=lambda event, **kw: logs.append((event, kw)),
            alert=lambda *a, **kw: None, clock=lambda: start + 120,
        )
        strategy = Strategy(io, startup_ts=0)
        start = int(row["slug"].rsplit("-", 1)[1])
        strategy.add_market(helpers.market(start=start), now=start - 1)
        market = strategy.state["markets"]["cid"]
        market["slug"] = row["slug"]
        market["strike"] = row["price_to_beat"]
        market["strike_source"] = "gamma_price_to_beat"
        market["binance_open"] = row["binance_open"]
        strategy.sample_cash(start + 120, 1000)
        now = start + 120
        grid = FakeGrid(spot=row["binance_now"], open_px=row["binance_open"], exchange_ms=now * 1000.0)
        # Down jump of $30 clears the $25 trigger; the up side stays quiet.
        grid.info["down_jump"] = 30.0
        grid.info["up_jump"] = 0.0
        grid.info["spot"] = row["binance_now"]
        quotes = {
            "up": {"bid": 0.10, "bids": [], "asks": [[0.90, 25.0]], "age_ms": 12.0, "src": "ws"},
            "down": {"bid": 0.90, "bids": [], "asks": [[0.94, 25.0]], "age_ms": 12.0, "src": "ws"},
        }
        config = helpers.cfg(
            sniper_5m_enabled=True, sniper_use_offset=True, sniper_ref_source="gamma_binance",
            sniper_cl_guard=False, sniper_min_gap_usd=20.0, sniper_trigger_sources=["coinbase"],
        )
        prepared = strategy._sniper_check(config, now, market, quotes, grid, 100.0, defer_buy=True)
        self.assertIsNotNone(prepared)
        self.assertAlmostEqual(prepared["gap_usd"], row["gap"], places=2)
        meta = prepared["gap_meta"]
        self.assertEqual(meta["gap_estimator"], "gamma_binance")
        self.assertEqual(meta["strike_source"], "gamma_price_to_beat")
        self.assertAlmostEqual(meta["strike"], row["price_to_beat"])
        self.assertAlmostEqual(meta["binance_open"], row["binance_open"])
        self.assertAlmostEqual(meta["binance_spot"], row["binance_now"])
        self.assertAlmostEqual(meta["est"], anchored_binance_est(
            row["binance_now"], row["price_to_beat"], row["binance_open"]), places=4)
        est_lines = [kw for event, kw in logs if event == "sniper_gate_reject" and kw.get("gate") == "est"]
        self.assertEqual(len(est_lines), 1)
        self.assertAlmostEqual(est_lines[0]["detail"]["est"], meta["est"], places=4)

        blocked = REPLAY_ROWS[1]
        market.pop("sniper_5m", None)
        market["strike"] = blocked["price_to_beat"]
        market["binance_open"] = blocked["binance_open"]
        market.pop("binance_open_by_source", None)
        grid.spot = blocked["binance_now"]
        grid.open_px = blocked["binance_open"]
        grid.info["spot"] = blocked["binance_now"]
        prepared = strategy._sniper_check(config, now, market, quotes, grid, 100.0, defer_buy=True)
        self.assertIsNone(prepared)
        reject = [kw for event, kw in logs if event == "sniper_gate_reject" and kw.get("gate") == "min_gap"][-1]
        self.assertAlmostEqual(reject["gap_usd"], blocked["gap"], places=2)
        self.assertEqual(reject["gap_estimator"], "gamma_binance")

    def test_scan_does_not_lookup_open_once_cached(self):
        row = REPLAY_ROWS[0]
        io = FiveMinIO(
            buy=lambda *a, **k: {"shares": 7.5, "cost": 7.275, "price": 0.97, "status": "matched"},
            sell=lambda *a: {}, reserves=lambda cfg: 0, redeem=lambda *a: None,
            save=lambda state: None, log=lambda event, **kw: None,
            alert=lambda *a, **kw: None, clock=lambda: start + 120,
        )
        strategy = Strategy(io, startup_ts=0)
        start = int(row["slug"].rsplit("-", 1)[1])
        strategy.add_market(helpers.market(start=start), now=start - 1)
        market = strategy.state["markets"]["cid"]
        market["slug"] = row["slug"]
        market["strike"] = row["price_to_beat"]
        market["strike_source"] = "gamma_price_to_beat"
        strategy.sample_cash(start + 120, 1000)
        now = start + 120
        grid = FakeGrid(spot=row["binance_now"], open_px=row["binance_open"], exchange_ms=now * 1000.0)
        grid.info["down_jump"] = 30.0
        grid.info["spot"] = row["binance_now"]
        calls = []
        original = grid.source_price_at

        def counted(source, target_ms, *, window_ms=60000.0):
            calls.append(source)
            return original(source, target_ms, window_ms=window_ms)

        grid.source_price_at = counted
        quotes = {
            "up": {"bid": 0.10, "bids": [], "asks": [[0.90, 25.0]], "age_ms": 12.0, "src": "ws"},
            "down": {"bid": 0.90, "bids": [], "asks": [[0.94, 25.0]], "age_ms": 12.0, "src": "ws"},
        }
        config = helpers.cfg(
            sniper_5m_enabled=True, sniper_use_offset=True, sniper_ref_source="gamma_binance",
            sniper_cl_guard=False, sniper_min_gap_usd=20.0, sniper_trigger_sources=["coinbase"],
        )
        strategy.tick(config, now, grid, {})
        self.assertEqual(market["binance_open_by_source"]["binance_spot"], row["binance_open"])
        calls.clear()
        market.pop("sniper_5m", None)
        prepared = strategy._sniper_check(config, now, market, quotes, grid, 100.0, defer_buy=True)
        self.assertIsNotNone(prepared)
        self.assertEqual(calls, [])
        self.assertAlmostEqual(prepared["gap_meta"]["binance_open"], row["binance_open"])
        self.assertEqual(market["binance_open_by_source"]["primary"], row["binance_open"])


class StrikePollTests(unittest.TestCase):
    def test_missing_gamma_strike_blocks_until_price_to_beat_arrives(self):
        logs = []
        io = FiveMinIO(
            buy=lambda *a, **k: {}, sell=lambda *a: {}, reserves=lambda cfg: 0,
            redeem=lambda *a: None, save=lambda state: None,
            log=lambda event, **kw: logs.append((event, kw)),
            alert=lambda *a, **kw: None, clock=lambda: 1200.0,
        )
        strategy = Strategy(io, startup_ts=0)
        strategy.add_market(helpers.market(start=1200), now=1200)
        row = strategy.state["markets"]["cid"]
        row["strike"] = None
        books = SimpleNamespace(set_tokens=lambda tokens: None, set_stale_s=lambda _: None,
                                set_min_size=lambda _: None, usable=lambda token: None)
        rtds = SimpleNamespace(start=lambda: None, stop=lambda: None, drain=lambda: [],
                               reconnect=lambda reason: None)
        runner = Runner(
            strategy, lambda: helpers.cfg(sniper_ref_source="gamma_binance", sniper_5m_enabled=True),
            SimpleNamespace(discover=lambda slugs: []),
            SimpleNamespace(pUSD_balance=lambda *a: 100), "funder",
            FakeGrid(spot=100.0, open_px=100.0, exchange_ms=1_200_000.0),
            SimpleNamespace(start=lambda: None, stop=lambda: None),
            rtds, books, clock=lambda: 1200.0,
        )
        runner.gamma_strike_fetch = lambda slug: None
        runner._poll_gamma_strikes(helpers.cfg(sniper_ref_source="gamma_binance"), 1200.0)
        strategy.tick(helpers.cfg(sniper_ref_source="gamma_binance"), 1206.0,
                      FakeGrid(spot=100.0, open_px=100.0, exchange_ms=1_206_000.0), {})
        self.assertIsNone(row.get("strike"))
        self.assertTrue(any(event == "fivemin_no_strike" for event, _ in logs))

        runner.gamma_strike_fetch = lambda slug: {
            "eventMetadata": {"priceToBeat": 101.25},
        }
        runner._gamma_strike_poll.clear()
        runner._poll_gamma_strikes(helpers.cfg(sniper_ref_source="gamma_binance"), 1207.0)
        strategy.tick(helpers.cfg(sniper_ref_source="gamma_binance"), 1207.0,
                      FakeGrid(spot=100.0, open_px=100.0, exchange_ms=1_207_000.0), {})
        self.assertEqual(row["strike"], 101.25)
        self.assertEqual(row["strike_source"], "gamma_price_to_beat")
        self.assertEqual(row["binance_open"], 100.0)


class SharedRingSpotTests(unittest.TestCase):
    """Live scans read ``SharedPriceGrid``, and a trigger must not hide the tick."""

    def setUp(self):
        self.layout = Layout()
        self.block = SharedBlock(self.layout.total_bytes, create=True)
        self.worker = FeedWorker({}, self.block, self.layout, None)
        self.worker.grid = PriceGrid()
        self.worker.install_mirror()
        self.grid = SharedPriceGrid(self.block, self.layout)

    def tearDown(self):
        self.block.close()
        self.block.unlink()

    def _add(self, source, exchange_ms, price, recv_wall_ms):
        self.worker.grid.add(exchange_ms, price, source=source, recv_ms=recv_wall_ms,
                             recv_wall_ms=recv_wall_ms)

    def test_trigger_publish_keeps_fresh_binance_spot_readable(self):
        now = time.time()
        start = int(now) // 300 * 300
        wall = now * 1000.0
        self._add("binance_spot", start * 1000.0, 48367.355, start * 1000.0)
        self._add("primary", start * 1000.0, 48370.0, start * 1000.0)
        self._add("binance_spot", wall, 48340.25, wall)
        self._add("primary", wall, 48341.0, wall)
        self.assertAlmostEqual(binance_spot_now(self.grid, now, 3.0), 48340.25)
        self.assertAlmostEqual(binance_spot_at_open(self.grid, start), 48367.355)

        # The feed child publishes the jump that wakes the sniper scan.
        write_trigger(self.block, self.layout, exchange_ms=wall, recv_wall_ms=wall,
                      spot=48341.0, raw_spot=48341.0, low=48310.0, high=48341.0,
                      up_jump=0.0, down_jump=30.0, source="coinbase")
        tick = self.grid.latest_source_tick("binance_spot")
        self.assertIsNotNone(tick)
        self.assertAlmostEqual(tick[2], 48340.25)
        self.assertAlmostEqual(binance_spot_now(self.grid, time.time(), 3.0), 48340.25)
        self.assertAlmostEqual(binance_spot_at_open(self.grid, start), 48367.355)

    def test_open_and_now_use_one_source(self):
        now = time.time()
        start = int(now) // 300 * 300
        wall = now * 1000.0
        # Spot has the live print but no open sample. Primary has both.
        # The two legs must not mix those sources.
        self._add("primary", start * 1000.0, 100.0, start * 1000.0)
        self._add("primary", wall, 101.0, wall)
        self._add("binance_spot", wall, 200.0, wall)
        # Spot has a live print and no open sample. Both legs come from primary.
        opened, spot = binance_anchor_legs(self.grid, now, start, 3.0)
        self.assertAlmostEqual(opened, 100.0)
        self.assertAlmostEqual(spot, 101.0)

    def test_child_write_path_keeps_both_legs_on_a_quiet_book(self):
        """Mirror the feed child: rust rings on, bookTicker has no event time."""
        self.worker.grid = PriceGrid(use_rust=True)
        self.worker.install_mirror()
        now = time.time()
        start = int(now) // 300 * 300
        # Real spot bookTicker shape: u/s/b/B/a/A, no T or E.
        spot_msg = json.dumps({
            "u": 1, "s": "BTCUSDT", "b": "48306.52", "B": "1", "a": "48306.54", "A": "1",
        })
        trade_msg = json.dumps({
            "e": "aggTrade", "E": int(now * 1000), "T": int((start - 1) * 1000),
            "s": "BTCUSDT", "p": "48310.00", "q": "0.01",
        })
        spot_ex, spot_px = parse_agg_trade(spot_msg)
        trade_ex, trade_px = parse_agg_trade(trade_msg)
        self.assertNotIn("T", json.loads(spot_msg))
        self.assertAlmostEqual(spot_ex, time.time() * 1000.0, delta=50.0)
        self.assertEqual(trade_ex, float(json.loads(trade_msg)["T"]))

        def child_add(source, exchange_ms, price, recv_wall_ms):
            # Same stamps BinanceTrades passes: monotonic receive, wall receive.
            self.worker.grid.add(
                exchange_ms, price, source=source,
                recv_ms=time.monotonic() * 1000.0, recv_wall_ms=recv_wall_ms)

        open_wall = (start - 6.2) * 1000.0
        live_wall = (now - 4.2) * 1000.0
        child_add("binance_spot", open_wall, 48306.525, open_wall)
        child_add("primary", trade_ex, trade_px, open_wall)
        child_add("binance_spot", live_wall, spot_px, live_wall)
        child_add("primary", trade_ex + 1000.0, trade_px, live_wall)

        spot_tick = self.grid.latest_source_tick("binance_spot")
        self.assertAlmostEqual(spot_tick[0], live_wall)
        self.assertAlmostEqual(spot_tick[1], live_wall)
        primary_tick = self.grid.latest_source_tick("primary")
        self.assertAlmostEqual(primary_tick[0], trade_ex + 1000.0)
        self.assertAlmostEqual(primary_tick[1], live_wall)
        if self.worker.grid.rust_enabled:
            rust_recv = self.worker.grid._ring_recv_by_source["binance_spot"].last()
            self.assertLess(rust_recv[0], 1_000_000_000_000.0)

        # A repeated bookTicker does not change the price, but the feed is alive.
        self.worker.grid.refresh_recv_wall("binance_spot", now * 1000.0)
        self.worker.grid.refresh_recv_wall("primary", now * 1000.0)
        opened, spot = binance_anchor_legs(self.grid, now, start, 3.0)
        self.assertAlmostEqual(opened, 48306.525)
        self.assertAlmostEqual(spot, spot_px)

    def test_unchanged_book_ticker_refreshes_the_child_receive_stamp(self):
        messages = [
            json.dumps({"u": 1, "s": "BTCUSDT", "b": "48306.52", "B": "1",
                        "a": "48306.54", "A": "1"}),
            json.dumps({"u": 2, "s": "BTCUSDT", "b": "48306.52", "B": "2",
                        "a": "48306.54", "A": "1"}),
        ]

        class FakeWS:
            def __init__(self, rows):
                self.rows = list(rows)

            def recv(self):
                if self.rows:
                    return self.rows.pop(0)
                feed.stop()
                return ""

            def close(self):
                pass

        feed = BinanceTrades(
            self.worker.grid,
            url="wss://data-stream.binance.vision/ws/btcusdt@aggTrade",
            connect=lambda _url: FakeWS(messages),
            extra_urls=["wss://data-stream.binance.vision/ws/btcusdt@bookTicker"],
        )
        # Drive the extra bookTicker URL through the same receive loop.
        feed.extra_urls = ["wss://data-stream.binance.vision/ws/btcusdt@bookTicker"]
        feed._connect = lambda _url: FakeWS(messages)
        feed._run("wss://data-stream.binance.vision/ws/btcusdt@bookTicker")
        tick = self.grid.latest_source_tick("binance_spot")
        self.assertIsNotNone(tick)
        self.assertAlmostEqual(tick[2], 48306.53)
        self.assertLess(time.time() * 1000.0 - tick[1], 1000.0)
        self.assertEqual(self.grid.ring.count("binance_spot"), 1)


if __name__ == "__main__":
    unittest.main()
