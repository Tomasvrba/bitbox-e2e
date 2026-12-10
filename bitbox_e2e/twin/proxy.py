"""The gateway: the SOCKS5 proxy (mitmproxy) every wallet in a twin goes through.

It answers the BitBoxApp's Etherscan host from anvil, replays Rabby's backend from a recorded
fixture, and applies the network mode to everything else: `offline` lets nothing out, `clearnet`
only the allowlist (e.g. the WalletConnect relay), `tor` only through Tor. Every request is one
line in requests.jsonl, so a report can say what left the twin.
"""

import base64
import gzip
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Annotated, Literal
from urllib.parse import parse_qsl, urlsplit

from mitmproxy import ctx, http
from mitmproxy.addonmanager import Loader
from pydantic import Discriminator, Field, Tag, TypeAdapter, field_validator

from bitbox_e2e.domain import SOCKS_PORT, StrictModel
from bitbox_e2e.domain.driver_schema import JsonValue
from bitbox_e2e.domain.models import NetworkMode
from bitbox_e2e.twin._proc import is_port_free, stop_process, wait_until
from bitbox_e2e.twin.etherscan import HOST as ETHERSCAN_HOST
from bitbox_e2e.twin.etherscan import AsyncEtherscanResponder, EtherscanLog

__all__ = [
    "DROP_PATHS",
    "RABBY_HOSTS",
    "WALLETCONNECT_HOSTS",
    "AliasEntry",
    "BinaryResponse",
    "EgressPolicy",
    "FixtureEntry",
    "GatewayAddon",
    "GatewayConfig",
    "MitmGatewayProxy",
    "RabbyFixtureStore",
    "RequestLogEntry",
    "TextResponse",
    "exact_key",
    "is_replayed_host",
]

RABBY_HOSTS = ("rabby.io", "debank.com")
# Big and irrelevant to signing (3 MB of gas-account bridge tokens); Rabby copes with it failing.
DROP_PATHS = frozenset({"/v1/gas_account/bridge/support_token"})
WALLETCONNECT_HOSTS = frozenset(
    {"relay.walletconnect.com", "relay.walletconnect.org", "verify.walletconnect.org"}
)
SYSTEM_CAS = (Path("/etc/ssl/certs/ca-certificates.crt"), Path("/etc/pki/tls/certs/ca-bundle.crt"))


class AliasEntry(StrictModel):
    ref: str


class TextResponse(StrictModel):
    status: int
    headers: dict[str, str]
    text: str


class BinaryResponse(StrictModel):
    status: int
    headers: dict[str, str]
    b64: str


def _entry_tag(value: object) -> str | None:
    match value:
        case AliasEntry() | {"ref": str()}:
            return "alias"
        case BinaryResponse() | {"b64": str()}:
            return "binary"
        case TextResponse() | {"text": str()}:
            return "text"
        case _:
            return None


FixtureEntry = Annotated[
    Annotated[AliasEntry, Tag("alias")]
    | Annotated[TextResponse, Tag("text")]
    | Annotated[BinaryResponse, Tag("binary")],
    Discriminator(_entry_tag),
]
_FIXTURE: TypeAdapter[dict[str, FixtureEntry]] = TypeAdapter(dict[str, FixtureEntry])
_JSON: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


def _matches(host: str, domains: frozenset[str] | tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def is_replayed_host(host: str, path: str) -> bool:
    """Whether the fixture answers this request; Rabby's other traffic (analytics, Chrome
    component updates) is dropped."""
    return _matches(host, RABBY_HOSTS) and urlsplit(path).path not in DROP_PATHS


def exact_key(method: str, host: str, path: str, content: bytes) -> str:
    """The fixture key: method, host, path, sorted query and JSON body with sorted keys. Query
    values naming the extension (chrome-extension://<id>) depend on its unpacked path, so
    they are left out."""
    u = urlsplit(path)
    query = sorted(
        (k, v)
        for k, v in parse_qsl(u.query, keep_blank_values=True)
        if not v.startswith("chrome-extension://")
    )
    try:
        body = json.dumps(_JSON.validate_json(content), sort_keys=True, separators=(",", ":"))
    except ValueError:
        body = content.decode("latin-1")
    return json.dumps([method, host, u.path, query, body])


class RabbyFixtureStore:
    """Recorded responses of Rabby's backend, looked up by exact key only. A request whose key
    was not recorded misses: answering it with another request's response (another chain, say)
    would make a run pass on data that does not belong to it."""

    def __init__(self, entries: dict[str, FixtureEntry]) -> None:
        self._entries = entries

    @classmethod
    def load(cls, path: Path) -> "RabbyFixtureStore":
        with gzip.open(path, "rb") as f:
            return cls(_FIXTURE.validate_json(f.read()))

    def __len__(self) -> int:
        return len(self._entries)

    def lookup(self, key: str) -> TextResponse | BinaryResponse | None:
        seen: set[str] = set()
        entry = self._entries.get(key)
        while isinstance(entry, AliasEntry):
            if entry.ref in seen:
                raise ValueError(f"fixture alias cycle at {entry.ref}")
            seen.add(entry.ref)
            entry = self._entries.get(entry.ref)
        return entry

    def replay(self, method: str, host: str, path: str, content: bytes) -> http.Response | None:
        entry = self.lookup(exact_key(method, host, path, content))
        if entry is None:
            return None
        body = (
            base64.b64decode(entry.b64)
            if isinstance(entry, BinaryResponse)
            else entry.text.encode()
        )
        return http.Response.make(entry.status, body, entry.headers)


EgressDecision = Literal["allow", "deny", "tor"]


class EgressPolicy(StrictModel):
    network: NetworkMode
    clearnet_allowlist: frozenset[str] = WALLETCONNECT_HOSTS
    # Tor's HTTP CONNECT tunnel (HTTPTunnelPort) as "host:port": mitmproxy chains HTTP proxies only.
    tor_upstream: str | None = None

    @field_validator("tor_upstream")
    @classmethod
    def _host_port(cls, value: str | None) -> str | None:
        host, _, port = (value or "").rpartition(":")
        if value is not None and not (host and port.isdigit() and 1 <= int(port) <= 65535):
            raise ValueError(f"tor_upstream must be host:port, not {value!r}")
        return value

    def decide(self, host: str) -> EgressDecision:
        """Traffic the twin does not answer itself. In tor mode nothing falls back to clearnet."""
        match self.network:
            case "offline":
                return "deny"
            case "clearnet":
                return "allow" if _matches(host, tuple(self.clearnet_allowlist)) else "deny"
            case "tor":
                return "tor" if self.tor_upstream else "deny"


class GatewayConfig(StrictModel):
    egress: EgressPolicy
    requests_log: Path
    # Chain id (as Etherscan spells it) -> anvil URL; empty: the Etherscan host is not answered.
    etherscan_rpc: dict[str, str] = Field(default_factory=dict[str, str])
    rabby_fixture: Path | None = None


class RequestLogEntry(StrictModel):
    t: float
    method: str
    host: str
    path: str
    handler: Literal["etherscan", "rabby", "egress"]
    decision: Literal["answered", "replayed", "miss", "dropped", "allow", "deny", "tor"]
    etherscan: EtherscanLog | None = None


def _option(name: str) -> object:
    # mitmproxy's options are attributes added at run time; its stubs type them as Any.
    value: object = getattr(ctx.options, name)  # pyright: ignore[reportAny]
    return value


class GatewayAddon:
    """The mitmproxy addon. Configured from the JSON file in option `gateway_config`."""

    def __init__(self, config: GatewayConfig | None = None) -> None:
        self._config: GatewayConfig | None = None
        self._responder: AsyncEtherscanResponder | None = None
        self._store: RabbyFixtureStore | None = None
        self._log: IO[str] | None = None
        if config is not None:
            self.apply(config)

    def load(self, loader: Loader) -> None:
        loader.add_option("gateway_config", str, "", "GatewayConfig JSON file")

    def configure(self, updated: set[str]) -> None:
        path = _option("gateway_config") if "gateway_config" in updated else None
        if isinstance(path, str) and path:
            self.apply(GatewayConfig.model_validate_json(Path(path).read_text()))

    def apply(self, config: GatewayConfig) -> None:
        self._config = config
        self._responder = AsyncEtherscanResponder(config.etherscan_rpc)
        self._store = RabbyFixtureStore.load(config.rabby_fixture) if config.rabby_fixture else None
        if self._log is not None:
            self._log.close()
        self._log = config.requests_log.open("a")

    async def done(self) -> None:
        if self._responder is not None:
            await self._responder.close()
        if self._log is not None:
            self._log.close()

    def _write(self, flow: http.HTTPFlow, entry: dict[str, object]) -> None:
        req = flow.request
        line = RequestLogEntry.model_validate(
            {"t": round(time.time(), 3), "method": req.method, "host": req.pretty_host}
            | {"path": urlsplit(req.path).path}
            | entry
        )
        if self._log is not None:
            _ = self._log.write(line.model_dump_json() + "\n")
            self._log.flush()

    async def _etherscan(self, flow: http.HTTPFlow, responder: AsyncEtherscanResponder) -> None:
        req = flow.request
        query = dict(parse_qsl(urlsplit(req.path).query, keep_blank_values=True))
        text = req.get_text() or "" if req.method == "POST" else ""
        body = dict(parse_qsl(text, keep_blank_values=True))
        reply = await responder.handle(req.method, req.path, query, body)
        flow.response = http.Response.make(
            reply.status, reply.body, {"content-type": reply.content_type}
        )
        self._write(flow, {"handler": "etherscan", "decision": "answered", "etherscan": reply.log})

    def _rabby(self, flow: http.HTTPFlow, store: RabbyFixtureStore) -> None:
        req = flow.request
        if not is_replayed_host(req.pretty_host, req.path):
            flow.kill()
            self._write(flow, {"handler": "rabby", "decision": "dropped"})
            return
        flow.response = store.replay(req.method, req.pretty_host, req.path, req.content or b"")
        if flow.response is None:
            flow.kill()
        decision = "replayed" if flow.response is not None else "miss"
        self._write(flow, {"handler": "rabby", "decision": decision})

    async def request(self, flow: http.HTTPFlow) -> None:
        config, host = self._config, flow.request.pretty_host
        if config is None:
            flow.kill()
            return
        if host == ETHERSCAN_HOST and config.etherscan_rpc and self._responder is not None:
            await self._etherscan(flow, self._responder)
        elif self._store is not None and _matches(host, RABBY_HOSTS):
            self._rabby(flow, self._store)
        else:
            decision = config.egress.decide(host)
            if decision == "deny":
                flow.kill()
            elif decision == "tor" and config.egress.tor_upstream:
                tor_host, _, tor_port = config.egress.tor_upstream.rpartition(":")
                flow.server_conn.via = ("http", (tor_host, int(tor_port)))
            self._write(flow, {"handler": "egress", "decision": decision})


class MitmGatewayProxy:
    """A GatewayProxy: mitmdump in SOCKS5 mode with GatewayAddon. close() is idempotent."""

    def __init__(
        self, out_dir: Path, config: GatewayConfig, *, socks_port: int = SOCKS_PORT
    ) -> None:
        self._out, self._port, self._config = out_dir, socks_port, config
        self._proc: subprocess.Popen[bytes] | None = None
        if not is_port_free(socks_port):
            raise RuntimeError(f"port {socks_port} is busy on 127.0.0.1")
        out_dir.mkdir(parents=True, exist_ok=True)
        config.requests_log.unlink(missing_ok=True)
        config_file = out_dir / "gateway.json"
        _ = config_file.write_text(config.model_dump_json(indent=2))
        confdir = out_dir / "mitmproxy"
        mitmdump = Path(sys.executable).with_name("mitmdump")
        argv = [str(mitmdump if mitmdump.exists() else shutil.which("mitmdump") or "mitmdump")]
        argv += ["--listen-host", "127.0.0.1", "--mode", f"socks5@{socks_port}"]
        argv += ["-s", str(Path(__file__).with_name("_gateway_addon.py"))]
        # upstream_cert=false: answer with a made-up certificate, never contacting the real host.
        opts = (f"confdir={confdir}", f"gateway_config={config_file}", "connection_strategy=lazy")
        for opt in (*opts, "upstream_cert=false"):
            argv += ["--set", opt]
        with (out_dir / "mitmdump.log").open("wb") as log:
            self._proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
        try:
            self._ca_bundle = self._build_ca_bundle(confdir / "mitmproxy-ca-cert.pem")
        except BaseException:
            self.close()
            raise

    def _build_ca_bundle(self, ca: Path) -> Path:
        proc = self._proc

        def up() -> bool:
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(f"mitmdump exited with {proc.returncode}; see mitmdump.log")
            return ca.exists() and not is_port_free(self._port)

        wait_until(up, "the gateway proxy", 60)
        system = next((p for p in SYSTEM_CAS if p.exists()), None)
        if system is None:
            raise RuntimeError(f"no system CA bundle at {' or '.join(map(str, SYSTEM_CAS))}")
        bundle = self._out / "ca-bundle.pem"
        _ = bundle.write_text(system.read_text() + "\n" + ca.read_text())
        return bundle

    @property
    def socks_port(self) -> int:
        return self._port

    @property
    def network(self) -> NetworkMode:
        return self._config.egress.network

    @property
    def ca_bundle(self) -> Path:
        return self._ca_bundle

    def requests_log(self) -> Path:
        return self._config.requests_log

    def close(self) -> None:
        stop_process(self._proc)
        self._proc = None
