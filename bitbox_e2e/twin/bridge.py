"""BitBoxBridge in front of a simulator: a fake one in-process, or the real binary.

Web wallets (Rabby via @bitboxswiss/bitbox-api `bitbox02ConnectBridge`) find the device with
GET /api/v1/devices and talk to it over ws://.../api/v1/socket/<path>. On the socket each message
is one U2F-WS frame: cid u32 BE, cmd u8, len u16 BE, payload, no packetisation. The simulator
speaks U2F-HID: the same header, split into 64-byte packets with seq-numbered continuation
headers. We re-frame in both directions, like the real bridge between the WS and the HID device.

Like the real bridge (usb.rs `acquire_device`), a new socket takes the device over: the previous
socket and its simulator connection are closed first. Rabby reconnects for every keyring
operation without closing the old socket.
"""

import asyncio
import contextlib
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from aiohttp import WSMsgType, web

from bitbox_e2e.twin._proc import stop_process, wait_tcp

__all__ = [
    "BRIDGE_PORT",
    "CONT_HDR",
    "DEVICE_PATH",
    "INIT_HDR",
    "PACKET",
    "FakeBridge",
    "RealBridge",
    "create_bridge_app",
    "hid_packets",
    "read_hid_message",
]

PACKET = 64
INIT_HDR = 7
CONT_HDR = 5
DEVICE_PATH = "bitbox02-simulator"
# bitbox02ConnectBridge only looks here.
BRIDGE_PORT = 8178


def hid_packets(frame: bytes) -> bytes:
    """U2F-WS frame -> U2F-HID packets (header kept, payload split, zero padded)."""
    cid, _cmd, n = struct.unpack(">IBH", frame[:INIT_HDR])
    payload = frame[INIT_HDR : INIT_HDR + n]
    if len(payload) != n:
        raise ValueError(f"ws frame says {n} payload bytes, has {len(payload)}")
    out = bytearray(frame[:INIT_HDR] + payload[: PACKET - INIT_HDR])
    out += bytes(-len(out) % PACKET)
    off, seq = PACKET - INIT_HDR, 0
    while off < n:
        chunk = payload[off : off + PACKET - CONT_HDR]
        pkt = struct.pack(">IB", cid, seq) + chunk
        out += pkt + bytes(PACKET - len(pkt))
        off, seq = off + len(chunk), seq + 1
    return bytes(out)


async def read_hid_message(reader: asyncio.StreamReader) -> bytes:
    """Reads U2F-HID packets until one message is complete; returns it as a U2F-WS frame."""
    first = await reader.readexactly(PACKET)
    cid, cmd, n = struct.unpack(">IBH", first[:INIT_HDR])
    payload = bytearray(first[INIT_HDR : INIT_HDR + min(n, PACKET - INIT_HDR)])
    while len(payload) < n:
        pkt = await reader.readexactly(PACKET)
        payload += pkt[CONT_HDR : CONT_HDR + min(n - len(payload), PACKET - CONT_HDR)]
    return struct.pack(">IBH", cid, cmd, n) + bytes(payload)


async def connect_sim(
    host: str, port: int, attempts: int = 50
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """The simulator accepts a second client and drops it right away while the previous one is
    still registered (it notices a disconnect only on its next poll), so retry until a
    connection stays open."""
    for _ in range(attempts):
        try:
            reader, writer = await asyncio.open_connection(host, port)
        except OSError:
            await asyncio.sleep(0.2)
            continue
        try:
            data = await asyncio.wait_for(reader.read(1), 0.3)
        except TimeoutError:
            return reader, writer
        writer.close()
        await writer.wait_closed()
        if data:
            raise RuntimeError("simulator sent data before any request")
        await asyncio.sleep(0.2)
    raise RuntimeError(f"simulator at {host}:{port} not accepting")


def _cors(resp: web.StreamResponse) -> web.StreamResponse:
    # The real bridge allows listed origins; anything local is fine here.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Private-Network"] = "true"
    return resp


def _binary(data: object) -> bytes | None:
    return data if isinstance(data, bytes) else None


@dataclass
class _Session:
    ws: web.WebSocketResponse
    writer: asyncio.StreamWriter
    pump: "asyncio.Task[None] | None" = None


@dataclass
class _BridgeState:
    """The socket that owns the simulator. The lock serializes takeovers, so a new socket's
    simulator connection opens only after the previous one is fully closed."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    current: _Session | None = None

    async def release(self) -> None:
        """Ends the current session (call with the lock held)."""
        session, self.current = self.current, None
        if session is None:
            return
        if session.pump is not None:
            _ = session.pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session.pump
        session.writer.close()
        with contextlib.suppress(ConnectionError):
            await session.writer.wait_closed()
        _ = await session.ws.close()


class _BridgeHandlers:
    def __init__(self, sim_host: str, sim_port: int, log_path: Path | None) -> None:
        self._sim = (sim_host, sim_port)
        self._state = _BridgeState()
        self._log_file: IO[str] | None = log_path.open("a") if log_path is not None else None

    def log(self, msg: str) -> None:
        if self._log_file is not None and not self._log_file.closed:
            _ = self._log_file.write(f"[bridge {time.strftime('%H:%M:%S')}] {msg}\n")
            self._log_file.flush()

    async def close_log(self, _app: web.Application) -> None:
        if self._log_file is not None:
            self._log_file.close()

    async def devices(self, _request: web.Request) -> web.StreamResponse:
        return _cors(web.json_response({"devices": [{"path": DEVICE_PATH, "product": "BitBox02"}]}))

    async def info(self, request: web.Request) -> web.StreamResponse:
        _check_path(request)
        return _cors(web.json_response({"version": "1.6.1-sim"}))

    async def sim_to_ws(self, ws: web.WebSocketResponse, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                await ws.send_bytes(await read_hid_message(reader))
        except (asyncio.IncompleteReadError, ConnectionError):
            self.log("simulator closed the connection")
            _ = await ws.close()

    async def ws_to_sim(self, session: _Session) -> None:
        async for msg in session.ws:
            if msg.type == WSMsgType.ERROR:
                break
            frame = _binary(msg.data) if msg.type == WSMsgType.BINARY else None  # pyright: ignore[reportAny]
            if frame is None:
                continue
            try:
                packets = hid_packets(frame)
            except (ValueError, struct.error) as e:
                self.log(f"message ignored: {e}")  # like the real bridge: drop it, keep the socket
                continue
            # A takeover may have closed our simulator connection; never write into it.
            if self._state.current is not session or session.writer.is_closing():
                break
            try:
                session.writer.write(packets)
                await session.writer.drain()
            except (ConnectionError, RuntimeError):
                break

    async def _take_over(self, ws: web.WebSocketResponse) -> _Session | None:
        """Ends the previous session, then connects this socket to the simulator."""
        async with self._state.lock:
            if self._state.current is not None:
                self.log("new socket takes over the device")
            await self._state.release()
            try:
                reader, writer = await connect_sim(*self._sim)
            except RuntimeError as e:
                self.log(f"ws open failed: {e}")
                return None
            session = self._state.current = _Session(ws, writer)
            session.pump = asyncio.create_task(self.sim_to_ws(ws, reader))
            return session

    async def socket(self, request: web.Request) -> web.StreamResponse:
        _check_path(request)
        # A short close timeout: a stale client that never answers our close frame (Rabby opens a
        # new socket without closing the old one) must not stall the takeover for aiohttp's 10 s.
        ws = web.WebSocketResponse(max_msg_size=0, timeout=1.0)
        _ = await ws.prepare(request)
        session = await self._take_over(ws)
        if session is None:
            _ = await ws.close()
            return ws
        self.log("ws open, simulator connected")
        try:
            await self.ws_to_sim(session)
        finally:
            async with self._state.lock:
                if self._state.current is session:
                    await self._state.release()
            self.log("ws closed")
        return ws


def _check_path(request: web.Request) -> None:
    if request.match_info.get("path", DEVICE_PATH) != DEVICE_PATH:
        raise web.HTTPNotFound


def create_bridge_app(
    sim_host: str, sim_port: int, *, log_path: Path | None = None
) -> web.Application:
    handlers = _BridgeHandlers(sim_host, sim_port, log_path)
    app = web.Application()
    _ = app.router.add_get("/api/v1/devices", handlers.devices)
    _ = app.router.add_get("/api/info", handlers.info)
    _ = app.router.add_get("/api/v1/devices/{path}/info", handlers.info)
    _ = app.router.add_get("/api/v1/socket/{path}", handlers.socket)
    app.on_cleanup.append(handlers.close_log)
    return app


class FakeBridge:
    """The fake bridge on a background event loop thread. A BridgeTwin."""

    def __init__(
        self, sim_port: int, *, port: int = BRIDGE_PORT, log_path: Path | None = None
    ) -> None:
        self.port = port
        self._app = create_bridge_app("127.0.0.1", sim_port, log_path=log_path)
        self._loop = asyncio.new_event_loop()
        self._runner = web.AppRunner(self._app, access_log=None)
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        _ = self._ready.wait(10)
        if self._error is not None or not self._ready.is_set():
            self.close()
            raise RuntimeError(f"fake bridge did not start on :{port}") from self._error

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._runner.setup())
            site = web.TCPSite(self._runner, "127.0.0.1", self.port)
            self._loop.run_until_complete(site.start())
        except OSError as e:
            self._error = e
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    def close(self) -> None:
        if self._loop.is_closed():
            return
        if self._thread.is_alive():
            fut = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop)
            with contextlib.suppress(TimeoutError):
                fut.result(10)
            _ = self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(10)
        self._loop.close()


class RealBridge:
    """The real BitBoxBridge binary, pointed at the simulator with --simulator. A BridgeTwin."""

    def __init__(
        self, binary: Path, sim_port: int, *, log_path: Path, timeout_s: float = 30.0
    ) -> None:
        if not binary.is_file():
            raise FileNotFoundError(f"bitbox-bridge binary not found: {binary}")
        help_text = subprocess.run(
            [str(binary), "--help"], capture_output=True, text=True, timeout=30, check=False
        )
        if "--simulator" not in help_text.stdout + help_text.stderr:
            raise RuntimeError(f"{binary} has no --simulator option; build a newer bitbox-bridge")
        self._log: IO[bytes] = log_path.open("wb")
        self._proc: subprocess.Popen[bytes] | None = None
        try:
            self._proc = subprocess.Popen(
                [str(binary), "--simulator", f"127.0.0.1:{sim_port}"],
                stdout=self._log,
                stderr=self._log,
            )
            wait_tcp(BRIDGE_PORT, self._proc, timeout_s)
        except BaseException:
            self.close()
            raise

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{BRIDGE_PORT}"

    def close(self) -> None:
        stop_process(self._proc)
        self._proc = None
        self._log.close()
