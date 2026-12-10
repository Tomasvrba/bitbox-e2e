"""EVM, app and browser twins, and the managed environment that starts and stops them."""

import json
import socket
import stat
import sys
import textwrap
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from bitbox_e2e.domain import CHAINS, Settings, TwinCapability, TwinConfig, TwinProfile
from bitbox_e2e.twin import browser as browser_mod
from bitbox_e2e.twin import env as env_mod
from bitbox_e2e.twin._proc import free_port, is_port_free
from bitbox_e2e.twin.app import (
    SERVEWALLET_PORT,
    ServeWalletAppTwin,
    ServeWalletBuildError,
    build_servewallet,
)
from bitbox_e2e.twin.browser import BrowserOptions, PlaywrightBrowserTwin, build_launch_options
from bitbox_e2e.twin.env import ManagedTwinEnv, TwinEnvOptions, TwinFactories
from bitbox_e2e.twin.evm import AnvilCluster
from bitbox_e2e.twin.proxy import WALLETCONNECT_HOSTS, GatewayConfig

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = Settings.from_env()


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


# --- EVM -------------------------------------------------------------------------------------


@pytest.mark.skipif(not SETTINGS.anvil_bin.exists(), reason="anvil not installed")
def test_anvil_cluster_serves_funds_and_deploys_the_test_token(tmp_path):
    ports = {1: free_port(), 10: free_port()}
    with AnvilCluster(SETTINGS.anvil_bin, tmp_path, ports=ports) as evm:
        assert evm.chain_ids == frozenset({1, 10})
        assert evm.rpc_call(10, "eth_chainId", []) == "0xa"
        owner = "0x416e88840eb6353e49252da2a2c140ea1f969d1a"
        evm.fund_account(1, owner, 5)
        assert evm.rpc_call(1, "eth_getBalance", [owner, "latest"]) == "0x5"
        runtime = ROOT / "rabby" / "fixtures" / "TestToken.runtime.hex"
        address = evm.deploy_test_token(1, runtime)
        assert address == CHAINS[1].usdc_contract
        code = evm.rpc_call(1, "eth_getCode", [address, "latest"])
        assert code == runtime.read_text().strip()
    assert all(is_port_free(p) for p in ports.values())


def test_anvil_cluster_cleans_up_when_one_chain_fails(tmp_path):
    marker = tmp_path / "started"
    anvil = script(
        tmp_path / "anvil",
        f"""
        import sys, time
        from pathlib import Path
        port = sys.argv[sys.argv.index("--port") + 1]
        with open({str(marker)!r}, "a") as f:
            f.write(port + "\\n")
        if sys.argv[sys.argv.index("--chain-id") + 1] == "10":
            sys.exit(3)
        time.sleep(60)
        """,
    )
    with pytest.raises(RuntimeError, match="exited with 3"):
        AnvilCluster(anvil, tmp_path / "out", ports={1: free_port(), 10: free_port()}, timeout_s=10)
    assert len(marker.read_text().split()) == 2


def test_anvil_cluster_refuses_busy_ports(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        port = busy.getsockname()[1]
        with pytest.raises(RuntimeError, match="busy"):
            AnvilCluster(tmp_path / "anvil", tmp_path, ports={1: port})


# --- app: servewallet ------------------------------------------------------------------------

FAKE_GO = """
import os, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(__file__).with_name("go.calls")
log.write_text((log.read_text() if log.exists() else "") + " ".join(args) + "\\n")
api = Path("vendor/github.com/BitBoxSwiss/bitbox02-api-go")
if "-mod=vendor" in args:
    Path(__file__).with_name("go.seen").write_text(f"{os.getcwd()}\\n{api.resolve()}\\n")
if args[:2] == ["mod", "edit"]:
    sys.exit(0)
if Path("FAIL").exists():
    print("cmd/servewallet/main.go:1: undefined: bitbox02.Thing", file=sys.stderr)
    sys.exit(1)
Path(args[args.index("-o") + 1]).write_text("binary")
"""


@pytest.fixture
def fake_go(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script(bindir / "go", FAKE_GO)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    app = tmp_path / "app"
    app.mkdir()
    (app / "go.mod").write_text("module x\n")
    (app / "go.sum").write_text("")
    settings = SETTINGS.model_copy(update={"cache_dir": tmp_path / "cache"})
    return bindir / "go.calls", app, settings


def test_servewallet_builds_once_per_commit_pair(fake_go, tmp_path):
    calls, app, settings = fake_go
    out = build_servewallet(app, settings, app_sha="a" * 40)
    assert build_servewallet(app, settings, app_sha="a" * 40) == out
    assert out == tmp_path / "cache" / "servewallet" / ("a" * 40) / "servewallet"
    assert out.read_text() == "binary"
    assert len(calls.read_text().splitlines()) == 1
    assert not [p for p in out.parent.iterdir() if p.name.endswith(".tmp")]

    api_go = tmp_path / "api-go"
    other = build_servewallet(
        app, settings, app_sha="a" * 40, api_go_sha="b" * 40, api_go_dir=api_go
    )
    assert other.parent.name == f"{'a' * 40}-api-go-{'b' * 40}"
    edit, build = calls.read_text().splitlines()[1:]
    replace = f"-replace=github.com/BitBoxSwiss/bitbox02-api-go={api_go}"
    assert edit == f"mod edit {replace} {other.parent / 'go.mod'}"
    assert f"-modfile={other.parent / 'go.mod'}" in build
    assert (app / "go.mod").read_text() == "module x\n"  # the checkout stays untouched
    with pytest.raises(ValueError, match="together"):
        build_servewallet(app, settings, app_sha="a" * 40, api_go_sha="b" * 40)


def test_servewallet_builds_a_vendored_app_offline_against_a_symlinked_api_go(fake_go, tmp_path):
    calls, app, settings = fake_go
    pkg = app / "vendor" / "github.com" / "BitBoxSwiss"
    (pkg / "bitbox02-api-go").mkdir(parents=True)
    (pkg / "bitbox02-api-go" / "pinned.go").write_text("")
    (pkg / "other").mkdir()
    (app / "vendor" / "modules.txt").write_text("# vendored\n")
    (app / "cmd").mkdir()
    api_go = tmp_path / "api-go"
    api_go.mkdir()
    before = sorted(p.relative_to(app) for p in app.rglob("*"))

    out = build_servewallet(app, settings, app_sha="d" * 40, api_go_sha="e" * 40, api_go_dir=api_go)

    assert out.read_text() == "binary"
    (build,) = calls.read_text().splitlines()
    assert build.startswith("build -mod=vendor -o ") and "-modfile" not in build
    stage, resolved_api_go = (tmp_path / "bin" / "go.seen").read_text().splitlines()
    assert Path(stage).parent == out.parent
    assert resolved_api_go == str(api_go.resolve())
    assert not Path(stage).exists()  # the overlay is removed after the build
    assert sorted(p.relative_to(app) for p in app.rglob("*")) == before
    assert not any(p.is_symlink() for p in app.rglob("*"))


def test_servewallet_build_failure_leaves_no_binary(fake_go):
    _, app, settings = fake_go
    (app / "FAIL").write_text("")
    with pytest.raises(ServeWalletBuildError, match=r"undefined: bitbox02\.Thing"):
        build_servewallet(app, settings, app_sha="c" * 40)
    assert not (settings.cache_dir / "servewallet" / ("c" * 40) / "servewallet").exists()


class FakeGateway:
    def __init__(self, tmp_path: Path):
        self.socks_port, self.network = 18660, "offline"
        self.ca_bundle = tmp_path / "ca-bundle.pem"
        self.ca_bundle.write_text("CA")

    def requests_log(self) -> Path:
        return self.ca_bundle.with_name("requests.jsonl")


FAKE_SERVEWALLET = f"""
import json, os, socket, sys, time
from pathlib import Path
Path("seen.json").write_text(json.dumps({{
    "cwd": os.getcwd(), "args": sys.argv[1:], "ssl": os.environ.get("SSL_CERT_FILE"),
}}))
s = socket.create_server(("127.0.0.1", {SERVEWALLET_PORT}))
time.sleep(60)
"""


@pytest.mark.skipif(not is_port_free(SERVEWALLET_PORT), reason="port 8082 busy")
def test_servewallet_runs_isolated_and_trusts_the_gateway(tmp_path):
    binary = script(tmp_path / "servewallet", FAKE_SERVEWALLET)
    run_dir = tmp_path / "run"
    app = ServeWalletAppTwin(binary, run_dir, sim_port=4567, gateway=FakeGateway(tmp_path))
    try:
        seen = json.loads((run_dir / "seen.json").read_text())
        assert seen == {
            "cwd": str(run_dir),
            "args": ["-simulator", "-simulatorPort=4567"],
            "ssl": str(tmp_path / "ca-bundle.pem"),
        }
        config = json.loads((run_dir / "appfolder.dev" / "config.json").read_text())
        assert config == {
            "backend": {"proxy": {"useProxy": True, "proxyAddress": "127.0.0.1:18660"}}
        }
        assert app.base_url == "http://127.0.0.1:8082"
        app.shooter = lambda url, path: path.write_text(url) and path
        assert app.screenshot(tmp_path / "shot.png").read_text() == app.base_url
    finally:
        app.close()
    assert is_port_free(SERVEWALLET_PORT)


def test_servewallet_that_dies_fails_fast(tmp_path):
    binary = script(tmp_path / "servewallet", "import sys\nsys.exit(2)\n")
    with pytest.raises(RuntimeError, match="exited with 2"):
        ServeWalletAppTwin(binary, tmp_path / "run", sim_port=1, timeout_s=10)


# --- browser ---------------------------------------------------------------------------------


def test_launch_options_for_an_extension_behind_the_gateway(tmp_path):
    opts = build_launch_options(cdp_port=9333, extension_dir=tmp_path / "rabby", socks_port=8660)
    ext = str((tmp_path / "rabby").resolve())
    assert opts.args == (
        "--remote-debugging-port=9333",
        f"--disable-extensions-except={ext}",
        f"--load-extension={ext}",
    )
    assert opts.headless and opts.channel == "chromium"
    assert opts.proxy_server == "socks5://127.0.0.1:8660"
    headed = build_launch_options(cdp_port=1, display=":7", executable=tmp_path / "chrome")
    assert not headed.headless and "--display=:7" in headed.args
    assert headed.channel is None and headed.proxy_server is None


def test_chromium_resolves_under_a_shared_browsers_path(tmp_path):
    assert browser_mod.resolve_chromium(None) is None
    with pytest.raises(FileNotFoundError, match="playwright install"):
        browser_mod.resolve_chromium(tmp_path)
    manifest = Path(browser_mod.playwright.__file__).parent / "driver" / "package" / "browsers.json"
    rev = next(
        b["revision"]
        for b in json.loads(manifest.read_text())["browsers"]
        if b["name"] == "chromium"
    )
    chrome = tmp_path / f"chromium-{rev}" / "chrome-linux64" / "chrome"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("")
    assert browser_mod.resolve_chromium(tmp_path) == chrome


def _chromium_available() -> bool:
    try:
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001 - any failure means: skip
        return False


@pytest.mark.skipif(not _chromium_available(), reason="Playwright Chromium not installed")
def test_browser_loads_an_mv3_extension_and_serves_cdp(tmp_path):
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "manifest.json").write_text(json.dumps({
        "manifest_version": 3, "name": "e2e", "version": "1",
        "background": {"service_worker": "sw.js"},
    }))  # fmt: skip
    (ext / "sw.js").write_text("self.addEventListener('install', () => {});\n")
    options = BrowserOptions(extension_dir=ext, start_url="data:text/html,<h1>twin</h1>")
    twin = PlaywrightBrowserTwin(tmp_path / "out", SETTINGS, options=options)
    try:
        ext_id = twin.extension_id()
        assert len(ext_id) == 32 and set(ext_id) <= set("abcdefghijklmnop")
        with urllib.request.urlopen(f"{twin.cdp_url}/json/version", timeout=10) as r:
            assert "webSocketDebuggerUrl" in json.loads(r.read())
        assert twin.screenshot(tmp_path / "shot.png").read_bytes().startswith(b"\x89PNG")
    finally:
        twin.close()
    assert is_port_free(int(twin.cdp_url.rsplit(":", 1)[1]))


# --- managed environment -----------------------------------------------------------------------


class Part:
    def __init__(self, name: str, events: list[str], port: int = 0):
        self.name, self.events, self.port = name, events, port
        events.append(f"start {name}")

    def close(self) -> None:
        self.events.append(f"stop {self.name}")


def factories(events: list[str], fail: str | None = None) -> TwinFactories:
    def make(name: str):
        def factory(_env: ManagedTwinEnv) -> Part:
            if name == fail:
                events.append(f"fail {name}")
                raise RuntimeError(f"{name} did not start")
            return Part(name, events)

        return factory

    names = ("device", "evm", "gateway", "bridge", "app", "browser")
    return TwinFactories(**{n: make(n) for n in names})


def env_options(tmp_path: Path, f: TwinFactories) -> TwinEnvOptions:
    return TwinEnvOptions(
        settings=SETTINGS, out_dir=tmp_path, simulator=tmp_path / "sim", factories=f
    )


def profile(*caps: TwinCapability) -> TwinProfile:
    return TwinProfile(repos=frozenset(), capabilities=frozenset({TwinCapability.DEVICE, *caps}))


def test_env_starts_only_requested_parts_in_order_and_stops_in_reverse(tmp_path):
    events: list[str] = []
    caps = profile(TwinCapability.BROWSER, TwinCapability.EVM, TwinCapability.BRIDGE)
    with ManagedTwinEnv(TwinConfig(), caps, env_options(tmp_path, factories(events))) as env:
        assert env.gateway is None and env.app is None
        assert env.evm is not None and env.bridge is not None and env.browser is not None
        assert env.config == TwinConfig()
    assert events == [
        "start device", "start evm", "start bridge", "start browser",
        "stop browser", "stop bridge", "stop evm", "stop device",
    ]  # fmt: skip
    env.close()
    assert events.count("stop device") == 1


def test_env_tears_down_what_started_when_a_part_fails(tmp_path):
    events: list[str] = []
    caps = profile(*TwinCapability)
    with pytest.raises(RuntimeError, match="app did not start"):
        ManagedTwinEnv(TwinConfig(), caps, env_options(tmp_path, factories(events, fail="app")))
    assert events == [
        "start device", "start evm", "start gateway", "start bridge", "fail app",
        "stop bridge", "stop gateway", "stop evm", "stop device",
    ]  # fmt: skip


def test_env_resolves_the_simulator_through_a_provider(tmp_path, monkeypatch):
    asked: list[tuple[TwinConfig, str]] = []
    built: list[tuple[Path, str, str]] = []

    class Provider:
        def simulator(self, twin: TwinConfig, kind: str, /) -> Path:
            asked.append((twin, kind))
            return tmp_path / "built-sim"

    def device(binary: Path, _out: Path, *, kind: str, product: str) -> Part:
        built.append((binary, kind, product))
        return Part("device", [])

    monkeypatch.setattr(env_mod, "SimulatorDevice", device)
    f = TwinFactories()  # only the device starts, and its default factory is the one under test
    config = TwinConfig()
    opts = TwinEnvOptions(
        settings=SETTINGS,
        out_dir=tmp_path,
        simulator=Provider(),
        simulator_kind="graphical",
        factories=f,
    )
    with ManagedTwinEnv(config, profile(), opts):
        pass
    assert asked == [(config, "graphical")]
    assert built == [(tmp_path / "built-sim", "graphical", config.product)]
    with ManagedTwinEnv(config, profile(), env_options(tmp_path, f)):
        pass
    assert built[-1] == (tmp_path / "sim", "headless", config.product)


def test_env_gives_the_gateway_its_clearnet_allowlist(tmp_path, monkeypatch):
    configs: list[GatewayConfig] = []

    def gateway(_out: Path, config: GatewayConfig) -> Part:
        configs.append(config)
        return Part("gateway", [])

    monkeypatch.setattr(env_mod, "MitmGatewayProxy", gateway)
    f = TwinFactories(device=factories([]).device)
    opts = TwinEnvOptions(
        settings=SETTINGS,
        out_dir=tmp_path,
        simulator=tmp_path / "sim",
        clearnet_allowlist=frozenset({"relay.example.org"}),
        tor_upstream="127.0.0.1:9080",
        factories=f,
    )
    with ManagedTwinEnv(TwinConfig(network="clearnet"), profile(TwinCapability.GATEWAY), opts):
        pass
    (config,) = configs
    assert config.egress.clearnet_allowlist == frozenset({"relay.example.org"})
    assert config.egress.decide("relay.example.org") == "allow"
    assert config.egress.decide("relay.walletconnect.org") == "deny"
    assert config.egress.tor_upstream == "127.0.0.1:9080"
    assert env_options(tmp_path, f).clearnet_allowlist == WALLETCONNECT_HOSTS


def test_env_real_bridge_needs_a_binary(tmp_path):
    events: list[str] = []
    f = factories(events)
    f = TwinFactories(device=f.device, evm=f.evm, gateway=f.gateway, app=f.app, browser=f.browser)
    caps = profile(TwinCapability.BRIDGE)
    with pytest.raises(ValueError, match="bridge_binary"):
        ManagedTwinEnv(TwinConfig(bridge="real"), caps, env_options(tmp_path, f))
    assert events == ["start device", "stop device"]
