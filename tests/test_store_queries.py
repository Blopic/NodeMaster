from contextlib import contextmanager

from nodemaster.nodes import parse_one
from nodemaster.store import Store


def test_listing_keeps_count_and_page_in_one_wal_snapshot(tmp_path, monkeypatch):
    reader = Store(tmp_path)
    reader.initialize()
    writer = Store(tmp_path)
    writer.initialize()
    first = reader.import_nodes([parse_one("one.example.test", "cdn")])["ids"]
    connect = reader.connect
    writes = []

    def insert_before_page(sql):
        if sql.startswith("SELECT n.id,n.name") and not writes:
            writes.append(writer.import_nodes([parse_one("two.example.test", "cdn")])["added"])

    @contextmanager
    def traced_connect(write=False):
        with connect(write) as db:
            db.set_trace_callback(insert_before_page)
            yield db

    monkeypatch.setattr(reader, "connect", traced_connect)
    listing = reader.list_nodes({}, limit=1)
    assert writes == [1]
    assert listing["total"] == 1
    assert [row["id"] for row in listing["items"]] == first
    assert reader.list_nodes({})["total"] == 2


def test_pagination_total_for_full_short_empty_and_unbounded_pages(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one(f"node{i}.example.test", "cdn") for i in range(3)])["ids"]
    for limit, offset in [(2, 0), (2, 2), (2, 5), (0, 0), (-1, 0), (-1, 1), (-1, 5)]:
        listing = store.list_nodes({}, limit=limit, offset=offset)
        assert listing["total"] == len(ids)
        expected = ids[::-1][offset:][:limit if limit >= 0 else None]
        assert [item["id"] for item in listing["items"]] == expected


def test_post_filtered_negative_offset_is_clamped_to_first_page(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([
        parse_one(f"turn://node{i}.example.test:3478", "turn") for i in range(3)
    ])["ids"]

    task_id = store.create_task("detect", {})
    store.save_results_batch([(node_id, task_id, {
        "scope": "turn:relay", "level": "full", "status": "passed",
        "data": {"target": {"relay_mode": "echo"}, "samples": []},
    }) for node_id in ids])
    store.finish_task(task_id, "completed", {})
    listing = store.list_nodes({"relay_mode": "echo"}, limit=2, offset=-1)

    assert listing["total"] == 3
    assert [item["id"] for item in listing["items"]] == ids[::-1][:2]
    filtered = store.list_nodes({"relay_mode": "echo", "per_region_limit": 3}, limit=2, offset=-1)
    assert [item["id"] for item in filtered["items"]] == ids[::-1][:2]


def test_relay_history_fetches_only_latest_completed_rows_per_transport(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    node_id = store.import_nodes([parse_one("turn://one.example.test:3478", "turn")])["ids"][0]
    for mode, level, state in [("tcp", "full", "completed"), ("echo", "full", "completed"),
                               ("stun", "full", "completed"), ("tcp", "full", "completed"),
                               ("echo", "full", "cancelled"), ("tcp", "quick", "completed")]:
        task_id = store.create_task("detect", {})
        store.save_result(node_id, task_id, {
            "scope": "turn:relay", "level": level, "status": "failed",
            "data": {"target": {"relay_mode": mode}, "samples": [{"error": str(task_id)}]},
        })
        store.task_update(task_id, state=state)

    with store.connect() as db:
        factory = db.row_factory
        fetched = []

        def count_rows(cursor, row):
            fetched.append(1)
            return factory(cursor, row)

        db.row_factory = count_rows
        caps = store.relay_capabilities([node_id], connection=db)[node_id]
    assert [(key, entry["mode"], entry["error"]) for key, entry in caps.items()] == [
        ("tcp", "tcp", "4"), ("udp", "stun", "3"),
    ]
    assert len(fetched) == 2


def test_recommendation_lookup_index_upgrades_existing_database_in_place(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    node_id = store.import_nodes([parse_one("one.example.test", "cdn")])["ids"][0]
    task_id = store.create_task("detect", {})
    result_id = store.save_result(node_id, task_id, {
        "scope": "cdn", "level": "http", "status": "passed", "data": {},
    })
    store.finish_task(task_id, "completed", {})
    with store.connect(write=True) as db:
        db.execute("DROP INDEX IF EXISTS recommendations_node_result")
        db.execute("INSERT INTO recommendations VALUES('cdn',?,?,1)", (node_id, result_id))
        version = db.execute("PRAGMA user_version").fetchone()[0]

    store.initialize()
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
        plan = db.execute("EXPLAIN QUERY PLAN SELECT ranking FROM recommendations "
                          "WHERE node_id=? AND result_id=?", (node_id, result_id))
        assert any("recommendations_node_result" in row[3] for row in plan)
    assert store.list_nodes({"recommended": True})["items"][0]["rank"] == 1


def test_get_nodes_batches_connection_and_preserves_deleted_filter_and_secrets(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([
        parse_one("turn://alice:secret@one.example.test:3478", "turn"),
        parse_one("turn://bob:other@two.example.test:3478", "turn"),
    ])['ids']
    with store.connect(write=True) as db:
        db.execute("UPDATE nodes SET deleted='2026-12-13T00:00:00+00:00' WHERE id=?", (ids[1],))

    connect = store.connect
    opened = []

    @contextmanager
    def counted_connect(write=False):
        opened.append(write)
        with connect(write) as db:
            yield db

    monkeypatch.setattr(store, "connect", counted_connect)
    nodes = store.get_nodes([ids[0], ids[1], ids[0], 999_999])
    assert list(nodes) == [ids[0]]
    assert nodes[ids[0]].config["password"] == "secret"
    assert nodes[ids[0]] == store.get_node(ids[0])
    assert store.get_nodes([ids[1]]) == {}
    assert store.get_nodes([ids[1]], include_deleted=True)[ids[1]].config["username"] == "bob"
    # The bulk read itself uses a single read connection for its whole ID set.
    assert opened == [False, False, False, False]


def test_get_nodes_rejects_non_sqlite_integer_ids(tmp_path):
    store = Store(tmp_path)
    for invalid in ([True], [0], [-1], [2**63], [1.5]):
        try:
            store.get_nodes(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid node ids accepted: {invalid!r}")
