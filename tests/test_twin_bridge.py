"""Bridge twin: U2F-WS <-> U2F-HID framing, the fake bridge over HTTP/WS, the real bridge."""

import asyncio
import contextlib
import socket
import stat
import struct
import sys
import textwrap
import threading
from pathlib import Path

import aiohttp
import pytest

from bitbox_e2e.twin import bridge
from bitbox_e2e.twin._proc import free_port, is_port_free
from bitbox_e2e.twin.bridge import FakeBridge, RealBridge


def _make_frame(cid: int, cmd: int, payload: bytes) -> bytes:
    return struct.pack(">IBH", cid, cmd, len(payload)) + payload


def _roundtrip(frame: bytes) -> tuple[bytes, bytes]:
    packets = bridge.hid_packets(frame)

    async def read() -> bytes:
        reader = asyncio.StreamReader()
        reader.feed_data(packets)
        reader.feed_eof()
        return await bridge.read_hid_message(reader)

    return packets, asyncio.run(read())


def test_single_packet_payload_round_trips_with_zero_padding():
    frame = _make_frame(0x11223344, 0x83, b"hello bitbox")
    packets, rebuilt = _roundtrip(frame)
    assert len(packets) == bridge.PACKET
    assert packets[: len(frame)] == frame
    assert packets[len(frame) :] == b"\x00" * (bridge.PACKET - len(frame))
    assert rebuilt == frame


def test_exact_57_byte_payload_fits_in_one_packet_without_continuation():
    frame = _make_frame(0xCAFEBABE, 0x81, bytes(range(57)))
    packets, rebuilt = _roundtrip(frame)
    assert packets == frame
    assert rebuilt == frame


def test_multi_packet_payload_continuation_sequence_numbers_and_padding():
    cid, cmd = 0x01020304, 0xBF
    # 57 bytes in the init packet + 59 + 59 + 35 across 3 continuation packets = 210 bytes.
    payload = bytes(i % 251 for i in range(210))
    frame = _make_frame(cid, cmd, payload)
    packets, rebuilt = _roundtrip(frame)
    assert len(packets) == 4 * bridge.PACKET
    for seq in range(3):
        pkt = packets[(seq + 1) * bridge.PACKET : (seq + 2) * bridge.PACKET]
        assert struct.unpack(">IB", pkt[: bridge.CONT_HDR]) == (cid, seq)
    last = packets[3 * bridge.PACKET :]
    assert last[bridge.CONT_HDR : bridge.CONT_HDR + 35] == payload[175:210]
    assert last[bridge.CONT_HDR + 35 :] == b"\x00" * (bridge.PACKET - bridge.CONT_HDR - 35)
    assert rebuilt == frame


def test_header_length_exceeding_payload_raises_value_error():
    truncated = struct.pack(">IBH", 0x12345678, 0x83, 20) + b"x" * 10
    with pytest.raises(ValueError, match="20"):
        bridge.hid_packets(truncated)


class FakeSimulator:
    """A TCP server speaking U2F-HID that answers each message with its payload reversed.
    Records, at every accept, whether an earlier connection was still open."""

    # A closed peer's FIN ends its handler in well under a millisecond; one left open stays
    # blocked in recv() however long we wait.
    DRAIN_S = 0.25

    def __init__(self) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.cond = threading.Condition()
        self.open: set[socket.socket] = set()
        self.accepted = 0
        self.overlaps = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self._register(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _register(self, conn: socket.socket) -> None:
        with self.cond:
            # Peeking for EOF at accept time gave false positives: the old connection's FIN
            # can still be in flight, or sit behind unread bytes. Let it drain first.
            prev = set(self.open)
            _ = self.cond.wait_for(lambda: not prev & self.open, self.DRAIN_S)
            self.overlaps += len(prev & self.open)
            self.open.add(conn)
            self.accepted += 1
            self.cond.notify_all()

    def wait_accepted(self, n: int, timeout: float) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: self.accepted >= n, timeout)

    def _handle(self, conn: socket.socket) -> None:
        try:
            with conn:
                while (first := self._read(conn)) is not None:
                    cid, cmd, n = struct.unpack(">IBH", first[:7])
                    payload = first[7 : 7 + min(n, 57)]
                    while len(payload) < n:
                        if (pkt := self._read(conn)) is None:
                            return
                        payload += pkt[5 : 5 + min(n - len(payload), 59)]
                    conn.sendall(bridge.hid_packets(_make_frame(cid, cmd, payload[::-1])))
        except OSError:  # the bridge reset it on takeover
            pass
        finally:
            with self.cond:
                self.open.discard(conn)
                self.cond.notify_all()

    def _read(self, conn: socket.socket) -> bytes | None:
        buf = b""
        while len(buf) < 64:
            if not (chunk := conn.recv(64 - len(buf))):
                return None
            buf += chunk
        return buf

    def close(self) -> None:
        self.sock.close()


def test_fake_simulator_detects_a_connection_left_open():
    sim = FakeSimulator()
    try:
        with socket.create_connection(("127.0.0.1", sim.port)):
            assert sim.wait_accepted(1, 5)
            with socket.create_connection(("127.0.0.1", sim.port)):
                assert sim.wait_accepted(2, 5)
        assert sim.overlaps == 1
        with socket.create_connection(("127.0.0.1", sim.port)):
            assert sim.wait_accepted(3, 5)
        assert sim.overlaps == 1  # both earlier connections were closed first
    finally:
        sim.close()


@pytest.fixture
def sim_and_bridge(tmp_path):
    sim = FakeSimulator()
    fake = FakeBridge(sim.port, port=free_port(), log_path=tmp_path / "bridge.log")
    yield sim, fake
    fake.close()
    sim.close()


def test_http_endpoints(sim_and_bridge):
    _, fake = sim_and_bridge

    async def run() -> None:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{fake.url}/api/v1/devices") as r:
                assert await r.json() == {
                    "devices": [{"path": "bitbox02-simulator", "product": "BitBox02"}]
                }
                assert r.headers["Access-Control-Allow-Origin"] == "*"
            for path in ("/api/info", "/api/v1/devices/bitbox02-simulator/info"):
                async with s.get(fake.url + path) as r:
                    assert r.status == 200
                    assert (await r.json())["version"] == "1.6.1-sim"
            async with s.get(f"{fake.url}/api/v1/devices/other/info") as r:
                assert r.status == 404
            async with s.get(f"{fake.url}/api/v1/socket/other") as r:
                assert r.status == 404

    asyncio.run(run())


async def _echo(ws: aiohttp.ClientWebSocketResponse, payload: bytes) -> bytes:
    await ws.send_bytes(_make_frame(7, 0x83, payload))
    return await asyncio.wait_for(ws.receive_bytes(), 5)


def test_ws_roundtrip_reframes_multi_packet_messages(sim_and_bridge):
    _, fake = sim_and_bridge
    payload = bytes(range(200))

    async def run() -> None:
        url = f"{fake.url}/api/v1/socket/bitbox02-simulator"
        async with aiohttp.ClientSession() as s, s.ws_connect(url) as ws:
            assert await _echo(ws, payload) == _make_frame(7, 0x83, payload[::-1])
            await ws.send_bytes(b"\x00\x00\x00\x07\x83\x00\x30short")  # bad length: dropped
            assert await _echo(ws, b"still open") == _make_frame(7, 0x83, b"nepo llits")

    asyncio.run(run())


def test_new_socket_takes_over_after_the_old_connection_closed(sim_and_bridge, tmp_path):
    sim, fake = sim_and_bridge
    url = f"{fake.url}/api/v1/socket/bitbox02-simulator"

    async def run() -> None:
        async with aiohttp.ClientSession() as s:
            ws1 = await s.ws_connect(url)
            assert await _echo(ws1, b"one") == _make_frame(7, 0x83, b"eno")
            ws2 = await s.ws_connect(url)
            msg = await asyncio.wait_for(ws1.receive(), 5)
            assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
            assert await _echo(ws2, b"two") == _make_frame(7, 0x83, b"owt")
            await ws2.close()

    asyncio.run(run())
    assert sim.accepted == 2
    assert sim.overlaps == 0
    assert "new socket takes over the device" in (tmp_path / "bridge.log").read_text()


def test_concurrent_sockets_never_share_the_simulator(sim_and_bridge):
    sim, fake = sim_and_bridge
    url = f"{fake.url}/api/v1/socket/bitbox02-simulator"

    async def run() -> None:
        async with aiohttp.ClientSession() as s:
            sockets = await asyncio.gather(*(s.ws_connect(url) for _ in range(4)))
            # The handshake completes before the takeover queues on the bridge lock, so wait
            # until every takeover ran; otherwise an early socket may still answer.
            assert await asyncio.to_thread(sim.wait_accepted, 4, 10.0)
            alive = []
            for ws in sockets:
                with contextlib.suppress(TimeoutError, TypeError, aiohttp.ClientError):
                    if await _echo(ws, b"ping") == _make_frame(7, 0x83, b"gnip"):
                        alive.append(ws)
            assert len(alive) == 1
            for ws in sockets:
                if ws not in alive:
                    msg = await asyncio.wait_for(ws.receive(), 5)
                    assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                await ws.close()

    asyncio.run(run())
    assert sim.accepted == 4
    assert sim.overlaps == 0


def _fake_bridge_binary(path: Path, help_text: str) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(f"""
            import socket, sys, time
            from pathlib import Path
            if "--help" in sys.argv:
                print({help_text!r})
                sys.exit(0)
            Path(sys.argv[0] + ".args").write_text(" ".join(sys.argv[1:]))
            s = socket.create_server(("127.0.0.1", {bridge.BRIDGE_PORT}))
            time.sleep(60)
        """)
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_real_bridge_checks_the_binary(tmp_path):
    with pytest.raises(FileNotFoundError):
        RealBridge(tmp_path / "missing", 15423, log_path=tmp_path / "log")
    old = _fake_bridge_binary(tmp_path / "bitbox-bridge", "Usage: bitbox-bridge [--port]")
    with pytest.raises(RuntimeError, match="--simulator"):
        RealBridge(old, 15423, log_path=tmp_path / "log")


@pytest.mark.skipif(not is_port_free(bridge.BRIDGE_PORT), reason="port 8178 busy")
def test_real_bridge_launches_against_the_simulator(tmp_path):
    binary = _fake_bridge_binary(tmp_path / "bitbox-bridge", "--simulator <ADDR>")
    real = RealBridge(binary, 4321, log_path=tmp_path / "log", timeout_s=10)
    try:
        assert real.url == "http://127.0.0.1:8178"
        assert Path(f"{binary}.args").read_text() == "--simulator 127.0.0.1:4321"
    finally:
        real.close()
    assert is_port_free(bridge.BRIDGE_PORT)
