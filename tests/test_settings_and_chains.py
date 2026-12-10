import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from bitbox_e2e.domain import (
    ANVIL_PORTS,
    CHAINS,
    OWNER,
    PERMIT2,
    RECIPIENT,
    SETUP_STEPS,
    SOCKS_PORT,
    UNKNOWN_CONTRACT,
    Settings,
)

HOME = Path("/home/fake")
E2E_DIR = Path(__file__).resolve().parents[1]


def test_defaults_follow_legacy_layout() -> None:
    s = Settings.from_env({"HOME": str(HOME)})
    assert s.e2e_dir == E2E_DIR
    assert s.workspace == E2E_DIR.parent
    assert s.cache_dir == HOME / ".cache" / "bitbox-e2e"
    assert s.tools_dir == HOME / ".local" / "share" / "bitbox-e2e" / "tools"
    assert s.firmware_dir == E2E_DIR.parent / "bitbox02-firmware"
    assert s.rabby_dir == E2E_DIR.parent / "Rabby"
    assert s.anvil_bin == s.tools_dir / "foundry" / "bin" / "anvil"
    assert (s.node_bin, s.playwright_browsers_path, s.cargo_target_dir) == (None, None, None)
    assert (s.sim_port, s.bundle_format) == (15423, 4)


def test_legacy_env_vars_override() -> None:
    env = {
        "HOME": str(HOME),
        "BITBOX_WORKSPACE": "/ws",
        "BITBOX_E2E_CACHE": "/cache",
        "BITBOX_E2E_TOOLS": "/tools",
        "BITBOX_FIRMWARE": "/fw",
        "BITBOX_WALLET_APP": "/app",
        "BITBOX_BRIDGE": "/bridge",
        "BITBOX_API_RS": "/rs",
        "BITBOX_API_GO": "/go",
        "BITBOX_API_TS": "/ts",
        "BITBOX_RABBY": "/rabby",
        "BITBOX_NODE_BIN": "/node/bin",
        "ANVIL": "/bin/anvil",
        "PLAYWRIGHT_BROWSERS_PATH": "/pw",
        "CARGO_TARGET_DIR": "/target",
        "BITBOX_E2E_JOBS": "3",
    }
    s = Settings.from_env(env)
    assert (s.workspace, s.cache_dir, s.tools_dir) == (Path("/ws"), Path("/cache"), Path("/tools"))
    assert (s.firmware_dir, s.wallet_app_dir, s.bridge_dir) == (
        Path("/fw"),
        Path("/app"),
        Path("/bridge"),
    )
    assert (s.api_rs_dir, s.api_go_dir, s.api_ts_dir) == (Path("/rs"), Path("/go"), Path("/ts"))
    assert (s.rabby_dir, s.node_bin, s.anvil_bin) == (
        Path("/rabby"),
        Path("/node/bin"),
        Path("/bin/anvil"),
    )
    assert (s.playwright_browsers_path, s.cargo_target_dir) == (Path("/pw"), Path("/target"))
    assert s.jobs == 3


def test_workspace_moves_sibling_defaults() -> None:
    s = Settings.from_env({"HOME": str(HOME), "BITBOX_WORKSPACE": "/ws"})
    assert s.api_go_dir == Path("/ws/bitbox02-api-go")
    assert s.wallet_app_dir == Path("/ws/bitbox-wallet-app")


def test_e2e_home_is_the_tools_fallback() -> None:
    s = Settings.from_env({"HOME": str(HOME), "BITBOX_E2E_HOME": "/e2e-home"})
    assert s.tools_dir == Path("/e2e-home/tools")
    assert s.anvil_bin == Path("/e2e-home/tools/foundry/bin/anvil")
    explicit = Settings.from_env({"BITBOX_E2E_HOME": "/e2e-home", "BITBOX_E2E_TOOLS": "/t"})
    assert explicit.tools_dir == Path("/t")


@pytest.mark.parametrize(("cpus", "jobs"), [(None, 1), (1, 1), (2, 1), (16, 8)])
def test_jobs_default_to_half_the_cpus(
    monkeypatch: pytest.MonkeyPatch, cpus: int | None, jobs: int
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert Settings.from_env({"HOME": str(HOME)}).jobs == jobs


def test_process_environment_is_read_only_without_a_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BITBOX_E2E_JOBS", "5")
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    assert Settings.from_env().jobs == 5
    assert Settings.from_env({"HOME": str(HOME)}).jobs == 2


def test_settings_are_frozen_and_validated() -> None:
    s = Settings.from_env({"HOME": str(HOME)})
    with pytest.raises(ValidationError):
        s.jobs = 2  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValidationError):
        Settings.from_env({"HOME": str(HOME), "BITBOX_E2E_JOBS": "0"})
    with pytest.raises(ValidationError, match="extra"):
        Settings.model_validate({**s.model_dump(), "colour": "red"})


def test_chains_match_legacy_table() -> None:
    table = {
        cid: (c.name, c.coin_type, c.anvil_port, c.usdc_contract, c.in_fw_registry)
        for cid, c in CHAINS.items()
    }
    assert table == {
        1: ("Ethereum", 60, 8645, "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", True),
        10: ("Optimism", 60, 8649, "0x0b2c639c533813f4aa9d7837caf62653d097ff85", False),
        56: ("BNB Smart Chain", 60, 8651, "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d", False),
        137: ("Polygon", 60, 8648, "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359", False),
        8453: ("Base", 60, 8650, "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", False),
        42161: ("Arbitrum One", 60, 8647, "0xaf88d065e77c8cc2239327c5edb3a432268e5831", False),
        11155111: ("Sepolia", 1, 8646, "0x1c7d4b196cb0c7b01d743fbc6116a902379c7238", False),
        123456: ("Unknown", 60, None, None, False),
    }
    assert all(cid == c.chain_id for cid, c in CHAINS.items())
    with pytest.raises(TypeError):
        CHAINS[5] = CHAINS[1]  # pyright: ignore[reportIndexIssue]


def test_ports_steps_and_addresses() -> None:
    assert dict(ANVIL_PORTS) == {
        1: 8645,
        10: 8649,
        56: 8651,
        137: 8648,
        8453: 8650,
        42161: 8647,
        11155111: 8646,
    }
    assert SOCKS_PORT == 8660
    assert sorted(SETUP_STEPS) == ["boot", "connect", "pairing", "seed", "setup"]
    assert (RECIPIENT, OWNER, PERMIT2, UNKNOWN_CONTRACT) == (
        "0xe6ce0a092a99700cd4ccccbb1fedc39cf53e6330",
        "0x416e88840eb6353e49252da2a2c140ea1f969d1a",
        "0x000000000022d473030f116ddee9f6b43ac78ba3",
        "0x9c23d67aea7b95d80942e3836bcdf7e708a747c1",
    )
