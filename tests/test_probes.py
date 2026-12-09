import asyncio
import ssl
import struct
from datetime import UTC, datetime, timedelta

from aioice import stun
from aioice.turn import make_integrity_key
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.probes import check_udp_echo, detect
from nodemaster.store import Store


async def close_stream(writer):
    writer.close()
    await writer.wait_closed()


async def test_cdn_uses_candidate_tls_sni_host_and_path(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "speed.cloudflare.com")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(datetime.now(UTC) - timedelta(hours=1))
            .not_valid_after(datetime.now(UTC) + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("speed.cloudflare.com")]), critical=False)
            .sign(key, hashes.SHA256()))
    crt, pem = tmp_path / "server.crt", tmp_path / "server.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(crt, pem)
    client_ssl = ssl.create_default_context(cafile=str(crt))
    names, requests = [], []
    server_ssl.sni_callback = lambda _socket, sni, _context: names.append(sni)

    async def http(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nCF-Ray: a5f604464f30f9ad-HKG\r\nContent-Length: 8\r\nConnection: close\r\n\r\ncontents")
            await writer.drain()
        finally:
            await close_stream(writer)

    async with await asyncio.start_server(http, "127.0.0.1", 0, ssl=server_ssl) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        settings = Settings(attempts=2, retries=0, cdn_domain="target.example.test", cdn_sni="speed.cloudflare.com",
                            cdn_host="app.example.test", cdn_path="/payload?q=1")
        unrelated = await detect(node, settings.model_copy(update={"attempts": 1}), ssl_context=client_ssl)
        result = await detect(node, settings.model_copy(update={"cdn_host": "speed.cloudflare.com"}), ssl_context=client_ssl)
    assert names == ["speed.cloudflare.com"] * 3
    assert b"Host: app.example.test" in requests[0]
    assert all(b"GET /payload?q=1 HTTP/1.1" in r and b"Host: speed.cloudflare.com" in r for r in requests[1:])
    assert "cdn_colo" not in unrelated["data"]["samples"][0]
    assert result["data"]["samples"][0]["cdn_colo"] == "HKG"
    assert result["status"] == "passed" and result["success_rate"] == 100
    sample = result["data"]["samples"][0]
    assert sample["tcp_ms"] >= 0 and sample["tls_ms"] >= 0 and sample["ttfb_ms"] >= 0
    assert sample["latency_ms"] == sample["ttfb_ms"]
    assert sample["download_bytes"] == 8


async def test_cdn_latency_metric_selects_tcp_or_ttfb_while_preserving_all_stage_timings():
    async def http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.sleep(0.04)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\ndata")
            await writer.drain()
        finally:
            await close_stream(writer)

    async with await asyncio.start_server(http, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        base = Settings(cdn_scheme="http", attempts=1, retries=0, cdn_domain="speed.cloudflare.com")
        tcp = await detect(node, base.model_copy(update={"latency_metric": "tcp"}))
        ttfb = await detect(node, base.model_copy(update={"latency_metric": "ttfb"}))

    tcp_sample, ttfb_sample = tcp["data"]["samples"][0], ttfb["data"]["samples"][0]
    assert tcp_sample["tcp_ms"] >= 0 and tcp_sample["ttfb_ms"] >= 30
    assert tcp_sample["latency_ms"] == tcp_sample["tcp_ms"]
    assert ttfb_sample["latency_ms"] == ttfb_sample["ttfb_ms"]
    assert "tls_ms" not in tcp_sample


async def test_cdn_download_stops_at_duration_and_records_partial_transfer():
    async def http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10000000\r\nConnection: close\r\n\r\n")
            await writer.drain()
            try:
                while True:
                    writer.write(b"x" * 4096)
                    await writer.drain()
                    await asyncio.sleep(0.02)
            except (ConnectionError, asyncio.CancelledError):
                pass
        finally:
            await close_stream(writer)

    async with await asyncio.start_server(http, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        result = await detect(node, Settings(cdn_scheme="http", cdn_domain="speed.cloudflare.com",
            attempts=1, retries=0, request_timeout=1, download_duration=0.5, download_bytes=10_485_760))

    sample = result["data"]["samples"][0]
    assert result["status"] == "passed"
    assert 0 < sample["download_bytes"] < 10_485_760
    assert 400 <= sample["download_ms"] <= 900
    assert sample["speed_mbps"] > 0


async def test_cdn_download_stops_at_byte_cap_without_waiting_for_end_of_message():
    async def http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10000000\r\nConnection: close\r\n\r\n" + b"x" * 4096)
            await writer.drain()
            await asyncio.sleep(1)
        finally:
            await close_stream(writer)

    async with await asyncio.start_server(http, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        result = await detect(node, Settings(cdn_scheme="http", cdn_domain="speed.cloudflare.com",
            attempts=1, retries=0, request_timeout=0.4, download_duration=1, download_bytes=128))

    sample = result["data"]["samples"][0]
    assert result["status"] == "passed"
    assert sample["download_bytes"] == 128
    assert sample["download_ms"] < 300


async def test_two_successful_samples_keep_jitter_but_do_not_score_it():
    delays = iter((0.005, 0.08))

    async def http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.sleep(next(delays))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nConnection: close\r\n\r\nx")
            await writer.drain()
        finally:
            await close_stream(writer)

    async with await asyncio.start_server(http, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        result = await detect(node, Settings(cdn_scheme="http", cdn_domain="speed.cloudflare.com",
                                            attempts=2, retries=0, latency_metric="ttfb"))

    assert result["jitter"] is not None and result["jitter"] > 10
    assert "jitter" not in result["data"]["score_parts"]


async def test_open_tcp_is_not_turn_pass():
    async def empty(reader, writer):
        await close_stream(writer)

    async with await asyncio.start_server(empty, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"turn://127.0.0.1:{port}?transport=tcp")
        result = await detect(node, Settings(attempts=1, retries=0, request_timeout=0.15), "standard")
    assert result["status"] == "partial"
    assert result["data"]["samples"][0]["endpoint_reachable"]
    assert not result["data"]["samples"][0].get("allocate_ok")


class Echo(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        self.transport.sendto(data, address)


class StunPeer(Echo):
    def datagram_received(self, data, address):
        try:
            msg = stun.parse_message(data)
        except ValueError:
            return
        if msg.message_method != stun.Method.BINDING or msg.message_class != stun.Class.REQUEST:
            return
        response = stun.Message(stun.Method.BINDING, stun.Class.RESPONSE, msg.transaction_id)
        response.attributes["XOR-MAPPED-ADDRESS"] = address
        self.transport.sendto(bytes(response), address)


async def test_turn_can_verify_relay_with_stun_instead_of_raw_echo():
    loop = asyncio.get_running_loop()
    peer_transport, _ = await loop.create_datagram_endpoint(StunPeer, local_addr=("127.0.0.1", 0))
    peer = peer_transport.get_extra_info("sockname")
    transport, fixture = await loop.create_datagram_endpoint(lambda: TurnFixture(peer), local_addr=("127.0.0.1", 0))
    relay_address = transport.get_extra_info("sockname")
    node = parse_one(f"turn://tester:fixture-password@127.0.0.1:{relay_address[1]}")
    try:
        settings = Settings(attempts=1, retries=0, relay_mode="stun", relay_host=peer[0], relay_port=peer[1])
        direct = await check_udp_echo(*peer, 0.5, "stun")
        assert direct["status"] == "passed" and direct["mapped_address"][0] == peer[0]
        result = await detect(node, settings, "full")
        assert result["status"] == "passed"
        assert result["data"]["target"]["relay_mode"] == "stun"
        sample = result["data"]["samples"][0]
        assert sample["relay_ok"] and sample["relay_mapped_address"] == list(relay_address)
        assert "CHANNEL_BIND" in fixture.operations
        raw_echo = settings.model_copy(update={"relay_mode": "echo", "relay_echo_timeout": 0.1})
        rejected = await detect(node, raw_echo, "full")
        assert rejected["scope"] != result["scope"]
        assert rejected["status"] == "partial" and rejected["data"]["samples"][0]["error"] == "echo_timeout"
    finally:
        transport.close()
        peer_transport.close()


class TurnFixture(asyncio.DatagramProtocol):
    def __init__(self, peer, delivery="channel"):
        self.peer = peer
        self.delivery = delivery
        self.channel = None
        self.client = None
        self.allocated = False
        self.permission = False
        self.channel_packets = 0
        self.operations = []
        self.key = make_integrity_key("tester", "local-test", "fixture-password")

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, address):
        if address == self.peer and self.permission and self.client:
            self.operations.append("echo")
            if self.delivery in {"send_only", "permission_only", "wrong_peer"}:
                msg = stun.Message(stun.Method.DATA, stun.Class.INDICATION)
                msg.attributes["XOR-PEER-ADDRESS"] = ((address[0], address[1] % 65535 + 1)
                                                      if self.delivery == "wrong_peer" else address)
                msg.attributes["DATA"] = data
                self.transport.sendto(bytes(msg), self.client)
            else:
                if self.delivery == "wrong_payload":
                    data = bytes([data[0] ^ 1]) + data[1:]
                self.transport.sendto(struct.pack("!HH", self.channel, len(data)) + data, self.client)
            return
        if data[0] & 0xC0 == 0x40 and self.channel and self.client == address:
            channel, size = struct.unpack("!HH", data[:4])
            self.channel_packets += 1
            if (channel == self.channel and self.delivery != "send_only"
                    and (self.delivery != "first_packet_lost" or self.channel_packets > 1)):
                self.transport.sendto(data[4:4 + size], self.peer)
            return
        msg = stun.parse_message(data)
        method = msg.message_method
        self.operations.append(method.name)
        if method == stun.Method.SEND and msg.message_class == stun.Class.INDICATION:
            if (self.permission and self.client == address and msg.attributes.get("XOR-PEER-ADDRESS") == self.peer
                    and self.delivery != "first_packet_lost"):
                self.transport.sendto(msg.attributes["DATA"], self.peer)
            return
        response = stun.Message(method, stun.Class.RESPONSE, msg.transaction_id)
        if method == stun.Method.BINDING:
            response.attributes["XOR-MAPPED-ADDRESS"] = address
        elif not msg.check_message_integrity(self.key):
            response.message_class = stun.Class.ERROR
            response.attributes.update({"ERROR-CODE": (401, "Unauthorized"), "NONCE": b"fixture", "REALM": "local-test"})
        elif method == stun.Method.ALLOCATE:
            self.allocated = True
            self.client = address
            response.attributes.update({"LIFETIME": 60, "XOR-MAPPED-ADDRESS": address,
                                        "XOR-RELAYED-ADDRESS": self.transport.get_extra_info("sockname")})
        elif (method == stun.Method.CHANNEL_BIND and self.delivery != "permission_only" and self.allocated
              and msg.attributes.get("XOR-PEER-ADDRESS") == self.peer):
            self.channel = msg.attributes["CHANNEL-NUMBER"]
            self.permission = True
        elif method == stun.Method.CREATE_PERMISSION and self.allocated and msg.attributes.get("XOR-PEER-ADDRESS") == self.peer:
            self.permission = True
        elif method == stun.Method.REFRESH:
            response.attributes["LIFETIME"] = 0
        else:
            response.message_class = stun.Class.ERROR
            response.attributes["ERROR-CODE"] = (400, "Bad request")
        if method != stun.Method.BINDING and response.error_code != 401:
            response.add_message_integrity(self.key)
        self.transport.sendto(bytes(response), address)


async def test_turn_bind_allocate_full_and_missing_echo():
    loop = asyncio.get_running_loop()
    echo, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", 0))
    peer = echo.get_extra_info("sockname")
    transport, fixture = await loop.create_datagram_endpoint(lambda: TurnFixture(peer), local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    node = parse_one(f"turn://tester:fixture-password@127.0.0.1:{port}")
    settings = Settings(attempts=1, retries=0, relay_mode="echo", relay_host=peer[0], relay_port=peer[1])
    try:
        quick = await detect(node, settings, "quick")
        assert quick["status"] == "passed" and "ALLOCATE" not in fixture.operations
        assert (await check_udp_echo(*peer, 0.5))["status"] == "passed"
        full = await detect(node, settings, "full")
        row = full["data"]["samples"][0]
        assert full["status"] == "passed" and row["allocate_ok"] and row["relay_ok"]
        assert row["auth"] == "verified"
        assert {"ALLOCATE", "CHANNEL_BIND", "echo", "REFRESH"} <= set(fixture.operations)
        partial = await detect(node, settings.model_copy(update={"relay_host": ""}), "full")
        assert partial["status"] == "partial" and partial["data"]["samples"][0]["allocate_ok"]
        wrong = await detect(parse_one(f"turn://tester:wrong@127.0.0.1:{port}"), settings, "standard")
        assert wrong["status"] == "partial" and wrong["data"]["samples"][0]["auth"] == "rejected"
    finally:
        transport.close()
        echo.close()


async def test_turn_silent_peer_returns_echo_timeout_without_transport_retries():
    loop = asyncio.get_running_loop()
    silent, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0))
    peer = silent.get_extra_info("sockname")
    transport, fixture = await loop.create_datagram_endpoint(lambda: TurnFixture(peer), local_addr=("127.0.0.1", 0))
    try:
        node = parse_one(f"turn://tester:fixture-password@127.0.0.1:{transport.get_extra_info('sockname')[1]}")
        settings = Settings(attempts=2, retries=1, request_timeout=2, relay_mode="echo", relay_echo_timeout=0.1,
                            relay_host=peer[0], relay_port=peer[1])
        result = await asyncio.wait_for(detect(node, settings, "full"), 1.8)
        assert (await check_udp_echo(*peer, 0.1))["status"] == "echo_timeout"
        assert result["status"] == "partial"
        assert result["data"]["timeouts"] == 2
        assert [row["error"] for row in result["data"]["samples"]] == ["echo_timeout", "echo_timeout"]
        assert all(row["allocate_ok"] and row["channel_ok"] for row in result["data"]["samples"])
        assert fixture.operations.count("REFRESH") == 2
    finally:
        transport.close()
        silent.close()


async def test_concurrent_turn_relay_batch_recovers_udp_echo(tmp_path):
    deliveries = ("channel", "channel", "first_packet_lost", "send_only", "permission_only", "wrong_peer", "wrong_payload")
    loop = asyncio.get_running_loop()
    echo, _ = await loop.create_datagram_endpoint(Echo, local_addr=("127.0.0.1", 0))
    peer = echo.get_extra_info("sockname")
    fixtures = []
    manager = None
    try:
        for delivery in deliveries:
            transport, fixture = await loop.create_datagram_endpoint(
                lambda: TurnFixture(peer, delivery), local_addr=("127.0.0.1", 0))
            fixtures.append((transport, fixture))
        store = Store(tmp_path)
        store.initialize()
        settings = Settings(attempts=1, retries=0, turn_concurrency=len(deliveries), relay_mode="echo", relay_echo_timeout=0.6,
                            relay_host=peer[0], relay_port=peer[1])
        store.set_settings({"app": settings.model_dump()})
        nodes = [parse_one(f"turn://tester:fixture-password@127.0.0.1:{transport.get_extra_info('sockname')[1]}")
                 for transport, _ in fixtures]
        ids = store.import_nodes(nodes)["ids"]
        concurrent = asyncio.Event()
        active = 0

        async def probe(node, probe_settings, level):
            nonlocal active
            active += 1
            if active == len(deliveries):
                concurrent.set()
            await concurrent.wait()
            return await detect(node, probe_settings, level)

        manager = await TaskManager(store, probe=probe).start()
        job = await manager.enqueue("detect", {"group": "turn_relay"})
        await asyncio.wait_for(manager.queue.join(), 4)
        task = store.task(job)
        assert (task["state"], task["total"], task["done"]) == ("completed", len(deliveries), len(deliveries))
        results = [store.history(node_id)[0] for node_id in ids]
        assert [result["status"] for result in results] == ["passed"] * 5 + ["partial"] * 2
        assert (task["succeeded"], task["failed"]) == (5, 2)
        assert all(result["data"]["samples"][0]["error"] == "echo_timeout" for result in results[-2:])
        assert len({fixture.client for _, fixture in fixtures}) == len(deliveries)
        assert fixtures[2][1].channel_packets == 2
        assert "SEND" in fixtures[3][1].operations
        assert "CREATE_PERMISSION" in fixtures[4][1].operations
        assert all(fixture.operations.count("ALLOCATE") == 2 for _, fixture in fixtures)
        assert all("REFRESH" in fixture.operations for _, fixture in fixtures)
    finally:
        if manager:
            await manager.close()
        for transport, _ in fixtures:
            transport.close()
        echo.close()
