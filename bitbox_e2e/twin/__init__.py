"""Digital twin interfaces and their implementations."""

from bitbox_e2e.twin.app import ServeWalletAppTwin, ServeWalletBuildError, build_servewallet
from bitbox_e2e.twin.bridge import FakeBridge, RealBridge, create_bridge_app
from bitbox_e2e.twin.browser import (
    BrowserOptions,
    PlaywrightBrowserTwin,
    build_launch_options,
    capture_url,
)
from bitbox_e2e.twin.device import SimulatorDevice
from bitbox_e2e.twin.driver_exec import (
    DriverRunOptions,
    DriverRunResult,
    ensure_driver_binary,
    run_driver,
)
from bitbox_e2e.twin.env import ManagedTwinEnv, TwinEnvOptions, TwinFactories
from bitbox_e2e.twin.etherscan import (
    AsyncEtherscanResponder,
    EtherscanCheck,
    InvalidChain,
    UriTooLarge,
    ValidChain,
    check_etherscan_request,
)
from bitbox_e2e.twin.evm import AnvilCluster
from bitbox_e2e.twin.protocols import (
    AppTwin,
    BridgeTwin,
    BrowserTwin,
    DeviceTwin,
    EvmTwin,
    GatewayProxy,
    IsolationBackend,
    SimulatorKind,
    SimulatorProvider,
    TwinEnv,
)
from bitbox_e2e.twin.proxy import (
    EgressPolicy,
    FixtureEntry,
    GatewayAddon,
    GatewayConfig,
    MitmGatewayProxy,
    RabbyFixtureStore,
)
from bitbox_e2e.twin.recorder import DeviceRecorder, FrameRecorder, GraphicalTarget, RecordedFrame
from bitbox_e2e.twin.screen import ScreenParser, parse_screens
from bitbox_e2e.twin.x11 import X11Window, XvfbDisplay

__all__ = [
    "AnvilCluster",
    "AppTwin",
    "AsyncEtherscanResponder",
    "BridgeTwin",
    "BrowserOptions",
    "BrowserTwin",
    "DeviceRecorder",
    "DeviceTwin",
    "DriverRunOptions",
    "DriverRunResult",
    "EgressPolicy",
    "EtherscanCheck",
    "EvmTwin",
    "FakeBridge",
    "FixtureEntry",
    "FrameRecorder",
    "GatewayAddon",
    "GatewayConfig",
    "GatewayProxy",
    "GraphicalTarget",
    "InvalidChain",
    "IsolationBackend",
    "ManagedTwinEnv",
    "MitmGatewayProxy",
    "PlaywrightBrowserTwin",
    "RabbyFixtureStore",
    "RealBridge",
    "RecordedFrame",
    "ScreenParser",
    "ServeWalletAppTwin",
    "ServeWalletBuildError",
    "SimulatorDevice",
    "SimulatorKind",
    "SimulatorProvider",
    "TwinEnv",
    "TwinEnvOptions",
    "TwinFactories",
    "UriTooLarge",
    "ValidChain",
    "X11Window",
    "XvfbDisplay",
    "build_launch_options",
    "build_servewallet",
    "capture_url",
    "check_etherscan_request",
    "create_bridge_app",
    "ensure_driver_binary",
    "parse_screens",
    "run_driver",
]
