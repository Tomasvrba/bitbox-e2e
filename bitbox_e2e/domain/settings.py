"""The one place the process environment is read. Everything else takes a `Settings`."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

_E2E_DIR = Path(__file__).resolve().parents[2]


def _default_jobs() -> int:
    # A graphical simulator busy-loops a core and misses host polls under load, so only half
    # the CPUs run units at once.
    return max(1, (os.cpu_count() or 2) // 2)


def _path(environ: Mapping[str, str], name: str, default: Path) -> Path:
    value = environ.get(name)
    return Path(value) if value else default


def _optional_path(environ: Mapping[str, str], name: str) -> Path | None:
    value = environ.get(name)
    return Path(value) if value else None


class Settings(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    e2e_dir: Path
    workspace: Path
    cache_dir: Path
    tools_dir: Path
    firmware_dir: Path
    wallet_app_dir: Path
    bridge_dir: Path
    api_rs_dir: Path
    api_go_dir: Path
    api_ts_dir: Path
    rabby_dir: Path
    node_bin: Path | None
    anvil_bin: Path
    playwright_browsers_path: Path | None
    cargo_target_dir: Path | None
    sim_port: int = 15423
    jobs: int = Field(ge=1)
    bundle_format: int = 4

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        """Settings from `environ`, or from the process environment when it is None."""
        env = os.environ if environ is None else environ
        home = _path(env, "HOME", Path.home())
        workspace = _path(env, "BITBOX_WORKSPACE", _E2E_DIR.parent)
        e2e_home = _path(env, "BITBOX_E2E_HOME", home / ".local" / "share" / "bitbox-e2e")
        tools_dir = _path(env, "BITBOX_E2E_TOOLS", e2e_home / "tools")
        jobs = env.get("BITBOX_E2E_JOBS")
        return cls(
            e2e_dir=_E2E_DIR,
            workspace=workspace,
            cache_dir=_path(env, "BITBOX_E2E_CACHE", home / ".cache" / "bitbox-e2e"),
            tools_dir=tools_dir,
            firmware_dir=_path(env, "BITBOX_FIRMWARE", workspace / "bitbox02-firmware"),
            wallet_app_dir=_path(env, "BITBOX_WALLET_APP", workspace / "bitbox-wallet-app"),
            bridge_dir=_path(env, "BITBOX_BRIDGE", workspace / "bitbox-bridge"),
            api_rs_dir=_path(env, "BITBOX_API_RS", workspace / "bitbox-api-rs"),
            api_go_dir=_path(env, "BITBOX_API_GO", workspace / "bitbox02-api-go"),
            api_ts_dir=_path(env, "BITBOX_API_TS", workspace / "bitbox-api-ts"),
            rabby_dir=_path(env, "BITBOX_RABBY", workspace / "Rabby"),
            node_bin=_optional_path(env, "BITBOX_NODE_BIN"),
            anvil_bin=_path(env, "ANVIL", tools_dir / "foundry" / "bin" / "anvil"),
            playwright_browsers_path=_optional_path(env, "PLAYWRIGHT_BROWSERS_PATH"),
            cargo_target_dir=_optional_path(env, "CARGO_TARGET_DIR"),
            jobs=int(jobs) if jobs else _default_jobs(),
        )
