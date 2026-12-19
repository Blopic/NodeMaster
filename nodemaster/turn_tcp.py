"""RFC 6062 client using distinct TURN control and data streams."""

import asyncio
import ipaddress
import json
import secrets
import socket
import ssl
import struct
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import lru_cache
from time import monotonic, perf_counter
from typing import Any
from urllib.request import getproxies_environment
from weakref import WeakKeyDictionary

import h11
import httpx
from aioice import stun
from aioice.turn import TCP_TRANSPORT, make_integrity_key

from .config import Settings
from .nodes import Node
from .probe_proxy import close_probe_stream, http_proxy, local_probe_error
from .sources import public_address, resolve_over_https


CONNECT = 0x000A
CONNECTION_BIND = 0x000B
CONNECTION_ID = 0x002A
STUN_HEADER = struct.Struct("!HHI12s")
STUN_ATTRIBUTE = struct.Struct("!HH")
TLS_PORTS = {443, 2053, 2083, 2087, 2096, 8443}
IP_RESPONSE_LIMIT = 4096
MAX_STUN_FRAME_SIZE = 65535
MAX_UNMATCHED_STUN_FRAMES = 32
TCP_TARGET_CACHE_TTL = 120.0

_DOH_CACHE: dict[tuple[str, int, str], tuple[float, Any, list[str]]] = {}
_DOH_INFLIGHT: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int, str, int], asyncio.Task[list[str]]]] = WeakKeyDictionary()


def clear_tcp_target_cache() -> None:
    _DOH_CACHE.clear()
    _DOH_INFLIGHT.clear()


def _classify_doh_error(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if local_error := local_probe_error(exc):
        return local_error
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http_{exc.response.status_code}"
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ssl.SSLError):
            return "tls_failed"
        cur = cur.__cause__ or cur.__context__
    text = str(exc).lower()
    if "ssl" in text or "tls" in text:
        return "tls_failed"
    return "network_error"

OpenConnection = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


class TurnTcpProtocolError(ValueError):
    pass


class TurnTcpRejected(Exception):
    def __init__(self, code: int, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(code)


async def resolve_tcp_target(host: str, port: int, timeout: float, row: dict[str, Any], *,
                             proxy_url: str = "") -> list[str]:
    """Only public addresses may be encoded into a remote TURN XOR-PEER-ADDRESS."""
    row["stage"] = "tcp_peer_dns"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not public_address(host):
            row["peer_dns_error"] = "relay_peer_non_public"
            raise ValueError("TCP relay target is not a public address")
        addresses = [literal.compressed]
        row["peer_dns_source"] = "literal"
    else:
        local = []
        try:
            async with asyncio.timeout(min(1, timeout / 2)):
                entries = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
                local = list(dict.fromkeys(entry[4][0] for entry in entries))
        except OSError as exc:
            if local_probe_error(exc):
                raise
            row["peer_dns_warning"] = "local_dns_failed"
        except TimeoutError:
            row["peer_dns_warning"] = "local_dns_failed"
        row["peer_local_addresses"] = local
        if local and not all(map(public_address, local)):
            row["peer_dns_warning"] = "non_public_dns_answer"
        if local and all(map(public_address, local)) and not proxy_url and not http_proxy(getproxies_environment()):
            addresses = local
            row["peer_dns_source"] = "system"
        else:
            row["peer_dns_source"] = "doh"
            resolver = resolve_over_https
            cache_key = (host.lower().rstrip("."), port, proxy_url)
            cached = _DOH_CACHE.get(cache_key)
            now_mono = monotonic()
            if cached is not None and cached[0] > now_mono and cached[1] is resolver:
                addresses = list(cached[2])
            else:
                from .sources import DEFAULT_PUBLIC_DNS, FALLBACK_PUBLIC_DNS, PUBLIC_DNS
                endpoint_count = (1 + len(FALLBACK_PUBLIC_DNS)) if str(PUBLIC_DNS) == DEFAULT_PUBLIC_DNS else 1
                doh_timeout = max(min(timeout, 4.0), 2.5) if timeout >= 1.0 else max(timeout / endpoint_count, 0.05)
                outer_timeout = (doh_timeout * endpoint_count + 0.25) if timeout >= 1.0 else (max(timeout, doh_timeout * endpoint_count) + 0.1)
                loop = asyncio.get_running_loop()
                loop_inflight = _DOH_INFLIGHT.setdefault(loop, {})
                flight_key = (*cache_key, id(resolver))

                async def _do_doh() -> list[str]:
                    client_kwargs: dict[str, Any] = {"follow_redirects": False}
                    if proxy_url:
                        client_kwargs.update(trust_env=False, proxy=proxy_url)
                    else:
                        client_kwargs["trust_env"] = True
                    async with asyncio.timeout(outer_timeout):
                        async with httpx.AsyncClient(**client_kwargs) as client:
                            resolved = await resolver(client, host, doh_timeout)
                    _DOH_CACHE[cache_key] = (monotonic() + TCP_TARGET_CACHE_TTL, resolver, list(resolved))
                    return resolved

                task = loop_inflight.get(flight_key)
                if task is None or task.done():
                    task = asyncio.create_task(_do_doh())
                    loop_inflight[flight_key] = task

                    def _cleanup_doh(done: asyncio.Task[list[str]], m=loop_inflight, k=flight_key, t=task) -> None:
                        if m.get(k) is t:
                            m.pop(k, None)
                        if not done.cancelled():
                            done.exception()

                    task.add_done_callback(_cleanup_doh)
                try:
                    addresses = list(await asyncio.shield(task))
                except (OSError, TimeoutError, ValueError, httpx.HTTPError) as exc:
                    row["peer_dns_error"] = local_probe_error(exc) or "relay_peer_dns_failed"
                    row["peer_dns_detail"] = _classify_doh_error(exc)
                    raise ValueError("Public DNS could not resolve the TCP relay target") from None
    if not addresses:
        row["peer_dns_error"] = row.get("peer_dns_error", "relay_peer_dns_failed")
        raise ValueError("TCP relay target resolved without any addresses")
    # TCP Allocate defaults to IPv4. Prefer A answers; do not randomly mix address families.
    ipv4 = [address for address in addresses if ipaddress.ip_address(address).version == 4]
    addresses = ipv4 or addresses
    row["relay_peer_addresses"] = addresses
    return addresses


def encode_request(method: int, attributes: dict[str, Any], key: bytes | None) -> tuple[bytes, bytes]:
    # aioice does not include the RFC 6062 methods or CONNECTION-ID. Keep the extension local.
    transaction_id = secrets.token_bytes(12)
    body = bytearray()
    for name, value in attributes.items():
        if name == "CONNECTION-ID":
            attr_type, encoded = CONNECTION_ID, struct.pack("!I", value)
        elif name == "REQUESTED-ADDRESS-FAMILY":
            attr_type, encoded = 0x0017, bytes([value, 0, 0, 0])
        else:
            attr_type, _, pack, _ = stun.ATTRIBUTES_BY_NAME[name]
            encoded = pack(value, transaction_id) if pack is stun.pack_xor_address else pack(value)
        body.extend(STUN_ATTRIBUTE.pack(attr_type, len(encoded)) + encoded + bytes(stun.padding_length(len(encoded))))
    wire = STUN_HEADER.pack(method | stun.Class.REQUEST, len(body), stun.COOKIE, transaction_id) + body
    if key is not None:
        integrity = stun.message_integrity(wire, key)
        wire = stun.set_body_length(wire, len(body) + stun.INTEGRITY_LENGTH)
        wire += STUN_ATTRIBUTE.pack(0x0008, len(integrity)) + integrity
    fingerprint = struct.pack("!I", stun.message_fingerprint(wire))
    wire = stun.set_body_length(wire, len(wire) - STUN_HEADER.size + stun.FINGERPRINT_LENGTH)
    return wire + STUN_ATTRIBUTE.pack(0x8028, len(fingerprint)) + fingerprint, transaction_id


def parse_attributes(wire: bytes, transaction_id: bytes, key: bytes | None) -> tuple[dict[str, Any], bool]:
    attributes: dict[str, Any] = {}
    integrity_seen = authenticated = False
    offset = STUN_HEADER.size
    while offset < len(wire):
        attr_type, size = STUN_ATTRIBUTE.unpack_from(wire, offset)
        end = offset + STUN_ATTRIBUTE.size + size
        following = end + stun.padding_length(size)
        if following > len(wire):
            raise TurnTcpProtocolError("Incomplete TURN attribute")
        data = wire[offset + STUN_ATTRIBUTE.size:end]
        if attr_type == 0x8028:
            if following != len(wire) or data != struct.pack("!I", stun.message_fingerprint(wire[:offset])):
                raise TurnTcpProtocolError("Invalid TURN FINGERPRINT")
        elif not integrity_seen:
            if attr_type == 0x0008:
                integrity_seen = True
                authenticated = key is not None and secrets.compare_digest(data, stun.message_integrity(wire[:offset], key))
            elif attr_type == CONNECTION_ID:
                attributes.setdefault("CONNECTION-ID", struct.unpack("!I", data)[0])
            elif attr_type in stun.ATTRIBUTES_BY_TYPE:
                _, name, _, unpack = stun.ATTRIBUTES_BY_TYPE[attr_type]
                value = unpack(data, transaction_id) if unpack is stun.unpack_xor_address else unpack(data)
                attributes.setdefault(name, value)
        offset = following
    return attributes, authenticated


async def read_response(reader: asyncio.StreamReader, method: int, transaction_id: bytes, key: bytes | None
                        ) -> tuple[bool, dict[str, Any]]:
    try:
        skipped = 0
        while True:
            header = await reader.readexactly(STUN_HEADER.size)
            message_type, size, cookie, identity = STUN_HEADER.unpack(header)
            if message_type & 0xC000 or size % 4 or size > MAX_STUN_FRAME_SIZE or cookie != stun.COOKIE:
                raise TurnTcpProtocolError("Invalid TURN header")
            wire = header + await reader.readexactly(size)
            if identity == transaction_id:
                break
            skipped += 1
            if skipped > MAX_UNMATCHED_STUN_FRAMES:
                raise TurnTcpProtocolError("Too many unmatched TURN frames")
        message_class = message_type & 0x0110
        if message_type & 0x3EEF != method or message_class not in {stun.Class.RESPONSE, stun.Class.ERROR}:
            raise TurnTcpProtocolError("Unexpected TURN response")
        attributes, authenticated = parse_attributes(wire, transaction_id, key)
        error = message_class == stun.Class.ERROR
        code, _ = attributes.get("ERROR-CODE", (None, ""))
        if error and (code is None or not 300 <= code <= 699):
            raise TurnTcpProtocolError("Missing or invalid TURN error code")
        if key is not None and not authenticated and not (error and code in {401, 438}):
            raise TurnTcpProtocolError("TURN response integrity check failed")
        return error, attributes
    except (asyncio.IncompleteReadError, struct.error, UnicodeError) as error:
        raise TurnTcpProtocolError("Malformed TURN response") from error


class TurnTcpCredentials:
    def __init__(self, node: Node, steps: list[dict[str, Any]] | None = None) -> None:
        self.username = node.config.get("username")
        self.password = node.config.get("password")
        self.realm: str | None = None
        self.nonce: bytes | None = None
        self.key: bytes | None = None
        self.steps = steps if steps is not None else []

    async def request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, timeout: float,
                      method: int, attributes: dict[str, Any]) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            for attempt in range(3):
                request = attributes
                if self.key is not None:
                    request = {**attributes, "USERNAME": self.username, "REALM": self.realm, "NONCE": self.nonce}
                packet, transaction_id = encode_request(method, request, self.key)
                writer.write(packet)
                await writer.drain()
                step = {"method": {3: "Allocate", 4: "Refresh", 8: "CreatePermission",
                                   CONNECT: "Connect", CONNECTION_BIND: "ConnectionBind"}[method],
                        "attempt": attempt + 1, "transaction_id": transaction_id.hex()}
                self.steps.append(step)
                try:
                    rejected, response = await read_response(reader, method, transaction_id, self.key)
                except asyncio.CancelledError:
                    step["status"] = "no_response"
                    raise
                except TurnTcpProtocolError as exc:
                    step.update(status="protocol_error", reason=str(exc))
                    raise
                step["status"] = "rejected" if rejected else "passed"
                if not rejected:
                    return response
                code, reason = response["ERROR-CODE"]
                reason = " ".join(reason.split())[:256]
                step.update(turn_error=code, turn_reason=reason)
                realm = response.get("REALM") or self.realm
                nonce = response.get("NONCE")
                new_challenge = (code == 401 and self.key is None) or (code == 438 and nonce != self.nonce)
                if not (new_challenge and realm and nonce and self.username is not None
                        and self.password is not None and attempt < 2):
                    raise TurnTcpRejected(code, reason)
                self.realm, self.nonce = realm, nonce
                self.key = make_integrity_key(self.username, realm, self.password)
        raise AssertionError("TURN authentication retry loop exited unexpectedly")


@lru_cache(maxsize=1)
def default_tls_context() -> ssl.SSLContext:
    return ssl.create_default_context()


async def tls_peer_handshake(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                             host: str, context: ssl.SSLContext) -> None:
    # Generate a real ClientHello even when the outer TURN connection is itself TLS.
    # Reachability requires a ServerHello, not a full authenticated HTTPS session.
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    connection = context.wrap_bio(incoming, outgoing, server_hostname=host)
    with suppress(ssl.SSLWantReadError):
        connection.do_handshake()
    writer.write(outgoing.read())
    await writer.drain()
    handshake = bytearray()
    try:
        while len(handshake) <= 65536:
            header = await reader.readexactly(5)
            kind, major, minor, size = struct.unpack('!BBBH', header)
            if major != 3 or minor > 4 or not 0 < size <= 18432 or kind not in {20, 22}:
                raise ValueError('TLS peer did not return a ServerHello')
            payload = await reader.readexactly(size)
            if kind == 20:
                if payload != b'\x01':
                    raise ValueError('Invalid TLS ChangeCipherSpec')
                continue
            handshake.extend(payload)
            if len(handshake) < 4:
                continue
            length = int.from_bytes(handshake[1:4], 'big')
            if handshake[0] != 2 or not 38 <= length <= 65532:
                raise ValueError('Invalid TLS ServerHello')
            if len(handshake) >= length + 4:
                body = handshake[4:length + 4]
                if body[0] != 3 or body[1] > 3 or body[34] > 32 or len(body) < 38 + body[34]:
                    raise ValueError('Invalid TLS ServerHello body')
                return
        raise ValueError('TLS ServerHello is too large')
    except asyncio.IncompleteReadError as exc:
        raise ValueError('TLS peer closed before ServerHello') from exc


async def probe_tcp_peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, settings: Settings,
                         context: ssl.SSLContext | None = None) -> dict[str, Any]:
    mode, host, port = settings.relay_tcp_probe, settings.relay_tcp_host, settings.relay_tcp_port
    if mode == "auto":
        mode = "tls" if port in TLS_PORTS else "http"
    async with asyncio.timeout(settings.relay_echo_timeout):
        if mode == "tls":
            await tls_peer_handshake(reader, writer, host, context or default_tls_context())
            return {"probe": mode, "tls_server_hello": True}

        authority = f"[{host}]" if ":" in host else host
        if port != 80:
            authority = f"{authority}:{port}"
        method = "GET" if mode == "http_ip" else "HEAD"
        http = h11.Connection(h11.CLIENT, max_incomplete_event_size=16384)
        request = h11.Request(method=method, target=settings.relay_tcp_path, headers=[
            ("Host", authority), ("Connection", "close"), ("Accept-Encoding", "identity"), ("User-Agent", "NodeMaster/1"),
        ])
        writer.write(http.send(request) + http.send(h11.EndOfMessage()))
        await writer.drain()
        body = bytearray()
        status = None
        while True:
            event = http.next_event()
            if event is h11.NEED_DATA:
                http.receive_data(await reader.read(4096))
            elif isinstance(event, h11.Response):
                status = event.status_code
                if not 200 <= status <= 599:
                    raise ValueError("Invalid HTTP status")
                if mode != "http_ip":
                    return {"probe": mode, "http_status": status}
                if status >= 300:
                    raise ValueError("IP echo returned an unsuccessful HTTP status")
            elif isinstance(event, h11.Data):
                body.extend(event.data)
                if len(body) > IP_RESPONSE_LIMIT:
                    raise ValueError("IP echo response is too large")
            elif isinstance(event, h11.EndOfMessage) and status is not None:
                text = body.decode("ascii").strip()
                ip = ipaddress.ip_address(json.loads(text)["ip"] if text.startswith("{") else text)
                if not ip.is_global or ip.is_multicast:
                    raise ValueError("IP echo returned an invalid public address")
                return {"probe": mode, "http_status": status, "relay_exit_ip": ip.compressed}
            elif event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                raise h11.RemoteProtocolError("HTTP probe target did not send a final response")


def milliseconds(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


async def close(writer: asyncio.StreamWriter | None) -> None:
    await close_probe_stream(writer)


async def turn_tcp_sample(node: Node, settings: Settings, row: dict[str, Any], server: tuple[str, int],
                          peer: tuple[str, int], connect: OpenConnection,
                          context: ssl.SSLContext | None = None) -> bool:
    control = data = None
    steps = row.setdefault("tcp_steps", [])
    credentials = TurnTcpCredentials(node, steps)
    timeout = settings.request_timeout
    try:
        row["stage"] = "tcp_control_connect"
        control_reader, control = await connect()
        row.update(stage="tcp_allocate", endpoint_reachable=True, relay_peer=list(peer))
        start = perf_counter()
        allocation = {"REQUESTED-TRANSPORT": TCP_TRANSPORT, "LIFETIME": 60}
        if ipaddress.ip_address(peer[0]).version == 6:
            allocation["REQUESTED-ADDRESS-FAMILY"] = 2
        response = await credentials.request(control_reader, control, timeout, stun.Method.ALLOCATE, allocation)
        if not all(name in response for name in ("XOR-RELAYED-ADDRESS", "XOR-MAPPED-ADDRESS", "LIFETIME")):
            raise TurnTcpProtocolError("Incomplete TCP allocation response")
        relay = response["XOR-RELAYED-ADDRESS"]
        row.update(tcp_allocate_ok=True, allocate_ok=True, allocate_ms=milliseconds(start),
                   relay_address=list(relay), mapped_address=list(response["XOR-MAPPED-ADDRESS"]),
                   turn_response=True, protocol_response=True, auth="verified" if credentials.key else "not_required")

        row["stage"] = "tcp_permission"
        await credentials.request(control_reader, control, timeout, stun.Method.CREATE_PERMISSION, {
            "XOR-PEER-ADDRESS": peer,
        })
        row["permission_ok"] = True

        row["stage"] = "tcp_connect_peer"
        start = perf_counter()
        connect_timeout = max(timeout, settings.relay_echo_timeout)
        row["tcp_connect_timeout"] = connect_timeout
        response = await credentials.request(control_reader, control, connect_timeout, CONNECT, {"XOR-PEER-ADDRESS": peer})
        if "CONNECTION-ID" not in response:
            raise TurnTcpProtocolError("CONNECT response has no CONNECTION-ID")
        row["tcp_connect_ok"] = True

        row["stage"] = "tcp_bind"
        reader, data = await connect()
        await credentials.request(reader, data, timeout, CONNECTION_BIND, {"CONNECTION-ID": response["CONNECTION-ID"]})
        row["connection_bind_ok"] = True

        row["stage"] = "tcp_relay_probe"
        row.update(await probe_tcp_peer(reader, data, settings, context))
        if exit_ip := row.get("relay_exit_ip"):
            row["relay_exit_matches_entry"] = ipaddress.ip_address(exit_ip) == ipaddress.ip_address(server[0])
        elapsed = milliseconds(start)
        row.update(stage="tcp_relay_complete", relay_ok=True, relay_ms=elapsed, latency_ms=elapsed)
        return True
    except TurnTcpRejected as rejected:
        stage, code = row["stage"], rejected.code
        row.update(protocol_response=True, turn_response=True, turn_error=code, turn_reason=rejected.reason)
        if code in {401, 438, 441}:
            row["auth"] = "required" if credentials.key is None and code == 401 else "rejected"
            row["error"] = "authentication"
        elif (stage == "tcp_allocate" and code == 442) or (stage == "tcp_connect_peer" and code in {420, 442, 501}):
            row["error"] = "tcp_relay_unsupported"
        elif stage == "tcp_connect_peer" and code == 447:
            row["error"] = "tcp_peer_unreachable"
        else:
            row["error"] = {
                "tcp_allocate": "tcp_allocate_rejected", "tcp_permission": "tcp_permission_rejected",
                "tcp_connect_peer": "tcp_connect_rejected", "tcp_bind": "tcp_bind_rejected",
            }[stage]
        return False
    except TurnTcpProtocolError as error:
        row.update(error="tcp_relay_protocol", protocol_detail=str(error))
        return False
    except (TimeoutError, OSError, ValueError, KeyError, TypeError, h11.ProtocolError, ssl.SSLError) as error:
        if row.get("stage") != "tcp_relay_probe":
            if isinstance(error, TimeoutError) and row.get("stage", "").startswith("tcp_"):
                row["error"] = f'{row["stage"]}_timeout'
                return False
            raise
        if isinstance(error, TimeoutError):
            row["error"] = "tcp_relay_probe_timeout"
        elif isinstance(error, ssl.SSLCertVerificationError):
            row["error"] = "tcp_relay_peer_tls_certificate"
        elif local_error := local_probe_error(error):
            row["error"] = local_error
        else:
            row["error"] = "tcp_relay_probe_invalid"
        return False
    finally:
        # Close both sockets even if cancellation happens during allocation cleanup.
        try:
            if data is not None:
                data.close()
            current_task = asyncio.current_task()
            if (control is not None and row.get("tcp_allocate_ok") and current_task is not None
                    and not current_task.cancelling()):
                with suppress(OSError, TimeoutError, TurnTcpRejected, TurnTcpProtocolError):
                    await credentials.request(control_reader, control, 0.3, stun.Method.REFRESH, {"LIFETIME": 0})
        finally:
            if control is not None:
                control.close()
            await asyncio.gather(close(data), close(control))
