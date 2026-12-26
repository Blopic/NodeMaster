"""Check how much ranking data a request reads and retains as well as the returned rows."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.nodes import parse_one
from nodemaster.store import Store


def seed(store):
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 31)])["ids"]
    task = store.create_task("detect", {})
    store.save_results_batch([(i, task, dict(scope="cdn:test", level="http", status="passed", latency=i,
        score=100-i, jitter=i, speed=1, success_rate=100, data={})) for i in ids])
    store.finish_task(task, "completed", {})
    return ids


@pytest.mark.parametrize("mode,cap", [("combined", 0), ("stability", 10), ("overall", 10), ("latency", 10)])
def test_full_ranking_hydrates_only_requested_page(tmp_path, monkeypatch, mode, cap):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        ids = seed(store)
        hydrate = store._hydrate_node_extras
        seen = []

        def trace(db, items, **kwargs):
            seen.extend(row["id"] for row in items)
            return hydrate(db, items, **kwargs)

        monkeypatch.setattr(store, "_hydrate_node_extras", trace)
        path = f"/api/suggestions?mode={mode}&per_region_limit={cap}&limit=3"
        for offset in (0, 3, 31):
            page = client.get(f"{path}&offset={offset}").raise_for_status().json()
            assert page["total"] == (cap or 30)
            assert [row["id"] for row in page["items"]] == ids[offset:offset+3]
            for row in page["items"]:
                assert "_country" not in row and row["source_names"] == []
                if mode in ("stability", "combined"):
                    assert row["combined_score"] > 0 and "stability" in row["recommendation_parts"]
        assert sorted(seen) == ids[:6]


def test_region_counts_are_reused_until_another_writer_changes_nodes(tmp_path, monkeypatch):
    reader, writer = Store(tmp_path), Store(tmp_path)
    reader.initialize()
    writer.initialize()
    ids = seed(writer)
    original = reader.connect
    queries = []

    @contextmanager
    def traced(*args, **kwargs):
        with original(*args, **kwargs) as db:
            db.set_trace_callback(lambda sql: queries.append(sql) if "GROUP BY" in sql.upper() else None)
            yield db

    monkeypatch.setattr(reader, "connect", traced)
    first = reader.node_regions("cdn")
    first[0]["count"] = -1
    tid = writer.create_task("detect", {})
    writer.task_event(tid, "progress", {"done": 1})
    assert reader.node_regions("cdn") == [{"country": None, "count": 30}]
    assert len(queries) == 1
    writer.node_action(ids[:2], "delete", [])
    assert reader.node_regions("cdn") == [{"country": None, "count": 28}]
    assert reader.node_regions("turn") == []


def test_parallel_requests_share_one_ranking_calculation(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        seed(store)
        original = store.list_nodes
        gate = Barrier(3)
        started, release = Event(), Event()
        calls = []

        def hold(*args, **kwargs):
            calls.append(1)
            started.set()
            assert release.wait(5)
            return original(*args, **kwargs)

        def fetch(offset):
            gate.wait(5)
            return client.get(f"/api/suggestions?mode=combined&limit=2&offset={offset}").raise_for_status().json()

        monkeypatch.setattr(store, "list_nodes", hold)
        with ThreadPoolExecutor(2) as executor:
            pages = [executor.submit(fetch, offset) for offset in (0, 2)]
            gate.wait(5)
            assert started.wait(5)
            release.set()
            assert [[r["id"] for r in page.result()["items"]] for page in pages] == [[1, 2], [3, 4]]
        assert len(calls) == 1


def test_ranking_cache_enforces_row_byte_and_entry_limits_and_retries_errors():
    from nodemaster.ranking import RankingCache, RankingEntry

    cache = RankingCache(max_rows=5, max_bytes=20, max_entries=3)
    version = 0
    calls = []

    def read(name, rows=2, size=4):
        def build():
            calls.append(name)
            return RankingEntry(rows, b"x" * size)
        return cache.get_or_build((version, name), build, lambda: version)

    for key in "abaca":
        read(key)
    assert calls == ["a", "b", "c"]
    read("b")  # least recently used, evicted by row count
    read("large", 6)
    read("large", 6)
    read("b")  # oversized entries must not evict useful rows
    assert calls[3:] == ["b", "large", "large"]
    for key in "xyx":
        read(key, 1, 12)
    assert calls[-3:] == ["x", "y", "x"]
    for key in "defgd":
        read(key, 1, 1)
    assert calls[-5:] == list("defgd")
    with pytest.raises(RuntimeError):
        cache.get_or_build((version, "fail"), lambda: (_ for _ in ()).throw(RuntimeError()), lambda: version)
    assert read("fail").count == 2
    version += 1
    assert read("fail", 3).count == 3
    assert calls[-2:] == ["fail", "fail"]


@pytest.mark.parametrize("mode,cap", [("combined", 0), ("stability", 10), ("overall", 10), ("latency", 0)])
def test_repeated_page_reuses_details_until_write(tmp_path, monkeypatch, mode, cap):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        ids = seed(store)
        pages = []
        hydrate = store._hydrate_node_extras

        def trace(db, items, **kwargs):
            pages.append([row["id"] for row in items])
            return hydrate(db, items, **kwargs)

        monkeypatch.setattr(store, "_hydrate_node_extras", trace)
        base = f"/api/suggestions?mode={mode}&per_region_limit={cap}"

        def read(offset=0, limit=3):
            return client.get(f"{base}&limit={limit}&offset={offset}").raise_for_status().json()

        first, second, shorter = read(), read(3), read(0, 2)
        assert first == read() and second == read(3) and shorter == read(0, 2)
        assert len(pages) == 3
        assert [r["id"] for r in shorter["items"]] == ids[:2]
        store.node_action([ids[0]], "disable", [])
        refreshed = read()
        assert [r["id"] for r in refreshed["items"]] == ids[1:4]
        assert read() == refreshed and len(pages) == 4


def test_page_order_and_details_use_one_snapshot_even_if_another_writer_commits(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        ids = seed(store)
        writer = Store(tmp_path)
        writer.initialize()
        real_page = store.ranked_page
        calls = []

        def interleave(db, page_ids, *args, **kwargs):
            if not calls:
                writer.node_action([ids[0]], "delete", [])
            calls.append(page_ids)
            return real_page(db, page_ids, *args, **kwargs)

        monkeypatch.setattr(store, "ranked_page", interleave)
        path = "/api/suggestions?mode=combined&limit=3"
        before, after, repeat = [client.get(path).raise_for_status().json() for _ in range(3)]
        assert before["total"] == 30 and [r["id"] for r in before["items"]] == ids[:3]
        assert after["total"] == 29 and [r["id"] for r in after["items"]] == ids[1:4]
        assert after == repeat and calls == [ids[:3], ids[1:4]]


@pytest.mark.parametrize("source", ["nodes", "task", "combined", "overall"])
def test_confirmed_export_keeps_endpoint_and_fields_in_one_read_snapshot(tmp_path, monkeypatch, source):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        nid = store.import_nodes([parse_one("turn://test:first-value@192.0.2.22:3478", "turn")])["ids"][0]
        task = store.create_task("detect", {})
        store.save_result(nid, task, dict(scope="turn:test", level="full", status="passed", latency=25,
                          score=90, jitter=2, success_rate=100, data={}))
        store.finish_task(task, "completed", {})
        body = {"format": "json", "sensitive": True, "confirm": True}
        if source == "task":
            body["task_id"] = task
        elif source != "nodes":
            body["recommendation"] = {"group": "turn", "mode": source}
        expected = client.post("/api/export", json=body).raise_for_status().json()
        assert "first-value" in str(expected)
        original = store.export_nodes
        edits = []

        def interleave(*args, **kwargs):
            edits.append(store.update_node(nid, {"port": 5349, "auth_password": "second-value"}))
            return original(*args, **kwargs)

        monkeypatch.setattr(store, "export_nodes", interleave)
        exported = client.post("/api/export", json=body).raise_for_status().json()
        assert edits == [True] and store.list_nodes({})["items"][0]["port"] == 5349
        assert exported == expected
