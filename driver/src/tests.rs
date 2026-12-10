use super::*;
use crate::wire::*;
use anyhow::{anyhow, ensure};
use bitbox_api::error::{BitBoxError, Error as DeviceError};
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

fn cli(args: &[&str], env_port: Option<&str>) -> Result<CliArgs> {
    parse_args(args.iter().map(ToString::to_string), env_port)
}

fn want(endpoint: Option<&str>) -> CliArgs {
    CliArgs {
        scenario_path: PathBuf::from("s.json"),
        endpoint: endpoint.map(str::to_owned),
    }
}

#[test]
fn cli_accepts_every_endpoint_form() -> Result<()> {
    let local = Some("127.0.0.1:15424");
    let cases: [(&[&str], Option<&str>, Option<&str>); 9] = [
        (&["s.json"], None, None),
        (&["s.json"], Some(""), None),
        (
            &["s.json", "127.0.0.1:15423"],
            None,
            Some("127.0.0.1:15423"),
        ),
        (&["s.json", "sim.local:9000"], None, Some("sim.local:9000")),
        (&["s.json", "15424"], None, local),
        (&["s.json", "--port", "15424"], None, local),
        (&["--port", "15424", "s.json"], None, local),
        (&["--port=15424", "s.json"], None, local),
        (&["s.json"], Some("15424"), local),
    ];
    for (args, env_port, endpoint) in cases {
        let got = cli(args, env_port)?;
        ensure!(
            got == want(endpoint),
            "{args:?} {env_port:?} parsed as {got:?}"
        );
    }
    ensure!(cli(&["s.json", "--port", "15424"], Some("1"))? == want(local));
    ensure!(cli(&["s.json", "sim:1"], Some("2"))? == want(Some("sim:1")));
    Ok(())
}

#[test]
fn cli_rejects_bad_arguments() -> Result<()> {
    let cases: [(&[&str], Option<&str>); 14] = [
        (&[], None),
        (&["--port", "15424"], None),
        (&["s.json", "--port", "0"], None),
        (&["s.json", "--port=abc"], None),
        (&["s.json", "--port", "70000"], None),
        (&["s.json", "0"], None),
        (&["s.json", "--foo"], None),
        (&["s.json", "--port"], None),
        (&["s.json", "--port", "1", "--port=2"], None),
        (&["s.json", "15424", "--port", "1"], None),
        (&["s.json", "15424", "extra"], None),
        (&["s.json", "localhost"], None),
        (&["s.json", ":15424"], None),
        (&["s.json"], Some("nope")),
    ];
    for (args, env_port) in cases {
        let got = cli(args, env_port);
        ensure!(got.is_err(), "{args:?} {env_port:?} parsed as {got:?}");
    }
    ensure!(cli(&["s.json", "host:0"], None).is_err());
    ensure!(cli(&["s.json"], Some("0")).is_err());
    Ok(())
}

#[test]
fn num_is_minimal_big_endian() -> Result<()> {
    for (wire, want) in [
        ("0x00", &[][..]),
        ("0x0000", &[]),
        ("0x0001", &[1]),
        ("0x01", &[1]),
        ("0x3b9aca00", &[0x3b, 0x9a, 0xca, 0x00]),
        ("00ff", &[0xff]),
        ("", &[]),
    ] {
        let got = num(wire)?;
        ensure!(got == want, "{wire} encoded as {got:?}");
    }
    ensure!(num("zz").is_err() && num("0x1").is_err());
    Ok(())
}

#[test]
fn parse_psbt_rejects_non_psbts() -> Result<()> {
    ensure!(parse_psbt(&empty_psbt_hex()?)?.inputs.is_empty());
    ensure!(parse_psbt("zz").is_err() && parse_psbt("0xdeadbeef").is_err());
    Ok(())
}

#[test]
fn signature_count_sums_every_kind() -> Result<()> {
    use bitcoin::secp256k1::{Keypair, Message, Secp256k1, SecretKey};
    use bitcoin::taproot::{LeafVersion, TapLeafHash};
    let mut psbt = parse_psbt(&empty_psbt_hex()?)?;
    ensure!(signature_count(&psbt) == 0);

    let secp = Secp256k1::new();
    let msg = Message::from_digest([2; 32]);
    let keys = [
        SecretKey::from_slice(&[1; 32])?,
        SecretKey::from_slice(&[3; 32])?,
    ];
    let ecdsa = |sk: &SecretKey| bitcoin::ecdsa::Signature::sighash_all(secp.sign_ecdsa(&msg, sk));
    let keypair = Keypair::from_secret_key(&secp, &keys[0]);
    let schnorr = bitcoin::taproot::Signature {
        signature: secp.sign_schnorr_no_aux_rand(&msg, &keypair),
        sighash_type: bitcoin::TapSighashType::Default,
    };
    let leaf = TapLeafHash::from_script(&bitcoin::ScriptBuf::new(), LeafVersion::TapScript);

    let mut signed = bitcoin::psbt::Input::default();
    for sk in &keys {
        let pk = bitcoin::PublicKey::new(sk.public_key(&secp));
        signed.partial_sigs.insert(pk, ecdsa(sk));
    }
    signed.tap_key_sig = Some(schnorr);
    let mut script_signed = bitcoin::psbt::Input::default();
    let leaf_key = (keypair.x_only_public_key().0, leaf);
    script_signed.tap_script_sigs.insert(leaf_key, schnorr);
    psbt.inputs = vec![signed, bitcoin::psbt::Input::default(), script_signed];
    ensure!(signature_count(&psbt) == 4);
    Ok(())
}

#[test]
fn conversions_reject_malformed_values() -> Result<()> {
    ensure!(keypath(KEYPATH)?.to_vec().len() == 5);
    ensure!(keypath("m/x").is_err() && keypath("").is_err());
    ensure!(address(&"ab".repeat(19)).is_err() && address(&"ab".repeat(21)).is_err());
    ensure!(xpub(&test_xpub()?).is_ok() && xpub("xpub-nope").is_err());
    let bad_fingerprint = json!({"type": "policy", "policy": "wsh(pk(@0/**))",
        "keys": [{"root_fingerprint": "deadbeef00", "xpub": test_xpub()?}]});
    let bad_keypath = json!({"type": "policy", "policy": "wsh(pk(@0/**))",
        "keys": [{"keypath": "m/x", "xpub": test_xpub()?}]});
    for wire in [bad_fingerprint, bad_keypath] {
        ensure!(script_config(&serde_json::from_value(wire)?).is_err());
    }
    Ok(())
}

fn sink(input: &[u8], handshake: bool) -> EventSink<Vec<u8>, &[u8]> {
    EventSink {
        out: Vec::new(),
        input,
        handshake,
    }
}

#[test]
fn event_sink_writes_json_lines() -> Result<()> {
    let mut events = sink(b"", false);
    events.start_step("pairing")?;
    ensure!(events.end_step("pairing", Ok(StepResult::Empty {}))?);
    events.emit(&DriverEvent::Done { ok: true })?;
    let want = concat!(
        r#"{"event":"step-start","step":"pairing"}"#,
        "\n",
        r#"{"event":"step-end","step":"pairing","result":{}}"#,
        "\n",
        r#"{"event":"done","ok":true}"#,
        "\n",
    );
    ensure!(
        events.out == want.as_bytes(),
        "{:?}",
        String::from_utf8(events.out)
    );
    Ok(())
}

#[test]
fn handshake_reads_one_ack_per_step() -> Result<()> {
    let mut events = sink(b"ack\nack\n", true);
    events.start_step("a")?;
    ensure!(
        events.input == b"ack\n",
        "first step read more than its ack"
    );
    events.start_step("b")?;
    ensure!(
        events.start_step("c").is_err(),
        "step started after stdin closed"
    );
    let mut no_handshake = sink(b"", false);
    no_handshake.start_step("a")?;
    Ok(())
}

#[test]
fn errors_render_on_one_line() -> Result<()> {
    let device = || anyhow::Error::from(DeviceError::BitBox(BitBoxError::UserAbort));
    ensure!(format_error(&device()) == "bitbox error: aborted by the user");
    let chained = device().context("signing");
    ensure!(format_error(&chained) == "signing: bitbox error: aborted by the user");
    ensure!(format_error(&anyhow!("base").context("outer")) == "outer: base");
    let bad_keypath = format_error(&keypath("m/x").err().context("keypath accepted")?);
    ensure!(
        bad_keypath.starts_with(r#"invalid keypath "m/x": "#),
        "{bad_keypath}"
    );

    let mut events = sink(b"", false);
    ensure!(!events.abort("sign", device())?);
    let want = concat!(
        r#"{"event":"step-end","step":"sign","error":"bitbox error: aborted by the user"}"#,
        "\n",
        r#"{"event":"done","ok":false}"#,
        "\n",
    );
    ensure!(
        events.out == want.as_bytes(),
        "{:?}",
        String::from_utf8(events.out)
    );
    Ok(())
}

#[test]
fn step_names_cover_every_variant() -> Result<()> {
    let scenario: Scenario = serde_json::from_value(every_step()?)?;
    let names: Vec<&str> = scenario.steps.iter().map(step_name).collect();
    ensure!(
        names == ["addr", "legacy", "eip1559", "msg", "typed", "psbt"],
        "{names:?}"
    );
    Ok(())
}
