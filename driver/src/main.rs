//! Parses and validates a scenario against the wire contract shared with
//! `bitbox_e2e/domain/driver_schema.py`. Running a scenario on a simulator lands in Wave 1; until
//! then a valid scenario still exits non-zero so no caller mistakes validation for a run.
//!
//! Usage: bitbox-e2e-driver <scenario.json>

use std::collections::HashSet;

use anyhow::{anyhow, bail, ensure, Context, Result};
use bitbox_api::pb;
use serde::{Deserialize, Serialize};

/// Step names the driver emits itself before the scenario's own steps.
const DRIVER_STEPS: [&str; 2] = ["pairing", "seed"];

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Scenario {
    steps: Vec<Step>,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "kebab-case", deny_unknown_fields)]
enum Step {
    EthAddress {
        name: String,
        chain_id: u64,
        keypath: String,
        #[serde(default)]
        display: bool,
    },
    EthSign {
        name: String,
        chain_id: u64,
        keypath: String,
        nonce: String,
        gas_price: String,
        gas_limit: String,
        recipient: String,
        value: String,
        data: String,
    },
    // kebab-case alone would make this `eth-sign1559`.
    #[serde(rename = "eth-sign-1559")]
    EthSign1559 {
        name: String,
        chain_id: u64,
        keypath: String,
        nonce: String,
        max_priority_fee_per_gas: String,
        max_fee_per_gas: String,
        gas_limit: String,
        recipient: String,
        value: String,
        data: String,
    },
    EthSignMessage {
        name: String,
        chain_id: u64,
        keypath: String,
        message: String,
    },
    // `typed_data` is the EIP-712 JSON object as dapps pass it to eth_signTypedData_v4.
    EthSignTypedData {
        name: String,
        chain_id: u64,
        keypath: String,
        typed_data: serde_json::Value,
    },
    // Mirrors bitbox-api-rs tests/test_btc_psbt.rs, so firmware BTC test vectors run unchanged.
    // Registrations run first as their own step `<name>-register`.
    BtcSignPsbt {
        name: String,
        coin: Coin,
        psbt: String,
        #[serde(default)]
        registrations: Vec<Registration>,
        #[serde(default)]
        force_script_config: Option<ScriptConfigWithKeypath>,
        #[serde(default)]
        format_unit: FormatUnit,
    },
}

impl Step {
    fn name(&self) -> &str {
        match self {
            Step::EthAddress { name, .. }
            | Step::EthSign { name, .. }
            | Step::EthSign1559 { name, .. }
            | Step::EthSignMessage { name, .. }
            | Step::EthSignTypedData { name, .. }
            | Step::BtcSignPsbt { name, .. } => name,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Coin {
    Btc,
    Tbtc,
    Ltc,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum FormatUnit {
    #[default]
    Default,
    Sat,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum SimpleScriptType {
    P2wpkh,
    P2wpkhP2sh,
    P2tr,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum MultisigScriptType {
    P2wsh,
    P2wshP2sh,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Registration {
    script_config: ScriptConfig,
    keypath: Option<String>,
    name: String,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ScriptConfigWithKeypath {
    script_config: ScriptConfig,
    keypath: String,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum ScriptConfig {
    Simple {
        script_type: SimpleScriptType,
    },
    Multisig {
        threshold: u32,
        xpubs: Vec<String>,
        our_xpub_index: u32,
        script_type: MultisigScriptType,
    },
    Policy {
        policy: String,
        keys: Vec<KeyOriginInfo>,
    },
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct KeyOriginInfo {
    root_fingerprint: Option<String>,
    keypath: Option<String>,
    xpub: String,
}

/// One JSON line on stdout per event. The Wave 1 runner emits these.
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "emitted by the Wave 1 simulator runner")
)]
#[derive(Debug, Serialize)]
#[serde(tag = "event", rename_all = "kebab-case")]
enum DriverEvent {
    StepStart {
        step: String,
    },
    PairingCode {
        code: Option<String>,
    },
    StepEnd {
        step: String,
        #[serde(flatten)]
        outcome: DriverStepOutcome,
    },
    Done {
        ok: bool,
    },
}

/// Exactly one of `result` or `error` is on the wire.
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "emitted by the Wave 1 simulator runner")
)]
#[derive(Debug, Serialize)]
#[serde(untagged)]
enum DriverStepOutcome {
    Ok { result: StepResult },
    Err { error: String },
}

#[cfg_attr(
    not(test),
    expect(dead_code, reason = "emitted by the Wave 1 simulator runner")
)]
#[derive(Debug, Serialize)]
#[serde(untagged)]
enum StepResult {
    Pairing { version: String },
    Address { address: String },
    Signature { signature: String },
    BtcSignatures { signatures_added: u64 },
    Empty {},
}

impl Coin {
    #[cfg_attr(
        not(test),
        expect(dead_code, reason = "used by the Wave 1 simulator runner")
    )]
    fn to_pb(self) -> pb::BtcCoin {
        match self {
            Coin::Btc => pb::BtcCoin::Btc,
            Coin::Tbtc => pb::BtcCoin::Tbtc,
            Coin::Ltc => pb::BtcCoin::Ltc,
        }
    }
}

impl FormatUnit {
    #[cfg_attr(
        not(test),
        expect(dead_code, reason = "used by the Wave 1 simulator runner")
    )]
    fn to_pb(self) -> pb::btc_sign_init_request::FormatUnit {
        match self {
            FormatUnit::Default => pb::btc_sign_init_request::FormatUnit::Default,
            FormatUnit::Sat => pb::btc_sign_init_request::FormatUnit::Sat,
        }
    }
}

impl SimpleScriptType {
    fn to_pb(self) -> pb::btc_script_config::SimpleType {
        use pb::btc_script_config::SimpleType;
        match self {
            SimpleScriptType::P2wpkh => SimpleType::P2wpkh,
            SimpleScriptType::P2wpkhP2sh => SimpleType::P2wpkhP2sh,
            SimpleScriptType::P2tr => SimpleType::P2tr,
        }
    }
}

impl MultisigScriptType {
    fn to_pb(self) -> pb::btc_script_config::multisig::ScriptType {
        use pb::btc_script_config::multisig::ScriptType;
        match self {
            MultisigScriptType::P2wsh => ScriptType::P2wsh,
            MultisigScriptType::P2wshP2sh => ScriptType::P2wshP2sh,
        }
    }
}

// Byte fields are hex, optionally 0x-prefixed.
fn bytes(s: &str) -> Result<Vec<u8>> {
    hex::decode(s.trim_start_matches("0x")).with_context(|| format!("{s:?} is not hex"))
}

fn address(s: &str) -> Result<[u8; 20]> {
    bytes(s)?
        .try_into()
        .map_err(|b: Vec<u8>| anyhow!("address {s:?} has {} bytes, want 20", b.len()))
}

fn keypath(s: &str) -> Result<bitbox_api::Keypath> {
    bitbox_api::Keypath::try_from(s).with_context(|| format!("invalid keypath {s:?}"))
}

fn xpub(s: &str) -> Result<bitcoin::bip32::Xpub> {
    s.parse().with_context(|| format!("invalid xpub {s:?}"))
}

fn key_origin(k: &KeyOriginInfo) -> Result<bitbox_api::btc::KeyOriginInfo> {
    let root_fingerprint = match &k.root_fingerprint {
        Some(f) => Some(
            f.parse()
                .with_context(|| format!("invalid fingerprint {f:?}"))?,
        ),
        None => None,
    };
    Ok(bitbox_api::btc::KeyOriginInfo {
        root_fingerprint,
        keypath: k.keypath.as_deref().map(keypath).transpose()?,
        xpub: xpub(&k.xpub)?,
    })
}

fn script_config(c: &ScriptConfig) -> Result<pb::BtcScriptConfig> {
    Ok(match c {
        ScriptConfig::Simple { script_type } => {
            bitbox_api::btc::make_script_config_simple(script_type.to_pb())
        }
        ScriptConfig::Multisig {
            threshold,
            xpubs,
            our_xpub_index,
            script_type,
        } => {
            let xpubs = xpubs.iter().map(|x| xpub(x)).collect::<Result<Vec<_>>>()?;
            bitbox_api::btc::make_script_config_multisig(
                *threshold,
                &xpubs,
                *our_xpub_index,
                script_type.to_pb(),
            )
        }
        ScriptConfig::Policy { policy, keys } => {
            let keys = keys.iter().map(key_origin).collect::<Result<Vec<_>>>()?;
            bitbox_api::btc::make_script_config_policy(policy, &keys)
        }
    })
}

fn eth_target(chain_id: u64, path: &str) -> Result<()> {
    ensure!(chain_id > 0, "chain_id must be positive");
    keypath(path)?;
    Ok(())
}

fn eth_tx<S: AsRef<str>>(numbers: &[S], recipient: &str) -> Result<()> {
    for n in numbers {
        bytes(n.as_ref())?;
    }
    address(recipient)?;
    Ok(())
}

fn btc_psbt(
    psbt: &str,
    registrations: &[Registration],
    force: Option<&ScriptConfigWithKeypath>,
) -> Result<()> {
    bitcoin::psbt::Psbt::deserialize(&bytes(psbt)?).context("invalid PSBT")?;
    for r in registrations {
        ensure!(
            !r.name.is_empty(),
            "registration names are shown on the device"
        );
        script_config(&r.script_config)?;
        r.keypath.as_deref().map(keypath).transpose()?;
    }
    if let Some(f) = force {
        script_config(&f.script_config)?;
        keypath(&f.keypath)?;
    }
    Ok(())
}

// Syntax only: firmware test vectors include requests the device must reject, so semantic checks
// (thresholds, chain support) belong to the device under test.
fn validate_step(step: &Step) -> Result<()> {
    match step {
        Step::EthAddress {
            chain_id, keypath, ..
        }
        | Step::EthSignMessage {
            chain_id, keypath, ..
        } => eth_target(*chain_id, keypath),
        Step::EthSignTypedData {
            chain_id,
            keypath,
            typed_data,
            ..
        } => {
            ensure!(
                typed_data.is_object(),
                "typed_data must be an EIP-712 JSON object"
            );
            eth_target(*chain_id, keypath)
        }
        Step::EthSign {
            chain_id,
            keypath,
            nonce,
            gas_price,
            gas_limit,
            recipient,
            value,
            data,
            ..
        } => {
            eth_target(*chain_id, keypath)?;
            eth_tx(&[nonce, gas_price, gas_limit, value, data], recipient)
        }
        Step::EthSign1559 {
            chain_id,
            keypath,
            nonce,
            max_priority_fee_per_gas,
            max_fee_per_gas,
            gas_limit,
            recipient,
            value,
            data,
            ..
        } => {
            eth_target(*chain_id, keypath)?;
            let numbers = [
                nonce,
                max_priority_fee_per_gas,
                max_fee_per_gas,
                gas_limit,
                value,
                data,
            ];
            eth_tx(&numbers, recipient)
        }
        Step::BtcSignPsbt {
            psbt,
            registrations,
            force_script_config,
            ..
        } => btc_psbt(psbt, registrations, force_script_config.as_ref()),
    }
}

fn validate(scenario: &Scenario) -> Result<()> {
    ensure!(!scenario.steps.is_empty(), "scenario has no steps");
    // Reports key screens and results by step name, so names must be unique.
    let mut seen: HashSet<String> = DRIVER_STEPS.iter().map(ToString::to_string).collect();
    for step in &scenario.steps {
        let name = step.name();
        ensure!(!name.is_empty(), "every step needs a name");
        if let Step::BtcSignPsbt { registrations, .. } = step {
            let register = format!("{name}-register");
            ensure!(
                registrations.is_empty() || seen.insert(register),
                "{name}-register is taken"
            );
        }
        ensure!(seen.insert(name.to_owned()), "step name {name:?} is taken");
        validate_step(step).with_context(|| format!("step {name:?}"))?;
    }
    Ok(())
}

fn main() -> Result<()> {
    let path = std::env::args()
        .nth(1)
        .context("usage: bitbox-e2e-driver <scenario.json>")?;
    let text = std::fs::read_to_string(&path).with_context(|| format!("reading {path}"))?;
    let scenario: Scenario =
        serde_json::from_str(&text).with_context(|| format!("parsing {path}"))?;
    validate(&scenario).with_context(|| format!("validating {path}"))?;
    bail!(
        "{path}: {} valid steps; running them on a simulator is implemented in Wave 1",
        scenario.steps.len()
    )
}

#[cfg(test)]
mod tests;
