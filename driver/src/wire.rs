//! The wire format of `bitbox_e2e/domain/driver_schema.py` and the pure conversions from it to
//! bitbox-api types. Semantic checks belong to the device under test: firmware test vectors include
//! requests it must reject, such as `chain_id: 0`.

use anyhow::{anyhow, Context, Result};
use bitbox_api::{btc, pb};
use serde::{Deserialize, Serialize};

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Scenario {
    pub(crate) steps: Vec<Step>,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "kebab-case", deny_unknown_fields)]
pub(crate) enum Step {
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
        pub(crate) enum $name { $($(#[$v])* $variant),+ }

        impl $name {
            pub(crate) fn to_pb(self) -> $pb {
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
pub(crate) struct Registration {
    pub(crate) script_config: ScriptConfig,
    pub(crate) keypath: Option<String>,
    pub(crate) name: String,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ScriptConfigWithKeypath {
    pub(crate) script_config: ScriptConfig,
    pub(crate) keypath: String,
}

#[derive(Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum ScriptConfig {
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
pub(crate) struct KeyOriginInfo {
    root_fingerprint: Option<String>,
    keypath: Option<String>,
    xpub: String,
}

/// One JSON line on stdout per event.
#[derive(Debug, Serialize)]
#[serde(tag = "event", rename_all = "kebab-case")]
pub(crate) enum DriverEvent {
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
#[derive(Debug, Serialize)]
#[serde(untagged)]
pub(crate) enum DriverStepOutcome {
    Ok { result: StepResult },
    Err { error: String },
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub(crate) enum StepResult {
    Pairing { version: String },
    Address { address: String },
    Signature { signature: String },
    BtcSignatures { signatures_added: u64 },
    Empty {},
}

// Byte fields are hex, optionally 0x-prefixed.
pub(crate) fn bytes(s: &str) -> Result<Vec<u8>> {
    hex::decode(s.strip_prefix("0x").unwrap_or(s)).with_context(|| format!("{s:?} is not hex"))
}

/// Numeric fields drop leading zero bytes: the firmware wants minimal big-endian encodings.
pub(crate) fn num(s: &str) -> Result<Vec<u8>> {
    let mut b = bytes(s)?;
    let first = b.iter().position(|&x| x != 0).unwrap_or(b.len());
    b.drain(..first);
    Ok(b)
}

pub(crate) fn address(s: &str) -> Result<[u8; 20]> {
    bytes(s)?
        .try_into()
        .map_err(|b: Vec<u8>| anyhow!("address {s:?} has {} bytes, want 20", b.len()))
}

pub(crate) fn keypath(s: &str) -> Result<bitbox_api::Keypath> {
    bitbox_api::Keypath::try_from(s).with_context(|| format!("invalid keypath {s:?}"))
}

pub(crate) fn xpub(s: &str) -> Result<bitcoin::bip32::Xpub> {
    s.parse().with_context(|| format!("invalid xpub {s:?}"))
}

pub(crate) fn key_origin(k: &KeyOriginInfo) -> Result<btc::KeyOriginInfo> {
    let fingerprint = k.root_fingerprint.as_deref().map(str::parse).transpose();
    Ok(btc::KeyOriginInfo {
        root_fingerprint: fingerprint.with_context(|| format!("invalid fingerprint in {k:?}"))?,
        keypath: k.keypath.as_deref().map(keypath).transpose()?,
        xpub: xpub(&k.xpub)?,
    })
}

pub(crate) fn script_config(c: &ScriptConfig) -> Result<pb::BtcScriptConfig> {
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

pub(crate) fn forced_config(c: &ScriptConfigWithKeypath) -> Result<pb::BtcScriptConfigWithKeypath> {
    Ok(pb::BtcScriptConfigWithKeypath {
        script_config: Some(script_config(&c.script_config)?),
        keypath: keypath(&c.keypath)?.to_vec(),
    })
}

pub(crate) fn parse_psbt(s: &str) -> Result<bitcoin::psbt::Psbt> {
    bitcoin::psbt::Psbt::deserialize(&bytes(s)?).context("invalid PSBT")
}

pub(crate) fn signature_count(psbt: &bitcoin::psbt::Psbt) -> usize {
    let per_input = |i: &bitcoin::psbt::Input| {
        i.partial_sigs.len() + usize::from(i.tap_key_sig.is_some()) + i.tap_script_sigs.len()
    };
    psbt.inputs.iter().map(per_input).sum()
}

pub(crate) fn step_name(step: &Step) -> &str {
    match step {
        Step::EthAddress { name, .. }
        | Step::EthSign { name, .. }
        | Step::EthSign1559 { name, .. }
        | Step::EthSignMessage { name, .. }
        | Step::EthSignTypedData { name, .. }
        | Step::BtcSignPsbt { name, .. } => name,
    }
}

/// The context chain on one line. bitbox-api errors repeat their source in their own message
/// (`bitbox error: {0}`), so a cause the previous message already ends with is skipped; a bare
/// device error then reads exactly like its `to_string()`.
pub(crate) fn format_error(err: &anyhow::Error) -> String {
    let mut out = err.to_string();
    for cause in err.chain().skip(1).map(ToString::to_string) {
        if !out.ends_with(&cause) {
            out = format!("{out}: {cause}");
        }
    }
    out
}
