"""Reclaim after a both-sides dump: guards, one buy, stop, hot poll, latency."""

from __future__ import annotations

import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from buy.book import (
    ask_fill_depth,
    ask_size_within,
    best_ask_with_min_size,
    book_age_s,
    book_top_levels,
)
from decimal import Decimal

from buy.mint_sell import (
    cycle_sleep_s,
    reclaim_arm_block,
    reclaim_buy_limit,
    reclaim_buy_usdc,
    reclaim_candidate_order,
    reclaim_entry_decision,
    reclaim_entry_qualify,
    reclaim_stop_decision,
    reclaim_too_close,
    reclaim_share_size,
    reclaim_fak_status,
    reclaim_market_buy_amounts,
    sell_intent_hot,
    sell_plan_banner,
)
from test_mint_cpu import _dump_cfg, _held_after_scrap, _sell_runtime
from test_mint_only_ops import _assign, _fn


ROOT = Path(__file__).resolve().parents[1]
MINT = ROOT / "mintbot.py"
ART = Path("/opt/cursor/artifacts")


def _lvl(px: float, size: float) -> list:
    return [{"price": f"{px:.4f}", "size": f"{size:.4f}"}]


def _row(bid, ask, size=500.0, age=None):
    bids = _lvl(bid, size) if bid is not None else []
    asks = _lvl(ask, size) if ask is not None else []
    bid_sz = size if bid is not None else 0.0
    ask_sz = size if ask is not None else 0.0
    return (bid, bid_sz, bids, ask, ask_sz, asks, age)


def _reclaim_cfg(**extra) -> dict:
    cfg = _dump_cfg(
        reclaim_enabled=True,
        reclaim_usd=100.0,
        reclaim_entry=0.91,
        reclaim_entry_persist_s=0.5,
        reclaim_stop=0.75,
        reclaim_stop_enabled=True,
        reclaim_stop_persist_s=0.5,
        reclaim_max_ttm_s=0.0,
        sell_dump_also_kept=True,
        poll_s=5.0,
        sell_armed_poll_s=0.2,
        sell_cooldown_s=3.0,
        sell_floor=0.02,
        sell_clob_min_price=0.01,
    )
    cfg.update(extra)
    return cfg


def _dumped(end: float, **extra) -> dict:
    row = _held_after_scrap(
        end,
        sold_dump=True,
        sold_winner=True,
        sell_dump_leg="up",
        sell_dump_kept_done=True,
        sell_dump_kept_leg="dn",
        sell_scrap_keep=0.0,
        shares=200.0,
    )
    row.update(extra)
    return row


def _qualifying(**kwargs):
    up = kwargs.get("up", (0.93, 0.94, 500.0, None))
    dn = kwargs.get("dn", (0.06, 0.07, 500.0, None))
    return {"up": _row(*up), "dn": _row(*dn)}


class _Loop:
    def __init__(self, *, real_buy: bool = False, buy_result=None, sell_result=None):
        self.events: list = []
        self.buys: list = []
        self.sells: list = []
        self.fetches: list = []
        self.inventories: list = []
        self.sleeps: list = []
        self.client_calls: list = []
        self.clock = {"now": 1_700_000_000.0}
        self.book = _qualifying()
        self.buy_result = buy_result
        self.sell_result = sell_result
        saves: list = []
        ns = _sell_runtime(saves)
        ns["time"] = SimpleNamespace(
            time=lambda: self.clock["now"],
            sleep=lambda delay, *_a, **_k: self.sleeps.append(delay),
        )
        ns["log_event"] = lambda event, **kwargs: self.events.append(
            {"event": event, **kwargs}
        )

        def fetch_books(_up, _dn, _min):
            return self.book["up"], self.book["dn"]

        def fetch_book(*args, **_kwargs):
            self.fetches.append(args)
            return self.book["up"]

        def fak_buy(token, shares, price, dry_run, capture=None):
            self.buys.append(
                {
                    "token_id": token,
                    "size": float(shares),
                    "price": float(price),
                    "dry_run": dry_run,
                }
            )
            if dry_run:
                return 0.0, "dry"
            if self.buy_result is not None:
                bought, status = self.buy_result(shares, price)
            else:
                bought, status = float(shares), "matched"
            if capture is not None and float(bought or 0) > 0:
                capture.append(
                    {
                        "status": status,
                        "takingAmount": float(bought),
                        "makingAmount": float(bought) * float(price),
                    }
                )
            return bought, status

        def fak_sell(token, size, price, dry_run, capture=None, decision_at=None):
            self.sells.append(
                {
                    "token_id": token,
                    "size": float(size),
                    "price": float(price),
                    "dry_run": dry_run,
                }
            )
            if dry_run:
                return 0.0, "dry"
            if self.sell_result is not None:
                return self.sell_result(size, price)
            return float(size), "matched"

        def sell_inventory(*args, **_kwargs):
            self.inventories.append(args)
            shares = float(args[4]) if len(args) > 4 else 0.0
            return shares, "unknown"

        def get_client():
            self.client_calls.append(1)
            raise AssertionError("clob client")

        ns["_fetch_books"] = fetch_books
        ns["_fetch_book"] = fetch_book
        if not real_buy:
            ns["_fak_buy"] = fak_buy
        ns["_fak_sell"] = fak_sell
        ns["_sell_inventory"] = sell_inventory
        ns["_get_clob_client"] = get_client
        self.ns = ns

    def tick(self, cfg, intent, cid="cid-reclaim"):
        state = {"intents": {cid: intent}}
        self.ns["remember_persisted_state"](state)
        self.ns["_manage_sells_locked"](cfg, state, object())
        return state

    def events_named(self, name: str) -> list:
        return [row for row in self.events if row["event"] == name]


def _arm_entry(intent: dict, now: float, leg: str = "up") -> None:
    intent["reclaim_armed"] = True
    intent["reclaim_entry_armed_at"] = now - 0.5
    intent["reclaim_entry_leg"] = leg


class BookHelpersTests(unittest.TestCase):
    def test_sized_ask_age_and_buy_depth(self):
        asks = [
            {"price": "0.90", "size": "0.1"},
            {"price": "0.94", "size": "80"},
            {"price": "0.97", "size": "40"},
        ]
        px, size = best_ask_with_min_size(asks, min_size=1.0)
        self.assertEqual(px, 0.94)
        self.assertEqual(size, 80.0)
        self.assertEqual(book_age_s(None, 100.0), None)
        self.assertEqual(book_age_s("", 100.0), None)
        self.assertAlmostEqual(book_age_s(1_700_000_000_000, 1_700_000_006.0), 6.0)
        self.assertEqual(book_age_s(1_700_000_010.0, 1_700_000_000.0), 0.0)
        depth = ask_fill_depth(asks, 0.94)["depth_at_limit"]
        self.assertAlmostEqual(depth, 80.1)

    def test_top_levels_and_near_ask_size(self):
        bids = [
            {"price": "0.10", "size": "1"},
            {"price": "0.62", "size": "10.004"},
            {"price": "0.61", "size": "20"},
            {"price": "0.60", "size": "30"},
            {"price": "0.59", "size": "40"},
            {"price": "0.58", "size": "50"},
            {"price": "0.90", "size": "0"},
            {"price": "1", "size": "9"},
            "nope",
        ]
        asks = [
            {"price": "0.70", "size": "5"},
            {"price": "0.63", "size": "11"},
            {"price": "0.64", "size": "12"},
            {"price": "0.65", "size": "13"},
            {"price": "0.66", "size": "14"},
            {"price": "0.80", "size": "99"},
            {"price": "0", "size": "4"},
        ]
        self.assertEqual(
            book_top_levels(bids, "bid"),
            [[0.62, 10.0], [0.61, 20.0], [0.60, 30.0], [0.59, 40.0], [0.58, 50.0]],
        )
        self.assertEqual(
            book_top_levels(asks, "ask"),
            [[0.63, 11.0], [0.64, 12.0], [0.65, 13.0], [0.66, 14.0], [0.70, 5.0]],
        )
        self.assertEqual(book_top_levels(asks, "ask", n=2), [[0.63, 11.0], [0.64, 12.0]])
        self.assertEqual(book_top_levels(None, "bid"), [])
        self.assertEqual(book_top_levels(asks, "mid"), [])
        self.assertEqual(ask_size_within(asks), 50.0)
        self.assertEqual(ask_size_within(asks, cents=0.01), 23.0)
        self.assertIsNone(ask_size_within([]))
        self.assertIsNone(ask_size_within([{"price": "nope", "size": "1"}]))


class GuardDecisionTests(unittest.TestCase):
    def _decision(self, **kwargs):
        base = dict(
            now_s=100.0,
            end_ts=400.0,
            ttm_s=300.0,
            max_ttm_s=0.0,
            entry=0.91,
            usd=100.0,
            persist_s=0.5,
            armed_ts=99.5,
            armed_leg="up",
            locked_leg=None,
            up_bid=0.93,
            up_ask=0.94,
            dn_bid=0.06,
            dn_ask=0.07,
            up_age=None,
            dn_age=None,
        )
        base.update(kwargs)
        return reclaim_entry_decision(**base)

    def test_other_ask_at_nine_cents_confirms_with_a_90_bid(self):
        out = self._decision(up_bid=0.90, up_ask=0.94, dn_bid=0.08, dn_ask=0.09)
        self.assertEqual(out["action"], "buy")
        self.assertEqual(out["leg"], "up")
        self.assertAlmostEqual(out["limit"], 0.96)

    def test_other_ask_at_ten_cents_does_not_confirm(self):
        out = self._decision(up_bid=0.93, up_ask=0.94, dn_bid=0.08, dn_ask=0.10)
        self.assertEqual(out["action"], "skip")
        self.assertEqual(out["reason"], "sister_unconfirmed")
        self.assertIsNone(out["armed_ts"])

    def test_single_tick_does_not_fire(self):
        out = self._decision(armed_ts=None, armed_leg=None)
        self.assertEqual(out["action"], "wait")
        self.assertEqual(out["reason"], "armed")
        self.assertEqual(out["armed_ts"], 100.0)
        waiting = self._decision(armed_ts=100.0, now_s=100.4)
        self.assertEqual(waiting["action"], "wait")
        self.assertEqual(waiting["reason"], "waiting")

    def test_fires_on_the_first_tick_after_persist(self):
        early = self._decision(armed_ts=99.5, now_s=99.99)
        self.assertEqual(early["action"], "wait")
        out = self._decision(armed_ts=99.5, now_s=100.0)
        self.assertEqual(out["action"], "buy")
        self.assertEqual(out["leg"], "up")
        self.assertAlmostEqual(out["shares"], 104.0)
        self.assertAlmostEqual(out["limit"], 0.96)
        self.assertEqual(reclaim_buy_usdc(out["shares"], out["limit"]), 99.84)

    def test_stale_empty_crossed_locked_and_wide(self):
        stale = self._decision(up_age=5.01)
        self.assertEqual((stale["action"], stale["reason"]), ("skip", "stale_book"))
        fresh = self._decision(up_age=5.0)
        self.assertEqual(fresh["action"], "buy")
        missing = self._decision(up_age=None)
        self.assertEqual(missing["action"], "buy")
        empty = self._decision(up_ask=None)
        self.assertEqual(empty["reason"], "empty_book")
        crossed = self._decision(up_bid=0.95, up_ask=0.93)
        self.assertEqual(crossed["reason"], "crossed")
        locked = self._decision(up_bid=0.94, up_ask=0.94)
        self.assertEqual(locked["reason"], "locked")
        wide = self._decision(up_bid=0.82, up_ask=0.94)
        self.assertEqual(wide["reason"], "wide_spread")

    def test_quiet_book_is_no_entry_and_both_rich_skips(self):
        quiet = self._decision(
            armed_ts=None, armed_leg=None,
            up_bid=0.50, up_ask=0.51, dn_bid=0.49, dn_ask=0.50,
        )
        self.assertEqual(quiet["reason"], "no_entry")
        both = self._decision(dn_bid=0.93, dn_ask=0.94)
        self.assertEqual(both["reason"], "both_rich")
        self.assertNotEqual(both["action"], "buy")

    def test_favourite_side_and_candidate_tie_break(self):
        dn = self._decision(
            armed_ts=95.0, armed_leg="dn",
            up_bid=0.06, up_ask=0.07, dn_bid=0.93, dn_ask=0.94,
        )
        self.assertEqual(dn["action"], "buy")
        self.assertEqual(dn["leg"], "dn")
        self.assertEqual(
            reclaim_candidate_order(0.94, 0.94, 0.91),
            ["up", "dn"],
        )
        self.assertEqual(reclaim_candidate_order(0.95, 0.97, 0.91), ["dn", "up"])

    def test_dumped_leg_is_named_when_the_guard_fails(self):
        out = self._decision(dn_ask=0.10, dn_bid=0.08, dumped_legs=("up", "dn"))
        self.assertEqual(out["reason"], "sister_unconfirmed")
        self.assertTrue(out["dumped_leg"])
        ok = self._decision(dumped_legs=("up",))
        self.assertEqual(ok["action"], "buy")
        self.assertTrue(ok["dumped_leg"])

    def test_limit_is_ask_plus_slippage_until_the_cap(self):
        under = self._decision(up_bid=0.90, up_ask=0.92, dn_bid=0.06, dn_ask=0.07)
        self.assertEqual(under["action"], "buy")
        self.assertAlmostEqual(under["limit"], 0.92 + 0.03)
        self.assertLess(under["limit"], 0.96)
        self.assertAlmostEqual(under["shares"], reclaim_share_size(100.0, under["limit"]))
        self.assertEqual(reclaim_buy_usdc(under["shares"], under["limit"]), 99.75)
        capped = self._decision(up_bid=0.93, up_ask=0.932, dn_bid=0.06, dn_ask=0.07)
        self.assertEqual(capped["action"], "buy")
        self.assertEqual(capped["limit"], 0.96)
        self.assertAlmostEqual(capped["shares"], 104.0)
        self.assertEqual(reclaim_buy_usdc(capped["shares"], capped["limit"]), 99.84)
        rich = self._decision(up_bid=0.96, up_ask=0.97, dn_bid=0.02, dn_ask=0.03)
        self.assertEqual(rich["action"], "skip")
        self.assertEqual(rich["reason"], "above_cap")
        self.assertIsNone(rich["armed_ts"])
        self.assertAlmostEqual(reclaim_buy_limit(0.92, 0.03, 0.96), 0.92 + 0.03)
        self.assertEqual(reclaim_buy_limit(0.94, 0.03, 0.96), 0.96)

    def test_failed_retry_clears_the_arm(self):
        out = self._decision(
            locked_leg="up",
            filled=50.0,
            target=104.0,
            armed_ts=95.0,
            armed_leg="up",
            up_bid=0.96,
            up_ask=0.97,
            dn_bid=0.02,
            dn_ask=0.03,
        )
        self.assertEqual(out["action"], "skip")
        self.assertEqual(out["reason"], "above_cap")
        self.assertIsNone(out["armed_ts"])
        self.assertIsNone(out["armed_leg"])
        sister = self._decision(
            locked_leg="up",
            filled=0.0,
            target=104.0,
            armed_ts=95.0,
            armed_leg="up",
            up_bid=0.90,
            up_ask=0.901,
            dn_bid=0.09,
            dn_ask=0.10,
        )
        self.assertEqual(sister["reason"], "sister_unconfirmed")
        self.assertIsNone(sister["armed_ts"])
        rearmed = self._decision(
            locked_leg="up",
            filled=0.0,
            target=104.0,
            armed_ts=None,
            armed_leg=None,
            now_s=100.66,
            up_bid=0.90,
            up_ask=0.929,
            dn_bid=0.06,
            dn_ask=0.07,
        )
        self.assertEqual(rearmed["action"], "wait")
        self.assertEqual(rearmed["reason"], "armed")
        self.assertNotEqual(rearmed["action"], "buy")
        at_cap = self._decision(
            locked_leg="up",
            filled=50.0,
            target=104.0,
            up_bid=0.95,
            up_ask=0.96,
            dn_bid=0.03,
            dn_ask=0.04,
        )
        self.assertEqual(at_cap["action"], "buy")
        self.assertEqual(at_cap["reason"], "retry")
        self.assertEqual(at_cap["limit"], 0.96)
        self.assertAlmostEqual(at_cap["shares"], 54.0)
        self.assertEqual(reclaim_buy_usdc(at_cap["shares"], at_cap["limit"]), 51.84)

    def test_miss_retries_the_locked_leg_without_a_new_persist(self):
        out = self._decision(
            locked_leg="up",
            filled=0.0,
            target=106.0,
            armed_ts=95.0,
            now_s=100.0,
        )
        self.assertEqual(out["action"], "buy")
        self.assertEqual(out["reason"], "retry")
        self.assertEqual(out["leg"], "up")
        blocked = self._decision(
            locked_leg="up",
            filled=0.0,
            target=106.0,
            up_bid=0.50,
            up_ask=0.51,
            dn_bid=0.93,
            dn_ask=0.94,
        )
        self.assertEqual(blocked["action"], "skip")
        self.assertEqual(blocked["leg"], "up")
        self.assertNotEqual(blocked["leg"], "dn")

    def test_zero_persist_fires_on_the_arming_tick(self):
        out = self._decision(persist_s=0, armed_ts=None, armed_leg=None)
        self.assertEqual(out["action"], "buy")
        self.assertEqual(out["reason"], "immediate")

    def test_ask_above_the_cap_does_not_buy_on_the_first_send(self):
        out = self._decision(
            armed_ts=95.0,
            up_bid=0.97,
            up_ask=0.98,
            dn_bid=0.01,
            dn_ask=0.02,
        )
        self.assertEqual(out["action"], "skip")
        self.assertEqual(out["reason"], "above_cap")
        self.assertIsNone(out["armed_ts"])
        self.assertEqual(out["shares"], 0.0)

    def test_too_close_skips_entry_and_unknown_ttm_stays_open(self):
        close = self._decision(min_ttm_s=30.0, ttm_s=10.0, armed_ts=90.0)
        self.assertEqual(close["action"], "skip")
        self.assertEqual(close["reason"], "too_close")
        self.assertIsNone(close["armed_ts"])
        self.assertFalse(reclaim_too_close(10.0, 0.0))
        self.assertFalse(reclaim_too_close(None, 30.0))
        self.assertTrue(reclaim_too_close(29.9, 30.0))
        open_gate = self._decision(min_ttm_s=0.0, ttm_s=10.0)
        self.assertEqual(open_gate["action"], "buy")
        unknown = self._decision(min_ttm_s=30.0, ttm_s=None)
        self.assertEqual(unknown["action"], "buy")

    def test_inflight_does_not_post_and_time_gate_resets(self):
        inflight = self._decision(inflight=True)
        self.assertEqual(inflight["reason"], "inflight")
        gated = self._decision(ttm_s=400.0, max_ttm_s=100.0, armed_ts=90.0)
        self.assertEqual(gated["reason"], "time_gated")
        self.assertIsNone(gated["armed_ts"])

    def test_qualify_uses_the_other_ask_and_ignores_depth(self):
        ok, reason, shares = reclaim_entry_qualify(
            leg="up", bid=0.90, ask=0.94, other_bid=0.08, other_ask=0.09,
            entry=0.91, usd=100.0,
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        self.assertEqual(shares, 106.0)
        bad, why, _shares = reclaim_entry_qualify(
            leg="up", bid=0.93, ask=0.94, other_bid=0.08, other_ask=0.10,
            entry=0.91, usd=100.0,
        )
        self.assertFalse(bad)
        self.assertEqual(why, "sister_unconfirmed")


class ArmTests(unittest.TestCase):
    def test_arm_block_matrix(self):
        self.assertEqual(
            reclaim_arm_block({"sold_loser": True}, also_kept=True),
            "no_dump",
        )
        self.assertEqual(
            reclaim_arm_block(
                {"sold_dump": True, "sell_scrap_keep": 100.0},
                also_kept=True,
            ),
            "kept_pending",
        )
        self.assertEqual(
            reclaim_arm_block(
                {"sold_dump": True, "sell_scrap_keep": 100.0},
                also_kept=False,
            ),
            "kept_open",
        )
        self.assertIsNone(
            reclaim_arm_block(
                {"sold_dump": True, "sell_scrap_keep": 0.0},
                also_kept=False,
            )
        )
        self.assertIsNone(
            reclaim_arm_block(
                {
                    "sold_dump": True,
                    "sell_scrap_keep": 100.0,
                    "sell_dump_kept_done": True,
                },
                also_kept=True,
            )
        )

    def test_defaults_are_off_with_the_stop_on(self):
        defaults = _assign("DEFAULTS")
        self.assertIs(defaults["reclaim_enabled"], False)
        self.assertIs(defaults["reclaim_stop_enabled"], True)
        self.assertEqual(defaults["reclaim_entry_persist_s"], 0.5)
        self.assertEqual(defaults["reclaim_stop_persist_s"], 0.5)
        self.assertEqual(defaults["reclaim_slippage"], 0.03)
        self.assertEqual(defaults["reclaim_max_price"], 0.96)
        self.assertEqual(defaults["reclaim_min_ttm_s"], 0.0)
        self.assertIn("reclaim off", sell_plan_banner({"sell_enabled": True}))
        text = sell_plan_banner(
            {"sell_enabled": True, "reclaim_enabled": True}
        )
        self.assertIn(
            "reclaim $100 ask>=91c persist 0.5s slip 3c cap 96c stop<=75c/0.5s",
            text,
        )
        live = sell_plan_banner({
            "sell_enabled": True,
            "reclaim_enabled": True,
            "reclaim_entry_persist_s": 1.0,
        })
        self.assertIn(
            "reclaim $100 ask>=91c persist 1s slip 3c cap 96c stop<=75c/0.5s",
            live,
        )
        floored = sell_plan_banner({
            "sell_enabled": True,
            "reclaim_enabled": True,
            "reclaim_min_ttm_s": 45,
        })
        self.assertIn(
            "reclaim $100 ask>=91c persist 0.5s slip 3c cap 96c ttm>=45s stop<=75c/0.5s",
            floored,
        )

    def test_entry_persist_allows_zero_and_rejects_negative(self):
        from buy.mint_gas import validate_mint_gas
        from buy.mint_redeem import validate_redeem
        from buy.mint_sequence import validate_seq

        validate = _fn(
            "validate_strategy",
            {
                "validate_mint_gas": validate_mint_gas,
                "validate_seq": validate_seq,
                "validate_redeem": validate_redeem,
            },
        )
        defaults = _assign("DEFAULTS")
        validate(dict(defaults, reclaim_entry_persist_s=0))
        validate(dict(defaults, reclaim_stop_persist_s=0))
        with self.assertRaises(ValueError) as caught:
            validate(dict(defaults, reclaim_entry_persist_s=-0.01))
        self.assertIn("reclaim_entry_persist_s", str(caught.exception))
        validate(dict(defaults, reclaim_slippage=0))
        with self.assertRaises(ValueError) as slip_caught:
            validate(dict(defaults, reclaim_slippage=-0.01))
        self.assertIn("reclaim_slippage", str(slip_caught.exception))
        with self.assertRaises(ValueError) as cap_caught:
            validate(dict(defaults, reclaim_max_price=0.90))
        self.assertIn("reclaim_max_price", str(cap_caught.exception))
        validate(dict(defaults, reclaim_min_ttm_s=0))
        with self.assertRaises(ValueError) as ttm_caught:
            validate(dict(defaults, reclaim_min_ttm_s=-0.01))
        self.assertIn("reclaim_min_ttm_s", str(ttm_caught.exception))

    def test_done_bag_stays_cold_until_reclaim_hot(self):
        done = {
            "status": "confirmed",
            "end_ts": 100.0,
            "sold_loser": True,
            "sold_dump": True,
            "sold_winner": True,
        }
        self.assertFalse(sell_intent_hot(done, now_s=20.0))
        done["reclaim_hot"] = True
        self.assertTrue(sell_intent_hot(done, now_s=20.0))
        self.assertEqual(
            cycle_sleep_s(
                {"poll_s": 5.0, "sell_armed_poll_s": 0.2},
                {"intents": {"a": done}},
                now_s=20.0,
            ),
            0.2,
        )


class LoopTests(unittest.TestCase):
    def test_reclaim_buy_logs_the_oracle_mark_after_the_order(self):
        loop = _Loop()
        reads = {"n": 0}

        def view(_cid):
            reads["n"] += 1
            now = loop.clock["now"]
            return SimpleNamespace(
                twap="100050",
                open_usd="100000",
                obs_ts=now - 2.0,
                recv_ts=now - 0.8,
                open_source="rtds_twap_at_start",
            )

        loop.ns["_oracle_bag_view"] = view
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying()
        before_fetch = len(loop.fetches)
        loop.tick(_reclaim_cfg(), intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(len(loop.fetches), before_fetch)
        buy = loop.events_named("reclaim_buy")[-1]
        self.assertEqual(buy["oracle_px"], 100050.0)
        self.assertEqual(buy["oracle_start"], 100000.0)
        self.assertEqual(buy["oracle_dist_usd"], 50.0)
        self.assertEqual(buy["oracle_dist_bps"], 5.0)
        self.assertEqual(buy["oracle_source"], "polymarket_rtds_twap_sixty")
        self.assertEqual(buy["oracle_age_s"], 0.8)
        self.assertIsNone(buy["oracle_reason"])
        self.assertGreaterEqual(reads["n"], 1)
    def test_scrap_only_and_incomplete_dump_do_not_buy(self):
        loop = _Loop()
        end = loop.clock["now"] + 200.0
        scrap = _held_after_scrap(end)
        loop.book = _qualifying()
        loop.tick(_reclaim_cfg(), scrap)
        self.assertEqual(loop.buys, [])
        self.assertFalse(scrap.get("reclaim_hot"))
        self.assertFalse(scrap.get("reclaim_armed"))
        self.assertEqual(loop.events_named("reclaim_skip")[0]["reason"], "no_dump")

        pending = _dumped(end, sell_dump_kept_done=False, sell_scrap_keep=100.0)
        loop.tick(_reclaim_cfg(sell_dump_also_kept=True), pending)
        self.assertTrue(pending.get("reclaim_hot"))
        self.assertFalse(pending.get("reclaim_armed"))
        self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], "kept_pending")
        self.assertEqual(loop.buys, [])

        opened = _dumped(
            end, sell_dump_kept_done=False, sell_scrap_keep=100.0,
        )
        loop.tick(_reclaim_cfg(sell_dump_also_kept=False), opened)
        self.assertFalse(opened.get("reclaim_hot"))
        self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], "kept_open")

    def test_complete_dump_stays_on_the_armed_poll(self):
        loop = _Loop()
        end = loop.clock["now"] + 200.0
        intent = _dumped(end)
        loop.book = {
            "up": _row(0.50, 0.51),
            "dn": _row(0.49, 0.50),
        }
        state = loop.tick(_reclaim_cfg(), intent)
        self.assertTrue(intent.get("reclaim_armed"))
        self.assertTrue(intent.get("reclaim_hot"))
        self.assertEqual(loop.buys, [])
        self.assertEqual(loop.events_named("reclaim_skip")[0]["reason"], "no_entry")
        self.assertEqual(
            cycle_sleep_s(_reclaim_cfg(), state, loop.clock["now"]),
            0.2,
        )
        loop.tick(_reclaim_cfg(), intent)
        self.assertEqual(len(loop.events_named("reclaim_skip")), 1)

    def test_disabled_clears_hot_and_does_not_buy(self):
        loop = _Loop()
        end = loop.clock["now"] + 200.0
        intent = _dumped(end, reclaim_hot=True)
        _arm_entry(intent, loop.clock["now"])
        loop.book = _qualifying()
        state = loop.tick(_reclaim_cfg(reclaim_enabled=False), intent)
        self.assertEqual(loop.buys, [])
        self.assertFalse(intent.get("reclaim_hot"))
        self.assertEqual(
            cycle_sleep_s(
                _reclaim_cfg(reclaim_enabled=False), state, loop.clock["now"],
            ),
            5.0,
        )

    def test_ask_smaller_than_the_clip_still_buys(self):
        loop = _Loop()
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.90, 0.94, 10.0, None), dn=(0.08, 0.09, 500.0, None))
        loop.tick(_reclaim_cfg(), intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertAlmostEqual(loop.buys[0]["size"], 104.0)
        self.assertAlmostEqual(loop.buys[0]["price"], 0.96)
        self.assertFalse(any(row["reason"] == "thin_depth" for row in loop.events_named("reclaim_skip")))

    def test_guards_block_the_buy_until_every_check_holds(self):
        loop = _Loop()
        end = loop.clock["now"] + 200.0
        intent = _dumped(end)
        cfg = _reclaim_cfg()
        cases = [
            ("sister", _qualifying(up=(0.93, 0.94, 1.0, None), dn=(0.08, 0.10, 500.0, None)), "sister_unconfirmed"),
            ("stale", _qualifying(up=(0.93, 0.94, 500.0, 6.0)), "stale_book"),
            ("empty", {"up": _row(None, None), "dn": _row(0.06, 0.07)}, "empty_book"),
            ("crossed", _qualifying(up=(0.95, 0.93, 500.0, None)), "crossed"),
        ]
        for _name, book, reason in cases:
            loop.book = book
            loop.clock["now"] += 1.0
            intent.pop("reclaim_entry_armed_at", None)
            intent.pop("reclaim_entry_leg", None)
            intent.pop("reclaim_skip_reason", None)
            loop.tick(cfg, intent)
            self.assertEqual(loop.buys, [], reason)
            self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], reason)
        sister = [
            row for row in loop.events_named("reclaim_skip")
            if row["reason"] == "sister_unconfirmed"
        ]
        self.assertTrue(sister[-1]["dumped_leg"])
        self.assertAlmostEqual(sister[-1]["other_ask"], 0.10)

    def test_one_buy_after_persist_ignores_cooldown_and_does_not_rebuy(self):
        loop = _Loop()
        now = loop.clock["now"]
        end = now + 200.0
        intent = _dumped(end, last_sell_attempt_at=now)
        loop.book = _qualifying()
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertEqual(loop.buys, [])
        self.assertEqual(intent.get("reclaim_entry_armed_at"), now)
        loop.clock["now"] = now + 0.49
        loop.tick(cfg, intent)
        self.assertEqual(loop.buys, [])
        loop.clock["now"] = now + 0.5
        before_fetch = len(loop.fetches)
        before_inv = len(loop.inventories)
        before_sleep = len(loop.sleeps)
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(loop.buys[0]["token_id"], "up-tok")
        self.assertAlmostEqual(loop.buys[0]["price"], 0.96)
        self.assertAlmostEqual(loop.buys[0]["size"], 104.0)
        self.assertTrue(intent.get("reclaim_bought"))
        self.assertFalse(intent.get("reclaim_buy_inflight"))
        self.assertEqual(len(loop.fetches), before_fetch)
        self.assertEqual(len(loop.inventories), before_inv)
        self.assertEqual(len(loop.sleeps), before_sleep)
        self.assertFalse(any(row["event"] == "reclaim_paper" for row in loop.events))
        loop.clock["now"] = now + 0.7
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertTrue(intent.get("reclaim_hot"))

    def test_spike_resets_and_a_miss_stays_on_the_same_leg(self):
        loop = _Loop()
        now = loop.clock["now"]
        end = now + 200.0
        intent = _dumped(end)
        cfg = _reclaim_cfg()
        loop.book = _qualifying()
        loop.tick(cfg, intent)
        armed = intent["reclaim_entry_armed_at"]
        loop.book = {"up": _row(0.50, 0.51), "dn": _row(0.49, 0.50)}
        loop.clock["now"] = now + 1.0
        loop.tick(cfg, intent)
        self.assertIsNone(intent.get("reclaim_entry_armed_at"))
        self.assertNotEqual(intent.get("reclaim_entry_armed_at"), armed)
        loop.book = _qualifying()
        loop.clock["now"] = now + 1.1
        loop.tick(cfg, intent)
        self.assertEqual(loop.buys, [])
        self.assertEqual(intent.get("reclaim_entry_armed_at"), now + 1.1)

        loop2 = _Loop(buy_result=lambda _shares, _price: (0.0, "unmatched"))
        loop2.clock["now"] = now
        intent2 = _dumped(end)
        _arm_entry(intent2, now)
        loop2.book = _qualifying()
        loop2.tick(cfg, intent2)
        self.assertEqual(len(loop2.buys), 1)
        self.assertEqual(intent2.get("reclaim_leg"), "up")
        self.assertFalse(intent2.get("reclaim_bought"))
        loop2.book = _qualifying(
            up=(0.06, 0.07, 500.0, None),
            dn=(0.93, 0.94, 500.0, None),
        )
        loop2.clock["now"] = now + 0.2
        loop2.tick(cfg, intent2)
        self.assertEqual(len(loop2.buys), 1)
        self.assertEqual(intent2.get("reclaim_leg"), "up")
        self.assertNotEqual(loop2.events_named("reclaim_skip")[-1]["leg"], "dn")

    def test_dry_run_marks_state_and_does_not_touch_the_client(self):
        loop = _Loop(real_buy=True)
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying()
        cfg = _reclaim_cfg(dry_run=True)
        loop.tick(cfg, intent)
        self.assertEqual(loop.client_calls, [])
        self.assertTrue(intent.get("reclaim_bought"))
        self.assertTrue(intent.get("reclaim_buy_dry"))
        buy = loop.events_named("reclaim_buy")
        self.assertEqual(len(buy), 1)
        self.assertTrue(buy[0]["dry_run"])
        self.assertAlmostEqual(buy[0]["price"], 0.96)
        self.assertFalse(any("reclaim_paper" in row["event"] for row in loop.events))
        self.assertNotIn("reclaim_paper", MINT.read_text())
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.events_named("reclaim_buy")), 1)

    def test_uncertain_post_does_not_double_buy(self):
        loop = _Loop(buy_result=lambda _s, _p: (0.0, "error:timeout"))
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying()
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertTrue(intent.get("reclaim_buy_uncertain"))
        self.assertEqual(loop.inventories, [])
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(len(loop.inventories), 1)

    def test_stop_persists_then_chases_the_live_bid(self):
        loop = _Loop()
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying()
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertTrue(intent.get("reclaim_bought"))
        self.assertEqual(loop.sells, [])
        loop.book = _qualifying(up=(0.74, 0.75, 500.0, None), dn=(0.25, 0.26, 500.0, None))
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(loop.sells, [])
        self.assertEqual(intent.get("reclaim_stop_armed_at"), now + 0.2)
        loop.clock["now"] = now + 0.2 + 0.5
        before_sleep = len(loop.sleeps)
        loop.tick(cfg, intent)
        self.assertGreaterEqual(len(loop.sells), 1)
        self.assertAlmostEqual(loop.sells[0]["price"], 0.74)
        self.assertEqual(loop.sells[0]["token_id"], "up-tok")
        self.assertNotAlmostEqual(loop.sells[0]["price"], 0.02)
        self.assertEqual(loop.sleeps[before_sleep:], [])
        self.assertTrue(intent.get("reclaim_stopped"))
        self.assertFalse(intent.get("reclaim_hot"))
        state = {"intents": {"cid-reclaim": intent}}
        self.assertEqual(cycle_sleep_s(cfg, state, loop.clock["now"]), 5.0)
        stop = loop.events_named("reclaim_stop")
        self.assertTrue(stop)
        self.assertFalse(stop[-1]["dry_run"])

    def test_stop_refire_posts_the_fresh_bid(self):
        order: list = []
        loop = _Loop()

        def sell_result(size, price):
            order.append(("sell", round(float(price), 4)))
            if len([row for row in order if row[0] == "sell"]) == 1:
                loop.book = _qualifying(up=(0.01, 0.02, 500.0, None))
                return 0.0, "no orders found"
            return float(size), "matched"

        loop.sell_result = sell_result
        loop.ns["time"] = SimpleNamespace(
            time=lambda: loop.clock["now"],
            sleep=lambda delay, *_a, **_k: order.append(("sleep", delay)),
        )
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        intent.update(
            reclaim_armed=True,
            reclaim_bought=True,
            reclaim_leg="up",
            reclaim_filled=106.0,
            reclaim_target=106.0,
            reclaim_stop_latched=True,
            reclaim_hot=True,
        )
        loop.book = _qualifying(up=(0.03, 0.04, 500.0, None))
        fetches_before = len(loop.fetches)
        loop.tick(
            _reclaim_cfg(sell_dump_fak_retries=1, sell_dump_ladder_step=0.04, sell_dump_ladder_rungs=4),
            intent,
        )
        prices = [price for kind, price in order if kind == "sell"]
        self.assertEqual(prices, [0.03, 0.01])
        self.assertNotIn(0.02, prices)
        self.assertNotIn(0.30, prices)
        self.assertGreater(len(loop.fetches), fetches_before)
        self.assertTrue(intent.get("reclaim_stopped"))

    def test_stop_off_holds_to_resolution(self):
        loop = _Loop()
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.70, 0.71, 500.0, None))
        # Entry will not buy at 0.70. Seed a filled buy and let the stop path run.
        intent.update(
            reclaim_armed=True,
            reclaim_bought=True,
            reclaim_leg="up",
            reclaim_filled=100.0,
            reclaim_target=100.0,
            reclaim_hot=True,
        )
        state = loop.tick(_reclaim_cfg(reclaim_stop_enabled=False), intent)
        self.assertEqual(loop.sells, [])
        self.assertEqual(loop.events_named("reclaim_hold")[0]["leg"], "up")
        self.assertFalse(intent.get("reclaim_hot"))
        self.assertFalse(intent.get("reclaim_stopped"))
        self.assertEqual(cycle_sleep_s(_reclaim_cfg(reclaim_stop_enabled=False), state, now), 5.0)

    def test_buy_and_stop_latency_on_the_firing_tick(self):
        loop = _Loop()
        marks: dict = {}
        real_entry = loop.ns["reclaim_entry_decision"]
        real_stop = loop.ns["reclaim_stop_decision"]
        real_buy = loop.ns["_fak_buy"]
        real_sell = loop.ns["_fak_sell"]

        def entry(**kwargs):
            out = real_entry(**kwargs)
            if out.get("action") == "buy":
                marks["buy_decision"] = time.perf_counter()
            return out

        def stop(**kwargs):
            out = real_stop(**kwargs)
            if out.get("action") == "sell":
                marks["stop_decision"] = time.perf_counter()
            return out

        def fak_buy(*args, **kwargs):
            marks["buy_posted"] = time.perf_counter()
            return real_buy(*args, **kwargs)

        def fak_sell(*args, **kwargs):
            marks.setdefault("stop_posted", time.perf_counter())
            return real_sell(*args, **kwargs)

        loop.ns["reclaim_entry_decision"] = entry
        loop.ns["reclaim_stop_decision"] = stop
        loop.ns["_fak_buy"] = fak_buy
        loop.ns["_fak_sell"] = fak_sell
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying()
        fetches_before = len(loop.fetches)
        inv_before = len(loop.inventories)
        loop.tick(_reclaim_cfg(), intent)
        buy_s = marks["buy_posted"] - marks["buy_decision"]
        self.assertLess(buy_s, 0.05)
        self.assertEqual(len(loop.fetches), fetches_before)
        self.assertEqual(len(loop.inventories), inv_before)
        self.assertEqual(loop.sleeps, [])
        self.assertEqual(len(loop.buys), 1)

        loop.book = _qualifying(up=(0.40, 0.41, 500.0, None))
        intent["reclaim_stop_armed_at"] = loop.clock["now"] - 0.5
        loop.tick(_reclaim_cfg(), intent)
        stop_s = marks["stop_posted"] - marks["stop_decision"]
        self.assertLess(stop_s, 0.05)
        self.assertAlmostEqual(loop.sells[0]["price"], 0.40)
        self.assertEqual(loop.sleeps, [])
        ART.mkdir(parents=True, exist_ok=True)
        ART.joinpath("reclaim_latency.txt").write_text(
            f"buy_decision_to_fak_s {buy_s:.6f}\n"
            f"stop_decision_to_fak_s {stop_s:.6f}\n"
            "scheduling_wait_s <= one sell_armed_poll_s (live 0.2)\n"
            "buy_tick extra_/book 0\n"
            "buy_tick inventory_reads 0\n"
            "buy_tick sleeps 0\n"
            "stop_first_post live bid, floor 0.01, no sleep before that post\n",
            encoding="utf-8",
        )

    def test_tick_source_does_not_sleep_or_refetch_before_the_buy(self):
        src = MINT.read_text(encoding="utf-8")
        tick = src[src.find("def _reclaim_tick"):src.find("\ndef manage_sells")]
        stop = src[src.find("def _reclaim_stop_tick"):src.find("\ndef _reclaim_tick")]
        self.assertNotIn("time.sleep", tick)
        self.assertNotIn("_fetch_book", tick)
        self.assertNotIn("_sell_inventory", tick)
        self.assertNotIn("commit_state", tick)
        self.assertNotIn("time.sleep", stop)
        self.assertIn("_sell_inventory", stop)
        self.assertIn("_run_dump_fak_with_refire", stop)
        buy_fn = src[src.find("def _fak_buy"):src.find("\ndef _sell_inventory")]
        self.assertIn("build_market_order", buy_fn)
        self.assertIn("clob_market_order", buy_fn)
        self.assertNotIn("client.create_order", buy_fn)
        self.assertNotIn("client.create_market_order", buy_fn)
        self.assertNotIn("__ensure_market_info_cached", buy_fn)
        self.assertNotIn("time.sleep", buy_fn)
        self.assertNotIn("thin_depth", tick)
        self.assertNotIn("_reclaim_ask_depth", src)
        self.assertNotIn("classify_loser", tick)


def _places(value: float) -> int:
    return abs(Decimal(str(value)).as_tuple().exponent)


class ReclaimAmountTests(unittest.TestCase):
    def test_market_buy_usdc_has_two_decimals_on_both_ticks(self):
        from py_clob_client_v2.order_builder.builder import (
            ROUNDING_CONFIG,
            OrderBuilder,
        )
        from py_clob_client_v2.order_builder.constants import BUY

        sizes = [1, 5, 20, 26.37, 78.63, 100, 105, 106, 200.5]
        prices = [0.01, 0.50, 0.91, 0.943, 0.95, 0.96, 0.986, 0.989, 0.99]
        seen = 0
        for tick in ("0.01", "0.001"):
            digits = int(ROUNDING_CONFIG[tick].amount)
            for size in sizes:
                for price in prices:
                    usdc = reclaim_buy_usdc(size, price)
                    if usdc < 0.01:
                        continue
                    got = reclaim_market_buy_amounts(usdc, price, tick)
                    seen += 1
                    self.assertEqual(got["maker"] % 10_000, 0)
                    self.assertLessEqual(_places(got["usdc"]), 2)
                    self.assertAlmostEqual(got["usdc"], usdc)
                    self.assertLessEqual(_places(got["shares"]), digits)
                    self.assertGreater(got["taker"], 0)
        self.assertGreater(seen, 100)
        # The limit builder is what the live 400 rejected.
        _side, maker, _taker = OrderBuilder(signer=None).get_order_amounts(
            BUY, 26.37, 0.96, ROUNDING_CONFIG["0.01"],
        )
        self.assertNotEqual(int(maker) % 10_000, 0)

    def test_live_0814_order_amounts(self):
        self.assertEqual(reclaim_buy_usdc(105, 0.95), 99.75)
        self.assertEqual(reclaim_buy_usdc(26.37, 0.96), 25.31)
        first = reclaim_market_buy_amounts(99.75, 0.95, "0.001")
        self.assertEqual(first["maker"], 99_750_000)
        self.assertEqual(first["taker"], 105_000_000)
        self.assertEqual(first["usdc"], 99.75)
        self.assertEqual(first["shares"], 105.0)
        top = reclaim_market_buy_amounts(25.31, 0.96, "0.001")
        self.assertEqual(top["maker"], 25_310_000)
        self.assertEqual(top["taker"], 26_364_580)
        self.assertEqual(top["usdc"], 25.31)
        self.assertEqual(top["shares"], 26.36458)
        top_cent = reclaim_market_buy_amounts(25.31, 0.96, "0.01")
        self.assertEqual(top_cent["maker"], 25_310_000)
        self.assertEqual(top_cent["taker"], 26_364_500)
        self.assertEqual(top_cent["shares"], 26.3645)

    def test_slippage_clip_usdc_stays_two_decimals_and_near_100(self):
        for ask in (0.91, 0.92, 0.929, 0.93, 0.932, 0.94, 0.95):
            limit = reclaim_buy_limit(ask, 0.03, 0.96)
            shares = reclaim_share_size(100.0, limit)
            usdc = reclaim_buy_usdc(shares, limit)
            self.assertGreaterEqual(usdc, 99.0, ask)
            self.assertLessEqual(usdc, 100.0, ask)
            self.assertLessEqual(_places(usdc), 2, ask)
            for tick in ("0.01", "0.001"):
                got = reclaim_market_buy_amounts(usdc, limit, tick)
                self.assertEqual(got["maker"] % 10_000, 0, (ask, tick))
                self.assertLessEqual(_places(got["usdc"]), 2, (ask, tick))

    def test_fak_buy_signs_cents_without_a_market_info_fetch(self):
        loop = _Loop(real_buy=True)
        seen: dict = {}

        class Builder:
            def build_market_order(self, args, options, version=2, fee_rate_bps=None):
                seen["amount"] = args.amount
                seen["price"] = args.price
                seen["side"] = args.side
                seen["tick"] = options.tick_size
                seen["version"] = version
                return {"signed": True}

        class Client:
            builder = Builder()
            builder_config = None

            def get_tick_size(self, _token):
                return "0.001"

            def get_neg_risk(self, _token):
                return False

            def _ClobClient__resolve_version(self):
                return 2

            def update_balance_allowance(self, _params):
                return None

            def post_order(self, _signed, order_type=None):
                seen["order_type"] = order_type
                return {
                    "status": "matched",
                    "takingAmount": "26.36458",
                    "makingAmount": "25.31",
                }

            def create_order(self, *_a, **_k):
                raise AssertionError("limit create_order")

            def create_market_order(self, *_a, **_k):
                raise AssertionError("create_market_order prefetch")

        loop.ns["_get_clob_client"] = lambda: Client()
        bought, status = loop.ns["_fak_buy"]("tok", 26.37, 0.96, False)
        self.assertEqual(seen["amount"], 25.31)
        self.assertEqual(seen["price"], 0.96)
        self.assertEqual(seen["side"], "BUY")
        self.assertEqual(seen["tick"], "0.001")
        self.assertEqual(seen["version"], 2)
        self.assertEqual(str(seen["order_type"]), "FAK")
        self.assertEqual(status, "matched")
        self.assertAlmostEqual(bought, 26.36458)
        bought0, _status0 = loop.ns["_fak_buy"]("tok", 105, 0.95, False)
        self.assertEqual(seen["amount"], 99.75)
        self.assertAlmostEqual(bought0, 26.36458)

    def test_fak_status_splits_reject_from_uncertain(self):
        class Boom(Exception):
            def __init__(self, status, msg):
                super().__init__(msg)
                self.status_code = status

        self.assertTrue(
            reclaim_fak_status(Boom(400, "invalid amounts")).startswith("reject:400:")
        )
        self.assertIn(
            "invalid amounts",
            reclaim_fak_status(Boom(400, "PolyApiException invalid amounts")),
        )
        self.assertTrue(
            reclaim_fak_status(Boom(400, "not enough balance")).startswith("reject:400:")
        )
        self.assertTrue(
            reclaim_fak_status(Boom(502, "bad gateway")).startswith("error:502:")
        )
        self.assertTrue(
            reclaim_fak_status(Boom(None, "timed out")).startswith("error:net:")
        )
        self.assertTrue(reclaim_fak_status(TimeoutError("timed out")).startswith("error:net:"))


class ReclaimRejectTests(unittest.TestCase):
    def test_partial_then_topup_is_accepted(self):
        calls = {"n": 0}

        def buy_result(shares, price):
            calls["n"] += 1
            if calls["n"] == 1:
                self.assertAlmostEqual(price, 0.96)
                self.assertAlmostEqual(shares, 104.0)
                self.assertEqual(reclaim_buy_usdc(shares, price), 99.84)
                return 78.63, "matched"
            self.assertAlmostEqual(price, 0.96)
            self.assertAlmostEqual(shares, 25.37, places=2)
            self.assertEqual(reclaim_buy_usdc(shares, price), 24.35)
            self.assertLessEqual(_places(reclaim_buy_usdc(shares, price)), 2)
            return float(shares), "matched"

        loop = _Loop(buy_result=buy_result)
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.94, 0.95, 500.0, None), dn=(0.05, 0.06, 500.0, None))
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertAlmostEqual(intent.get("reclaim_filled"), 78.63)
        self.assertFalse(intent.get("reclaim_bought"))
        self.assertFalse(intent.get("reclaim_buy_uncertain"))
        loop.book = _qualifying(up=(0.95, 0.96, 500.0, None), dn=(0.04, 0.05, 500.0, None))
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 2)
        self.assertTrue(intent.get("reclaim_bought"))
        done = loop.events_named("reclaim_done")
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["reason"], "filled")
        self.assertAlmostEqual(done[0]["filled"], 104.0)
        self.assertIsNotNone(done[0]["avg_px"])
        self.assertAlmostEqual(done[0]["cost"], 104.0 * float(done[0]["avg_px"]), places=4)
        self.assertFalse(intent.get("reclaim_buy_uncertain"))

    def test_hard_400_is_not_uncertain_and_the_same_order_is_not_retried(self):
        loop = _Loop(buy_result=lambda _s, _p: (0.0, "reject:400:invalid amounts"))
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying()
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertFalse(intent.get("reclaim_buy_uncertain"))
        self.assertFalse(intent.get("reclaim_buy_inflight"))
        self.assertEqual(loop.inventories, [])
        rejected = loop.events_named("reclaim_fak_reject")
        self.assertEqual(len(rejected), 1)
        self.assertIn("invalid amounts", rejected[0]["error"])
        self.assertIn("reject:400:", rejected[0]["status"])
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(loop.inventories, [])
        self.assertFalse(intent.get("reclaim_bought"))
        self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], "rejected")

    def test_rejected_topup_ends_once_the_same_order_would_repeat(self):
        calls = {"n": 0}

        def buy_result(shares, price):
            calls["n"] += 1
            if calls["n"] == 1:
                return 78.63, "matched"
            return 0.0, "reject:400:invalid amounts"

        loop = _Loop(buy_result=buy_result)
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.94, 0.95, 500.0, None), dn=(0.05, 0.06, 500.0, None))
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        loop.book = _qualifying(up=(0.95, 0.96, 500.0, None), dn=(0.04, 0.05, 500.0, None))
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 2)
        self.assertFalse(intent.get("reclaim_buy_uncertain"))
        self.assertTrue(loop.events_named("reclaim_fak_reject"))
        self.assertEqual(loop.inventories, [])
        loop.clock["now"] = now + 0.4
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 2)
        self.assertTrue(intent.get("reclaim_bought"))
        done = loop.events_named("reclaim_done")
        self.assertEqual(done[-1]["reason"], "rejected")
        self.assertAlmostEqual(done[-1]["filled"], 78.63)
        self.assertIsNotNone(done[-1]["avg_px"])
        self.assertIsNotNone(done[-1]["cost"])

    def test_a_different_ask_may_still_top_up_after_a_reject(self):
        calls = {"n": 0}

        def buy_result(_shares, _price):
            calls["n"] += 1
            if calls["n"] == 1:
                return 0.0, "reject:400:invalid amounts"
            return float(_shares), "matched"

        loop = _Loop(buy_result=buy_result)
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.90, 0.92, 500.0, None), dn=(0.06, 0.07, 500.0, None))
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        loop.book = _qualifying(up=(0.93, 0.94, 500.0, None), dn=(0.05, 0.06, 500.0, None))
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 2)
        self.assertNotAlmostEqual(loop.buys[0]["price"], loop.buys[1]["price"])
        self.assertTrue(intent.get("reclaim_bought"))
        self.assertEqual(loop.events_named("reclaim_done")[-1]["reason"], "filled")

    def test_topup_above_cap_is_logged_and_a_later_ask_still_posts(self):
        calls = {"n": 0}

        def buy_result(shares, price):
            calls["n"] += 1
            if calls["n"] == 1:
                return 50.0, "matched"
            self.assertLessEqual(_places(reclaim_buy_usdc(shares, price)), 2)
            return float(shares), "matched"

        loop = _Loop(buy_result=buy_result)
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.92, 0.93, 500.0, None), dn=(0.05, 0.06, 500.0, None))
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertAlmostEqual(loop.buys[0]["price"], 0.96)
        self.assertAlmostEqual(loop.buys[0]["size"], 104.0)
        self.assertEqual(reclaim_buy_usdc(104, 0.96), 99.84)
        self.assertFalse(intent.get("reclaim_bought"))
        loop.book = _qualifying(up=(0.96, 0.97, 500.0, None), dn=(0.02, 0.03, 500.0, None))
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertFalse(intent.get("reclaim_bought"))
        skipped = loop.events_named("reclaim_topup_skipped_cap")
        self.assertEqual(len(skipped), 1)
        self.assertAlmostEqual(skipped[0]["ask"], 0.97)
        self.assertAlmostEqual(skipped[0]["cap"], 0.96)
        self.assertEqual(skipped[0]["leg"], "up")
        loop.clock["now"] = now + 0.3
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.events_named("reclaim_topup_skipped_cap")), 1)
        loop.book = _qualifying(up=(0.93, 0.94, 500.0, None), dn=(0.05, 0.06, 500.0, None))
        loop.clock["now"] = now + 0.5
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(loop.events_named("reclaim_entry_persist")[-1]["why"], "armed")
        armed = float(intent["reclaim_entry_armed_at"])
        loop.clock["now"] = armed + 0.5
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 2)
        self.assertAlmostEqual(loop.buys[1]["size"], 54.0)
        self.assertAlmostEqual(loop.buys[1]["price"], 0.96)
        self.assertEqual(reclaim_buy_usdc(loop.buys[1]["size"], loop.buys[1]["price"]), 51.84)
        self.assertTrue(intent.get("reclaim_bought"))

    def test_partial_that_stops_qualifying_logs_reclaim_done(self):
        loop = _Loop(buy_result=lambda _s, _p: (78.63, "matched"))
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        loop.book = _qualifying(up=(0.94, 0.95, 500.0, None), dn=(0.05, 0.06, 500.0, None))
        cfg = _reclaim_cfg()
        loop.tick(cfg, intent)
        self.assertFalse(intent.get("reclaim_bought"))
        loop.book = _qualifying(up=(0.50, 0.80, 500.0, None), dn=(0.20, 0.21, 500.0, None))
        loop.clock["now"] = now + 0.2
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertTrue(intent.get("reclaim_bought"))
        done = loop.events_named("reclaim_done")
        self.assertEqual(len(done), 1)
        self.assertAlmostEqual(done[0]["filled"], 78.63)
        self.assertNotEqual(done[0]["reason"], "inflight")
        self.assertTrue(done[0]["reason"])
        self.assertIsNotNone(done[0]["cost"])


class TapeAndStopTests(unittest.TestCase):
    def test_tape_resend_waits_out_a_fresh_persist(self):
        """23:30 IST bag: ask 0.98 must not post, and a sister miss must not re-send 0.66s later."""
        loop = _Loop(buy_result=lambda _shares, _price: (0.0, "matched"))
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        _arm_entry(intent, now)
        cfg = _reclaim_cfg()
        loop.book = _qualifying(
            up=(0.97, 0.98, 500.0, None), dn=(0.01, 0.02, 500.0, None),
        )
        loop.tick(cfg, intent)
        self.assertEqual(loop.buys, [])
        self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], "above_cap")
        self.assertIsNone(intent.get("reclaim_entry_armed_at"))

        _arm_entry(intent, loop.clock["now"])
        loop.book = _qualifying(
            up=(0.93, 0.94, 500.0, None), dn=(0.05, 0.06, 500.0, None),
        )
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertAlmostEqual(loop.buys[0]["price"], 0.96)
        self.assertAlmostEqual(loop.buys[0]["size"], 104.0)

        loop.clock["now"] = now + 0.33
        loop.book = _qualifying(
            up=(0.90, 0.901, 500.0, None), dn=(0.09, 0.10, 500.0, None),
        )
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], "sister_unconfirmed")
        self.assertIsNone(intent.get("reclaim_entry_armed_at"))

        loop.clock["now"] = now + 0.99
        loop.book = _qualifying(
            up=(0.90, 0.929, 500.0, None), dn=(0.06, 0.07, 500.0, None),
        )
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 1)
        self.assertEqual(loop.events_named("reclaim_entry_persist")[-1]["why"], "armed")

        armed = float(intent["reclaim_entry_armed_at"])
        loop.clock["now"] = armed + 0.5
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.buys), 2)
        price = loop.buys[1]["price"]
        self.assertAlmostEqual(price, 0.959, places=3)
        self.assertAlmostEqual(loop.buys[1]["size"], 104.0)
        self.assertEqual(reclaim_buy_usdc(loop.buys[1]["size"], price), 99.73)

    def test_stop_clock_survives_a_missing_book(self):
        loop = _Loop()
        now = loop.clock["now"]
        intent = _dumped(now + 200.0)
        intent.update(
            reclaim_armed=True,
            reclaim_bought=True,
            reclaim_leg="up",
            reclaim_filled=107.08,
            reclaim_target=107.08,
            reclaim_hot=True,
        )
        cfg = _reclaim_cfg()
        loop.book = _qualifying(up=(0.75, 0.76, 500.0, None))
        loop.tick(cfg, intent)
        armed = intent.get("reclaim_stop_armed_at")
        self.assertEqual(armed, now)
        self.assertEqual(loop.sells, [])

        loop.clock["now"] = now + 0.32
        loop.book = _qualifying(up=(0.73, 0.74, 500.0, None))
        loop.tick(cfg, intent)
        self.assertEqual(intent.get("reclaim_stop_armed_at"), armed)
        self.assertEqual(loop.sells, [])

        loop.clock["now"] = now + 2.11
        loop.book = _qualifying(up=(None, None, 0.0, None))
        loop.tick(cfg, intent)
        self.assertEqual(intent.get("reclaim_stop_armed_at"), armed)
        self.assertEqual(loop.sells, [])
        self.assertEqual(loop.events_named("reclaim_stop_persist")[-1]["why"], "no_bid")

        loop.clock["now"] = now + 3.0
        loop.book = _qualifying(up=(0.59, 0.60, 500.0, 6.0))
        loop.tick(cfg, intent)
        self.assertEqual(intent.get("reclaim_stop_armed_at"), armed)
        self.assertEqual(loop.events_named("reclaim_stop_persist")[-1]["why"], "stale_book")
        self.assertEqual(loop.sells, [])

        loop.clock["now"] = armed + 4.0
        loop.book = _qualifying(up=(0.70, 0.71, 500.0, None))
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.sells), 1)
        self.assertAlmostEqual(loop.sells[0]["price"], 0.70)
        armed_whys = [
            row["why"] for row in loop.events_named("reclaim_stop_persist")
            if row["why"] == "armed"
        ]
        self.assertEqual(armed_whys, ["armed"])

    def test_bid_back_above_the_stop_still_resets(self):
        first = reclaim_stop_decision(
            now_s=100.0, stop=0.75, persist_s=0.5, armed_ts=None,
            bid=0.75, latched=False, stop_enabled=True,
        )
        self.assertEqual(first["reason"], "armed")
        reset = reclaim_stop_decision(
            now_s=100.3, stop=0.75, persist_s=0.5, armed_ts=first["armed_ts"],
            bid=0.80, latched=False, stop_enabled=True,
        )
        self.assertIsNone(reset["armed_ts"])
        self.assertNotEqual(reset["action"], "sell")
        fresh = reclaim_stop_decision(
            now_s=100.4, stop=0.75, persist_s=0.5, armed_ts=None,
            bid=0.70, latched=False, stop_enabled=True,
        )
        self.assertEqual(fresh["action"], "wait")
        self.assertEqual(fresh["reason"], "armed")
        held = reclaim_stop_decision(
            now_s=104.0, stop=0.75, persist_s=0.5, armed_ts=100.0,
            bid=None, latched=True, stop_enabled=True,
        )
        self.assertNotEqual(held["action"], "sell")
        self.assertEqual(held["armed_ts"], 100.0)
        future = reclaim_stop_decision(
            now_s=100.0, stop=0.75, persist_s=0.5, armed_ts=110.0,
            bid=0.70, latched=False, stop_enabled=True,
        )
        self.assertEqual(future["armed_ts"], 100.0)
        self.assertEqual(future["action"], "wait")

    def test_too_close_blocks_entry_and_not_the_stop(self):
        loop = _Loop()
        now = loop.clock["now"]
        intent = _dumped(now + 10.0)
        _arm_entry(intent, now)
        cfg = _reclaim_cfg(reclaim_min_ttm_s=30.0)
        loop.book = _qualifying()
        loop.tick(cfg, intent)
        self.assertEqual(loop.buys, [])
        self.assertEqual(loop.events_named("reclaim_skip")[-1]["reason"], "too_close")
        self.assertIsNone(intent.get("reclaim_entry_armed_at"))

        intent.update(
            reclaim_bought=True,
            reclaim_leg="up",
            reclaim_filled=104.0,
            reclaim_target=104.0,
            reclaim_stop_armed_at=now - 0.5,
            reclaim_hot=True,
        )
        loop.book = _qualifying(up=(0.40, 0.41, 500.0, None))
        loop.tick(cfg, intent)
        self.assertEqual(len(loop.sells), 1)
        self.assertAlmostEqual(loop.sells[0]["price"], 0.40)


if __name__ == "__main__":
    unittest.main()
