"""Deterministically interleave SQLite transactions instead of sleeping in workers."""
import asyncio

import pytest

from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.store import Store


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path)
    db.initialize()
    db.set_settings({"app": Settings(two_stage_speedtest=False, top_n=1).model_dump()})
    return db


def sample(status="passed", score=88):
    return dict(scope="cdn:test", level="http", status=status, score=score, latency=40,
                speed=10, success_rate=100 if status == "passed" else 0, jitter=0, data={"samples": []})


def ranked(nid, rid, rank=1, **origin):
    return {"scope": "cdn:test", "node_id": nid, "result_id": rid, "rank": rank, **origin}


def finish(store, task, *items):
    store.finish_task(task, "completed", {"recommendation_scopes": ["cdn:test"], "recommendations": list(items)})


def saved_ranks(store):
    with store.connect() as db:
        return [tuple(r) for r in db.execute(
            "SELECT node_id,result_id,ranking FROM recommendations WHERE scope='cdn:test' ORDER BY node_id"
        )]


@pytest.mark.parametrize("status", ["failed", "passed"])
def test_old_task_cannot_rank_reused_result_id(store, status):
    nid = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]
    old_task, new_task = [store.create_task("detect", {}) for _ in range(2)]
    old_result = store.save_result(nid, old_task, sample())
    assert old_result is not None
    assert store.update_node(nid, {"port": 8443})
    assert store.history(nid) == []
    new_result = store.save_result(nid, new_task, sample(status, 72 if status == "passed" else 0))
    assert new_result == old_result, (
        "未触发测速结果编号复用，当前测试无法证明该竞争条件已被覆盖"
    )
    if status == "passed":
        finish(store, new_task, ranked(nid, new_result, 3))
    else:
        store.finish_task(new_task, "completed", {})
    finish(store, old_task, ranked(nid, old_result))

    assert saved_ranks(store) == ([(nid, new_result, 3)] if status == "passed" else [])
    current = store.list_nodes({"ids": [nid]})["items"][0]
    assert current["status"] == status
    assert current["rank"] == (3 if status == "passed" else None)
    assert store.task(old_task)["report"]["recommendations"] == []


@pytest.mark.parametrize("state", ["completed", "cancelled", "running"])
def test_wrong_task_cannot_claim_passing_result_without_id_reuse(store, state):
    foreign, own = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2)])["ids"]
    owner, caller = [store.create_task("detect", {}) for _ in range(2)]
    foreign_result = store.save_result(foreign, owner, sample())
    current_result = store.save_result(own, caller, sample())
    assert foreign_result != current_result
    store.task_update(owner, state="running")
    if state != "running":
        store.finish_task(owner, state, {})
    finish(store, caller, ranked(foreign, foreign_result, 2), ranked(own, current_result))
    assert saved_ranks(store) == [(own, current_result, 1)]
    assert [r["node_id"] for r in store.task(caller)["report"]["recommendations"]] == [own]


@pytest.mark.parametrize("change", ["edit", "delete", "disable", "metadata"])
async def test_change_after_ranking_before_commit(store, monkeypatch, change):
    nid = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]

    async def probe(*args):
        return sample()

    manager = TaskManager(store, probe=probe)
    original = manager.compare

    async def interleave(*args, **kwargs):
        comparison = await original(*args, **kwargs)
        assert comparison[1][0]["node_id"] == nid
        if change in {"delete", "disable"}:
            store.node_action([nid], change, [])
        else:
            assert store.update_node(nid, {"host": "192.0.2.2"} if change == "edit" else {"notes": "keep"})
        return comparison

    monkeypatch.setattr(manager, "compare", interleave)
    tid = store.create_task("detect", {"ids": [nid]})
    await manager.execute(tid, asyncio.Event())
    task = store.task(tid)
    assert task["state"] == "completed" and task["done"] == 1
    row = task["report"]["results"][0]
    if change == "metadata":
        assert row["status"] == "passed" and saved_ranks(store) == [(nid, row["result_id"], 1)]
    else:
        assert saved_ranks(store) == []
        assert task["report"]["recommendations"] == []
        if change in {"edit", "delete"}:
            assert row["status"] == "skipped" and row["failure"] == "node_changed"
            assert row.get("result_id") is None and row.get("score") is None
            assert task["succeeded"] == 0 and task["failed"] == 1


async def test_valid_history_can_win_but_reused_baseline_cannot_rewrite_new_rank(store):
    a, b = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2)])["ids"]
    owner, current, replacement = [store.create_task("detect", {}) for _ in range(3)]
    original = store.save_result(a, owner, sample())
    finish(store, owner, ranked(a, original, 4))
    row = sample(score=60) | {"node_id": b, "node_name": "B"}
    row["result_id"] = store.save_result(b, current, row)
    _, ranks, _, _ = await TaskManager(store).compare([row], Settings(top_n=1, update_policy="top"))
    assert [(r["node_id"], r["result_id"]) for r in ranks] == [(a, original)]
    finish(store, current, *ranks)
    assert saved_ranks(store) == [(a, original, 1)]

    # Remove both tail rows so the baseline id becomes available again.
    assert store.update_node(b, {"port": 8443})
    assert store.update_node(a, {"port": 8443})
    new_id = store.save_result(a, replacement, sample())
    assert new_id == original
    finish(store, replacement, ranked(a, new_id, 2))
    finish(store, current, *ranks)
    assert saved_ranks(store) == [(a, new_id, 2)]


def test_failed_result_cannot_be_recommended_even_by_its_owner(store):
    nid = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]
    tid = store.create_task("detect", {})
    rid = store.save_result(nid, tid, sample("failed", 0))
    finish(store, tid, ranked(nid, rid))
    assert saved_ranks(store) == []
    assert store.list_nodes({"recommended": True})["total"] == 0


async def test_edit_before_comparison_does_not_consume_a_top_slot(store, monkeypatch):
    a, b = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2)])["ids"]

    async def probe(node, *args):
        return sample(score=99 if node.id == a else 75)

    manager = TaskManager(store, probe=probe)
    original = manager.compare

    async def interleave(*args, **kwargs):
        assert store.update_node(a, {"port": 8443})
        return await original(*args, **kwargs)

    monkeypatch.setattr(manager, "compare", interleave)
    tid = store.create_task("detect", {"ids": [a, b]})
    await manager.execute(tid, asyncio.Event())
    task = store.task(tid)
    assert task["state"] == "completed" and task["done"] == 2
    assert store.recommendation_ranks("cdn:test") == {b: 1}
    assert {r["node_id"]: r["status"] for r in task["report"]["results"]} == {a: "skipped", b: "passed"}
    assert task["succeeded"] == task["failed"] == 1


def test_current_only_task_report_disallows_reused_edited_and_superseded_results(tmp_path):
    from fastapi.testclient import TestClient
    from nodemaster.api import create_app

    app = create_app(tmp_path)
    with TestClient(app) as client:
        db = app.state.store
        ids = db.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2, 3, 4)])["ids"]
        task = db.create_task("detect", {})
        results = db.save_results_batch([(nid, task, sample()) for nid in ids])
        rows = [{"node_id": nid, "result_id": rid, "status": "passed", "score": 88, "proxy_suspected": True}
                for nid, rid in zip(ids, results, strict=True)]
        db.finish_task(task, "completed", {"results": rows, "recommendation_scopes": ["cdn:test"],
                       "recommendations": [ranked(nid, rid, nid) for nid, rid in zip(ids, results, strict=True)]},
                       progress={"done": 4, "total": 4, "succeeded": 4, "failed": 0})
        path = f"/api/tasks/{task}"
        history = client.get(path).raise_for_status().json()
        assert db.update_node(ids[0], {"notes": "metadata only"})
        db.node_action([ids[1]], "delete", [])
        assert db.update_node(ids[-1], {"port": 8443})
        new = db.create_task("detect", {})
        assert db.save_result(ids[-1], new, sample()) == results[-1]
        db.save_result(ids[2], new, sample("failed", 0))
        db.finish_task(new, "completed", {})
        live = client.get(path + "?current_results_only=true").raise_for_status().json()
        assert (live["done"], live["succeeded"], live["failed"]) == (4, 1, 3)
        report = live["report"]
        assert [r["status"] for r in report["results"]] == ["passed", "skipped", "skipped", "skipped"]
        assert [r["node_id"] for r in report["recommendations"]] == [ids[0]]
        assert all(r.get("result_id") is None and not r.get("proxy_suspected") for r in report["results"][1:])
        assert client.get(path).raise_for_status().json() == history  # review still shows the original round


@pytest.mark.parametrize("remaining", [None, "failed"])
async def test_removed_current_pass_cannot_renumber_an_existing_baseline(store, remaining):
    a, b, c = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2, 3)])["ids"]
    owner, current = [store.create_task("detect", {}) for _ in range(2)]
    original = store.save_result(a, owner, sample())
    finish(store, owner, ranked(a, original, 4))
    row = sample(score=60) | {"node_id": b, "node_name": "B"}
    row["result_id"] = store.save_result(b, current, row)
    if remaining:
        store.save_result(c, current, sample(remaining, 0))
    comparison, ranks, scopes, _ = await TaskManager(store).compare([row], Settings(top_n=1, update_policy="top"), current)
    assert ranks == [ranked(a, original, task_id=owner)] and scopes == ["cdn:test"]
    assert store.update_node(b, {"port": 8443})
    store.finish_task(current, "completed", {"recommendation_scopes": scopes, "recommendations": ranks,
                                             "comparison": comparison, "results": [row]})
    assert saved_ranks(store) == [(a, original, 4)]
    report = store.task(current)["report"]
    assert report["recommendations"] == report["recommendation_scopes"] == []
    assert report["comparison"][0]["rank_changes"] == []
    assert report["comparison"][0]["recommendations_kept"]


@pytest.mark.parametrize("origin", ["wrong", "newer"])
def test_explicit_origin_must_be_a_matching_earlier_completed_task(store, origin):
    a, b = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2)])["ids"]
    other, caller, owner = [store.create_task("detect", {}) for _ in range(3)]
    store.finish_task(other, "completed", {})
    foreign = store.save_result(a, owner, sample())
    finish(store, owner, ranked(a, foreign, 4))
    own = store.save_result(b, caller, sample())
    assert foreign != own
    finish(store, caller, ranked(a, foreign, task_id=other if origin == "wrong" else owner), ranked(b, own, 2))
    assert saved_ranks(store) == [(a, foreign, 4), (b, own, 2)]
    assert store.task(caller)["report"]["recommendations"] == [ranked(b, own, 2)]
