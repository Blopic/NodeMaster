import asyncio
from threading import Event

import pytest

from nodemaster.config import Settings
from nodemaster.jobs import TaskManager, complete_before_cancel
from nodemaster.nodes import parse_one
from nodemaster.store import Store


async def test_cancelled_commit_failure_is_logged(caplog):
    started = asyncio.Event()
    release = asyncio.Event()

    async def failing_commit():
        started.set()
        await release.wait()
        raise RuntimeError("database write failed")

    operation = asyncio.create_task(complete_before_cancel(failing_commit()))
    await started.wait()
    operation.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await operation

    assert "failed while cancellation was pending" in caplog.text


async def test_store_async_waits_for_thread_operation_before_propagating_cancel(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    entered, release = Event(), Event()

    def slow_write():
        entered.set()
        assert release.wait(3)
        return "committed"

    operation = asyncio.create_task(store.run_async(slow_write))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        operation.cancel()
        await asyncio.sleep(0.02)
        assert not operation.done()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await operation


async def test_cancelled_detection_finishes_inflight_result_and_progress_write(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    node_id = store.import_nodes([parse_one("192.0.2.76", "cdn")])["ids"][0]
    entered, release = Event(), Event()
    save_results = store.save_results_batch

    def delayed_save(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return save_results(*args, **kwargs)

    store.save_results_batch = delayed_save

    async def probe(node, settings, level):
        return {
            "scope": "cdn:cancellation", "level": "http", "status": "passed",
            "latency": 12.0, "speed": 5.0, "success_rate": 100.0, "jitter": None, "score": 80.0,
            "data": {"samples": [{"success": True, "resolved_ip": node.host}]},
        }

    manager = await TaskManager(store, probe=probe).start()
    ident = None
    try:
        ident = await manager.enqueue("detect", {"ids": [node_id], "group": "cdn"})
        assert await asyncio.to_thread(entered.wait, 2)
        assert await manager.cancel(ident)
        await asyncio.sleep(0.02)
        assert store.task(ident)["state"] == "running"
    finally:
        release.set()
        await manager.close()

    task = store.task(ident)
    assert task["state"] == "cancelled"
    assert task["done"] == 1
    assert store.history(node_id)[0]["task_state"] == "cancelled"


async def test_close_marks_running_task_as_interrupted(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    node_id = store.import_nodes([parse_one("192.0.2.77", "cdn")])["ids"][0]
    started = asyncio.Event()

    async def hanging_probe(node, settings, level):
        started.set()
        await asyncio.sleep(30)
        return {}

    manager = await TaskManager(store, probe=hanging_probe).start()
    ident = await manager.enqueue("detect", {"ids": [node_id], "group": "cdn"})
    await asyncio.wait_for(started.wait(), timeout=2)
    await manager.close()

    task = store.task(ident)
    assert task["state"] == "interrupted"


async def test_category_error_cancels_sibling_category_without_orphan_writes(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    cdn_id = store.import_nodes([parse_one("192.0.2.78", "cdn")])["ids"][0]
    turn_id = store.import_nodes([parse_one("turn:192.0.2.79:3478", "nodes")])["ids"][0]

    sibling_cancelled = asyncio.Event()
    turn_started = asyncio.Event()

    async def probe(node, settings, level):
        if node.protocol == "cdn":
            await asyncio.wait_for(turn_started.wait(), timeout=2)
            # Trigger an unexpected non-probe failure via store hook or CancelledError-free path
            return {
                "scope": "cdn:err", "level": "http", "status": "passed",
                "latency": 10.0, "speed": 5.0, "success_rate": 100.0, "jitter": None, "score": 80.0,
                "data": {"samples": [{"success": True, "resolved_ip": node.host}]},
            }
        turn_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise
        return {}

    orig_save = store.save_results_batch

    def failing_save(rows):
        if any(nid == cdn_id for nid, _, _ in rows):
            raise RuntimeError("disk full during cdn flush")
        return orig_save(rows)

    store.save_results_batch = failing_save
    manager = await TaskManager(store, probe=probe).start()
    try:
        ident = await manager.enqueue("detect", {"ids": [cdn_id, turn_id], "group": "all"})
        for _ in range(100):
            row = store.task(ident)
            if row["state"] in {"completed", "failed", "cancelled", "interrupted"}:
                break
            await asyncio.sleep(0.02)
        assert row["state"] == "failed"
        assert sibling_cancelled.is_set()
    finally:
        await manager.close()
