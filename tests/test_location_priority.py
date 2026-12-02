import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from nodemaster.config import Settings
from nodemaster.nodes import parse_one
from nodemaster.offline_geo import COUNTRY_FILENAME
from nodemaster.quality import quality_profile
from nodemaster.store import Store

FIXTURES = Path(__file__).parent / 'fixtures' / 'offline_geo'


def _save_node(store: Store, host: str, endpoint: str, colo: str, latency: float,
               database_country: str, score: float) -> int:
    node_id = store.import_nodes([parse_one(host, 'cdn')])['ids'][0]
    task_id = store.create_task('detect', {})
    store.save_result(node_id, task_id, {
        'scope': 'cdn', 'level': 'http', 'status': 'passed', 'latency': latency,
        'speed': 10, 'success_rate': 100, 'jitter': 1, 'score': score,
        'data': {'samples': [{'resolved_ip': endpoint, 'success': True, 'cdn_colo': colo}]},
    })
    store.finish_task(task_id, 'completed', {})
    store.save_quality(endpoint, 'dbip', 'passed', {'country': database_country}, {})
    return node_id


def test_location_priority_defaults_to_edge_first_and_rejects_unknown_values():
    assert Settings().location_priority == 'edge_first'
    with pytest.raises(ValidationError):
        Settings(location_priority='prefer_whichever')


@pytest.mark.parametrize(
    ('priority', 'selected_country', 'filter_ids', 'regions', 'limited_ids', 'latency_ids', 'alternate_provider'),
    [
        ('edge_first', 'SG', {1}, [('HK', 1), ('JP', 1), ('SG', 1)], {1, 2, 3}, {1, 2, 3}, 'dbip'),
        ('database_first', 'US', {1, 2}, [('GB', 1), ('US', 2)], {2, 3}, {2, 3}, 'cloudflare'),
    ],
)
def test_location_priority_controls_main_and_auxiliary_region_behaviors(
    tmp_path, priority, selected_country, filter_ids, regions, limited_ids, latency_ids, alternate_provider
):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({'app': {'location_priority': priority}})
    ids = [
        _save_node(store, '8.8.8.8', '192.0.2.10', 'SIN', 80, 'US', 50),
        _save_node(store, '1.1.1.1', '192.0.2.11', 'NRT', 20, 'US', 95),
        _save_node(store, '9.9.9.9', '192.0.2.12', 'HKG', 60, 'GB', 75),
    ]

    selected = store.list_nodes({'workspace': 'cdn', 'country': [selected_country]})['items']
    assert {row['id'] for row in selected} == {ids[index - 1] for index in filter_ids}
    assert [(row['country'], row['count']) for row in store.node_regions('cdn')] == regions

    sorted_rows = store.list_nodes({'workspace': 'cdn', 'sort': 'region'})['items']
    assert [row['location']['country'] for row in sorted_rows] == [
        country for country, count in regions for _ in range(count)
    ]
    assert {row['id'] for row in store.list_nodes({'workspace': 'cdn', 'per_region_limit': 1})['items']} == limited_ids
    assert {row['id'] for row in store.list_nodes({
        'workspace': 'cdn', 'region_latency_limits': 'US:50'
    })['items']} == latency_ids

    primary = store.list_nodes({'workspace': 'cdn', 'ids': [ids[0]]})['items'][0]
    expected_main = 'US' if priority == 'database_first' else 'SG'
    assert primary['location']['country'] == expected_main
    assert primary['alternate_location']['provider'] == alternate_provider


def test_offline_provider_precedes_more_detailed_online_location(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({'app': {'location_priority': 'database_first'}})
    node_id = store.import_nodes([parse_one('8.8.8.8', 'cdn')])['ids'][0]
    store.save_quality('8.8.8.8', 'offline', 'passed', {'country': 'US'}, {})
    store.save_quality('8.8.8.8', 'dbip', 'passed',
                       {'country': 'GB', 'region': 'England', 'city': 'London'}, {})

    row = store.list_nodes({'ids': [node_id]})['items'][0]
    assert row['location'] == {'provider': 'offline', 'country': 'US', 'region': None, 'city': None}
    assert quality_profile(store.quality_profile_rows('8.8.8.8'))['location']['provider'] == 'offline'


@pytest.mark.parametrize('trigger', ['import', 'speed_result'])
def test_existing_offline_mmdb_backfills_quality_record_on_import_or_speed_result(tmp_path, trigger):
    geo = tmp_path / 'geo'
    geo.mkdir()
    shutil.copyfile(FIXTURES / 'GeoIP2-Country-Test.mmdb', geo / COUNTRY_FILENAME)
    store = Store(tmp_path)
    store.initialize()

    if trigger == 'import':
        store.import_nodes([parse_one('81.2.69.160', 'cdn')])
    else:
        node_id = store.import_nodes([parse_one('cdn.example.org', 'cdn')])['ids'][0]
        task_id = store.create_task('detect', {})
        store.save_result(node_id, task_id, {
            'scope': 'cdn', 'level': 'http', 'status': 'passed', 'latency': 20,
            'speed': 10, 'success_rate': 100, 'jitter': 1, 'score': 90,
            'data': {'samples': [{'resolved_ip': '81.2.69.160', 'success': True, 'cdn_colo': 'SIN'}]},
        })

    offline = [row for row in store.quality('81.2.69.160') if row['provider'] == 'offline']
    assert offline and offline[0]['status'] == 'passed'
    assert offline[0]['data']['country'] == 'GB'


def test_existing_offline_mmdb_backfills_resolved_ip_from_partial_speed_result(tmp_path):
    geo = tmp_path / 'geo'
    geo.mkdir()
    shutil.copyfile(FIXTURES / 'GeoIP2-Country-Test.mmdb', geo / COUNTRY_FILENAME)
    store = Store(tmp_path)
    store.initialize()
    node_id = store.import_nodes([parse_one('cdn.example.org', 'cdn')])['ids'][0]
    task_id = store.create_task('detect', {})

    store.save_result(node_id, task_id, {
        'scope': 'cdn', 'level': 'http', 'status': 'partial', 'latency': None,
        'speed': None, 'success_rate': 50, 'jitter': None, 'score': None,
        'data': {'samples': [{'resolved_ip': '81.2.69.160', 'success': False, 'cdn_colo': 'SIN'}]},
    })

    offline = [row for row in store.quality('81.2.69.160') if row['provider'] == 'offline']
    assert offline and offline[0]['status'] == 'passed'
    assert offline[0]['data']['country'] == 'GB'
