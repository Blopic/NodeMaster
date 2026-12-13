import asyncio
import base64
import errno
import ipaddress
import re
import socket
from collections.abc import Callable
from contextlib import suppress
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

from .nodes import clean_host


class ProbeProxyError(OSError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


_LOCAL_NETWORK_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "ENETDOWN", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "ENOLINK", None),
        getattr(errno, "ENONET", None),
    ) if code is not None
)
_LOCAL_RESOURCE_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "EMFILE", None),
        getattr(errno, "ENFILE", None),
        getattr(errno, "ENOBUFS", None),
        getattr(errno, "ENOMEM", None),
        getattr(errno, "ENOSR", None),
        getattr(errno, "EADDRNOTAVAIL", None),
    ) if code is not None
)
_LOCAL_NETWORK_WINERRORS = {10050, 10051}  # WSAENETDOWN, WSAENETUNREACH
_LOCAL_RESOURCE_WINERRORS = {10024, 10049, 10055}  # WSAEMFILE, WSAEADDRNOTAVAIL, WSAENOBUFS


def local_probe_error(exc: BaseException) -> str | None:
    """Classify only explicit local interface/host resource failures."""
    if isinstance(exc, ProbeProxyError):
        return None
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, OSError):
            if getattr(current, "winerror", None) in _LOCAL_RESOURCE_WINERRORS or current.errno in _LOCAL_RESOURCE_ERRNOS:
                return "local_resource_exhausted"
            if getattr(current, "winerror", None) in _LOCAL_NETWORK_WINERRORS or current.errno in _LOCAL_NETWORK_ERRNOS:
                return "local_network_unavailable"
        current = current.__cause__ or current.__context__
    return None


async def close_probe_stream(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    writer.close()
    try:
        async with asyncio.timeout(0.3):
            await writer.wait_closed()
    except TimeoutError:
        _abort_probe_stream(writer)
    except asyncio.CancelledError:
        _abort_probe_stream(writer)
        raise
    except OSError:
        pass


def _abort_probe_stream(writer: asyncio.StreamWriter) -> None:
    transport = getattr(writer, "transport", None)
    abort = getattr(transport, "abort", None)
    if callable(abort):
        with suppress(OSError):
            abort()


async def settle_task(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def direct_probe(host: str, port: int, proxies: dict[str, str]) -> bool:
    host = host.lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if address.is_loopback or (getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback):
            return True
        for entry in proxies.get("no", "").split(","):
            with suppress(ValueError):
                if address in ipaddress.ip_network(entry.strip(), strict=False):
                    return True
    return proxy_bypass_environment(f"{host}:{port}", proxies)


def http_proxy(proxies: dict[str, str]) -> str | None:
    return proxies.get("https") or proxies.get("http") or proxies.get("all")


def parse_proxy(value: str, schemes: set[str], default_port: int):
    try:
        proxy = urlsplit(value if "://" in value else f"{next(iter(schemes))}://{value}")
        if proxy.scheme not in schemes or not proxy.hostname or proxy.path not in {"", "/"} or proxy.query or proxy.fragment:
            raise ValueError
        return proxy, proxy.port if proxy.port is not None else default_port
    except ValueError:
        raise ProbeProxyError("proxy_config_invalid") from None


async def open_probe_stream(host: str, port: int, *, force_direct: bool = False) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if force_direct:
        return await asyncio.open_connection(host, port, happy_eyeballs_delay=0.25)
    proxies = getproxies_environment()
    value = http_proxy(proxies)
    if not value or direct_probe(host, port, proxies):
        return await asyncio.open_connection(host, port, happy_eyeballs_delay=0.25)

    host = clean_host(host)
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    proxy, proxy_port = parse_proxy(value, {"http"}, 80)
    request = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n".encode("ascii")
    if proxy.username is not None:
        credentials = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode()
        request += b"Proxy-Authorization: Basic " + base64.b64encode(credentials) + b"\r\n"
    writer = None
    accepted = False
    try:
        reader, writer = await asyncio.open_connection(proxy.hostname, proxy_port)
        writer.write(request + b"\r\n")
        await writer.drain()
        headers = await reader.readuntil(b"\r\n\r\n")
        status = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?", headers.split(b"\r\n", 1)[0])
        if status is None:
            raise ProbeProxyError("proxy_connect_failed")
        if status[1][0] != ord("2"):
            raise ProbeProxyError("proxy_connect_rejected")
        accepted = True
        return reader, writer
    except ProbeProxyError:
        raise
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        raise ProbeProxyError(local_probe_error(exc) or "proxy_connect_failed") from None
    finally:
        if writer and not accepted:
            await close_probe_stream(writer)


def socks_address(address: str) -> bytes:
    ip = ipaddress.ip_address(address)
    return (b"\x01" if ip.version == 4 else b"\x04") + ip.packed


async def socks_udp_relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[str, int]:
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    if await reader.readexactly(2) != b"\x05\x00":
        raise ProbeProxyError("udp_proxy_failed")

    # Zero address and port allow the proxy to learn the source from the first datagram.
    writer.write(b"\x05\x03\x00\x01" + bytes(6))
    await writer.drain()
    version, status, reserved, kind = await reader.readexactly(4)
    if (version, status, reserved) != (5, 0, 0) or kind not in (1, 3, 4):
        raise ProbeProxyError("udp_proxy_failed")
    if kind == 3:
        length = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(length)).decode("ascii")
    else:
        address = ipaddress.ip_address(await reader.readexactly(4 if kind == 1 else 16))
        host = writer.get_extra_info("peername")[0] if address.is_unspecified else address.compressed
    port = int.from_bytes(await reader.readexactly(2), "big")
    if not host or not port:
        raise ProbeProxyError("udp_proxy_failed")
    return host, port


class SocksUdpTransport(asyncio.DatagramTransport):
    def __init__(self, transport: asyncio.DatagramTransport, peer: tuple[str, int], header: bytes):
        self.transport = transport
        self.peer = peer
        self.header = header

    def sendto(self, data: bytes, addr: tuple[str, int] | None = None) -> None:
        if addr is not None and addr != self.peer:
            raise ValueError("Datagram does not match the configured probe peer")
        self.transport.sendto(self.header + data)

    def close(self) -> None:
        self.transport.close()

    def abort(self) -> None:
        self.transport.abort()

    def is_closing(self) -> bool:
        return self.transport.is_closing()

    def get_extra_info(self, name, default=None):
        return self.peer if name == "peername" else self.transport.get_extra_info(name, default)


class SocksUdpRelay(asyncio.DatagramProtocol):
    def __init__(self, protocol: asyncio.DatagramProtocol, peer: tuple[str, int], control: asyncio.StreamWriter):
        self.protocol = protocol
        self.peer = peer
        self.control = control
        self.header = bytes(3) + socks_address(peer[0]) + peer[1].to_bytes(2, "big")
        self.watcher: asyncio.Task | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = SocksUdpTransport(transport, self.peer, self.header)
        self.protocol.connection_made(self.transport)

    def datagram_received(self, data: bytes, addr) -> None:
        if data.startswith(self.header):
            self.protocol.datagram_received(data[len(self.header):], self.peer)

    def error_received(self, exc: OSError) -> None:
        self.protocol.error_received(exc)

    async def watch_control(self, reader: asyncio.StreamReader) -> None:
        try:
            with suppress(OSError):
                await reader.read(1)
        finally:
            self.transport.close()

    def connection_lost(self, exc: Exception | None) -> None:
        if self.watcher:
            self.watcher.cancel()
        self.control.close()
        self.protocol.connection_lost(exc)


async def open_udp_probe(
    factory: Callable[[], asyncio.DatagramProtocol], peer: tuple[str, int], family: int = socket.AF_UNSPEC,
    *, force_direct: bool = False,
) -> tuple[asyncio.DatagramTransport, asyncio.DatagramProtocol]:
    loop = asyncio.get_running_loop()
    if force_direct:
        return await loop.create_datagram_endpoint(factory, remote_addr=peer, family=family)
    proxies = getproxies_environment()
    value = proxies.get("nodemaster_udp")
    if direct_probe(*peer, proxies) or (not value and not http_proxy(proxies)):
        return await loop.create_datagram_endpoint(factory, remote_addr=peer, family=family)
    if not value:
        raise ProbeProxyError("udp_proxy_required")

    proxy, proxy_port = parse_proxy(value, {"socks5", "socks5h"}, 1080)
    if proxy.username is not None:
        raise ProbeProxyError("proxy_config_invalid")
    writer = None
    connected = False
    try:
        reader, writer = await asyncio.open_connection(proxy.hostname, proxy_port)
        endpoint = await socks_udp_relay(reader, writer)
        adapter = SocksUdpRelay(factory(), peer, writer)
        await loop.create_datagram_endpoint(lambda: adapter, remote_addr=endpoint)
        adapter.watcher = asyncio.create_task(adapter.watch_control(reader))
        connected = True
        return adapter.transport, adapter.protocol
    except ProbeProxyError:
        raise
    except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
        raise ProbeProxyError(local_probe_error(exc) or "udp_proxy_failed") from None
    finally:
        if writer and not connected:
            await close_probe_stream(writer)
