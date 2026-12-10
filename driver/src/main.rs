//! Usage: bitbox-e2e-driver <scenario.json>, a scenario in the wire format of
//! `bitbox_e2e/domain/driver_schema.py`. Semantic checks belong to the device under test: firmware
//! test vectors include requests it must reject, such as `chain_id: 0`.

use anyhow::{anyhow, bail, Context, Result};
use bitbox_api::{btc, pb};
use serde::{Deserialize, Serialize};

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

/// A `snake_case` wire enum whose variants map one to one onto the bitbox-api protobuf enum `$pb`.
macro_rules! pb_enum {
    ($(#[$attr:meta])* $name:ident => $pb:ty { $($(#[$v:meta])* $variant:ident),+ }) => {
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
        #[serde(rename_all = "snake_case")]
        $(#[$attr])*
        enum $name { $($(#[$v])* $variant),+ }

        // `allow`, not `expect`: `script_config` already reaches two of these before Wave 1.
        #[cfg_attr(not(test), allow(dead_code, reason = "Wave 1 runner"))]
        impl $name {
            fn to_pb(self) -> $pb {
                match self { $(Self::$variant => <$pb>::$variant),+ }
            }
        }
    };
}

pb_enum!(Coin => pb::BtcCoin { Btc, Tbtc, Ltc });
pb_enum!(#[derive(Default)] FormatUnit => pb::btc_sign_init_request::FormatUnit {
    #[default] Default, Sat
});
pb_enum!(SimpleScriptType => pb::btc_script_config::SimpleType { P2wpkh, P2wpkhP2sh, P2tr });
pb_enum!(MultisigScriptType => pb::btc_script_config::multisig::ScriptType { P2wsh, P2wshP2sh });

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
#[cfg_attr(not(test), expect(dead_code, reason = "Wave 1 runner"))]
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
#[cfg_attr(not(test), expect(dead_code, reason = "Wave 1 runner"))]
#[derive(Debug, Serialize)]
#[serde(untagged)]
enum DriverStepOutcome {
    Ok { result: StepResult },
    Err { error: String },
}

#[cfg_attr(not(test), expect(dead_code, reason = "Wave 1 runner"))]
#[derive(Debug, Serialize)]
#[serde(untagged)]
enum StepResult {
    Pairing { version: String },
    Address { address: String },
    Signature { signature: String },
    BtcSignatures { signatures_added: u64 },
    Empty {},
}

// Byte fields are hex, optionally 0x-prefixed.
fn bytes(s: &str) -> Result<Vec<u8>> {
    hex::decode(s.trim_start_matches("0x")).with_context(|| format!("{s:?} is not hex"))
}

#[cfg_attr(not(test), expect(dead_code, reason = "Wave 1 runner"))]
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

fn key_origin(k: &KeyOriginInfo) -> Result<btc::KeyOriginInfo> {
    let fingerprint = k.root_fingerprint.as_deref().map(str::parse).transpose();
    Ok(btc::KeyOriginInfo {
        root_fingerprint: fingerprint.with_context(|| format!("invalid fingerprint in {k:?}"))?,
        keypath: k.keypath.as_deref().map(keypath).transpose()?,
        xpub: xpub(&k.xpub)?,
    })
}

#[cfg_attr(not(test), expect(dead_code, reason = "Wave 1 runner"))]
fn script_config(c: &ScriptConfig) -> Result<pb::BtcScriptConfig> {
    Ok(match c {
        ScriptConfig::Simple { script_type } => btc::make_script_config_simple(script_type.to_pb()),
        ScriptConfig::Multisig {
            threshold,
            xpubs,
            our_xpub_index,
            script_type,
        } => {
            let xpubs = xpubs.iter().map(|x| xpub(x)).collect::<Result<Vec<_>>>()?;
            btc::make_script_config_multisig(
                *threshold,
                &xpubs,
                *our_xpub_index,
                script_type.to_pb(),
            )
        }
        ScriptConfig::Policy { policy, keys } => {
            let keys = keys.iter().map(key_origin).collect::<Result<Vec<_>>>()?;
            btc::make_script_config_policy(policy, &keys)
        }
    })
}

fn main() -> Result<()> {
    let path = std::env::args().nth(1).context("missing <scenario.json>")?;
    let text = std::fs::read_to_string(&path).with_context(|| format!("reading {path}"))?;
    let scenario: Scenario =
        serde_json::from_str(&text).with_context(|| format!("parsing {path}"))?;
    bail!(
        "{path}: parsed {} steps; running them on a simulator is implemented in Wave 1",
        scenario.steps.len()
    )
}

#[cfg(test)]
mod tests;
