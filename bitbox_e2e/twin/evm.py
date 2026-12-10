"""Local EVM chains: one anvil per chain id, on the fixed ports in bitbox_e2e.domain.chains."""

import http.client
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import IO
from urllib.parse import urlsplit

from pydantic import BaseModel

from bitbox_e2e.domain import ANVIL_PORTS, CHAINS
from bitbox_e2e.domain.driver_schema import JsonValue
from bitbox_e2e.twin._proc import is_port_free, stop_process, wait_until

__all__ = ["DEFAULT_FUNDS_WEI", "AnvilCluster", "RpcError", "rpc_call"]

DEFAULT_FUNDS_WEI = 100 * 10**18


class RpcError(RuntimeError):
    pass


class _RpcResponse(BaseModel):
    result: JsonValue = None
    error: JsonValue = None


def rpc_call(url: str, method: str, params: list[JsonValue]) -> JsonValue:
    """One JSON-RPC call; raises RpcError when the node answers with an error."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname or "127.0.0.1", parts.port, timeout=30)
    try:
        conn.request("POST", parts.path or "/", body, {"content-type": "application/json"})
        reply = _RpcResponse.model_validate_json(conn.getresponse().read())
    finally:
        conn.close()
    if reply.error is not None:
        raise RpcError(f"{method}: {reply.error}")
    return reply.result


class AnvilCluster:
    """An EvmTwin. Starts one anvil per entry of `ports` (chain id -> port), all of them or
    none: a failed start stops what already runs. close() is idempotent."""

    def __init__(
        self,
        anvil_bin: Path,
        out_dir: Path,
        *,
        ports: Mapping[int, int] = ANVIL_PORTS,
        base_fee_wei: int = 10**9,
        timeout_s: float = 30.0,
    ) -> None:
        self._ports = dict(ports)
        self._procs: list[subprocess.Popen[bytes]] = []
        self._logs: list[IO[bytes]] = []
        busy = sorted(p for p in self._ports.values() if not is_port_free(p))
        if busy:
            raise RuntimeError(f"ports {busy} busy on 127.0.0.1; is another run using them?")
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            for chain_id, port in self._ports.items():
                self._spawn(anvil_bin, out_dir, chain_id, port, base_fee_wei)
            for chain_id in self._ports:
                self._wait_ready(chain_id, timeout_s)
        except BaseException:
            self.close()
            raise

    def _spawn(
        self, anvil_bin: Path, out_dir: Path, chain_id: int, port: int, base_fee_wei: int
    ) -> None:
        log = (out_dir / f"anvil-{chain_id}.log").open("wb")
        self._logs.append(log)
        argv = [str(anvil_bin), "--chain-id", str(chain_id), "--port", str(port)]
        argv += ["--host", "127.0.0.1", "--block-base-fee-per-gas", str(base_fee_wei)]
        self._procs.append(subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT))

    def _wait_ready(self, chain_id: int, timeout_s: float) -> None:
        def ready() -> bool:
            for proc in self._procs:
                if proc.poll() is not None:
                    raise RuntimeError(f"anvil exited with {proc.returncode}; see its log")
            return self.rpc_call(chain_id, "eth_chainId", []) == hex(chain_id)

        wait_until(ready, f"anvil for chain {chain_id}", timeout_s)

    def __enter__(self) -> "AnvilCluster":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def chain_ids(self) -> frozenset[int]:
        return frozenset(self._ports)

    def rpc_url(self, chain_id: int, /) -> str:
        return f"http://127.0.0.1:{self._ports[chain_id]}"

    def rpc_call(self, chain_id: int, method: str, params: list[JsonValue]) -> JsonValue:
        return rpc_call(self.rpc_url(chain_id), method, params)

    def fund_account(
        self, chain_id: int, address: str, amount_wei: int = DEFAULT_FUNDS_WEI
    ) -> None:
        _ = self.rpc_call(chain_id, "anvil_setBalance", [address, hex(amount_wei)])

    def deploy_test_token(
        self, chain_id: int, runtime_hex_path: Path, *, contract_address: str | None = None
    ) -> str:
        """Puts the test token's runtime code (rabby/fixtures/TestToken.runtime.hex) at the
        chain's real USDC address, or `contract_address`; returns the address."""
        address = contract_address or CHAINS[chain_id].usdc_contract
        if address is None:
            raise ValueError(f"chain {chain_id} has no token address; pass contract_address")
        code = runtime_hex_path.read_text().strip()
        _ = self.rpc_call(chain_id, "anvil_setCode", [address, code])
        return address

    def close(self) -> None:
        for proc in self._procs:
            stop_process(proc)
        self._procs.clear()
        for log in self._logs:
            log.close()
        self._logs.clear()
