"""Mint-only + 15m pathlog operational contracts (no bot imports)."""

from __future__ import annotations

import ast
import json
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from buy.mint_redeem import validate_redeem
from buy.mint_sell import dump_fast_retry_eligible
from buy.mint_sequence import validate_seq

import pathlog


ROOT = Path(__file__).resolve().parents[1]
MINT = ROOT / "mintbot.py"
MINT_EXAMPLE = ROOT / "strategy_mint.example.json"
DEPLOY = ROOT / "deploy"
BUY = ROOT / "buy"


def _assign(name: str):
    tree = ast.parse(MINT.read_text(), filename=str(MINT))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name and node.value is not None:
                return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in mintbot.py")


def _fn(name: str, extras: dict | None = None):
    tree = ast.parse(MINT.read_text(), filename=str(MINT))
    want = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            want = node
            break
    if want is None:
        raise AssertionError(f"{name} not found")
    ns: dict = {"time": __import__("time")}
    if extras:
        ns.update(extras)
    exec(compile(ast.Module(body=[want], type_ignores=[]), str(MINT), "exec"), ns)
    return ns[name]


class PathlogSeriesTests(unittest.TestCase):
    def test_series_is_15m_only(self):
        self.assertEqual(pathlog.SERIES, ["btc-up-or-down-15m"])
        self.assertNotIn("btc-up-or-down-5m", pathlog.SERIES)
        self.assertNotIn("btc-up-or-down-hourly", pathlog.SERIES)
        src = (ROOT / "pathlog.py").read_text()
        self.assertIn(
            "Mint-only stack (2026-09-19): pathlog records 15m only.",
            src,
        )


class MintDefaultsTests(unittest.TestCase):
    def test_example_and_defaults_are_15m_only(self):
        example = json.loads(MINT_EXAMPLE.read_text())
        defaults = _assign("DEFAULTS")
        for blob, label in ((example, "example"), (defaults, "defaults")):
            self.assertEqual(blob["series_slugs"], ["btc-up-or-down-15m"], label)
            self.assertIs(blob["entry_enabled"], False, label)
            self.assertIs(blob["dry_run"], True, label)
            self.assertIs(blob["sell_enabled"], False, label)
        self.assertEqual(defaults["shares"], example["shares"])
        self.assertEqual(defaults["enter_max_ttm_min"], 45.0)
        self.assertEqual(example["enter_max_ttm_min"], 45.0)
        self.assertEqual(defaults["enter_max_ttm_min"], example["enter_max_ttm_min"])
        self.assertEqual(defaults["enter_min_ttm_min"], 0.0)
        self.assertEqual(defaults["mint_fail_cooldown_s"], 30.0)
        self.assertEqual(example["mint_fail_cooldown_s"], 30.0)
        self.assertEqual(defaults["mint_max_attempts"], 3)
        self.assertEqual(example["mint_max_attempts"], 3)
        self.assertEqual(defaults["max_open_sets"], example["max_open_sets"])
        for blob, label in ((example, "example"), (defaults, "defaults")):
            self.assertEqual(blob["sell_threshold"], 0.02, label)
            self.assertEqual(blob["sell_fak_px"], 0.02, label)
            self.assertEqual(blob["sell_floor"], 0.02, label)
            self.assertIs(blob["sell_scrap_sweep_enabled"], True, label)
            self.assertLessEqual(blob["sell_floor"], blob["sell_fak_px"], label)
            self.assertLessEqual(blob["sell_fak_px"], blob["sell_threshold"], label)
            self.assertAlmostEqual(blob["sell_opposite_min"], 0.90, msg=label)
            self.assertEqual(blob["sell_persist_s"], 5.0, label)
            self.assertEqual(blob["sell_persist_last_min_s"], 2.0, label)
            self.assertEqual(blob["sell_persist_last_min_window_s"], 60.0, label)
            self.assertNotIn("sell_persist_skip_ttm_s", blob, label)
            self.assertIs(blob["sell_persist_skip_when_sized"], False, label)
            self.assertIs(blob["sell_scrap_blind_enabled"], True, label)
            self.assertEqual(blob["sell_scrap_blind_px"], 0.01, label)
            self.assertEqual(blob["sell_scrap_rest_px"], 0.02, label)
            self.assertEqual(blob["sell_scrap_rest_min_ahead_s"], 180.0, label)
            self.assertEqual(blob["sell_scrap_fraction"], 1.0, label)
            self.assertIsNone(blob["sell_scrap_min_px"], label)
            self.assertIsNone(blob["sell_scrap_early_threshold"], label)
            self.assertAlmostEqual(blob["sell_opposite_min_early"], 0.75, msg=label)
            self.assertIsNone(blob["sell_opposite_min_old"], label)
            self.assertIs(blob["shadow_early_scrap_enabled"], False, label)
            self.assertAlmostEqual(blob["shadow_early_threshold"], 0.20, msg=label)
            self.assertAlmostEqual(blob["shadow_early_min_px"], 0.15, msg=label)
            self.assertAlmostEqual(blob["shadow_early_opposite_min"], 0.75, msg=label)
            self.assertAlmostEqual(blob["shadow_early_fraction"], 0.5, msg=label)
            self.assertIs(blob["sell_scrap_rest_enabled"], True, label)
            self.assertEqual(blob["sell_dump_persist_s"], 2.0, label)
            self.assertEqual(blob["sell_dump_fak_retries"], 0, label)
            self.assertEqual(blob["sell_dump_ladder_step"], 0.04, label)
            self.assertEqual(blob["sell_dump_ladder_rungs"], 4, label)
            self.assertNotIn("sell_dump_if_sister_miss_s", blob)
            self.assertAlmostEqual(blob["sell_winner_min"], 0.999, msg=label)
            self.assertEqual(blob["sell_min_bid_size"], 1.0, label)
            self.assertEqual(blob["poll_s"], 5.0, label)
            self.assertEqual(blob["sell_armed_poll_s"], 2.0, label)
        self.assertEqual(defaults["sell_dump_max_ttm_s"], 0.0)
        self.assertEqual(example["sell_dump_max_ttm_s"], 240)
        self.assertEqual(defaults["sell_scrap_max_ttm_s"], 0.0)
        self.assertEqual(example["sell_scrap_max_ttm_s"], 600)

    def test_example_and_defaults_pass_validate_strategy(self):
        from buy.mint_gas import validate_mint_gas

        validate = _fn("validate_strategy", {"validate_mint_gas": validate_mint_gas, "validate_seq": validate_seq, "validate_redeem": validate_redeem})
        example = json.loads(MINT_EXAMPLE.read_text())
        defaults = _assign("DEFAULTS")
        validate(example)
        validate(defaults)
        negative = dict(defaults)
        negative["sell_dump_max_ttm_s"] = -0.01
        with self.assertRaises(ValueError) as caught:
            validate(negative)
        self.assertIn("sell_dump_max_ttm_s", str(caught.exception))
        off = dict(defaults)
        off["sell_dump_max_ttm_s"] = 0
        validate(off)
        gated = dict(example)
        gated["sell_dump_max_ttm_s"] = 240
        validate(gated)
        negative_scrap = dict(defaults)
        negative_scrap["sell_scrap_max_ttm_s"] = -1
        with self.assertRaises(ValueError) as scrap_caught:
            validate(negative_scrap)
        self.assertIn("sell_scrap_max_ttm_s", str(scrap_caught.exception))
        scrap_off = dict(defaults)
        scrap_off["sell_scrap_max_ttm_s"] = 0
        validate(scrap_off)
        scrap_on = dict(example)
        scrap_on["sell_scrap_max_ttm_s"] = 600
        validate(scrap_on)
        half = dict(defaults)
        half["sell_scrap_fraction"] = 0.5
        validate(half)
        missing_fraction = dict(defaults)
        del missing_fraction["sell_scrap_fraction"]
        validate(missing_fraction)
        for bad in (0, -0.1, 1.01, "nope"):
            broken = dict(defaults)
            broken["sell_scrap_fraction"] = bad
            with self.assertRaises(ValueError) as frac_caught:
                validate(broken)
            self.assertIn("sell_scrap_fraction", str(frac_caught.exception))

    def test_legacy_sell_persist_skip_ttm_s_is_ignored(self):
        """A live file that still lists the removed skip key loads and does not skip."""
        import tempfile

        from buy.mint_sell import loser_scrap_persist_s

        from buy.mint_gas import validate_mint_gas

        defaults = _assign("DEFAULTS")
        validate = _fn("validate_strategy", {"validate_mint_gas": validate_mint_gas, "validate_seq": validate_seq, "validate_redeem": validate_redeem})
        raw = json.loads(MINT_EXAMPLE.read_text())
        raw["sell_persist_skip_ttm_s"] = 90.0
        with tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        ) as handle:
            json.dump(raw, handle)
            path = Path(handle.name)
        try:
            load = _fn(
                "load_strategy",
                {
                    "json": json,
                    "DEFAULTS": defaults,
                    "validate_strategy": validate,
                    "STRATEGY_FILE": path,
                },
            )
            cfg = load()
        finally:
            path.unlink(missing_ok=True)
        self.assertNotIn("sell_persist_skip_ttm_s", cfg)
        self.assertEqual(cfg["sell_persist_s"], 5.0)
        self.assertEqual(cfg["sell_persist_last_min_s"], 2.0)
        self.assertEqual(cfg["sell_persist_last_min_window_s"], 60.0)
        end = 1_790_101_800.0
        for ttm, expect in ((30.0, (2.0, "last_min")), (75.0, (5.0, "normal"))):
            persist, why = loser_scrap_persist_s(
                now_s=end - ttm,
                end_ts=end,
                persist_s=cfg["sell_persist_s"],
                last_min_s=cfg["sell_persist_last_min_s"],
                last_min_window_s=cfg["sell_persist_last_min_window_s"],
                skip_when_sized=bool(cfg["sell_persist_skip_when_sized"]),
            )
            self.assertEqual((persist, why), expect, ttm)

    def test_load_strategy_keeps_sell_scrap_fraction(self):
        """Unknown keys are dropped. This knob is registered, so 0.5 survives."""
        import tempfile

        from buy.mint_gas import validate_mint_gas

        defaults = _assign("DEFAULTS")
        validate = _fn("validate_strategy", {"validate_mint_gas": validate_mint_gas, "validate_seq": validate_seq, "validate_redeem": validate_redeem})
        raw = json.loads(MINT_EXAMPLE.read_text())
        raw["sell_scrap_fraction"] = 0.5
        raw["not_a_knob"] = 1
        with tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        ) as handle:
            json.dump(raw, handle)
            path = Path(handle.name)
        try:
            load = _fn(
                "load_strategy",
                {
                    "json": json,
                    "DEFAULTS": defaults,
                    "validate_strategy": validate,
                    "STRATEGY_FILE": path,
                },
            )
            cfg = load()
        finally:
            path.unlink(missing_ok=True)
        self.assertEqual(cfg["sell_scrap_fraction"], 0.5)
        self.assertNotIn("not_a_knob", cfg)
        self.assertEqual(defaults["sell_scrap_fraction"], 1.0)

    def test_open_intent_count_ignores_expired_redeem_holds(self):
        statuses = frozenset(
            {
                "submitting",
                "pending",
                "executed",
                "mined",
                "confirmed_waiting_inventory",
                "confirmed",
            }
        )
        count = _fn("open_intent_count", {"ACTIVE_STATUSES": statuses})
        now = 1_000_000.0
        state = {
            "intents": {
                "live": {"status": "confirmed", "end_ts": now + 60},
                "expired": {"status": "confirmed", "end_ts": now - 121},
                "pending": {"status": "pending", "end_ts": now + 10},
                "done": {"status": "completed", "end_ts": now + 10},
                "winner_only": {
                    "status": "confirmed",
                    "end_ts": now + 60,
                    "sold_loser": True,
                },
                "sold_leg_only": {
                    "status": "confirmed",
                    "end_ts": now + 60,
                    "sold_leg": "dn",
                },
            }
        }
        self.assertEqual(count(state, now=now), 2)


_ACTIVE = frozenset(
    {
        "submitting",
        "pending",
        "executed",
        "mined",
        "confirmed_waiting_inventory",
        "confirmed",
    }
)
_WIN = 900.0
_START_A = 10_000.0  # 1:30
_END_A = _START_A + _WIN  # 1:45
_START_B = _END_A  # 1:45
_END_B = _START_B + _WIN  # 2:00
_START_C = _END_B  # 2:00
_NOW = _END_A - 60.0  # ~1:44, still holding 1:30–1:45


def _slots():
    extras = {"ACTIVE_STATUSES": _ACTIVE}
    return (
        _fn("open_intent_count", extras),
        _fn("mint_slots_full", extras),
        _fn("mint_discovery_capped", extras),
    )


class MintSlotChainTests(unittest.TestCase):
    def test_redeem_hold_does_not_block(self):
        count, slots, _capped = _slots()
        cfg = {"max_open_sets": 1}
        for flag in (
            {"sold_loser": True},
            {"sold_leg": "dn"},
        ):
            state = {
                "intents": {
                    "a": {
                        "status": "confirmed",
                        "start_ts": _START_A,
                        "end_ts": _END_A,
                        **flag,
                    }
                }
            }
            self.assertEqual(count(state, now=_NOW), 0, flag)
            self.assertFalse(slots(state, cfg, _NOW, _START_B), flag)

    def test_adjacent_next_window_allowed_at_cap(self):
        _, slots, capped = _slots()
        state = {
            "intents": {
                "a": {
                    "status": "confirmed",
                    "start_ts": _START_A,
                    "end_ts": _END_A,
                }
            }
        }
        self.assertFalse(slots(state, {"max_open_sets": 1}, _NOW, _START_B))
        self.assertFalse(capped(state, {"max_open_sets": 1}, _NOW))

    def test_second_lookahead_blocked_if_adjacent_already_held(self):
        _, slots, capped = _slots()
        state = {
            "intents": {
                "a": {
                    "status": "confirmed",
                    "start_ts": _START_A,
                    "end_ts": _END_A,
                },
                "b": {
                    "status": "confirmed",
                    "start_ts": _START_B,
                    "end_ts": _END_B,
                },
            }
        }
        self.assertTrue(slots(state, {"max_open_sets": 1}, _NOW, _START_C))
        self.assertTrue(capped(state, {"max_open_sets": 1}, _NOW))

    def test_non_adjacent_future_window_blocked_at_cap(self):
        _, slots, capped = _slots()
        state = {
            "intents": {
                "a": {
                    "status": "confirmed",
                    "start_ts": _START_A,
                    "end_ts": _END_A,
                }
            }
        }
        self.assertTrue(slots(state, {"max_open_sets": 1}, _NOW, _START_C))
        self.assertFalse(capped(state, {"max_open_sets": 1}, _NOW))

    def test_run_cycle_skips_blocked_candidate_in_same_pass(self):
        src = MINT.read_text()
        cycle = src[src.find("def run_mint_cycle") : src.find("\ndef _reload_cfg")]
        self.assertIn("select_mint_candidate(", cycle)
        self.assertLess(
            cycle.find("select_mint_candidate("),
            cycle.find("mint_slots_full("),
        )
        self.assertNotIn(
            'if open_intent_count(state) >= int(cfg["max_open_sets"]):',
            cycle,
        )
        self.assertGreaterEqual(cycle.count('"start_ts": pick.start_ts'), 2)
        self.assertIn("already_minted(state, condition_id, cfg, now)", cycle)
        self.assertIn("held_forward_floor(", cycle)
        self.assertIn("min_start_ts=", cycle)
        self.assertIn("mint_attempts", cycle)
        self.assertIn("last_fail_ts", cycle)
        self.assertIn("_claim_mint_intent", cycle)


def _mint_market(*, start_ts: float, condition_id: str = "cid-1"):
    from buy.market import MintMarket

    return MintMarket(
        condition_id=condition_id,
        slug=f"btc-updown-15m-{int(start_ts)}",
        question="Bitcoin Up or Down",
        end_ts=start_ts + 900.0,
        series_slug="btc-up-or-down-15m",
        up_token="1",
        dn_token="2",
        active=True,
        closed=False,
        accepting_orders=True,
        neg_risk=False,
        start_ts=start_ts,
    )


_REMINT_CFG = {
    "one_entry_per_market": True,
    "mint_fail_cooldown_s": 90.0,
    "mint_max_attempts": 3,
}
_INCIDENT_CID = "btc-updown-15m-1789805700"


# 16:16 diagnosis: 16:45 bag is 29m out, 16:30 is 14m, 17:00 is 44m.
_DIAG_NOW = 1_790_176_560.0
_WIN_1630 = 1_790_177_400.0
_WIN_1645 = 1_790_178_300.0
_WIN_1700 = 1_790_179_200.0


class MintEligibilityLeadTests(unittest.TestCase):
    def test_eligible_when_opens_in_25m(self):
        defaults = _assign("DEFAULTS")
        fn = _fn("eligible_markets")
        now = 1_000_000.0
        market = _mint_market(start_ts=now + 25.0 * 60.0, condition_id=_INCIDENT_CID)
        out = fn([market], defaults, now)
        self.assertEqual([item.condition_id for item in out], [_INCIDENT_CID])

    def test_44m_window_after_held_bag_stays_visible(self):
        """45m lookahead keeps the next empty window after a ~29m bag."""
        defaults = _assign("DEFAULTS")
        fn = _fn("eligible_markets")
        poison = _mint_market(start_ts=_WIN_1630, condition_id="btc-updown-15m-1790177400")
        held = _mint_market(start_ts=_WIN_1645, condition_id="btc-updown-15m-1790178300")
        nxt = _mint_market(start_ts=_WIN_1700, condition_id="btc-updown-15m-1790179200")
        opened = _mint_market(start_ts=_DIAG_NOW - 60.0, condition_id="already-open")
        out = fn([nxt, opened, held, poison], defaults, _DIAG_NOW)
        self.assertEqual(
            [item.condition_id for item in out],
            [
                "btc-updown-15m-1790177400",
                "btc-updown-15m-1790178300",
                "btc-updown-15m-1790179200",
            ],
        )

    def test_not_eligible_when_opens_beyond_enter_max(self):
        defaults = _assign("DEFAULTS")
        fn = _fn("eligible_markets")
        now = 1_000_000.0
        market = _mint_market(start_ts=now + 45.1 * 60.0, condition_id=_INCIDENT_CID)
        self.assertEqual(fn([market], defaults, now), [])

    def test_already_open_market_stays_ineligible(self):
        defaults = _assign("DEFAULTS")
        fn = _fn("eligible_markets")
        now = 1_000_000.0
        market = _mint_market(start_ts=now - 1.0, condition_id=_INCIDENT_CID)
        self.assertEqual(fn([market], defaults, now), [])


class MintRemintTests(unittest.TestCase):
    def _already(self):
        return _fn("already_minted", {"ACTIVE_STATUSES": _ACTIVE})

    def test_failed_intent_blocked_during_cooldown(self):
        fn = self._already()
        t0 = 2_000_000.0
        state = {
            "intents": {
                _INCIDENT_CID: {
                    "status": "failed",
                    "condition_id": _INCIDENT_CID,
                    "mint_attempts": 1,
                    "last_fail_ts": t0,
                }
            }
        }
        self.assertTrue(fn(state, _INCIDENT_CID, _REMINT_CFG, now=t0 + 89.0))

    def test_failed_intent_eligible_after_90s_if_attempts_under_3(self):
        fn = self._already()
        t0 = 2_000_000.0
        state = {
            "intents": {
                _INCIDENT_CID: {
                    "status": "failed",
                    "condition_id": _INCIDENT_CID,
                    "mint_attempts": 2,
                    "last_fail_ts": t0,
                }
            }
        }
        self.assertFalse(fn(state, _INCIDENT_CID, _REMINT_CFG, now=t0 + 90.0))
        self.assertFalse(fn(state, _INCIDENT_CID, _REMINT_CFG, now=t0 + 91.0))

    def test_failed_intent_not_eligible_when_attempts_at_max(self):
        fn = self._already()
        t0 = 2_000_000.0
        state = {
            "intents": {
                _INCIDENT_CID: {
                    "status": "failed",
                    "condition_id": _INCIDENT_CID,
                    "mint_attempts": 3,
                    "last_fail_ts": t0,
                }
            }
        }
        self.assertTrue(fn(state, _INCIDENT_CID, _REMINT_CFG, now=t0 + 10_000.0))

    def test_confirmed_intent_still_blocks_remint(self):
        fn = self._already()
        cid = "btc-updown-15m-1789798500"
        cfg = dict(_REMINT_CFG)
        self.assertTrue(
            fn(
                {"intents": {cid: {"status": "confirmed", "mint_attempts": 1}}},
                cid,
                cfg,
                now=9_999_999.0,
            )
        )
        self.assertTrue(
            fn(
                {"intents": {cid: {"status": "completed"}}},
                cid,
                cfg,
                now=9_999_999.0,
            )
        )
        self.assertFalse(fn({"intents": {}}, cid, cfg, now=9_999_999.0))
        self.assertFalse(
            fn(
                {"intents": {cid: {"status": "failed", "mint_attempts": 1}}},
                cid,
                {"one_entry_per_market": False},
                now=9_999_999.0,
            )
        )

    def test_default_cooldown_is_30s_and_exhaustion_stays_blocked(self):
        fn = self._already()
        defaults = _assign("DEFAULTS")
        t0 = 2_000_000.0
        cooling = {
            "intents": {
                _INCIDENT_CID: {
                    "status": "failed",
                    "mint_attempts": 1,
                    "last_fail_ts": t0,
                }
            }
        }
        self.assertTrue(fn(cooling, _INCIDENT_CID, defaults, now=t0 + 29.0))
        self.assertFalse(fn(cooling, _INCIDENT_CID, defaults, now=t0 + 30.0))
        exhausted = {
            "intents": {
                _INCIDENT_CID: {
                    "status": "failed",
                    "mint_attempts": 3,
                    "last_fail_ts": t0,
                }
            }
        }
        self.assertTrue(fn(exhausted, _INCIDENT_CID, defaults, now=t0 + 10_000.0))


class MintPipelineSelectTests(unittest.TestCase):
    def test_cooling_nearest_advances_to_the_window_after_the_bag(self):
        from buy.mint_loops import select_mint_candidate

        already = _fn("already_minted", {"ACTIVE_STATUSES": _ACTIVE})
        poison = "btc-updown-15m-1790177400"
        held = "btc-updown-15m-1790178300"
        nxt = "btc-updown-15m-1790179200"
        state = {
            "intents": {
                poison: {
                    "status": "failed",
                    "mint_attempts": 2,
                    "last_fail_ts": _DIAG_NOW - 10.0,
                },
                held: {"status": "confirmed", "mint_attempts": 1},
            }
        }
        cfg = {
            "one_entry_per_market": True,
            "mint_fail_cooldown_s": 30.0,
            "mint_max_attempts": 3,
            "max_open_sets": 2,
        }
        markets = [
            _mint_market(start_ts=_WIN_1630, condition_id=poison),
            _mint_market(start_ts=_WIN_1645, condition_id=held),
            _mint_market(start_ts=_WIN_1700, condition_id=nxt),
        ]
        pick, status = select_mint_candidate(
            markets,
            is_blocked=lambda cid: already(state, cid, cfg, _DIAG_NOW),
            slots_full=lambda market: False,
        )
        self.assertEqual(status, "pick")
        self.assertEqual(pick.condition_id, nxt)

    def test_exhausted_poison_is_skipped_for_the_rest_of_its_life(self):
        from buy.mint_loops import select_mint_candidate

        already = _fn("already_minted", {"ACTIVE_STATUSES": _ACTIVE})
        poison = "btc-updown-15m-1790177400"
        nxt = "btc-updown-15m-1790179200"
        state = {
            "intents": {
                poison: {
                    "status": "failed",
                    "mint_attempts": 3,
                    "last_fail_ts": _DIAG_NOW - 10_000.0,
                }
            }
        }
        cfg = {
            "one_entry_per_market": True,
            "mint_fail_cooldown_s": 30.0,
            "mint_max_attempts": 3,
        }
        markets = [
            _mint_market(start_ts=_WIN_1630, condition_id=poison),
            _mint_market(start_ts=_WIN_1700, condition_id=nxt),
        ]
        self.assertTrue(already(state, poison, cfg, _DIAG_NOW))
        pick, status = select_mint_candidate(
            markets,
            is_blocked=lambda cid: already(state, cid, cfg, _DIAG_NOW),
        )
        self.assertEqual(status, "pick")
        self.assertEqual(pick.condition_id, nxt)

    def test_confirmed_bag_does_not_retry_the_earlier_flake(self):
        """16:45 confirmed, 16:30 cooldown elapsed, attempts still under the cap.

        max_open_sets=2 leaves a free slot. The next mint is 17:00, not 16:30.
        """
        from buy.mint_loops import held_forward_floor, select_mint_candidate

        already = _fn("already_minted", {"ACTIVE_STATUSES": _ACTIVE})
        slots = _fn("mint_slots_full", {"ACTIVE_STATUSES": _ACTIVE})
        poison = "btc-updown-15m-1790177400"
        held = "btc-updown-15m-1790178300"
        nxt = "btc-updown-15m-1790179200"
        state = {
            "intents": {
                poison: {
                    "status": "failed",
                    "mint_attempts": 4,
                    "last_fail_ts": _DIAG_NOW - 10_000.0,
                    "start_ts": _WIN_1630,
                    "end_ts": _WIN_1645,
                },
                held: {
                    "status": "confirmed",
                    "mint_attempts": 1,
                    "start_ts": _WIN_1645,
                    "end_ts": _WIN_1700,
                },
            }
        }
        cfg = {
            "one_entry_per_market": True,
            "mint_fail_cooldown_s": 30.0,
            "mint_max_attempts": 8,
            "max_open_sets": 2,
        }
        self.assertFalse(already(state, poison, cfg, _DIAG_NOW))
        markets = [
            _mint_market(start_ts=_WIN_1630, condition_id=poison),
            _mint_market(start_ts=_WIN_1645, condition_id=held),
            _mint_market(start_ts=_WIN_1700, condition_id=nxt),
        ]
        floor = held_forward_floor(state, _DIAG_NOW, _ACTIVE)
        self.assertEqual(floor, _WIN_1645 + 900.0)
        pick, status = select_mint_candidate(
            markets,
            is_blocked=lambda cid: already(state, cid, cfg, _DIAG_NOW),
            slots_full=lambda market: slots(state, cfg, _DIAG_NOW, float(market.start_ts)),
            min_start_ts=floor,
            fail_attempts=lambda cid: int(
                (state["intents"].get(cid) or {}).get("mint_attempts") or 0
            )
            if (state["intents"].get(cid) or {}).get("status") == "failed"
            else 0,
        )
        self.assertEqual(status, "pick")
        self.assertEqual(pick.condition_id, nxt)
        self.assertGreaterEqual(pick.start_ts, _WIN_1645 + 900.0)

    def test_exhausted_condition_yields_the_next_slug_immediately(self):
        from buy.mint_loops import select_mint_candidate

        already = _fn("already_minted", {"ACTIVE_STATUSES": _ACTIVE})
        poison = "btc-updown-15m-1790177400"
        nxt = "btc-updown-15m-1790179200"
        state = {
            "intents": {
                poison: {
                    "status": "failed",
                    "mint_attempts": 3,
                    "last_fail_ts": _DIAG_NOW - 1.0,
                    "start_ts": _WIN_1630,
                    "end_ts": _WIN_1645,
                }
            }
        }
        cfg = {
            "one_entry_per_market": True,
            "mint_fail_cooldown_s": 30.0,
            "mint_max_attempts": 3,
            "max_open_sets": 2,
        }
        self.assertTrue(already(state, poison, cfg, _DIAG_NOW))
        markets = [
            _mint_market(start_ts=_WIN_1630, condition_id=poison),
            _mint_market(start_ts=_WIN_1700, condition_id=nxt),
        ]
        pick, status = select_mint_candidate(
            markets,
            is_blocked=lambda cid: already(state, cid, cfg, _DIAG_NOW),
            slots_full=lambda market: False,
        )
        self.assertEqual(status, "pick")
        self.assertEqual(pick.condition_id, nxt)

    def test_cycle_logs_mint_attempt_for_the_selected_slug(self):
        src = MINT.read_text()
        cycle = src[src.find("def run_mint_cycle") : src.find("\ndef _reload_cfg")]
        self.assertLess(cycle.find("select_mint_candidate("), cycle.find('"mint_attempt"'))
        self.assertIn("slug=pick.slug", cycle)


class MintFailErrorMsgTests(unittest.TestCase):
    def test_errorMsg_threaded_into_fail_state_and_log(self):
        detail = _fn("relayer_error_detail")
        record = {
            "state": "STATE_FAILED",
            "errorMsg": "relay hub: internal transaction failure",
            "transactionHash": "0xabc123",
        }
        msg, txh = detail(record)
        self.assertEqual(msg, "relay hub: internal transaction failure")
        self.assertEqual(txh, "0xabc123")

        mark = _fn("mark_intent_failed")
        intent = {"status": "pending", "mint_attempts": 1, "slug": _INCIDENT_CID}
        now = 2_000_000.0
        mark(intent, now, error_msg=msg, transaction_hash=txh)
        self.assertEqual(intent["status"], "failed")
        self.assertEqual(intent["errorMsg"], msg)
        self.assertEqual(intent["error"], msg)
        self.assertEqual(intent["last_fail_ts"], now)
        self.assertEqual(intent["transaction_hash"], txh)

        src = MINT.read_text()
        recon = src[src.find("def reconcile_intents") : src.find("\ndef acquire_lock")]
        self.assertIn("relayer_error_detail", recon)
        self.assertIn("mark_intent_failed", recon)
        self.assertIn('"mint_failed"', recon)
        self.assertIn("errorMsg=", recon)
        cycle = src[src.find("def run_mint_cycle") : src.find("\ndef _reload_cfg")]
        self.assertIn("mark_intent_failed", cycle)
        self.assertIn("last_fail_ts", cycle)
        self.assertIn("mint_attempts", cycle)


class DeployUnitsTests(unittest.TestCase):
    def test_live_units_are_mint_and_pathlog(self):
        live = {p.name for p in DEPLOY.glob("*.service")}
        self.assertEqual(
            live,
            {
                "polymintbot.service",
                "polypathlog.service",
                "polyrecorder.service",
                "polyarchive.service",
                "polyupload.service",
                "polyscrapbid.service",
            },
        )
        self.assertFalse((DEPLOY / "polylockbot.service").exists())
        scrap = (DEPLOY / "polyscrapbid.service").read_text(encoding="utf-8")
        self.assertIn(".env.complement", scrap)
        self.assertNotIn("EnvironmentFile=/home/ntemusejoel/poly-money-maker/.env\n", scrap)
        self.assertIn("scrapbidder.py", scrap)

    def test_buybot_sources_and_units_are_gone(self):
        for name in (
            "buybot.py",
            "buybot5m.py",
            "buybothourly.py",
            "complementbot.py",
        ):
            self.assertFalse((ROOT / name).exists(), name)
        self.assertFalse((ROOT / "archive").exists())
        self.assertFalse((DEPLOY / "polybuybot.service").exists())
        self.assertFalse((DEPLOY / "polybuybot5m.service").exists())
        self.assertFalse((DEPLOY / "polybuybothourly.service").exists())
        self.assertFalse((DEPLOY / "polycomplement.service").exists())
        self.assertFalse((DEPLOY / "polydangerzone.service").exists())
        self.assertFalse((DEPLOY / "polylockbot.service").exists())
        for name in (
            "lockbot.py",
            "lockbot_summary.py",
            "lockbot.example.json",
        ):
            self.assertFalse((ROOT / name).exists(), name)

    def test_buy_helpers_are_mint_and_pathlog_only(self):
        self.assertEqual(
            {p.name for p in BUY.glob("*.py")},
            {
                "__init__.py",
                "book.py",
                "chain.py",
                "contracts.py",
                "log_archive.py",
                "market.py",
                "mint_sell.py",
                "mint_gas.py",
                "mint_loops.py",
                "mint_redeem.py",
                "mint_sequence.py",
                "state_writer.py",
                "state_prune.py",
                "oracle_log.py",
                "clob_book_ws.py",
                "price_tape.py",
                "shadow_early_scrap.py",
                "sister_bid.py",
                "sister_topup.py",
                "whatsapp_notify.py",
                "fivemin.py",
                "fivemin_books.py",
                "fivemin_tape.py",
                "binance_trades.py",
                "presign.py",
                "protocol.py",
                "hotpath.py",
                "feed_process.py",
                "feed_worker.py",
            },
        )
        market_src = (BUY / "market.py").read_text()
        self.assertNotIn("def entry_seconds_left", market_src)
        self.assertNotIn("def market_is_known_for_buy", market_src)
        self.assertNotIn("def discovery_allows_buy_look", market_src)

    def test_manage_sells_is_noop_when_disabled(self):
        manage = _fn("manage_sells")
        state = {"intents": {"x": {"status": "confirmed", "end_ts": 9_999_999}}}
        manage({"sell_enabled": False}, state, object())
        self.assertNotIn("sold_leg", state["intents"]["x"])

    def test_mintbot_sell_uses_share_leg_sized_bids_and_latch(self):
        src = MINT.read_text()
        self.assertIn("parse_sell_fill_shares", src)
        self.assertIn("inventory_latch", src)
        self.assertIn("best_bid_with_min_size", src)
        self.assertIn("persist_ready", src)
        self.assertIn("loser_persist_ready", src)
        self.assertIn("winner_cashout_leg", src)
        self.assertIn("winner_cheap_decision", src)
        self.assertIn("winner_sell_limit", src)
        self.assertIn("sell_winner_cheap_denied", src)
        self.assertIn("sell_winner_cheap_allowed", src)
        self.assertIn("sell_winner_limit_clamped", src)
        self.assertIn("sell_fire_decision", src)
        self.assertIn("sell_cancel_out_of_range", src)
        self.assertIn("last_status=intent.get(\"sell_last_status\")", src)
        self.assertIn("effective_loser_persist_s", src)
        self.assertIn("loser_scrap_persist_s", src)
        self.assertIn("loser_blind_fak_due", src)
        self.assertIn("scrap_rest_action", src)
        buy_fn = src[src.find("def _fak_buy") : src.find("\ndef _sell_inventory")]
        self.assertIn("side=BUY", buy_fn)
        self.assertIn("OrderType.FAK", buy_fn)
        self.assertNotIn("side=BUY", src.replace(buy_fn, "", 1))
        self.assertIn("sell_window_open", src)
        self.assertIn("sell_persist_effective", src)
        self.assertIn("sell_persist_last_min_s", src)
        self.assertIn("sell_persist_last_min_window_s", src)
        self.assertIn("bid_fill_depth", src)
        self.assertIn("sell_book_depth", src)
        self.assertIn("_fetch_book", src)
        self.assertNotIn("def _fetch_sized_bid", src)
        mint_sell_src = (BUY / "mint_sell.py").read_text()
        self.assertIn("def empty_fak_status", mint_sell_src)
        self.assertIn("def loser_persist_ready", mint_sell_src)
        self.assertIn("def loser_empty_keep_qualify", mint_sell_src)
        self.assertIn("def effective_loser_persist_s", mint_sell_src)
        self.assertIn("def loser_scrap_persist_s", mint_sell_src)
        self.assertNotIn("late_skip", mint_sell_src)
        self.assertNotIn("skip_ttm_s", mint_sell_src)
        self.assertNotIn("sell_persist_skip_ttm_s", mint_sell_src)
        self.assertNotIn("late_skip", src)
        self.assertNotIn("skip_ttm_s", src)
        self.assertNotIn("sell_persist_skip_ttm_s", src)
        self.assertIn("def loser_blind_fak_due", mint_sell_src)
        self.assertIn("def scrap_rest_action", mint_sell_src)
        self.assertIn("def sell_fire_decision", mint_sell_src)
        self.assertIn("def late_oracle_scrap_ok", mint_sell_src)
        self.assertIn("def late_oracle_edge_persist", mint_sell_src)
        self.assertIn("def advance_oracle_edge_arm", mint_sell_src)
        self.assertIn("def winner_sell_limit", mint_sell_src)
        self.assertIn("def dump_fast_retry_eligible", mint_sell_src)
        self.assertIn("def dump_retry_ladder_limits", mint_sell_src)
        self.assertIn("empty_keep_arm", mint_sell_src)
        manage = src[src.find("def manage_sells") : src.find("\ndef _claim_mint_intent")]
        self.assertIn("persist_s=loser_persist_s", manage)
        self.assertIn("fak_px=fak_px", manage)
        self.assertIn("_place_scrap_rest", manage)
        self.assertIn("scrap_rest_px(", manage)
        self.assertNotIn("rest_px=rest_px,", manage)
        self.assertIn("loser_blind_fak_due", manage)
        self.assertIn("persist_s=dump_persist_s", manage)
        self.assertIn("sell_fire_decision", manage)
        self.assertIn("late_oracle_scrap_ok", manage)
        self.assertIn("sell_loser_oracle_block", manage)
        self.assertIn("_apply_sell_fire_cancel", manage)
        self.assertIn("loser_empty_keep_qualify", manage)
        self.assertIn("empty_keep_arm", manage)
        self.assertIn("sell_loser_leg", manage)
        self.assertNotIn("book_empty=up_bid is None or dn_bid is None", manage)
        self.assertIn("_fire_loser_scrap", manage)
        self.assertIn("sell_scrap_sweep_enabled", manage)
        fire = src[src.find("def _fire_loser_scrap") : src.find("\ndef _run_dump_fak_with_refire")]
        self.assertIn('depth_path="loser"', fire)
        self.assertIn('path="loser"', fire)
        self.assertIn("sell_scrap_sweep", fire)
        self.assertIn('depth_path="winner_cheap" if cheap_on else None', manage)
        self.assertIn("_run_dump_fak_with_refire", manage)
        self.assertIn('phase="ready"', manage)
        self.assertIn('depth_path="dump"', src)
        self.assertIn('depth_path="dump_refire"', src)
        self.assertNotIn("depth_at_limit >", src)
        self.assertNotIn("depth_at_limit <", src)
        self.assertNotIn("persist_s=persist_s", manage.split("loser_persist_ready")[1][:400])
        self.assertNotIn(
            'for key in ("takingAmount", "makingAmount"',
            src,
        )
        self.assertNotIn("if bal + 1e-9 < tol:", src)

    def test_sell_fire_cancel_resets_or_keeps_arm(self):
        events: list = []
        fn = _fn(
            "_apply_sell_fire_cancel",
            {
                "Optional": __import__("typing").Optional,
                "log_event": lambda event, **kwargs: events.append((event, kwargs)),
            },
        )
        loser = {"slug": "x", "sell_loser_armed_at": 10.0, "sell_loser_leg": "dn"}
        fn(
            loser,
            path="loser",
            action="cancel_reset",
            reason="loser_above_threshold",
            bid=0.04,
            cid="c",
        )
        self.assertIsNone(loser["sell_loser_armed_at"])
        self.assertIsNone(loser["sell_loser_leg"])
        self.assertEqual(events[-1][0], "sell_cancel_out_of_range")
        self.assertEqual(events[-1][1]["reason"], "loser_above_threshold")
        self.assertEqual(events[-1][1]["path"], "loser")

        keep = {"slug": "x", "sell_loser_armed_at": 10.0, "sell_loser_leg": "dn"}
        fn(
            keep,
            path="loser",
            action="cancel_keep_arm",
            reason="empty_book",
            bid=None,
            cid="c",
        )
        self.assertEqual(keep["sell_loser_armed_at"], 10.0)
        self.assertEqual(keep["sell_loser_leg"], "dn")

        dump = {"sell_dump_armed_at": 11.0}
        fn(
            dump,
            path="dump",
            action="cancel_reset",
            reason="dump_at_or_above_below",
            bid=0.81,
            cid="c",
        )
        self.assertIsNone(dump["sell_dump_armed_at"])

        winner = {"sell_winner_armed_at": 12.0}
        fn(
            winner,
            path="winner",
            action="cancel_reset",
            reason="winner_below_min",
            bid=0.97,
            cid="c",
        )
        self.assertIsNone(winner["sell_winner_armed_at"])

    def test_dump_refire_first_success_keeps_single_live_bid_attempt(self):
        calls: list[dict] = []
        fn = _fn(
            "_run_dump_fak_with_refire",
            {
                "_run_fak_ladder": lambda *_args, **kwargs: (
                    calls.append(
                        {"limits": list(_args[2]), "depth_bids": kwargs.get("depth_bids")}
                    )
                    or (5.0, "matched", 0.22)
                ),
                "_fetch_book": lambda *_args, **_kwargs: (None, 0.0, []),
                "_io_unlocked": nullcontext,
                "dump_fast_retry_eligible": lambda **_kwargs: True,
                "dump_retry_ladder_limits": lambda *_args, **_kwargs: [],
                "log_event": lambda *_args, **_kwargs: None,
            },
        )
        sold, status, px, attempts, last_bid = fn(
            token_id="tok",
            size=5.0,
            initial_bid=0.22,
            initial_bids=[{"price": "0.22", "size": "10"}],
            held="dn",
            slug="bag",
            condition_id="cid",
            ttm_s=30.0,
            floor=0.02,
            min_bid_size=1.0,
            retries=3,
            ladder_step=0.04,
            ladder_rungs=4,
            dry_run=False,
            tol=0.01,
        )
        self.assertEqual(sold, 5.0)
        self.assertEqual(status, "matched")
        self.assertEqual(px, 0.22)
        self.assertEqual(attempts, 1)
        self.assertEqual(last_bid, 0.22)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["limits"], [0.22])

    def test_dump_refire_after_first_fail_rechecks_and_retries(self):
        calls: list[dict] = []
        books = iter(
            [
                (0.11, 5.0, [{"price": "0.11", "size": "5"}]),
            ]
        )
        outcomes = iter(
            [
                (0.0, "error:no orders found to match with FAK order", 0.22),
                (0.0, "error:timeout", 0.11),
            ]
        )
        fn = _fn(
            "_run_dump_fak_with_refire",
            {
                "_run_fak_ladder": lambda *_args, **_kwargs: (
                    calls.append({"limits": list(_args[2])}) or next(outcomes)
                ),
                "_fetch_book": lambda *_args, **_kwargs: next(books),
                "_io_unlocked": nullcontext,
                "dump_fast_retry_eligible": lambda sold, status, tol: sold < tol
                and "no orders found" in str(status),
                "dump_retry_ladder_limits": lambda bid, **_kwargs: [round(float(bid), 4)],
                "log_event": lambda *_args, **_kwargs: None,
            },
        )
        sold, status, px, attempts, last_bid = fn(
            token_id="tok",
            size=5.0,
            initial_bid=0.22,
            initial_bids=[{"price": "0.22", "size": "10"}],
            held="dn",
            slug="bag",
            condition_id="cid",
            ttm_s=30.0,
            floor=0.02,
            min_bid_size=1.0,
            retries=3,
            ladder_step=0.04,
            ladder_rungs=4,
            dry_run=False,
            tol=0.01,
        )
        self.assertEqual(sold, 0.0)
        self.assertEqual(status, "error:timeout")
        self.assertEqual(px, 0.11)
        self.assertEqual(attempts, 2)
        self.assertEqual(last_bid, 0.11)
        self.assertEqual(calls[0]["limits"], [0.22])
        self.assertEqual(calls[1]["limits"], [0.11])

    def test_dump_refire_first_fail_then_ladder_fills(self):
        calls: list[dict] = []
        outcomes = iter(
            [
                (0.0, "killed", 0.22),
                (5.0, "matched", 0.03),
            ]
        )
        fn = _fn(
            "_run_dump_fak_with_refire",
            {
                "_run_fak_ladder": lambda *_args, **_kwargs: (
                    calls.append({"limits": list(_args[2])}) or next(outcomes)
                ),
                "_fetch_book": lambda *_args, **_kwargs: (
                    0.11, 5.0, [{"price": "0.11", "size": "5"}]
                ),
                "_io_unlocked": nullcontext,
                "dump_fast_retry_eligible": lambda sold, status, tol: sold < tol
                and str(status).lower() in {"killed", "cancelled"},
                "dump_retry_ladder_limits": lambda bid, **_kwargs: [bid, 0.07, 0.03],
                "log_event": lambda *_args, **_kwargs: None,
            },
        )
        sold, status, px, attempts, last_bid = fn(
            token_id="tok",
            size=5.0,
            initial_bid=0.22,
            initial_bids=[{"price": "0.22", "size": "10"}],
            held="dn",
            slug="bag",
            condition_id="cid",
            ttm_s=30.0,
            floor=0.02,
            min_bid_size=1.0,
            retries=3,
            ladder_step=0.04,
            ladder_rungs=4,
            dry_run=False,
            tol=0.01,
        )
        self.assertEqual(sold, 5.0)
        self.assertEqual(status, "matched")
        self.assertEqual(px, 0.03)
        self.assertEqual(attempts, 2)
        self.assertEqual(last_bid, 0.11)
        self.assertEqual(calls[0]["limits"], [0.22])
        self.assertEqual(calls[1]["limits"], [0.11])
        self.assertNotIn(0.07, calls[1]["limits"])
        self.assertNotIn(0.03, calls[1]["limits"])

    def test_dump_refire_prices_each_retry_off_a_fresh_book(self):
        calls: list[dict] = []
        books = iter(
            [
                (0.34, 8.0, [{"price": "0.34", "size": "8"}]),
                (0.09, 8.0, [{"price": "0.09", "size": "8"}]),
            ]
        )
        fn = _fn(
            "_run_dump_fak_with_refire",
            {
                "_run_fak_ladder": lambda *_args, **kwargs: (
                    calls.append(
                        {
                            "limits": list(_args[2]),
                            "depth_path": kwargs.get("depth_path"),
                            "depth_bids": kwargs.get("depth_bids"),
                        }
                    )
                    or (0.0, "error:no orders found to match with FAK order", _args[2][0])
                ),
                "_fetch_book": lambda *_args, **_kwargs: next(books),
                "_io_unlocked": nullcontext,
                "dump_fast_retry_eligible": lambda **_kwargs: True,
                "log_event": lambda *_args, **_kwargs: None,
            },
        )
        sold, _status, px, attempts, last_bid = fn(
            token_id="tok",
            size=107.0,
            initial_bid=0.38,
            initial_bids=[],
            held="up",
            slug="btc-updown-15m-1791412200",
            condition_id="cid",
            ttm_s=24.975,
            floor=0.01,
            min_bid_size=1.0,
            retries=2,
            ladder_step=0.04,
            ladder_rungs=4,
            dry_run=False,
            tol=0.01,
        )
        self.assertEqual(sold, 0.0)
        self.assertEqual(attempts, 3)
        self.assertEqual(last_bid, 0.09)
        self.assertEqual(px, 0.09)
        self.assertEqual(
            [row["limits"] for row in calls],
            [[0.38], [0.34], [0.09]],
        )
        posted = [limit for row in calls for limit in row["limits"]]
        for stale in (0.30, 0.26, 0.22, 0.05, 0.01):
            self.assertNotIn(stale, posted)
        self.assertEqual(calls[1]["depth_path"], "dump_refire")
        self.assertEqual(calls[1]["depth_bids"], [{"price": "0.34", "size": "8"}])
        self.assertEqual(calls[2]["depth_bids"], [{"price": "0.09", "size": "8"}])
        src = MINT.read_text()
        refire = src[
            src.find("def _run_dump_fak_with_refire") : src.find("\ndef _sell_kept_after_dump")
        ]
        self.assertNotIn("dump_retry_ladder_limits", refire)
        self.assertNotIn("time.sleep", refire)

    def test_dump_refire_rereads_an_empty_book_until_the_cap(self):
        calls: list[dict] = []
        events: list[tuple[str, dict]] = []
        fn = _fn(
            "_run_dump_fak_with_refire",
            {
                "_run_fak_ladder": lambda *_args, **_kwargs: (
                    calls.append({"limits": list(_args[2])})
                    or (0.0, "error:no orders found to match with FAK order", 0.22)
                ),
                "_fetch_book": lambda *_args, **_kwargs: (None, 0.0, []),
                "_io_unlocked": nullcontext,
                "dump_fast_retry_eligible": lambda **_kwargs: True,
                "dump_retry_ladder_limits": lambda *_args, **_kwargs: [0.11, 0.07],
                "log_event": lambda event, **kwargs: events.append((event, kwargs)),
            },
        )
        sold, status, px, attempts, last_bid = fn(
            token_id="tok",
            size=5.0,
            initial_bid=0.22,
            initial_bids=[{"price": "0.22", "size": "10"}],
            held="dn",
            slug="bag",
            condition_id="cid",
            ttm_s=30.0,
            floor=0.02,
            min_bid_size=1.0,
            retries=3,
            ladder_step=0.04,
            ladder_rungs=4,
            dry_run=False,
            tol=0.01,
        )
        self.assertEqual(sold, 0.0)
        self.assertEqual(status, "error:no orders found to match with FAK order")
        self.assertEqual(px, 0.22)
        self.assertEqual(attempts, 1)
        self.assertEqual(last_bid, 0.22)
        self.assertEqual(len(calls), 1)
        self.assertEqual(events[-1][0], "sell_dump_fast_refire_stop")
        self.assertEqual(events[-1][1]["reason"], "retry_cap")
        self.assertEqual(events[-1][1]["retry"], 3)

    def test_refire_cap_zero_means_until_sold(self):
        from buy.mint_sell import dump_refire_cap

        self.assertIsNone(dump_refire_cap(0))
        self.assertIsNone(dump_refire_cap(None))
        self.assertIsNone(dump_refire_cap(""))
        self.assertEqual(dump_refire_cap(40), 40)
        self.assertEqual(dump_refire_cap("2"), 2)

    def test_uncapped_refire_sells_through_an_empty_book(self):
        calls, events, sold, status, px, attempts, last_bid = self._refire(
            iter(
                [
                    (0.0, "error:no orders found to match with FAK order", 0.59),
                    (100.0, "matched", 0.18),
                ]
            ),
            [
                (None, 0.0, []),
                (0.18, 40.0, [{"price": "0.18", "size": "40"}]),
            ],
            retries=0,
            end_ts=10_000_000_000.0,
            initial_bid=0.59,
            initial_bids=[{"price": "0.59", "size": "20"}],
        )
        self.assertEqual(sold, 100.0)
        self.assertEqual(status, "matched")
        self.assertEqual(px, 0.18)
        self.assertEqual(attempts, 2)
        self.assertEqual(last_bid, 0.18)
        self.assertEqual([row["limits"] for row in calls], [[0.59], [0.18]])
        self.assertFalse(
            any(event == "sell_dump_fast_refire_stop" for event, _payload in events)
        )

    def test_uncapped_refire_stops_when_the_window_ends(self):
        fetches = {"n": 0}

        def book(*_args, **_kwargs):
            fetches["n"] += 1
            return (None, 0.0, [])

        def now():
            return 50.0 if fetches["n"] == 0 else 200.0

        calls, events, sold, _status, _px, attempts, _bid = self._refire(
            iter([(0.0, "error:no orders found to match with FAK order", 0.59)]),
            [],
            retries=None,
            end_ts=100.0,
            initial_bid=0.59,
            _book=book,
            _now=now,
        )
        self.assertEqual(sold, 0.0)
        self.assertEqual(attempts, 1)
        self.assertEqual(fetches["n"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(events[-1][0], "sell_dump_fast_refire_stop")
        self.assertEqual(events[-1][1]["reason"], "window_end")

    def _refire(self, outcomes, books, **kwargs):
        calls: list[dict] = []
        events: list[tuple[str, dict]] = []
        book_iter = iter(books)
        fetch_book = kwargs.pop("_book", None)
        now = kwargs.pop("_now", None)
        if fetch_book is None:
            def fetch_book(*_args, **_kwargs):
                return next(book_iter)

        def ladder(*args, **_kwargs):
            calls.append({"limits": list(args[2]), "size": args[1]})
            return next(outcomes)

        extras = {
            "_run_fak_ladder": ladder,
            "_fetch_book": fetch_book,
            "_io_unlocked": nullcontext,
            "dump_fast_retry_eligible": dump_fast_retry_eligible,
            "log_event": lambda event, **payload: events.append((event, payload)),
        }
        if now is not None:
            extras["time"] = SimpleNamespace(time=now)
        fn = _fn("_run_dump_fak_with_refire", extras)
        base = dict(
            token_id="tok",
            size=100.0,
            initial_bid=0.72,
            initial_bids=[{"price": "0.72", "size": "60.67"}],
            held="up",
            slug="btc-updown-15m-1791506700",
            condition_id="cid",
            ttm_s=40.0,
            floor=0.01,
            min_bid_size=1.0,
            retries=2,
            ladder_step=0.04,
            ladder_rungs=4,
            dry_run=False,
            tol=0.01,
        )
        base.update(kwargs)
        sold, status, px, attempts, last_bid = fn(**base)
        return calls, events, sold, status, px, attempts, last_bid

    def test_partial_fill_refires_immediately_at_the_fresh_bid(self):
        """01:45 IST: 9.4 of 100 at 72¢ must not wait for the next sell pass."""
        calls, events, sold, status, px, attempts, last_bid = self._refire(
            iter(
                [
                    (9.4, "matched", 0.72),
                    (90.6, "matched", 0.62),
                ]
            ),
            [(0.62, 90.0, [{"price": "0.62", "size": "90"}])],
        )
        self.assertAlmostEqual(sold, 100.0)
        self.assertEqual(status, "matched")
        self.assertEqual(px, 0.62)
        self.assertEqual(attempts, 2)
        self.assertEqual(last_bid, 0.62)
        self.assertEqual([row["limits"] for row in calls], [[0.72], [0.62]])
        self.assertAlmostEqual(calls[1]["size"], 90.6)
        attempt = [payload for event, payload in events if event == "sell_dump_fast_refire_attempt"]
        self.assertEqual(len(attempt), 1)
        self.assertAlmostEqual(attempt[0]["sold"], 9.4)
        self.assertEqual(attempt[0]["bid"], 0.62)
        self.assertNotIn(0.68, calls[1]["limits"])

    def test_zero_fill_still_refires_only_when_the_miss_is_retryable(self):
        calls, events, sold, _status, _px, attempts, last_bid = self._refire(
            iter(
                [
                    (0.0, "error:no orders found to match with FAK order", 0.72),
                    (0.0, "error:timeout", 0.62),
                ]
            ),
            [(0.62, 40.0, [{"price": "0.62", "size": "40"}])],
        )
        self.assertEqual(sold, 0.0)
        self.assertEqual(attempts, 2)
        self.assertEqual(last_bid, 0.62)
        self.assertEqual([row["limits"] for row in calls], [[0.72], [0.62]])
        self.assertAlmostEqual(events[-1][1]["sold"], 0.0)
        self.assertEqual(events[-1][0], "sell_dump_fast_refire_stop")
        self.assertEqual(events[-1][1]["reason"], "non_retryable_status")

        quiet, _events, quiet_sold, _st, _px2, quiet_attempts, quiet_bid = self._refire(
            iter([(0.0, "error:timeout", 0.72)]),
            [(0.62, 40.0, [])],
        )
        self.assertEqual([row["limits"] for row in quiet], [[0.72]])
        self.assertEqual(quiet_sold, 0.0)
        self.assertEqual(quiet_attempts, 1)
        self.assertEqual(quiet_bid, 0.72)

    def test_full_fill_does_not_refire(self):
        calls, events, sold, status, px, attempts, last_bid = self._refire(
            iter([(100.0, "matched", 0.72)]),
            [(0.01, 1.0, [{"price": "0.01", "size": "1"}])],
        )
        self.assertEqual(sold, 100.0)
        self.assertEqual(status, "matched")
        self.assertEqual(px, 0.72)
        self.assertEqual(attempts, 1)
        self.assertEqual(last_bid, 0.72)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [event for event, _payload in events if event == "sell_dump_fast_refire_attempt"],
            [],
        )

    def test_concurrent_loops_do_not_skip_mint_or_change_persist(self):
        src = MINT.read_text()
        defaults = _assign("DEFAULTS")
        example = json.loads(MINT_EXAMPLE.read_text())
        self.assertEqual(defaults["sell_persist_s"], 5.0)
        self.assertEqual(defaults["sell_persist_last_min_s"], 2.0)
        self.assertEqual(defaults["sell_persist_last_min_window_s"], 60.0)
        self.assertEqual(defaults["sell_threshold"], 0.02)
        self.assertEqual(defaults["sell_fak_px"], 0.02)
        self.assertIs(defaults["sell_persist_skip_when_sized"], False)
        self.assertEqual(example["sell_persist_s"], 5.0)
        self.assertEqual(example["sell_persist_last_min_s"], 2.0)
        self.assertEqual(example["sell_persist_last_min_window_s"], 60.0)
        self.assertEqual(example["sell_threshold"], 0.02)
        self.assertEqual(example["sell_fak_px"], 0.02)
        self.assertIs(example["sell_persist_skip_when_sized"], False)
        self.assertEqual(defaults["sell_dump_persist_s"], 2.0)
        self.assertEqual(example["sell_dump_persist_s"], 2.0)
        self.assertEqual(defaults["sell_dump_fak_retries"], 0)
        self.assertEqual(example["sell_dump_fak_retries"], 0)
        self.assertEqual(defaults["sell_dump_ladder_step"], 0.04)
        self.assertEqual(example["sell_dump_ladder_step"], 0.04)
        self.assertEqual(defaults["sell_dump_ladder_rungs"], 4)
        self.assertEqual(example["sell_dump_ladder_rungs"], 4)
        self.assertEqual(defaults["sell_dump_max_ttm_s"], 0.0)
        self.assertEqual(example["sell_dump_max_ttm_s"], 240)
        self.assertEqual(defaults["sell_scrap_max_ttm_s"], 0.0)
        self.assertEqual(example["sell_scrap_max_ttm_s"], 600)
        self.assertNotIn("sell_dump_if_sister_miss_s", defaults)
        self.assertNotIn("sell_dump_if_sister_miss_s", example)
        self.assertNotIn("sell_dump_sister_miss", src)
        self.assertNotIn("positions_scrapbid.json", src)
        self.assertNotIn("sister_hedge_dump_due", src)
        self.assertIn("sell_dump_leg", src)
        self.assertEqual(defaults["sell_late_window_s"], 0.0)
        self.assertEqual(example["sell_late_window_s"], 0.0)
        self.assertIs(defaults["oracle_log_enabled"], True)
        self.assertIs(example["oracle_log_enabled"], True)
        for blob in (defaults, example):
            self.assertEqual(blob["sell_oracle_edge_per_ttm"], 0.0)
            self.assertEqual(blob["sell_oracle_edge_persist_s"], 3.0)
            self.assertEqual(blob["sell_oracle_stale_s"], 0.0)
            self.assertEqual(blob["sell_oracle_edge_floor_usd"], 0.0)
        self.assertEqual(defaults["poll_s"], 5.0)
        self.assertEqual(defaults["sell_armed_poll_s"], 2.0)
        self.assertGreaterEqual(float(defaults["poll_s"]), 2.0)
        self.assertLess(float(defaults["sell_armed_poll_s"]), 2.0 + 1e-12)

        sell = src[src.find("def run_sell_cycle") : src.find("\ndef run_mint_cycle")]
        mint = src[src.find("def run_mint_cycle") : src.find("\ndef _reload_cfg")]
        self.assertIn("manage_sells", sell)
        self.assertNotIn("gateway.discover", sell)
        self.assertNotIn("submit_mint_batch", sell)
        self.assertNotIn("manage_sells", mint)
        self.assertNotIn("skip_mint_discovery_when_armed_and_capped", mint)
        self.assertNotIn('return "sell_armed"', mint)
        self.assertIn("gateway.discover", mint)
        self.assertIn("_claim_mint_intent", mint)
        self.assertIn("skip_confirmed_inventory", src)
        self.assertIn("_fetch_books", src)
        self.assertIn("ThreadPoolExecutor", src)
        self.assertIn("_io_unlocked", src)
        main = src[src.find("def main") :]
        self.assertIn("start_mint_sell_loops", main)
        self.assertIn("cycle_sleep_s", main)
        self.assertIn("mint_cycle_sleep_s", main)
        self.assertIn("sell_armed_poll_s", src)
        self.assertIn("skip_mint_discovery_for_sell", src)
        self.assertNotIn("sell_hot_poll_s", src)
        self.assertNotIn("def run_cycle", src)
        validate = src[src.find("def validate_strategy") : src.find("def eligible_markets")]
        self.assertIn("sell_armed_poll_s", validate)
        self.assertIn("poll_s must be >= 1", validate)

    def test_loser_sweep_posts_one_live_bid_fak_and_leaves_a_remainder(self):
        from buy.mint_sell import loser_scrap_post, sell_fill_vwap

        events: list = []
        fak_calls: list = []
        ladder_calls: list = []
        balances = {"n": 0}

        def _fak(token_id, size, price, dry_run, capture=None, decision_at=None):
            fak_calls.append((size, price))
            result = {
                "status": "matched",
                "makingAmount": "20.0",
                "takingAmount": "0.40",
            }
            if capture is not None:
                capture.append(result)
            return 20.0, "matched"

        def _inventory(*_args, **_kwargs):
            balances["n"] += 1
            return 30.0, "has_inventory"

        fn = _fn(
            "_fire_loser_scrap",
            {
                "loser_scrap_post": loser_scrap_post,
                "sell_fill_vwap": sell_fill_vwap,
                "log_event": lambda event, **kwargs: events.append((event, kwargs)),
                "console": type("C", (), {"print": staticmethod(lambda *_a, **_k: None)})(),
                "_log_sell_book_depth": lambda **kwargs: events.append(
                    ("sell_book_depth", kwargs)
                ),
                "_fak_sell": _fak,
                "_sell_fak_with_fallback": lambda token, size, price, dry, capture=None, **_k: _fak(
                    token, size, price, dry, capture
                ),
                "_run_fak_ladder": lambda *a, **k: ladder_calls.append((a, k)) or (0, "no", None),
                "_sell_inventory": _inventory,
            },
        )
        intent: dict = {}
        sold, status, px, flat = fn(
            token_id="tok",
            size=50.0,
            floor=0.01,
            threshold=0.03,
            loser_bid=0.03,
            fak_px=0.03,
            depth_at_limit=8.0,
            sweep=True,
            dry_run=False,
            tol=0.01,
            bids=[{"price": "0.03", "size": "8"}],
            slug="btc",
            leg="up",
            ttm_s=40.0,
            condition_id="cid",
            chain=object(),
            ctf="ctf",
            funder_cs="0x",
            intent=intent,
            shares=50.0,
        )
        self.assertEqual(fak_calls, [(50.0, 0.03)])
        self.assertEqual(ladder_calls, [])
        self.assertEqual(sold, 20.0)
        self.assertEqual(status, "matched")
        self.assertEqual(px, 0.03)
        self.assertFalse(flat)
        self.assertEqual(balances["n"], 1)
        depth = [payload for name, payload in events if name == "sell_book_depth"]
        self.assertEqual(len(depth), 1)
        self.assertEqual(depth[0]["limit"], 0.03)
        self.assertEqual(depth[0]["our_size"], 50.0)
        self.assertEqual(depth[0]["path"], "loser")
        self.assertEqual(depth[0]["phase"], "fak")
        sweep = [payload for name, payload in events if name == "sell_scrap_sweep"]
        self.assertEqual(len(sweep), 1)
        self.assertEqual(sweep[0]["size"], 20.0)
        self.assertEqual(sweep[0]["avg_px"], 0.02)
        self.assertEqual(sweep[0]["offered"], 50.0)

        def _fak_full(token_id, size, price, dry_run, capture=None, decision_at=None):
            fak_calls.append((size, price))
            result = {"status": "matched", "makingAmount": str(size), "takingAmount": "0.30"}
            if capture is not None:
                capture.append(result)
            return size, "matched"

        def _flat(*_args, **_kwargs):
            return 0.0, "already_flat"

        fn2 = _fn(
            "_fire_loser_scrap",
            {
                "loser_scrap_post": loser_scrap_post,
                "sell_fill_vwap": sell_fill_vwap,
                "log_event": lambda event, **kwargs: events.append((event, kwargs)),
                "console": type("C", (), {"print": staticmethod(lambda *_a, **_k: None)})(),
                "_log_sell_book_depth": lambda **kwargs: events.append(
                    ("sell_book_depth", kwargs)
                ),
                "_fak_sell": _fak_full,
                "_sell_fak_with_fallback": lambda token, size, price, dry, capture=None, **_k: _fak_full(
                    token, size, price, dry, capture
                ),
                "_run_fak_ladder": lambda *a, **k: ladder_calls.append((a, k)) or (0, "no", None),
                "_sell_inventory": _flat,
            },
        )
        sold, status, px, flat = fn2(
            token_id="tok",
            size=30.0,
            floor=0.01,
            threshold=0.03,
            loser_bid=0.02,
            fak_px=0.03,
            depth_at_limit=4.0,
            sweep=True,
            dry_run=False,
            tol=0.01,
            bids=[],
            slug="btc",
            leg="up",
            ttm_s=20.0,
            condition_id="cid",
            chain=object(),
            ctf="ctf",
            funder_cs="0x",
            intent=intent,
            shares=50.0,
        )
        self.assertEqual(fak_calls[-1], (30.0, 0.02))
        self.assertTrue(flat)
        self.assertEqual(sold, 30.0)
        self.assertEqual(ladder_calls, [])

    def test_sweep_flag_off_uses_the_clipped_ladder(self):
        from buy.mint_sell import loser_scrap_post, sell_fill_vwap

        ladder_calls: list = []
        fn = _fn(
            "_fire_loser_scrap",
            {
                "loser_scrap_post": loser_scrap_post,
                "sell_fill_vwap": sell_fill_vwap,
                "log_event": lambda event, **kwargs: None,
                "console": type("C", (), {"print": staticmethod(lambda *_a, **_k: None)})(),
                "_log_sell_book_depth": lambda **kwargs: None,
                "_fak_sell": lambda *a, **k: (_ for _ in ()).throw(AssertionError("direct fak")),
                "_run_fak_ladder": lambda *a, **k: ladder_calls.append((a, k)) or (8.0, "matched", 0.03),
                "_sell_inventory": lambda *a, **k: (_ for _ in ()).throw(AssertionError("refresh")),
            },
        )
        sold, status, px, flat = fn(
            token_id="tok",
            size=50.0,
            floor=0.01,
            threshold=0.03,
            loser_bid=0.03,
            fak_px=0.03,
            depth_at_limit=8.0,
            sweep=False,
            dry_run=False,
            tol=0.01,
            bids=[],
            slug="btc",
            leg="dn",
            ttm_s=10.0,
            condition_id="cid",
            chain=object(),
            ctf="ctf",
            funder_cs=None,
            intent={},
            shares=50.0,
        )
        self.assertEqual(sold, 8.0)
        self.assertEqual(px, 0.03)
        self.assertFalse(flat)
        self.assertEqual(status, "matched")
        args, kwargs = ladder_calls[0]
        self.assertEqual(args[1], 8.0)
        self.assertEqual(kwargs["depth_path"], "loser")
        self.assertEqual(list(args[2]), [0.03, 0.02, 0.01])

    def test_sell_book_depth_log_shape_is_observability_only(self):
        from buy.book import bid_fill_depth

        events: list = []
        fn = _fn(
            "_log_sell_book_depth",
            {
                "bid_fill_depth": bid_fill_depth,
                "log_event": lambda event, **kwargs: events.append((event, kwargs)),
            },
        )
        fn(
            slug="btc-updown-15m-1",
            leg="up",
            limit=0.02,
            our_size=5.0,
            bids=[
                {"price": "0.02", "size": "5"},
                {"price": "0.01", "size": "20"},
            ],
            ttm_s=30.0,
            path="loser",
            phase="ready",
            condition_id="cid",
        )
        self.assertEqual(len(events), 1)
        event, payload = events[0]
        self.assertEqual(event, "sell_book_depth")
        self.assertEqual(payload["slug"], "btc-updown-15m-1")
        self.assertEqual(payload["leg"], "up")
        self.assertEqual(payload["limit"], 0.02)
        self.assertEqual(payload["our_size"], 5.0)
        self.assertEqual(payload["best_bid"], 0.02)
        self.assertEqual(payload["depth_at_limit"], 5.0)
        self.assertEqual(payload["ladder"][1]["depth"], 25.0)
        self.assertEqual(payload["ttm_s"], 30.0)
        self.assertEqual(payload["path"], "loser")
        self.assertEqual(payload["phase"], "ready")

    def test_docs_do_not_start_hourly_dense_or_dangerzone(self):
        for path in (
            ROOT / "AGENTS.md",
            ROOT / "CURRENT.md",
            ROOT / "deploy" / "DISK_OPS.md",
        ):
            text = path.read_text()
            self.assertNotIn("systemctl start pathlog_hourly_dense", text, path.name)
            self.assertNotIn("systemctl enable polydangerzone", text, path.name)
            self.assertNotIn("systemctl start polybuybot ", text, path.name)


if __name__ == "__main__":
    unittest.main()
