import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

from nodemaster.store import Store


def test_store_instances_share_write_lock_for_the_same_database(tmp_path):
    first = Store(tmp_path)
    second = Store(tmp_path / "nested" / "..")

    assert first._write_lock is second._write_lock


def test_connections_use_ten_second_busy_timeout(tmp_path):
    store = Store(tmp_path)
    store.initialize()

    with store.connect() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 10_000


def test_run_async_offloads_sync_store_call_from_event_loop(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    event_loop_thread = threading.get_ident()

    async def run():
        worker_thread = await store.run_async(threading.get_ident)
        return worker_thread

    assert asyncio.run(run()) != event_loop_thread
def test_concurrent_writes_from_two_store_instances_share_database(tmp_path):
    first = Store(tmp_path)
    second = Store(tmp_path)
    first.initialize()

    def write_many(store, prefix):
        for index in range(30):
            store.set_settings({f"{prefix}-{index}": index})

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(write_many, first, "first"),
                   workers.submit(write_many, second, "second")]
        for future in futures:
            future.result()

    with first.connect() as db:
        assert db.execute("SELECT count(*) FROM settings").fetchone()[0] == 60
