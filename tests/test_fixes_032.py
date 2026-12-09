import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from nodemaster import __version__
from nodemaster.api import create_app
from nodemaster.config import Settings
from nodemaster.jobs import fast_settings, preflight_cdn_path
from nodemaster.network_info import EDGE_CITIES
from nodemaster.nodes import PROTOCOLS, NodeInputError, parse_one
from nodemaster.probes import detect
from nodemaster.quality import QualityService
from nodemaster.store import Store
from nodemaster.turn_tcp import clear_tcp_target_cache, resolve_tcp_target


async def test_cdn_tls_timeout_is_failed_with_tls_timeout_code():
    async def silent_tcp(reader, writer):
        try:
            await asyncio.sleep(1.0)
        finally:
            writer.close()

    async with await asyncio.start_server(silent_tcp, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        result = await detect(node, Settings(attempts=1, retries=0, connect_timeout=0.15, request_timeout=0.3))
    assert result["status"] == "failed"
    sample = result["data"]["samples"][0]
    assert sample["error"] == "tls_timeout"
    assert sample["endpoint_reachable"] is False


async def test_cdn_direct_probe_ignores_http_proxy_env(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)

    async def http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()

    async with await asyncio.start_server(http, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        res = await detect(node, Settings(attempts=1, retries=0, cdn_scheme="http", cdn_direct_probe=True,
                                          connect_timeout=1.0, request_timeout=1.0))
    assert res["status"] == "passed"


async def test_custom_worker_domain_extracts_cf_ray(tmp_path):
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "worker.myedge.example")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(hours=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("worker.myedge.example")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    crt, pem = tmp_path / "server.crt", tmp_path / "server.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(crt, pem)
    client_ssl = ssl.create_default_context(cafile=str(crt))

    async def handler(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nCF-Ray: 0123456789abcdef-ICN\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()

    async with await asyncio.start_server(handler, "127.0.0.1", 0, ssl=server_ssl) as server:
        port = server.sockets[0].getsockname()[1]
        node = parse_one(f"127.0.0.1:{port}", "cdn")
        res = await detect(node, Settings(attempts=1, retries=0, cdn_domain="worker.myedge.example"),
                           ssl_context=client_ssl)
    assert res["status"] == "passed"
    assert res["data"]["samples"][0]["cdn_colo"] == "ICN"
    assert EDGE_CITIES["AKX"] == ("KZ", "阿克托别")
    assert EDGE_CITIES["TLL"] == ("EE", "塔林")


def test_fast_settings_preserves_timeouts_and_preflight_rewrites_cf_path():
    base = Settings(connect_timeout=4.0, request_timeout=8.0, probe_timeout=25.0, download_bytes=1_048_576, attempts=3, retries=2)
    fast = fast_settings(base)
    assert fast.attempts == 1
    assert fast.retries == 0
    assert fast.connect_timeout == 4.0
    assert fast.request_timeout == 8.0
    assert fast.probe_timeout == 25.0
    assert fast.download_bytes == 65_536
    assert preflight_cdn_path("speed.cloudflare.com", "/__down?bytes=262144") == "/__down?bytes=1"
    assert preflight_cdn_path("worker.example.com", "/__down?bytes=262144") == "/__down?bytes=262144"


async def test_turn_doh_singleflight_and_ttl_cache(monkeypatch):
    clear_tcp_target_cache()
    calls = 0

    async def fake_getaddrinfo(self, host, port, **kwargs):
        return [(2, 1, 6, "", ("198.18.0.99", port))]

    async def fake_doh(client, host, timeout):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return ["142.250.190.78"]

    monkeypatch.setattr(asyncio.AbstractEventLoop, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr("nodemaster.turn_tcp.resolve_over_https", fake_doh)

    rows = [{} for _ in range(12)]
    results = await asyncio.gather(*(resolve_tcp_target("www.gstatic.com", 80, 1.5, row) for row in rows))
    assert calls == 1
    assert all(r == ["142.250.190.78"] for r in results)
    # Second sequential call uses TTL cache
    row_cached: dict = {}
    assert await resolve_tcp_target("www.gstatic.com", 80, 1.5, row_cached) == ["142.250.190.78"]
    assert calls == 1
    clear_tcp_target_cache()


async def test_turn_doh_failure_records_detail_and_does_not_retry(monkeypatch):
    clear_tcp_target_cache()
    calls = 0

    async def fake_getaddrinfo(self, host, port, **kwargs):
        return [(2, 1, 6, "", ("198.18.0.50", port))] if host == "target.example" else [(2, 1, 6, "", ("203.0.113.9", port))]

    async def fail_doh(client, host, timeout):
        nonlocal calls
        calls += 1
        raise TimeoutError

    monkeypatch.setattr(asyncio.AbstractEventLoop, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr("nodemaster.turn_tcp.resolve_over_https", fail_doh)

    node = parse_one("turn://203.0.113.9:3478?transport=tcp")
    res = await detect(node, Settings(attempts=1, retries=2, retry_delay=0, connect_timeout=0.2,
                                      relay_mode="tcp", relay_tcp_host="target.example"), "full")
    assert calls == 1
    assert res["status"] == "failed"
    assert res["data"]["samples"][0]["error"] == "relay_peer_dns_failed"
    assert res["data"]["samples"][0]["peer_dns_detail"] == "timeout"
    clear_tcp_target_cache()


async def test_quality_cooldown_resets_counter_and_offline_does_not_mask_total_failure(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "fixture-key"})
    settings = Settings(quality_timeout=0.05, quality_dbip_enabled=False,
                        quality_location_fallback=False, quality_interval_seconds=1)

    async def slow_handler(_request):
        await asyncio.sleep(0.15)
        return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
        service = QualityService(store, settings, client)
        service.offline_geo.lookup = lambda ip: {"ip": ip, "country": "US", "asn": "AS15169"}
        for ip in ("8.8.8.8", "1.1.1.1", "9.9.9.9"):
            service.next_request["ipinfo"] = 0
            res = await service.check(ip, force=True, manual=True)
            assert res["providers"]["offline"] == "cached"
            assert res["providers"]["ipinfo"] == "timeout"
            assert res["status"] == "failed"
        assert service.consecutive_timeouts["ipinfo"] == 0
        # Simulate cooldown expired: a single timeout must NOT immediately re-enter cooldown
        service.cooldown["ipinfo"] = 0
        service.next_request["ipinfo"] = 0
        res_after = await service.check("4.2.2.2", force=True, manual=True)
        assert res_after["providers"]["ipinfo"] == "timeout"
        assert service.consecutive_timeouts["ipinfo"] == 1
        assert service.cooldown["ipinfo"] == 0


def test_metadata_appends_tags_and_delete_clears_source_presence(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    src_id = store.add_source("s1", "cdn", "txt", "1.1.1.1:443", 10)
    node_id = store.import_nodes([parse_one({"protocol": "cdn", "host": "1.1.1.1", "port": 443, "tags": ["alpha"]})], src_id)["ids"][0]
    store.node_action([node_id], "metadata", ["beta", "alpha"], "note-1")
    node = store.get_node(node_id)
    assert node is not None and node.tags == ["alpha", "beta"] and node.notes == "note-1"
    store.node_action([node_id], "delete", [])
    with store.connect() as db:
        present = db.execute("SELECT present FROM node_sources WHERE node_id=? AND source_id=?", (node_id, src_id)).fetchone()[0]
    assert present == 0


def test_backup_pruning_and_maintenance_cleanup(tmp_path):
    app = create_app(tmp_path)
    store = app.state.store
    store.set_settings({"app": Settings(backup_keep_count=3, history_retention_days=10).model_dump()})
    bdir = tmp_path / "backups"
    bdir.mkdir(exist_ok=True)
    for i in range(6):
        (bdir / f"20260101T00000{i}000000.sqlite3").write_bytes(b"x" * 1024)
    store.backup()
    assert len(list(bdir.glob("*.sqlite3"))) == 3

    old_ts = (datetime.now(UTC) - timedelta(days=40)).isoformat(timespec="milliseconds")
    nid = store.import_nodes([parse_one("1.1.1.1:443", "cdn")])["ids"][0]
    tid = store.create_task("detect", {})
    with store.connect(write=True) as db:
        db.execute("UPDATE tasks SET state='completed' WHERE id=?", (tid,))
        db.execute("INSERT INTO task_events(task_id,time,event,data) VALUES(?,?,?,?)", (tid, old_ts, "progress", "{}"))
        db.execute("INSERT INTO results(node_id,task_id,scope,level,status,data,tested) VALUES(?,?,?,?,?,?,?)",
                   (nid, tid, "cdn:x", "http", "failed", "{}", old_ts))
        db.execute("UPDATE nodes SET deleted=? WHERE id=?", (old_ts, nid))
        db.execute("INSERT INTO quality_checks(ip,provider,checked,status,data,raw) VALUES(?,?,?,?,?,?)",
                   ("1.1.1.1", "ipinfo", old_ts, "timeout", "{}", "{}"))
    with TestClient(app) as client:
        st = client.get("/api/maintenance/status").raise_for_status().json()
        assert st["backup_count"] == 3
        cleaned = client.post("/api/maintenance/cleanup").raise_for_status().json()
        assert cleaned["quality_deleted"] >= 1
        assert cleaned["results_deleted"] == 1
        assert cleaned["events_deleted"] == 1


def test_removed_protocols_apis_and_proxy_url_validation(tmp_path):
    assert PROTOCOLS == ("cdn", "turn", "turns", "stun")
    for uri in ("ss://YWVzLTI1Ni1nY206cGFzcw@example.org:443", "vless://uuid@example.org:443",
                "trojan://pass@example.org:443", "socks5://example.org:1080"):
        with pytest.raises(NodeInputError):
            parse_one(uri, "nodes")
    with pytest.raises(ValidationError):
        Settings(quality_proxy_url="ftp://127.0.0.1:7897")
    with pytest.raises(ValidationError):
        Settings(update_policy="mark")  # type: ignore[arg-type]
    assert Settings(quality_proxy_url=" http://127.0.0.1:7897 ").quality_proxy_url == "http://127.0.0.1:7897"

    with TestClient(create_app(tmp_path)) as client:
        assert client.post("/api/nodes/addresses", json={"filters": {}}).status_code in {404, 405}
        assert client.post("/api/ip-quality/1.1.1.1").status_code in {404, 405}
        assert client.get("/api/tasks/1/events").status_code == 404
        assert client.get("/api/history/changes").status_code == 404
        assert client.get("/api/nodes?workspace=other").status_code == 422
        assert client.post("/api/export", json={"format": "clash"}).status_code == 422
        summary = client.get("/api/summary").raise_for_status().json()
        assert "network_status" in summary and summary["network_status"]["latency_metric"] == "ttfb"
        # Region latency limits accept > 1000 chars up to 2048
        long_rules = ", ".join(f"{chr(65 + i // 26)}{chr(65 + i % 26)}:120" for i in range(180))
        assert len(long_rules) > 1000
        assert client.get("/api/nodes", params={"region_latency_limits": long_rules}).status_code == 200


async def test_proxy_hotswap_waits_for_inflight_quality_and_source_refresh(tmp_path, monkeypatch):
    import nodemaster.api as api_mod

    app = create_app(tmp_path)
    started_q, release_q = asyncio.Event(), asyncio.Event()
    started_s, release_s = asyncio.Event(), asyncio.Event()

    async with app.router.lifespan_context(app):
        old_q = app.state.http
        old_s = app.state.source_http

        async def fake_q_get(url, **kwargs):
            started_q.set()
            await release_q.wait()
            assert not old_q.is_closed
            return httpx.Response(
                200,
                json={"ipAddress": "1.1.1.1", "countryCode": "US"},
                request=httpx.Request("GET", url),
            )

        async def fake_refresh_source(store, source_id, cfg, client, **kwargs):
            assert client is old_s
            started_s.set()
            await release_s.wait()
            assert not client.is_closed
            return {"added": 0, "duplicates": 0, "restored": 0, "excluded": 0, "status": "ok"}

        monkeypatch.setattr(old_q, "get", fake_q_get)
        monkeypatch.setattr(api_mod, "refresh_source", fake_refresh_source)

        q_task = asyncio.create_task(app.state.manager.quality("1.1.1.1", force=True, manual=True))
        s_task = asyncio.create_task(app.state.manager.source_refresh(1))
        await asyncio.wait_for(asyncio.gather(started_q.wait(), started_s.wait()), timeout=2.0)

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            resp = await client.put(
                "/api/settings",
                json={**Settings().model_dump(), "quality_proxy_url": "http://127.0.0.1:7897"},
            )
            assert resp.status_code == 200

        assert app.state.http is not old_q
        assert app.state.source_http is not old_s
        assert not old_q.is_closed
        assert not old_s.is_closed

        release_q.set()
        q_res = await asyncio.wait_for(q_task, timeout=2.0)
        assert q_res["status"] == "passed"
        assert not old_q.is_closed
        assert not old_s.is_closed

        release_s.set()
        s_res = await asyncio.wait_for(s_task, timeout=2.0)
        assert s_res["status"] == "ok"
        assert old_q.is_closed
        assert old_s.is_closed


async def test_doh_fallback_runs_when_primary_times_out(monkeypatch):
    import socket as socket_mod
    import nodemaster.sources as sources_mod

    clear_tcp_target_cache()
    seen_budgets: dict[str, float] = {}

    async def fake_getaddrinfo(host, port, **kwargs):
        return [(socket_mod.AF_INET, socket_mod.SOCK_STREAM, 6, "", ("198.18.0.5", port))]

    async def fake_limited_get(client, url, timeout, limit=16384, **kwargs):
        host = httpx.URL(url).host
        seen_budgets.setdefault(host, timeout)
        if host == "cloudflare-dns.com":
            async with asyncio.timeout(timeout):
                await asyncio.sleep(timeout + 1.0)
        if host == "dns.google":
            return '{"Status":0,"Answer":[{"name":"example.com.","type":1,"data":"93.184.216.34"}]}'
        raise AssertionError(f"unexpected fallback host: {host}")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(sources_mod, "limited_get", fake_limited_get)
    row: dict[str, object] = {}
    addrs = await asyncio.wait_for(resolve_tcp_target("example.com", 80, 0.45, row), timeout=1.5)
    assert addrs == ["93.184.216.34"]
    assert row["peer_dns_source"] == "doh"
    assert seen_budgets["cloudflare-dns.com"] == pytest.approx(0.15, abs=0.01)
    assert seen_budgets["dns.google"] == pytest.approx(0.15, abs=0.01)


def test_metadata_tag_append_preserves_existing_at_limit(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    existing = [f"tag-{i:02d}" for i in range(30)]
    nid = store.import_nodes([parse_one({"protocol": "cdn", "host": "1.1.1.1", "port": 443, "tags": existing})])["ids"][0]
    store.node_action([nid], "metadata", ["aaa-new", "tag-05"])
    node = store.get_node(nid)
    assert node is not None and node.tags == sorted(existing)


def test_legacy_update_policy_mark_migrates_on_read(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": {**Settings().model_dump(), "update_policy": "mark"}})
    assert store.get_setting("app")["update_policy"] == "keep"
    with TestClient(create_app(tmp_path)) as client:
        data = client.get("/api/settings").raise_for_status().json()
        assert data["update_policy"] == "keep"
        bad = client.put("/api/settings", json={**Settings().model_dump(), "update_policy": "mark"})
        assert bad.status_code == 422


def test_github_url_normalization_and_pasted_wrappers():
    from nodemaster.sources import normalize_url, pasted_source_url

    assert pasted_source_url(" <https://github.com/a/b/blob/main/list.txt> ") == "https://github.com/a/b/blob/main/list.txt"
    assert pasted_source_url("`https://raw.githubusercontent.com/a/b/main/ips`") == "https://raw.githubusercontent.com/a/b/main/ips"
    assert normalize_url("https://www.github.com/a/b/blob/refs/heads/main/list.txt?raw=true&token=sec") == (
        "https://raw.githubusercontent.com/a/b/refs/heads/main/list.txt?token=sec"
    )
    assert normalize_url("https://github.com/a/b/raw/main/list.csv?plain=1") == (
        "https://raw.githubusercontent.com/a/b/main/list.csv"
    )
    assert normalize_url("https://raw.github.com/a/b/main/list.txt") == (
        "https://raw.githubusercontent.com/a/b/main/list.txt"
    )
    with pytest.raises(NodeInputError, match="目录"):
        normalize_url("https://github.com/a/b/tree/main/rank")
    with pytest.raises(NodeInputError, match="仓库主页"):
        normalize_url("https://github.com/a/b")


async def test_public_get_uses_proxy_hostname_after_ssrf_check_and_validates_redirects(monkeypatch):
    import httpcore
    from nodemaster.sources import public_get

    writes: list[bytes] = []

    class Tunnel(httpcore.AsyncMockStream):
        async def write(self, buffer, timeout=None):
            writes.append(buffer)

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.check_hostname
            assert server_hostname == "raw.githubusercontent.com"
            return self

    class Network(httpcore.AsyncMockBackend):
        async def connect_tcp(self, host, port, **kwargs):
            assert (host, port) == ("127.0.0.1", 7897)
            return Tunnel([
                b"HTTP/1.1 200 Connection Established\r\n\r\n",
                b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n1.1.1.1:443\n",
            ])

    async def fake_resolve(host):
        return ["127.0.0.1"] if host == "evil.example" else ["185.199.108.133"]

    monkeypatch.setattr("nodemaster.sources.resolve_public", fake_resolve)
    transport = httpx.AsyncHTTPTransport(proxy="http://127.0.0.1:7897")
    transport._pool._network_backend = Network([])
    async with httpx.AsyncClient(transport=transport) as client:
        body = await public_get(client, "https://raw.githubusercontent.com/o/r/main/a.txt", 15, use_proxy_host=True)
        assert body == "1.1.1.1:443\n"
        assert writes[0].startswith(b"CONNECT raw.githubusercontent.com:443 HTTP/1.1\r\n")

    # Even with use_proxy_host=True, non-public DNS answers must still be blocked before CONNECT.
    async def reject_private(host):
        raise NodeInputError("远程地址解析到非公网地址")

    monkeypatch.setattr("nodemaster.sources.resolve_public", reject_private)
    writes.clear()
    transport2 = httpx.AsyncHTTPTransport(proxy="http://127.0.0.1:7897")
    transport2._pool._network_backend = Network([])
    async with httpx.AsyncClient(transport=transport2) as client:
        with pytest.raises(NodeInputError, match="非公网"):
            await public_get(client, "https://evil.example/a.txt", 15, use_proxy_host=True)
    assert writes == []


async def test_refresh_source_uses_dedicated_source_timeout(tmp_path, monkeypatch):
    from nodemaster.sources import refresh_source

    store = Store(tmp_path)
    store.initialize()
    sid = store.add_source("gh", "cdn", "txt", "https://raw.githubusercontent.com/o/r/main/ips.txt", 10)
    seen: list[float] = []

    async def fake_public_get(client, url, timeout, limit=2_097_152):
        seen.append(timeout)
        return "1.1.1.1:443\n"

    monkeypatch.setattr("nodemaster.sources.public_get", fake_public_get)
    async with httpx.AsyncClient() as client:
        rep = await refresh_source(store, sid, Settings(request_timeout=2.0, source_timeout=18.0), client, use_proxy_host=True)
    assert rep["status"] == "passed" and rep["added"] == 1
    assert seen == [18.0]


async def test_probe_proxy_error_classified_and_turn_udp_honors_direct_probe(monkeypatch):
    from nodemaster.probe_proxy import ProbeProxyError
    from nodemaster.probes import classify

    assert classify(ProbeProxyError("udp_proxy_required")) == "udp_proxy_required"
    assert classify(ProbeProxyError("proxy_connect_rejected")) == "proxy_connect_rejected"

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.delenv("NODEMASTER_UDP_PROXY", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    node = parse_one("turn://192.0.2.50:3478", "nodes")
    res_proxied = await detect(node, Settings(attempts=1, retries=2, cdn_direct_probe=False, connect_timeout=0.2, request_timeout=0.2), "standard")
    assert res_proxied["status"] == "failed"
    assert res_proxied["data"]["samples"][0]["error"] == "udp_proxy_required"
    assert res_proxied["data"]["trials"] == []  # non-retryable

    called_direct = False

    async def fake_dgram(factory, remote_addr=None, family=0, **kwargs):
        nonlocal called_direct
        called_direct = True
        raise TimeoutError

    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", fake_dgram)
    res_direct = await detect(node, Settings(attempts=1, retries=0, cdn_direct_probe=True, connect_timeout=0.2, request_timeout=0.2), "standard")
    assert called_direct is True
    assert res_direct["data"]["samples"][0]["error"] != "udp_proxy_required"


def test_cli_subcommands_via_local_api(tmp_path, capsys):
    import json as json_mod
    from nodemaster.cli import run_cli

    app = create_app(tmp_path)
    store = app.state.store
    nid = store.import_nodes([parse_one("1.1.1.1:443#HK", "cdn")])["ids"][0]
    tid = store.create_task("detect", {})
    store.save_results_batch([(nid, tid, {
        "scope": "cdn:test", "level": "http", "status": "passed",
        "latency": 45.2, "speed": 18.5, "jitter": 2.0, "success_rate": 100.0, "score": 92.0,
        "data": {"samples": [{"success": True, "cdn_colo": "HKG", "resolved_ip": "1.1.1.1"}]},
    })])
    store.finish_task(tid, "completed", {"results": []})

    with TestClient(app) as tc:
        assert run_cli(["status", "--json"], client=tc) == 0
        status_out = json_mod.loads(capsys.readouterr().out)
        assert status_out["health"]["version"] == __version__
        assert sum(g["count"] for g in status_out["summary"]["groups"] if g["status"] == "passed") == 1

        assert run_cli(["status"], client=tc) == 0
        status_txt = capsys.readouterr().out
        assert f"v{__version__}" in status_txt and "passed=1" in status_txt

        out_addr = tmp_path / "cdn.txt"
        assert run_cli(["recommend", "--group", "cdn", "--format", "address", "--out", str(out_addr)], client=tc) == 0
        assert out_addr.read_text(encoding="utf-8").strip() == "1.1.1.1:443"

        out_exp = tmp_path / "export.txt"
        assert run_cli(["export", "--group", "cdn", "--format", "txt", "--addresses-only", "--out", str(out_exp)], client=tc) == 0
        assert "1.1.1.1:443" in out_exp.read_text(encoding="utf-8")

        assert run_cli(["maintain", "--json"], client=tc) == 0
        mnt = json_mod.loads(capsys.readouterr().out)
        assert mnt["backup_keep_count"] == 3

        assert run_cli(["task", str(tid), "--json"], client=tc) == 0
        tinfo = json_mod.loads(capsys.readouterr().out)
        assert tinfo["state"] == "completed"

        imp_file = tmp_path / "more.txt"
        imp_file.write_text("1.0.0.1:443#SG\n", encoding="utf-8")
        assert run_cli(["import", "--file", str(imp_file), "--kind", "cdn", "--json"], client=tc) == 0
        imp = json_mod.loads(capsys.readouterr().out)
        assert imp["added"] == 1

        assert run_cli(["sources", "--json"], client=tc) == 0
        assert isinstance(json_mod.loads(capsys.readouterr().out), list)

        assert run_cli(["run", "refresh", "--wait", "--poll", "0.05", "--json"], client=tc) == 0
        ran = json_mod.loads(capsys.readouterr().out)
        assert ran["state"] == "completed"

        # Invalid base URL fails with exit code 2
        assert run_cli(["--base-url", "ftp://127.0.0.1:8765", "status"]) == 2
        capsys.readouterr()
