use super::*;
use anyhow::ensure;
use serde_json::{json, Value};

const KEYPATH: &str = "m/44'/60'/0'/0/0";
const RECIPIENT: &str = "0xe6ce0a092a99700cd4ccccbb1fedc39cf53e6330";

fn test_xpub() -> Result<String> {
    let secp = bitcoin::secp256k1::Secp256k1::new();
    let master = bitcoin::bip32::Xpriv::new_master(bitcoin::NetworkKind::Test, &[7; 32])?;
    Ok(bitcoin::bip32::Xpub::from_priv(&secp, &master).to_string())
}

fn empty_psbt_hex() -> Result<String> {
    let tx = bitcoin::Transaction {
        version: bitcoin::transaction::Version::TWO,
        lock_time: bitcoin::absolute::LockTime::ZERO,
        input: vec![],
        output: vec![],
    };
    Ok(bitcoin::psbt::Psbt::from_unsigned_tx(tx)?.serialize_hex())
}

fn every_step() -> Result<Value> {
    let xpub = test_xpub()?;
    Ok(json!({"steps": [
        {"op": "eth-address", "name": "addr", "chain_id": 1, "keypath": KEYPATH, "display": true},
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
                        "domain": {}, "message": {}}},
        {"op": "btc-sign-psbt", "name": "psbt", "coin": "tbtc", "psbt": empty_psbt_hex()?,
         "registrations": [
            {"script_config": {"type": "multisig", "threshold": 1, "xpubs": [xpub],
                               "our_xpub_index": 0, "script_type": "p2wsh_p2sh"},
             "keypath": "m/48'/1'/0'/1'", "name": "vault"}],
         "force_script_config": {"script_config": {"type": "policy", "policy": "wsh(pk(@0/**))",
             "keys": [{"root_fingerprint": "deadbeef", "keypath": "m/48'/1'/0'/2'",
                       "xpub": xpub}]}, "keypath": "m/48'/1'/0'/2'"},
         "format_unit": "sat"}
    ]}))
}

#[test]
fn simple_script_types_use_vector_names() -> Result<()> {
    for (wire, want) in [
        ("p2wpkh", SimpleScriptType::P2wpkh),
        ("p2wpkh_p2sh", SimpleScriptType::P2wpkhP2sh),
        ("p2tr", SimpleScriptType::P2tr),
    ] {
        let got: SimpleScriptType = serde_json::from_value(json!(wire))?;
        ensure!(got == want, "{wire} parsed as {got:?}");
        ensure!(
            serde_json::to_value(got)? == json!(wire),
            "{got:?} did not serialize as {wire}"
        );
    }
    Ok(())
}

#[test]
fn multisig_script_types_use_vector_names() -> Result<()> {
    for (wire, want) in [
        ("p2wsh", MultisigScriptType::P2wsh),
        ("p2wsh_p2sh", MultisigScriptType::P2wshP2sh),
    ] {
        let got: MultisigScriptType = serde_json::from_value(json!(wire))?;
        ensure!(got == want, "{wire} parsed as {got:?}");
        ensure!(
            serde_json::to_value(got)? == json!(wire),
            "{got:?} did not serialize as {wire}"
        );
    }
    Ok(())
}

#[test]
fn invalid_script_type_is_rejected() -> Result<()> {
    let simple = json!({"type": "simple", "script_type": "p2pkh"});
    ensure!(serde_json::from_value::<ScriptConfig>(simple).is_err());
    let multisig = json!({"type": "multisig", "threshold": 1, "xpubs": [],
                          "our_xpub_index": 0, "script_type": "p2wpkh"});
    ensure!(serde_json::from_value::<ScriptConfig>(multisig).is_err());
    Ok(())
}

#[test]
fn unknown_fields_are_rejected() -> Result<()> {
    let step = json!({"steps": [{"op": "eth-sign-message", "name": "m", "chain_id": 1,
                                 "keypath": KEYPATH, "message": "x", "extra": 1}]});
    ensure!(serde_json::from_value::<Scenario>(step).is_err());
    let config = json!({"type": "simple", "script_type": "p2tr", "extra": 1});
    ensure!(serde_json::from_value::<ScriptConfig>(config).is_err());
    Ok(())
}

#[test]
fn scenario_round_trips() -> Result<()> {
    let wire = every_step()?;
    let scenario: Scenario = serde_json::from_value(wire.clone())?;
    ensure!(
        serde_json::to_value(&scenario)? == wire,
        "scenario did not round-trip"
    );
    Ok(())
}

#[test]
fn script_config_builds_every_variant() -> Result<()> {
    use pb::btc_script_config::Config;
    let xpub = test_xpub()?;
    let simple = json!({"type": "simple", "script_type": "p2wpkh_p2sh"});
    let multisig = json!({"type": "multisig", "threshold": 1, "xpubs": [xpub],
                          "our_xpub_index": 0, "script_type": "p2wsh"});
    let policy = json!({"type": "policy", "policy": "wsh(pk(@0/**))",
        "keys": [{"root_fingerprint": "deadbeef", "keypath": "m/48'/1'/0'/2'", "xpub": xpub}]});
    let built = [simple, multisig, policy]
        .into_iter()
        .map(|wire| Ok(script_config(&serde_json::from_value(wire)?)?.config))
        .collect::<Result<Vec<_>>>()?;
    let [Some(Config::SimpleType(simple)), Some(Config::Multisig(multisig)), Some(Config::Policy(policy))] =
        built.as_slice()
    else {
        bail!("unexpected configs {built:?}");
    };
    ensure!(*simple == pb::btc_script_config::SimpleType::P2wpkhP2sh as i32);
    ensure!(multisig.threshold == 1 && multisig.xpubs.len() == 1);
    ensure!(multisig.script_type == pb::btc_script_config::multisig::ScriptType::P2wsh as i32);
    ensure!(policy.policy == "wsh(pk(@0/**))" && policy.keys.len() == 1);
    Ok(())
}

#[test]
fn script_config_rejects_malformed_keys() -> Result<()> {
    let bad_xpub = json!({"type": "multisig", "threshold": 1, "xpubs": ["xpub-nope"],
                          "our_xpub_index": 0, "script_type": "p2wsh"});
    let bad_fingerprint = json!({"type": "policy", "policy": "wsh(pk(@0/**))",
        "keys": [{"root_fingerprint": "zz", "xpub": test_xpub()?}]});
    for wire in [bad_xpub, bad_fingerprint] {
        let config: ScriptConfig = serde_json::from_value(wire)?;
        ensure!(script_config(&config).is_err(), "accepted {config:?}");
    }
    Ok(())
}

#[test]
fn hex_fields_accept_optional_prefix() -> Result<()> {
    ensure!(bytes("0xabcd")? == [0xab, 0xcd] && bytes("abcd")? == [0xab, 0xcd]);
    ensure!(bytes("")?.is_empty());
    ensure!(address(RECIPIENT)?[0] == 0xe6);
    ensure!(bytes("zz").is_err() && address("0xabcd").is_err());
    Ok(())
}

#[test]
fn pb_mappings_cover_every_variant() -> Result<()> {
    ensure!(Coin::Btc.to_pb() == pb::BtcCoin::Btc);
    ensure!(Coin::Tbtc.to_pb() == pb::BtcCoin::Tbtc);
    ensure!(Coin::Ltc.to_pb() == pb::BtcCoin::Ltc);
    ensure!(FormatUnit::default().to_pb() == pb::btc_sign_init_request::FormatUnit::Default);
    ensure!(FormatUnit::Sat.to_pb() == pb::btc_sign_init_request::FormatUnit::Sat);
    Ok(())
}

// tests/test_domain_models.py asserts the same lines, so both sides stay byte-identical.
#[test]
fn driver_events_serialize_to_wire() -> Result<()> {
    let step_end = |outcome| DriverEvent::StepEnd {
        step: "sign".into(),
        outcome,
    };
    let ok = |result| step_end(DriverStepOutcome::Ok { result });
    let cases = [
        (
            DriverEvent::StepStart {
                step: "pairing".into(),
            },
            r#"{"event":"step-start","step":"pairing"}"#,
        ),
        (
            DriverEvent::PairingCode {
                code: Some("ab cd".into()),
            },
            r#"{"event":"pairing-code","code":"ab cd"}"#,
        ),
        (
            DriverEvent::PairingCode { code: None },
            r#"{"event":"pairing-code","code":null}"#,
        ),
        (
            ok(StepResult::Pairing {
                version: "v9.24.0".into(),
            }),
            r#"{"event":"step-end","step":"sign","result":{"version":"v9.24.0"}}"#,
        ),
        (
            ok(StepResult::Address {
                address: RECIPIENT.into(),
            }),
            r#"{"event":"step-end","step":"sign","result":{"address":"0xe6ce0a092a99700cd4ccccbb1fedc39cf53e6330"}}"#,
        ),
        (
            ok(StepResult::Signature {
                signature: "00ff".into(),
            }),
            r#"{"event":"step-end","step":"sign","result":{"signature":"00ff"}}"#,
        ),
        (
            ok(StepResult::BtcSignatures {
                signatures_added: 2,
            }),
            r#"{"event":"step-end","step":"sign","result":{"signatures_added":2}}"#,
        ),
        (
            ok(StepResult::Empty {}),
            r#"{"event":"step-end","step":"sign","result":{}}"#,
        ),
        (
            step_end(DriverStepOutcome::Err {
                error: "user abort".into(),
            }),
            r#"{"event":"step-end","step":"sign","error":"user abort"}"#,
        ),
        (
            DriverEvent::Done { ok: true },
            r#"{"event":"done","ok":true}"#,
        ),
    ];
    for (event, want) in cases {
        let got = serde_json::to_string(&event)?;
        ensure!(got == want, "{event:?} serialized as {got}, want {want}");
    }
    Ok(())
}
