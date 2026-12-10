"""mitmdump's `-s` script for MitmGatewayProxy; the addon itself is bitbox_e2e.twin.proxy."""

from bitbox_e2e.twin.proxy import GatewayAddon

__all__ = ["addons"]

addons = [GatewayAddon()]
