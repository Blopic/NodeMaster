from collections import Counter
from datetime import UTC, datetime
from time import monotonic, sleep

import httpx
from fastapi.testclient import TestClient

from nodemaster.api import create_app, limit_ranked_regions
from test_workflow import example_result, wait_for_task


def test_empty_batch_reports_why_and_usable_batch_reports_each_result(tmp_path):
    async def probe(node, settings, level):
        return example_result(node, 12)

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        empty = client.post('/api/tasks', json={'filters': {'q': 'missing'}}).json()
        assert wait_for_task(client, empty['task_id'])['report']['reason'] == 'no_eligible_nodes'
        client.post('/api/import', json={'kind': 'cdn', 'content': '192.0.2.1\n192.0.2.2'}).raise_for_status()
        task = client.post('/api/tasks', json={'kind': 'detect', 'group': 'cdn', 'fast': True}).json()
        result = wait_for_task(client, task['task_id'])
        assert result['succeeded'] == 2
        assert {r['host'] for r in result['report']['results']} == {'192.0.2.1', '192.0.2.2'}
        task = client.post('/api/tasks', json={'filters': {'enabled': False}}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['report']['reason'] == 'no_eligible_nodes'


def test_batch_files_and_scheduled_union_with_elimination(tmp_path, monkeypatch):
    files = {'https://list.example/a.txt': '192.0.2.1\n192.0.2.2', 'https://list.example/b.txt': '192.0.2.1'}
    seen = []
    failing = {'192.0.2.1'}

    async def download(client, url, timeout):
        return files[url]

    async def probe(node, settings, level):
        seen.append(node.host)
        return example_result(node, 10, 'failed' if node.host in failing else 'passed')

    monkeypatch.setattr('nodemaster.sources.public_get', download)
    app = create_app(tmp_path, probe=probe)
    with TestClient(app) as client:
        request = {'urls': '\n'.join([*files, next(iter(files)), 'http://invalid.example/x']), 'kind': 'cdn', 'format': 'auto'}
        batch = client.post('/api/sources/batch', json=request).raise_for_status().json()
        assert (batch['added'], batch['duplicates'], len(batch['errors'])) == (2, 1, 1)
        assert wait_for_task(client, batch['task_id'])['succeeded'] == 2
        sources = client.get('/api/sources').json()
        first, second = [item['id'] for item in sources]
        plan = client.post('/api/schedules', json={'kind': 'watch', 'name': 'check', 'enabled': True,
            'options': {'source_ids': [first], 'eliminate': 1}}).raise_for_status().json()
        def run():
            started = client.post(f"/api/schedules/{plan['id']}/run").raise_for_status().json()
            return wait_for_task(client, started['task_id'])['report']['details'][0]

        assert run()['unchanged'] and seen == []
        files['https://list.example/a.txt'] = '192.0.2.2\n192.0.2.3'
        updated = run()
        assert Counter(seen) == Counter({'192.0.2.1': 1, '192.0.2.2': 1, '192.0.2.3': 1})
        assert updated['eliminated'] == 1 and updated['candidates'] == 3
        assert client.get(f'/api/nodes?source={first}').json()['total'] == 2
        assert client.get(f'/api/nodes?source={second}').json()['total'] == 1
        assert run()['unchanged'] and len(seen) == 3

        files['https://list.example/a.txt'] = '192.0.2.3\n192.0.2.4\ninvalid url'
        assert run()['status'] == 'failed' and len(seen) == 3
        files['https://list.example/a.txt'] = '192.0.2.3\n192.0.2.4'
        refreshed = client.post(f'/api/sources/{first}/refresh').raise_for_status().json()
        assert wait_for_task(client, refreshed['task_id'])['succeeded'] == 1
        failing.add('192.0.2.3')
        previous_count = len(seen)
        assert run()['candidates'] == 3
        assert Counter(seen[previous_count:]) == Counter({'192.0.2.2': 1, '192.0.2.3': 1, '192.0.2.4': 1})
        assert {row['host'] for row in client.get(f'/api/nodes?source={first}').json()['items']} == {'192.0.2.2', '192.0.2.4'}
        refreshed = client.post(f'/api/sources/{first}/refresh').raise_for_status().json()
        assert wait_for_task(client, refreshed['task_id'])['report']['details'][0]['unchanged']
        assert {row['host'] for row in client.get(f'/api/nodes?source={first}').json()['items']} == {'192.0.2.2', '192.0.2.4'}

        previous_count = len(seen)
        files['https://list.example/a.txt'] = '192.0.2.4\n192.0.2.5'
        latest = client.get('/api/tasks?summary=true').json()[0]['id']

        async def trigger():
            job = app.state.scheduler.get_job(f"schedule-{plan['id']}")
            job.modify(next_run_time=datetime.now(UTC))

        client.portal.call(trigger)
        deadline = monotonic() + 5
        while monotonic() < deadline:
            scheduled = client.get('/api/tasks?summary=true').json()[0]
            if scheduled['id'] > latest:
                break
            sleep(0.02)
        assert scheduled['id'] > latest and scheduled['kind'] == 'watch'
        result = wait_for_task(client, scheduled['id'])['report']['details'][0]
        assert (result['candidates'], result['eliminated'], result['retained']) == (2, 1, 1)
        assert Counter(seen[previous_count:]) == Counter({'192.0.2.4': 1, '192.0.2.5': 1})


def test_turn_server_and_relay_tasks_use_separate_modes(tmp_path):
    seen = []

    async def probe(node, settings, level):
        seen.append((node.protocol, level))
        return example_result(node, 10) | {'level': level}

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        client.post('/api/import', json={'content': 'turn://turn.example.test\nstun://stun.example.test'}).raise_for_status()
        for group in ['turn_server', 'turn_relay']:
            task = client.post('/api/tasks', json={'group': group}).raise_for_status().json()
            wait_for_task(client, task['task_id'])
        assert sorted(seen) == [('stun', 'standard'), ('turn', 'full'), ('turn', 'standard')]


def test_quality_geography_is_visible_in_the_node_list(tmp_path, monkeypatch):
    async def fake_get(self, url, **kwargs):
        assert url == 'https://api.db-ip.com/v2/free/8.8.8.8'
        return httpx.Response(200, request=httpx.Request('GET', url), json={
            'ipAddress': '8.8.8.8', 'countryCode': 'US', 'stateProv': 'California', 'city': 'Mountain View'})

    async def dns(host):
        return ['8.8.8.8']

    monkeypatch.setattr(httpx.AsyncClient, 'get', fake_get)
    monkeypatch.setattr('nodemaster.api.resolve_public', dns)
    with TestClient(create_app(tmp_path)) as client:
        node = client.post('/api/import', json={'kind': 'cdn', 'content': 'dns.google'}).raise_for_status().json()['ids'][0]
        response = client.post(f'/api/nodes/{node}/ip-quality').raise_for_status().json()
        assert response['profile']['location'] == {'country': 'US', 'region': 'California', 'city': 'Mountain View', 'provider': 'dbip'}
        assert client.get('/api/nodes').json()['items'][0]['location'] == response['profile']['location']


def test_turn_quality_fills_missing_type_from_cached_location_without_a_key(tmp_path, monkeypatch):
    calls = []

    async def fake_get(self, url, **kwargs):
        calls.append(url)
        assert url == 'https://api.ipquery.io/85.121.245.104'
        return httpx.Response(200, request=httpx.Request('GET', url), json={'ip': '85.121.245.104',
            'isp': {'asn': 'AS9009', 'org': 'M247'}, 'location': {'country_code': 'RO'},
            'risk': {'is_datacenter': True, 'is_mobile': False, 'risk_score': 0}})

    monkeypatch.setattr(httpx.AsyncClient, 'get', fake_get)
    app = create_app(tmp_path)
    with TestClient(app) as client:
        client.post('/api/import', json={'content': 'turn://85.121.245.104:443'}).raise_for_status()
        app.state.store.save_quality('85.121.245.104', 'dbip', 'passed', {'country': 'HK'}, {})
        for _ in range(2):
            task = client.post('/api/tasks', json={'kind': 'quality', 'filters': {'workspace': 'turn'}}).raise_for_status().json()
            assert wait_for_task(client, task['task_id'])['succeeded'] == 1
        assert len(calls) == 1
        row = client.get('/api/nodes?workspace=turn&ip_type=hosting').raise_for_status().json()['items'][0]
        assert row['location']['country'] == 'HK' and row['quality_score'] is None
        detail = client.get(f"/api/nodes/{row['id']}").raise_for_status().json()
        assert detail['quality']['facts']['datacenter'] == {'ipquery': True}


def test_region_lookup_resolves_domains_when_the_last_endpoint_was_not_public(tmp_path, monkeypatch):
    async def fake_get(self, url, **kwargs):
        host = url.rsplit('/', 1)[-1]
        return httpx.Response(200, request=httpx.Request('GET', url), json={'ipAddress': host, 'countryCode': 'US'})

    async def dns(host):
        return ['8.8.8.8' if host == 'first.example' else '8.8.4.4']

    monkeypatch.setattr(httpx.AsyncClient, 'get', fake_get)
    monkeypatch.setattr('nodemaster.api.resolve_public', dns)
    app = create_app(tmp_path)
    with TestClient(app) as client:
        first, second = client.post('/api/import', json={'kind': 'cdn', 'content': 'first.example\nsecond.example'}).raise_for_status().json()['ids']
        for node_id in (first, second):
            app.state.store.save_quality_address(node_id, '198.18.1.1')
        result = client.post(f'/api/nodes/{first}/ip-quality').raise_for_status().json()
        assert result['address'] == '8.8.8.8' and result['profile']['location']['country'] == 'US'
        task = client.post('/api/tasks', json={'kind': 'quality', 'ids': [second]}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['succeeded'] == 1
        assert client.get('/api/nodes?country=US').json()['total'] == 2


def test_batch_accepts_pasted_bestcf_links_and_retries_existing_sources(tmp_path, monkeypatch):
    first = 'https://bestcf.pages.dev/gslege/Cfxyz.txt'
    second = 'https://bestcf.pages.dev/tiancheng2/all.txt'
    contents = {first: '192.0.2.1:443#Origin | https://bestcf.pages.dev', second: '192.0.2.2:2053#Country | DE'}

    async def download(client, url, timeout):
        return contents[url]

    monkeypatch.setattr('nodemaster.sources.public_get', download)
    pasted = '\ufeff' + first.replace('https:', r'https\:') + '\\\r\n' + second + '\u00a0'
    with TestClient(create_app(tmp_path)) as client:
        for expected_added in (2, 0):
            result = client.post('/api/sources/batch', json={'urls': pasted, 'kind': 'nodes'}).raise_for_status().json()
            assert result['added'] == expected_added and result['errors'] == []
            assert wait_for_task(client, result['task_id'])['succeeded'] == 2
        assert {row['port'] for row in client.get('/api/nodes').json()['items']} == {443, 2053}


def test_regions_filter_addresses_and_txt_export(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        client.post('/api/import', json={'kind': 'cdn', 'content': '8.8.8.8:443\n1.1.1.1:8443\n192.0.2.1:2053'}).raise_for_status()
        app.state.store.save_quality('8.8.8.8', 'dbip', 'passed', {'country': 'US'}, {})
        app.state.store.save_quality('8.8.8.8', 'dbip', 'passed', {'country': '   '}, {})
        app.state.store.save_quality('1.1.1.1', 'dbip', 'passed', {'country': 'AU'}, {})
        regions = client.get('/api/nodes/regions').raise_for_status().json()
        assert {row['country']: row['count'] for row in regions} == {'US': 1, 'AU': 1, None: 1}
        assert [row['host'] for row in client.get('/api/nodes?sort=region').json()['items']] == ['1.1.1.1', '8.8.8.8', '192.0.2.1']
        assert client.get('/api/nodes?country=US').json()['total'] == 1
        assert client.get('/api/nodes?country=unknown').json()['items'][0]['host'] == '192.0.2.1'
        selection = {'filters': {'country': 'US'}}
        assert client.post('/api/export', json=selection | {'format': 'txt'}).raise_for_status().text == '8.8.8.8:443\n'


def test_workspace_presets_and_overwrite_are_isolated(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        client.post('/api/import', json={'content': '8.8.8.8:443\n1.1.1.1:443\nturn://turn.example:3478'}).raise_for_status()
        cdn = {'protocol': 'cdn', 'status': 'untested', 'country': 'unknown'}
        turn = {'protocol': 'turn', 'status': 'passed'}
        for workspace, filters in [('cdn', cdn), ('turn', turn)]:
            client.put(f'/api/nodes/filter-preset?workspace={workspace}', json={'filters': filters}).raise_for_status()
        assert client.get('/api/nodes/filter-preset?workspace=cdn').json()['filters'] == cdn
        assert client.get('/api/nodes/filter-preset?workspace=turn').json()['filters'] == turn
        assert (tmp_path / 'node-filters.json').is_file()
        assert client.get('/api/nodes?workspace=turn').json()['total'] == 1
        filters = {'workspace': 'cdn', 'q': '8.8.8.8'}
        preview = client.post('/api/nodes/retain', json={'filters': filters}).raise_for_status().json()
        assert (preview['kept'], preview['removed']) == (1, 1)
        client.post('/api/nodes/retain', json={'filters': filters, 'token': preview['token']}).raise_for_status()
        assert client.get('/api/nodes?workspace=turn').json()['total'] == 1


def test_multiselect_is_shared_by_list_preset_and_batch_operations(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        client.post('/api/import', json={'content': '8.8.8.8:443\n1.1.1.1:443\n9.9.9.9:443\nturn://turn.example:3478'}).raise_for_status()
        app.state.store.save_quality('8.8.8.8', 'ipapi', 'passed', {'country': 'US', 'network_type': 'hosting'}, {})
        app.state.store.save_quality('1.1.1.1', 'dbip', 'passed', {'country': 'AU'}, {})
        filters = {'country': ['us', 'unknown'], 'status': ['untested', 'partial'], 'ip_type': ['hosting', 'unknown'], 'protocol': ['cdn']}
        expected = {'8.8.8.8', '9.9.9.9'}
        params = [(key, value) for key, values in filters.items() for value in values]
        assert {row['host'] for row in client.get('/api/nodes', params=params).raise_for_status().json()['items']} == expected
        payload = {'filters': filters}
        client.put('/api/nodes/filter-preset?workspace=cdn', json=payload).raise_for_status()
        assert client.get('/api/nodes/filter-preset?workspace=cdn').json() == payload
        assert set(client.post('/api/export', json=payload | {'format': 'txt'}).raise_for_status().text.splitlines()) == {ip + ':443' for ip in expected}
        filters['workspace'] = 'cdn'
        preview = client.post('/api/nodes/retain', json=payload).raise_for_status().json()
        assert (preview['kept'], preview['removed']) == (2, 1)
        assert client.get('/api/nodes?status=passed&status=invalid').status_code == 422


def test_combined_recommendation_uses_saved_weights_and_separates_turn_levels(tmp_path):
    failed = set()

    async def probe(node, settings, level):
        return example_result(node, 20 if node.host == '8.8.8.8' else 200,
            'failed' if (node.host, level) in failed else 'passed') | {
                'level': 'http' if node.protocol == 'cdn' else level,
                'speed': (1 if node.host == '8.8.8.8' else 12) if node.protocol == 'cdn' else None}

    app = create_app(tmp_path, probe=probe)
    with TestClient(app) as client:
        client.post('/api/import', json={'content': '8.8.8.8:443\n1.1.1.1:443\nturn://9.9.9.9:3478'}).raise_for_status()
        app.state.store.save_quality('8.8.8.8', 'dbip', 'passed', {'country': 'US'}, {})
        app.state.store.save_quality('1.1.1.1', 'ipapi', 'passed', {'country': 'AU', 'network_type': 'hosting'}, {})

        def run(group):
            task = client.post('/api/tasks', json={'group': group}).raise_for_status().json()
            assert wait_for_task(client, task['task_id'])['state'] == 'completed'

        def suggest(group, query=''):
            return client.get(f'/api/suggestions?group={group}&mode=combined{query}').raise_for_status().json()['items']

        def weights(**values):
            payload = {'recommendation_weights': dict.fromkeys(('stability', 'speed', 'latency', 'quality'), 0) | values}
            return client.put('/api/settings', json=payload)

        run('cdn')
        assert weights(latency=100).raise_for_status().json()['recommendation_weights']['latency'] == 100
        assert [item['host'] for item in suggest('cdn')] == ['8.8.8.8', '1.1.1.1']
        assert weights(speed=100).status_code == 200
        assert [item['host'] for item in suggest('cdn')] == ['1.1.1.1', '8.8.8.8']
        assert [item['host'] for item in suggest('cdn', '&country=US&country=AU&ip_type=hosting&min_speed=10')] == ['1.1.1.1']
        assert weights().status_code == 422
        assert weights(stability=35, latency=25, speed=25, quality=15).status_code == 200

        run('turn_server')
        assert suggest('turn') == []
        assert suggest('turn_server')[0]['level'] == 'standard'
        run('turn_relay')
        run('turn_server')
        relay = suggest('turn')[0]
        assert relay['level'] == 'full' and set(relay['recommendation_parts']) == {'latency', 'stability'}
        failed.add(('9.9.9.9', 'full'))
        run('turn_relay')
        assert suggest('turn') == [] and suggest('turn_server')[0]['level'] == 'standard'


def test_cdn_edge_location_overrides_database_and_ip_type_is_filterable(tmp_path):
    async def probe(node, settings, level):
        result = example_result(node, 30)
        result['data']['samples'][0].update(success=True, cdn_colo='HKG')
        return result

    app = create_app(tmp_path, probe=probe)
    with TestClient(app) as client:
        ids = client.post('/api/import', json={'content': '172.66.197.1:443\n1.1.1.1:443\n8.8.8.8:443'}).json()['ids']
        for ip, usage in [('172.66.197.1', 'CDN'), ('1.1.1.1', 'Fixed Line ISP'), ('8.8.8.8', 'University/College/School')]:
            app.state.store.save_quality(ip, 'abuseipdb', 'passed', {'country': 'CA', 'network_type': usage}, {})
        task = client.post('/api/tasks', json={'ids': ids[:1]}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['succeeded'] == 1
        item = client.get('/api/nodes?country=HK&ip_type=hosting').raise_for_status().json()['items'][0]
        assert item['location'] == {'country': 'HK', 'region': None, 'city': '香港', 'provider': 'cloudflare', 'colo': 'HKG'}
        assert item['database_location']['country'] == 'CA'
        exported = client.post('/api/export', json={'format': 'json', 'filters': {'country': 'HK'}}).raise_for_status().json()
        assert exported[0]['protocol'] == 'cdn' and exported[0]['nodemaster'] == {
            'status': 'passed', 'location': item['location'], 'ip_type': 'hosting'}
        assert client.get('/api/nodes?ip_type=residential').json()['items'][0]['host'] == '1.1.1.1'
        assert client.get('/api/nodes?ip_type=education').json()['items'][0]['host'] == '8.8.8.8'


def test_recommendation_export_keeps_ranked_matches_beyond_display_limit(tmp_path):
    async def probe(node, settings, level):
        return example_result(node, {'192.0.2.1': 35, '192.0.2.2': 10, '192.0.2.3': 20}[node.host])

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        client.post('/api/import', json={'content': '192.0.2.1:8443\n192.0.2.2:8443\n192.0.2.3:8443'}).raise_for_status()
        task = client.post('/api/tasks', json={'group': 'cdn'}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['succeeded'] == 3
        client.put('/api/settings', json={'top_n': 1}).raise_for_status()
        query = {'group': 'cdn', 'mode': 'latency', 'filters': {'max_latency': 25}}
        body = {'format': 'txt', 'suffix': '延迟 $latency_ms ms', 'recommendation': query}
        assert client.post('/api/export', json=body).raise_for_status().text == '192.0.2.2:8443#延迟 10 ms\n'
        query['all_matches'] = True
        assert client.post('/api/export', json=body).raise_for_status().text.splitlines() == [
            '192.0.2.2:8443#延迟 10 ms', '192.0.2.3:8443#延迟 20 ms']


def test_ranked_region_limit_preserves_input_order_and_groups_unknown_regions():
    countries = ['HK', 'US', ' hk ', None, 'unknown', '未知', '', 'HK']
    rows = [{'id': index, 'location': {'country': country} if country is not None else None}
            for index, country in enumerate(countries)]
    assert [row['id'] for row in limit_ranked_regions(rows, 1)] == [0, 1, 3]
    assert [row['id'] for row in limit_ranked_regions(rows, 2)] == [0, 1, 2, 3, 4]
    assert limit_ranked_regions(rows, 0) == rows


def test_recommendation_region_cap_is_applied_before_paging_and_delivery(tmp_path):
    hosts = [f'192.0.2.{index}' for index in range(1, 8)]

    async def probe(node, settings, level):
        return example_result(node, 10 * (hosts.index(node.host) + 1))

    app = create_app(tmp_path, probe=probe)
    with TestClient(app) as client:
        client.post('/api/import', json={'kind': 'cdn', 'content': '\n'.join(reversed(hosts))}).raise_for_status()
        for ip, country in zip(hosts, ['HK', 'hk', ' HK ', 'US', '', '未知', 'AU'], strict=True):
            app.state.store.save_quality(ip, 'ipapi', 'passed', {
                'country': country, 'network_type': 'residential' if ip == hosts[0] else 'hosting',
            }, {})
        task = client.post('/api/tasks', json={'group': 'cdn'}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['succeeded'] == len(hosts)
        client.put('/api/settings', json={'top_n': 2}).raise_for_status()

        def suggest(**options):
            params = {'group': 'cdn', 'mode': 'latency', 'per_region_limit': 1} | options
            return client.get('/api/suggestions', params=params).raise_for_status().json()

        def addresses(result):
            return [row['host'] for row in result['items']]

        first, second = suggest(), suggest(offset=2)
        assert first['total'] == second['total'] == 4
        assert addresses(first) == [hosts[0], hosts[3]]
        assert addresses(second) == [hosts[4], hosts[6]]
        assert addresses(suggest(mode='combined', limit=10)) == [hosts[0], hosts[3], hosts[4], hosts[6]]
        assert addresses(suggest(per_region_limit=2, limit=10)) == [hosts[i] for i in (0, 1, 3, 4, 5, 6)]
        assert addresses(suggest(per_region_limit=0, limit=10)) == hosts
        assert addresses(suggest(per_region_limit='', limit=10)) == hosts
        assert addresses(suggest(country='unknown', limit=10)) == [hosts[4]]
        assert addresses(suggest(country='HK', ip_type='hosting', max_latency=25, limit=10)) == [hosts[1]]
        for value in ('-1', '1.5'):
            assert client.get('/api/suggestions', params={'per_region_limit': value}).status_code == 422

        selection = {'group': 'cdn', 'mode': 'latency', 'limit': second['page_size'], 'offset': 2, 'filters': {'per_region_limit': 1}}
        client.put('/api/settings', json={'top_n': 1}).raise_for_status()
        export = {'format': 'json', 'recommendation': selection}
        assert [row['host'] for row in client.post('/api/export', json=export).raise_for_status().json()] == [hosts[4], hosts[6]]
        selection['all_matches'] = True
        assert [row['host'] for row in client.post('/api/export', json=export).raise_for_status().json()] == [
            hosts[0], hosts[3], hosts[4], hosts[6],
        ]
        copy = client.post('/api/export', json=export | {'format': 'txt', 'addresses_only': True}).raise_for_status()
        assert copy.text.splitlines() == [f'{hosts[i]}:443' for i in (0, 3, 4, 6)]


def test_recommendation_presets_are_independent_and_survive_restart(tmp_path):
    nodes_path = '/api/nodes/filter-preset?workspace=turn'
    base = '/api/suggestions/filter-preset?group='
    node_payload = {'filters': {'protocol': ['turn'], 'status': ['passed'], 'country': ['HK'], 'ip_type': ['hosting']}}
    presets = {
        'cdn': {'mode': 'combined', 'filters': {'country': ['US'], 'min_speed': 4.5, 'per_region_limit': 5}},
        'turn': {'mode': 'latency', 'filters': {'country': ['HK', 'US'], 'max_latency': 30, 'per_region_limit': 0}},
        'turn_server': {'mode': 'stability', 'filters': {'min_success': 90, 'ip_type': ['residential'], 'per_region_limit': 3}},
    }
    with TestClient(create_app(tmp_path)) as client:
        client.put(nodes_path, json=node_payload).raise_for_status()
        for group, payload in presets.items():
            assert client.get(base + group).raise_for_status().json() == {'mode': 'combined', 'filters': {}}
            client.put(base + group, json=payload).raise_for_status()
        for invalid in (False, -1, 1.5, '1.5'):
            payload = {'filters': {'per_region_limit': invalid}}
            assert client.put(base + 'cdn', json=payload).status_code == 422
        assert client.put(base + 'turn', json={'filters': {'min_speed': 5}}).status_code == 422
        assert client.put(base + 'turn', json={'filters': {'min_success': 101}}).status_code == 422

    with TestClient(create_app(tmp_path)) as client:
        assert client.get(nodes_path).raise_for_status().json() == node_payload
        for group, payload in presets.items():
            assert client.get(base + group).raise_for_status().json() == payload
        client.put(base + 'cdn', json={'filters': {}}).raise_for_status()
        assert client.get(base + 'turn').raise_for_status().json() == presets['turn']
        assert client.get(nodes_path).raise_for_status().json() == node_payload


def test_relay_export_uses_passed_full_results_from_the_selected_task(tmp_path):
    async def probe(node, settings, level):
        return example_result(node, 12 if level == 'full' else 60,
                              'failed' if node.host == '192.0.2.3' else 'passed') | {'level': level}

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        client.post('/api/import', json={'content': 'turn://user:secret@192.0.2.2:3478\nturn://192.0.2.3:3478'}).raise_for_status()
        def run(group):
            task = client.post('/api/tasks', json={'group': group}).raise_for_status().json()
            assert wait_for_task(client, task['task_id'])['state'] == 'completed'
            return task['task_id']

        full = run('turn_relay')
        standard = run('turn_server')
        body = {'format': 'txt', 'task_id': full, 'preferred_endpoint': '192.0.2.1:8443',
                'suffix': 'HK转巴拉圭家宽$index · $latency_ms ms'}
        assert client.post('/api/export', json=body).raise_for_status().text == (
            '192.0.2.1:8443#HK转巴拉圭家宽1 · 12 ms$turn://192.0.2.2:3478\n')
        assert client.post('/api/export', json=body | {'task_id': standard}).status_code == 422


def test_advanced_filters_persist_and_cover_only_the_current_preview(tmp_path):
    async def probe(node, settings, level):
        return example_result(node, 100 if node.host == '192.0.2.1' else 350)

    filters = {'max_latency': 300, 'min_speed': 0.5}
    with TestClient(create_app(tmp_path, probe=probe)) as client:
        client.put('/api/nodes/filter-preset', json={'filters': filters}).raise_for_status()
        client.post('/api/import', json={'kind': 'cdn', 'content': '192.0.2.1\n192.0.2.2'}).raise_for_status()
        task = client.post('/api/tasks', json={'kind': 'detect'}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['succeeded'] == 2

    app = create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get('/api/nodes/filter-preset').raise_for_status().json() == {'filters': filters}
        payload = {'filters': filters, 'mode': 'delete'}
        preview = client.post('/api/nodes/retain', json=payload).raise_for_status().json()
        assert (preview['kept'], preview['removed']) == (1, 1)
        client.post('/api/import', json={'kind': 'cdn', 'content': '192.0.2.3'}).raise_for_status()
        assert client.post('/api/nodes/retain', json=payload | {'token': preview['token']}).status_code == 409
        assert client.get('/api/nodes').json()['total'] == 3
        no_match = {'filters': {'max_latency': 1}, 'mode': 'delete'}
        empty = client.post('/api/nodes/retain', json=no_match).raise_for_status().json()
        assert client.post('/api/nodes/retain', json=no_match | {'token': empty['token']}).status_code == 422
        preview = client.post('/api/nodes/retain', json=payload).raise_for_status().json()
        result = client.post('/api/nodes/retain', json=payload | {'token': preview['token']}).raise_for_status().json()
        assert (result['kept'], result['removed']) == (1, 2)
        assert [node['host'] for node in client.get('/api/nodes').json()['items']] == ['192.0.2.1']
        assert app.state.store.history(2)
        assert list((tmp_path / 'backups').glob('*.sqlite3'))


def test_filtered_and_scheduled_removals_survive_file_changes(tmp_path, monkeypatch):
    file = '192.0.2.1\n192.0.2.2\n192.0.2.3'
    seen = []

    async def download(client, url, timeout):
        return file

    async def probe(node, settings, level):
        seen.append(node.host)
        delay = 400 if node.host == '192.0.2.2' else 200 if node.host == '192.0.2.3' else 30
        return example_result(node, delay, 'failed' if node.host == '192.0.2.3' else 'passed')

    monkeypatch.setattr('nodemaster.sources.public_get', download)
    with TestClient(create_app(tmp_path, probe=probe)) as client:
        batch = client.post('/api/sources/batch', json={'urls': 'https://list.example/cdn.txt', 'kind': 'cdn'}).raise_for_status().json()
        assert wait_for_task(client, batch['task_id'])['succeeded'] == 1
        detect = client.post('/api/tasks', json={'kind': 'detect'}).raise_for_status().json()
        wait_for_task(client, detect['task_id'])
        payload = {'filters': {'max_latency': 300}, 'mode': 'delete'}
        preview = client.post('/api/nodes/retain', json=payload).raise_for_status().json()
        assert client.post('/api/nodes/retain', json=payload | {'token': preview['token']}).raise_for_status().json()['removed'] == 1

        source = client.get('/api/sources').json()[0]['id']
        plan = client.post('/api/schedules', json={'kind': 'watch', 'name': 'plan',
            'options': {'source_ids': [source], 'eliminate': 1}}).raise_for_status().json()
        file += '\n192.0.2.4'
        seen.clear()
        started = client.post(f"/api/schedules/{plan['id']}/run").raise_for_status().json()
        wait_for_task(client, started['task_id'])
        assert Counter(seen) == Counter({'192.0.2.1': 1, '192.0.2.3': 1, '192.0.2.4': 1})

        file += '\n192.0.2.5'
        refresh = client.post(f'/api/sources/{source}/refresh').raise_for_status().json()
        wait_for_task(client, refresh['task_id'])
        assert {row['host'] for row in client.get(f'/api/nodes?source={source}').json()['items']} == {
            '192.0.2.1', '192.0.2.4', '192.0.2.5'}
        seen.clear()
        started = client.post(f"/api/schedules/{plan['id']}/run").raise_for_status().json()
        wait_for_task(client, started['task_id'])
        assert Counter(seen) == Counter({'192.0.2.1': 1, '192.0.2.4': 1, '192.0.2.5': 1})
        assert '192.0.2.2' not in {row['host'] for row in client.get('/api/nodes').json()['items']}


def test_turn_ranking_uses_selected_transport_for_metrics_and_export(tmp_path):
    async def probe(node, settings, level):
        return example_result(node, delay, status) | {
            'level': level, 'scope': 'turn:' + mode,
            'data': {'target': {'relay_mode': mode}, 'samples': []}}

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        client.post('/api/import', json={'content': 'turn://192.0.2.1:3478'}).raise_for_status()

        def suggest(**filters):
            params = {'group': 'turn', 'mode': 'stability', **filters}
            return client.get('/api/suggestions', params=params).raise_for_status().json()['items']

        def run():
            task = client.post('/api/tasks', json={'group': 'turn_relay'}).raise_for_status().json()
            assert wait_for_task(client, task['task_id'])['state'] == 'completed'

        mode, delay, status = 'tcp', 20, 'passed'
        run()
        mode, delay = 'stun', 180
        run()
        assert suggest()[0]['latency'] == 180
        assert suggest(relay_mode='tcp')[0]['latency'] == 20
        assert suggest(relay_mode='udp', max_latency=50) == []
        query = {'group': 'turn', 'mode': 'latency', 'filters': {'relay_mode': 'tcp', 'max_latency': 50}}
        body = {'format': 'txt', 'suffix': '$latency_ms ms', 'recommendation': query}
        assert client.post('/api/export', json=body).raise_for_status().text.endswith('#20 ms\n')

        mode, delay, status = 'tcp', 0, 'failed'
        run()
        assert suggest(relay_mode='tcp') == []
        assert suggest(relay_mode='stun')[0]['latency'] == 180


def test_relay_mode_ranking_pages_and_exports(tmp_path):
    hosts = ['192.0.2.1', '192.0.2.2']

    async def probe(node, settings, level):
        index = hosts.index(node.host)
        return example_result(node, delays[index], status) | {
            'level': level, 'scope': 'turn:' + mode,
            'jitter': delays[index] / 10,
            'data': {'target': {'relay_mode': mode}, 'samples': []}}

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        content = '\n'.join(f'turn://{host}:3478' for host in hosts)
        client.post('/api/import', json={'content': content}).raise_for_status()

        def run():
            task = client.post('/api/tasks', json={'group': 'turn_relay'}).raise_for_status().json()
            assert wait_for_task(client, task['task_id'])['state'] == 'completed'

        def listing(path='/api/suggestions', **params):
            if path == '/api/suggestions':
                params.setdefault('group', 'turn')
                params.setdefault('mode', 'latency')
            return client.get(path, params=params).raise_for_status().json()

        assert listing('/api/nodes', relay_mode='tcp', status='untested')['total'] == 0
        status = 'passed'
        for mode, delays in [('tcp', [20, 90]), ('echo', [80, 10]), ('stun', [30, 70])]:
            run()

        for selected, expected in [('echo', [10, 80]), ('tcp', [20, 90]), ('stun', [30, 70]), ('udp', [30, 70])]:
            filters = {'relay_mode': selected}
            for ranking in ('latency', 'stability', 'combined'):
                page = listing(**filters, mode=ranking, limit=1, offset=1)
                assert page['total'] == 2
                assert page['items'][0]['latency'] == expected[1]
            nodes = listing('/api/nodes', **filters, max_latency=50)['items']
            assert [row['latency'] for row in nodes] == expected[:1]
            if selected in ('echo', 'stun'):
                assert nodes[0]['relay_capabilities']['udp']['mode'] == selected
            direct = {'format': 'txt', 'suffix': '$latency_ms', 'filters': dict(filters, max_latency=50)}
            assert client.post('/api/export', json=direct).raise_for_status().text.endswith(f'#{expected[0]}\n')
            query = {'group': 'turn', 'mode': 'latency', 'filters': filters, 'limit': 1, 'all_matches': True}
            body = {'format': 'txt', 'suffix': '$latency_ms', 'recommendation': query}
            lines = client.post('/api/export', json=body).raise_for_status().text.splitlines()
            assert [int(line.split('#')[-1]) for line in lines] == expected
            assert [row['latency'] for row in listing(**filters, per_region_limit=1)['items']] == expected[:1]

        delays = [5, 6]
        task = client.post('/api/tasks', json={'group': 'turn_server'}).raise_for_status().json()
        assert wait_for_task(client, task['task_id'])['state'] == 'completed'
        services = listing(group='turn_server', relay_mode='echo')['items']
        assert [row['latency'] for row in services] == [5, 6]
        assert listing(relay_mode='echo')['items'][0]['latency'] == 10
        picked = {'ids': [row['id'] for row in services], 'relay_mode': 'echo', 'sort': 'latency', 'ascending': True}
        body = {'format': 'txt', 'suffix': '$latency_ms', 'filters': picked}
        lines = client.post('/api/export', json=body).raise_for_status().text.splitlines()
        assert [int(line.split('#')[-1]) for line in lines] == [10, 80]

        mode, status = 'echo', 'failed'
        run()
        assert listing(relay_mode='echo')['total'] == listing(relay_mode='udp')['total'] == 0
        assert listing(relay_mode='stun')['total'] == 2
        assert listing('/api/nodes', relay_mode='echo', status='failed')['total'] == 2
