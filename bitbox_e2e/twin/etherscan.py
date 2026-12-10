"""The BitBoxApp's Etherscan proxy (etherscan-api.shiftcrypto.io), answered from local anvils.

It enforces the real proxy's request rules, probed with read-only calls on 2026-11-23, because
those are what the app's client can get wrong (bitbox-wallet-app#4579):
- The chain comes from the URL query (`chainId` or `chainid`). A POST that has it only in the
  body works for chain 1 and gets UNSUPPORTED for any other chain.
- A GET whose path and query are longer than MAX_GET_TARGET gets 414.
"""

import json
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Annotated, Literal, assert_never

import aiohttp
from pydantic import BaseModel, Field, ValidationError

from bitbox_e2e.domain import StrictModel
from bitbox_e2e.domain.driver_schema import JsonValue

__all__ = [
    "CHAIN_HELP",
    "HOST",
    "MAX_GET_TARGET",
    "MISSING",
    "UNSUPPORTED",
    "AsyncEtherscanResponder",
    "EtherscanCheck",
    "EtherscanLog",
    "EtherscanReply",
    "InvalidChain",
    "UriTooLarge",
    "ValidChain",
    "check_etherscan_request",
]

HOST = "etherscan-api.shiftcrypto.io"
MAX_GET_TARGET = 8147
CHAIN_HELP = "please see https://api.etherscan.io/v2/chainlist for the list of supported chainids"
MISSING = f"Missing chainid parameter (required for v2 api), {CHAIN_HELP}"
UNSUPPORTED = f"Missing or unsupported chainid parameter (required for v2 api), {CHAIN_HELP}"
FUNDS_WEI = 100 * 10**18
# A fixed gas market in gwei, like Etherscan's gas oracle; anvil's base fee is set to match.
GAS_ORACLE: dict[str, JsonValue] = {
    "SafeGasPrice": "1",
    "ProposeGasPrice": "1.5",
    "FastGasPrice": "2",
    "suggestBaseFee": "1",
    "gasUsedRatio": "0.5",
}
NO_TXS: dict[str, JsonValue] = {"status": "0", "message": "No transactions found", "result": []}

ChainSource = Literal["url", "body"]


class ValidChain(StrictModel):
    kind: Literal["valid"] = "valid"
    chain: str
    source: ChainSource


class UriTooLarge(StrictModel):
    kind: Literal["uri_too_large"] = "uri_too_large"
    chain: str | None = None
    source: ChainSource | None = None


class InvalidChain(StrictModel):
    kind: Literal["invalid"] = "invalid"
    message: str
    chain: str | None = None
    source: ChainSource | None = None


EtherscanCheck = Annotated[ValidChain | UriTooLarge | InvalidChain, Field(discriminator="kind")]


def check_etherscan_request(
    method: str,
    target: str,
    query: Mapping[str, str],
    body: Mapping[str, str],
    chains: Collection[str],
) -> EtherscanCheck:
    """How the real proxy treats one request. `target` is the path with its query."""
    chain, source = query.get("chainId") or query.get("chainid"), "url"
    if not chain and method == "POST" and (chain := body.get("chainId") or body.get("chainid")):
        source = "body"
    if method == "GET" and len(target) > MAX_GET_TARGET:
        return UriTooLarge(chain=chain or None, source=source if chain else None)
    if not chain:
        return InvalidChain(message=MISSING)
    if (source == "body" and chain != "1") or chain not in chains:
        return InvalidChain(message=UNSUPPORTED, chain=chain, source=source)
    return ValidChain(chain=chain, source=source)


class EtherscanLog(StrictModel):
    """One request as the requests log records it."""

    t: float
    method: str
    chain: str | None
    chain_in: ChainSource | None
    module: str | None
    action: str | None
    target_length: int
    error: str | None = None


class EtherscanReply(StrictModel):
    status: int
    body: bytes
    content_type: str
    log: EtherscanLog


class _Rpc(BaseModel):
    result: JsonValue = None
    error: JsonValue = None


class _Tx(BaseModel):
    hash: str
    blockNumber: str | None
    blockHash: str | None
    transactionIndex: str | None
    from_: str = Field(alias="from")
    to: str | None = None
    value: str
    gas: str
    nonce: str
    input: str


class _Receipt(BaseModel):
    status: str
    effectiveGasPrice: str
    cumulativeGasUsed: str
    gasUsed: str
    contractAddress: str | None = None


def _ok(result: JsonValue) -> dict[str, JsonValue]:
    return {"status": "1", "message": "OK", "result": result}


def _notok(message: str) -> dict[str, JsonValue]:
    return {"status": "0", "message": "NOTOK", "result": message}


def _dec(hex_value: JsonValue) -> str:
    """A JSON-RPC hex quantity as the decimal string Etherscan uses."""
    if not isinstance(hex_value, str):
        raise TypeError(f"expected a hex quantity, got {hex_value!r}")
    return str(int(hex_value, 16))


def _proxy_call(action: str, p: Mapping[str, str]) -> tuple[str, list[JsonValue]] | None:
    """Etherscan `module=proxy` parameters as a JSON-RPC call."""
    tag = p.get("tag", "latest")
    tx: dict[str, JsonValue] = {
        k: p[k] for k in ("from", "to", "value", "gas", "gasPrice", "data") if k in p
    }
    calls: dict[str, list[JsonValue]] = {
        "eth_blockNumber": [],
        "eth_gasPrice": [],
        "eth_getBlockByNumber": [tag, p.get("boolean") == "true"],
        "eth_getTransactionByHash": [p.get("txhash")],
        "eth_getTransactionReceipt": [p.get("txhash")],
        "eth_getTransactionCount": [p.get("address"), tag],
        "eth_getCode": [p.get("address"), tag],
        "eth_sendRawTransaction": [p.get("hex")],
        "eth_call": [tx, tag],
        "eth_estimateGas": [tx],
    }
    return (action, calls[action]) if action in calls else None


def _error_of(res: Mapping[str, JsonValue]) -> str | None:
    if res.get("status") == "0" and res.get("message") == "NOTOK":
        return str(res.get("result"))
    error = res.get("error")
    return str(error.get("message")) if isinstance(error, dict) else None


def _reply(
    status: int, body: bytes, content_type: str, log: EtherscanLog, error: str | None
) -> EtherscanReply:
    log = log.model_copy(update={"error": error})
    return EtherscanReply(status=status, body=body, content_type=content_type, log=log)


_ANVIL_ERRORS = (aiohttp.ClientError, OSError, TimeoutError, ValidationError, TypeError)
type _Handler = Callable[[str, Mapping[str, str]], Awaitable[dict[str, JsonValue]]]


class AsyncEtherscanResponder:
    """Answers Etherscan API requests from anvil over JSON-RPC, without blocking the proxy's
    event loop. `rpc_urls` maps chain id (as the API spells it, e.g. "1") to an anvil URL.
    Accounts the app asks about are funded once, so app runs see a balance."""

    def __init__(self, rpc_urls: Mapping[str, str]) -> None:
        self._urls = dict(rpc_urls)
        self._session: aiohttp.ClientSession | None = None
        self._funded: set[tuple[str, str]] = set()
        self._sent: dict[str, list[str]] = {}  # chain -> tx hashes broadcast here, for txlist
        self._handlers: dict[tuple[str, str], _Handler] = {
            ("account", "balance"): self._balance,
            ("account", "balancemulti"): self._balance,
            ("account", "txlist"): self._txlist,
            ("account", "tokentx"): self._no_txs,
            ("account", "txlistinternal"): self._no_txs,
            ("gastracker", "gasoracle"): self._gas_oracle,
            ("block", "getblocknobytime"): self._block_number,
        }

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def rpc(self, chain: str, method: str, params: list[JsonValue]) -> _Rpc:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        payload = {"jsonrpc": "2.0", "id": 83, "method": method, "params": params}
        async with self._session.post(self._urls[chain], json=payload) as resp:
            return _Rpc.model_validate_json(await resp.read())

    async def _result(self, chain: str, method: str, params: list[JsonValue]) -> JsonValue:
        return (await self.rpc(chain, method, params)).result

    async def _fund(self, chain: str, addresses: Collection[str | None]) -> None:
        for a in filter(None, addresses):
            if (chain, a.lower()) in self._funded:
                continue
            self._funded.add((chain, a.lower()))
            if _dec(await self._result(chain, "eth_getBalance", [a, "latest"])) == "0":
                _ = await self._result(chain, "anvil_setBalance", [a, hex(FUNDS_WEI)])

    async def _balance(self, chain: str, p: Mapping[str, str]) -> dict[str, JsonValue]:
        addresses = p.get("address", "").split(",")
        await self._fund(chain, addresses)
        tag = p.get("tag", "latest")
        bal = {a: _dec(await self._result(chain, "eth_getBalance", [a, tag])) for a in addresses}
        if p.get("action") == "balance":
            return _ok(bal[addresses[0]])
        return _ok([{"account": a, "balance": b} for a, b in bal.items()])

    async def _no_txs(self, _chain: str, _p: Mapping[str, str]) -> dict[str, JsonValue]:
        return NO_TXS

    async def _block_number(self, chain: str, _p: Mapping[str, str]) -> dict[str, JsonValue]:
        return _ok(_dec(await self._result(chain, "eth_blockNumber", [])))

    async def _gas_oracle(self, chain: str, _p: Mapping[str, str]) -> dict[str, JsonValue]:
        head = _dec(await self._result(chain, "eth_blockNumber", []))
        return _ok({"LastBlock": head, **GAS_ORACLE})

    async def _tx_row(self, chain: str, h: str, head: int) -> dict[str, JsonValue] | None:
        tx_json = await self._result(chain, "eth_getTransactionByHash", [h])
        rc_json = await self._result(chain, "eth_getTransactionReceipt", [h])
        if tx_json is None or rc_json is None:
            return None
        tx, rc = _Tx.model_validate(tx_json), _Receipt.model_validate(rc_json)
        block = await self._result(chain, "eth_getBlockByNumber", [tx.blockNumber, False])
        stamp = block.get("timestamp") if isinstance(block, dict) else None
        n = int(_dec(tx.blockNumber))
        return {
            "blockNumber": str(n),
            "timeStamp": _dec(stamp),
            "hash": h,
            "nonce": _dec(tx.nonce),
            "blockHash": tx.blockHash,
            "transactionIndex": _dec(tx.transactionIndex),
            "from": tx.from_,
            "to": tx.to or "",
            "value": _dec(tx.value),
            "gas": _dec(tx.gas),
            "gasPrice": _dec(rc.effectiveGasPrice),
            "isError": "0" if rc.status == "0x1" else "1",
            "txreceipt_status": _dec(rc.status),
            "input": tx.input,
            "contractAddress": rc.contractAddress or "",
            "cumulativeGasUsed": _dec(rc.cumulativeGasUsed),
            "gasUsed": _dec(rc.gasUsed),
            "confirmations": str(head - n + 1),
            "methodId": tx.input[:10] if len(tx.input) >= 10 else "0x",
            "functionName": "",
        }

    async def _txlist(self, chain: str, p: Mapping[str, str]) -> dict[str, JsonValue]:
        address = p.get("address", "").lower()
        await self._fund(chain, [address])
        head = int(_dec(await self._result(chain, "eth_blockNumber", [])))
        rows: list[JsonValue] = []
        for h in self._sent.get(chain, []):
            row = await self._tx_row(chain, h, head)
            if row is not None and address in (str(row["from"]).lower(), str(row["to"]).lower()):
                rows.append(row)
        return _ok(rows) if rows else NO_TXS

    async def answer(self, chain: str, p: Mapping[str, str]) -> dict[str, JsonValue]:
        action = p.get("action", "")
        if p.get("module") == "proxy" and (call := _proxy_call(action, p)) is not None:
            await self._fund(chain, [p.get("address"), p.get("from")])
            res = await self.rpc(chain, *call)
            if action == "eth_sendRawTransaction" and isinstance(res.result, str):
                self._sent.setdefault(chain, []).append(res.result)
            out: dict[str, JsonValue] = {"jsonrpc": "2.0", "id": 83}
            return out | ({"error": res.error} if res.error is not None else {"result": res.result})
        handler = self._handlers.get((p.get("module", ""), action))
        if handler is None:
            return _notok("Error! Missing Or invalid Action name")
        return await handler(chain, p)

    async def handle(
        self, method: str, target: str, query: Mapping[str, str], body: Mapping[str, str]
    ) -> EtherscanReply:
        """One request to the Etherscan host, as status, body and its log entry."""
        check = check_etherscan_request(method, target, query, body, self._urls)
        params = {**body, **query}
        log = EtherscanLog(
            t=round(time.time(), 3),
            method=method,
            chain=check.chain,
            chain_in=check.source,
            module=params.get("module"),
            action=params.get("action"),
            target_length=len(target),
        )
        match check:
            case UriTooLarge():
                html = b"<html><head><title>414 Request-URI Too Large</title></head></html>"
                return _reply(414, html, "text/html", log, "414 Request-URI Too Large")
            case InvalidChain(message=message):
                res = _notok(message)
            case ValidChain(chain=chain):
                try:
                    res = await self.answer(chain, params)
                except _ANVIL_ERRORS as e:
                    # An anvil failure reaches the app as a 500, like a broken upstream would.
                    return _reply(500, str(e).encode(), "text/plain", log, f"500 {e}")
            case _:
                assert_never(check)
        return _reply(200, json.dumps(res).encode(), "application/json", log, _error_of(res))
