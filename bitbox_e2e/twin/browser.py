"""The browser twin: Chromium via Playwright, with a wallet extension (Rabby) or a dapp page.

Flows drive it over CDP (`cdp_url`), so their own Playwright scripts (Node or Python) attach to
the same browser. Traffic goes through the gateway's SOCKS proxy when there is one.
"""

import contextlib
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import playwright
from playwright.sync_api import BrowserContext, Page, ProxySettings, sync_playwright
from pydantic import BaseModel

from bitbox_e2e.domain import Settings, StrictModel
from bitbox_e2e.twin._proc import free_port
from bitbox_e2e.twin.protocols import GatewayProxy
from bitbox_e2e.twin.x11 import XvfbDisplay

__all__ = [
    "BrowserOptions",
    "LaunchOptions",
    "PlaywrightBrowserTwin",
    "build_launch_options",
    "capture_url",
    "resolve_chromium",
]


class _BrowserEntry(BaseModel):
    name: str
    revision: str


class _BrowsersJson(BaseModel):
    browsers: list[_BrowserEntry]


def resolve_chromium(browsers_path: Path | None) -> Path | None:
    """The Chromium this Playwright version drives, under `browsers_path` (a shared
    PLAYWRIGHT_BROWSERS_PATH); None to let Playwright find it the usual way."""
    if browsers_path is None:
        return None
    manifest = Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
    entries = _BrowsersJson.model_validate_json(manifest.read_bytes()).browsers
    revision = next(b.revision for b in entries if b.name == "chromium")
    for sub in ("chrome-linux64", "chrome-linux"):
        candidate = browsers_path / f"chromium-{revision}" / sub / "chrome"
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"no chromium-{revision} under {browsers_path}; run playwright install")


class LaunchOptions(StrictModel):
    args: tuple[str, ...]
    headless: bool
    proxy_server: str | None = None
    executable_path: Path | None = None
    # New headless Chromium; the headless shell can't load extensions.
    channel: str | None = None


def build_launch_options(
    *,
    cdp_port: int,
    extension_dir: Path | None = None,
    socks_port: int | None = None,
    display: str | None = None,
    executable: Path | None = None,
) -> LaunchOptions:
    """Chromium's launch options. Headed when `display` (an Xvfb) is given."""
    args = [f"--remote-debugging-port={cdp_port}"]
    if extension_dir is not None:
        ext = str(extension_dir.resolve())
        args += [f"--disable-extensions-except={ext}", f"--load-extension={ext}"]
    if display is not None:
        args.append(f"--display={display}")
    return LaunchOptions(
        args=tuple(args),
        headless=display is None,
        proxy_server=f"socks5://127.0.0.1:{socks_port}" if socks_port is not None else None,
        executable_path=executable,
        channel="chromium" if executable is None and display is None else None,
    )


class BrowserOptions(StrictModel):
    extension_dir: Path | None = None
    headless: bool = True
    cdp_port: int | None = None
    start_url: str | None = None


class PlaywrightBrowserTwin:
    """A BrowserTwin: one persistent Chromium context. close() tears down in reverse."""

    def __init__(
        self,
        out_dir: Path,
        settings: Settings,
        *,
        options: BrowserOptions | None = None,
        gateway: GatewayProxy | None = None,
    ) -> None:
        opts = options or BrowserOptions()
        self._cdp_port = opts.cdp_port or free_port()
        self._stack = contextlib.ExitStack()
        try:
            display = None
            if not opts.headless:
                xvfb = XvfbDisplay(out_dir / "xvfb-browser.log")
                _ = self._stack.callback(xvfb.close)
                display = xvfb.disp
            self.launch = build_launch_options(
                cdp_port=self._cdp_port,
                extension_dir=opts.extension_dir,
                socks_port=gateway.socks_port if gateway is not None else None,
                display=display,
                executable=resolve_chromium(settings.playwright_browsers_path),
            )
            self._context = self._start(out_dir / "profile")
            self.page: Page = (
                self._context.pages[0] if self._context.pages else self._context.new_page()
            )
            if opts.start_url is not None:
                _ = self.page.goto(opts.start_url)
        except BaseException:
            self.close()
            raise

    def _start(self, profile: Path) -> BrowserContext:
        pw = sync_playwright().start()
        _ = self._stack.callback(pw.stop)
        launch = self.launch
        context = pw.chromium.launch_persistent_context(
            str(profile),
            headless=launch.headless,
            args=list(launch.args),
            proxy=ProxySettings(server=launch.proxy_server) if launch.proxy_server else None,
            # The gateway answers TLS with its own CA, which Chromium does not know.
            ignore_https_errors=launch.proxy_server is not None,
            executable_path=launch.executable_path,
            channel=launch.channel,
        )
        _ = self._stack.callback(context.close)
        return context

    def __enter__(self) -> "PlaywrightBrowserTwin":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self._cdp_port}"

    @property
    def context(self) -> BrowserContext:
        return self._context

    def extension_id(self, timeout_s: float = 10.0) -> str:
        """The loaded MV3 extension's id, from its service worker's URL."""
        deadline = time.monotonic() + timeout_s
        while not self._context.service_workers:
            if time.monotonic() > deadline:
                raise TimeoutError("no extension service worker started")
            self.page.wait_for_timeout(100)
        return urlsplit(self._context.service_workers[0].url).netloc

    def screenshot(self, path: Path, /) -> Path:
        _ = self.page.screenshot(path=path)
        return path

    def close(self) -> None:
        self._stack.close()


def capture_url(url: str, path: Path, *, browsers_path: Path | None = None) -> Path:
    """A screenshot of `url` from a short-lived headless Chromium. Runs on its own thread, so it
    works next to a Playwright session already open on this one."""
    errors: list[BaseException] = []

    def shoot() -> None:
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=resolve_chromium(browsers_path))
                try:
                    page = browser.new_page()
                    _ = page.goto(url)
                    _ = page.screenshot(path=path)
                finally:
                    browser.close()
        except Exception as e:  # noqa: BLE001 - re-raised on the caller's thread below
            errors.append(e)

    thread = threading.Thread(target=shoot)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return path
