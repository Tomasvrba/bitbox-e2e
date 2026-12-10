"""EVM chains the twins serve, and the addresses the eth matrix signs against."""

from collections.abc import Mapping
from types import MappingProxyType

from bitbox_e2e.domain.models import StrictModel


class ChainSpec(StrictModel):
    chain_id: int
    name: str
    coin_type: int
    # Local anvil port; None for chains no twin serves.
    anvil_port: int | None
    usdc_contract: str | None
    # Whether the firmware's token registry knows this chain's USDC.
    in_fw_registry: bool = False


CHAINS: Mapping[int, ChainSpec] = MappingProxyType(
    {
        spec.chain_id: spec
        for spec in (
            ChainSpec(
                chain_id=1,
                name="Ethereum",
                coin_type=60,
                anvil_port=8645,
                usdc_contract="0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
                in_fw_registry=True,
            ),
            ChainSpec(
                chain_id=10,
                name="Optimism",
                coin_type=60,
                anvil_port=8649,
                usdc_contract="0x0b2c639c533813f4aa9d7837caf62653d097ff85",
            ),
            ChainSpec(
                chain_id=56,
                name="BNB Smart Chain",
                coin_type=60,
                anvil_port=8651,
                usdc_contract="0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d",
            ),
            ChainSpec(
                chain_id=137,
                name="Polygon",
                coin_type=60,
                anvil_port=8648,
                usdc_contract="0x3c499c542cef5e3811e1192ce70d8cc03d5c3359",
            ),
            ChainSpec(
                chain_id=8453,
                name="Base",
                coin_type=60,
                anvil_port=8650,
                usdc_contract="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
            ),
            ChainSpec(
                chain_id=42161,
                name="Arbitrum One",
                coin_type=60,
                anvil_port=8647,
                usdc_contract="0xaf88d065e77c8cc2239327c5edb3a432268e5831",
            ),
            ChainSpec(
                chain_id=11155111,
                name="Sepolia",
                coin_type=1,
                anvil_port=8646,
                usdc_contract="0x1c7d4b196cb0c7b01d743fbc6116a902379c7238",
            ),
            # Not in the firmware's network table, for its unknown-network warnings.
            ChainSpec(
                chain_id=123456,
                name="Unknown",
                coin_type=60,
                anvil_port=None,
                usdc_contract=None,
            ),
        )
    }
)

ANVIL_PORTS: Mapping[int, int] = MappingProxyType(
    {cid: spec.anvil_port for cid, spec in CHAINS.items() if spec.anvil_port is not None}
)
SOCKS_PORT: int = 8660

# Steps every run goes through before the scenario's own; reports leave them out of diffs.
SETUP_STEPS: frozenset[str] = frozenset({"boot", "connect", "pairing", "seed", "setup"})

RECIPIENT = "0xe6ce0a092a99700cd4ccccbb1fedc39cf53e6330"
# m/44'/60'/0'/0/0 of the simulator seed.
OWNER = "0x416e88840eb6353e49252da2a2c140ea1f969d1a"
# Uniswap's Permit2, at the same address on every chain.
PERMIT2 = "0x000000000022d473030f116ddee9f6b43ac78ba3"
# Not in the firmware's ERC-20 registry on any chain.
UNKNOWN_CONTRACT = "0x9c23d67aea7b95d80942e3836bcdf7e708a747c1"
