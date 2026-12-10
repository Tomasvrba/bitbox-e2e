//! Runs a scenario against a `BitBox02` simulator and prints one JSON event per line on stdout.
//!
//! Usage: bitbox-e2e-driver <scenario.json> [endpoint|port] [--port <port>]
//!
//! The simulator defaults to `BITBOX_SIM_PORT` on 127.0.0.1, then to bitbox-api's 127.0.0.1:15423.
//! With `E2E_HANDSHAKE=1` the driver waits for one stdin line after each step-start, so the harness
//! can attribute simulator output to steps without racing two pipes.

mod wire;

use std::io::{BufRead, Write};
use std::path::PathBuf;
use std::process::ExitCode;

use anyhow::{bail, ensure, Context, Result};
use bitbox_api::pb;
use bitbox_api::runtime::TokioRuntime;
use wire::{
    address, bytes, forced_config, format_error, keypath, num, parse_psbt, script_config,
    signature_count, step_name, Coin, DriverEvent, DriverStepOutcome, FormatUnit, Registration,
    Scenario, Step, StepResult,
};

type PairedBitBox = bitbox_api::PairedBitBox<TokioRuntime>;

const USAGE: &str = "usage: bitbox-e2e-driver <scenario.json> [endpoint|port] [--port <port>]";

#[derive(Debug, PartialEq)]
struct CliArgs {
    scenario_path: PathBuf,
    endpoint: Option<String>,
}

fn port(s: &str) -> Result<u16> {
    match s.parse() {
        Ok(0) | Err(_) => bail!("invalid port {s:?}, want 1-65535"),
        Ok(port) => Ok(port),
    }
}

fn local(port: u16) -> String {
    format!("127.0.0.1:{port}")
}

/// A bare port means 127.0.0.1; anything else must be `host:port`.
fn endpoint(s: &str) -> Result<String> {
    if s.bytes().all(|b| b.is_ascii_digit()) {
        return Ok(local(port(s)?));
    }
    let (host, p) = s
        .rsplit_once(':')
        .with_context(|| format!("invalid endpoint {s:?}, want host:port or port"))?;
    ensure!(!host.is_empty(), "invalid endpoint {s:?}: empty host");
    port(p)?;
    Ok(s.to_owned())
}

fn parse_args<I: IntoIterator<Item = String>>(
    args: I,
    env_sim_port: Option<&str>,
) -> Result<CliArgs> {
    let mut args = args.into_iter();
    let (mut scenario_path, mut target) = (None, None);
    while let Some(arg) = args.next() {
        let next = if arg == "--port" {
            local(port(&args.next().context("--port needs a value")?)?)
        } else if let Some(value) = arg.strip_prefix("--port=") {
            local(port(value)?)
        } else if arg.starts_with('-') {
            bail!("unknown option {arg:?}\n{USAGE}");
        } else if scenario_path.is_none() {
            scenario_path = Some(PathBuf::from(arg));
            continue;
        } else {
            ensure!(target.is_none(), "unexpected argument {arg:?}\n{USAGE}");
            endpoint(&arg)?
        };
        ensure!(
            target.replace(next).is_none(),
            "more than one simulator endpoint\n{USAGE}"
        );
    }
    let endpoint = match (target, env_sim_port) {
        (None, Some(p)) if !p.is_empty() => Some(local(port(p).context("BITBOX_SIM_PORT")?)),
        (target, _) => target,
    };
    let scenario_path = scenario_path.context(USAGE)?;
    Ok(CliArgs {
        scenario_path,
        endpoint,
    })
}

struct EventSink<W, R> {
    out: W,
    input: R,
    handshake: bool,
}

impl<W: Write, R: BufRead> EventSink<W, R> {
    fn emit(&mut self, event: &DriverEvent) -> Result<()> {
        serde_json::to_writer(&mut self.out, event)?;
        self.out.write_all(b"\n")?;
        self.out.flush().context("writing event to stdout")
    }

    fn start_step(&mut self, step: &str) -> Result<()> {
        self.emit(&DriverEvent::StepStart {
            step: step.to_owned(),
        })?;
        if self.handshake {
            let read = self.input.read_line(&mut String::new());
            ensure!(
                read? > 0,
                "stdin closed before the handshake for step {step:?}"
            );
        }
        Ok(())
    }

    /// Emits the step-end event and returns whether the step succeeded.
    fn end_step(&mut self, step: &str, result: Result<StepResult>) -> Result<bool> {
        let ok = result.is_ok();
        let outcome = match result {
            Ok(result) => DriverStepOutcome::Ok { result },
            Err(err) => DriverStepOutcome::Err {
                error: format_error(&err),
            },
        };
        let step = step.to_owned();
        self.emit(&DriverEvent::StepEnd { step, outcome })?;
        Ok(ok)
    }

    fn abort(&mut self, step: &str, err: anyhow::Error) -> Result<bool> {
        self.end_step(step, Err(err))?;
        self.emit(&DriverEvent::Done { ok: false })?;
        Ok(false)
    }
}

async fn pair<W: Write, R: BufRead>(
    endpoint: Option<&str>,
    sink: &mut EventSink<W, R>,
) -> Result<Result<PairedBitBox>> {
    let noise = Box::new(bitbox_api::NoiseConfigNoCache {});
    let bitbox = bitbox_api::BitBox::<TokioRuntime>::from_simulator(endpoint, noise)
        .await
        .context("connecting to simulator")?;
    sink.start_step("pairing")?;
    let pairing = match bitbox.unlock_and_pair().await {
        Ok(pairing) => pairing,
        Err(err) => return Ok(Err(err.into())),
    };
    sink.emit(&DriverEvent::PairingCode {
        code: pairing.get_pairing_code(),
    })?;
    Ok(pairing.wait_confirm().await.map_err(Into::into))
}

async fn btc_register(bb: &PairedBitBox, coin: Coin, registrations: &[Registration]) -> Result<()> {
    for r in registrations {
        let config = script_config(&r.script_config)?;
        let kp = r.keypath.as_deref().map(keypath).transpose()?;
        if !bb
            .btc_is_script_config_registered(coin.to_pb(), &config, kp.as_ref())
            .await?
        {
            let xpub_type = pb::btc_register_script_config_request::XPubType::AutoXpubTpub;
            bb.btc_register_script_config(
                coin.to_pb(),
                &config,
                kp.as_ref(),
                xpub_type,
                Some(&r.name),
            )
            .await?;
        }
    }
    Ok(())
}

async fn run_step(bb: &PairedBitBox, step: &Step) -> Result<StepResult> {
    let case = Some(pb::EthAddressCase::Mixed);
    let signature = match step {
        Step::EthAddress {
            chain_id,
            keypath: kp,
            display,
            ..
        } => {
            let address = bb.eth_address(*chain_id, &keypath(kp)?, *display).await?;
            return Ok(StepResult::Address { address });
        }
        Step::EthSign {
            chain_id,
            keypath: kp,
            nonce,
            gas_price,
            gas_limit,
            recipient,
            value,
            data,
            ..
        } => {
            let tx = bitbox_api::eth::Transaction {
                nonce: num(nonce)?,
                gas_price: num(gas_price)?,
                gas_limit: num(gas_limit)?,
                recipient: address(recipient)?,
                value: num(value)?,
                data: bytes(data)?,
            };
            bb.eth_sign_transaction(*chain_id, &keypath(kp)?, &tx, case)
                .await?
        }
        Step::EthSign1559 {
            chain_id,
            keypath: kp,
            nonce,
            max_priority_fee_per_gas,
            max_fee_per_gas,
            gas_limit,
            recipient,
            value,
            data,
            ..
        } => {
            let tx = bitbox_api::eth::EIP1559Transaction {
                chain_id: *chain_id,
                nonce: num(nonce)?,
                max_priority_fee_per_gas: num(max_priority_fee_per_gas)?,
                max_fee_per_gas: num(max_fee_per_gas)?,
                gas_limit: num(gas_limit)?,
                recipient: address(recipient)?,
                value: num(value)?,
                data: bytes(data)?,
            };
            bb.eth_sign_1559_transaction(&keypath(kp)?, &tx, case)
                .await?
        }
        Step::EthSignMessage {
            chain_id,
            keypath: kp,
            message,
            ..
        } => {
            bb.eth_sign_message(*chain_id, &keypath(kp)?, message.as_bytes())
                .await?
        }
        Step::EthSignTypedData {
            chain_id,
            keypath: kp,
            typed_data,
            ..
        } => {
            let json = typed_data.to_string();
            bb.eth_sign_typed_message(*chain_id, &keypath(kp)?, &json, true)
                .await?
        }
        Step::BtcSignPsbt {
            coin,
            psbt,
            force_script_config,
            format_unit,
            ..
        } => {
            let force = force_script_config
                .as_ref()
                .map(forced_config)
                .transpose()?;
            return btc_sign(bb, *coin, psbt, force, *format_unit).await;
        }
    };
    Ok(StepResult::Signature {
        signature: hex::encode(signature),
    })
}

async fn btc_sign(
    bb: &PairedBitBox,
    coin: Coin,
    psbt: &str,
    force: Option<pb::BtcScriptConfigWithKeypath>,
    unit: FormatUnit,
) -> Result<StepResult> {
    let mut psbt = parse_psbt(psbt)?;
    let before = signature_count(&psbt);
    bb.btc_sign_psbt(coin.to_pb(), &mut psbt, force, unit.to_pb())
        .await?;
    let added = signature_count(&psbt).saturating_sub(before);
    Ok(StepResult::BtcSignatures {
        signatures_added: u64::try_from(added)?,
    })
}

async fn drive<W: Write, R: BufRead>(
    endpoint: Option<&str>,
    scenario: &Scenario,
    sink: &mut EventSink<W, R>,
) -> Result<bool> {
    let bb = match pair(endpoint, sink).await? {
        Ok(bb) => bb,
        Err(err) => return sink.abort("pairing", err),
    };
    let version = bb.version().to_string();
    sink.end_step("pairing", Ok(StepResult::Pairing { version }))?;

    // The headless simulator boots unseeded; the graphical one is started with --preseed.
    if !bb
        .device_info()
        .await
        .context("reading device info")?
        .initialized
    {
        sink.start_step("seed")?;
        if let Err(err) = bb.restore_from_mnemonic().await {
            return sink.abort("seed", err.into());
        }
        sink.end_step("seed", Ok(StepResult::Empty {}))?;
    }

    let mut ok = true;
    for step in &scenario.steps {
        if let Step::BtcSignPsbt {
            name,
            coin,
            registrations,
            ..
        } = step
        {
            if !registrations.is_empty() {
                let reg_step = format!("{name}-register");
                sink.start_step(&reg_step)?;
                let registered = btc_register(&bb, *coin, registrations).await;
                if !sink.end_step(&reg_step, registered.map(|()| StepResult::Empty {}))? {
                    ok = false;
                    continue;
                }
            }
        }
        sink.start_step(step_name(step))?;
        ok &= sink.end_step(step_name(step), run_step(&bb, step).await)?;
    }
    sink.emit(&DriverEvent::Done { ok })?;
    Ok(ok)
}

fn run() -> Result<bool> {
    let args = std::env::args_os().skip(1).map(|a| {
        a.into_string()
            .map_err(|a| anyhow::anyhow!("argument {} is not UTF-8", a.display()))
    });
    let args = args.collect::<Result<Vec<_>>>()?;
    let env_port = match std::env::var("BITBOX_SIM_PORT") {
        Ok(port) => Some(port),
        Err(std::env::VarError::NotPresent) => None,
        Err(err) => return Err(err).context("BITBOX_SIM_PORT"),
    };
    let cli = parse_args(args, env_port.as_deref())?;
    let path = cli.scenario_path.display();
    let text =
        std::fs::read_to_string(&cli.scenario_path).with_context(|| format!("reading {path}"))?;
    let scenario: Scenario =
        serde_json::from_str(&text).with_context(|| format!("parsing {path}"))?;

    let handshake = std::env::var_os("E2E_HANDSHAKE").is_some_and(|v| !v.is_empty() && v != "0");
    let mut sink = EventSink {
        out: std::io::stdout().lock(),
        input: std::io::stdin().lock(),
        handshake,
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .build()
        .context("building tokio runtime")?;
    runtime.block_on(drive(cli.endpoint.as_deref(), &scenario, &mut sink))
}

fn main() -> ExitCode {
    match run() {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::FAILURE,
        Err(err) => {
            // Nothing is left to report a failed stderr write to.
            let _ = writeln!(std::io::stderr(), "{}", format_error(&err));
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests;
