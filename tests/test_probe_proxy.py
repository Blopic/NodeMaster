import asyncio
import socket

import pytest

from nodemaster.probe_proxy import ProbeProxyError, open_probe_stream, open_udp_probe


@pytest.fixture(autouse=True)
def proxy_env(monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "NODEMASTER_UDP_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.42.0.10", "::1", "::ffff:127.1.2.3"])
async def test_loopback_is_direct_with_proxy_configured(monkeypatch, host):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")

    async def connect(address, port, **_):
        assert address == host and port == 8443
        return object(), object()

    monkeypatch.setattr(asyncio, "open_connection", connect)
    await open_probe_stream(host, 8443)


@pytest.mark.parametrize(
    ("target", "authority", "status"),
    [("target.example", b"target.example:8443", b"200 Connection established"),
     ("2001:db8::8", b"[2001:db8::8]:8443", b"200 Connection established"),
     ("target.example", b"target.example:8443", b"403 Forbidden")],
)
async def test_http_connect_keeps_tunnel_payload_and_closes_on_rejection(monkeypatch, target, authority, status):
    closed = asyncio.Event()
    requests = []

    async def connect_handler(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            extra = b"peer greeting" if status.startswith(b"200") else b""
            writer.write(b"HTTP/1.1 " + status + b"\r\n\r\n" + extra)
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()

    async with asyncio.timeout(2):
        async with await asyncio.start_server(connect_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setenv("HTTPS_PROXY", f"http://alice:pass@127.0.0.1:{port}")
            if status.startswith(b"200"):
                reader, writer = await open_probe_stream(target, 8443)
                try:
                    assert await reader.readexactly(13) == b"peer greeting"
                finally:
                    writer.close()
                    await writer.wait_closed()
            else:
                with pytest.raises(ProbeProxyError) as exc:
                    await open_probe_stream(target, 8443)
                assert exc.value.code == "proxy_connect_rejected"
            await closed.wait()
    assert requests[0].splitlines()[0] == b"CONNECT " + authority + b" HTTP/1.1"
    assert b"proxy-authorization: basic YWxpY2U6cGFzcw==" in requests[0].lower().replace(
        b"ywxpy2u6cgfzcw==", b"YWxpY2U6cGFzcw==")


class ProbeReceiver(asyncio.DatagramProtocol):
    def __init__(self):
        self.packets = asyncio.Queue()
        self.closed = asyncio.Event()

    def datagram_received(self, data, address):
        self.packets.put_nowait((data, address))

    def connection_lost(self, exc):
        self.closed.set()


class EchoPeer(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        self.transport.sendto(data, address)


async def test_loopback_udp_preserves_direct_datagrams(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("NODEMASTER_UDP_PROXY", "socks5://127.0.0.1:7897")
    server, _ = await asyncio.get_running_loop().create_datagram_endpoint(EchoPeer, local_addr=("127.0.0.1", 0))
    try:
        peer = server.get_extra_info("sockname")
        transport, receiver = await open_udp_probe(ProbeReceiver, peer)
        try:
            transport.sendto(b"test")
            assert await asyncio.wait_for(receiver.packets.get(), 2) == (b"test", peer)
        finally:
            transport.close()
    finally:
        server.close()


async def test_udp_refuses_direct_network_when_only_http_proxy_is_configured(monkeypatch):
    def unexpected_socket(*args, **kwargs):
        pytest.fail("Public UDP cannot bypass the configured proxy")

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", unexpected_socket)
    with pytest.raises(ProbeProxyError) as exc:
        await open_udp_probe(ProbeReceiver, ("192.0.2.123", 3478))
    assert exc.value.code == "udp_proxy_required"


@pytest.mark.parametrize("close_control", [False, True])
async def test_socks5_udp_associate_preserves_peer_and_closes_both_transports(monkeypatch, close_control):
    peer = ("192.0.2.13", 3478)
    peer_header = b"\x00\x00\x00\x01" + socket.inet_aton(peer[0]) + peer[1].to_bytes(2, "big")
    control_closed = asyncio.Event()
    stop_control = asyncio.Event()
    exchanges = []

    class SocksRelay(EchoPeer):
        def datagram_received(self, data, address):
            exchanges.append(data)
            self.transport.sendto(b"\x00\x00\x00\x01\xc0\x00\x02\x22" + data[8:], address)
            self.transport.sendto(peer_header + b"relay reply", address)

    relay, _ = await asyncio.get_running_loop().create_datagram_endpoint(SocksRelay, local_addr=("127.0.0.1", 0))
    relay_port = relay.get_extra_info("sockname")[1]

    async def socks_control(reader, writer):
        try:
            exchanges.append(await reader.readexactly(3))
            writer.write(b"\x05\x00")
            await writer.drain()
            exchanges.append(await reader.readexactly(10))
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00" + relay_port.to_bytes(2, "big"))
            await writer.drain()
            if close_control:
                await stop_control.wait()
            else:
                assert await reader.read() == b""
        finally:
            writer.close()
            await writer.wait_closed()
            control_closed.set()

    try:
        async with asyncio.timeout(3):
            async with await asyncio.start_server(socks_control, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                monkeypatch.setenv("NODEMASTER_UDP_PROXY", f"socks5://127.0.0.1:{port}")
                transport, receiver = await open_udp_probe(ProbeReceiver, peer)
                try:
                    assert transport.get_extra_info("peername") == peer
                    assert not control_closed.is_set()
                    transport.sendto(b"udp request")
                    assert await receiver.packets.get() == (b"relay reply", peer)
                    assert receiver.packets.empty()
                    if close_control:
                        stop_control.set()
                        await receiver.closed.wait()
                finally:
                    transport.close()
                await control_closed.wait()
    finally:
        relay.close()
    assert exchanges == [b"\x05\x01\x00", b"\x05\x03\x00\x01" + bytes(6), peer_header + b"udp request"]
