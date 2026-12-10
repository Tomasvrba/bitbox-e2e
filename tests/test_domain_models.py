import inspect
import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from bitbox_e2e.domain import (
    ApiAdapter,
    ApiSuite,
    ApiSuiteResult,
    CommitRef,
    FlowCompleted,
    FlowErrored,
    FlowId,
    FlowPlugin,
    NetworkMode,
    RefSpec,
    ReleaseRef,
    RepoId,
    RunRecord,
    Screen,
    StepFailed,
    StepObservation,
    StepOutcome,
    StepPassed,
    StepRejected,
    TwinCapability,
    TwinConfig,
    TwinProfile,
    WorktreeRef,
)
from bitbox_e2e.domain.diff_models import (
    CaseChanged,
    CaseFixed,
    CaseFrameOnly,
    CaseKnownFailure,
    CaseNew,
    CaseOutcome,
    CaseRegressed,
    CaseUnchanged,
    FlowDiff,
    FrameAdded,
    FrameRemoved,
    FrameReplaced,
    MatrixEntry,
    MatrixReport,
    PrDiff,
    ReleaseMatrix,
    ReportMode,
    ScreenPair,
    Verdict,
    VisualRow,
)
from bitbox_e2e.domain.driver_schema import (
    BtcSignPsbtStep,
    DoneEvent,
    DriverScenario,
    MultisigScriptConfig,
    PolicyScriptConfig,
    StepEndErrEvent,
    StepEndOkEvent,
    dump_driver_event,
    parse_driver_event,
)
from bitbox_e2e.twin import (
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

SHA = "0123456789abcdef0123456789abcdef01234567"
KEYPATH = "m/44'/60'/0'/0/0"
RECIPIENT = "0xe6ce0a092a99700cd4ccccbb1fedc39cf53e6330"
SCREEN = Screen(step="sign", kind="confirm", fields={"title": "Send", "amount": "1 ETH"})

# Same lines as driver_events_serialize_to_wire in driver/src/tests.rs.
DRIVER_EVENT_LINES = [
    '{"event":"step-start","step":"pairing"}',
    '{"event":"pairing-code","code":"ab cd"}',
    '{"event":"pairing-code","code":null}',
    '{"event":"step-end","step":"sign","result":{"version":"v9.24.0"}}',
    '{"event":"step-end","step":"sign","result":{"address":"0xe6ce0a092a99700cd4ccccbb1fedc39cf53e6330"}}',
    '{"event":"step-end","step":"sign","result":{"signature":"00ff"}}',
    '{"event":"step-end","step":"sign","result":{"signatures_added":2}}',
    '{"event":"step-end","step":"sign","result":{}}',
    '{"event":"step-end","step":"sign","error":"user abort"}',
    '{"event":"done","ok":true}',
]

# The step shapes of every_step in driver/src/tests.rs, with placeholder PSBT and xpubs.
SCENARIO = {
    "steps": [
        {"op": "eth-address", "name": "addr", "chain_id": 1, "keypath": KEYPATH, "display": True},
        {"op": "eth-sign", "name": "legacy", "chain_id": 1, "keypath": KEYPATH, "nonce": "0x01",
         "gas_price": "0x3b9aca00", "gas_limit": "0x5208", "recipient": RECIPIENT,
         "value": "0x00", "data": ""},
        {"op": "eth-sign-1559", "name": "eip1559", "chain_id": 10, "keypath": KEYPATH,
         "nonce": "0x01", "max_priority_fee_per_gas": "0x01", "max_fee_per_gas": "0x02",
         "gas_limit": "0x5208", "recipient": RECIPIENT, "value": "0x00", "data": "0xabcd"},
        {"op": "eth-sign-message", "name": "msg", "chain_id": 1, "keypath": KEYPATH,
         "message": "hello"},
        {"op": "eth-sign-typed-data", "name": "typed", "chain_id": 1, "keypath": KEYPATH,
         "typed_data": {"types": {"EIP712Domain": []}, "primaryType": "EIP712Domain",
                        "domain": {"chainId": 1, "verifying": None}, "message": {"x": 1.5}}},
        {"op": "btc-sign-psbt", "name": "psbt", "coin": "tbtc", "psbt": "70736274ff",
         "registrations": [
             {"script_config": {"type": "multisig", "threshold": 1, "xpubs": ["tpubFAKE"],
                                "our_xpub_index": 0, "script_type": "p2wsh_p2sh"},
              "keypath": "m/48'/1'/0'/1'", "name": "vault"}],
         "force_script_config": {
             "script_config": {"type": "policy", "policy": "wsh(pk(@0/**))",
                               "keys": [{"root_fingerprint": "deadbeef",
                                         "keypath": "m/48'/1'/0'/2'", "xpub": "tpubFAKE"}]},
             "keypath": "m/48'/1'/0'/2'"},
         "format_unit": "sat"},
    ]
}  # fmt: skip


def round_trip[T](adapter: TypeAdapter[T], value: T) -> T:
    back = adapter.validate_json(adapter.dump_json(value))
    assert back == value
    return back


def test_models_are_frozen_and_closed() -> None:
    with pytest.raises(ValidationError):
        SCREEN.step = "other"  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValidationError, match="extra"):
        Screen.model_validate({"step": "s", "kind": "k", "colour": "red"})
    with pytest.raises(ValidationError):
        CommitRef(sha="not-a-sha")


def test_ref_specs_round_trip() -> None:
    adapter = TypeAdapter[RefSpec](RefSpec)
    fork = CommitRef(sha=SHA, remote="https://github.com/someone/bitbox02-firmware.git")
    refs = (CommitRef(sha=SHA), fork, WorktreeRef(path=Path("/src/fw")), ReleaseRef(version="v9"))
    for ref in refs:
        assert type(round_trip(adapter, ref)) is type(ref)
    assert CommitRef(sha=SHA).remote is None
    assert adapter.validate_python({"kind": "release", "version": "v9.24.0"}) == ReleaseRef(
        version="v9.24.0"
    )


def test_run_records_round_trip() -> None:
    twin = TwinConfig(network="clearnet", refs={RepoId.FIRMWARE: CommitRef(sha=SHA)})
    outcomes: list[StepOutcome] = [
        StepPassed(result={"signature": "00"}),
        StepRejected(reason="aborted on device"),
        StepFailed(error="timeout"),
        StepFailed(error="driver crashed", diagnostic="Traceback\n  line 1\nError: boom"),
    ]
    steps = tuple(
        StepObservation(id=f"s{i}", label="Sign", outcome=o, screens=(SCREEN,))
        for i, o in enumerate(outcomes)
    )
    for o, step in zip(outcomes, steps, strict=True):
        assert round_trip(TypeAdapter[StepOutcome](StepOutcome), o) == step.outcome
    adapter = TypeAdapter[RunRecord](RunRecord)
    round_trip(adapter, FlowCompleted(flow=FlowId.WC, twin=twin, steps=steps))
    round_trip(adapter, FlowErrored(flow=FlowId.RABBY, twin=TwinConfig(), error="anvil died"))
    assert json.loads(TwinConfig().model_dump_json())["product"] == "nova"


def test_diff_models_round_trip() -> None:
    rows: list[VisualRow] = [
        FrameReplaced(step="sign", before="a.png", after="b.png", marked="a-b.png"),
        FrameAdded(step="sign", after="c.png", style="photo"),
        FrameRemoved(step="sign", before="d.png"),
    ]
    pair = ScreenPair(before=SCREEN, after=None)
    cases: list[CaseOutcome] = [
        CaseRegressed(case_id="c1", error="boom", screens=(pair,), rows=tuple(rows)),
        CaseFixed(case_id="c2"),
        CaseKnownFailure(case_id="c3", error="old"),
        CaseChanged(case_id="c4", screens=(pair,)),
        CaseFrameOnly(case_id="c5", rows=(rows[0],)),
        CaseNew(case_id="c6"),
        CaseUnchanged(case_id="c7"),
    ]
    modes: list[ReportMode] = [
        PrDiff(repo=RepoId.API_GO, base=CommitRef(sha=SHA), head=WorktreeRef(path=Path("/x"))),
        ReleaseMatrix(releases=("v9.23.0", "v9.24.0")),
    ]
    for adapter, values in (
        (TypeAdapter[VisualRow](VisualRow), rows),
        (TypeAdapter[CaseOutcome](CaseOutcome), cases),
        (TypeAdapter[ReportMode](ReportMode), modes),
    ):
        for value in values:
            assert type(round_trip(adapter, value)) is type(value)
    assert FrameReplaced(step="s", before="a", after="b").marked is None
    flow = FlowDiff(flow=FlowId.WC, verdict=Verdict.PASS, proof_rows=(rows[1],))
    assert round_trip(TypeAdapter[FlowDiff](FlowDiff), flow).proof_rows == (rows[1],)


def test_matrix_report_round_trips() -> None:
    step = StepObservation(id="s", label="Sign", outcome=StepPassed())
    entries = (
        MatrixEntry(
            flow=FlowId.RABBY, release="v9.24.0", twin=TwinConfig(), verdict=Verdict.PASS,
            steps=(step,),
        ),
        MatrixEntry(
            flow=FlowId.RABBY, release="v9.23.0", twin=TwinConfig(), verdict=Verdict.ERROR,
            error="simulator did not boot",
        ),
    )  # fmt: skip
    report = MatrixReport(
        mode=ReleaseMatrix(releases=("v9.23.0", "v9.24.0")), verdict=Verdict.ERROR, entries=entries
    )
    assert round_trip(TypeAdapter[MatrixReport](MatrixReport), report) == report
    with pytest.raises(ValidationError, match="verdict"):
        MatrixReport.model_validate({"mode": {"releases": []}, "entries": []})


def test_driver_scenario_round_trips_with_rust_shapes() -> None:
    scenario = DriverScenario.model_validate(SCENARIO)
    assert json.loads(scenario.model_dump_json()) == SCENARIO
    psbt = scenario.steps[5]
    assert isinstance(psbt, BtcSignPsbtStep)
    assert isinstance(psbt.registrations[0].script_config, MultisigScriptConfig)
    assert psbt.force_script_config is not None
    assert isinstance(psbt.force_script_config.script_config, PolicyScriptConfig)


def test_driver_scenario_rejects_what_rust_rejects() -> None:
    step = {"op": "eth-sign-message", "name": "m", "chain_id": 1, "keypath": KEYPATH}
    bad = [
        {**step, "message": "x", "extra": 1},
        {**step, "op": "eth-sign1559", "message": "x"},
        {**step, "message": "x", "chain_id": -1},
        {"op": "btc-sign-psbt", "name": "p", "coin": "btc", "psbt": "",
         "force_script_config": {"keypath": "m/84'", "script_config": {
             "type": "simple", "script_type": "p2pkh"}}},
    ]  # fmt: skip
    for s in bad:
        with pytest.raises(ValidationError):
            DriverScenario.model_validate({"steps": [s]})


def test_driver_events_match_rust_wire_bytes() -> None:
    for line in DRIVER_EVENT_LINES:
        assert dump_driver_event(parse_driver_event(line)) == line
    assert isinstance(parse_driver_event(DRIVER_EVENT_LINES[7]), StepEndOkEvent)
    assert isinstance(parse_driver_event(DRIVER_EVENT_LINES[8]), StepEndErrEvent)
    assert dump_driver_event(DoneEvent(ok=False)) == '{"event":"done","ok":false}'


def test_step_end_needs_exactly_one_of_result_and_error() -> None:
    both = '{"event":"step-end","step":"s","result":{},"error":"x"}'
    neither = '{"event":"step-end","step":"s"}'
    for line in (both, neither, '{"event":"step-end","step":"s","result":{"version":1}}'):
        with pytest.raises(ValidationError):
            parse_driver_event(line)


class _Flow:
    flow_id = FlowId.DEVICE
    display_name = "Device tests"
    profile = TwinProfile(
        repos=frozenset({RepoId.FIRMWARE}), capabilities=frozenset({TwinCapability.DEVICE})
    )

    def run(self, twin: TwinConfig, out: Path, /) -> RunRecord:
        return FlowErrored(flow=self.flow_id, twin=twin, error=f"no simulator in {out}")


class _Api:
    suite = ApiSuite.API_RS

    def run_suite(self, repo_dir: Path, simulator_bin: Path, out: Path, /) -> ApiSuiteResult:
        assert repo_dir != simulator_bin
        return ApiSuiteResult(
            suite=self.suite, passed=("test_eth_address",), skipped=1, log=out / "log.txt"
        )


class _Device:
    port = 15423

    def current_screen(self) -> Screen | None:
        return SCREEN

    def frame_png(self) -> bytes:
        return b"\x89PNG"


class _Bridge:
    url = "http://127.0.0.1:8178"


class _Evm:
    chain_ids = frozenset({1})

    def rpc_url(self, chain_id: int, /) -> str:
        return f"http://127.0.0.1:{8644 + chain_id}"


class _Gateway:
    socks_port = 8660
    network: NetworkMode = "offline"
    ca_bundle = Path("ca.pem")

    def requests_log(self) -> Path:
        return Path("requests.jsonl")


class _Shooter:
    base_url = cdp_url = "http://127.0.0.1:1"

    def screenshot(self, path: Path, /) -> Path:
        return path


class _Env:
    config = TwinConfig()
    device = _Device()
    bridge = evm = gateway = app = browser = None

    def close(self) -> None:
        pass


class _Isolation:
    available = True

    def wrap(self, argv: Sequence[str], network: NetworkMode, /) -> tuple[str, ...]:
        return ("isolated.sh", f"--network={network}", *argv)


class _Simulators:
    def simulator(self, twin: TwinConfig, kind: SimulatorKind, /) -> Path:
        firmware = twin.refs.get(RepoId.FIRMWARE, ReleaseRef(version="latest"))
        return Path(f"/sims/{twin.product}-{twin.edition}/{firmware.kind}/{kind}")


CONFORMANCE: list[tuple[type, object]] = [
    (FlowPlugin, _Flow()),
    (ApiAdapter, _Api()),
    (DeviceTwin, _Device()),
    (BridgeTwin, _Bridge()),
    (EvmTwin, _Evm()),
    (GatewayProxy, _Gateway()),
    (AppTwin, _Shooter()),
    (BrowserTwin, _Shooter()),
    (TwinEnv, _Env()),
    (IsolationBackend, _Isolation()),
    (SimulatorProvider, _Simulators()),
]


@pytest.mark.parametrize(("protocol", "double"), CONFORMANCE)
def test_doubles_cover_protocol_members(protocol: type, double: object) -> None:
    members = {n for n, v in vars(protocol).items() if not n.startswith("_") and callable(v)}
    members |= {n for n, v in vars(protocol).items() if isinstance(v, property)}
    for name in members:
        assert hasattr(double, name), f"{type(double).__name__} lacks {protocol.__name__}.{name}"
        want = getattr(protocol, name)
        if inspect.isfunction(want):
            got = inspect.signature(getattr(double, name)).parameters
            assert len(got) == len(inspect.signature(want).parameters) - 1, name


def test_doubles_produce_valid_contract_values(tmp_path: Path) -> None:
    record = _Flow().run(TwinConfig(), tmp_path)
    assert isinstance(record, FlowErrored)
    assert _Api().run_suite(tmp_path / "repo", tmp_path / "sim", tmp_path).log.parent == tmp_path
    twin = TwinConfig(product="bb02", edition="btconly", refs={RepoId.FIRMWARE: CommitRef(sha=SHA)})
    assert _Simulators().simulator(twin, "graphical") == Path("/sims/bb02-btconly/commit/graphical")
    assert _Isolation().wrap(["anvil"], "tor") == ("isolated.sh", "--network=tor", "anvil")


def test_api_suite_results_name_their_tests() -> None:
    result = ApiSuiteResult(
        suite=ApiSuite.API_GO, passed=("TestA",), failed=("TestB", "TestC"), log=Path("go.log")
    )
    assert round_trip(TypeAdapter[ApiSuiteResult](ApiSuiteResult), result).failed[1] == "TestC"
    assert ApiSuiteResult(suite=ApiSuite.API_GO, log=Path("x")).passed == ()
    with pytest.raises(ValidationError):
        ApiSuiteResult(suite=ApiSuite.API_GO, skipped=-1, log=Path("x"))
