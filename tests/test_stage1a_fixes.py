import asyncio
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.probes import cdn_sample
from nodemaster.quality import QualityService
from nodemaster.store import Store


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path)
    value.initialize()
    value.set_settings({'app': Settings(two_stage_speedtest=False).model_dump()})
    return value


def result(status='passed', ip='192.0.2.1'):
    return {'scope': 'cdn:stage1a', 'level': 'http', 'status': status,
            'latency': 10, 'speed': 5, 'success_rate': 100 if status == 'passed' else 0,
            'jitter': 0, 'score': 80, 'data': {'samples': [{'resolved_ip': ip, 'error': 'connection_refused'}]}}


def ranking(nid, rid, rank=1):
    return {'scope': 'cdn:stage1a', 'node_id': nid, 'result_id': rid, 'rank': rank}


def finish(store, tid, rankings):
    store.finish_task(tid, 'completed', {'recommendation_scopes': ['cdn:stage1a'], 'recommendations': rankings})


@pytest.mark.parametrize('old_status,new_status', [('failed', 'passed'), ('passed', 'failed')])
def test_older_finish_preserves_latest_and_lifecycle(store, old_status, new_status):
    nid = store.import_nodes([parse_one('192.0.2.1', 'cdn')])['ids'][0]
    older, newer = [store.create_task('detect', {}) for _ in range(2)]
    old_rid = store.save_result(nid, older, result(old_status))
    new_rid = store.save_result(nid, newer, result(new_status, '192.0.2.2'))
    finish(store, newer, [ranking(nid, new_rid)])
    with store.connect() as db:
        before = dict(db.execute('SELECT * FROM nodes WHERE id=?', (nid,)).fetchone())
    finish(store, older, [ranking(nid, old_rid)])
    with store.connect() as db:
        after = dict(db.execute('SELECT * FROM nodes WHERE id=?', (nid,)).fetchone())
        rec = db.execute('SELECT result_id FROM recommendations WHERE node_id=?', (nid,)).fetchone()
    for key in ('latest_id', 'quality_address', 'fail_streak', 'last_fail_counted', 'cooldown_until', 'lifecycle', 'enabled', 'disabled_by'):
        assert after[key] == before[key], key
    assert after['latest_id'] == new_rid
    if new_status == 'passed':
        assert rec['result_id'] == new_rid
    else:
        assert rec is None  # Even a supplied rank cannot promote a failed result.


def test_old_scope_finish_keeps_newer_rows_for_other_nodes_and_empty_tasks(store):
    ids = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2)])['ids']
    older, newer, empty = [store.create_task('detect', {}) for _ in range(3)]
    old_rid = store.save_result(ids[0], older, result())
    new_rid = store.save_result(ids[1], newer, result())
    finish(store, newer, [ranking(ids[1], new_rid)])
    finish(store, older, [ranking(ids[0], old_rid)])
    finish(store, empty, [])
    with store.connect() as db:
        assert {r[0] for r in db.execute('SELECT result_id FROM recommendations')} == {old_rid, new_rid}


async def test_compare_keeps_superseding_baseline(store):
    ids = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2)])['ids']
    older, newer = [store.create_task('detect', {}) for _ in range(2)]
    stale = result('failed') | {'node_id': ids[0], 'node_name': 'old', 'protocol': 'cdn'}
    stale['result_id'] = store.save_result(ids[0], older, stale)
    rid = store.save_result(ids[0], newer, result())
    finish(store, newer, [ranking(ids[0], rid)])
    fresh = result() | {'node_id': ids[1], 'node_name': 'fresh', 'protocol': 'cdn'}
    fresh['result_id'] = store.save_result(ids[1], older, fresh)
    _, rankings, _, _ = await TaskManager(store).compare([stale, fresh], Settings(update_policy='top'))
    assert {r['result_id'] for r in rankings} == {rid, fresh['result_id']}
    stale.update(status='passed', score=100)
    _, rankings, _, _ = await TaskManager(store).compare([stale, fresh], Settings(update_policy='top'))
    assert stale['result_id'] not in {r['result_id'] for r in rankings}


async def test_execute_startup_failure_is_terminal(store, monkeypatch):
    tid = store.create_task('detect', {})
    manager = TaskManager(store)
    original = store.task
    def fail_task(ident):
        if ident == tid:
            raise RuntimeError('startup failure')
        return original(ident)
    monkeypatch.setattr(store, 'task', fail_task)
    await manager.execute(tid, asyncio.Event())
    assert original(tid)['state'] == 'failed'


@pytest.mark.parametrize('light', [False, True])
async def test_workers_survive_execute_and_terminal_failures(store, monkeypatch, light):
    manager = TaskManager(store)
    original = manager.execute
    first = True
    async def execute(ident, event):
        nonlocal first
        if first:
            first = False
            raise RuntimeError('outside execute guard')
        await original(ident, event)
    monkeypatch.setattr(manager, 'execute', execute)
    original_terminal = manager._commit_terminal
    failed_once = False
    async def terminal(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError('terminal write failure')
        return await original_terminal(*args, **kwargs)
    monkeypatch.setattr(manager, '_commit_terminal', terminal)
    await manager.start()
    try:
        opts = {'ids': [999]} if light else {}
        await manager.enqueue('detect', opts)
        second = await manager.enqueue('detect', opts | {'fast': True})
        queue = manager.light_queue if light else manager.heavy_queue
        await asyncio.wait_for(queue.join(), 3)
        assert store.task(second)['state'] == 'completed'
        assert not (manager.light_worker if light else manager.worker).done()
    finally:
        await manager.close()


async def test_enqueue_cancel_during_create_registers_committed_task(store, monkeypatch):
    entered, release = Event(), Event()
    original = store.create_task
    def delayed(*args):
        tid = original(*args)
        entered.set()
        assert release.wait(3)
        return tid
    monkeypatch.setattr(store, 'create_task', delayed)
    manager = TaskManager(store)
    pending = asyncio.create_task(manager.enqueue('detect', {}))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        pending.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    with store.connect() as db:
        tid = db.execute('SELECT MAX(id) FROM tasks').fetchone()[0]
    assert tid in manager.cancel_events
    assert manager.heavy_queue.get_nowait() == tid
    manager.heavy_queue.task_done()
    await manager.close()


@pytest.mark.parametrize('permanent', [False, True])
async def test_periodic_flush_retries_without_losing_rows(store, monkeypatch, permanent):
    ids = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2)])['ids']
    flushed = asyncio.Event()
    saves = 0
    original = store.save_results_batch
    def save(rows):
        nonlocal saves
        saves += 1
        if saves == 1 or permanent:
            raise RuntimeError('temporary disk error')
        return original(rows)
    original_async = store.run_async
    async def run_async(operation, *args, **kwargs):
        try:
            return await original_async(operation, *args, **kwargs)
        finally:
            if operation == store.save_results_batch:
                flushed.set()
    monkeypatch.setattr(store, 'save_results_batch', save)
    monkeypatch.setattr(store, 'run_async', run_async)
    async def probe(node, settings, level):
        if node.id == ids[1]:
            await asyncio.wait_for(flushed.wait(), 2)
        return result(ip=node.host)
    manager = await TaskManager(store, probe=probe).start()
    try:
        tid = await manager.enqueue('detect', {'ids': ids})
        await asyncio.wait_for(manager.heavy_queue.join(), 4)
        assert store.task(tid)['state'] == ('failed' if permanent else 'completed')
        assert saves >= 2
        if not permanent:
            assert all(len(store.history(nid)) == 1 for nid in ids)
            assert store.task(tid)['done'] == 2
    finally:
        await manager.close()


@pytest.mark.parametrize('provider', ['ipinfo', 'ipwhois', 'ipquery'])
async def test_singleflight_waiters_receive_profiles_without_extra_fallback(store, provider, monkeypatch):
    store.set_settings({}, {'ipinfo_key': 'fixture'} if provider == 'ipinfo' else {})
    settings = Settings(quality_dbip_enabled=provider != 'ipquery', quality_location_fallback=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        service = QualityService(store, settings, client)
        calls = []
        async def query(ip, name, key, cfg):
            calls.append(name)
            await asyncio.sleep(0.05)
            data = {} if name == 'dbip' else {'country': 'US', 'datacenter': True}
            store.save_quality(ip, name, 'passed' if data else 'no_location', data, {})
            return ('passed' if data else 'no_location'), 1
        monkeypatch.setattr(service, 'query', query)
        a, b = await asyncio.gather(*(service.check('8.8.8.8', turn_type=True) for _ in range(2)))
    if provider == 'ipquery':
        assert a['profile']['location'] is b['profile']['location'] is None
    else:
        assert a['profile']['location']['country'] == b['profile']['location']['country'] == 'US'
    assert a['profile']['ip_type'] == b['profile']['ip_type'] != 'unknown'
    assert calls.count(provider) == 1
    if provider != 'ipquery':
        assert 'ipquery' not in calls
    else:
        assert len(calls) == 1
    assert sum(r['calls'] for r in (a, b)) == len(calls)


@pytest.mark.parametrize('empty', [False, True])
async def test_cdn_counts_delay_before_first_body_and_rejects_empty(empty):
    async def http(reader, writer):
        try:
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: ' + (b'0' if empty else b'8') + b'\r\n\r\n')
            await writer.drain()
            if not empty:
                await asyncio.sleep(0.08)
                writer.write(b'contents')
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
    async with await asyncio.start_server(http, '127.0.0.1', 0) as server:
        node = parse_one(f'127.0.0.1:{server.sockets[0].getsockname()[1]}', 'cdn')
        row = {}
        ok = await cdn_sample(node, Settings(cdn_scheme='http', download_bytes=8), row, None)
    assert ok is not empty
    if empty:
        assert row['error'] == 'empty_body'
        assert row['download_bytes'] == row['download_ms'] == 0
    else:
        assert row['download_ms'] >= 60
        assert 0 < row['speed_mbps'] < 0.01


def test_explicit_no_restore_applies_to_sourceless_import(store):
    node = parse_one('192.0.2.1', 'cdn')
    nid = store.import_nodes([node])['ids'][0]
    store.node_action([nid], 'delete', [])
    report = store.import_nodes([node], restore_deleted=False)
    assert report['excluded'] == 1 and report['restored'] == 0 and report['ids'] == []
    assert store.import_nodes([node], restore_deleted=True)['restored'] == 1


@pytest.mark.parametrize('cap', [None, 3])
def test_api_candidate_inheritance_and_cidr_override(tmp_path, cap):
    with TestClient(create_app(tmp_path, allowed_hosts=['testserver'])) as client:
        assert client.put('/api/settings', json={'max_candidates': 7}).status_code == 200
        extra = {} if cap is None else {'max_candidates': cap}
        source = client.post('/api/sources', json={'name': 'official', 'kind': 'official', 'format': 'cidr', 'content': 'both', **extra})
        assert source.status_code == 200
        assert source.json()['max_candidates'] == (7 if cap is None else cap)
        imported = client.post('/api/import', json={'name': 'sampled', 'format': 'cidr', 'content': '192.0.2.0/24', **extra})
        assert imported.status_code == 200
        assert imported.json()['added'] == (7 if cap is None else cap)
        sources = client.get('/api/sources').json()
        if isinstance(sources, dict):
            sources = sources['items']
        assert next(s for s in sources if s['name'] == 'sampled')['max_candidates'] == (7 if cap is None else cap)


def test_api_import_no_restore_and_manual_add_restore(tmp_path):
    with TestClient(create_app(tmp_path, allowed_hosts=['testserver'])) as client:
        payload = {'content': '192.0.2.1', 'kind': 'cdn'}
        nid = client.post('/api/import', json=payload).json()['ids'][0]
        client.post('/api/nodes/actions', json={'ids': [nid], 'action': 'delete', 'confirm': True})
        reply = client.post('/api/import', json=payload | {'restore_deleted': False})
        assert reply.status_code == 200 and reply.json()['excluded'] == 1
        reply = client.post('/api/nodes', json={'host': '192.0.2.1', 'protocol': 'cdn', 'port': 443})
        assert reply.status_code == 200 and reply.json()['restored'] == 1


def test_android_core_parity_normalizes_lines_and_reports_union(tmp_path):
    _check_android_repo = pytest.importorskip('scripts.verify_release')._check_android_repo
    desktop, android = tmp_path / 'desktop', tmp_path / 'android'
    for root in (desktop, android):
        (root / 'frontend/src').mkdir(parents=True)
        (root / 'nodemaster').mkdir()
    (desktop / 'frontend/src/App.vue').write_bytes(b'<template/>\r\n')
    (android / 'frontend/src/App.vue').write_bytes(b'<template/>\n')
    for root in (desktop, android):
        (root / 'nodemaster/store.py').write_text('shared = True\n', encoding='utf-8')
        (root / 'nodemaster/api.py').write_text(str(root), encoding='utf-8')
    parity = next(r for r in _check_android_repo(desktop, android) if r.name == 'android:core_parity')
    assert parity.ok
    (android / 'frontend/src/extra.ts').write_text('extra', encoding='utf-8')
    (android / 'nodemaster/store.py').write_text('drift', encoding='utf-8')
    (desktop / 'nodemaster/jobs.py').write_text('missing', encoding='utf-8')
    parity = next(r for r in _check_android_repo(desktop, android) if r.name == 'android:core_parity')
    assert not parity.ok
    assert all(path in parity.detail for path in ('frontend/src/extra.ts', 'nodemaster/store.py', 'nodemaster/jobs.py'))


async def test_commit_lock_serializes_both_queues_through_finish(store, monkeypatch):
    manager = TaskManager(store)
    original_compare = manager.compare
    original_finish = store.finish_task
    entered, release, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    first_compare = True
    second_compared = False
    def finish_task(*args, **kwargs):
        assert manager._commit_lock.locked()
        assert manager.lifecycle_lock.locked()
        return original_finish(*args, **kwargs)
    async def compare(*args):
        nonlocal first_compare, second_compared
        if first_compare:
            first_compare = False
            entered.set()
            await release.wait()
        else:
            second_compared = True
        assert manager._commit_lock.locked()
        assert not manager.lifecycle_lock.locked()
        return await original_compare(*args)
    original_execute = manager.execute
    async def execute(tid, event):
        if store.task(tid)['options'].get('ids'):
            second_started.set()
        return await original_execute(tid, event)
    monkeypatch.setattr(manager, 'compare', compare)
    monkeypatch.setattr(manager, 'execute', execute)
    monkeypatch.setattr(store, 'finish_task', finish_task)
    await manager.start()
    try:
        await manager.enqueue('detect', {})
        await asyncio.wait_for(entered.wait(), 2)
        await manager.enqueue('detect', {'ids': [999]})
        await asyncio.wait_for(second_started.wait(), 2)
        await asyncio.sleep(0.03)
        assert not second_compared
        release.set()
        await asyncio.wait_for(asyncio.gather(manager.heavy_queue.join(), manager.light_queue.join()), 3)
        assert second_compared
    finally:
        release.set()
        await manager.close()


@pytest.mark.parametrize('action', ['cancel', 'close'])
async def test_cancel_and_close_do_not_wait_for_commit_lock(store, action):
    manager = await TaskManager(store).start()
    await manager._commit_lock.acquire()
    try:
        tid = await manager.enqueue('detect', {})
        async with asyncio.timeout(2):
            while store.task(tid)['state'] != 'running':
                await asyncio.sleep(0.01)
        if action == 'cancel':
            assert await asyncio.wait_for(manager.cancel(tid), 2)
            await asyncio.wait_for(manager.heavy_queue.join(), 2)
            assert store.task(tid)['state'] == 'cancelled'
        else:
            await asyncio.wait_for(manager.close(), 2)
            assert store.task(tid)['state'] == 'interrupted'
    finally:
        manager._commit_lock.release()
        if manager.worker is not None:
            await manager.close()


@pytest.mark.parametrize('fail_step', ['task_update', 'task_events_batch'])
async def test_partial_persist_retry_is_idempotent_no_duplicate_results_or_progress(store, monkeypatch, fail_step):
    ids = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2)])['ids']
    saved_order = []
    emitted_events = []
    failed_once = False
    flushed = asyncio.Event()

    orig_save = store.save_results_batch
    orig_update = store.task_update
    orig_events = store.task_events_batch

    def tracked_save(rows):
        saved_order.extend(node_id for node_id, _, _ in rows)
        return orig_save(rows)

    def tracked_update(ident, **kwargs):
        nonlocal failed_once
        if fail_step == 'task_update' and kwargs.get('done', 0) > 0 and not failed_once:
            failed_once = True
            flushed.set()
            raise RuntimeError('transient task_update error')
        return orig_update(ident, **kwargs)

    def tracked_events(ident, events):
        nonlocal failed_once
        if fail_step == 'task_events_batch' and any(name == 'progress' for name, _ in events) and not failed_once:
            failed_once = True
            flushed.set()
            raise RuntimeError('transient task_events_batch error')
        emitted_events.extend(data['node_id'] for name, data in events if name == 'progress')
        return orig_events(ident, events)

    monkeypatch.setattr(store, 'save_results_batch', tracked_save)
    monkeypatch.setattr(store, 'task_update', tracked_update)
    monkeypatch.setattr(store, 'task_events_batch', tracked_events)

    async def probe(node, settings, level):
        if node.id == ids[1]:
            await asyncio.wait_for(flushed.wait(), 3)
        return result(ip=node.host)

    manager = await TaskManager(store, probe=probe).start()
    try:
        tid = await manager.enqueue('detect', {'ids': ids})
        await asyncio.wait_for(manager.heavy_queue.join(), 5)
        task_row = store.task(tid)
        assert task_row['state'] == 'completed'
        assert task_row['total'] == 2 and task_row['done'] == 2 and task_row['succeeded'] == 2
        assert sorted(saved_order) == sorted(ids) and len(saved_order) == 2
        assert sorted(emitted_events) == sorted(ids) and len(emitted_events) == 2
        assert all(len(store.history(nid)) == 1 for nid in ids)
    finally:
        await manager.close()


def test_interleaved_result_ids_older_task_preserves_newer_task_recommendation(store):
    ids = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2, 3)])['ids']
    older = store.create_task('detect', {})
    newer = store.create_task('detect', {})
    rid1 = store.save_result(ids[0], older, result())
    rid2 = store.save_result(ids[1], newer, result())
    rid3 = store.save_result(ids[2], older, result())
    assert rid1 < rid2 < rid3
    finish(store, newer, [ranking(ids[1], rid2)])
    finish(store, older, [ranking(ids[0], rid1, 1), ranking(ids[2], rid3, 2)])
    with store.connect() as db:
        rec_ids = {r[0] for r in db.execute('SELECT result_id FROM recommendations WHERE scope=?', ('cdn:stage1a',))}
    assert rid2 in rec_ids and {rid1, rid2, rid3} == rec_ids


async def test_post_commit_backfill_failure_retries_idempotently_without_unique_conflict(store, monkeypatch):
    ids = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2)])['ids']
    backfill_calls = 0
    first_backfill_failed = asyncio.Event()
    orig_backfill = store._backfill_offline_locations

    def flaky_backfill(ips):
        nonlocal backfill_calls
        backfill_calls += 1
        if backfill_calls == 1:
            first_backfill_failed.set()
            raise RuntimeError('transient offline geo backfill failure')
        return orig_backfill(ips)

    monkeypatch.setattr(store, '_backfill_offline_locations', flaky_backfill)

    async def probe(node, settings, level):
        if node.id == ids[1]:
            await asyncio.wait_for(first_backfill_failed.wait(), 3)
        return result(ip=node.host)

    manager = await TaskManager(store, probe=probe).start()
    try:
        tid = await manager.enqueue('detect', {'ids': ids})
        await asyncio.wait_for(manager.heavy_queue.join(), 5)
        task_row = store.task(tid)
        assert task_row['state'] == 'completed'
        assert task_row['total'] == 2 and task_row['done'] == 2 and task_row['succeeded'] == 2
        assert backfill_calls >= 2
        assert all(len(store.history(nid)) == 1 for nid in ids)
    finally:
        await manager.close()


async def test_cross_scope_superseded_candidate_does_not_empty_recommendations(store):
    a_id, b_id, c_id = store.import_nodes([parse_one(f'192.0.2.{i}', 'cdn') for i in (1, 2, 3)])['ids']
    t1, t2, t3 = [store.create_task('detect', {}) for _ in range(3)]
    r1 = store.save_result(b_id, t1, result() | {'score': 70})
    finish(store, t1, [ranking(b_id, r1, 1)])

    r2_row = result() | {'score': 95, 'node_id': a_id, 'node_name': 'A', 'protocol': 'cdn'}
    r2_row['result_id'] = store.save_result(a_id, t2, r2_row)
    r4_row = result() | {'score': 60, 'node_id': c_id, 'node_name': 'C', 'protocol': 'cdn'}
    r4_row['result_id'] = store.save_result(c_id, t2, r4_row)

    # T3 completes A in a different scope (:fast), advancing A.latest_id past r2
    r3_fast = result() | {'scope': 'cdn:stage1a:fast', 'score': 50}
    r3 = store.save_result(a_id, t3, r3_fast)
    store.finish_task(t3, 'completed', {'recommendation_scopes': ['cdn:stage1a:fast'],
                                        'recommendations': [{'scope': 'cdn:stage1a:fast', 'node_id': a_id, 'result_id': r3, 'rank': 1}]})

    cfg = Settings(update_policy='top', top_n=1)
    # Case 1: T2 only had superseded A -> recommendations for B must stay intact
    _, rankings_only_a, scopes_only_a, _ = await TaskManager(store).compare([r2_row], cfg)
    store.finish_task(t2, 'completed', {'recommendation_scopes': scopes_only_a, 'recommendations': rankings_only_a})
    with store.connect() as db:
        recs_after_1 = list(db.execute('SELECT node_id, result_id FROM recommendations WHERE scope=?', ('cdn:stage1a',)))
        a_latest = db.execute('SELECT latest_id FROM nodes WHERE id=?', (a_id,)).fetchone()['latest_id']
    assert [(r['node_id'], r['result_id']) for r in recs_after_1] == [(b_id, r1)]
    assert a_latest == r3

    # Case 2: T2 had superseded A (95) + fresh C (60) vs baseline B (70) with top_n=1 -> B wins, recommendations never emptied
    _, rankings_ac, scopes_ac, _ = await TaskManager(store).compare([r2_row, r4_row], cfg)
    assert [(r['node_id'], r['result_id']) for r in rankings_ac] == [(b_id, r1)]
    store.finish_task(t2, 'completed', {'recommendation_scopes': scopes_ac, 'recommendations': rankings_ac})
    with store.connect() as db:
        recs_after_2 = list(db.execute('SELECT node_id, result_id FROM recommendations WHERE scope=?', ('cdn:stage1a',)))
    assert [(r['node_id'], r['result_id']) for r in recs_after_2] == [(b_id, r1)]
