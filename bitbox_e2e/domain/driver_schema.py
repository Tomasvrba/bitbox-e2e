"""The wire contract with the Rust driver (driver/src/main.rs): scenarios in, events out.

Field names and tags must match the serde attributes there; tests/test_domain_models.py checks
the event lines byte for byte against the strings driver/src/tests.rs asserts.
"""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Discriminator, Field, Tag, TypeAdapter

from bitbox_e2e.domain.models import StrictModel

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None

U64 = Annotated[int, Field(ge=0, lt=2**64)]
U32 = Annotated[int, Field(ge=0, lt=2**32)]


class Coin(StrEnum):
    BTC = "btc"
    TBTC = "tbtc"
    LTC = "ltc"


class FormatUnit(StrEnum):
    DEFAULT = "default"
    SAT = "sat"


class SimpleScriptType(StrEnum):
    P2WPKH = "p2wpkh"
    P2WPKH_P2SH = "p2wpkh_p2sh"
    P2TR = "p2tr"


class MultisigScriptType(StrEnum):
    P2WSH = "p2wsh"
    P2WSH_P2SH = "p2wsh_p2sh"


class KeyOriginInfo(StrictModel):
    root_fingerprint: str | None = None
    keypath: str | None = None
    xpub: str


class SimpleScriptConfig(StrictModel):
    type: Literal["simple"] = "simple"
    script_type: SimpleScriptType


class MultisigScriptConfig(StrictModel):
    type: Literal["multisig"] = "multisig"
    threshold: U32
    xpubs: tuple[str, ...]
    our_xpub_index: U32
    script_type: MultisigScriptType


class PolicyScriptConfig(StrictModel):
    type: Literal["policy"] = "policy"
    policy: str
    keys: tuple[KeyOriginInfo, ...]


ScriptConfig = Annotated[
    SimpleScriptConfig | MultisigScriptConfig | PolicyScriptConfig, Field(discriminator="type")
]


class Registration(StrictModel):
    script_config: ScriptConfig
    keypath: str | None = None
    name: str


class ScriptConfigWithKeypath(StrictModel):
    script_config: ScriptConfig
    keypath: str


class EthAddressStep(StrictModel):
    op: Literal["eth-address"] = "eth-address"
    name: str
    chain_id: U64
    keypath: str
    display: bool = False


class EthSignStep(StrictModel):
    op: Literal["eth-sign"] = "eth-sign"
    name: str
    chain_id: U64
    keypath: str
    nonce: str
    gas_price: str
    gas_limit: str
    recipient: str
    value: str
    data: str


class EthSign1559Step(StrictModel):
    op: Literal["eth-sign-1559"] = "eth-sign-1559"
    name: str
    chain_id: U64
    keypath: str
    nonce: str
    max_priority_fee_per_gas: str
    max_fee_per_gas: str
    gas_limit: str
    recipient: str
    value: str
    data: str


class EthSignMessageStep(StrictModel):
    op: Literal["eth-sign-message"] = "eth-sign-message"
    name: str
    chain_id: U64
    keypath: str
    message: str


class EthSignTypedDataStep(StrictModel):
    """`typed_data` is the EIP-712 object as dapps pass it to eth_signTypedData_v4."""

    op: Literal["eth-sign-typed-data"] = "eth-sign-typed-data"
    name: str
    chain_id: U64
    keypath: str
    typed_data: dict[str, JsonValue]


class BtcSignPsbtStep(StrictModel):
    """Same shape as the firmware's BTC test vectors, so they run unchanged."""

    op: Literal["btc-sign-psbt"] = "btc-sign-psbt"
    name: str
    coin: Coin
    psbt: str
    registrations: tuple[Registration, ...] = ()
    force_script_config: ScriptConfigWithKeypath | None = None
    format_unit: FormatUnit = FormatUnit.DEFAULT


DriverStep = Annotated[
    EthAddressStep
    | EthSignStep
    | EthSign1559Step
    | EthSignMessageStep
    | EthSignTypedDataStep
    | BtcSignPsbtStep,
    Field(discriminator="op"),
]


class DriverScenario(StrictModel):
    steps: tuple[DriverStep, ...]


class PairingResult(StrictModel):
    version: str


class AddressResult(StrictModel):
    address: str


class SignatureResult(StrictModel):
    signature: str


class BtcSignaturesResult(StrictModel):
    signatures_added: U64


class EmptyResult(StrictModel):
    pass


# Untagged on the wire; each shape has distinct keys, and extra="forbid" keeps them apart.
StepResult = PairingResult | AddressResult | SignatureResult | BtcSignaturesResult | EmptyResult


class StepStartEvent(StrictModel):
    event: Literal["step-start"] = "step-start"
    step: str


class PairingCodeEvent(StrictModel):
    event: Literal["pairing-code"] = "pairing-code"
    code: str | None


class StepEndOkEvent(StrictModel):
    event: Literal["step-end"] = "step-end"
    step: str
    result: StepResult


class StepEndErrEvent(StrictModel):
    event: Literal["step-end"] = "step-end"
    step: str
    error: str


class DoneEvent(StrictModel):
    event: Literal["done"] = "done"
    ok: bool


def _event_tag(value: object) -> str | None:
    """Both step-end shapes share the tag "step-end"; `error` tells them apart."""
    match value:
        case StrictModel():
            tag = _MODEL_TAGS.get(type(value))
        case {"event": "step-end", "error": str()}:
            tag = "step-end-err"
        case {"event": "step-end"}:
            tag = "step-end-ok"
        case {"event": str() as event}:
            tag = event
        case _:
            tag = None
    return tag


_MODEL_TAGS: dict[type[StrictModel], str] = {
    StepStartEvent: "step-start",
    PairingCodeEvent: "pairing-code",
    StepEndOkEvent: "step-end-ok",
    StepEndErrEvent: "step-end-err",
    DoneEvent: "done",
}

DriverEvent = Annotated[
    Annotated[StepStartEvent, Tag("step-start")]
    | Annotated[PairingCodeEvent, Tag("pairing-code")]
    | Annotated[StepEndOkEvent, Tag("step-end-ok")]
    | Annotated[StepEndErrEvent, Tag("step-end-err")]
    | Annotated[DoneEvent, Tag("done")],
    Discriminator(_event_tag),
]

_EVENT_ADAPTER: TypeAdapter[DriverEvent] = TypeAdapter(DriverEvent)


def parse_driver_event(line: str) -> DriverEvent:
    """One line of the driver's stdout."""
    return _EVENT_ADAPTER.validate_json(line)


def dump_driver_event(event: DriverEvent) -> str:
    """The exact line the driver prints for `event`."""
    return event.model_dump_json()
