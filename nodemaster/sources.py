import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import ssl
from math import gcd
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from .config import Settings
from .nodes import MAX_INPUT, NodeInputError, parse_one, parse_payload
from .store import Store

CF_LISTS = ("https://www.cloudflare.com/ips-v4", "https://www.cloudflare.com/ips-v6")
FAKE_IP_RANGE = ipaddress.ip_network("198.18.0.0/15")
DEFAULT_PUBLIC_DNS = "https://cloudflare-dns.com/dns-query"
PUBLIC_DNS = httpx.URL(DEFAULT_PUBLIC_DNS)
FALLBACK_PUBLIC_DNS = (
    httpx.URL("https://dns.google/resolve"),
    httpx.URL("https://dns.alidns.com/resolve"),
)
MAX_SOURCE_REDIRECTS = 6


class FakeIPResolution(NodeInputError):
    """The local resolver supplied a synthetic address for this host."""


def public_address(address: str) -> bool:
    if "%" in address:
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def fake_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip in FAKE_IP_RANGE


def public_host(url: str) -> str:
    try:
        part = urlsplit(normalize_url(url, https_only=True))
        host = (part.hostname or "").rstrip(".").lower()
        if part.username is not None or part.password is not None or part.port not in (None, 443):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if "." not in host or host.endswith((".localhost", ".local", ".internal")):
                raise ValueError from None
        else:
            if not public_address(host):
                raise ValueError
        return host
    except (ValueError, TypeError) as exc:
        raise NodeInputError("请使用公网 HTTPS 地址（端口 443，无内嵌用户名或密码）") from exc


async def resolve_public(host: str) -> list[str]:
    rows = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(row[4][0] for row in rows))
    nonpublic = [address for address in addresses if not public_address(address)]
    if nonpublic and all(map(fake_address, nonpublic)):
        raise FakeIPResolution("远程地址解析到代理 Fake-IP")
    if not addresses or nonpublic:
        raise NodeInputError("远程地址解析到非公网地址")
    return addresses


def normalize_url(url: str, *, https_only: bool = False) -> str:
    try:
        if not url or any(ord(char) < 33 for char in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme not in ({"https"} if https_only else {"http", "https"}) or not parsed.hostname or parsed.fragment:
            raise ValueError
        if parsed.port == 0:
            raise ValueError
        if parsed.hostname in {"github.com", "www.github.com"} and parsed.scheme == "https" and not parsed.username and parsed.port is None:
            parts = [part for part in parsed.path.strip("/").split("/") if part]
            if len(parts) >= 3 and parts[2] == "tree":
                raise NodeInputError("这是 GitHub 目录链接，请填写具体文件链接（blob 或 raw）")
            if len(parts) == 2:
                raise NodeInputError("这是 GitHub 仓库主页，请填写具体文件链接（blob 或 raw）")
            if len(parts) >= 5 and parts[2] in {"blob", "raw"}:
                path = "/" + "/".join(parts[:2] + parts[3:])
                pairs = parse_qsl(parsed.query, keep_blank_values=True)
                filtered = [
                    (k, v) for k, v in pairs
                    if not ((k == "raw" and v.lower() in {"1", "true", ""}) or (k == "plain" and v == "1"))
                ]
                query = parsed.query if len(filtered) == len(pairs) else urlencode(filtered)
                return urlunsplit(("https", "raw.githubusercontent.com", path, query, ""))
        if parsed.hostname == "raw.github.com" and parsed.scheme == "https" and not parsed.username and parsed.port is None:
            parts = [part for part in parsed.path.strip("/").split("/") if part]
            if len(parts) >= 4:
                return urlunsplit(("https", "raw.githubusercontent.com", "/" + "/".join(parts), parsed.query, ""))
        if parsed.hostname == "gist.github.com" and parsed.scheme == "https" and not parsed.username and parsed.port is None:
            parts = [part for part in parsed.path.strip("/").split("/") if part]
            if len(parts) == 1:
                if re.fullmatch(r"[0-9a-fA-F]{20,32}", parts[0]):
                    return urlunsplit(("https", "gist.githubusercontent.com", f"/raw/{parts[0]}", parsed.query, ""))
                raise NodeInputError("这是 GitHub Gist 用户主页，请填写具体 Gist 文件链接")
            if len(parts) >= 2:
                if len(parts) >= 3 and parts[2] == "raw":
                    path = "/" + "/".join(parts)
                elif len(parts) == 3 and re.fullmatch(r"[0-9a-fA-F]{7,40}", parts[2]):
                    path = "/" + "/".join([parts[0], parts[1], "raw", parts[2]])
                else:
                    path = "/" + "/".join(parts[:2]) + "/raw"
                return urlunsplit(("https", "gist.githubusercontent.com", path, parsed.query, ""))
        return url
    except NodeInputError:
        raise
    except (TypeError, ValueError) as exc:
        raise NodeInputError("请输入有效的 HTTP/HTTPS 直链，地址不能包含片段") from exc


def pasted_source_url(line: str) -> str:
    url = line.strip().removeprefix("\ufeff").strip()
    if len(url) >= 2 and ((url[0] == "<" and url[-1] == ">") or (url[0] == "`" and url[-1] == "`")):
        url = url[1:-1].strip()
    url = url.removesuffix("\\").rstrip()
    if url[:len(r"https\://")].lower() == r"https\://":
        url = "https://" + url[len(r"https\://"):]
    elif url[:8].lower() == "https://":
        url = "https://" + url[8:]
    return url


def sample_cidrs(text: str, cap: int) -> list[str]:
    collections = {4: [], 6: []}
    try:
        for line in text.splitlines():
            for item in line.partition("#")[0].replace(",", " ").split():
                net = ipaddress.ip_network(item, strict=False)
                if net.is_multicast or net.is_unspecified or net.is_link_local or net.is_loopback and net.num_addresses > 1:
                    raise ValueError
                collections[net.version].append(net)
                if sum(map(len, collections.values())) > 1024:
                    raise ValueError
    except ValueError as exc:
        raise NodeInputError("CIDR 列表无效，最多 1024 个单播网段") from exc
    groups = {version: list(ipaddress.collapse_addresses(nets)) for version, nets in collections.items()}
    networks = [network for row in range(max(map(len, groups.values()))) for version in (4, 6)
                if row < len(groups[version]) for network in [groups[version][row]]]
    if not networks:
        raise NodeInputError("没有可用的 IP 网段")
    candidates = []
    for net in networks:
        exclude_edges = net.version == 4 and net.prefixlen < 31
        width = net.num_addresses - (2 if exclude_edges else 0)
        start = int(net.network_address) + (1 if exclude_edges else 0)
        digest = hashlib.sha256(str(net).encode()).digest()
        offset = int.from_bytes(digest[:16], "big") % width
        step = int.from_bytes(digest[16:], "big") % width or 1
        while gcd(step, width) != 1:
            step += 1
        candidates.append((net, start, width, offset, step))
    result = []
    for row in range(cap):
        for net, start, width, offset, step in candidates:
            if row < width:
                cls = ipaddress.IPv4Address if net.version == 4 else ipaddress.IPv6Address
                result.append(str(cls(start + (offset + row * step) % width)))
                if len(result) == cap:
                    return result
    return result


class SourceRedirect(Exception):
    pass


async def limited_get(client: httpx.AsyncClient, url: str | httpx.URL, timeout: float, limit: int = MAX_INPUT,
                      *, host: str | None = None, accept: str | None = None, allow_redirect: bool = False,
                      connect_timeout: float | None = None) -> str:
    headers = {"Accept": accept} if accept else {}
    extensions: dict[str, Any] = {}
    if host is not None:
        headers.update({"Host": f"[{host}]" if ":" in host else host, "Connection": "close"})
        extensions["sni_hostname"] = host
        pinned = httpx.URL(url).host

        async def trace(event: str, info: dict[str, Any]) -> None:
            # httpcore's HTTP CONNECT tunnel ignores sni_hostname, unlike TCP and SOCKS.
            if event == "proxy.start_tls.started":
                info["server_hostname"] = host
            if event == "http11.send_request_headers.started":
                request = info["request"]
                if request.method != b"CONNECT":
                    return
                if connect_timeout is not None:
                    # Waiting for CONNECT is part of establishing the route, not reading the file.
                    request.extensions = {**request.extensions, "timeout": {
                        **request.extensions["timeout"], "read": connect_timeout,
                    }}
                if ":" in pinned:
                    # httpcore constructs an unbracketed CONNECT authority for IPv6.
                    authority = f"[{pinned}]:443".encode("ascii")
                    request.url.target = authority
                    request.headers = [(key, authority if key.lower() == b"host" else value)
                                       for key, value in request.headers]

        extensions["trace"] = trace
    request_timeout = httpx.Timeout(timeout, connect=timeout if connect_timeout is None else connect_timeout)
    async with asyncio.timeout(timeout):
        async with client.stream("GET", url, follow_redirects=False, timeout=request_timeout,
                                 headers=headers, extensions=extensions) as response:
            if allow_redirect and response.has_redirect_location:
                raise SourceRedirect(response.headers["Location"])
            response.raise_for_status()
            chunks = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                chunks.extend(chunk)
                if len(chunks) > limit:
                    raise NodeInputError("远程来源超过大小限制")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return chunks.decode(encoding)
        except UnicodeError:
            continue
    raise NodeInputError("来源文件需使用 UTF-8 或 GB18030 编码")


async def resolve_over_https(client: httpx.AsyncClient, host: str, timeout: float) -> list[str]:
    async def lookup(endpoint: httpx.URL, record_type: str, code: int, version: int) -> list[str]:
        url = endpoint.copy_merge_params({"name": host, "type": record_type})
        body = await limited_get(client, url, timeout, 16_384, accept="application/dns-json")
        try:
            data = json.loads(body)
            if data["Status"] != 0 or data.get("TC"):
                raise ValueError
            aliases: dict[str, str] = {}
            records: dict[str, list[str]] = {}
            for row in data.get("Answer", []):
                name = row["name"].rstrip(".").lower()
                if row["type"] == 5:
                    aliases[name] = row["data"].rstrip(".").lower()
                elif row["type"] == code:
                    ip = ipaddress.ip_address(row["data"])
                    if ip.version != version:
                        raise ValueError
                    records.setdefault(name, []).append(str(ip))
            names = set()
            current = host
            while current not in names:
                names.add(current)
                current = aliases.get(current)
                if current is None:
                    break
            else:
                raise ValueError
            return [address for name, values in records.items() if name in names for address in values]
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise NodeInputError("无法读取公网 DNS 响应") from exc

    endpoints = (PUBLIC_DNS, *FALLBACK_PUBLIC_DNS) if str(PUBLIC_DNS) == DEFAULT_PUBLIC_DNS else (PUBLIC_DNS,)
    for endpoint in endpoints:
        answers = await asyncio.gather(lookup(endpoint, "A", 1, 4), lookup(endpoint, "AAAA", 28, 6), return_exceptions=True)
        addresses = list(dict.fromkeys(
            address for answer in answers if isinstance(answer, list)
            for address in answer if public_address(address)
        ))
        if addresses:
            return addresses
    raise NodeInputError("无法获取远程来源的公网地址")


def _transport_is_proxied(client: httpx.AsyncClient, url: httpx.URL) -> bool:
    getter = getattr(client, "_transport_for_url", None)
    if not callable(getter):
        return False
    transport = getter(url)
    if not isinstance(transport, httpx.AsyncHTTPTransport):
        return False
    pool = getattr(transport, "_pool", None)
    return type(pool).__name__ in {"AsyncHTTPProxy", "AsyncSOCKSProxy"}


def _is_tls_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, ssl.SSLError):
            return True
        cur = cur.__cause__ or cur.__context__
    text = str(exc).lower()
    return "ssl" in text or "tls" in text


async def public_get(client: httpx.AsyncClient, url: str, timeout: float, limit: int = MAX_INPUT,
                     *, follow_redirects: bool = True, use_proxy_host: bool = False) -> str:
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + timeout
    async with asyncio.timeout_at(deadline) as budget:
        for redirect_count in range(MAX_SOURCE_REDIRECTS + 1):
            original = httpx.URL(normalize_url(url, https_only=True))
            host = public_host(str(original))
            proxied = use_proxy_host and _transport_is_proxied(client, original)
            try:
                addresses = await resolve_public(host)
            except FakeIPResolution:
                if follow_redirects:
                    # Allow time for public DNS separately without extending the file request timeout.
                    deadline = started + 2 * timeout
                    budget.reschedule(deadline)
                addresses = await resolve_over_https(client, host, timeout)
            except OSError:
                if not proxied:
                    raise
                if follow_redirects:
                    deadline = started + 2 * timeout
                    budget.reschedule(deadline)
                addresses = await resolve_over_https(client, host, timeout)
            if proxied:
                # Hostname already passed public_host() + public DNS SSRF validation.
                # Sending the hostname to the user's proxy lets domain rules match cleanly,
                # avoids ISP DNS poisoning on raw-IP CONNECT, and reuses TLS keep-alive.
                try:
                    remaining = min(timeout, deadline - loop.time())
                    if remaining <= 0:
                        raise TimeoutError
                    return await limited_get(client, original, remaining, limit, allow_redirect=follow_redirects)
                except SourceRedirect as redirect:
                    if redirect_count == MAX_SOURCE_REDIRECTS:
                        raise NodeInputError("远程来源重定向次数过多") from None
                    location = str(redirect)
                    if any(ord(char) < 33 for char in location) or "\\" in location:
                        raise NodeInputError("远程来源重定向地址无效") from None
                    url = urljoin(str(original), location)
                    continue
            for index, address in enumerate(addresses):
                try:
                    # Connect to the checked IP while still verifying the original TLS name.
                    remaining = min(timeout, deadline - loop.time())
                    if remaining <= 0:
                        raise TimeoutError
                    connect_timeout = remaining / min(len(addresses) - index, 3)
                    return await limited_get(client, original.copy_with(host=address), remaining, limit,
                                             host=host, allow_redirect=follow_redirects, connect_timeout=connect_timeout)
                except SourceRedirect as redirect:
                    if redirect_count == MAX_SOURCE_REDIRECTS:
                        raise NodeInputError("远程来源重定向次数过多") from None
                    location = str(redirect)
                    if any(ord(char) < 33 for char in location) or "\\" in location:
                        raise NodeInputError("远程来源重定向地址无效") from None
                    url = urljoin(str(original), location)
                    break
                except (TimeoutError, httpx.TimeoutException, httpx.ConnectError, httpx.ProxyError,
                        httpx.ReadError, httpx.RemoteProtocolError):
                    if index == len(addresses) - 1:
                        raise
    raise NodeInputError("没有可用的远程地址")


public_get._supports_proxy_host = True  # type: ignore[attr-defined]


async def refresh_source(store: Store, ident: int, settings: Settings, client: httpx.AsyncClient, *,
                         watch: bool = False, use_proxy_host: bool = False,
                         restore_deleted: bool = False) -> dict[str, Any]:
    source = await store.run_async(store.get_source, ident)
    if source is None or not source["enabled"]:
        return {"status": "skipped", "reason": "source_disabled"}
    if watch and not source["remote"]:
        return {"status": "skipped", "reason": "not_remote_source"}
    cap = min(source["max_candidates"], settings.max_candidates) if source["kind"] in {"cdn", "official"} else source["max_candidates"]
    fetch_timeout = settings.source_timeout
    fetch_kwargs = {"use_proxy_host": True} if (use_proxy_host and getattr(public_get, "_supports_proxy_host", False)) else {}
    try:
        content = source["input"].strip()
        fmt = source["format"]
        digest = None
        previous = source["snapshot"]
        if source["kind"] == "official":
            urls = {"both": CF_LISTS, "ipv4": CF_LISTS[:1], "ipv6": CF_LISTS[1:]}[content]
            bodies = await asyncio.gather(*(public_get(client, url, fetch_timeout, **fetch_kwargs) for url in urls))
            content = "\n".join(bodies)
            fmt = "cidr"
        elif source["remote"]:
            content = await public_get(client, content, fetch_timeout, **fetch_kwargs)
            digest = hashlib.sha256(content.encode()).hexdigest()
            if not restore_deleted and previous and digest == previous["hash"] and (watch or previous.get("eliminated")):
                current = await store.run_async(store.source_candidates, ident, previous["ids"])
                report = {"status": "passed", "unchanged": True, "current": len(current)}
                await store.run_async(store.source_status, ident, "passed", report)
                return report
        kind = "cdn" if source["kind"] in {"cdn", "official"} else "nodes"
        if fmt == "cidr":
            nodes = [parse_one(ip, "cdn", settings.cdn_port) for ip in sample_cidrs(content, cap)]
            errors = []
        else:
            nodes, errors = parse_payload(content, fmt, kind, settings.cdn_port)
        if not nodes:
            raise NodeInputError("来源没有可导入节点，已保留上次结果")
        if watch and errors:
            raise NodeInputError(f"发现 {len(errors)} 条格式错误，保留上一次成功的清单")
        replace = not watch and settings.refresh_mode == "replace" and fmt != "cidr" and not errors
        prior_ids = []
        if watch:
            prior_ids = (await store.run_async(store.source_candidates, ident, previous["ids"]) if previous else
                         [row["id"] for row in (await store.run_async(store.list_nodes, {"source": ident}, -1))["items"]])
        result = await store.run_async(
            store.import_nodes, nodes, ident, replace,
            restore_deleted=restore_deleted,
            snapshot=digest if not watch and not previous and not errors else None, staged=watch,
        )
        report = {"status": "partial" if errors else "passed", **result, "errors": errors[:10], "truncated": 0}
        if watch:
            report.update(snapshot={"hash": digest, "ids": result["ids"]}, previous_ids=prior_ids,
                          previous=len(prior_ids), current=len(result["ids"]))
    except (NodeInputError, KeyError, LookupError) as exc:
        message = str(exc) if isinstance(exc, NodeInputError) else "来源配置已变更或不可用"
        report = {"status": "failed", "reason": "invalid_source", "message": message}
    except httpx.HTTPStatusError as exc:
        report = {"status": "failed", "reason": "http_status", "http_status": exc.response.status_code}
    except httpx.ProxyError:
        report = {"status": "failed", "reason": "proxy_error"}
    except (TimeoutError, httpx.TimeoutException):
        report = {"status": "failed", "reason": "timeout"}
    except (OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
        report = {"status": "failed", "reason": "tls_failed" if _is_tls_error(exc) else "network_error"}
    await store.run_async(
        store.source_status, ident, report["status"],
        {k: v for k, v in report.items() if k not in {"ids", "new_ids", "snapshot", "previous_ids"}},
    )
    return report
