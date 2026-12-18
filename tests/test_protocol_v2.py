"""Polymarket Protocol V2 signing, approvals, redemption, and Data API v2."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address
from py_clob_client_v2.clob_types import CreateOrderOptions
from py_clob_client_v2.config import get_contract_config
from py_clob_client_v2.order_builder.builder import OrderBuilder
from py_clob_client_v2.order_builder.constants import BUY
from py_clob_client_v2.order_utils.model.ctf_exchange_v2_typed_data import (
    CTF_EXCHANGE_V2_DOMAIN_NAME,
    CTF_EXCHANGE_V2_ORDER_STRUCT,
    EIP712_DOMAIN,
)
from py_clob_client_v2.signer import Signer

from buy.chain import ChainReader
from buy.contracts import build_v2_approval_calls, build_v2_redeem_calls
from buy.market import MarketGateway, _parse_event
from buy.mint_redeem import sweep_jobs_from_positions
from buy.presign import PreSignedOrderCache
from buy.protocol import (
    BINARY_MODULE,
    EXCHANGE_V3,
    MAX_UINT256,
    POSITION_MANAGER,
    PUSD,
    RESULT_DENOMINATOR,
    ROUTER,
    classify_position,
    clob_market_order,
    missing_v2_approval_calls,
    remember_market,
    reset_registry,
)

# Resolved btc-updown-5m-1797556500, read from Gamma and BinaryModule.getResult.
LIVE_CONDITION = "0x011ff2a126b3dc65e8015382956e71000d000000000000000000000000000000"
LIVE_UP = "508759674834590608671032325344602937189081795672554604029334496445122740224"
LIVE_DN = "508759674834590608671032325344602937189081795672554604029334496445122740225"
LIVE_RESULT = (
    "0000000000000000000000000000000000000000000000000000000000000020"
    "0000000000000000000000000000000000000000000000000000000000000002"
    "00000000000000000000000000000000000000000000000000000000000f4240"
    "0000000000000000000000000000000000000000000000000000000000000000"
)
EXCHANGE_V2 = "0xE111180000d2663C0091e4f400237545B87B996B"
SIGNER_KEY = "0x" + "11" * 32


def _recover(signed, *, version: str, verifying: str) -> str:
    typed = {
        "primaryType": "Order",
        "types": {"EIP712Domain": EIP712_DOMAIN, "Order": CTF_EXCHANGE_V2_ORDER_STRUCT},
        "domain": {
            "name": CTF_EXCHANGE_V2_DOMAIN_NAME,
            "version": version,
            "chainId": 137,
            "verifyingContract": to_checksum_address(verifying),
        },
        "message": {
            "salt": int(signed.salt),
            "maker": signed.maker,
            "signer": signed.signer,
            "tokenId": int(signed.tokenId),
            "makerAmount": int(signed.makerAmount),
            "takerAmount": int(signed.takerAmount),
            "side": int(signed.side),
            "signatureType": int(signed.signatureType),
            "timestamp": int(signed.timestamp),
            "metadata": bytes.fromhex(str(signed.metadata).removeprefix("0x").zfill(64)),
            "builder": bytes.fromhex(str(signed.builder).removeprefix("0x").zfill(64)),
        },
    }
    return Account.recover_message(encode_typed_data(full_message=typed), signature=signed.signature)


class OrderSigningTests(unittest.TestCase):
    def setUp(self):
        reset_registry()
        self.signer = Signer(SIGNER_KEY, 137)
        self.builder = OrderBuilder(self.signer, funder=self.signer.address())

    def tearDown(self):
        reset_registry()

    def _sign(self, asset_id: str, *, requested_version: int = 2):
        args, version, neg_risk = clob_market_order(
            asset_id, amount=9.7, side=BUY, price=0.97, order_type="FAK"
        )
        signed = self.builder.build_market_order(
            args,
            CreateOrderOptions(tick_size="0.01", neg_risk=neg_risk if neg_risk is not None else False),
            version=version if version is not None else requested_version,
        )
        return args, version, signed

    def test_v2_position_id_signs_exchange_v3_even_if_clob_version_is_2(self):
        remember_market(LIVE_CONDITION, LIVE_UP, LIVE_DN, "v2")
        args, version, signed = self._sign(LIVE_UP, requested_version=2)
        self.assertEqual(version, 3)
        self.assertIsNone(args.token_id)
        self.assertEqual(args.position_id, LIVE_UP)
        self.assertEqual(signed.tokenId, LIVE_UP)
        self.assertEqual(
            get_contract_config(137).exchange_v3.lower(), EXCHANGE_V3.lower()
        )
        self.assertEqual(
            _recover(signed, version="3", verifying=EXCHANGE_V3),
            self.signer.address(),
        )
        self.assertNotEqual(
            _recover(signed, version="2", verifying=EXCHANGE_V2),
            self.signer.address(),
        )

    def test_v1_token_id_keeps_exchange_version_2(self):
        args, version, signed = self._sign("12345", requested_version=2)
        self.assertIsNone(version)
        self.assertEqual(args.token_id, "12345")
        self.assertIsNone(args.position_id)
        self.assertEqual(
            _recover(signed, version="2", verifying=EXCHANGE_V2),
            self.signer.address(),
        )

    def test_presign_uses_position_id_for_a_v2_asset(self):
        remember_market(LIVE_CONDITION, LIVE_UP, LIVE_DN, "v2")
        built = []

        class DummyBuilder:
            def build_market_order(self, args, options, version=2):
                built.append((args.token_id, args.position_id, version, options.neg_risk))
                return {"signed": True}

        cache = PreSignedOrderCache()
        client = SimpleNamespace(builder=DummyBuilder(), builder_config=None, signer=None, creds=None)
        cache.presign_market_order(
            client, LIVE_UP, "BUY", 9.7, 0.97, tick_size="0.01", neg_risk=True, version=2
        )
        self.assertEqual(built, [(None, LIVE_UP, 3, False)])


class ApprovalTests(unittest.TestCase):
    def test_missing_allowances_approve_max_pusd_and_position_manager(self):
        calls = build_v2_approval_calls(
            pusd_address=PUSD,
            exchange_v3=EXCHANGE_V3,
            position_manager=POSITION_MANAGER,
            router=ROUTER,
            allowance=1_000_000,
            exchange_approved=False,
            router_approved=False,
        )
        self.assertEqual(
            [call.to.lower() for call in calls],
            [PUSD.lower(), POSITION_MANAGER.lower(), POSITION_MANAGER.lower()],
        )
        spender, amount = decode(["address", "uint256"], bytes.fromhex(calls[0].data[10:]))
        self.assertEqual(spender.lower(), EXCHANGE_V3.lower())
        self.assertEqual(amount, MAX_UINT256)
        self.assertEqual(calls[0].data[:10], "0x" + keccak(b"approve(address,uint256)")[:4].hex())
        operator, approved = decode(["address", "bool"], bytes.fromhex(calls[1].data[10:]))
        self.assertEqual(operator.lower(), EXCHANGE_V3.lower())
        self.assertTrue(approved)
        operator, approved = decode(["address", "bool"], bytes.fromhex(calls[2].data[10:]))
        self.assertEqual(operator.lower(), ROUTER.lower())
        self.assertTrue(approved)

    def test_max_allowance_and_existing_operators_add_no_calls(self):
        self.assertEqual(
            build_v2_approval_calls(
                pusd_address=PUSD,
                exchange_v3=EXCHANGE_V3,
                position_manager=POSITION_MANAGER,
                router=ROUTER,
                allowance=MAX_UINT256,
                exchange_approved=True,
                router_approved=True,
            ),
            [],
        )

    def test_reader_reports_only_the_missing_approval(self):
        class FakeChain:
            def erc20_allowance(self, token, owner, spender):
                self.allowance = (token, owner, spender)
                return 5

            def is_approved_for_all(self, token, owner, operator):
                return operator.lower() == EXCHANGE_V3.lower()

        calls = missing_v2_approval_calls(FakeChain(), "0x" + "ab" * 20)
        self.assertEqual([call.to.lower() for call in calls], [PUSD.lower(), POSITION_MANAGER.lower()])
        operator, _approved = decode(["address", "bool"], bytes.fromhex(calls[1].data[10:]))
        self.assertEqual(operator.lower(), ROUTER.lower())


class RedeemTests(unittest.TestCase):
    def test_router_redeem_encodes_bytes31_outcome_and_amount(self):
        calls = build_v2_redeem_calls(
            position_manager=POSITION_MANAGER,
            router=ROUTER,
            condition_id=LIVE_CONDITION,
            up_amount=2_500_000,
            dn_amount=1_000_000,
            approve_router=True,
        )
        self.assertEqual(
            [call.to.lower() for call in calls],
            [POSITION_MANAGER.lower(), ROUTER.lower(), ROUTER.lower()],
        )
        selector = "0x" + keccak(b"redeem(bytes31,uint256,uint256)")[:4].hex()
        self.assertTrue(calls[1].data.startswith(selector))
        condition, index, amount = decode(
            ["bytes32", "uint256", "uint256"], bytes.fromhex(calls[1].data[10:])
        )
        self.assertEqual(condition, bytes.fromhex(LIVE_CONDITION[2:]))
        self.assertEqual(condition[-1], 0)
        self.assertEqual((index, amount), (0, 2_500_000))
        _condition, index, amount = decode(
            ["bytes32", "uint256", "uint256"], bytes.fromhex(calls[2].data[10:])
        )
        self.assertEqual((index, amount), (1, 1_000_000))

    def test_zero_leg_is_not_redeemed(self):
        calls = build_v2_redeem_calls(
            position_manager=POSITION_MANAGER,
            router=ROUTER,
            condition_id=LIVE_CONDITION,
            up_amount=0,
            dn_amount=4,
            approve_router=False,
        )
        self.assertEqual(len(calls), 1)
        _condition, index, amount = decode(
            ["bytes32", "uint256", "uint256"], bytes.fromhex(calls[0].data[10:])
        )
        self.assertEqual((index, amount), (1, 4))

    def test_v2_result_decodes_binary_module_get_result(self):
        reader = ChainReader("http://127.0.0.1:9")
        seen = []

        def fake_rpc(method, params):
            seen.append((method, params))
            return "0x" + LIVE_RESULT

        reader._rpc = fake_rpc
        result = reader.v2_result(BINARY_MODULE, LIVE_CONDITION)
        self.assertEqual(result, [RESULT_DENOMINATOR, 0])
        data = seen[0][1][0]["data"]
        self.assertEqual(data[:10], "0x" + keccak(b"getResult(bytes31)")[:4].hex())
        self.assertEqual(data[10:], LIVE_CONDITION[2:])
        self.assertEqual(seen[0][1][0]["to"].lower(), BINARY_MODULE.lower())

    def test_non_canonical_condition_is_rejected(self):
        reader = ChainReader("http://127.0.0.1:9")
        with self.assertRaises(ValueError):
            reader.v2_result(BINARY_MODULE, "0x" + "11" * 32)


class DataApiTests(unittest.TestCase):
    def test_live_btc_position_id_is_v2(self):
        self.assertEqual(classify_position(LIVE_UP, LIVE_CONDITION), "v2")
        self.assertEqual(classify_position("12345", "0x" + "ab" * 32), "v1")

    def test_v2_market_uses_position_ids(self):
        event = {
            "markets": [
                {
                    "conditionId": LIVE_CONDITION,
                    "slug": "btc-updown-5m-1797556500",
                    "question": "Bitcoin Up or Down",
                    "endDate": "2026-12-18T01:15:00Z",
                    "outcomes": "[\"Up\", \"Down\"]",
                    "version": "v2",
                    "clobTokenIds": "[\"111\", \"222\"]",
                    "positionIds": [LIVE_UP, LIVE_DN],
                    "active": True,
                    "closed": True,
                    "acceptingOrders": False,
                    "negRisk": False,
                }
            ]
        }
        markets = list(_parse_event(event, "btc-up-or-down-5m"))
        self.assertEqual(len(markets), 1)
        self.assertEqual(markets[0].protocol, "v2")
        self.assertEqual(markets[0].up_token, LIVE_UP)
        self.assertEqual(markets[0].dn_token, LIVE_DN)

    def test_v1_market_keeps_clob_token_ids(self):
        event = {
            "markets": [
                {
                    "conditionId": "0x" + "cd" * 32,
                    "slug": "btc-updown-5m-1797556500",
                    "question": "Bitcoin Up or Down",
                    "endDate": "2026-12-18T01:15:00Z",
                    "outcomes": "[\"Up\", \"Down\"]",
                    "version": "v1",
                    "clobTokenIds": "[\"111\", \"222\"]",
                    "positionIds": [LIVE_UP, LIVE_DN],
                    "active": True,
                    "closed": False,
                    "acceptingOrders": True,
                }
            ]
        }
        markets = list(_parse_event(event, "btc-up-or-down-5m"))
        self.assertEqual(markets[0].protocol, "v1")
        self.assertEqual((markets[0].up_token, markets[0].dn_token), ("111", "222"))

    def test_positions_unwrap_the_v2_envelope(self):
        pages = [
            {
                "data": [
                    {
                        "token_id": LIVE_UP,
                        "condition_id": LIVE_CONDITION,
                        "current_size": 10.5,
                        "redeemable": False,
                    }
                ],
                "pagination": {"has_more": True, "next_cursor": "cursor-2"},
            },
            {
                "data": [
                    {
                        "token_id": "999",
                        "condition_id": "0x" + "ab" * 32,
                        "current_size": 1,
                    }
                ],
                "pagination": {"has_more": False, "next_cursor": None},
            },
        ]
        calls = []

        class Session:
            def get(self, url, params=None, timeout=None):
                query = dict(params or {})
                calls.append((url, query))
                if query.get("status") == "REDEEMABLE":
                    payload = pages[0]
                else:
                    opened = sum(1 for _url, item in calls if item.get("status") == "OPEN")
                    payload = pages[opened - 1]

                class Response:
                    def raise_for_status(self):
                        return None

                    def json(self):
                        return payload

                return Response()

            def headers(self):
                return {}

        session = Session()
        session.headers = SimpleNamespace(update=lambda *_a, **_k: None)
        gateway = MarketGateway(
            gamma_url="https://gamma.example",
            data_api_url="https://data-api.polymarket.com",
            session=session,
        )
        balances = gateway.positions("0xabc")
        self.assertEqual(balances, {LIVE_UP: 10.5, "999": 1.0})
        self.assertTrue(calls[0][0].endswith("/v2/positions"))
        self.assertEqual(calls[0][1]["status"], "OPEN")
        self.assertNotIn("cursor", calls[0][1])
        self.assertEqual(calls[1][1]["cursor"], "cursor-2")
        redeemable = gateway.redeemable_positions("0xabc")
        self.assertEqual(calls[2][1]["status"], "REDEEMABLE")
        self.assertEqual(redeemable[0]["token_id"], LIVE_UP)

    def test_redeem_sweep_reads_v2_rows(self):
        jobs, neg = sweep_jobs_from_positions(
            [
                {
                    "condition_id": LIVE_CONDITION,
                    "token_id": LIVE_DN,
                    "opposite_token_id": LIVE_UP,
                    "outcome_index": 1,
                    "current_size": 4,
                    "redeemable": True,
                    "negative_risk": False,
                    "slug": "btc-updown-5m-1797556500",
                }
            ]
        )
        self.assertEqual(neg, 0)
        self.assertEqual(jobs[0]["up_token"], LIVE_UP)
        self.assertEqual(jobs[0]["dn_token"], LIVE_DN)
        self.assertEqual(jobs[0]["protocol"], "v2")

    def test_bare_list_is_not_a_positions_payload(self):
        gateway = MarketGateway(
            gamma_url="https://gamma.example",
            data_api_url="https://data-api.polymarket.com",
        )

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return [{"asset": "1", "size": 2}]

        gateway.session = SimpleNamespace(get=lambda *a, **k: Response())
        with self.assertRaises(ValueError):
            gateway.positions("0xabc")


class ApprovalSubmitTests(unittest.TestCase):
    def test_startup_approval_holds_the_relayer_lock(self):
        src = (Path(__file__).resolve().parents[1] / "mintbot.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_sync_v2_approvals"
        )
        held = False
        for node in ast.walk(fn):
            if not isinstance(node, ast.With):
                continue
            locked = any(
                isinstance(item.context_expr, ast.Name) and item.context_expr.id == "RELAY_SUBMIT_LOCK"
                for item in node.items
            )
            if not locked:
                continue
            held = any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "submit_mint_batch"
                for call in ast.walk(node)
            )
        self.assertTrue(held)


if __name__ == "__main__":
    unittest.main()
