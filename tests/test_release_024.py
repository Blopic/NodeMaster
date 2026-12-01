import asyncio
import json
import socket
from time import monotonic, sleep

import httpx
import h11
import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.config import Settings
from nodemaster.nodes import parse_one
from nodemaster.quality import QualityService
from nodemaster.quality import country_code
from nodemaster.store import Store
from tests.test_release_023 import save_cdn_result


@pytest.mark.parametrize('local_ip', [
    '198.18.4.209', '198.19.255.254', '127.0.0.1', '192.168.1.2',
    '100.64.0.1', '192.0.2.1', '0.0.0.0', '::1', 'fc00::1', '::ffff:198.18.0.11',
])
async def test_tcp_target_never_sends_nonpublic_dns_answer_to_turn(monkeypatch, local_ip):
    from nodemaster import turn_tcp

    async def addresses(*args, **kwargs):
        family = socket.AF_INET6 if ':' in local_ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (local_ip, 80))]

    def dns(request):
        assert request.url.host == 'cloudflare-dns.com'
        assert request.url.params['name'] == 'cp.cloudflare.com'
        answer = ([{'name': 'cp.cloudflare.com.', 'type': 1, 'TTL': 60, 'data': '104.16.132.229'}]
                  if request.url.params['type'] == 'A' else [])
        return httpx.Response(200, json={'Status': 0, 'Answer': answer})

    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', addresses)
    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client_class(transport=httpx.MockTransport(dns)))
    row = {}
    ips = await turn_tcp.resolve_tcp_target('cp.cloudflare.com', 80, 2, row)
    assert ips == ['104.16.132.229']
    assert row['peer_local_addresses'] == [local_ip]
    assert row['peer_dns_source'] == 'doh'
    assert row['peer_dns_warning'] == 'non_public_dns_answer'


async def test_tcp_target_rejects_nonpublic_doh_and_literal_ip(monkeypatch):
    from nodemaster import turn_tcp

    async def addresses(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('198.18.0.1', 80))]

    def dns(request):
        return httpx.Response(200, json={'Status': 0, 'Answer': [
            {'name': 'target.example.', 'type': 1, 'data': '192.168.1.2'},
        ] if request.url.params['type'] == 'A' else []})

    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', addresses)
    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client_class(transport=httpx.MockTransport(dns)))
    for host in ('target.example', '198.18.0.1', '127.0.0.1'):
        row = {}
        with pytest.raises(ValueError):
            await turn_tcp.resolve_tcp_target(host, 80, 2, row)
        assert not row.get('relay_peer_addresses')


async def test_local_target_failure_keeps_actual_public_ip_and_dns_evidence(monkeypatch):
    from unittest.mock import AsyncMock
    from nodemaster import probes

    async def resolve(host, port, timeout, row):
        row.update(peer_dns_source='doh', peer_dns_warning='non_public_dns_answer',
                   peer_local_addresses=['198.18.4.209'])
        return ['104.16.132.229']

    monkeypatch.setattr(probes, 'resolve_tcp_target', resolve)
    monkeypatch.setattr(probes, 'open_probe_stream', AsyncMock(return_value=(object(), object())))
    monkeypatch.setattr(probes, 'probe_tcp_peer', AsyncMock(side_effect=h11.RemoteProtocolError('peer closed')))
    monkeypatch.setattr(probes, 'close_stream', AsyncMock())
    result = await probes.check_relay_target(Settings(relay_mode='tcp'))
    assert result['status'] == 'protocol_error'
    assert result['protocol_detail'] == 'peer closed'
    assert result['peer_ip'] == '104.16.132.229'
    assert result['peer_local_addresses'] == ['198.18.4.209']
    assert result['peer_dns_source'] == 'doh'


@pytest.mark.parametrize('stored_country', [None, '', 'UNKNOWN', '地区未知'])
def test_sin_history_backfill_repairs_json_null_and_unknown_country_before_filtering(tmp_path, stored_country):
    store = Store(tmp_path)
    store.initialize()
    ident = store.import_nodes([parse_one('172.67.70.92', 'cdn')])['ids'][0]
    save_cdn_result(store, ident, 50, 'SIN')
    with store.connect(write=True) as db:
        db.execute('UPDATE results SET edge_location=?', (json.dumps({
            'country': stored_country, 'city': None, 'provider': 'cloudflare', 'colo': 'SIN',
        }),))
    store.initialize()
    store.initialize()  # Migration remains safe on every subsequent start.
    other = store.import_nodes([parse_one('172.64.91.69', 'cdn')])['ids'][0]
    save_cdn_result(store, other, 50, 'NRT')
    rows = store.list_nodes({'workspace': 'cdn', 'country': ['SG']})['items']
    assert len(rows) == 1
    assert rows[0]['location'] == {
        'country': 'SG', 'city': '新加坡', 'region': None, 'provider': 'cloudflare', 'colo': 'SIN',
    }
    assert store.node_regions('cdn') == [{'country': 'JP', 'count': 1}, {'country': 'SG', 'count': 1}]


def finish(client, ident):
    deadline = monotonic() + 6
    while monotonic() < deadline:
        task = client.get(f'/api/tasks/{ident}').raise_for_status().json()
        if task['state'] not in {'queued', 'running'}:
            return task
        sleep(0.01)
    pytest.fail('quality task did not finish')


def test_manual_batch_quality_updates_known_cdn_even_when_automatic_queries_are_disabled(tmp_path, monkeypatch):
    async def query(self, ip, provider, key, settings):
        data = {'ip': ip, 'country': 'SG', 'city': 'Singapore'}
        if provider == 'ipapi':
            data['network_type'] = 'hosting'
        self.store.save_quality(ip, provider, 'passed', data, {})
        return 'passed', 1

    monkeypatch.setattr(QualityService, 'query', query)
    with TestClient(create_app(tmp_path)) as client:
        client.put('/api/settings', json={'quality_cdn_third_party_enabled': False,
            'quality_ipapi_enabled': True}).raise_for_status()
        ident = client.post('/api/import', json={'kind': 'cdn', 'content': '1.1.1.1'}).json()['ids'][0]
        save_cdn_result(client.app.state.store, ident, 50, 'SIN')
        # Use the real public endpoint address, as a successful CDN probe would.
        with client.app.state.store.connect(write=True) as db:
            db.execute("UPDATE results SET endpoint_ip='1.1.1.1'")
        task_id = client.post('/api/tasks', json={'kind': 'quality', 'group': 'cdn',
            'ids': [ident], 'only_expired': False}).raise_for_status().json()['task_id']
        task = finish(client, task_id)
        assert task['state'] == 'completed', task
        assert (task['total'], task['done'], task['succeeded'], task['failed']) == (1, 1, 1, 0)
        detail = task['report']['details'][0]
        assert detail['providers'] == {'dbip': 'passed', 'ipapi': 'passed'}
        assert task['report']['quality_summary']['processed'] == 1
        assert task['report']['quality_summary']['updated'] == 1
        node = client.get(f'/api/nodes/{ident}').raise_for_status().json()
        assert node['database_location']['country'] == 'SG'
        assert node['ip_type'] == 'hosting'


def test_manual_quality_reports_upstream_failures_instead_of_empty_success(tmp_path, monkeypatch):
    async def query(self, ip, provider, key, settings):
        self.store.save_quality(ip, provider, 'timeout', {}, {})
        return 'timeout', 1

    monkeypatch.setattr(QualityService, 'query', query)
    with TestClient(create_app(tmp_path)) as client:
        client.put('/api/settings', json={'quality_location_fallback': False}).raise_for_status()
        ident = client.post('/api/import', json={'kind': 'cdn', 'content': '1.1.1.1'}).json()['ids'][0]
        task_id = client.post('/api/tasks', json={'kind': 'quality', 'ids': [ident]}).json()['task_id']
        task = finish(client, task_id)
        assert task['state'] == 'failed'
        assert (task['done'], task['succeeded'], task['failed']) == (1, 0, 1)
        assert task['report']['details'][0]['providers'] == {'dbip': 'timeout'}
        assert task['report']['quality_summary']['updated'] == 0
        assert task['report']['quality_summary']['warnings'] == [{'ip': '1.1.1.1', 'provider': 'dbip', 'status': 'timeout'}]


def test_manual_batch_resolves_untested_domain_and_reports_resolution_failure(tmp_path, monkeypatch):
    async def resolve(host):
        if host == 'broken.example':
            raise OSError('DNS failure')
        return ['1.1.1.1']

    async def query(self, ip, provider, key, settings):
        self.store.save_quality(ip, provider, 'passed', {'country': 'AU'}, {})
        return 'passed', 1

    monkeypatch.setattr('nodemaster.api.resolve_public', resolve)
    monkeypatch.setattr(QualityService, 'query', query)
    with TestClient(create_app(tmp_path)) as client:
        ids = client.post('/api/import', json={'kind': 'cdn', 'content': 'valid.example\nbroken.example'}).json()['ids']
        ident = client.post('/api/tasks', json={'kind': 'quality', 'ids': ids}).json()['task_id']
        task = finish(client, ident)
        assert task['done'] == 2
        assert (task['succeeded'], task['failed']) == (1, 1)
        assert task['report']['quality_summary']['processed'] == 2
        assert task['report']['quality_summary']['warnings'] == [{'host': 'broken.example', 'status': 'dns_failed', 'node_ids': [ids[1]]}]
        assert client.get(f'/api/nodes/{ids[0]}').json()['location']['country'] == 'AU'


def test_manual_domain_quality_uses_public_dns_when_system_returns_fake_ip(tmp_path, monkeypatch):
    from nodemaster.sources import FakeIPResolution

    async def local(host):
        raise FakeIPResolution('synthetic address')

    async def dns(client, host, timeout):
        return ['1.1.1.1']

    async def query(self, ip, provider, key, settings):
        self.store.save_quality(ip, provider, 'passed', {'country': 'AU'}, {})
        return 'passed', 1

    monkeypatch.setattr('nodemaster.api.resolve_public', local)
    monkeypatch.setattr('nodemaster.turn_tcp.resolve_over_https', dns)
    monkeypatch.setattr(QualityService, 'query', query)
    with TestClient(create_app(tmp_path)) as client:
        ident = client.post('/api/import', json={'kind': 'cdn', 'content': 'quality.example.test'}).json()['ids'][0]
        response = client.post(f'/api/nodes/{ident}/ip-quality')
        assert response.status_code == 200
        assert response.json()['address'] == '1.1.1.1'
        assert client.get(f'/api/nodes/{ident}').json()['location']['country'] == 'AU'


async def test_dbip_http_200_quota_error_is_reported_and_saved_as_rate_limit(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    def upstream(request):
        return httpx.Response(200, json={'errorCode': 'OVER_QUERY_LIMIT',
                                        'error': 'maximum number of queries per day exceeded'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        service = QualityService(store, Settings(quality_location_fallback=False), client)
        report = await service.check('1.1.1.1', manual=True)
    assert report['providers'] == {'dbip': 'rate_limited'}
    assert store.quality('1.1.1.1')[0]['raw']['errorCode'] == 'OVER_QUERY_LIMIT'


async def test_quality_tls_failure_is_distinct_from_generic_network_error(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    def upstream(request):
        raise httpx.ConnectError('[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE]', request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        service = QualityService(store, Settings(quality_dbip_enabled=False, quality_ipapi_enabled=True), client)
        report = await service.check('1.1.1.1', manual=True)
    assert report['providers'] == {'ipapi': 'tls_failed'}


@pytest.mark.parametrize(('value', 'expected'), [(' au ', 'AU'), ('Australia', None), ('UNKNOWN', None), ('', None)])
def test_country_names_cannot_pollute_country_code_filters(value, expected):
    assert country_code(value) == expected


def test_historical_country_name_does_not_override_valid_database_location(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ident = store.import_nodes([parse_one('1.1.1.1', 'cdn')])['ids'][0]
    store.save_quality('1.1.1.1', 'dbip', 'passed', {'country': 'AU'}, {})
    store.save_quality('1.1.1.1', 'ipapi', 'passed', {
        'country': 'Australia', 'region': 'Queensland', 'city': 'Brisbane',
    }, {})
    node = store.list_nodes({'ids': [ident]})['items'][0]
    assert node['location']['country'] == 'AU'
    assert store.node_regions('cdn') == [{'country': 'AU', 'count': 1}]


def test_manual_quality_fake_dns_failure_returns_diagnostic_instead_of_http_500(tmp_path, monkeypatch):
    from nodemaster.sources import FakeIPResolution

    async def local(host):
        raise FakeIPResolution('synthetic address')

    async def dns(client, host, timeout):
        raise ValueError('DoH unavailable')

    monkeypatch.setattr('nodemaster.api.resolve_public', local)
    monkeypatch.setattr('nodemaster.turn_tcp.resolve_over_https', dns)
    with TestClient(create_app(tmp_path), raise_server_exceptions=False) as client:
        ident = client.post('/api/import', json={'kind': 'cdn', 'content': 'quality.example.test'}).json()['ids'][0]
        assert client.post(f'/api/nodes/{ident}/ip-quality').status_code == 422
        task_id = client.post('/api/tasks', json={'kind': 'quality', 'ids': [ident]}).json()['task_id']
        task = finish(client, task_id)
        assert task['done'] == 1 and task['failed'] == 1
        assert task['report']['quality_summary']['warnings'][0]['status'] == 'dns_failed'


def test_quality_summary_does_not_count_cached_location_as_new_update(tmp_path, monkeypatch):
    async def query(self, ip, provider, key, settings):
        self.store.save_quality(ip, provider, 'timeout', {}, {})
        return 'timeout', 1

    monkeypatch.setattr(QualityService, 'query', query)
    with TestClient(create_app(tmp_path)) as client:
        client.put('/api/settings', json={'quality_ipapi_enabled': True}).raise_for_status()
        ident = client.post('/api/import', json={'kind': 'cdn', 'content': '1.1.1.1'}).json()['ids'][0]
        client.app.state.store.save_quality('1.1.1.1', 'dbip', 'passed', {'country': 'AU'}, {})
        task_id = client.post('/api/tasks', json={'kind': 'quality', 'ids': [ident]}).json()['task_id']
        task = finish(client, task_id)
        assert task['report']['quality_summary']['updated'] == 0
        assert task['report']['quality_summary']['cached'] == 1
