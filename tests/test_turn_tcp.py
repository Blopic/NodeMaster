import asyncio
import struct
from contextlib import AsyncExitStack, suppress

import pytest
from aioice import stun
from aioice.turn import make_integrity_key

from nodemaster.config import Settings
from nodemaster.nodes import parse_one


ALLOCATE = 3
REFRESH = 4
CREATE_PERMISSION = 8
CONNECT = 0xA
CONNECTION_BIND = 0xB
CONNECTION_ID = 0x002A
IDENT = 0xDEADBEEF
KEY = make_integrity_key("tester", "turn-fixture", "password")


class TurnTcpServer:
    def __init__(self, target, *, reject=None, signed=True, stale_connect=False):
        self.target = target
        self.reject = reject
        self.signed = signed
        self.requests = []
        self.client_addresses = []
        self.done = []
        self.target_reader = self.target_writer = None
        self.permitted = False
        self.connected = False
        self.bind_challenged = False
        self.stale_connect = stale_connect
        self.connect_challenged = False

    async def serve(self, reader, writer):
        done = asyncio.get_running_loop().create_future()
        self.done.append(done)
        self.client_addresses.append(writer.get_extra_info("peername"))
        try:
            while header := await reader.read(1):
                header += await reader.readexactly(19)
                method, size, cookie, ident = struct.unpack("!HHI12s", header)
                assert cookie == 0x2112A442
                body = await reader.readexactly(size)
                # aioice handles standard attributes. The extra TLV and method are inspected on the wire.
                message = stun.parse_message(struct.pack("!H", ALLOCATE) + stun.set_body_length(header, len(body) - (8 if body[-8:-4] == b"\x80\x28\x00\x04" else 0))[2:] + self._without_fingerprint(body, header))
                self.requests.append((method, ident, message.attributes))
                if "MESSAGE-INTEGRITY" in message.attributes:
                    prefix = (header + body)[: len(message._integrity_data)]
                    assert stun.message_integrity(prefix, KEY) == message.attributes["MESSAGE-INTEGRITY"]
                has_auth = "USERNAME" in message.attributes
                if method == ALLOCATE:
                    assert message.attributes["REQUESTED-TRANSPORT"] == 0x06000000
                    if not has_auth:
                        await self.respond(writer, method, ident, code=401, nonce=b"allocate")
                        continue
                    assert message.attributes["NONCE"] == b"allocate"
                    if self.reject == "allocate":
                        await self.respond(writer, method, ident, code=442, signed=True)
                        continue
                    address = writer.get_extra_info("peername")
                    await self.respond(writer, method, ident, signed=self.signed, attrs={
                        "XOR-MAPPED-ADDRESS": address, "XOR-RELAYED-ADDRESS": self.target, "LIFETIME": 60,
                    })
                elif method == CREATE_PERMISSION:
                    assert has_auth and message.attributes["XOR-PEER-ADDRESS"] == self.target
                    if self.reject == "permission":
                        await self.respond(writer, method, ident, code=403, signed=True)
                        continue
                    self.permitted = True
                    await self.respond(writer, method, ident, signed=True)
                elif method == CONNECT:
                    assert self.permitted and has_auth and message.attributes["XOR-PEER-ADDRESS"] == self.target
                    if self.stale_connect:
                        if not self.connect_challenged:
                            self.connect_challenged = True
                            await self.respond(writer, method, ident, code=438, nonce=b"connect")
                            continue
                        assert message.attributes["NONCE"] == b"connect"
                    if isinstance(self.reject, int):
                        await self.respond(writer, method, ident, code=self.reject, signed=True)
                        continue
                    if self.reject in {"connect", "peer"}:
                        await self.respond(writer, method, ident, code=501 if self.reject == "connect" else 447, signed=True)
                        continue
                    self.target_reader, self.target_writer = await asyncio.open_connection(*self.target)
                    self.connected = True
                    await self.respond(writer, method, ident, signed=True, connection_id=IDENT)
                elif method == CONNECTION_BIND:
                    assert has_auth and self.connected
                    assert self.client_addresses[0] != writer.get_extra_info("peername")
                    assert body[:8] == struct.pack("!HHI", CONNECTION_ID, 4, IDENT)
                    if not self.bind_challenged:
                        self.bind_challenged = True
                        await self.respond(writer, method, ident, code=438, nonce=b"data")
                        continue
                    assert message.attributes["NONCE"] == b"data"
                    if self.reject == "bind":
                        await self.respond(writer, method, ident, code=400, signed=True)
                        return
                    await self.respond(writer, method, ident, signed=True)
                    await self.forward_peer(reader, writer)
                    return
                elif method == REFRESH:
                    assert has_auth and message.attributes["LIFETIME"] == 0
                    await self.respond(writer, method, ident, signed=True, attrs={"LIFETIME": 0})
                    return
                else:
                    raise AssertionError(f"unexpected method 0x{method:x}")
        except Exception as error:
            done.set_exception(error)
            return
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
        done.set_result(None)

    @staticmethod
    def _without_fingerprint(body, header):
        if body[-8:-4] == b"\x80\x28\x00\x04":
            assert struct.unpack("!I", body[-4:])[0] == stun.message_fingerprint(header + body[:-8])
            return body[:-8]
        return body

    @staticmethod
    async def respond(writer, method, ident, *, code=None, nonce=None, signed=False, attrs=None, connection_id=None):
        attrs = dict(attrs or {})
        if code is not None:
            attrs["ERROR-CODE"] = (code, "Fixture response")
        if nonce is not None:
            attrs.update({"REALM": "turn-fixture", "NONCE": nonce})
        reply_class = 0x110 if code is not None else 0x100
        standard = bytes(stun.Message(stun.Method.ALLOCATE, stun.Class(reply_class), ident, attrs))
        body = standard[20:]
        if connection_id is not None:
            body += struct.pack("!HHI", CONNECTION_ID, 4, connection_id)
        prefix = struct.pack("!HHI12s", method | reply_class, len(body), 0x2112A442, ident) + body
        if signed:
            prefix += b"\x00\x08\x00\x14" + stun.message_integrity(prefix, KEY)
            prefix = stun.set_body_length(prefix, len(prefix) - 20)
        packet = stun.set_body_length(prefix, len(prefix) - 20 + 8) + b"\x80\x28\x00\x04" + struct.pack("!I", stun.message_fingerprint(prefix))
        # Fragment STUN responses to exercise framing on both streams.
        writer.write(packet[:7])
        await writer.drain()
        await asyncio.sleep(0)
        writer.write(packet[7:])
        await writer.drain()

    async def forward_peer(self, client_reader, client_writer):
        async def pipe(source, destination):
            while data := await source.read(4096):
                destination.write(data)
                await destination.drain()

        transfers = [asyncio.create_task(pipe(client_reader, self.target_writer)),
                     asyncio.create_task(pipe(self.target_reader, client_writer))]
        try:
            _, pending = await asyncio.wait(transfers, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in transfers:
                with suppress(asyncio.CancelledError, ConnectionResetError):
                    await task
        finally:
            self.target_writer.close()
            with suppress(OSError):
                await self.target_writer.wait_closed()


async def use_tcp_fixture(response, *, reject=None, signed=True, probe="http", context=None, target_ssl=None,
                          server_ssl=None, stale_connect=False):
    from nodemaster.turn_tcp import turn_tcp_sample

    requests = []

    async def peer(reader, writer):
        try:
            if probe != "tls":
                requests.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(response)
                await writer.drain()
            else:
                if target_ssl is None:
                    header = await reader.readexactly(5)
                    requests.append(header + await reader.readexactly(int.from_bytes(header[3:], 'big')))
                    writer.write(response)
                    await writer.drain()
                else:
                    await reader.read()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async with AsyncExitStack() as stack:
        target = await stack.enter_async_context(await asyncio.start_server(peer, "127.0.0.1", 0, ssl=target_ssl))
        target_address = target.sockets[0].getsockname()[:2]
        relay = TurnTcpServer(target_address, reject=reject, signed=signed, stale_connect=stale_connect)
        relay_server = await stack.enter_async_context(await asyncio.start_server(relay.serve, "127.0.0.1", 0,
                                                                                   ssl=server_ssl))
        relay_address = relay_server.sockets[0].getsockname()[:2]
        protocol = "turns" if server_ssl else "turn"
        node = parse_one(f"{protocol}://tester:password@127.0.0.1:{relay_address[1]}")
        settings = Settings(request_timeout=0.5, relay_echo_timeout=0.5).model_copy(update={
            "relay_tcp_host": "127.0.0.1", "relay_tcp_port": target_address[1],
            "relay_tcp_probe": probe, "relay_tcp_path": "/probe",
        })

        async def connect():
            return await asyncio.open_connection(*relay_address, ssl=context if server_ssl else None)

        row = {}
        try:
            passed = await turn_tcp_sample(node, settings, row, relay_address, target_address, connect, context)
        finally:
            if relay.target_writer and not relay.target_writer.is_closing():
                relay.target_writer.close()
                await relay.target_writer.wait_closed()
            await asyncio.sleep(0.05)
            for done in relay.done:
                if done.done() and not done.cancelled():
                    done.result()
        return passed, row, relay, requests


async def test_turn_tcp_authenticates_and_passes_valid_http_through_second_stream():
    passed, row, relay, requests = await use_tcp_fixture(
        b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
    )
    assert passed
    assert row["relay_ok"] and row["tcp_allocate_ok"] and row["connection_bind_ok"]
    assert row["latency_ms"] >= 0 and row["http_status"] == 204
    assert [method for method, *_ in relay.requests] == [ALLOCATE, ALLOCATE, CREATE_PERMISSION, CONNECT,
                                                          CONNECTION_BIND, CONNECTION_BIND, REFRESH]
    assert len({ident for _, ident, _ in relay.requests}) == len(relay.requests)
    assert requests[0].startswith(b"HEAD /probe HTTP/1.1\r\nHost: 127.0.0.1:")


@pytest.mark.parametrize(("rejection", "code", "reason", "data_stream_opened"), [
    ("allocate", 442, "tcp_relay_unsupported", False),
    ("permission", 403, "tcp_permission_rejected", False),
    ("connect", 501, "tcp_relay_unsupported", False),
    ("peer", 447, "tcp_peer_unreachable", False),
    ("bind", 400, "tcp_bind_rejected", True),
])
async def test_turn_tcp_reports_protocol_rejections(rejection, code, reason, data_stream_opened):
    passed, row, relay, requests = await use_tcp_fixture(b"", reject=rejection)
    assert not passed and not row.get("relay_ok")
    assert row["error"] == reason and row["turn_error"] == code
    assert len(relay.client_addresses) == (2 if data_stream_opened else 1)
    assert not requests


async def test_turn_tcp_rejects_unsigned_success_during_authenticated_exchange():
    passed, row, relay, requests = await use_tcp_fixture(b"", signed=False)
    assert not passed and not row.get("tcp_allocate_ok")
    assert row["error"] == "tcp_relay_protocol"
    assert len(relay.client_addresses) == 1
    assert not requests


async def test_turn_tcp_requires_valid_peer_response_after_bind():
    passed, row, _, requests = await use_tcp_fixture(b"NOT HTTP\r\n\r\n")
    assert not passed and row["connection_bind_ok"] and not row.get("relay_ok")
    assert row["error"] == "tcp_relay_probe_invalid"
    assert len(requests) == 1


async def test_turn_tcp_verifies_public_http_ip_echo():
    body = b'{"ip":"1.1.1.1"}'
    response = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body
    passed, row, _, requests = await use_tcp_fixture(response, probe="http_ip")
    assert passed and row["relay_exit_ip"] == "1.1.1.1"
    assert row["http_status"] == 200 and requests[0].startswith(b"GET /probe HTTP/1.1")


@pytest.mark.parametrize('code', [403, 440, 447, 508])
async def test_connect_stun_error_keeps_code_reason_and_stage(code):
    passed, row, _, _ = await use_tcp_fixture(b'', reject=code)
    assert not passed
    assert row['stage'] == 'tcp_connect_peer'
    assert row['turn_error'] == code
    assert row['turn_reason'] == 'Fixture response'
    assert not row['error'].endswith('timeout')
    step = next(step for step in row['tcp_steps'] if step['method'] == 'Connect')
    assert step['turn_error'] == code and step['status'] == 'rejected'


async def test_connect_refreshes_stale_nonce_before_binding_second_stream():
    passed, row, relay, _ = await use_tcp_fixture(
        b'HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n', stale_connect=True)
    assert passed and row['connection_bind_ok']
    assert [step['status'] for step in row['tcp_steps'] if step['method'] == 'Connect'] == ['rejected', 'passed']
    assert len([method for method, *_ in relay.requests if method == CONNECT]) == 2


async def test_tcp_reader_handles_fragmentation_coalescing_and_buffered_peer_bytes():
    from nodemaster.turn_tcp import read_response

    reader = asyncio.StreamReader()
    ident = b'expected-tid'
    earlier = bytes(stun.Message(stun.Method.BINDING, stun.Class.RESPONSE, b'previous-tid'))
    packet = bytes(stun.Message(stun.Method.ALLOCATE, stun.Class.RESPONSE, ident, {'LIFETIME': 60}))
    wire = earlier + packet + b'HTTP/1.1 204 No Content\r\n\r\n'

    async def feed():
        for start in range(0, len(wire), 3):
            reader.feed_data(wire[start:start + 3])
            await asyncio.sleep(0)
        reader.feed_eof()

    producer = asyncio.create_task(feed())
    rejected, attrs = await read_response(reader, ALLOCATE, ident, None)
    assert not rejected and attrs['LIFETIME'] == 60
    assert await reader.readexactly(4) == b'HTTP'
    await producer


async def test_tls_probe_accepts_server_hello_without_sending_plaintext_http():
    # A TLS 1.2 ServerHello is enough to establish peer reachability; no certificate is required.
    body = b'\x03\x03' + bytes(range(32)) + b'\x00\xc0\x2f\x00'
    handshake = b'\x02' + len(body).to_bytes(3, 'big') + body
    response = b'\x16\x03\x03' + len(handshake).to_bytes(2, 'big') + handshake
    passed, row, _, requests = await use_tcp_fixture(response, probe='tls')
    assert passed and row['probe'] == 'tls'
    assert requests[0][0] == 22 and requests[0][5] == 1
    assert b'HEAD ' not in requests[0]
