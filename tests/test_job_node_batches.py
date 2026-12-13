import asyncio

import pytest

from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.store import Store

def test_get_nodes_uses_one_query_and_preserves_node_credentials(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([
        parse_one("turn://alice:secret@one.example.test:3478", "turn"),
        parse_one("turn://bob:password@two.example.test:3478", "turn"),
    ])["ids"]
    store.node_action([ids[1]], "delete", [])
    connect = store.connect
    calls = []

    def traced_connect(*args, **kwargs):
        calls.append(True)
        return connect(*args, **kwargs)

    monkeypatch.setattr(store, "connect", traced_connect)
    nodes = store.get_nodes([ids[0], ids[1], 999_999])
    assert list(nodes) == [ids[0]]
    assert nodes[ids[0]].config["username"] == "alice"
    assert nodes[ids[0]].config["password"] == "secret"
    assert len(calls) == 1

@pytest.mark.asyncio
async def test_detect_prefetches_node_configs_in_bounded_batches(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([
        parse_one(f"turn://user:password@node{i}.example.test:3478") for i in range(65)
    ])["ids"]
    task_id = store.create_task("detect", {})
    loaded_batches = []
    loaded_individually = []
    get_nodes = store.get_nodes
    get_node = store.get_node

    def traced_get_nodes(node_ids, *args, **kwargs):
        loaded_batches.append(list(node_ids))
        return get_nodes(node_ids, *args, **kwargs)

    def traced_get_node(node_id, *args, **kwargs):
        loaded_individually.append(node_id)
        return get_node(node_id, *args, **kwargs)

    monkeypatch.setattr(store, "get_nodes", traced_get_nodes)
    monkeypatch.setattr(store, "get_node", traced_get_node)

    async def probe(node, settings, level):
        return {"scope": "turn:standard", "level": level, "status": "passed", "latency": 1,
                "speed": None, "success_rate": 100, "jitter": 0, "score": 80, "data": {"samples": []}}

    settings = Settings()
    manager = TaskManager(store, probe=probe)
    results = await manager.detect(task_id, {}, "turn", "standard", settings, asyncio.Event(), ids,
                                  {"total": 0, "done": 0, "succeeded": 0, "failed": 0})

    assert len(results) == len(ids)
    batch_size = min(32, settings.turn_concurrency)
    assert [len(batch) for batch in loaded_batches] == [
        min(batch_size, len(ids) - offset) for offset in range(0, len(ids), batch_size)
    ]
    assert sorted(node_id for batch in loaded_batches for node_id in batch) == sorted(ids)
    assert loaded_individually == []


@pytest.mark.asyncio
async def test_detect_refreshes_nodes_after_previous_probe_finishes(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([
        parse_one(f"turn://node{i}.example.test:3478") for i in range(2)
    ])["ids"]
    task_id = store.create_task("detect", {})
    started = asyncio.Event()
    release = asyncio.Event()
    probed_hosts = []

    async def probe(node, settings, level):
        probed_hosts.append(node.host)
        if len(probed_hosts) == 1:
            started.set()
            await release.wait()
        return {"scope": "turn:standard", "level": level, "status": "passed",
                "latency": 1, "speed": None, "success_rate": 100, "jitter": 0,
                "score": 80, "data": {"samples": []}}

    settings = Settings(turn_concurrency=1)
    manager = TaskManager(store, probe=probe)
    progress = {"total": 0, "done": 0, "succeeded": 0, "failed": 0}
    detection = asyncio.create_task(manager.detect(
        task_id, {}, "turn", "standard", settings, asyncio.Event(), ids, progress))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        node_by_host = {node.host: node_id for node_id, node in store.get_nodes(ids).items()}
        current_id = node_by_host[probed_hosts[0]]
        stale_ids = [node_id for node_id in ids if node_id != current_id]
        await store.run_async(store.node_action, stale_ids, "delete", [])
    finally:
        release.set()

    results = await detection
    assert len(probed_hosts) == 1
    assert len(results) == 1
