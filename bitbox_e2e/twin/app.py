"""The app twin: BitBoxApp's backend (servewallet) in simulator mode.

servewallet is compiled once per (app commit, bitbox02-api-go commit) into the cache, and each
run starts it in its own directory: it keeps its data in ./appfolder.dev, so runs can't see each
other's wallets, and it always listens on :8082.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import IO

from bitbox_e2e.domain import Settings
from bitbox_e2e.twin._proc import env_argv, file_lock, is_port_free, stop_process, wait_tcp
from bitbox_e2e.twin.browser import capture_url
from bitbox_e2e.twin.protocols import GatewayProxy

__all__ = [
    "API_GO_MODULE",
    "SERVEWALLET_PORT",
    "ServeWalletAppTwin",
    "ServeWalletBuildError",
    "build_servewallet",
]

SERVEWALLET_PORT = 8082
API_GO_MODULE = "github.com/BitBoxSwiss/bitbox02-api-go"


class ServeWalletBuildError(RuntimeError):
    """The backend does not compile, e.g. against another bitbox02-api-go; holds the tail of
    the compiler's output, which says more than servewallet failing to start would."""


def _replaced_modfile(app_dir: Path, api_go_dir: Path, work: Path) -> Path:
    """A copy of the app's go.mod that replaces bitbox02-api-go with `api_go_dir`, so the app
    checkout itself stays untouched (go build -modfile)."""
    modfile = work / "go.mod"
    _ = shutil.copy2(app_dir / "go.mod", modfile)
    if (app_dir / "go.sum").exists():
        _ = shutil.copy2(app_dir / "go.sum", work / "go.sum")
    replace = f"-replace={API_GO_MODULE}={api_go_dir.resolve()}"
    _ = subprocess.run(["go", "mod", "edit", replace, str(modfile)], check=True)
    return modfile


def _link_all_but(src: Path, dst: Path, keep_out: str) -> Path:
    """Fills `dst` with symlinks to every entry of `src` except `keep_out`; returns where
    `keep_out` goes inside `dst`."""
    dst.mkdir()
    for entry in src.iterdir():
        if entry.name != keep_out:
            (dst / entry.name).symlink_to(entry.resolve())
    return dst / keep_out


def _vendored_overlay(app_dir: Path, api_go_dir: Path, stage: Path) -> Path:
    """A symlink tree of `app_dir` whose vendor/ has `api_go_dir` as bitbox02-api-go. -modfile
    with -mod=mod ignores vendor/ and downloads modules, which a --network=none run cannot."""
    shutil.rmtree(stage, ignore_errors=True)
    parts = ("vendor", "github.com", "BitBoxSwiss", "bitbox02-api-go")
    src, dst = app_dir, stage
    for part in parts:
        dst = _link_all_but(src, dst, part)
        src = src / part
    dst.symlink_to(api_go_dir.resolve())
    return stage


def build_servewallet(
    app_dir: Path,
    settings: Settings,
    *,
    app_sha: str,
    api_go_sha: str | None = None,
    api_go_dir: Path | None = None,
) -> Path:
    """The servewallet binary for `app_dir` at `app_sha`, built against `api_go_dir` (at
    `api_go_sha`) when given. Concurrent callers wait on a lock and reuse the first build;
    the binary appears under its final name only once it is complete."""
    if (api_go_sha is None) != (api_go_dir is None):
        raise ValueError("api_go_sha and api_go_dir go together")
    key = app_sha + (f"-api-go-{api_go_sha}" if api_go_sha else "")
    out = settings.cache_dir / "servewallet" / key / "servewallet"
    if out.exists():
        return out
    with file_lock(out.parent / ".lock"):
        if out.exists():
            return out
        tmp = out.with_name(f".servewallet.{os.getpid()}.tmp")
        stage = out.parent / f".stage.{os.getpid()}"
        argv, cwd = ["go", "build"], app_dir
        if api_go_dir is not None and (app_dir / "vendor").is_dir():
            argv, cwd = [*argv, "-mod=vendor"], _vendored_overlay(app_dir, api_go_dir, stage)
        elif api_go_dir is not None:
            argv += ["-mod=mod", f"-modfile={_replaced_modfile(app_dir, api_go_dir, out.parent)}"]
        argv += ["-o", str(tmp), "./cmd/servewallet"]
        try:
            res = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        _ = (out.parent / "build.log").write_text(res.stdout + res.stderr)
        if res.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            tail = "\n".join((res.stdout + res.stderr).splitlines()[-60:])
            raise ServeWalletBuildError(f"servewallet does not build:\n{tail}")
        _ = tmp.replace(out)
    return out


Shooter = Callable[[str, Path], Path]


class ServeWalletAppTwin:
    """An AppTwin. With a gateway, servewallet's traffic goes through its SOCKS proxy (the app's
    proxy setting) and trusts its CA (SSL_CERT_FILE). close() is idempotent."""

    def __init__(
        self,
        servewallet: Path,
        run_dir: Path,
        *,
        sim_port: int,
        gateway: GatewayProxy | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        if not is_port_free(SERVEWALLET_PORT):
            raise RuntimeError(f"port {SERVEWALLET_PORT} is busy; is another servewallet running?")
        self.run_dir = run_dir
        self.shooter: Shooter = capture_url
        self._proc: subprocess.Popen[bytes] | None = None
        run_dir.mkdir(parents=True, exist_ok=True)
        extra: dict[str, str] = {}
        if gateway is not None:
            extra["SSL_CERT_FILE"] = str(gateway.ca_bundle)
            self._write_proxy_config(gateway.socks_port)
        argv = [str(servewallet), "-simulator", f"-simulatorPort={sim_port}"]
        self._log: IO[bytes] = (run_dir / "servewallet.log").open("wb")
        try:
            self._proc = subprocess.Popen(
                env_argv(argv, extra), cwd=run_dir, stdout=self._log, stderr=subprocess.STDOUT
            )
            wait_tcp(SERVEWALLET_PORT, self._proc, timeout_s)
        except BaseException:
            self.close()
            raise

    def _write_proxy_config(self, socks_port: int) -> None:
        config = self.run_dir / "appfolder.dev" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        proxy = {"useProxy": True, "proxyAddress": f"127.0.0.1:{socks_port}"}
        _ = config.write_text(json.dumps({"backend": {"proxy": proxy}}, indent=2))

    def __enter__(self) -> "ServeWalletAppTwin":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{SERVEWALLET_PORT}"

    def screenshot(self, path: Path, /) -> Path:
        return self.shooter(self.base_url, path)

    def close(self) -> None:
        stop_process(self._proc)
        self._proc = None
        self._log.close()
