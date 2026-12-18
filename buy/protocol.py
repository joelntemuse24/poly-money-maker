"""Polymarket Protocol V2 identifiers and order routing.

CLOB ``/version`` reports the CTF exchange generation (2 on Polygon). A Gamma
market with ``version == "v2"`` trades a PositionManager id and must be
signed against ExchangeV3, domain version ``"3"``. ``py_clob_client_v2``
selects that exchange when the order is built with ``position_id``.

The registry is filled when a market or position row is seen. The sniper
order path only reads it.
"""

from __future__ import annotations

from typing import Any, Optional

from py_clob_client_v2.clob_types import MarketOrderArgs

from buy.contracts import MAX_UINT256, ContractCall, build_v2_approval_calls

# Polygon addresses. ExchangeV3 matches py_clob_client_v2's contract config
# and the on-chain Exchange proxy. PositionManager, Router, and BinaryModule
# are the Protocol V2 proxies from the Polymarket contract list.
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
EXCHANGE_V3 = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
POSITION_MANAGER = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
ROUTER = "0x12121212006e4CD160D18e3f00711DA5c3372600"
BINARY_MODULE = "0x1000008dD9001B968442c1000017eaE6E0dA00Ba"
RESULT_DENOMINATOR = 1_000_000
CONDITIONAL_V2 = "CONDITIONAL-V2"

_V2_MODULES = frozenset({1, 2, 3})
_v2_assets: set[str] = set()
_v2_conditions: set[str] = set()


def reset_registry() -> None:
    _v2_assets.clear()
    _v2_conditions.clear()


def remember_market(condition_id: Any, up_token: Any, dn_token: Any, protocol: Any) -> None:
    """Remember a discovered market so later orders and balance reads stay local."""
    if str(protocol or "").lower() != "v2":
        return
    cid = str(condition_id or "").lower()
    if cid:
        _v2_conditions.add(cid)
    for token in (up_token, dn_token):
        text = str(token or "")
        if text:
            _v2_assets.add(text)


def is_v2_asset(asset_id: Any) -> bool:
    return str(asset_id or "") in _v2_assets


def is_v2_condition(condition_id: Any) -> bool:
    return str(condition_id or "").lower() in _v2_conditions


def classify_position(token_id: Any, condition_id: Any) -> str:
    """``v2`` when the position id is the condition id plus an outcome byte.

    Binary, neg-risk, and combinatorial ids carry the module in the top
    byte and the outcome in the low byte. The condition id is that value
    with the outcome byte cleared.
    """
    try:
        position = int(str(token_id))
        text = str(condition_id).lower()
        condition = int(text, 16) if text.startswith("0x") else int(text)
    except (TypeError, ValueError):
        return "v1"
    if position < 0 or condition < 0:
        return "v1"
    if (position >> 248) not in _V2_MODULES:
        return "v1"
    if (condition & 0xFF) != 0:
        return "v1"
    if (position & ~0xFF) != condition:
        return "v1"
    return "v2"


def note_position(row: Any) -> str:
    """Classify one Data API v2 row and remember it when it is V2."""
    if not isinstance(row, dict):
        return "v1"
    protocol = classify_position(row.get("token_id"), row.get("condition_id"))
    if protocol == "v2":
        remember_market(
            row.get("condition_id"),
            row.get("token_id"),
            row.get("opposite_token_id"),
            "v2",
        )
    return protocol


def outcome_ledger(asset_id: Any, ctf_address: str) -> str:
    """ERC-1155 contract that holds this outcome. V2 uses PositionManager."""
    if is_v2_asset(asset_id):
        return POSITION_MANAGER
    return str(ctf_address)


def conditional_asset_type(asset_id: Any) -> str:
    """CLOB balance-allowance asset type. V2 positions are ``CONDITIONAL-V2``."""
    if is_v2_asset(asset_id):
        return CONDITIONAL_V2
    return "CONDITIONAL"


def order_asset_fields(asset_id: Any) -> dict[str, str]:
    """Exactly one of ``position_id`` (V2) or ``token_id`` (CTF)."""
    text = str(asset_id)
    if is_v2_asset(text):
        return {"position_id": text}
    return {"token_id": text}


def clob_market_order(
    asset_id: Any,
    *,
    amount: float,
    side: Any,
    price: float,
    order_type: Any,
) -> tuple[MarketOrderArgs, Optional[int], Optional[bool]]:
    """Market-order args plus the exchange version the hot path must use.

    A V2 asset returns version ``3`` and ``neg_risk=False``. Those values
    are local: the caller must not read CLOB ``/version`` or neg-risk for
    them. A CTF asset returns ``(args, None, None)`` and the caller keeps
    its existing version lookup.
    """
    fields = order_asset_fields(asset_id)
    args = MarketOrderArgs(
        amount=float(amount),
        side=side,
        price=float(price),
        order_type=order_type,
        **fields,
    )
    if "position_id" in fields:
        return args, 3, False
    return args, None, None


def missing_v2_approval_calls(chain: Any, funder: str) -> list[ContractCall]:
    """Approvals still required for max pUSD spend and V2 position transfer."""
    allowance = int(chain.erc20_allowance(PUSD, funder, EXCHANGE_V3))
    exchange_approved = bool(chain.is_approved_for_all(POSITION_MANAGER, funder, EXCHANGE_V3))
    router_approved = bool(chain.is_approved_for_all(POSITION_MANAGER, funder, ROUTER))
    return build_v2_approval_calls(
        pusd_address=PUSD,
        exchange_v3=EXCHANGE_V3,
        position_manager=POSITION_MANAGER,
        router=ROUTER,
        allowance=allowance,
        exchange_approved=exchange_approved,
        router_approved=router_approved,
    )
