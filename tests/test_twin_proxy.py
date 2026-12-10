"""Gateway: Etherscan rules and responder, Rabby fixture replay, egress policy, mitmdump."""

import asyncio
import base64
import gzip
import json
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

import pytest
from mitmproxy import http
from mitmproxy.flow import Error
from mitmproxy.test import tflow

from bitbox_e2e.twin import etherscan as es
from bitbox_e2e.twin._proc import free_port
from bitbox_e2e.twin.proxy import (
    AliasEntry,
    BinaryResponse,
    EgressPolicy,
    GatewayAddon,
    GatewayConfig,
    MitmGatewayProxy,
    RabbyFixtureStore,
    TextResponse,
    exact_key,
    is_replayed_host,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "rabby" / "fixtures" / "rabby-api.json.gz"
CHAINS = {"1": "http://unused", "11155111": "http://unused"}

# --- Etherscan request rules (bitbox-wallet-app#4579) -----------------------------------------


def test_chain_in_the_url_works_for_get_and_post():
    q = {"chainId": "11155111"}
    assert es.check_etherscan_request("GET", "/v2/api?chainId=11155111", q, {}, CHAINS) == (
        es.ValidChain(chain="11155111", source="url")
    )
    res = es.check_etherscan_request("POST", "/v2/api?chainId=11155111", q, {"module": "x"}, CHAINS)
    assert isinstance(res, es.ValidChain)


def test_chain_only_in_a_post_body_works_for_mainnet_only():
    assert es.check_etherscan_request("POST", "/v2/api", {}, {"chainId": "1"}, CHAINS) == (
        es.ValidChain(chain="1", source="body")
    )
    assert es.check_etherscan_request("POST", "/v2/api", {}, {"chainId": "11155111"}, CHAINS) == (
        es.InvalidChain(message=es.UNSUPPORTED, chain="11155111", source="body")
    )


def test_missing_or_unknown_chain_is_an_error():
    assert es.check_etherscan_request("GET", "/v2/api?module=proxy", {}, {}, CHAINS) == (
        es.InvalidChain(message=es.MISSING)
    )
    res = es.check_etherscan_request("GET", "/v2/api?chainId=999", {"chainId": "999"}, {}, CHAINS)
    assert res == es.InvalidChain(message=es.UNSUPPORTED, chain="999", source="url")


def test_too_long_get_is_414():
    target = "/v2/api?chainId=1&data=" + "0" * es.MAX_GET_TARGET
    get = es.check_etherscan_request("GET", target, {"chainId": "1"}, {}, CHAINS)
    assert get == es.UriTooLarge(chain="1", source="url")
    post = es.check_etherscan_request("POST", target, {"chainId": "1"}, {}, CHAINS)
    assert isinstance(post, es.ValidChain)


# --- Etherscan responder against a mock JSON-RPC node ---------------------------------------

TX_HASH = "0x" + "ab" * 32
OWNER = "0x416e88840eb6353e49252da2a2c140ea1f969d1a"


class MockNode:
    """Just enough of anvil's JSON-RPC for the responder."""

    def __init__(self) -> None:
        self.balances: dict[str, int] = {}
        self.calls: list[str] = []

    def answer(self, method: str, params: list) -> object:
        self.calls.append(method)
        tx = {
            "hash": TX_HASH, "blockNumber": "0x5", "blockHash": "0x" + "cd" * 32,
            "transactionIndex": "0x0", "from": OWNER, "to": "0x" + "11" * 20, "value": "0x10",
            "gas": "0x5208", "nonce": "0x0", "input": "0x",
        }  # fmt: skip
        receipt = {
            "status": "0x1", "effectiveGasPrice": "0x3b9aca00", "cumulativeGasUsed": "0x5208",
            "gasUsed": "0x5208", "contractAddress": None,
        }  # fmt: skip
        table = {
            "eth_getBalance": lambda: hex(self.balances.get(params[0], 0)),
            "anvil_setBalance": lambda: self.balances.__setitem__(params[0], int(params[1], 16)),
            "eth_blockNumber": lambda: "0x7",
            "eth_sendRawTransaction": lambda: TX_HASH,
            "eth_getTransactionByHash": lambda: tx,
            "eth_getTransactionReceipt": lambda: receipt,
            "eth_getBlockByNumber": lambda: {"timestamp": "0x6553f100"},
        }
        return table[method]()


@pytest.fixture
def node():
    mock = MockNode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["content-length"])))
            out = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": mock.answer(req["method"], req["params"]),
                }
            )
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(out.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    mock.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield mock
    server.shutdown()


def _get(responder: es.AsyncEtherscanResponder, **query: str) -> es.EtherscanReply:
    target = "/v2/api?" + urlencode(query)
    return asyncio.run(_handle(responder, "GET", target, query))


async def _handle(responder, method, target, query, body=None):
    try:
        return await responder.handle(method, target, query, body or {})
    finally:
        await responder.close()


def test_responder_answers_from_the_node_and_funds_accounts(node):
    responder = es.AsyncEtherscanResponder({"1": node.url})
    reply = _get(responder, chainid="1", module="account", action="balance", address=OWNER)
    assert reply.status == 200
    assert json.loads(reply.body) == {"status": "1", "message": "OK", "result": str(es.FUNDS_WEI)}
    assert reply.log.chain == "1" and reply.log.error is None
    oracle = json.loads(_get(responder, chainid="1", module="gastracker", action="gasoracle").body)
    assert oracle["result"]["LastBlock"] == "7"
    block = _get(responder, chainid="1", module="proxy", action="eth_blockNumber")
    assert json.loads(block.body) == {"jsonrpc": "2.0", "id": 83, "result": "0x7"}


def test_responder_lists_transactions_it_broadcast(node):
    responder = es.AsyncEtherscanResponder({"1": node.url})

    async def run():
        try:
            await responder.handle(
                "GET",
                "/",
                {
                    "chainid": "1",
                    "module": "proxy",
                    "action": "eth_sendRawTransaction",
                    "hex": "0x01",
                },
                {},
            )
            return await responder.handle(
                "GET",
                "/",
                {"chainid": "1", "module": "account", "action": "txlist", "address": OWNER},
                {},
            )
        finally:
            await responder.close()

    rows = json.loads(asyncio.run(run()).body)["result"]
    assert [(r["hash"], r["blockNumber"], r["confirmations"], r["gasPrice"]) for r in rows] == [
        (TX_HASH, "5", "3", "1000000000")
    ]


def test_responder_errors_are_logged(node):
    responder = es.AsyncEtherscanResponder({"1": node.url})
    unknown = _get(responder, chainid="1", module="nope", action="nope")
    assert json.loads(unknown.body)["message"] == "NOTOK"
    assert unknown.log.error == "Error! Missing Or invalid Action name"
    missing = _get(responder, module="account", action="balance")
    assert missing.log.error == es.MISSING
    too_long = _get(responder, chainid="1", data="0" * es.MAX_GET_TARGET)
    assert too_long.status == 414 and too_long.log.error.startswith("414")
    down = es.AsyncEtherscanResponder({"1": f"http://127.0.0.1:{free_port()}"})
    broken = _get(down, chainid="1", module="block", action="getblocknobytime")
    assert broken.status == 500 and broken.log.error.startswith("500")


# --- Rabby fixture ----------------------------------------------------------------------------


def test_exact_key_normalizes_json_body_key_order():
    k1 = exact_key("POST", "api.rabby.io", "/v1/tx/pre_exec", b'{"b": 2, "a": {"y": 1, "x": 0}}')
    k2 = exact_key("POST", "api.rabby.io", "/v1/tx/pre_exec", b'{"a":{"x":0,"y":1},"b":2}')
    k3 = exact_key("POST", "api.rabby.io", "/v1/tx/pre_exec", b'{"a":{"x":9,"y":1},"b":2}')
    assert k1 == k2 != k3


def test_exact_key_strips_chrome_extension_query_params():
    def key(path: str) -> str:
        return exact_key("GET", "api.rabby.io", path, b"")

    k1 = key("/v1/user/addr?b=2&origin=chrome-extension://aaaa&a=1")
    k2 = key("/v1/user/addr?a=1&b=2&origin=chrome-extension://bbbb")
    assert k1 == k2 == key("/v1/user/addr?a=1&b=2")
    assert key("/v1/user/addr?a=1&b=2&origin=https://example.com") != k1


def test_only_rabby_hosts_outside_drop_paths_are_replayed():
    assert is_replayed_host("api.rabby.io", "/v1/chain/list")
    assert is_replayed_host("static.debank.com", "/chain/list?x=1")
    assert not is_replayed_host("telemetry.example.com", "/v1/ping")
    assert not is_replayed_host("evilrabby.io", "/v1/chain/list")
    assert not is_replayed_host("api.rabby.io", "/v1/gas_account/bridge/support_token?chain=eth")


def test_lookup_is_exact_only_and_resolves_aliases():
    eth = exact_key("POST", "api.rabby.io", "/v1/gas", b'{"chain":"eth"}')
    png = exact_key("GET", "api.rabby.io", "/img.png", b"")
    store = RabbyFixtureStore({
        eth: TextResponse(status=200, headers={}, text='{"gas":1}'),
        png: BinaryResponse(status=200, headers={}, b64=base64.b64encode(b"\x89PNG").decode()),
        "alias": AliasEntry(ref=png),
        # What v1 recorded as a loose fallback: never consulted now.
        json.dumps(["POST", "api.rabby.io", "/v1/gas"]): AliasEntry(ref=eth),
        "loop-a": AliasEntry(ref="loop-b"),
        "loop-b": AliasEntry(ref="loop-a"),
    })  # fmt: skip
    hit = store.replay("POST", "api.rabby.io", "/v1/gas", b'{"chain": "eth"}')
    assert hit is not None and hit.content == b'{"gas":1}'
    # Another chain's request must miss, not get mainnet's answer.
    assert store.replay("POST", "api.rabby.io", "/v1/gas", b'{"chain":"arb"}') is None
    assert store.lookup("alias") == store.lookup(png)
    with pytest.raises(ValueError, match="cycle"):
        store.lookup("loop-a")


def test_real_fixture_loads_and_its_keys_are_reproducible():
    store = RabbyFixtureStore.load(FIXTURE)
    assert len(store) == 246
    raw = json.loads(gzip.decompress(FIXTURE.read_bytes()))
    kinds = [
        type(store.lookup(k) if "ref" not in v else AliasEntry(**v)).__name__
        for k, v in raw.items()
    ]
    assert (
        kinds.count("AliasEntry"),
        kinds.count("TextResponse"),
        kinds.count("BinaryResponse"),
    ) == (106, 68, 72)
    for key in raw:
        parts = json.loads(key)
        if len(parts) == 5:
            method, host, path, query, body = parts
            target = path + ("?" + urlencode([tuple(p) for p in query]) if query else "")
            assert exact_key(method, host, target, body.encode()) == key


# --- egress and the addon -----------------------------------------------------------------------


def test_egress_policy_per_network_mode():
    offline = EgressPolicy(network="offline")
    assert offline.decide("relay.walletconnect.org") == "deny"
    clearnet = EgressPolicy(network="clearnet")
    assert clearnet.decide("relay.walletconnect.org") == "allow"
    assert clearnet.decide("example.com") == "deny"
    assert EgressPolicy(network="tor").decide("example.com") == "deny"  # no clearnet fallback
    assert EgressPolicy(network="tor", tor_upstream="127.0.0.1:9080").decide("example.com") == "tor"


@pytest.mark.parametrize("bad", ["9080", ":9080", "127.0.0.1:", "127.0.0.1:0", "host:65536", "h:x"])
def test_egress_policy_rejects_a_malformed_tor_upstream(bad):
    with pytest.raises(ValueError, match="host:port"):
        EgressPolicy(network="tor", tor_upstream=bad)


def test_gateway_refuses_a_busy_socks_port_before_starting_mitmdump(tmp_path):
    config = GatewayConfig(egress=EgressPolicy(network="offline"), requests_log=tmp_path / "r")
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        with pytest.raises(RuntimeError, match=f"port {port} is busy"):
            MitmGatewayProxy(tmp_path, config, socks_port=port)
    assert not (tmp_path / "mitmdump.log").exists()


def _flow(url: str, content: bytes = b"") -> http.HTTPFlow:
    method = "POST" if content else "GET"
    return tflow.tflow(req=http.Request.make(method, url, content))


def _killed(flow: http.HTTPFlow) -> bool:
    return flow.error is not None and flow.error.msg == Error.KILLED_MESSAGE


def _addon(tmp_path: Path, network: str, **egress) -> GatewayAddon:
    gz = tmp_path / "fixture.json.gz"
    entry = {"status": 200, "headers": {}, "text": "[]"}
    gz.write_bytes(
        gzip.compress(
            json.dumps({exact_key("GET", "api.rabby.io", "/v1/chain/list", b""): entry}).encode()
        )
    )
    config = GatewayConfig(
        egress=EgressPolicy(network=network, **egress),
        requests_log=tmp_path / "requests.jsonl",
        rabby_fixture=gz,
    )
    return GatewayAddon(config)


def test_addon_replays_rabby_and_enforces_egress(tmp_path):
    addon = _addon(tmp_path, "offline")
    flows = [
        _flow("https://api.rabby.io/v1/chain/list"),
        _flow("https://api.rabby.io/v1/chain/other"),
        _flow("https://api.rabby.io/v1/gas_account/bridge/support_token"),
        _flow("https://relay.walletconnect.org/"),
    ]
    for f in flows:
        asyncio.run(addon.request(f))
    asyncio.run(addon.done())
    assert flows[0].response is not None and flows[0].response.content == b"[]"
    assert [_killed(f) for f in flows] == [False, True, True, True]
    log = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    assert [(e["handler"], e["decision"]) for e in log] == [
        ("rabby", "replayed"), ("rabby", "miss"), ("rabby", "dropped"), ("egress", "deny"),
    ]  # fmt: skip


def test_addon_clearnet_allowlist_and_tor_upstream(tmp_path):
    (tmp_path / "c").mkdir()
    clearnet = _addon(tmp_path / "c", "clearnet")
    allowed, blocked = _flow("https://relay.walletconnect.org/"), _flow("https://example.com/")
    asyncio.run(clearnet.request(allowed))
    asyncio.run(clearnet.request(blocked))
    assert not _killed(allowed) and allowed.response is None
    assert _killed(blocked)
    (tmp_path / "t").mkdir()
    tor = _addon(tmp_path / "t", "tor", tor_upstream="127.0.0.1:9080")
    via_tor = _flow("https://example.com/")
    asyncio.run(tor.request(via_tor))
    assert not _killed(via_tor)
    assert via_tor.server_conn.via == ("http", ("127.0.0.1", 9080))


@pytest.mark.skipif(shutil.which("curl") is None, reason="needs curl")
def test_mitmdump_gateway_answers_etherscan_and_blocks_egress(tmp_path, node):
    config = GatewayConfig(
        egress=EgressPolicy(network="offline"),
        requests_log=tmp_path / "requests.jsonl",
        etherscan_rpc={"1": node.url},
    )
    proxy = MitmGatewayProxy(tmp_path, config, socks_port=free_port())
    try:
        assert proxy.network == "offline"
        assert "BEGIN CERTIFICATE" in proxy.ca_bundle.read_text()
        curl = [
            "curl",
            "-sS",
            "--max-time",
            "20",
            "--socks5-hostname",
            f"127.0.0.1:{proxy.socks_port}",
        ]
        curl += ["--cacert", str(proxy.ca_bundle)]
        url = f"https://{es.HOST}/v2/api?chainid=1&module=block&action=getblocknobytime"
        out = subprocess.run([*curl, url], capture_output=True, text=True, check=True).stdout
        assert json.loads(out) == {"status": "1", "message": "OK", "result": "7"}
        blocked = subprocess.run([*curl, "https://example.com/"], capture_output=True, check=False)
        assert blocked.returncode != 0
    finally:
        proxy.close()
    log = [json.loads(line) for line in proxy.requests_log().read_text().splitlines()]
    assert [(e["host"], e["decision"]) for e in log] == [
        (es.HOST, "answered"),
        ("example.com", "deny"),
    ]
