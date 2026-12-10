"""The parts of a digital twin: a simulated device plus the services a wallet talks to.

Flows drive a `TwinEnv`; how each part is started (native, namespaced, container) lives behind
these interfaces.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Protocol

from bitbox_e2e.domain import NetworkMode, RefSpec, Screen, TwinConfig

# headless: fast, text screens only. graphical: also renders LCD frames.
SimulatorKind = Literal["headless", "graphical"]


class DeviceTwin(Protocol):
    """A firmware simulator."""

    @property
    def port(self) -> int: ...

    # The screen shown now, parsed from the simulator's output; None while booting.
    def current_screen(self) -> Screen | None: ...

    # The current LCD frame. Only the graphical simulator has one.
    def frame_png(self) -> bytes: ...


class BridgeTwin(Protocol):
    """BitBoxBridge, which browser extensions reach the device through."""

    @property
    def url(self) -> str: ...


class EvmTwin(Protocol):
    """Local EVM chains (anvil), one per chain id."""

    @property
    def chain_ids(self) -> frozenset[int]: ...

    def rpc_url(self, _chain_id: int, /) -> str: ...


class GatewayProxy(Protocol):
    """The SOCKS proxy wallets go through; it answers or blocks traffic per network mode."""

    @property
    def socks_port(self) -> int: ...

    @property
    def network(self) -> NetworkMode: ...

    # Every request the wallet made, for checking what left the twin.
    def requests_log(self) -> Path: ...


class AppTwin(Protocol):
    """BitBoxApp in its simulator mode."""

    @property
    def base_url(self) -> str: ...

    def screenshot(self, _path: Path, /) -> Path: ...


class BrowserTwin(Protocol):
    """A browser with a wallet extension (Rabby) or a dapp page loaded."""

    @property
    def cdp_url(self) -> str: ...

    def screenshot(self, _path: Path, /) -> Path: ...


class TwinEnv(Protocol):
    """A running twin. Parts a flow's profile does not ask for are None."""

    @property
    def config(self) -> TwinConfig: ...

    @property
    def device(self) -> DeviceTwin: ...

    @property
    def bridge(self) -> BridgeTwin | None: ...

    @property
    def evm(self) -> EvmTwin | None: ...

    @property
    def gateway(self) -> GatewayProxy | None: ...

    @property
    def app(self) -> AppTwin | None: ...

    @property
    def browser(self) -> BrowserTwin | None: ...

    def close(self) -> None: ...


class IsolationBackend(Protocol):
    """Runs a command where fixed ports do not collide with other runs (e.g. isolated.sh)."""

    @property
    def available(self) -> bool: ...

    # The command line rewritten to run inside the isolation.
    def wrap(self, _argv: Sequence[str], /) -> tuple[str, ...]: ...


class SimulatorProvider(Protocol):
    """Builds or fetches simulators for a firmware ref."""

    # Path to the simulator binary of that kind for the firmware ref.
    def simulator(self, _firmware: RefSpec, _kind: SimulatorKind, /) -> Path: ...
