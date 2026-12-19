import asyncio
import ipaddress
import json
import socket
import threading

import httpx
import pytest

from nodemaster.config import Settings
from nodemaster.nodes import NodeInputError
from nodemaster.quality import QualityService, quality_profile
from nodemaster.sources import normalize_url, public_get, public_host, refresh_source, resolve_public, sample_cidrs
from nodemaster.store import Store


def test_cidr_sampling_is_bounded_and_spans_families():
    nets = "192.0.2.0/24\n2001:db8::/32"
    first = sample_cidrs(nets, 8)
    assert first == sample_cidrs(nets, 8) and len(set(first)) == 8
    assert {ipaddress.ip_address(ip).version for ip in first} == {4, 6}
    assert "192.0.2.0" not in first
    assert normalize_url("https://github.com/example/project/blob/main/list.csv") == "https://raw.githubusercontent.com/example/project/main/list.csv"


async def test_configured_remote_csv_and_replace(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ident = store.add_source("CSV", "cdn", "csv", "https://github.com/demo/lists/blob/main/list.csv?token=private", 4)
    counts = []

    async def resolve(host):
        assert host == "raw.githubusercontent.com"
        return ["2606:4700::1111"]

    monkeypatch.setattr("nodemaster.sources.resolve_public", resolve)

    def handler(request):
        assert request.url.host == "2606:4700::1111" and request.url.params["token"] == "private"
        assert request.headers["Host"] == request.extensions["sni_hostname"] == "raw.githubusercontent.com"
        counts.append(1)
        values = ["192.0.2.1", "192.0.2.2"] if len(counts) == 1 else ["192.0.2.2"]
        return httpx.Response(200, text="IP 地址,下载速度\n" + "\n".join(f"{v},1" for v in values))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        settings = Settings(refresh_mode="replace")
        assert (await refresh_source(store, ident, settings, client))["added"] == 2
        assert (await refresh_source(store, ident, settings, client))["missing"] == 1
    assert "private" not in json.dumps(store.list_sources())
    assert store.list_nodes({"source": ident})["total"] == 1
    assert store.list_nodes({})["total"] == 2


@pytest.mark.parametrize("kind", ["nodes", "cdn"])
async def test_github_relay_rank_csv_imports_the_relay_column(tmp_path, monkeypatch, kind):
    store = Store(tmp_path)
    store.initialize()
    url = "https://github.com/lc69282940/CheckTurn/blob/main/rank/rank-latest.csv"
    ident = store.add_source("CheckTurn", kind, "auto", url, 32)

    async def resolve(host):
        return ["185.199.108.133"]

    monkeypatch.setattr("nodemaster.sources.resolve_public", resolve)

    def handler(request):
        assert request.headers["Host"] == "raw.githubusercontent.com"
        assert request.url.path == "/lc69282940/CheckTurn/main/rank/rank-latest.csv"
        return httpx.Response(200, text='\ufeff中继,出口IP,延迟秒,带宽MB/s,是否家宽,国家,城市,运营商\r\n'
                              'turn://192.0.2.2:3478,192.0.2.1,0.025,2.5,是,PY,Asunción,"ISP, Inc."\r\n')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await refresh_source(store, ident, Settings(), client)
    assert report["status"] == "passed" and report["added"] == 1
    node = store.get_node(report["ids"][0])
    assert (node.protocol, node.host, node.port, node.config) == ("turn", "192.0.2.2", 3478, {})
    assert "192.0.2.1" in node.notes and "PY" in node.notes and "2.5" in node.notes


@pytest.mark.parametrize("hostname", ["raw.githubusercontent.com", "bestcf.pages.dev", "api.soso.sryze.cc"])
async def test_fake_ip_source_uses_authenticated_public_dns_and_pins_alternate_addresses(monkeypatch, hostname):
    async def addresses(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.1.198", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", addresses)
    attempts = []

    def handler(request):
        if request.url.host == "cloudflare-dns.com":
            assert request.url.params["name"] == hostname
            assert request.headers["Accept"] == "application/dns-json"
            answer = [{"name": hostname + ".", "type": 5, "data": "cdn.example.com."}]
            if request.url.params["type"] == "A":
                answer += [{"name": "cdn.example.com.", "type": 1, "data": address}
                           for address in ("185.199.108.133", "185.199.109.133")]
            else:
                assert request.url.params["type"] == "AAAA"
                answer += [{"name": "cdn.example.com.", "type": 28, "data": "2606:4700::1111"}]
            return httpx.Response(200, json={"Status": 0, "Answer": answer})
        attempts.append(request.url.host)
        assert request.headers["Host"] == request.extensions["sni_hostname"] == hostname
        if request.url.host != "2606:4700::1111":
            assert 0 < request.extensions["timeout"]["connect"] < request.extensions["timeout"]["read"]
            raise httpx.ConnectTimeout("simulated connection timeout")
        return httpx.Response(200, text="192.0.2.2:443#示例\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await public_get(client, f"https://{hostname}/nodes.txt", 5) == "192.0.2.2:443#示例\n"
    assert attempts == ["185.199.108.133", "185.199.109.133", "2606:4700::1111"]


async def test_fake_ip_source_uses_public_a_when_aaaa_alias_is_nonpublic(monkeypatch):
    async def addresses(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.19.1.10", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", addresses)

    def handler(request):
        if request.url.host == "cloudflare-dns.com":
            record = (1, "185.199.108.133") if request.url.params["type"] == "A" else (28, "::ffff:127.0.0.1")
            return httpx.Response(200, json={"Status": 0, "Answer": [
                {"name": "sources.example.", "type": 5, "data": "alias.example."},
                {"name": "alias.example.", "type": record[0], "data": record[1]},
            ]})
        assert request.url.host == "185.199.108.133"
        assert request.headers["Host"] == "sources.example"
        return httpx.Response(200, text="192.0.2.1:443\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await public_get(client, "https://sources.example/nodes.txt", 5) == "192.0.2.1:443\n"


async def test_fake_ip_source_keeps_download_budget_after_public_dns(monkeypatch):
    async def addresses(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.19.1.10", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", addresses)

    async def handler(request):
        await asyncio.sleep(0.32)
        if request.url.host == "cloudflare-dns.com":
            answer = [{"name": "source.example.", "type": 1, "data": "185.199.108.133"}]
            return httpx.Response(200, json={"Status": 0, "Answer": answer if request.url.params["type"] == "A" else []})
        assert request.url.host == "185.199.108.133"
        return httpx.Response(200, text="192.0.2.2:443\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await public_get(client, "https://source.example/nodes.txt", 0.5) == "192.0.2.2:443\n"


@pytest.mark.parametrize("destination", ["https://redirect.example/finish.txt", "https://127.0.1.2/finish.txt"])
async def test_remote_redirect_is_resolved_and_pinned_again(monkeypatch, destination):
    checked = []

    async def resolve(host):
        checked.append(host)
        return ["1.1.1.1" if host == "source.example" else "8.8.8.8"]

    monkeypatch.setattr("nodemaster.sources.resolve_public", resolve)

    def handler(request):
        if request.url.path == "/start.txt":
            assert request.url.host == "1.1.1.1" and request.headers["Host"] == "source.example"
            return httpx.Response(302, headers={"Location": destination})
        assert request.url.host == "8.8.8.8" and request.headers["Host"] == "redirect.example"
        return httpx.Response(200, text="node.example:443\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        if "127.0.1.2" in destination:
            with pytest.raises(NodeInputError, match="公网"):
                await public_get(client, "https://source.example/start.txt", 5)
            assert checked == ["source.example"]
        else:
            assert await public_get(client, "https://source.example/start.txt", 5) == "node.example:443\n"
            assert checked == ["source.example", "redirect.example"]


@pytest.mark.parametrize("address", ["185.199.108.133", "2606:4700::1111"])
async def test_http_connect_pins_address_but_tls_still_checks_original_host(monkeypatch, address):
    import httpcore

    class Tunnel(httpcore.AsyncMockStream):
        async def read(self, max_bytes, timeout=None):
            read_timeouts.append(timeout)
            return await super().read(max_bytes, timeout)

        async def write(self, buffer, timeout=None):
            writes.append(buffer)

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.check_hostname
            assert server_hostname == "source.example"
            return self

    class Network(httpcore.AsyncMockBackend):
        async def connect_tcp(self, host, port, **kwargs):
            assert (host, port) == ("127.0.0.1", 7897)
            return Tunnel([b"HTTP/1.1 200 Connection Established\r\n\r\n",
                           b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\ncontent"])

    async def resolve(host):
        return [address, "1.1.1.1"]

    monkeypatch.setattr("nodemaster.sources.resolve_public", resolve)
    writes = []
    read_timeouts = []
    transport = httpx.AsyncHTTPTransport(proxy="http://127.0.0.1:7897")
    transport._pool._network_backend = Network([])
    async with httpx.AsyncClient(transport=transport) as client:
        assert await public_get(client, "https://source.example/list.txt", 5) == "content"
    authority = f"[{address}]:443" if ":" in address else f"{address}:443"
    assert writes[0].startswith(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n".encode())
    assert any(write.startswith(b"GET /list.txt HTTP/1.1\r\nHost: source.example\r\n") for write in writes[1:])
    assert 0 < read_timeouts[0] <= 2.5 < read_timeouts[1] <= 5


async def test_official_cidr_refresh_uses_both_lists_without_marking_unsampled_absent(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ident = store.add_source("Cloudflare", "official", "cidr", "both", 8)
    calls = []

    async def request_list(client, url, timeout):
        calls.append(url)
        return "192.0.2.0/25" if url.endswith("ips-v4") else "2001:db8::/64"

    monkeypatch.setattr("nodemaster.sources.public_get", request_list)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request"))) as client:
        assert (await refresh_source(store, ident, Settings(refresh_mode="replace", max_candidates=8), client))["added"] == 8
        report = await refresh_source(store, ident, Settings(refresh_mode="replace", max_candidates=2), client)
    assert calls == ["https://www.cloudflare.com/ips-v4", "https://www.cloudflare.com/ips-v6"] * 2
    assert report["missing"] == 0
    rows = store.list_nodes({"source": ident})["items"]
    assert len(rows) == 8 and {ipaddress.ip_address(row["host"]).version for row in rows} == {4, 6}


async def test_remote_plain_list_is_not_cut_to_legacy_source_limit(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    url = "https://bestcf.pages.dev/domain/all.txt"
    ident = store.add_source("BestCF", "cdn", "auto", url, 1)

    async def request_list(client, target, timeout):
        assert target == url
        return "162.159.198.1:8443#导航\n" + "\n".join(f"cdn-{index}.example.com:443#候选 {index}" for index in range(48))

    monkeypatch.setattr("nodemaster.sources.public_get", request_list)
    async with httpx.AsyncClient() as client:
        report = await refresh_source(store, ident, Settings(max_candidates=1), client)
    assert (report["status"], report["added"], report["truncated"]) == ("passed", 49, 0)
    assert store.list_nodes({"source": ident})["total"] == 49


async def test_refresh_source_runs_store_operations_off_event_loop(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    no_snapshot = store.add_source("Watch without snapshot", "cdn", "txt",
                                   "https://list.example/no-snapshot.txt", 4)
    with_snapshot = store.add_source("Watch with snapshot", "cdn", "txt",
                                    "https://list.example/snapshot.txt", 4)
    loop_thread = threading.get_ident()
    observed = []

    for name in ("get_source", "source_candidates", "list_nodes", "import_nodes", "source_status"):
        original = getattr(store, name)

        def check_thread(*args, _name=name, _original=original, **kwargs):
            assert threading.get_ident() != loop_thread
            observed.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(store, name, check_thread)

    async def request_list(client, url, timeout):
        return "192.0.2.1:443\n"

    monkeypatch.setattr("nodemaster.sources.public_get", request_list)
    async with httpx.AsyncClient() as client:
        first = await refresh_source(store, no_snapshot, Settings(), client, watch=True)
        await refresh_source(store, with_snapshot, Settings(), client)
        unchanged = await refresh_source(store, with_snapshot, Settings(), client, watch=True)

    assert first["status"] == "passed"
    assert unchanged["unchanged"] is True
    assert {"get_source", "source_candidates", "list_nodes", "import_nodes", "source_status"} <= set(observed)


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.1", "::ffff:127.0.0.1", "fe80::1", "224.0.0.1"])
def test_remote_sources_require_public_addresses(address):
    host = f"[{address}]" if ":" in address else address
    with pytest.raises(NodeInputError):
        public_host(f"https://{host}/list.txt")


async def test_remote_resolution_rejects_mixed_public_and_private(tmp_path, monkeypatch):
    async def addresses(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
                for address in ("1.1.1.1", "127.0.0.1")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", addresses)
    with pytest.raises(NodeInputError):
        await resolve_public("source.example")
    store = Store(tmp_path)
    store.initialize()
    source = store.add_source("远程", "cdn", "txt", "https://source.example/list.txt", 4)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("不应发起请求"))) as client:
        assert (await refresh_source(store, source, Settings(), client))["status"] == "failed"


async def test_provider_cache_and_reputation_details(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "hidden", "abuseipdb_key": "also-hidden"})
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "ipinfo.io":
            assert request.headers["Authorization"] == "Bearer hidden"
            return httpx.Response(200, json={"ip": "8.8.8.8", "city": "Mountain View", "org": "AS15169 Google LLC",
                                            "privacy": {"vpn": False, "proxy": True, "hosting": True}})
        assert request.headers["Key"] == "also-hidden"
        return httpx.Response(200, json={"data": {"ipAddress": "8.8.8.8", "abuseConfidenceScore": 35,
                                                  "isTor": False, "totalReports": 2}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = QualityService(store, Settings(retries=0, quality_dbip_enabled=False), client)
        assert (await service.check("8.8.8.8"))["calls"] == 2
        assert (await service.check("8.8.8.8"))["calls"] == 0
    assert calls == ["ipinfo.io", "api.abuseipdb.com"]
    profile = quality_profile(store.quality("8.8.8.8"))
    assert profile["score"] < 100 and profile["facts"]["proxy"]["ipinfo"] is True
    assert profile["facts"]["asn"]["ipinfo"] == "AS15169"
    assert "also-hidden" not in json.dumps(profile)


async def test_rate_limit_and_local_ip_skip(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"abuseipdb_key": "k"})
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": "PRIVATE"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = QualityService(store, Settings(retries=2, quality_dbip_enabled=False), client)
        assert (await service.check("8.8.8.8"))["status"] == "failed"
        assert (await service.check("1.1.1.1"))["calls"] == 0
        assert (await service.check("127.0.0.1"))["status"] == "non_public_ip"
    assert len(calls) == 1
    assert store.quality("8.8.8.8")[0]["status"] == "rate_limited"
    assert "PRIVATE" not in json.dumps(store.quality("8.8.8.8"))
async def test_public_quality_providers_are_opt_in_and_preserve_source_results(tmp_path):
    store = Store(tmp_path)
    store.initialize()

    def respond(request):
        assert "Authorization" not in request.headers and "Key" not in request.headers
        if request.url.host == "api.ipapi.is":
            assert request.url.params["q"] == "8.8.8.8"
            return httpx.Response(200, json={"ip": "8.8.8.8", "is_datacenter": True,
                "asn": {"asn": 15169, "org": "Google LLC"}, "location": {"country_code": "US"}})
        assert request.url.host == "ipwho.is" and request.url.path == "/8.8.8.8"
        return httpx.Response(200, json={"ip": "8.8.8.8", "success": True, "country_code": "US",
            "connection": {"asn": 15169, "org": "Google LLC", "isp": "Google LLC"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert (await QualityService(store, Settings(quality_dbip_enabled=False), client).check("8.8.8.8"))["calls"] == 0
        settings = Settings(quality_ipapi_enabled=True, quality_ipwhois_enabled=True, quality_dbip_enabled=False)
        service = QualityService(store, settings, client)
        result = await service.check("8.8.8.8")
        assert result["providers"] == {"ipapi": "passed", "ipwhois": "passed"}
        assert result["profile"]["facts"]["asn"] == {"ipapi": "AS15169", "ipwhois": "AS15169"}
        assert result["profile"]["facts"]["datacenter"] == {"ipapi": True}
        assert result["profile"]["score"] is None
        assert (await service.check("8.8.8.8"))["calls"] == 0


async def test_location_fallback_caches_a_country_when_dbip_has_none(tmp_path):
    store = Store(tmp_path)
    store.initialize()

    def respond(request):
        if request.url.host == 'api.db-ip.com':
            return httpx.Response(200, json={'ipAddress': '8.8.8.8', 'countryCode': '  '})
        assert request.url.host == 'ipwho.is'
        return httpx.Response(200, json={'ip': '8.8.8.8', 'success': True, 'country_code': 'us', 'city': 'Mountain View'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = QualityService(store, Settings(), client)
        result = await service.check('8.8.8.8')
        assert result['profile']['location'] == {'country': 'US', 'region': None, 'city': 'Mountain View', 'provider': 'ipwhois'}
        assert result['providers'] == {'dbip': 'no_location', 'ipwhois': 'passed'}
        assert (await service.check('8.8.8.8'))['calls'] == 0


async def test_ipapi_key_exposes_network_type_after_location_only_response(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    looked_up = []

    def respond(request):
        assert 'key' not in request.url.params
        key = json.loads(request.content)['key'] if request.method == 'POST' else None
        looked_up.append(key)
        data = {'ip': '8.8.8.8', 'country': 'US', 'asn': 'AS15169', 'company': 'Example'}
        if key:
            data['company'] = {'name': 'Example', 'type': 'education'}
        return httpx.Response(200, json=data)

    settings = Settings(quality_ipapi_enabled=True, quality_dbip_enabled=False, quality_interval_seconds=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = QualityService(store, settings, client)
        first = await service.check('8.8.8.8')
        assert first['profile']['ip_type'] == 'unknown'
        service.keys['ipapi'] = 'fixture-key'
        updated = await service.check('8.8.8.8', force=True)
        assert updated['profile']['ip_type'] == 'education'
    assert looked_up == [None, 'fixture-key']
    assert 'fixture-key' not in json.dumps(store.quality('8.8.8.8'))


async def test_limited_get_falls_back_to_gb18030_decoding():
    from nodemaster import sources

    payload = "192.0.2.1:443#中文节点\n".encode("gb18030")

    def respond(request):
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        text = await sources.limited_get(client, httpx.URL("https://example.test/list.txt"), 5.0, 65536)
    assert "中文节点" in text


async def test_public_get_guards_against_non_positive_remaining_timeout(monkeypatch):
    from nodemaster import sources

    monkeypatch.setattr(sources, "resolve_public", lambda host: asyncio.sleep(0, result=["93.184.216.34", "93.184.216.35"]))

    async def slow_then_check(client, url, timeout, limit, **kwargs):
        assert timeout > 0
        assert kwargs.get("connect_timeout", 1) > 0
        await asyncio.sleep(0.06)
        raise TimeoutError("first address timed out")

    monkeypatch.setattr(sources, "limited_get", slow_then_check)
    async with httpx.AsyncClient() as client:
        with pytest.raises(TimeoutError):
            await sources.public_get(client, "https://example.test/nodes.txt", 0.05)


async def test_quality_service_rejects_oversized_response_and_offloads_offline_geo(tmp_path):
    import threading

    store = Store(tmp_path)
    store.initialize()
    event_loop_tid = threading.get_ident()
    geo_tids = []

    def respond(request):
        return httpx.Response(200, content=b"{" + b" " * (1024 * 1024 + 32) + b"}")

    settings = Settings(quality_ipapi_enabled=True, quality_dbip_enabled=False, quality_location_fallback=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = QualityService(store, settings, client)
        orig_lookup = service.offline_geo.lookup

        def tracked_lookup(ip):
            geo_tids.append(threading.get_ident())
            return orig_lookup(ip)

        service.offline_geo.lookup = tracked_lookup
        res = await service.check("8.8.8.8")
        assert geo_tids and geo_tids[0] != event_loop_tid
        assert res["providers"]["ipapi"] == "invalid_data"
