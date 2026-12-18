from __future__ import annotations

import itertools
import threading
from typing import Any

import requests
from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address


_thread_sessions = threading.local()


def thread_session(slot: str = "default") -> requests.Session:
    """One keep-alive ``requests.Session`` per calling thread and slot.

    ``requests.Session`` is not safe to share across threads. Book fetches
    run on a 2-thread pool, so each worker keeps its own session. A stale
    pooled connection raises on the next call; callers already skip or
    retry that error and this helper does not add a retry.
    """
    sessions = getattr(_thread_sessions, "sessions", None)
    if sessions is None:
        sessions = {}
        _thread_sessions.sessions = sessions
    key = str(slot or "default")
    session = sessions.get(key)
    if session is None:
        session = requests.Session()
        sessions[key] = session
    return session


def _condition_id_bytes(condition_id: str) -> bytes:
    raw_id = str(condition_id).lower().removeprefix("0x")
    if len(raw_id) != 64:
        raise ValueError("condition_id must be bytes32 hex")
    return bytes.fromhex(raw_id)


class ChainReader:
    """Minimal Polygon eth_call helper for mint prechecks.

    One Session per reader. Mint and sell each construct their own reader
    and call it from that loop's thread only.
    """

    def __init__(self, rpc_url: str, timeout: float = 15.0):
        self.rpc_url = rpc_url
        self.timeout = timeout
        self._ids = itertools.count(1)
        self.session = requests.Session()

    def _rpc(self, method: str, params: list) -> Any:
        response = self.session.post(
            self.rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": method,
                "params": params,
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("error"):
            raise RuntimeError(str(payload["error"]))
        return payload.get("result")

    def _eth_call(self, target: str, data: bytes) -> bytes:
        result = self._rpc(
            "eth_call",
            [{"to": to_checksum_address(target), "data": "0x" + data.hex()}, "latest"],
        )
        if not isinstance(result, str) or not result.startswith("0x"):
            raise RuntimeError("invalid eth_call response")
        return bytes.fromhex(result[2:])

    def erc20_allowance(self, token: str, owner: str, spender: str) -> int:
        """Raw ERC-20 allowance. ``2**256-1`` is the maximum pUSD approval."""
        data = keccak(b"allowance(address,address)")[:4] + encode(
            ["address", "address"],
            [to_checksum_address(owner), to_checksum_address(spender)],
        )
        return int.from_bytes(self._eth_call(token, data), "big")

    def pUSD_balance(self, token: str, owner: str) -> float:
        data = keccak(b"balanceOf(address)")[:4] + encode(
            ["address"], [to_checksum_address(owner)]
        )
        raw = self._eth_call(token, data)
        return int.from_bytes(raw, "big") / 1_000_000

    def position_balance_raw(self, ctf: str, owner: str, token_id: str) -> int:
        """ERC-1155 balance in six-decimal base units. ``ctf`` is the ledger."""
        data = keccak(b"balanceOf(address,uint256)")[:4] + encode(
            ["address", "uint256"],
            [to_checksum_address(owner), int(token_id)],
        )
        return int.from_bytes(self._eth_call(ctf, data), "big")

    def position_balance(self, ctf: str, owner: str, token_id: str) -> float:
        return self.position_balance_raw(ctf, owner, token_id) / 1_000_000

    def v2_result(self, module: str, condition_id: str) -> list[int]:
        """BinaryModule ``getResult(bytes31)``. Empty until the condition resolves.

        A resolved binary result is ``[yes, no]`` summing to 1_000_000.
        The condition word's final byte must be zero; that word is the
        ABI encoding of the ``bytes31`` id.
        """
        raw_id = _condition_id_bytes(condition_id)
        if raw_id[-1] != 0:
            raise ValueError("v2 condition id must be bytes31 (final byte zero)")
        data = keccak(b"getResult(bytes31)")[:4] + raw_id
        raw = self._eth_call(module, data)
        if len(raw) < 64:
            return []
        values = decode(["uint256[]"], raw)[0]
        return [int(value) for value in values]

    def outcome_slot_count(self, ctf: str, condition_id: str) -> int:
        raw_id = condition_id.lower().removeprefix("0x")
        if len(raw_id) != 64:
            raise ValueError("condition_id must be bytes32 hex")
        data = keccak(b"getOutcomeSlotCount(bytes32)")[:4] + encode(
            ["bytes32"], [bytes.fromhex(raw_id)]
        )
        raw = self._eth_call(ctf, data)
        return int.from_bytes(raw, "big")

    def payout_denominator(self, ctf: str, condition_id: str) -> int:
        """CTF ``payoutDenominator``. Zero until the condition is resolved."""
        data = keccak(b"payoutDenominator(bytes32)")[:4] + encode(
            ["bytes32"], [_condition_id_bytes(condition_id)]
        )
        return int.from_bytes(self._eth_call(ctf, data), "big")

    def payout_numerator(self, ctf: str, condition_id: str, index: int) -> int:
        data = keccak(b"payoutNumerators(bytes32,uint256)")[:4] + encode(
            ["bytes32", "uint256"], [_condition_id_bytes(condition_id), int(index)]
        )
        return int.from_bytes(self._eth_call(ctf, data), "big")

    def is_approved_for_all(self, ctf: str, owner: str, operator: str) -> bool:
        data = keccak(b"isApprovedForAll(address,address)")[:4] + encode(
            ["address", "address"],
            [to_checksum_address(owner), to_checksum_address(operator)],
        )
        return int.from_bytes(self._eth_call(ctf, data), "big") != 0

    def has_contract(self, address: str) -> bool:
        code = self._rpc("eth_getCode", [to_checksum_address(address), "latest"])
        return isinstance(code, str) and code not in ("0x", "0x0", "")
