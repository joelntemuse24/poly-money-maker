"""CPU-path contracts: pooled HTTP, ended-bag reconcile, save-on-change."""

from __future__ import annotations

import ast
import json
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from buy.book import ask_size_within, bid_fill_depth, book_top_levels
from buy.chain import ChainReader, thread_session
from buy.mint_loops import (
    ENDED_CHAIN_GRACE_S,
    chain_reconcile_action,
    pending_mint_reserve,
    persist_digest,
    state_persist_changed,
)
from buy.oracle_log import fetch_crypto_price, oracle_mark_fields
import buy.mint_sell as mint_sell
import buy.protocol as mint_protocol


ROOT = Path(__file__).resolve().parents[1]
MINT = ROOT / "mintbot.py"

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
_END = 1_700_000_000.0
_NOW_LIVE = _END - 60.0
_NOW_GRACE = _END + 30.0
_NOW_FINAL = _END + ENDED_CHAIN_GRACE_S + 5.0
_NOW_CAP = _END + 121.0


def _load(*names: str, extras: dict | None = None) -> dict:
    tree = ast.parse(MINT.read_text(), filename=str(MINT))
    if names:
        want = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        found = {node.name for node in want}
        missing = set(names) - found
        if missing:
            raise AssertionError(f"missing {sorted(missing)}")
    else:
        want = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    ns: dict = {
        "time": time,
        "json": json,
        "os": __import__("os"),
        "Path": Path,
        "threading": threading,
        "persist_digest": __import__("buy.mint_loops", fromlist=["persist_digest"]).persist_digest,
        "contextmanager": contextmanager,
    }
    for name in dir(mint_protocol):
        if name.startswith("_"):
            continue
        ns.setdefault(name, getattr(mint_protocol, name))
    ns.setdefault(
        "build_v2_redeem_calls",
        __import__("buy.contracts", fromlist=["build_v2_redeem_calls"]).build_v2_redeem_calls,
    )
    if extras:
        ns.update(extras)
    exec(compile(ast.Module(body=want, type_ignores=[]), str(MINT), "exec"), ns)
    return ns


def _fn(name: str, extras: dict | None = None):
    ns = _load(name, extras=extras)
    return ns[name]


def _sell_runtime(saves: list) -> dict:
    """Namespace that can run ``_manage_sells_locked`` without mintbot import."""
    ns = _load()
    for name in dir(mint_sell):
        if name.startswith("_"):
            continue
        ns.setdefault(name, getattr(mint_sell, name))
    ns["bid_fill_depth"] = bid_fill_depth
    ns["book_top_levels"] = book_top_levels
    ns["ask_size_within"] = ask_size_within
    ns["oracle_mark_fields"] = oracle_mark_fields
    ns["log_event"] = lambda *_a, **_k: None
    ns["notify"] = lambda *_a, **_k: None
    ns["console"] = SimpleNamespace(print=lambda *_a, **_k: None)
    ns["STATE_LOCK"] = threading.RLock()
    ns["STATE_FILE"] = Path("/tmp/positions_mint_cpu_test.json")

    @contextmanager
    def _io_unlocked():
        yield

    ns["_io_unlocked"] = _io_unlocked
    ns["_oracle_bag_view"] = lambda _cid: SimpleNamespace(twap=None, open_usd=None, obs_ts=None)
    real_remember = ns["remember_persisted_state"]

    def atomic_save(path, payload):
        saves.append(json.loads(json.dumps(payload)))
        real_remember(payload)

    ns["atomic_save"] = atomic_save
    # commit_state closed over the name atomic_save at runtime via global lookup.
    return ns


def _bag(**extra) -> dict:
    row = {
        "status": "confirmed",
        "shares": 50.0,
        "before_up": 0.0,
        "before_dn": 0.0,
        "up_token": "up-tok",
        "dn_token": "dn-tok",
        "end_ts": _END,
        "start_ts": _END - 900.0,
    }
    row.update(extra)
    return row


class SessionReuseTests(unittest.TestCase):
    def test_thread_session_is_one_per_thread_and_slot(self):
        main_book = thread_session("clob_book")
        self.assertIs(thread_session("clob_book"), main_book)
        self.assertIsNot(thread_session("relayer"), main_book)
        other: dict = {}

        def worker() -> None:
            other["a"] = thread_session("clob_book")
            other["b"] = thread_session("clob_book")

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertIs(other["a"], other["b"])
        self.assertIsNot(other["a"], main_book)

    def test_chain_reader_reuses_its_session_and_timeout(self):
        reader = ChainReader("https://polygon.example/rpc", timeout=15.0)
        other = ChainReader("https://polygon.example/rpc", timeout=15.0)
        self.assertIsNot(reader.session, other.session)
        posts: list = []

        class Resp:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {"result": "0x1"}

        def post(url, json=None, timeout=None):
            posts.append((url, timeout, json["method"]))
            return Resp()

        reader.session.post = post
        reader._rpc("eth_blockNumber", [])
        reader._rpc("eth_chainId", [])
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0][0], "https://polygon.example/rpc")
        self.assertEqual(posts[0][1], 15.0)
        self.assertEqual(posts[1][1], 15.0)
        self.assertEqual([row[2] for row in posts], ["eth_blockNumber", "eth_chainId"])

    def test_oracle_price_reuses_the_crypto_price_session(self):
        session = thread_session("crypto_price")
        calls: list = []

        class Resp:
            text = (
                '{"openPrice":"1","closePrice":null,'
                '"completed":false,"incomplete":true}'
            )

            def raise_for_status(self) -> None:
                return None

        def get(url, params=None, timeout=None, headers=None):
            calls.append((timeout, params["variant"] if params else None))
            return Resp()

        session.get = get
        try:
            fetch_crypto_price(1_700_000_000)
            fetch_crypto_price(1_700_000_000)
        finally:
            del session.get
        self.assertEqual(calls, [(3.0, "fifteen"), (3.0, "fifteen")])

    def test_book_and_relayer_status_use_sessions_submit_stays_direct(self):
        src = MINT.read_text()
        book = src[src.find("def _fetch_book") : src.find("def _fetch_books")]
        relayer = src[src.find("def get_relayer_transaction") : src.find("def reconcile_intents")]
        submit = src[src.find("def submit_mint_batch") : src.find("def get_relayer_transaction")]
        self.assertIn('thread_session("clob_book").get', book)
        self.assertNotIn("requests.get", book)
        self.assertIn("timeout=_book_timeout_s()", book)
        self.assertNotIn("timeout=5", book)
        self.assertIn('thread_session("relayer").get', relayer)
        self.assertIn("timeout=15", relayer)
        self.assertIn("requests.get", submit)
        self.assertIn("requests.post", submit)


class EndedReconcileTests(unittest.TestCase):
    def test_action_skips_ended_confirmed_until_one_final_read(self):
        live = _bag(end_ts=_END)
        self.assertEqual(chain_reconcile_action(live, _NOW_LIVE), "skip")
        self.assertEqual(chain_reconcile_action(live, _NOW_GRACE), "skip")
        self.assertEqual(chain_reconcile_action(live, _NOW_FINAL), "final")
        done = _bag(chain_reconcile_done=True)
        self.assertEqual(chain_reconcile_action(done, _NOW_FINAL), "skip")
        self.assertEqual(chain_reconcile_action(_bag(status="completed"), _NOW_FINAL), "skip")
        self.assertEqual(chain_reconcile_action(_bag(status="failed"), _NOW_FINAL), "skip")

    def test_inflight_keeps_querying_after_the_market_ends(self):
        for status in ("submitting", "pending", "executed", "mined", "confirmed_waiting_inventory"):
            intent = _bag(status=status, chain_reconcile_done=True)
            self.assertEqual(chain_reconcile_action(intent, _NOW_FINAL), "query", status)

    def _reconcile(self):
        return _fn(
            "reconcile_intents",
            {
                "STATE_LOCK": threading.RLock(),
                "chain_reconcile_action": chain_reconcile_action,
                "get_relayer_transaction": lambda *_a, **_k: None,
                "relayer_error_detail": lambda _rec: ("", ""),
                "mark_intent_failed": lambda *_a, **_k: None,
                "log_event": lambda *_a, **_k: None,
                "notify": lambda *_a, **_k: None,
                "console": SimpleNamespace(print=lambda *_a, **_k: None),
            },
        )

    def test_reconcile_does_not_chain_query_ended_confirmed_bags(self):
        class Chain:
            def __init__(self) -> None:
                self.calls: list = []

            def position_balance(self, ctf, funder, token):
                self.calls.append(token)
                return 50.0

        cfg = {
            "relayer_url": "https://relayer.example",
            "ctf_address": "0xctf",
            "position_tolerance": 0.01,
        }
        reconcile = self._reconcile()
        grace = {
            "intents": {
                "old": _bag(),
                "live": _bag(end_ts=_NOW_GRACE + 900.0, up_token="live-up", dn_token="live-dn"),
            }
        }
        chain = Chain()
        reconcile(grace, cfg, chain, "0xfunder", _NOW_GRACE)
        self.assertEqual(chain.calls, [])
        self.assertNotIn("chain_reconcile_done", grace["intents"]["old"])
        self.assertNotIn("chain_reconcile_done", grace["intents"]["live"])

        final_state = {"intents": {"old": _bag()}}
        chain = Chain()
        reconcile(final_state, cfg, chain, "0xfunder", _NOW_FINAL)
        self.assertEqual(chain.calls, ["up-tok", "dn-tok"])
        self.assertTrue(final_state["intents"]["old"]["chain_reconcile_done"])
        chain.calls.clear()
        reconcile(final_state, cfg, chain, "0xfunder", _NOW_FINAL + 30.0)
        self.assertEqual(chain.calls, [])

        hot = {"intents": {"live": _bag(end_ts=_NOW_LIVE + 900.0)}}
        chain = Chain()
        reconcile(hot, cfg, chain, "0xfunder", _NOW_LIVE, skip_confirmed_inventory=True)
        self.assertEqual(chain.calls, [])

    def test_final_read_marks_empty_inventory_completed_once(self):
        class Chain:
            def position_balance(self, ctf, funder, token):
                return 0.0

        reconcile = self._reconcile()
        state = {"intents": {"old": _bag()}}
        cfg = {
            "relayer_url": "https://relayer.example",
            "ctf_address": "0xctf",
            "position_tolerance": 0.01,
        }
        reconcile(state, cfg, Chain(), "0xfunder", _NOW_FINAL)
        self.assertEqual(state["intents"]["old"]["status"], "completed")
        self.assertTrue(state["intents"]["old"]["chain_reconcile_done"])
        self.assertEqual(chain_reconcile_action(state["intents"]["old"], _NOW_FINAL + 10), "skip")


class SaveOnChangeTests(unittest.TestCase):
    def test_bids_and_updated_at_alone_do_not_count(self):
        before = {
            "cid": {
                "status": "confirmed",
                "last_up_bid": 0.01,
                "last_dn_bid": 0.99,
                "updated_at": 1.0,
            }
        }
        after = {
            "cid": {
                "status": "confirmed",
                "last_up_bid": 0.02,
                "last_dn_bid": 0.98,
                "last_up_bid_size": 20.0,
                "last_dn_bid_size": 20.0,
                "updated_at": 2.0,
            }
        }
        self.assertFalse(state_persist_changed(before, after))
        changed = {
            "cid": {
                "status": "confirmed",
                "sold_loser": True,
                "last_up_bid": 0.02,
                "updated_at": 3.0,
            }
        }
        self.assertTrue(state_persist_changed(before, changed))
        self.assertTrue(state_persist_changed(before, {}))

    def test_digest_tracks_live_changes_and_skips_terminal_fields(self):
        live = {
            "status": "confirmed",
            "shares": 50.0,
            "sell_limit": 0.02,
            "last_up_bid": 0.01,
            "updated_at": 1.0,
        }
        done = {"status": "completed", "shares": 50.0, "slug": "old", "note": "audit"}
        state = {"intents": {"live": dict(live), "done": dict(done)}, "note": "desk"}
        base = persist_digest(state)

        state["intents"]["live"]["last_up_bid"] = 0.4
        state["intents"]["live"]["updated_at"] = 9.0
        self.assertEqual(persist_digest(state), base)

        state["intents"]["live"]["sell_limit"] = 0.01
        self.assertNotEqual(persist_digest(state), base)
        state["intents"]["live"]["sell_limit"] = 0.02
        self.assertEqual(persist_digest(state), base)

        state["intents"]["fresh"] = {"status": "submitting", "shares": 50.0}
        self.assertNotEqual(persist_digest(state), base)
        del state["intents"]["fresh"]
        self.assertEqual(persist_digest(state), base)

        state["intents"]["live"]["status"] = "completed"
        self.assertNotEqual(persist_digest(state), base)
        state["intents"]["live"]["status"] = "confirmed"
        self.assertEqual(persist_digest(state), base)

        state["extra"] = 1
        self.assertNotEqual(persist_digest(state), base)

    def test_digest_does_not_read_terminal_intent_fields(self):
        class Guard(dict):
            def __getitem__(self, key):
                if key != "status":
                    raise AssertionError(key)
                return super().__getitem__(key)

            def get(self, key, default=None):
                if key != "status":
                    raise AssertionError(key)
                return super().get(key, default)

            def items(self):
                raise AssertionError("items")

            def __iter__(self):
                raise AssertionError("iter")

        intents = {}
        for i in range(3000):
            intents[f"c{i}"] = Guard(status="completed", shares=50.0, blob="x" * 80)
        intents["live"] = {"status": "confirmed", "shares": 50.0, "sell_limit": 0.02}
        state = {"intents": intents}
        started = time.perf_counter()
        first = persist_digest(state)
        second = persist_digest(state)
        elapsed = time.perf_counter() - started
        self.assertEqual(first, second)
        self.assertLess(elapsed, 0.05)
        intents["live"]["sell_filled"] = 1.0
        self.assertNotEqual(persist_digest(state), first)

    def test_sell_loop_skips_bid_only_and_saves_real_changes(self):
        saves: list = []
        ns = _sell_runtime(saves)
        now = 1_700_000_100.0
        ns["time"] = SimpleNamespace(time=lambda: now)
        books = {"px": (0.40, 10.0, [])}

        def fetch_books(_up, _dn, _min_size):
            px, sz, levels = books["px"]
            return (px, sz, levels), (0.60, sz, levels)

        ns["_fetch_books"] = fetch_books
        intent = {
            "status": "confirmed",
            "end_ts": now + 400.0,
            "start_ts": now - 500.0,
            "up_token": "up",
            "dn_token": "dn",
            "shares": 50.0,
            "slug": "btc-updown-15m-test",
        }
        state = {"intents": {"cid": intent}}
        cfg = {
            "sell_threshold": 0.02,
            "sell_floor": 0.02,
            "sell_opposite_min": 0.90,
            "sell_persist_s": 5.0,
            "sell_persist_last_min_s": 2.0,
            "sell_persist_last_min_window_s": 60.0,
            "sell_persist_skip_ttm_s": 90.0,
            "sell_persist_skip_when_sized": False,
            "sell_fak_px": 0.02,
            "sell_scrap_blind_enabled": False,
            "sell_scrap_blind_px": 0.01,
            "sell_scrap_blind_backoff_s": 3.0,
            "sell_scrap_rest_enabled": False,
            "sell_scrap_rest_px": 0.02,
            "sell_scrap_rest_min_ahead_s": 180.0,
            "sell_cooldown_s": 3.0,
            "sell_winner_min": 0.999,
            "sell_clob_max_price": 0.99,
            "sell_clob_min_price": 0.01,
            "sell_min_bid_size": 1.0,
            "position_tolerance": 0.01,
            "dry_run": True,
            "shares": 50.0,
            "sell_dump_enabled": False,
            "sell_late_window_s": 0.0,
            "ctf_address": "0xctf",
        }
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(len(saves), 1)
        saves.clear()
        books["px"] = (0.41, 12.0, [])
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(saves, [])
        books["px"] = (0.42, 8.0, [])

        def fetch_and_fill(_up, _dn, _min_size):
            intent["sell_limit"] = 0.02
            intent["sold_loser"] = True
            return (0.42, 8.0, []), (0.58, 8.0, [])

        ns["_fetch_books"] = fetch_and_fill
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(len(saves), 1)
        self.assertTrue(saves[-1]["intents"]["cid"]["sold_loser"])
        self.assertEqual(saves[-1]["intents"]["cid"]["sell_limit"], 0.02)

    def test_raised_tick_is_saved_on_the_next_tick(self):
        saves: list = []
        ns = _sell_runtime(saves)
        now = 1_700_000_100.0
        ns["time"] = SimpleNamespace(time=lambda: now)
        intent = {
            "status": "confirmed",
            "end_ts": now + 400.0,
            "start_ts": now - 500.0,
            "up_token": "up",
            "dn_token": "dn",
            "shares": 50.0,
            "slug": "btc-updown-15m-test",
        }
        state = {"intents": {"cid": intent}}
        cfg = {
            "sell_threshold": 0.02,
            "sell_floor": 0.02,
            "sell_opposite_min": 0.90,
            "sell_persist_s": 5.0,
            "sell_persist_last_min_s": 2.0,
            "sell_persist_last_min_window_s": 60.0,
            "sell_persist_skip_ttm_s": 90.0,
            "sell_persist_skip_when_sized": False,
            "sell_fak_px": 0.02,
            "sell_scrap_blind_enabled": False,
            "sell_scrap_blind_px": 0.01,
            "sell_scrap_blind_backoff_s": 3.0,
            "sell_scrap_rest_enabled": False,
            "sell_scrap_rest_px": 0.02,
            "sell_scrap_rest_min_ahead_s": 180.0,
            "sell_cooldown_s": 3.0,
            "sell_winner_min": 0.999,
            "sell_clob_max_price": 0.99,
            "sell_clob_min_price": 0.01,
            "sell_min_bid_size": 1.0,
            "position_tolerance": 0.01,
            "dry_run": True,
            "shares": 50.0,
            "sell_dump_enabled": False,
            "sell_late_window_s": 0.0,
            "ctf_address": "0xctf",
        }

        def quiet(_up, _dn, _min_size):
            return (0.40, 10.0, []), (0.60, 10.0, [])

        ns["_fetch_books"] = quiet
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        saves.clear()

        def mutate_then_raise(_up, _dn, _min_size):
            intent["sell_limit"] = 0.02
            intent["sell_filled"] = 50.0
            raise RuntimeError("tick blew up after the fill")

        ns["_fetch_books"] = mutate_then_raise
        with self.assertRaises(RuntimeError):
            ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(saves, [])
        self.assertEqual(intent["sell_limit"], 0.02)
        ns["_fetch_books"] = quiet
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(len(saves), 1)
        saved = saves[-1]["intents"]["cid"]
        self.assertEqual(saved["sell_limit"], 0.02)
        self.assertEqual(saved["sell_filled"], 50.0)

    def test_sell_and_mint_loops_save_against_the_last_success(self):
        src = MINT.read_text()
        manage = src[src.find("def _manage_sells_locked") : src.find("\ndef _claim_mint_intent")]
        mint = src[src.find("def run_mint_cycle") : src.find("\ndef _reload_cfg")]
        save = src[src.find("def atomic_save") : src.find("def remember_persisted_state")]
        self.assertIn("commit_state(state, dirty=dirty)", manage)
        self.assertNotIn("snapshot_persist_intents", manage)
        self.assertIn("commit_state(state)", mint)
        self.assertNotIn("snapshot_persist_intents", mint)
        self.assertIn("remember_persisted_state(payload)", save)
        self.assertNotIn("indent=2", save)
        self.assertIn('separators=(",", ":")', save)
        self.assertIn("sort_keys=True", save)
        self.assertIn("os.fsync", save)


class OpenBagAndReserveTests(unittest.TestCase):
    def test_ended_confirmed_does_not_fill_slots_or_reserve_cash(self):
        count = _fn("open_intent_count", {"ACTIVE_STATUSES": _ACTIVE})
        slots = _fn("mint_slots_full", {"ACTIVE_STATUSES": _ACTIVE})
        ended = _bag()
        live = _bag(end_ts=_NOW_CAP + 800.0, start_ts=_NOW_CAP)
        state = {"intents": {"old": ended, "live": live}}
        self.assertEqual(count(state, _NOW_CAP), 1)
        self.assertEqual(count({"intents": {"old": ended}}, _NOW_CAP), 0)
        cfg = {"max_open_sets": 1}
        self.assertFalse(slots({"intents": {"old": ended}}, cfg, _NOW_CAP, _NOW_CAP + 1000.0))
        self.assertTrue(slots(state, cfg, _NOW_CAP, _NOW_CAP + 5000.0))
        self.assertEqual(pending_mint_reserve(state), 0.0)
        inflight = {"intents": {"stuck": _bag(status="mined", shares=50.0)}}
        self.assertEqual(pending_mint_reserve(inflight), 50.0)
        self.assertEqual(pending_mint_reserve({"intents": {"old": _bag(status="completed")}}), 0.0)


def _dump_cfg(**extra) -> dict:
    cfg = {
        "sell_threshold": 0.02,
        "sell_floor": 0.02,
        "sell_opposite_min": 0.90,
        "sell_persist_s": 5.0,
        "sell_persist_last_min_s": 2.0,
        "sell_persist_last_min_window_s": 60.0,
        "sell_persist_skip_when_sized": False,
        "sell_fak_px": 0.02,
        "sell_scrap_blind_enabled": False,
        "sell_scrap_blind_px": 0.01,
        "sell_scrap_blind_backoff_s": 3.0,
        "sell_scrap_rest_enabled": False,
        "sell_scrap_rest_px": 0.02,
        "sell_scrap_rest_min_ahead_s": 180.0,
        "sell_cooldown_s": 3.0,
        "sell_winner_min": 0.999,
        "sell_clob_max_price": 0.99,
        "sell_clob_min_price": 0.01,
        "sell_min_bid_size": 1.0,
        "position_tolerance": 0.01,
        "dry_run": False,
        "shares": 50.0,
        "sell_dump_enabled": True,
        "sell_dump_below": 0.60,
        "sell_dump_persist_s": 2.0,
        "sell_dump_fak_retries": 2,
        # legacy exact-bid limit; deep limit covered in test_dump_deep_limit.py
        "sell_dump_limit_offset": 0.0,
        "sell_dump_ladder_step": 0.04,
        "sell_dump_ladder_rungs": 4,
        "sell_dump_max_ttm_s": 240.0,
        "sell_late_window_s": 0.0,
        "ctf_address": "",
    }
    cfg.update(extra)
    return cfg


def _dump_harness(fak_sell):
    """Sell loop with a fixed 0.51/0.49 book and a stub FAK."""
    events: list = []
    fak_calls: list = []
    clock = {"now": 1_700_000_000.0}
    saves: list = []
    ns = _sell_runtime(saves)
    ns["time"] = SimpleNamespace(
        time=lambda: clock["now"],
        sleep=lambda *_a, **_k: None,
    )
    ns["log_event"] = lambda event, **kwargs: events.append({"event": event, **kwargs})
    book = {
        "up": (0.51, 50.0, [{"price": "0.51", "size": "80"}]),
        "dn": (0.49, 50.0, [{"price": "0.49", "size": "80"}]),
    }

    def fetch_books(_up, _dn, _min_size):
        return book["up"], book["dn"]

    def wrapped_fak(token_id, size, price, dry_run, capture=None, decision_at=None):
        fak_calls.append(
            {
                "token_id": token_id,
                "size": float(size),
                "price": float(price),
                "dry_run": dry_run,
            }
        )
        return fak_sell(token_id, size, price, dry_run)

    ns["_fetch_books"] = fetch_books
    ns["_fak_sell"] = wrapped_fak
    ns["_fetch_book"] = lambda *_a, **_k: (
        0.48,
        50.0,
        [{"price": "0.48", "size": "80"}],
    )
    return ns, events, fak_calls, clock


def _held_after_scrap(end_ts: float, **extra) -> dict:
    row = {
        "status": "confirmed",
        "end_ts": end_ts,
        "start_ts": end_ts - 900.0,
        "up_token": "up-tok",
        "dn_token": "dn-tok",
        "shares": 50.0,
        "slug": "btc-updown-15m-test",
        "sold_loser": True,
        "sold_leg": "dn",
        "sold_loser_at": end_ts - 500.0,
    }
    row.update(extra)
    return row


def _fill_fak(_token, size, _price, _dry):
    return float(size), "matched"


class DumpMaxTtmGateTests(unittest.TestCase):
    def _tick(self, ns, cfg, intent):
        state = {"intents": {"cid-dump": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        return intent

    def test_dump_blocked_at_ttm_427_with_bid_0_51(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        end = clock["now"] + 427.0
        intent = _held_after_scrap(
            end, sell_dump_armed_at=clock["now"] - 5.0,
        )
        self._tick(ns, _dump_cfg(), intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_dump_armed_at"))
        self.assertFalse(intent.get("sold_dump"))
        gated = [row for row in events if row["event"] == "sell_dump_time_gated"]
        self.assertEqual(len(gated), 1)
        self.assertEqual(gated[0]["condition_id"], "cid-dump")
        self.assertEqual(gated[0]["slug"], "btc-updown-15m-test")
        self.assertEqual(gated[0]["leg"], "up")
        self.assertAlmostEqual(gated[0]["bid"], 0.51)
        self.assertAlmostEqual(gated[0]["ttm"], 427.0)
        self.assertAlmostEqual(gated[0]["cutoff"], 240.0)
        self.assertFalse(any(row["event"] == "sell_dump_persist" for row in events))

        clock["now"] += 1.0
        self._tick(ns, _dump_cfg(), intent)
        gated = [row for row in events if row["event"] == "sell_dump_time_gated"]
        self.assertEqual(len(gated), 1)
        self.assertEqual(fak_calls, [])

        clock["now"] += 14.0
        self._tick(ns, _dump_cfg(), intent)
        gated = [row for row in events if row["event"] == "sell_dump_time_gated"]
        self.assertEqual(len(gated), 2)
        self.assertAlmostEqual(gated[1]["ttm"], 412.0)
        self.assertEqual(fak_calls, [])

    def test_dump_fires_at_ttm_200_after_2s_persist(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        end = clock["now"] + 200.0
        intent = _held_after_scrap(end)
        cfg = _dump_cfg()
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertEqual(intent.get("sell_dump_armed_at"), clock["now"])
        self.assertFalse(intent.get("sold_dump"))
        self.assertFalse(any(row["event"] == "sell_dump_time_gated" for row in events))

        clock["now"] += 2.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.51)
        self.assertEqual(fak_calls[0]["token_id"], "up-tok")
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        self.assertTrue(intent.get("sold_dump"))
        self.assertEqual(intent.get("sell_dump_leg"), "up")

    def test_persist_started_outside_240_resets_and_waits_inside(self):
        ns, _events, fak_calls, clock = _dump_harness(_fill_fak)
        end = 1_700_000_242.0
        clock["now"] = end - 242.0
        stale_arm = clock["now"] - 30.0
        intent = _held_after_scrap(end, sell_dump_armed_at=stale_arm)
        cfg = _dump_cfg()
        self._tick(ns, cfg, intent)
        self.assertIsNone(intent.get("sell_dump_armed_at"))
        self.assertEqual(fak_calls, [])

        clock["now"] = end - 240.0
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_dump_armed_at"), clock["now"])
        self.assertNotEqual(intent.get("sell_dump_armed_at"), stale_arm)
        self.assertEqual(fak_calls, [])

        armed = intent["sell_dump_armed_at"]
        clock["now"] = armed + 1.9
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_dump_armed_at"), armed)
        self.assertEqual(fak_calls, [])

        clock["now"] = armed + 2.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.51)
        self.assertTrue(intent.get("sold_dump"))
        self.assertAlmostEqual(end - (armed + 2.0), 238.0)

    def test_gate_zero_keeps_the_old_dump_at_ttm_427(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        end = clock["now"] + 427.0
        intent = _held_after_scrap(end)
        cfg = _dump_cfg(sell_dump_max_ttm_s=0)
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertEqual(intent.get("sell_dump_armed_at"), clock["now"])
        self.assertFalse(any(row["event"] == "sell_dump_time_gated" for row in events))

        clock["now"] += 2.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.51)
        self.assertTrue(intent.get("sold_dump"))

    def test_missing_gate_key_keeps_the_old_dump(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        end = clock["now"] + 427.0
        intent = _held_after_scrap(end)
        cfg = _dump_cfg()
        del cfg["sell_dump_max_ttm_s"]
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_dump_armed_at"), clock["now"])
        clock["now"] += 2.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertTrue(intent.get("sold_dump"))
        self.assertFalse(any(row["event"] == "sell_dump_time_gated" for row in events))

    def test_ladder_retries_after_fire_are_not_time_gated(self):
        misses = {"n": 0}

        def fak_sell(_token, size, _price, _dry):
            misses["n"] += 1
            if misses["n"] == 1:
                return 0.0, "error:no orders found to match with FAK order"
            return float(size), "matched"

        ns, events, fak_calls, clock = _dump_harness(fak_sell)
        end = clock["now"] + 200.0
        intent = _held_after_scrap(end, sell_dump_armed_at=clock["now"] - 2.0)
        self._tick(ns, _dump_cfg(), intent)
        self.assertEqual([row["price"] for row in fak_calls], [0.51, 0.48])
        self.assertTrue(intent.get("sold_dump"))
        self.assertFalse(any(row["event"] == "sell_dump_time_gated" for row in events))
        src = MINT.read_text()
        refire = src[
            src.find("def _run_dump_fak_with_refire") : src.find(
                "\ndef _apply_sell_fire_cancel"
            )
        ]
        self.assertNotIn("sell_dump_max_ttm_s", refire)
        self.assertNotIn("dump_time_gate_open", refire)


def _scrap_cfg(**extra) -> dict:
    cfg = _dump_cfg(
        sell_dump_enabled=False,
        sell_scrap_max_ttm_s=600.0,
        sell_scrap_sweep_enabled=True,
        sell_scrap_blind_enabled=True,
    )
    cfg.update(extra)
    return cfg


def _scrap_harness(fak_sell=None):
    """Sell loop with a 0.01/0.98 book so Up is the loser scrap."""
    if fak_sell is None:
        fak_sell = _fill_fak
    events: list = []
    fak_calls: list = []
    clock = {"now": 1_700_000_000.0}
    saves: list = []
    ns = _sell_runtime(saves)
    ns["time"] = SimpleNamespace(
        time=lambda: clock["now"],
        sleep=lambda *_a, **_k: None,
    )
    ns["log_event"] = lambda event, **kwargs: events.append({"event": event, **kwargs})
    book = {
        "up": (0.01, 40.0, [{"price": "0.01", "size": "40"}]),
        "dn": (0.98, 80.0, [{"price": "0.98", "size": "80"}]),
    }

    def fetch_books(_up, _dn, _min_size):
        return book["up"], book["dn"]

    def wrapped_fak(token_id, size, price, dry_run, capture=None, decision_at=None):
        fak_calls.append(
            {
                "token_id": token_id,
                "size": float(size),
                "price": float(price),
                "dry_run": dry_run,
            }
        )
        if capture is not None:
            capture.append(
                {
                    "status": "matched",
                    "makingAmount": str(size),
                    "takingAmount": str(round(float(size) * 0.015, 4)),
                }
            )
        return fak_sell(token_id, size, price, dry_run)

    ns["_fetch_books"] = fetch_books
    ns["_fak_sell"] = wrapped_fak
    ns["_limit_sell"] = lambda *_a, **_k: ("", "not_called")
    return ns, events, fak_calls, clock, book


def _open_scrap_bag(end_ts: float, **extra) -> dict:
    row = {
        "status": "confirmed",
        "end_ts": end_ts,
        "start_ts": end_ts - 900.0 if end_ts else 0.0,
        "up_token": "up-tok",
        "dn_token": "dn-tok",
        "shares": 50.0,
        "slug": "btc-updown-15m-test",
    }
    row.update(extra)
    return row


class ScrapLiveBidChaseTests(unittest.TestCase):
    """Bag btc-updown-15m-1791215100: 9c trigger, bid fell 8c -> 7c -> 1c.

    The old sweep posted at ``sell_floor`` (0.09 live) on every retry, so
    ~45 FAKs missed and 39 Up resolved at $0. Each retry must post at the
    live bid seen on that tick.
    """

    def test_retries_post_at_the_falling_live_bid(self):
        misses = {"left": 2}

        def miss_then_fill(_tok, size, _price, _dry):
            if misses["left"] > 0:
                misses["left"] -= 1
                return 0.0, "no orders found to match with FAK order"
            return float(size), "matched"

        ns, _events, fak_calls, clock, book = _scrap_harness(miss_then_fill)
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 10.0)
        cfg = _scrap_cfg(
            sell_threshold=0.09,
            sell_floor=0.09,
            sell_fak_px=0.09,
            sell_scrap_max_ttm_s=0.0,
            sell_scrap_blind_enabled=False,
        )
        state = {"intents": {"cid-chase": intent}}
        ns["remember_persisted_state"](state)
        for bid in (0.08, 0.07, 0.01):
            book["up"] = (bid, 40.0, [{"price": str(bid), "size": "40"}])
            book["dn"] = (0.95, 80.0, [{"price": "0.95", "size": "80"}])
            ns["_manage_sells_locked"](cfg, state, object())
            clock["now"] += 3.5
        self.assertEqual([c["price"] for c in fak_calls], [0.08, 0.07, 0.01])
        self.assertTrue(intent.get("sold_loser"))
        self.assertEqual(intent.get("sold_leg"), "up")


class ScrapMaxTtmGateTests(unittest.TestCase):
    def _tick(self, ns, cfg, intent, cid="cid-scrap"):
        state = {"intents": {cid: intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        return intent

    def test_gated_above_cutoff_then_opens_and_waits_full_persist(self):
        ns, events, fak_calls, clock, _book = _scrap_harness()
        end = clock["now"] + 700.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 30.0)
        cfg = _scrap_cfg()
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_loser_armed_at"))
        self.assertFalse(intent.get("sold_loser"))
        gated = [row for row in events if row["event"] == "sell_scrap_time_gated"]
        self.assertEqual(len(gated), 1)
        self.assertEqual(gated[0]["condition_id"], "cid-scrap")
        self.assertEqual(gated[0]["slug"], "btc-updown-15m-test")
        self.assertEqual(gated[0]["leg"], "up")
        self.assertAlmostEqual(gated[0]["bid"], 0.01)
        self.assertAlmostEqual(gated[0]["ttm"], 700.0)
        self.assertAlmostEqual(gated[0]["cutoff"], 600.0)
        self.assertFalse(any(row["event"] == "sell_loser_persist" for row in events))

        clock["now"] += 1.0
        self._tick(ns, cfg, intent)
        gated = [row for row in events if row["event"] == "sell_scrap_time_gated"]
        self.assertEqual(len(gated), 1)

        clock["now"] += 14.0
        self._tick(ns, cfg, intent)
        gated = [row for row in events if row["event"] == "sell_scrap_time_gated"]
        self.assertEqual(len(gated), 2)
        self.assertEqual(fak_calls, [])

        clock["now"] = end - 600.0
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_loser_armed_at"), clock["now"])
        self.assertEqual(fak_calls, [])
        armed = intent["sell_loser_armed_at"]
        clock["now"] = armed + 4.9
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertEqual(intent.get("sell_loser_armed_at"), armed)
        clock["now"] = armed + 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        # Sweep posts at the live 1c loser bid, not the 2c sell_floor.
        self.assertAlmostEqual(fak_calls[0]["price"], 0.01)
        self.assertEqual(fak_calls[0]["token_id"], "up-tok")
        self.assertTrue(intent.get("sold_loser"))
        self.assertEqual(intent.get("sold_leg"), "up")

    def test_last_minute_persist_starts_at_gate_open(self):
        ns, _events, fak_calls, clock, _book = _scrap_harness()
        end = clock["now"] + 80.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 20.0)
        cfg = _scrap_cfg(sell_scrap_max_ttm_s=50.0)
        self._tick(ns, cfg, intent)
        self.assertIsNone(intent.get("sell_loser_armed_at"))
        self.assertEqual(fak_calls, [])

        clock["now"] = end - 50.0
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_loser_armed_at"), clock["now"])
        self.assertEqual(fak_calls, [])
        armed = intent["sell_loser_armed_at"]
        clock["now"] = armed + 1.9
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        clock["now"] = armed + 2.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertTrue(intent.get("sold_loser"))

    def test_gate_zero_and_missing_key_keep_the_old_scrap(self):
        ns, events, fak_calls, clock, _book = _scrap_harness()
        end = clock["now"] + 800.0
        intent = _open_scrap_bag(end)
        cfg = _scrap_cfg(sell_scrap_max_ttm_s=0)
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_loser_armed_at"), clock["now"])
        self.assertFalse(any(row["event"] == "sell_scrap_time_gated" for row in events))
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertTrue(intent.get("sold_loser"))

        ns2, events2, fak2, clock2, _book2 = _scrap_harness()
        end2 = clock2["now"] + 800.0
        intent2 = _open_scrap_bag(end2)
        cfg2 = _scrap_cfg()
        del cfg2["sell_scrap_max_ttm_s"]
        self._tick(ns2, cfg2, intent2)
        self.assertEqual(intent2.get("sell_loser_armed_at"), clock2["now"])
        self.assertFalse(any(row["event"] == "sell_scrap_time_gated" for row in events2))
        self.assertEqual(fak2, [])

    def test_unknown_ttm_stays_open(self):
        ns, events, fak_calls, clock, _book = _scrap_harness()
        intent = _open_scrap_bag(0.0)
        cfg = _scrap_cfg(sell_scrap_max_ttm_s=600.0)
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_loser_armed_at"), clock["now"])
        self.assertFalse(any(row["event"] == "sell_scrap_time_gated" for row in events))
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertTrue(intent.get("sold_loser"))

    def test_dump_gate_is_independent_of_the_scrap_cutoff(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        end = clock["now"] + 500.0
        intent = _held_after_scrap(end)
        cfg = _dump_cfg(sell_dump_max_ttm_s=0, sell_scrap_max_ttm_s=100.0)
        self._tick(ns, cfg, intent, cid="cid-dump")
        self.assertEqual(intent.get("sell_dump_armed_at"), clock["now"])
        self.assertFalse(any(row["event"] == "sell_scrap_time_gated" for row in events))
        self.assertFalse(any(row["event"] == "sell_dump_time_gated" for row in events))
        clock["now"] += 2.0
        self._tick(ns, cfg, intent, cid="cid-dump")
        self.assertEqual(len(fak_calls), 1)
        self.assertTrue(intent.get("sold_dump"))


class BagRiskLoopTests(unittest.TestCase):
    def test_one_bag_risk_line_at_window_end(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        end = clock["now"] + 30.0
        intent = _open_scrap_bag(end)
        cfg = _scrap_cfg(sell_scrap_max_ttm_s=0, sell_persist_s=5.0)
        state = {"intents": {"cid-risk": intent}}
        ns["remember_persisted_state"](state)

        def tick():
            ns["_manage_sells_locked"](cfg, state, object())

        tick()
        self.assertEqual(fak_calls, [])
        clock["now"] += 5.0
        tick()
        self.assertTrue(intent.get("sold_loser"))
        self.assertEqual(len(fak_calls), 1)
        book["dn"] = (0.70, 80.0, [{"price": "0.70", "size": "80"}])
        clock["now"] += 2.0
        tick()
        book["dn"] = (0.40, 80.0, [{"price": "0.40", "size": "80"}])
        clock["now"] += 3.0
        tick()
        clock["now"] = end + 1.0
        tick()
        risks = [row for row in events if row["event"] == "bag_risk"]
        self.assertEqual(len(risks), 1)
        row = risks[0]
        self.assertEqual(row["condition_id"], "cid-risk")
        self.assertEqual(row["slug"], "btc-updown-15m-test")
        self.assertEqual(row["shares"], 50.0)
        self.assertEqual(row["scrapped_leg"], "up")
        self.assertAlmostEqual(row["ttm_at_scrap"], 25.0)
        self.assertAlmostEqual(row["scrap_avg_px"], 0.015)
        self.assertAlmostEqual(row["loser_best_bid_size"], 40.0)
        self.assertAlmostEqual(row["min_held_bid"], 0.40)
        self.assertGreater(row["sec_below_80"], 0.0)
        self.assertGreater(row["sec_below_50"], 0.0)
        self.assertIsNotNone(row["mean_shortfall"])
        self.assertFalse(row["dump_fired"])
        self.assertIsNone(row["dump_ttm"])
        self.assertFalse(row["partial"])
        self.assertNotIn("bag_risk", intent)
        tick()
        risks = [row for row in events if row["event"] == "bag_risk"]
        self.assertEqual(len(risks), 1)

    def test_restart_mid_bag_emits_partial_and_a_log_error_does_not_raise(self):
        ns, events, _fak, clock, _book = _scrap_harness()
        end = clock["now"] + 40.0
        intent = _open_scrap_bag(
            end,
            sold_loser=True,
            sold_leg="dn",
            sold_loser_at=end - 40.0,
            sell_limit=0.012,
        )
        cfg = _scrap_cfg(sell_scrap_max_ttm_s=600.0)
        state = {"intents": {"cid-partial": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        clock["now"] = end + 1.0

        def boom(event, **kwargs):
            if event == "bag_risk":
                raise RuntimeError("log broke")
            events.append({"event": event, **kwargs})

        ns["log_event"] = boom
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertFalse(any(row["event"] == "bag_risk" for row in events))
        ns["log_event"] = lambda event, **kwargs: events.append(
            {"event": event, **kwargs}
        )
        ns["_manage_sells_locked"](cfg, state, object())
        risks = [row for row in events if row["event"] == "bag_risk"]
        self.assertEqual(len(risks), 1)
        row = risks[0]
        self.assertTrue(row["partial"])
        self.assertEqual(row["scrapped_leg"], "dn")
        self.assertAlmostEqual(row["scrap_avg_px"], 0.012)
        self.assertAlmostEqual(row["ttm_at_scrap"], 40.0)
        self.assertIsNone(row["loser_best_bid_size"])
        self.assertAlmostEqual(row["min_held_bid"], 0.01)


class ScrapFractionLoopTests(unittest.TestCase):
    """Partial loser scrap through the sell loop. Fraction 1 posts the full bag."""

    def _tick(self, ns, cfg, intent, chain=None, cid="cid-frac"):
        state = {"intents": {cid: intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, chain if chain is not None else object())
        return intent

    def _arm(self, clock, end, **extra):
        return _open_scrap_bag(
            end,
            sell_loser_armed_at=clock["now"] - 10.0,
            **extra,
        )

    def test_fraction_one_posts_the_full_balance_and_does_not_lock_a_plan(self):
        for fraction in (1.0, None):
            ns, events, fak_calls, clock, _book = _scrap_harness()
            end = clock["now"] + 200.0
            intent = self._arm(clock, end, shares=100.0)
            cfg = _scrap_cfg(shares=100.0, sell_scrap_max_ttm_s=0)
            if fraction is None:
                cfg.pop("sell_scrap_fraction", None)
            else:
                cfg["sell_scrap_fraction"] = fraction
            self._tick(ns, cfg, intent)
            self.assertEqual(len(fak_calls), 1)
            self.assertAlmostEqual(fak_calls[0]["size"], 100.0)
            self.assertEqual(fak_calls[0]["token_id"], "up-tok")
            self.assertTrue(intent.get("sold_loser"))
            self.assertNotIn("sell_scrap_target", intent)
            self.assertFalse(any(row["event"] == "sell_scrap_plan" for row in events))
            clock["now"] += 5.0
            self._tick(ns, cfg, intent)
            self.assertEqual(len(fak_calls), 1)

    def test_half_of_100_scraps_50_then_stops(self):
        ns, events, fak_calls, clock, _book = _scrap_harness()
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
        )
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        self.assertEqual(fak_calls[0]["token_id"], "up-tok")
        self.assertTrue(intent.get("sold_loser"))
        self.assertEqual(intent.get("sold_leg"), "up")
        self.assertAlmostEqual(intent["sell_scrap_target"], 50.0)
        self.assertAlmostEqual(intent["sell_scrap_keep"], 50.0)
        self.assertAlmostEqual(intent.get("sell_filled"), 50.0)
        plan = [row for row in events if row["event"] == "sell_scrap_plan"]
        self.assertEqual(len(plan), 1)
        self.assertAlmostEqual(plan[0]["target"], 50.0)
        self.assertAlmostEqual(plan[0]["keep"], 50.0)
        outcome = [row for row in events if row["event"] == "sell_scrap_outcome"]
        self.assertEqual(outcome[-1]["outcome"], "target_filled")
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)

    def test_odd_share_count_floors_the_scrap(self):
        ns, _events, fak_calls, clock, _book = _scrap_harness()
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=101.0)
        cfg = _scrap_cfg(
            shares=101.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
        )
        self._tick(ns, cfg, intent)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        self.assertAlmostEqual(intent["sell_scrap_keep"], 51.0)
        self.assertTrue(intent.get("sold_loser"))

    def test_ladder_partial_fills_sum_to_the_target_and_do_not_refire(self):
        fills = {"n": 0}

        def fak_sell(_token, size, _price, _dry):
            fills["n"] += 1
            return min(10.0, float(size)), "matched"

        ns, _events, fak_calls, clock, book = _scrap_harness(fak_sell)
        book["up"] = (0.04, 200.0, [{"price": "0.04", "size": "200"}])
        book["dn"] = (0.96, 80.0, [{"price": "0.96", "size": "80"}])
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_sweep_enabled=False,
            sell_threshold=0.04,
            sell_fak_px=0.04,
            sell_floor=0.01,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
        )
        self._tick(ns, cfg, intent)
        self.assertEqual([row["size"] for row in fak_calls], [50.0, 40.0, 30.0, 20.0])
        self.assertAlmostEqual(intent.get("sell_filled"), 40.0)
        self.assertFalse(intent.get("sold_loser"))
        clock["now"] += 3.1
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls[-1]["size"], 10.0)
        self.assertAlmostEqual(intent.get("sell_filled"), 50.0)
        self.assertAlmostEqual(intent["sell_scrap_keep"], 50.0)
        self.assertTrue(intent.get("sold_loser"))
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 5)
        self.assertTrue(all(row["size"] <= 50.0 for row in fak_calls))
        self.assertTrue(all(row["token_id"] == "up-tok" for row in fak_calls))

    def test_empty_fak_rests_the_target_not_the_keep(self):
        def fak_sell(_token, _size, _price, _dry):
            return 0.0, "error:no orders found to match with FAK order"

        ns, _events, fak_calls, clock, _book = _scrap_harness(fak_sell)
        rests = []

        def limit_sell(token, size, price, **_kwargs):
            rests.append({"token": token, "size": float(size), "price": float(price)})
            return "rest-1", "posted"

        ns["_limit_sell"] = limit_sell
        ns["_get_clob_client"] = lambda: None
        end = clock["now"] + 400.0
        intent = self._arm(clock, end, shares=100.0)
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_rest_enabled=True,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
        )
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        self.assertEqual(len(rests), 1)
        self.assertAlmostEqual(rests[0]["size"], 50.0)
        self.assertEqual(rests[0]["token"], "up-tok")
        self.assertFalse(intent.get("sold_loser"))
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertEqual(len(rests), 1)

    def test_blind_fak_posts_the_target_only(self):
        from eth_utils import to_checksum_address

        ns, events, fak_calls, clock, book = _scrap_harness()
        ns["to_checksum_address"] = to_checksum_address
        book["up"] = (None, 0.0, [])
        book["dn"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)

        class Chain:
            def position_balance(self, _ctf, _funder, token):
                return 100.0 if token == "up-tok" else 100.0

        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
            ctf_address="0x0000000000000000000000000000000000000002",
        )
        import os

        prior = os.environ.get("FUNDER_ADDRESS")
        os.environ["FUNDER_ADDRESS"] = "0x0000000000000000000000000000000000000001"
        try:
            self._tick(ns, cfg, intent, chain=Chain())
        finally:
            if prior is None:
                os.environ.pop("FUNDER_ADDRESS", None)
            else:
                os.environ["FUNDER_ADDRESS"] = prior
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.01)
        self.assertEqual(fak_calls[0]["token_id"], "up-tok")
        self.assertTrue(intent.get("sold_loser"))
        self.assertAlmostEqual(intent["sell_scrap_keep"], 50.0)
        self.assertTrue(any(row["event"] == "sell_scrap_blind" for row in events))
        clock["now"] += 5.0
        self._tick(ns, cfg, intent, chain=Chain())
        self.assertEqual(len(fak_calls), 1)

    def test_balance_at_keep_marks_sold_without_another_fire(self):
        from eth_utils import to_checksum_address

        phase = {"reject": False}

        def fak_sell(*_a):
            if phase["reject"]:
                return 0.0, "error:not enough balance / allowance"
            return 0.0, "error:temporary"

        ns, events, fak_calls, clock, _book = _scrap_harness(fak_sell)
        ns["to_checksum_address"] = to_checksum_address
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)
        balances = {"up-tok": 100.0}

        class Chain:
            def position_balance(self, _ctf, _funder, token):
                return balances.get(token, 100.0)

        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_scrap_rest_enabled=False,
            sell_dump_enabled=False,
            ctf_address="0x0000000000000000000000000000000000000002",
        )
        import os

        prior = os.environ.get("FUNDER_ADDRESS")
        os.environ["FUNDER_ADDRESS"] = "0x0000000000000000000000000000000000000001"
        try:
            self._tick(ns, cfg, intent, chain=Chain())
            self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
            self.assertFalse(intent.get("sold_loser"))
            balances["up-tok"] = 50.0
            # Tracked fills are still 0, so the next tick posts again. The
            # exchange reject is what reads the chain (keep already on hand).
            phase["reject"] = True
            clock["now"] += 3.1
            self._tick(ns, cfg, intent, chain=Chain())
        finally:
            if prior is None:
                os.environ.pop("FUNDER_ADDRESS", None)
            else:
                os.environ["FUNDER_ADDRESS"] = prior
        self.assertEqual(len(fak_calls), 2)
        self.assertTrue(intent.get("sold_loser"))
        outcome = [row for row in events if row["event"] == "sell_scrap_outcome"]
        self.assertEqual(outcome[-1]["outcome"], "balance_at_keep")

    def test_rest_sync_marks_sold_once_the_target_is_filled(self):
        ns, _events, fak_calls, clock, _book = _scrap_harness()
        end = clock["now"] + 200.0
        intent = self._arm(
            clock,
            end,
            shares=100.0,
            sell_scrap_target=50.0,
            sell_scrap_keep=50.0,
            sell_scrap_held=100.0,
            sell_scrap_fraction=0.5,
            sell_filled=50.0,
            sell_loser_leg="up",
            sell_scrap_rest_id="dry-rest",
            sell_scrap_rest_size=50.0,
        )
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
        )
        self._tick(ns, cfg, intent)
        self.assertTrue(intent.get("sold_loser"))
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_scrap_rest_id"))

    def test_dump_sells_the_full_winner_and_not_the_kept_loser(self):
        ns, _events, fak_calls, clock, book = _scrap_harness()
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=True,
            sell_dump_below=0.40,
            sell_dump_persist_s=2.0,
            sell_dump_max_ttm_s=240.0,
        )
        self._tick(ns, cfg, intent)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        # Held Down is under the dump trigger. Kept Up stays at 0.55 so the
        # other-side persist can hold; the dump still sells only Down.
        book["up"] = (0.55, 40.0, [{"price": "0.55", "size": "40"}])
        book["dn"] = (0.35, 80.0, [{"price": "0.35", "size": "80"}])
        clock["now"] += 0.1
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        clock["now"] += 3.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 2)
        self.assertEqual(fak_calls[1]["token_id"], "dn-tok")
        self.assertAlmostEqual(fak_calls[1]["size"], 100.0)
        self.assertTrue(intent.get("sold_dump"))
        self.assertEqual(intent.get("sell_dump_leg"), "dn")
        self.assertAlmostEqual(intent["sell_scrap_keep"], 50.0)

    def test_kept_leg_cashout_requires_winner_min_not_the_cheap_threshold(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
            sell_winner_min=0.999,
            sell_winner_min_cheap=0.99,
            sell_winner_cheap_if_loser_le=0.03,
        )
        self._tick(ns, cfg, intent)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)
        book["up"] = (0.995, 80.0, [{"price": "0.995", "size": "80"}])
        book["dn"] = (0.50, 80.0, [{"price": "0.50", "size": "80"}])
        clock["now"] += 6.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertTrue(any(row["event"] == "sell_keep_winner_blocked" for row in events))
        book["up"] = (0.999, 80.0, [{"price": "0.999", "size": "80"}])
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 2)
        self.assertEqual(fak_calls[1]["token_id"], "up-tok")
        self.assertAlmostEqual(fak_calls[1]["size"], 50.0)
        self.assertGreaterEqual(fak_calls[1]["price"], 0.99)

    def test_cheap_winner_path_still_sells_the_other_leg(self):
        ns, _events, fak_calls, clock, book = _scrap_harness()
        end = clock["now"] + 200.0
        intent = self._arm(clock, end, shares=100.0)
        cfg = _scrap_cfg(
            shares=100.0,
            sell_scrap_fraction=0.5,
            sell_scrap_max_ttm_s=0,
            sell_dump_enabled=False,
            sell_winner_min=0.999,
            sell_winner_min_cheap=0.99,
            sell_winner_cheap_if_loser_le=0.03,
        )
        self._tick(ns, cfg, intent)
        book["up"] = (0.02, 40.0, [{"price": "0.02", "size": "40"}])
        book["dn"] = (0.995, 80.0, [{"price": "0.995", "size": "80"}])
        clock["now"] += 6.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        clock["now"] += 5.0
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 2)
        self.assertEqual(fak_calls[1]["token_id"], "dn-tok")
        self.assertAlmostEqual(fak_calls[1]["size"], 100.0)


def _late_price_cfg(**extra) -> dict:
    cfg = _scrap_cfg(
        sell_threshold=0.03,
        sell_fak_px=0.03,
        sell_floor=0.01,
        sell_threshold_late=0.04,
        sell_fak_px_late=0.04,
        sell_late_price_window_s=180.0,
        sell_scrap_max_ttm_s=360.0,
        sell_scrap_blind_enabled=False,
        sell_persist_s=0.0,
        sell_persist_last_min_window_s=0.0,
        sell_dump_enabled=False,
        sell_late_window_s=0.0,
    )
    cfg.update(extra)
    return cfg


def _set_book(book, up, dn=0.96):
    book["up"] = (up, 40.0, [{"price": str(up), "size": "40"}])
    book["dn"] = (dn, 80.0, [{"price": str(dn), "size": "80"}])


class ScrapLatePriceTests(unittest.TestCase):
    """3¢ until the last 180s, then 4¢. The tick already has ttm."""

    def _tick(self, ns, cfg, intent, cid="cid-late", chain=None):
        state = {"intents": {cid: intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, chain if chain is not None else object())
        return intent

    def test_before_180s_arms_and_caps_at_3c(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.03)
        end = clock["now"] + 181.0
        intent = _open_scrap_bag(end)
        self._tick(ns, _late_price_cfg(), intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.03)
        sweep = [row for row in events if row["event"] == "sell_scrap_sweep"]
        self.assertEqual(len(sweep), 1)
        self.assertAlmostEqual(sweep[0]["threshold"], 0.03)
        self.assertIs(sweep[0]["late_price"], False)

        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.031)
        intent = _open_scrap_bag(clock["now"] + 181.0)
        self._tick(ns, _late_price_cfg(), intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_loser_armed_at"))
        self.assertFalse(any(row["event"] == "sell_loser_persist" for row in events))

    def test_at_and_under_180s_arms_and_caps_at_4c(self):
        for ttm in (180.0, 100.0):
            ns, events, fak_calls, clock, book = _scrap_harness()
            _set_book(book, 0.04)
            intent = _open_scrap_bag(clock["now"] + ttm)
            self._tick(ns, _late_price_cfg(), intent)
            self.assertEqual(len(fak_calls), 1, ttm)
            self.assertAlmostEqual(fak_calls[0]["price"], 0.04, msg=ttm)
            sweep = [row for row in events if row["event"] == "sell_scrap_sweep"]
            self.assertAlmostEqual(sweep[0]["threshold"], 0.04, msg=ttm)
            self.assertIs(sweep[0]["late_price"], True, ttm)

            ns, events, fak_calls, clock, book = _scrap_harness()
            _set_book(book, 0.041)
            intent = _open_scrap_bag(clock["now"] + ttm)
            self._tick(ns, _late_price_cfg(), intent)
            self.assertEqual(fak_calls, [], ttm)
            self.assertIsNone(intent.get("sell_loser_armed_at"))

    def test_window_cross_keeps_the_arm_and_uses_4c(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.03)
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end)
        cfg = _late_price_cfg(sell_persist_s=40.0)
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        armed = intent.get("sell_loser_armed_at")
        self.assertEqual(armed, clock["now"])
        waiting = [row for row in events if row["event"] == "sell_loser_persist"]
        self.assertEqual(waiting[-1]["why"], "armed")
        self.assertAlmostEqual(waiting[-1]["threshold"], 0.03)
        self.assertIs(waiting[-1]["late_price"], False)

        clock["now"] += 25.0
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_loser_armed_at"), armed)
        self.assertEqual(fak_calls, [])
        waiting = [row for row in events if row["event"] == "sell_loser_persist"]
        self.assertEqual(waiting[-1]["why"], "waiting")
        self.assertAlmostEqual(waiting[-1]["threshold"], 0.04)
        self.assertIs(waiting[-1]["late_price"], True)

        _set_book(book, 0.04)
        clock["now"] += 20.0
        self._tick(ns, cfg, intent)
        self.assertEqual(intent.get("sell_loser_armed_at"), armed)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.04)
        sweep = [row for row in events if row["event"] == "sell_scrap_sweep"]
        self.assertAlmostEqual(sweep[0]["threshold"], 0.04)
        self.assertIs(sweep[0]["late_price"], True)
        plan = [row for row in events if row["event"] == "sell_scrap_plan"]
        self.assertEqual(plan, [])

    def test_half_scrap_plan_logs_the_active_threshold(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.04)
        intent = _open_scrap_bag(clock["now"] + 100.0, shares=100.0)
        cfg = _late_price_cfg(shares=100.0, sell_scrap_fraction=0.5)
        self._tick(ns, cfg, intent)
        plan = [row for row in events if row["event"] == "sell_scrap_plan"]
        self.assertEqual(len(plan), 1)
        self.assertAlmostEqual(plan[0]["threshold"], 0.04)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.04)
        self.assertAlmostEqual(fak_calls[0]["size"], 50.0)

    def test_unset_knobs_do_not_change_the_base_scrap(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.03)
        intent = _open_scrap_bag(clock["now"] + 100.0)
        cfg = _scrap_cfg(
            sell_threshold=0.02,
            sell_fak_px=0.02,
            sell_scrap_max_ttm_s=360.0,
            sell_persist_s=0.0,
            sell_dump_enabled=False,
            sell_scrap_blind_enabled=False,
        )
        cfg.pop("sell_threshold_late", None)
        cfg.pop("sell_fak_px_late", None)
        cfg.pop("sell_late_price_window_s", None)
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_loser_armed_at"))

        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.03)
        intent = _open_scrap_bag(clock["now"] + 100.0)
        cfg = _late_price_cfg(sell_threshold=0.02, sell_fak_px=0.02, sell_late_price_window_s=0)
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_loser_armed_at"))

        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.035)
        intent = _open_scrap_bag(clock["now"] + 100.0)
        cfg = _late_price_cfg()
        cfg["sell_threshold_late"] = None
        cfg["sell_fak_px_late"] = None
        self._tick(ns, cfg, intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_loser_armed_at"))

        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.04)
        intent = _open_scrap_bag(0.0)
        self._tick(ns, _late_price_cfg(), intent)
        self.assertEqual(fak_calls, [])
        self.assertIsNone(intent.get("sell_loser_armed_at"))

    def test_ladder_top_rung_uses_the_late_fak_px(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        _set_book(book, 0.04)
        intent = _open_scrap_bag(clock["now"] + 100.0)
        cfg = _late_price_cfg(
            sell_scrap_sweep_enabled=False,
            sell_fak_px_late=0.03,
            sell_floor=0.01,
        )
        self._tick(ns, cfg, intent)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.03)
        ladder = [row for row in events if row["event"] == "sell_scrap_ladder"]
        self.assertEqual(len(ladder), 1)
        self.assertAlmostEqual(ladder[0]["threshold"], 0.04)
        self.assertAlmostEqual(ladder[0]["fak_px"], 0.03)

    def test_blind_stays_at_one_cent_under_the_late_threshold(self):
        from eth_utils import to_checksum_address
        import os

        ns, events, fak_calls, clock, book = _scrap_harness()
        ns["to_checksum_address"] = to_checksum_address
        book["up"] = (None, 0.0, [])
        book["dn"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        end = clock["now"] + 100.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 10.0)

        class Chain:
            def position_balance(self, _ctf, _funder, token):
                return 50.0

        cfg = _late_price_cfg(
            sell_scrap_blind_enabled=True,
            sell_persist_s=5.0,
            ctf_address="0x0000000000000000000000000000000000000002",
        )
        prior = os.environ.get("FUNDER_ADDRESS")
        os.environ["FUNDER_ADDRESS"] = "0x0000000000000000000000000000000000000001"
        try:
            self._tick(ns, cfg, intent, chain=Chain())
        finally:
            if prior is None:
                os.environ.pop("FUNDER_ADDRESS", None)
            else:
                os.environ["FUNDER_ADDRESS"] = prior
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.01)
        blind = [row for row in events if row["event"] == "sell_scrap_blind"]
        self.assertEqual(len(blind), 1)
        self.assertAlmostEqual(blind[0]["threshold"], 0.04)
        self.assertAlmostEqual(blind[0]["price"], 0.01)
        self.assertIs(blind[0]["late_price"], True)

    def test_sell_loop_picks_the_price_without_another_fetch(self):
        src = MINT.read_text()
        manage = src[src.find("def _manage_sells_locked") : src.find("\ndef _claim_mint_intent")]
        choose = manage[manage.find("scrap_active_prices") : manage.find("scrap_active_prices") + 80]
        self.assertIn("scrap_active_prices(cfg, ttm_s)", manage)
        self.assertEqual(manage.count("scrap_active_prices("), 1)
        self.assertNotIn("time.sleep", choose)
        self.assertNotIn("_fetch_book", choose)
        self.assertIn('cfg.get("sell_late_window_s", 0.0)', manage)
        dump = src[src.find("def _run_dump_fak_with_refire") : src.find("\ndef _apply_sell_fire_cancel")]
        self.assertNotIn("scrap_active_prices", dump)
        self.assertNotIn("sell_threshold_late", dump)


class OracleMarkLoopTests(unittest.TestCase):
    def test_scrap_dump_and_bag_end_copy_the_cache(self):
        ns, events, _fak, clock, _book = _scrap_harness()
        fetches = {"n": 0}
        real = ns["_fetch_books"]

        def counting(*args, **kwargs):
            fetches["n"] += 1
            return real(*args, **kwargs)

        ns["_fetch_books"] = counting

        def view(_cid):
            now = clock["now"]
            return SimpleNamespace(
                twap="101000",
                open_usd="100000",
                obs_ts=now - 2.0,
                recv_ts=now - 1.0,
                open_source="rtds_twap_at_start",
            )

        ns["_oracle_bag_view"] = view
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(
            end, shares=100.0, sell_loser_armed_at=clock["now"] - 10.0,
        )
        cfg = _scrap_cfg(shares=100.0, sell_scrap_fraction=0.5, sell_persist_s=0.0)
        state = {"intents": {"cid-mark": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(fetches["n"], 1)
        plan = [row for row in events if row["event"] == "sell_scrap_plan"]
        done = [row for row in events if row["event"] == "sell_loser_done"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(len(done), 1)
        for row in (plan[0], done[0]):
            self.assertEqual(row["oracle_px"], 101000.0)
            self.assertEqual(row["oracle_start"], 100000.0)
            self.assertEqual(row["oracle_dist_usd"], 1000.0)
            self.assertEqual(row["oracle_dist_bps"], 100.0)
            self.assertEqual(row["oracle_source"], "polymarket_rtds_twap_sixty")
            self.assertEqual(row["oracle_start_source"], "rtds_twap_at_start")
            self.assertEqual(row["oracle_age_s"], 1.0)
            self.assertIsNone(row["oracle_reason"])

        ns2, events2, _fak2, clock2 = _dump_harness(_fill_fak)
        fetches2 = {"n": 0}
        real2 = ns2["_fetch_books"]

        def counting2(*args, **kwargs):
            fetches2["n"] += 1
            return real2(*args, **kwargs)

        ns2["_fetch_books"] = counting2

        def view2(_cid):
            now = clock2["now"]
            return SimpleNamespace(
                twap="99000",
                open_usd="100000",
                obs_ts=now - 2.0,
                recv_ts=now - 0.4,
                open_source="rtds_twap_at_start",
            )

        ns2["_oracle_bag_view"] = view2
        end2 = clock2["now"] + 100.0
        intent2 = _held_after_scrap(end2)
        cfg2 = _dump_cfg(sell_dump_persist_s=2.0)
        state2 = {"intents": {"cid-dump": intent2}}
        ns2["remember_persisted_state"](state2)
        ns2["_manage_sells_locked"](cfg2, state2, object())
        armed = [
            row for row in events2
            if row["event"] == "sell_dump_persist" and row["why"] == "armed"
        ]
        self.assertEqual(len(armed), 1)
        self.assertEqual(armed[0]["oracle_dist_usd"], -1000.0)
        self.assertEqual(armed[0]["oracle_dist_bps"], -100.0)
        clock2["now"] += 1.0
        ns2["_manage_sells_locked"](cfg2, state2, object())
        waiting = [
            row for row in events2
            if row["event"] == "sell_dump_persist" and row["why"] == "waiting"
        ]
        self.assertTrue(waiting)
        self.assertNotIn("oracle_px", waiting[-1])
        before_fire = fetches2["n"]
        clock2["now"] += 1.0
        ns2["_manage_sells_locked"](cfg2, state2, object())
        dumped = [row for row in events2 if row["event"] == "sell_dump_done"]
        self.assertEqual(len(dumped), 1)
        self.assertEqual(dumped[0]["oracle_px"], 99000.0)
        self.assertEqual(dumped[0]["oracle_reason"], None)
        self.assertEqual(fetches2["n"], before_fire + 1)

        clock["now"] = end + 1.0
        before_close = fetches["n"]
        ns["_manage_sells_locked"](cfg, state, object())
        risks = [row for row in events if row["event"] == "bag_risk"]
        self.assertEqual(len(risks), 1)
        self.assertEqual(risks[0]["oracle_px"], 101000.0)
        self.assertEqual(risks[0]["oracle_dist_bps"], 100.0)
        self.assertEqual(fetches["n"], before_close)

    def test_disabled_mark_does_not_read_the_cache(self):
        ns, events, _fak, clock, _book = _scrap_harness()
        reads = {"n": 0}

        def view(_cid):
            reads["n"] += 1
            raise AssertionError("cache read")

        ns["_oracle_bag_view"] = view
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 10.0)
        cfg = _scrap_cfg(oracle_log_enabled=False, sell_persist_s=0.0)
        state = {"intents": {"cid-off": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        done = [row for row in events if row["event"] == "sell_loser_done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["oracle_reason"], "disabled")
        self.assertIsNone(done[0]["oracle_px"])
        self.assertEqual(reads["n"], 0)


class ScrapMinPxLoopTests(unittest.TestCase):
    def test_cheap_bid_waits_and_a_recovered_bid_posts_at_the_bid(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.10, 40.0, [{"price": "0.10", "size": "40"}])
        book["dn"] = (0.90, 80.0, [{"price": "0.90", "size": "80"}])
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end)
        cfg = _scrap_cfg(
            sell_threshold=0.20,
            sell_fak_px=0.20,
            sell_floor=0.02,
            sell_persist_s=0.0,
            sell_scrap_min_px=0.15,
            sell_scrap_rest_enabled=True,
            sell_scrap_blind_enabled=True,
        )
        state = {"intents": {"cid-floor": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(fak_calls, [])
        self.assertIsNotNone(intent.get("sell_loser_armed_at"))
        skips = [row for row in events if row["event"] == "sell_scrap_floor_skip"]
        self.assertEqual(len(skips), 1)
        self.assertAlmostEqual(skips[0]["bid"], 0.10)
        self.assertAlmostEqual(skips[0]["floor"], 0.15)
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        skips = [row for row in events if row["event"] == "sell_scrap_floor_skip"]
        self.assertEqual(len(skips), 1)
        self.assertEqual(fak_calls, [])
        book["up"] = (0.16, 40.0, [{"price": "0.16", "size": "40"}])
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.16)
        self.assertTrue(intent.get("sold_loser"))

    def test_zero_floor_still_posts_the_one_cent_bid(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.01, 40.0, [{"price": "0.01", "size": "40"}])
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 10.0)
        cfg = _scrap_cfg(sell_scrap_min_px=0, sell_persist_s=0.0)
        state = {"intents": {"cid-off": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.01)
        self.assertFalse(any(row["event"] == "sell_scrap_floor_skip" for row in events))

    def test_dump_still_sells_under_the_scrap_floor(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        ns["_fetch_books"] = lambda *_a, **_k: (
            (0.10, 50.0, [{"price": "0.10", "size": "50"}]),
            (0.90, 50.0, [{"price": "0.90", "size": "50"}]),
        )
        ns["_fetch_book"] = lambda *_a, **_k: (
            0.10, 50.0, [{"price": "0.10", "size": "50"}],
        )
        end = clock["now"] + 100.0
        intent = _held_after_scrap(end, sell_dump_armed_at=clock["now"] - 5.0)
        cfg = _dump_cfg(sell_scrap_min_px=0.15, sell_dump_below=0.60)
        state = {"intents": {"cid-dump": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertTrue(fak_calls)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.10)
        self.assertFalse(any(row["event"] == "sell_scrap_floor_skip" for row in events))
        src = MINT.read_text()
        for name in ("_post_kept_dump", "_run_dump_fak_with_refire", "_reclaim_stop_tick"):
            start = src.find(f"def {name}(")
            end_at = src.find("\ndef ", start + 5)
            self.assertNotIn("sell_scrap_min_px", src[start:end_at], name)


def _mode_cfg(**extra) -> dict:
    cfg = _scrap_cfg(
        sell_threshold=0.03,
        sell_fak_px=0.03,
        sell_floor=0.02,
        sell_persist_s=0.0,
        sell_scrap_max_ttm_s=360.0,
        sell_scrap_min_px=0.15,
        sell_scrap_early_threshold=0.20,
        sell_opposite_min=0.90,
        sell_opposite_min_early=0.75,
        sell_opposite_min_old=None,
        sell_scrap_blind_enabled=True,
        sell_scrap_rest_enabled=False,
    )
    cfg.update(extra)
    return cfg


class ScrapModeLatchLoopTests(unittest.TestCase):
    def _tick(self, ns, cfg, state):
        ns["_manage_sells_locked"](cfg, state, object())

    def test_window_closed_does_not_latch_the_earlier_cheap_print(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.10, 40.0, [{"price": "0.10", "size": "40"}])
        book["dn"] = (0.90, 80.0, [{"price": "0.90", "size": "80"}])
        end = clock["now"] + 400.0
        intent = _open_scrap_bag(end)
        cfg = _mode_cfg()
        state = {"intents": {"cid-wait": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        self.assertIsNone(intent.get("sell_scrap_mode"))
        self.assertFalse(any(row["event"] == "sell_scrap_mode" for row in events))
        self.assertEqual(fak_calls, [])
        clock["now"] = end - 360.0
        book["up"] = (0.40, 40.0, [{"price": "0.40", "size": "40"}])
        book["dn"] = (0.60, 80.0, [{"price": "0.60", "size": "80"}])
        self._tick(ns, cfg, state)
        self.assertEqual(intent.get("sell_scrap_mode"), "early")
        modes = [row for row in events if row["event"] == "sell_scrap_mode"]
        self.assertEqual(len(modes), 1)
        self.assertEqual(modes[0]["mode"], "early")
        self.assertAlmostEqual(modes[0]["loser_bid"], 0.40)
        self.assertAlmostEqual(modes[0]["other_bid"], 0.60)
        self.assertEqual(modes[0]["leg"], "up")

    def test_old_latch_ignores_a_rising_bid_and_scraps_at_three_cents(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.10, 40.0, [{"price": "0.10", "size": "40"}])
        book["dn"] = (0.90, 80.0, [{"price": "0.90", "size": "80"}])
        end = clock["now"] + 360.0
        intent = _open_scrap_bag(end)
        cfg = _mode_cfg()
        state = {"intents": {"cid-old": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        self.assertEqual(intent.get("sell_scrap_mode"), "old")
        self.assertEqual(fak_calls, [])
        book["up"] = (0.18, 40.0, [{"price": "0.18", "size": "40"}])
        book["dn"] = (0.82, 80.0, [{"price": "0.82", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(fak_calls, [])
        self.assertFalse(any(row["event"] == "sell_scrap_floor_skip" for row in events))
        book["up"] = (0.02, 40.0, [{"price": "0.02", "size": "40"}])
        book["dn"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.02)
        self.assertFalse(any(row["event"] == "sell_scrap_floor_skip" for row in events))
        modes = [row for row in events if row["event"] == "sell_scrap_mode"]
        self.assertEqual(len(modes), 1)
        self.assertEqual(modes[0]["mode"], "old")
        self.assertAlmostEqual(modes[0]["loser_bid"], 0.10)

    def test_early_latch_scraps_at_twenty_and_skips_under_the_floor(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.40, 40.0, [{"price": "0.40", "size": "40"}])
        book["dn"] = (0.60, 80.0, [{"price": "0.60", "size": "80"}])
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end)
        cfg = _mode_cfg()
        state = {"intents": {"cid-early": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        self.assertEqual(intent.get("sell_scrap_mode"), "early")
        book["up"] = (0.18, 40.0, [{"price": "0.18", "size": "40"}])
        book["dn"] = (0.70, 80.0, [{"price": "0.70", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(fak_calls, [])
        book["dn"] = (0.82, 80.0, [{"price": "0.82", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.18)
        self.assertTrue(intent.get("sold_loser"))

    def test_early_persist_still_waits_the_full_clock(self):
        ns, _events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.40, 40.0, [{"price": "0.40", "size": "40"}])
        book["dn"] = (0.60, 80.0, [{"price": "0.60", "size": "80"}])
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end)
        cfg = _mode_cfg(sell_persist_s=5.0)
        state = {"intents": {"cid-persist": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        armed = intent.get("sell_loser_armed_at")
        book["up"] = (0.18, 40.0, [{"price": "0.18", "size": "40"}])
        book["dn"] = (0.82, 80.0, [{"price": "0.82", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(intent.get("sell_loser_armed_at"), clock["now"])
        self.assertNotEqual(intent.get("sell_loser_armed_at"), armed)
        self.assertEqual(fak_calls, [])
        clock["now"] += 5.0
        self._tick(ns, cfg, state)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.18)

    def test_early_crash_under_the_floor_does_not_post_or_go_blind(self):
        def miss(_tok, size, _price, _dry):
            return 0.0, "no orders found to match with FAK order"

        ns, events, fak_calls, clock, book = _scrap_harness(miss)
        book["up"] = (0.40, 40.0, [{"price": "0.40", "size": "40"}])
        book["dn"] = (0.60, 80.0, [{"price": "0.60", "size": "80"}])
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end)
        cfg = _mode_cfg()
        state = {"intents": {"cid-blind": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        book["up"] = (0.10, 40.0, [{"price": "0.10", "size": "40"}])
        book["dn"] = (0.90, 80.0, [{"price": "0.90", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(fak_calls, [])
        skips = [row for row in events if row["event"] == "sell_scrap_floor_skip"]
        self.assertEqual(len(skips), 1)
        self.assertAlmostEqual(skips[0]["bid"], 0.10)
        book["up"] = (None, 0.0, [])
        clock["now"] += 4.0
        self._tick(ns, cfg, state)
        self.assertEqual(fak_calls, [])
        self.assertFalse(any(row["event"] == "sell_scrap_blind" for row in events))

    def test_null_early_threshold_keeps_the_three_cent_floor(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.18, 40.0, [{"price": "0.18", "size": "40"}])
        book["dn"] = (0.82, 80.0, [{"price": "0.82", "size": "80"}])
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end, sell_loser_armed_at=clock["now"] - 10.0)
        cfg = _mode_cfg(sell_scrap_early_threshold=None)
        state = {"intents": {"cid-off": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        self.assertIsNone(intent.get("sell_scrap_mode"))
        self.assertEqual(fak_calls, [])
        self.assertFalse(any(row["event"] == "sell_scrap_mode" for row in events))
        book["up"] = (0.02, 40.0, [{"price": "0.02", "size": "40"}])
        book["dn"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(fak_calls, [])
        self.assertTrue(any(row["event"] == "sell_scrap_floor_skip" for row in events))

    def test_stored_old_mode_survives_a_healthier_restart_book(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        book["up"] = (0.40, 40.0, [{"price": "0.40", "size": "40"}])
        book["dn"] = (0.60, 80.0, [{"price": "0.60", "size": "80"}])
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end, sell_scrap_mode="old")
        cfg = _mode_cfg()
        state = {"intents": {"cid-restart": intent}}
        ns["remember_persisted_state"](state)
        self._tick(ns, cfg, state)
        self.assertEqual(intent.get("sell_scrap_mode"), "old")
        self.assertFalse(any(row["event"] == "sell_scrap_mode" for row in events))
        book["up"] = (0.02, 40.0, [{"price": "0.02", "size": "40"}])
        book["dn"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual(len(fak_calls), 1)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.02)

    def test_old_and_early_bags_do_not_share_a_floor(self):
        ns, events, fak_calls, clock, _book = _scrap_harness()
        books = {
            "up-old": (0.10, 40.0, [{"price": "0.10", "size": "40"}]),
            "dn-old": (0.90, 80.0, [{"price": "0.90", "size": "80"}]),
            "up-early": (0.40, 40.0, [{"price": "0.40", "size": "40"}]),
            "dn-early": (0.60, 80.0, [{"price": "0.60", "size": "80"}]),
        }

        def fetch_books(up, dn, _min):
            return books[up], books[dn]

        ns["_fetch_books"] = fetch_books
        end = clock["now"] + 300.0
        old = _open_scrap_bag(end, up_token="up-old", dn_token="dn-old")
        early = _open_scrap_bag(end, up_token="up-early", dn_token="dn-early")
        state = {"intents": {"cid-old": old, "cid-early": early}}
        ns["remember_persisted_state"](state)
        cfg = _mode_cfg()
        self._tick(ns, cfg, state)
        self.assertEqual(old.get("sell_scrap_mode"), "old")
        self.assertEqual(early.get("sell_scrap_mode"), "early")
        books["up-old"] = (0.02, 40.0, [{"price": "0.02", "size": "40"}])
        books["dn-old"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        books["up-early"] = (0.10, 40.0, [{"price": "0.10", "size": "40"}])
        books["dn-early"] = (0.90, 80.0, [{"price": "0.90", "size": "80"}])
        clock["now"] += 1.0
        self._tick(ns, cfg, state)
        self.assertEqual([row["price"] for row in fak_calls], [0.02])
        self.assertEqual(fak_calls[0]["token_id"], "up-old")
        skips = [row for row in events if row["event"] == "sell_scrap_floor_skip"]
        self.assertEqual(len(skips), 1)
        self.assertEqual(skips[0]["condition_id"], "cid-early")

    def test_dump_still_sells_when_the_bag_is_latched_early(self):
        ns, events, fak_calls, clock = _dump_harness(_fill_fak)
        ns["_fetch_books"] = lambda *_a, **_k: (
            (0.10, 50.0, [{"price": "0.10", "size": "50"}]),
            (0.90, 50.0, [{"price": "0.90", "size": "50"}]),
        )
        ns["_fetch_book"] = lambda *_a, **_k: (
            0.10, 50.0, [{"price": "0.10", "size": "50"}],
        )
        end = clock["now"] + 100.0
        intent = _held_after_scrap(
            end, sell_dump_armed_at=clock["now"] - 5.0, sell_scrap_mode="early",
        )
        cfg = _dump_cfg(
            sell_scrap_min_px=0.15,
            sell_scrap_early_threshold=0.20,
            sell_dump_below=0.60,
        )
        state = {"intents": {"cid-dump-mode": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertTrue(fak_calls)
        self.assertAlmostEqual(fak_calls[0]["price"], 0.10)
        self.assertFalse(any(row["event"] == "sell_scrap_floor_skip" for row in events))


class ShadowEarlyScrapLoopTests(unittest.TestCase):
    """Paper early scrap must not post, even when it would have filled."""

    def setUp(self):
        import tempfile
        from pathlib import Path

        from buy.shadow_early_scrap import reset_for_tests

        reset_for_tests()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.log_path = str(Path(self._tmp.name) / "shadow_early_scrap.jsonl")

    def _prepare(self, ns, book, up, dn):
        book["up"] = up
        book["dn"] = dn
        ns["_shadow_bind"].log_path = self.log_path
        return {"intents": {}}

    def _cfg(self, **extra):
        cfg = _scrap_cfg(
            sell_threshold=0.03,
            sell_fak_px=0.03,
            sell_persist_s=0.0,
            sell_scrap_max_ttm_s=360.0,
            sell_scrap_early_threshold=None,
            shadow_early_scrap_enabled=True,
            shadow_early_threshold=0.20,
            shadow_early_min_px=0.15,
            shadow_early_opposite_min=0.75,
            shadow_early_fraction=0.5,
        )
        cfg.update(extra)
        return cfg

    def test_shadow_fill_does_not_call_an_order(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        self._prepare(
            ns, book,
            (0.18, 40.0, [
                {"price": "0.18", "size": "10"},
                {"price": "0.16", "size": "100"},
            ]),
            (0.82, 80.0, [{"price": "0.82", "size": "80"}]),
        )
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end)
        state = {"intents": {"cid-shadow": intent}}
        ns["remember_persisted_state"](state)
        ns["_manage_sells_locked"](self._cfg(), state, object())
        self.assertEqual(fak_calls, [])
        self.assertFalse(intent.get("sold_loser"))
        self.assertNotIn("sell_scrap_mode", intent)
        fills = [row for row in events if row["event"] == "shadow_scrap_fill"]
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["leg"], "up")
        self.assertAlmostEqual(fills[0]["bid"], 0.18)
        self.assertAlmostEqual(fills[0]["best_bid_size"], 40.0)
        self.assertAlmostEqual(fills[0]["size"], 25.0)
        self.assertAlmostEqual(fills[0]["est_filled_size"], 25.0)
        self.assertAlmostEqual(fills[0]["est_vwap"], 0.168)
        self.assertAlmostEqual(fills[0]["est_proceeds"], 4.2)
        self.assertIn("no queue", fills[0]["est_note"])
        src = (ROOT / "buy" / "shadow_early_scrap.py").read_text()
        for name in ("_fak_sell", "create_order", "post_order", "ClobClient"):
            self.assertNotIn(name, src)
        tick = MINT.read_text()
        body = tick[tick.find("def _shadow_early_tick") : tick.find("def _shadow_early_close")]
        self.assertNotIn("_fak_sell", body)
        self.assertNotIn("_limit_sell", body)

    def test_mode_latch_waits_for_the_window_and_stays_put(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        self._prepare(
            ns, book,
            (0.10, 40.0, [{"price": "0.10", "size": "40"}]),
            (0.90, 80.0, [{"price": "0.90", "size": "80"}]),
        )
        end = clock["now"] + 400.0
        intent = _open_scrap_bag(end)
        state = {"intents": {"cid-mode": intent}}
        ns["remember_persisted_state"](state)
        cfg = self._cfg()
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertFalse(any(row["event"] == "shadow_scrap_mode" for row in events))
        clock["now"] = end - 360.0
        book["up"] = (0.40, 40.0, [{"price": "0.40", "size": "40"}])
        book["dn"] = (0.60, 80.0, [{"price": "0.60", "size": "80"}])
        ns["_manage_sells_locked"](cfg, state, object())
        modes = [row for row in events if row["event"] == "shadow_scrap_mode"]
        self.assertEqual(len(modes), 1)
        self.assertEqual(modes[0]["mode"], "early")
        self.assertAlmostEqual(modes[0]["loser_bid"], 0.40)
        book["up"] = (0.16, 40.0, [{"price": "0.16", "size": "40"}])
        book["dn"] = (0.84, 80.0, [{"price": "0.84", "size": "80"}])
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(
            [row["mode"] for row in events if row["event"] == "shadow_scrap_mode"],
            ["early"],
        )
        self.assertFalse(any(row["event"] == "shadow_scrap_floor_skip" for row in events))
        self.assertEqual(fak_calls, [])

    def test_old_open_does_not_paper_fill_a_later_three_cent_bid(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        self._prepare(
            ns, book,
            (0.10, 40.0, [{"price": "0.10", "size": "40"}]),
            (0.90, 80.0, [{"price": "0.90", "size": "80"}]),
        )
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end)
        state = {"intents": {"cid-old": intent}}
        ns["remember_persisted_state"](state)
        cfg = self._cfg(sell_persist_s=0.0)
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertEqual(
            [row["mode"] for row in events if row["event"] == "shadow_scrap_mode"],
            ["old"],
        )
        book["up"] = (0.02, 40.0, [{"price": "0.02", "size": "40"}])
        book["dn"] = (0.98, 80.0, [{"price": "0.98", "size": "80"}])
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertFalse(any(row["event"] == "shadow_scrap_fill" for row in events))

    def test_persist_uses_the_last_window_clock(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        self._prepare(
            ns, book,
            (0.40, 40.0, [{"price": "0.40", "size": "40"}]),
            (0.60, 80.0, [{"price": "0.60", "size": "80"}]),
        )
        end = clock["now"] + 40.0
        intent = _open_scrap_bag(end)
        state = {"intents": {"cid-persist": intent}}
        ns["remember_persisted_state"](state)
        cfg = self._cfg(
            sell_persist_s=5.0,
            sell_persist_last_min_s=2.0,
            sell_persist_last_min_window_s=90.0,
        )
        ns["_manage_sells_locked"](cfg, state, object())
        book["up"] = (0.18, 40.0, [{"price": "0.18", "size": "40"}])
        book["dn"] = (0.82, 80.0, [{"price": "0.82", "size": "80"}])
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertFalse(any(row["event"] == "shadow_scrap_fill" for row in events))
        clock["now"] += 2.0
        ns["_manage_sells_locked"](cfg, state, object())
        fills = [row for row in events if row["event"] == "shadow_scrap_fill"]
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(fills[0]["bid"], 0.18)
        self.assertEqual(fak_calls, [])

    def test_floor_skip_stays_early_and_does_not_fill(self):
        ns, events, fak_calls, clock, book = _scrap_harness()
        self._prepare(
            ns, book,
            (0.40, 40.0, [{"price": "0.40", "size": "40"}]),
            (0.60, 80.0, [{"price": "0.60", "size": "80"}]),
        )
        end = clock["now"] + 300.0
        intent = _open_scrap_bag(end)
        state = {"intents": {"cid-floor": intent}}
        ns["remember_persisted_state"](state)
        cfg = self._cfg(sell_threshold=0.02)
        ns["_manage_sells_locked"](cfg, state, object())
        book["up"] = (0.10, 40.0, [{"price": "0.10", "size": "40"}])
        book["dn"] = (0.90, 80.0, [{"price": "0.90", "size": "80"}])
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        skips = [row for row in events if row["event"] == "shadow_scrap_floor_skip"]
        self.assertEqual(len(skips), 1)
        self.assertAlmostEqual(skips[0]["bid"], 0.10)
        self.assertAlmostEqual(skips[0]["floor"], 0.15)
        self.assertFalse(any(row["event"] == "shadow_scrap_fill" for row in events))
        book["up"] = (0.03, 40.0, [{"price": "0.03", "size": "40"}])
        clock["now"] += 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        self.assertFalse(any(row["event"] == "shadow_scrap_fill" for row in events))
        self.assertEqual(
            [row["mode"] for row in events if row["event"] == "shadow_scrap_mode"],
            ["early"],
        )
        self.assertEqual(fak_calls, [])

    def test_window_end_writes_one_result_line(self):
        import json
        from pathlib import Path

        ns, events, fak_calls, clock, book = _scrap_harness()
        self._prepare(
            ns, book,
            (0.18, 40.0, [{"price": "0.18", "size": "40"}]),
            (0.82, 80.0, [{"price": "0.82", "size": "80"}]),
        )
        end = clock["now"] + 200.0
        intent = _open_scrap_bag(end)
        state = {"intents": {"cid-result": intent}}
        ns["remember_persisted_state"](state)
        cfg = self._cfg()
        ns["_manage_sells_locked"](cfg, state, object())
        intent["sold_loser"] = True
        intent["sold_leg"] = "dn"
        intent["sell_filled"] = 25.0
        intent["sell_fill_px"] = 0.03
        intent["sold_dump"] = True
        intent["sell_dump_leg"] = "up"
        intent["sell_dump_filled"] = 50.0
        intent["sell_dump_fill_px"] = 0.40
        clock["now"] = end + 1.0
        ns["_manage_sells_locked"](cfg, state, object())
        results = [row for row in events if row["event"] == "shadow_bag_result"]
        self.assertEqual(len(results), 1)
        row = results[0]
        self.assertEqual(row["mode"], "early")
        self.assertEqual(row["shadow_leg"], "up")
        self.assertAlmostEqual(row["shadow_size"], 25.0)
        self.assertAlmostEqual(row["est_proceeds"], 4.5)
        self.assertEqual(row["live_scrap_leg"], "dn")
        self.assertAlmostEqual(row["live_scrap_size"], 25.0)
        self.assertAlmostEqual(row["live_scrap_avg_px"], 0.03)
        self.assertTrue(row["live_dump_fired"])
        self.assertEqual(row["live_dump_leg"], "up")
        self.assertAlmostEqual(row["est_scrap_delta_usd"], 3.75)
        self.assertAlmostEqual(row["est_dump_share_delta"], 25.0)
        self.assertAlmostEqual(row["est_dump_cash_delta"], 10.0)
        self.assertIsNone(row["winning_side"])
        self.assertEqual(row["winning_side_reason"], "pending_resolution")
        self.assertIn("live scrap proceeds only", row["assumption"])
        self.assertEqual(fak_calls, [])
        lines = Path(self.log_path).read_text().splitlines()
        self.assertEqual(len(lines), 1)
        saved = json.loads(lines[0])
        self.assertEqual(saved["event"], "shadow_bag_result")
        self.assertEqual(saved["condition_id"], "cid-result")
        self.assertAlmostEqual(saved["est_scrap_delta_usd"], 3.75)


if __name__ == "__main__":
    unittest.main()
