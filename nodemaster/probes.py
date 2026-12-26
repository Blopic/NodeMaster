import asyncio
import hashlib
import ipaddress
import logging
import re
import secrets
import socket
import ssl
import statistics
from contextlib import suppress
from functools import lru_cache
from struct import error as StructError
from time import monotonic, perf_counter
from typing import Any
from urllib.request import getproxies_environment
from weakref import WeakKeyDictionary

import h11
from aioice import stun, turn

from .config import Settings
from .nodes import TURN_TYPES, Node, canonical_json, clean_host
from .probe_proxy import (ProbeProxyError, close_probe_stream, direct_probe, http_proxy, local_probe_error,
                          open_probe_stream, open_udp_probe, settle_task)
from .sources import fake_address
from .turn_tcp import probe_tcp_peer, resolve_tcp_target, turn_tcp_sample

# These library loggers can include protocol attributes. Use our staged diagnostics instead.
logging.getLogger("aioice.turn").setLevel(logging.WARNING)
logging.getLogger("aioice.ice").setLevel(logging.WARNING)

DNS_CACHE_TTL = 60.0
DNS_CACHE_MAX = 1024
_DNS_CACHE: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int, int], tuple[float, Any, list[tuple[int, tuple[Any, ...]]]]]] = WeakKeyDictionary()
_DNS_INFLIGHT: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int, int], tuple[Any, asyncio.Task[list[tuple[int, tuple[Any, ...]]]]]]] = WeakKeyDictionary()


def clear_dns_cache() -> None:
    _DNS_CACHE.clear()
    _DNS_INFLIGHT.clear()


async def cached_getaddrinfo(
    host: str,
    port: int,
    *,
    family: int = socket.AF_UNSPEC,
    socktype: int = socket.SOCK_STREAM,
    timeout: float = 3.0,
) -> list[tuple[int, tuple[Any, ...]]]:
    """Short-TTL single-flight DNS resolver for probe targets."""
    loop = asyncio.get_running_loop()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_literal = False
    else:
        is_literal = True
    if is_literal:
        async with asyncio.timeout(timeout):
            entries = await loop.getaddrinfo(host, port, family=family, type=socktype)
        return list(dict.fromkeys((item[0], item[4]) for item in entries))

    resolver = loop.getaddrinfo
    key = (host.lower().rstrip("."), int(family), int(socktype))
    now_mono = monotonic()
    loop_cache = _DNS_CACHE.setdefault(loop, {})
    cached = loop_cache.get(key)
    if cached is not None and cached[0] > now_mono and cached[1] == resolver:
        return [
            (fam, (addr[0], port, *addr[2:]))
            for fam, addr in cached[2]
        ]
    loop_inflight = _DNS_INFLIGHT.setdefault(loop, {})

    async def _resolve() -> list[tuple[int, tuple[Any, ...]]]:
        async with asyncio.timeout(timeout):
            entries = await resolver(host, port, family=family, type=socktype)
        normalized = list(dict.fromkeys((item[0], item[4]) for item in entries))
        if normalized:
            if len(loop_cache) >= DNS_CACHE_MAX:
                loop_cache.pop(next(iter(loop_cache)), None)
            loop_cache[key] = (monotonic() + DNS_CACHE_TTL, resolver, normalized)
        return normalized

    existing = loop_inflight.get(key)
    if existing is not None and existing[0] == resolver and not existing[1].done():
        task = existing[1]
    else:
        task = asyncio.create_task(_resolve())
        loop_inflight[key] = (resolver, task)

        def _cleanup(done: asyncio.Task[list[tuple[int, tuple[Any, ...]]]], m=loop_inflight, k=key, t=task) -> None:
            cur = m.get(k)
            if cur is not None and cur[1] is t:
                m.pop(k, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(_cleanup)
    async with asyncio.timeout(timeout):
        raw = await asyncio.shield(task)
    return [(fam, (addr[0], port, *addr[2:])) for fam, addr in raw]


@lru_cache(maxsize=1)
def default_tls_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def milliseconds(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


def scope_for(node: Node, settings: Settings, level: str) -> tuple[str, dict[str, Any]]:
    if node.protocol == "cdn":
        spec = {"domain": settings.cdn_domain, "sni": settings.cdn_sni or settings.cdn_domain,
                "host": settings.cdn_host or settings.cdn_domain, "scheme": settings.cdn_scheme,
                "port": node.port, "path": settings.cdn_path, "download_bytes": settings.download_bytes,
                "download_duration": settings.download_duration, "latency_metric": settings.latency_metric}
    else:
        spec = {"protocol": node.protocol, "transport": node.transport, "port": node.port, "level": level,
                "echo": [settings.relay_host, settings.relay_port] if level == "full" and settings.relay_host else None}
        if level == "full":
            spec["relay_mode"] = settings.relay_mode
            if settings.relay_mode == "tcp":
                spec["tcp"] = [settings.relay_tcp_host, settings.relay_tcp_port, settings.relay_tcp_probe,
                               settings.relay_tcp_path]
    return node.protocol + ":" + hashlib.sha256(canonical_json(spec).encode()).hexdigest()[:20], spec


def classify(exc: BaseException) -> str:
    if isinstance(exc, ProbeProxyError):
        return exc.code
    if isinstance(exc, (TimeoutError, stun.TransactionTimeout)):
        return "timeout"
    if isinstance(exc, socket.gaierror):
        return "dns_failed"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "tls_certificate"
    if isinstance(exc, ssl.SSLError):
        return "tls_failed"
    if isinstance(exc, (h11.ProtocolError, stun.TransactionError)):
        return "protocol_error"
    if local_error := local_probe_error(exc):
        return local_error
    if isinstance(exc, OSError):
        return "network_error"
    return "invalid_config"


async def cdn_sample(node: Node, settings: Settings, row: dict[str, Any], context: ssl.SSLContext | None) -> bool:
    writer = None
    try:
        row["stage"] = "tcp"
        start = perf_counter()
        async with asyncio.timeout(settings.connect_timeout):
            reader, writer = await open_probe_stream(node.host, node.port, force_direct=settings.cdn_direct_probe)
        resolved = None
        with suppress(ValueError):
            resolved = ipaddress.ip_address(node.host).compressed
        if resolved is None and (settings.cdn_direct_probe or direct_probe(node.host, node.port, getproxies_environment())):
            peer = writer.get_extra_info("peername")
            if peer:
                with suppress(ValueError):
                    candidate_ip = ipaddress.ip_address(peer[0]).compressed
                    if not fake_address(candidate_ip):
                        resolved = candidate_ip
        row.update(tcp_ms=milliseconds(start), endpoint_reachable=False, resolved_ip=resolved)
        if settings.cdn_scheme == "https":
            row["stage"] = "tls"
            start = perf_counter()
            async with asyncio.timeout(settings.connect_timeout):
                await writer.start_tls(context or default_tls_context(), server_hostname=settings.cdn_sni or settings.cdn_domain,
                                       ssl_handshake_timeout=settings.connect_timeout)
            row["tls_ms"] = milliseconds(start)
            row["endpoint_reachable"] = True
            if row["tcp_ms"] < 3.0 and row["tls_ms"] > 50.0:
                row["proxy_suspected"] = True
        row["stage"] = "http"
        http = h11.Connection(h11.CLIENT, max_incomplete_event_size=32 * 1024)
        host = settings.cdn_host or settings.cdn_domain
        if ":" in host:
            host = f"[{host}]"
        if not settings.cdn_host and node.port != (443 if settings.cdn_scheme == "https" else 80):
            host = f"{host}:{node.port}"
        request = h11.Request(method="GET", target=settings.cdn_path, headers=[
            ("Host", host), ("Connection", "close"), ("Accept-Encoding", "identity"), ("User-Agent", "NodeMaster/1")])
        start = perf_counter()
        writer.write(http.send(request) + http.send(h11.EndOfMessage()))
        count = 0
        response_at = None
        download_limit = None
        request_deadline = start + settings.request_timeout
        async with asyncio.timeout(settings.request_timeout):
            await writer.drain()
        while True:
            event = http.next_event()
            if event is h11.NEED_DATA:
                if response_at is None:
                    remaining = request_deadline - perf_counter()
                    if remaining <= 0:
                        raise TimeoutError
                else:
                    remaining = settings.download_duration - (perf_counter() - response_at)
                    if remaining <= 0:
                        download_limit = "duration"
                        break
                try:
                    async with asyncio.timeout(remaining):
                        data = await reader.read(16384)
                except TimeoutError:
                    if response_at is not None:
                        download_limit = "duration"
                        break
                    raise
                if data and "ttfb_ms" not in row:
                    row["ttfb_ms"] = milliseconds(start)
                    row["endpoint_reachable"] = True
                http.receive_data(data)
            elif isinstance(event, h11.Response):
                row["http_status"] = event.status_code
                row["endpoint_reachable"] = True
                if not 200 <= event.status_code < 300:
                    row.update(error="http_status", http_ms=milliseconds(start))
                    return False
                domain = settings.cdn_sni or settings.cdn_domain
                if settings.cdn_scheme == "https" and host.split(":", 1)[0] == domain:
                    ray = dict(event.headers).get(b"cf-ray", b"")
                    if match := re.fullmatch(rb"[0-9a-fA-F]{16,32}-([A-Z]{3})", ray):
                        row["cdn_colo"] = match[1].decode("ascii")
                response_at = perf_counter()
            elif isinstance(event, h11.Data):
                count += min(len(event.data), settings.download_bytes - count)
                if count >= settings.download_bytes:
                    download_limit = "bytes"
                    break
            elif isinstance(event, h11.EndOfMessage):
                break
            elif event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                raise h11.RemoteProtocolError("HTTP response did not finish")
        download_ms = (perf_counter() - response_at) * 1000 if count and response_at is not None else 0
        latency_key = "tcp_ms" if settings.latency_metric == "tcp" else "ttfb_ms"
        if count == 0 and settings.download_bytes > 0:
            row.update(stage="http_complete", error="empty_body", http_ms=milliseconds(start),
                       download_bytes=0, download_ms=0, latency_ms=row.get(latency_key))
            return False
        row.update(stage="http_complete", http_ms=milliseconds(start), download_bytes=count,
                   download_ms=round(download_ms, 2), latency_ms=row.get(latency_key))
        if download_limit:
            row["download_limit"] = download_limit
        # A one-millisecond floor avoids unstable rates for very small in-memory fixtures.
        if count and response_at is not None:
            row["speed_mbps"] = round(count * 8 / max(1, download_ms) / 1_000, 3)
        return True
    finally:
        await close_probe_stream(writer)


class ObservedTurn:
    def __init__(self, *args: Any, observed: dict[str, Any], **kwargs: Any):
        self.observed = observed
        self.permission_peer: tuple[str, int] | None = None
        super().__init__(*args, **kwargs)

    async def request(self, request: stun.Message) -> tuple[stun.Message, tuple[str, int]]:
        try:
            result = await super().request(request)
        except stun.TransactionFailed as exc:
            if exc.response.message_method != request.message_method:
                raise stun.TransactionError("Unexpected method") from None
            self.observed["protocol_response"] = True
            if request.message_method == stun.Method.ALLOCATE:
                self.observed["turn_response"] = True
                self.observed["turn_error"] = exc.response.error_code
                if exc.response.error_code == 401:
                    self.observed["auth"] = "required" if not self.integrity_key else "rejected"
                elif exc.response.error_code == 441:
                    self.observed["auth"] = "rejected"
            raise
        if result[0].message_method != request.message_method:
            raise stun.TransactionError("Unexpected method")
        self.observed["protocol_response"] = True
        if request.message_method == stun.Method.ALLOCATE:
            self.observed["turn_response"] = True
            self.observed["auth"] = "verified" if self.integrity_key else "not_required"
            self.observed.pop("turn_error", None)
        return result

    async def channel_bind(self, channel_number: int, addr: tuple[str, int]) -> None:
        self.observed["stage"] = "channel_bind"
        await super().channel_bind(channel_number, addr)
        self.observed["channel_ok"] = True

    async def create_permission(self, peer: tuple[str, int]) -> None:
        request = stun.Message(stun.Method.CREATE_PERMISSION, stun.Class.REQUEST)
        request.attributes["XOR-PEER-ADDRESS"] = peer
        await self.request_with_retry(request)
        self.permission_peer = peer

    def error_received(self, exc: OSError) -> None:
        if local_error := local_probe_error(exc):
            self.observed["local_transport_error"] = local_error

    def send_indication(self, data: bytes, peer: tuple[str, int]) -> None:
        message = stun.Message(stun.Method.SEND, stun.Class.INDICATION)
        message.attributes.update({"XOR-PEER-ADDRESS": peer, "DATA": data})
        self.send_stun(message, self.server)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        # aioice handles channels and their permissions. An explicit permission can also exist without a channel.
        if self.permission_peer and int.from_bytes(data[:2], "big") == (stun.Method.DATA | stun.Class.INDICATION):
            if data[4:8] != b"\x21\x12\xa4\x42":
                return
            try:
                message = stun.parse_message(data)
            except (ValueError, StructError):
                return
            peer = message.attributes.get("XOR-PEER-ADDRESS")
            payload = message.attributes.get("DATA")
            if self.receiver is not None and peer == self.permission_peer and payload is not None:
                self.receiver.datagram_received(payload, peer)
            return
        with suppress(StructError):
            super().datagram_received(data, addr)


class ObservedUdp(ObservedTurn, turn.TurnClientUdpProtocol):
    pass


class ObservedTcp(ObservedTurn, turn.TurnClientTcpProtocol):
    pass


class RelayReceiver(asyncio.DatagramProtocol):
    def __init__(self, peer: tuple[str, int], mode: str):
        self.peer = peer
        self.binding = stun.Message(stun.Method.BINDING, stun.Class.REQUEST) if mode == "stun" else None
        self.payload = bytes(self.binding) if self.binding else secrets.token_bytes(24)
        self.received = asyncio.get_running_loop().create_future()
        self.error: str | None = None

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.received.done() or self.peer != addr[:2]:
            return
        if self.binding is None:
            if secrets.compare_digest(self.payload, data):
                self.received.set_result(True)
            return
        if data[4:8] != b"\x21\x12\xa4\x42":
            return
        try:
            reply = stun.parse_message(data)
        except (ValueError, StructError):
            return
        if (reply.message_method == stun.Method.BINDING and reply.message_class == stun.Class.RESPONSE
                and reply.transaction_id == self.binding.transaction_id
                and (mapped := reply.attributes.get("XOR-MAPPED-ADDRESS") or reply.attributes.get("MAPPED-ADDRESS"))):
            self.received.set_result(mapped)

    def connection_lost(self, exc: Exception | None) -> None:
        if not self.received.done():
            self.received.set_result(False)

    def error_received(self, exc: Exception) -> None:
        self.error = local_probe_error(exc)
        self.connection_lost(exc)


async def relay_peer(host: str, port: int, timeout: float, family: int = socket.AF_UNSPEC) -> tuple[str, int]:
    choices = await cached_getaddrinfo(host, port, family=family, socktype=socket.SOCK_DGRAM, timeout=timeout)
    if not choices:
        raise socket.gaierror(socket.EAI_NONAME, "No UDP peer addresses resolved")
    address = choices[0][1]
    peer_ip = ipaddress.ip_address(address[0])
    if peer_ip.is_multicast or peer_ip.is_unspecified or peer_ip.is_link_local:
        raise ValueError("Invalid UDP verification peer")
    return peer_ip.compressed, port


async def check_udp_echo(host: str, port: int, timeout: float, mode: str = "echo",
                         *, force_direct: bool = False) -> dict[str, Any]:
    transport = None
    start = perf_counter()
    try:
        peer = await relay_peer(host, port, timeout)
        receiver = RelayReceiver(peer, mode)
        async with asyncio.timeout(timeout):
            transport, _ = await open_udp_probe(lambda: receiver, peer, force_direct=force_direct)
            transport.sendto(receiver.payload)
            if response := await receiver.received:
                result = {"status": "passed", "latency_ms": milliseconds(start), "peer_ip": peer[0]}
                if mode == "stun":
                    result["mapped_address"] = list(response)
                return result
            return {"status": receiver.error or "network_error"}
    except TimeoutError:
        return {"status": "stun_peer_timeout" if mode == "stun" else "echo_timeout"}
    except (OSError, ValueError) as exc:
        return {"status": classify(exc)}
    finally:
        if transport is not None:
            transport.close()


async def check_relay_target(settings: Settings) -> dict[str, Any]:
    """Validate the saved local verification target without touching a TURN node."""
    if settings.relay_mode == "tcp":
        start = perf_counter()
        reader = writer = None
        observed: dict[str, Any] = {}
        try:
            kwargs = {"proxy_url": settings.quality_proxy_url} if settings.quality_proxy_url else {}
            addresses = await resolve_tcp_target(settings.relay_tcp_host, settings.relay_tcp_port,
                                                 settings.connect_timeout, observed, **kwargs)
            peer = (addresses[0], settings.relay_tcp_port)
            observed.update(relay_peer=list(peer), peer_ip=peer[0])
            async with asyncio.timeout(settings.connect_timeout):
                reader, writer = await open_probe_stream(*peer, force_direct=settings.cdn_direct_probe)
            result = await probe_tcp_peer(reader, writer, settings)
            result.update(observed, status="passed", latency_ms=milliseconds(start))
            return result
        except TimeoutError:
            return {**observed, "status": "timeout"}
        except ssl.SSLCertVerificationError:
            return {**observed, "status": "tls_certificate"}
        except ssl.SSLError:
            return {**observed, "status": "tls_failed"}
        except h11.ProtocolError as exc:
            return {**observed, "status": "protocol_error", "protocol_detail": str(exc)}
        except (OSError, ValueError) as exc:
            fallback = classify(exc) if isinstance(exc, OSError) else "network_error"
            return {**observed, "status": observed.get("peer_dns_error", fallback)}
        finally:
            if writer is not None:
                await close_stream(writer)

    result = await check_udp_echo(settings.relay_host, settings.relay_port,
                                  settings.relay_echo_timeout, settings.relay_mode,
                                  force_direct=settings.cdn_direct_probe)
    if result.get("status") == "echo_timeout":
        reader = writer = None
        try:
            async with asyncio.timeout(settings.connect_timeout):
                reader, writer = await open_probe_stream(settings.relay_host, settings.relay_port,
                                                         force_direct=settings.cdn_direct_probe)
        except (OSError, TimeoutError):
            pass
        else:
            result["tcp_reachable"] = True
            await close_stream(writer)
    return result


async def close_stream(writer: asyncio.StreamWriter) -> None:
    await close_probe_stream(writer)


async def wait_relay_response(protocol: ObservedTurn, receiver: RelayReceiver, timeout: float,
                              channel_bound: bool) -> bool | tuple[str, int]:
    # Give both delivery mechanisms a chance within the existing reply budget. A UDP peer can lose data even
    # when the TURN control connection uses TCP or TLS. Keep the same allocation and probe payload.
    retry_delay = min(0.25, timeout / 3)
    async with asyncio.timeout(timeout):
        for retry in range(2):
            try:
                async with asyncio.timeout(retry_delay):
                    return await asyncio.shield(receiver.received)
            except TimeoutError:
                if retry == 0 and channel_bound:
                    await protocol.send_data(receiver.payload, receiver.peer)
                else:
                    protocol.send_indication(receiver.payload, receiver.peer)
        return await receiver.received


async def turn_sample(node: Node, settings: Settings, level: str, row: dict[str, Any], attempt: int,
                      context: ssl.SSLContext | None) -> bool:
    loop = asyncio.get_running_loop()
    udp = node.transport == "udp"
    use_tcp_relay = level == "full" and settings.relay_mode == "tcp"
    ipv = node.config.get("ip_version")
    family = {"4": socket.AF_INET, "6": socket.AF_INET6}.get(str(ipv), socket.AF_UNSPEC)
    row["stage"] = "dns"
    start = perf_counter()
    choices = await cached_getaddrinfo(
        node.host, node.port, family=family,
        socktype=socket.SOCK_STREAM if (not udp or use_tcp_relay) else socket.SOCK_DGRAM,
        timeout=settings.connect_timeout,
    )
    if not choices:
        raise socket.gaierror(socket.EAI_NONAME, "No node addresses resolved")
    family, address = choices[attempt % len(choices)]
    ip = address[0]
    is_fake = fake_address(ip)
    real_addresses = [addr for addr in dict.fromkeys(item[1][0] for item in choices) if not fake_address(addr)]
    row.update(dns_ms=milliseconds(start), resolved_ip=None if is_fake else ip,
               address_family=6 if family == socket.AF_INET6 else 4,
               resolved_addresses=real_addresses, transport=node.transport)
    if is_fake:
        row["host_dns_warning"] = "non_public_dns_answer"
    if use_tcp_relay:
        row["effective_transport"] = "tls" if (node.transport == "tls" or node.protocol == "turns") else "tcp"
        try:
            kwargs = {"proxy_url": settings.quality_proxy_url} if settings.quality_proxy_url else {}
            target_addresses = await resolve_tcp_target(settings.relay_tcp_host, settings.relay_tcp_port,
                                                        settings.connect_timeout, row, **kwargs)
        except ValueError:
            row["error"] = row.get("peer_dns_error", "relay_peer_dns_failed")
            return False
        target_peer = (target_addresses[attempt % len(target_addresses)], settings.relay_tcp_port)
        async def connect():
            writer = None
            try:
                async with asyncio.timeout(settings.connect_timeout):
                    reader, writer = await open_probe_stream(ip, node.port, force_direct=settings.cdn_direct_probe)
                    if node.transport == "tls" or node.protocol == "turns":
                        await writer.start_tls(context or default_tls_context(), server_hostname=clean_host(
                            node.config.get("sni") or node.config.get("servername") or node.host))
                return reader, writer
            except BaseException:
                if writer is not None:
                    await close_probe_stream(writer)
                raise
        try:
            return await turn_tcp_sample(node, settings, row, (ip, node.port), target_peer, connect, context)
        except ConnectionRefusedError:
            if udp and row.get("stage") == "tcp_control_connect":
                row["error"] = "tcp_port_closed"
                return False
            raise
    observed = ObservedUdp if udp else ObservedTcp
    protocol = observed((ip, node.port), node.config.get("username"), node.config.get("password"), 60, 30, observed=row)
    transport = None
    proxy_writer = None
    sock = None
    try:
        if udp:
            row["stage"] = "udp"
            transport, _ = await open_udp_probe(lambda: protocol, (ip, node.port), family,
                                                force_direct=settings.cdn_direct_probe)
        else:
            proxies = getproxies_environment()
            via_proxy = (not settings.cdn_direct_probe) and bool(http_proxy(proxies)) and not direct_probe(ip, node.port, proxies)
            if via_proxy:
                try:
                    row["stage"] = "tcp"
                    start = perf_counter()
                    async with asyncio.timeout(settings.connect_timeout):
                        reader, proxy_writer = await open_probe_stream(ip, node.port, force_direct=False)
                    row.update(tcp_ms=milliseconds(start), endpoint_reachable=(node.transport != "tls"))
                    if node.transport == "tls":
                        row["stage"] = "tls"
                        sni = clean_host(node.config.get("sni") or node.config.get("servername") or node.host)
                        start = perf_counter()
                        async with asyncio.timeout(settings.connect_timeout):
                            await proxy_writer.start_tls(
                                context or default_tls_context(),
                                server_hostname=sni,
                                ssl_handshake_timeout=settings.connect_timeout,
                            )
                        row.update(tls_ms=milliseconds(start), endpoint_reachable=True)
                    # Keep proxy_writer referenced until transport.close() in finally so Python 3.13's
                    # StreamWriter.__del__ does not close the underlying transport while protocol owns it.
                    transport = proxy_writer.transport
                    buffered = bytes(getattr(reader, "_buffer", b""))
                    transport.set_protocol(protocol)
                    protocol.connection_made(transport)
                    if buffered:
                        protocol.data_received(buffered)
                except BaseException:
                    if proxy_writer is not None and transport is None:
                        await close_probe_stream(proxy_writer)
                        proxy_writer = None
                    raise
            else:
                row["stage"] = "tcp"
                sock = socket.socket(family, socket.SOCK_STREAM)
                sock.setblocking(False)
                start = perf_counter()
                async with asyncio.timeout(settings.connect_timeout):
                    await loop.sock_connect(sock, address)
                row.update(tcp_ms=milliseconds(start), endpoint_reachable=(node.transport != "tls"))
                if node.transport == "tls":
                    row["stage"] = "tls"
                    sni = clean_host(node.config.get("sni") or node.config.get("servername") or node.host)
                    start = perf_counter()
                    async with asyncio.timeout(settings.connect_timeout):
                        transport, _ = await loop.create_connection(lambda: protocol, sock=sock,
                            ssl=context or default_tls_context(), server_hostname=sni,
                            ssl_handshake_timeout=settings.connect_timeout)
                    row.update(tls_ms=milliseconds(start), endpoint_reachable=True)
                else:
                    transport, _ = await loop.create_connection(lambda: protocol, sock=sock)
                sock = None
        row["stage"] = "binding"
        start = perf_counter()
        binding = stun.Message(stun.Method.BINDING, stun.Class.REQUEST)
        try:
            async with asyncio.timeout(settings.request_timeout if level == "quick" or node.protocol == "stun" else min(1, settings.request_timeout)):
                response, _ = await protocol.request(binding)
            row.update(binding_ok=True, protocol_ms=milliseconds(start), endpoint_reachable=True)
            if address := response.attributes.get("XOR-MAPPED-ADDRESS") or response.attributes.get("MAPPED-ADDRESS"):
                row["mapped_address"] = list(address)
        except (TimeoutError, stun.TransactionError) as exc:
            row["binding_error"] = row.get("local_transport_error") or classify(exc)
            if row.get("local_transport_error"):
                row["error"] = row["local_transport_error"]
                return False
            if row.get("protocol_response"):
                row["endpoint_reachable"] = True
        if level == "quick" or node.protocol == "stun":
            row["latency_ms"] = row.get("protocol_ms")
            return bool(row.get("binding_ok"))
        row["stage"] = "allocate"
        start = perf_counter()
        try:
            async with asyncio.timeout(settings.request_timeout):
                relay_address = await protocol.connect()
        finally:
            row["allocate_ms"] = milliseconds(start)
            if row.get("turn_response"):
                row["endpoint_reachable"] = True
        row.update(allocate_ok=True, relay_address=list(relay_address), latency_ms=row["allocate_ms"])
        if level == "standard":
            return True
        row["stage"] = "relay"
        if not settings.relay_host:
            row["error"] = "echo_unconfigured"
            return False
        family = socket.AF_INET6 if ipaddress.ip_address(relay_address[0]).version == 6 else socket.AF_INET
        try:
            peer = await relay_peer(settings.relay_host, settings.relay_port, settings.connect_timeout, family)
        except (socket.gaierror, TimeoutError):
            row["error"] = "relay_peer_unresolved" if settings.relay_mode == "stun" else "echo_family_mismatch"
            return False
        row["relay_peer"] = list(peer)
        receiver = RelayReceiver(peer, settings.relay_mode)
        protocol.receiver = receiver
        start = perf_counter()
        try:
            async with asyncio.timeout(settings.request_timeout):
                try:
                    await protocol.send_data(receiver.payload, peer)
                except stun.TransactionFailed as exc:
                    row["channel_error"] = exc.response.error_code
                    if exc.response.error_code not in {400, 405, 420, 500}:
                        raise
                    await protocol.create_permission(peer)
                    protocol.send_indication(receiver.payload, peer)
        except (TimeoutError, stun.TransactionTimeout):
            row["error"] = "channel_timeout" if row["stage"] == "channel_bind" else "timeout"
            return False
        except stun.TransactionFailed:
            row["error"] = "channel_rejected"
            return False
        row["stage"] = "stun_peer" if settings.relay_mode == "stun" else "echo"
        try:
            response = await wait_relay_response(protocol, receiver, min(settings.relay_echo_timeout, settings.request_timeout),
                                                 bool(row.get("channel_ok")))
        except TimeoutError:
            row["error"] = "stun_peer_timeout" if settings.relay_mode == "stun" else "echo_timeout"
            return False
        if not response:
            row["error"] = row.pop("local_transport_error", "network_error")
            return False
        if settings.relay_mode == "stun":
            row["relay_mapped_address"] = list(response)
        row.update(relay_ok=True, relay_ms=milliseconds(start))
        return True
    finally:
        if sock is not None:
            sock.close()
        if transport is not None:
            refresh_task = protocol.refresh_task
            try:
                current_task = asyncio.current_task()
                if (protocol.relayed_address and current_task is not None
                        and not current_task.cancelling()):
                    with suppress(TimeoutError, OSError, stun.TransactionError):
                        async with asyncio.timeout(0.35):
                            await protocol.delete()
            finally:
                protocol.refresh_task = None
                if refresh_task is not None:
                    refresh_task.cancel()
                transport.close()
                await settle_task(refresh_task)


def score_result(settings: Settings, latency: float | None, speed: float | None, rate: float,
                 jitter: float | None, cdn: bool) -> tuple[float | None, dict[str, float]]:
    parts = {"success": rate}
    if latency is not None:
        parts["latency"] = 100 * settings.latency_target / (settings.latency_target + latency)
    if cdn and speed is not None:
        parts["speed"] = 100 * min(1, speed / settings.speed_target)
    if jitter is not None:
        parts["jitter"] = 100 * settings.jitter_target / (settings.jitter_target + jitter)
    weights = settings.weights.model_dump()
    weight = sum(weights[key] for key in parts)
    score = round(sum(weights[key] * part for key, part in parts.items()) / weight, 2) if weight else None
    return score, {key: round(value, 2) for key, value in parts.items()}


async def detect(node: Node, settings: Settings, level: str = "standard", *, ssl_context: ssl.SSLContext | None = None) -> dict[str, Any]:
    cdn = node.protocol == "cdn"
    level = "http" if cdn else "quick" if node.protocol == "stun" else level
    scope, target = scope_for(node, settings, level)
    if not cdn and node.protocol not in TURN_TYPES:
        return {"scope": scope, "level": level, "status": "unsupported", "data": {"target": target}}
    samples, trials = [], []
    for attempt in range(settings.attempts):
        for retry in range(settings.retries + 1):
            row: dict[str, Any] = {"attempt": attempt + 1, "retry": retry}
            try:
                async with asyncio.timeout(settings.probe_timeout):
                    success = (await cdn_sample(node, settings, row, ssl_context) if cdn else
                               await turn_sample(node, settings, level, row, attempt + retry, ssl_context))
            except (TimeoutError, OSError, ValueError, h11.ProtocolError, stun.TransactionError) as exc:
                success = False
                row["error"] = classify(exc)
                if row["error"] == "timeout":
                    stage = row.get("stage", "")
                    row["error"] = f"{stage}_timeout" if stage.startswith("tcp_") else {
                        "tcp": "tcp_timeout", "tls": "tls_timeout", "http": "http_timeout",
                        "allocate": "allocate_timeout", "channel_bind": "channel_timeout",
                        "echo": "echo_timeout", "stun_peer": "stun_peer_timeout"}.get(stage, "timeout")
                if isinstance(exc, stun.TransactionFailed) and row.get("turn_error") in {401, 441}:
                    row["error"] = "authentication"
            row["success"] = success
            trials.append(row)
            if success or row.get("error") in {"authentication", "tls_certificate", "echo_unconfigured",
                                               "echo_family_mismatch", "echo_timeout", "channel_rejected",
                                               "stun_peer_timeout", "relay_peer_unresolved",
                                               "relay_peer_dns_failed", "udp_proxy_required",
                                               "proxy_config_invalid", "proxy_connect_rejected",
                                               "tcp_port_closed", "local_network_unavailable",
                                               "local_resource_exhausted"}:
                break
            if retry < settings.retries:
                await asyncio.sleep(settings.retry_delay)
        samples.append(row)
    passed = [r for r in samples if r["success"]]
    latencies = [r["latency_ms"] for r in passed if r.get("latency_ms") is not None]
    speeds = [r["speed_mbps"] for r in passed if r.get("speed_mbps") is not None]
    rate = round(100 * len(passed) / len(samples), 2)
    latency = round(statistics.median(latencies), 2) if latencies else None
    jitter = round(statistics.pstdev(latencies), 2) if len(latencies) > 1 else None
    speed = round(statistics.median(speeds), 3) if speeds else None
    score_jitter = jitter if len(latencies) >= 3 else None
    score, parts = score_result(settings, latency, speed, rate, score_jitter, cdn) if passed else (None, {})
    status = "passed" if passed else "partial" if any(r.get("endpoint_reachable") for r in trials) else "failed"
    return {"scope": scope, "level": level, "status": status, "latency": latency, "speed": speed,
            "jitter": jitter, "success_rate": rate, "score": score,
            "data": {"target": target, "samples": samples, "trials": trials if len(trials) != len(samples) else [],
                     "average_ms": round(statistics.mean(latencies), 2) if latencies else None,
                     "timeouts": sum(str(r.get("error")).endswith("timeout") or r.get("binding_error") == "timeout" for r in trials),
                     "score_parts": parts}}
