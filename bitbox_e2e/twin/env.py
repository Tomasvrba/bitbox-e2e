"""A running twin: the parts a flow's profile asks for, started in dependency order.

device -> evm -> gateway -> bridge -> app -> browser. Whatever started is stopped in reverse
order, on close() and when a later part fails to start.
"""

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from bitbox_e2e.domain import Settings, TwinCapability, TwinConfig, TwinProfile
from bitbox_e2e.twin.app import ServeWalletAppTwin
from bitbox_e2e.twin.bridge import FakeBridge, RealBridge
from bitbox_e2e.twin.browser import BrowserOptions, PlaywrightBrowserTwin
from bitbox_e2e.twin.device import SimulatorDevice
from bitbox_e2e.twin.evm import AnvilCluster
from bitbox_e2e.twin.protocols import (
    AppTwin,
    BridgeTwin,
    BrowserTwin,
    DeviceTwin,
    EvmTwin,
    GatewayProxy,
    SimulatorKind,
    SimulatorProvider,
)
from bitbox_e2e.twin.proxy import (
    WALLETCONNECT_HOSTS,
    EgressPolicy,
    GatewayConfig,
    MitmGatewayProxy,
)

__all__ = ["ManagedTwinEnv", "TwinEnvOptions", "TwinFactories"]


@runtime_checkable
class _Closeable(Protocol):
    def close(self) -> None: ...


def _device(env: "ManagedTwinEnv") -> DeviceTwin:
    o = env.options
    binary = (
        o.simulator
        if isinstance(o.simulator, Path)
        else o.simulator.simulator(env.config, o.simulator_kind)
    )
    return SimulatorDevice(
        binary, o.out_dir / "device", kind=o.simulator_kind, product=env.config.product
    )


def _evm(env: "ManagedTwinEnv") -> EvmTwin:
    return AnvilCluster(env.options.settings.anvil_bin, env.options.out_dir / "evm")


def _gateway(env: "ManagedTwinEnv") -> GatewayProxy:
    o, evm = env.options, env.evm
    out = o.out_dir / "gateway"
    egress = EgressPolicy(
        network=env.config.network,
        clearnet_allowlist=o.clearnet_allowlist,
        tor_upstream=o.tor_upstream,
    )
    config = GatewayConfig(
        egress=egress,
        requests_log=out / "requests.jsonl",
        etherscan_rpc={str(c): evm.rpc_url(c) for c in evm.chain_ids} if evm else {},
        rabby_fixture=o.rabby_fixture,
    )
    return MitmGatewayProxy(out, config)


def _bridge(env: "ManagedTwinEnv") -> BridgeTwin:
    log = env.options.out_dir / "bridge.log"
    if env.config.bridge == "fake":
        return FakeBridge(env.device.port, log_path=log)
    if env.options.bridge_binary is None:
        raise ValueError("bridge 'real' needs TwinEnvOptions.bridge_binary")
    return RealBridge(env.options.bridge_binary, env.device.port, log_path=log)


def _app(env: "ManagedTwinEnv") -> AppTwin:
    if env.options.servewallet is None:
        raise ValueError("the app capability needs TwinEnvOptions.servewallet (build_servewallet)")
    return ServeWalletAppTwin(
        env.options.servewallet,
        env.options.out_dir / "app",
        sim_port=env.device.port,
        gateway=env.gateway,
    )


def _browser(env: "ManagedTwinEnv") -> BrowserTwin:
    o = env.options
    return PlaywrightBrowserTwin(
        o.out_dir / "browser", o.settings, options=o.browser, gateway=env.gateway
    )


@dataclass(frozen=True)
class TwinFactories:
    """How each part starts; tests swap in fakes."""

    device: Callable[["ManagedTwinEnv"], DeviceTwin] = _device
    evm: Callable[["ManagedTwinEnv"], EvmTwin] = _evm
    gateway: Callable[["ManagedTwinEnv"], GatewayProxy] = _gateway
    bridge: Callable[["ManagedTwinEnv"], BridgeTwin] = _bridge
    app: Callable[["ManagedTwinEnv"], AppTwin] = _app
    browser: Callable[["ManagedTwinEnv"], BrowserTwin] = _browser


@dataclass(frozen=True)
class TwinEnvOptions:
    settings: Settings
    out_dir: Path
    # A built simulator, or what builds or fetches it for the twin's firmware ref.
    simulator: Path | SimulatorProvider
    simulator_kind: SimulatorKind = "headless"
    servewallet: Path | None = None
    bridge_binary: Path | None = None
    rabby_fixture: Path | None = None
    clearnet_allowlist: frozenset[str] = WALLETCONNECT_HOSTS
    tor_upstream: str | None = None
    browser: BrowserOptions = field(default_factory=BrowserOptions)
    factories: TwinFactories = field(default_factory=TwinFactories)


class ManagedTwinEnv:
    """A TwinEnv. Starts on construction; use as a context manager or call close()."""

    def __init__(self, config: TwinConfig, profile: TwinProfile, options: TwinEnvOptions) -> None:
        self._config, self.profile, self.options = config, profile, options
        self._stack = contextlib.ExitStack()
        self._evm: EvmTwin | None = None
        self._gateway: GatewayProxy | None = None
        self._bridge: BridgeTwin | None = None
        self._app: AppTwin | None = None
        self._browser: BrowserTwin | None = None
        f = options.factories
        try:
            self._device = self._own(f.device(self))
            self._evm = self._own(f.evm(self)) if self._wants(TwinCapability.EVM) else None
            self._gateway = (
                self._own(f.gateway(self)) if self._wants(TwinCapability.GATEWAY) else None
            )
            self._bridge = self._own(f.bridge(self)) if self._wants(TwinCapability.BRIDGE) else None
            self._app = self._own(f.app(self)) if self._wants(TwinCapability.APP) else None
            self._browser = (
                self._own(f.browser(self)) if self._wants(TwinCapability.BROWSER) else None
            )
        except BaseException:
            self.close()
            raise

    def _wants(self, capability: TwinCapability) -> bool:
        return capability in self.profile.capabilities

    def _own[T](self, part: T) -> T:
        if isinstance(part, _Closeable):
            _ = self._stack.callback(part.close)
        return part

    def __enter__(self) -> "ManagedTwinEnv":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def config(self) -> TwinConfig:
        return self._config

    @property
    def device(self) -> DeviceTwin:
        return self._device

    @property
    def evm(self) -> EvmTwin | None:
        return self._evm

    @property
    def gateway(self) -> GatewayProxy | None:
        return self._gateway

    @property
    def bridge(self) -> BridgeTwin | None:
        return self._bridge

    @property
    def app(self) -> AppTwin | None:
        return self._app

    @property
    def browser(self) -> BrowserTwin | None:
        return self._browser

    def close(self) -> None:
        """Stops every started part, last started first. Idempotent."""
        self._stack.close()
