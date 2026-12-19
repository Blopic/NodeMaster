from fastapi.testclient import TestClient

from nodemaster.api import create_app
from test_workflow import example_result, wait_for_task


def test_gist_membership_changes_invalidate_preview_and_protect_each_file(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        def active(scope, ids):
            return client.post("/api/nodes/gist-active", json={"scope": scope * 64, "ids": ids})

        a, b, c, d = client.post("/api/import", json={
            "kind": "cdn", "content": "192.0.2.1\n192.0.2.2\n192.0.2.3\n192.0.2.4", "tags": ["et-active"],
        }).raise_for_status().json()["ids"]
        url = "/api/nodes/retain"
        payload = {"filters": {"ids": [a]}}
        old = client.post(url, json=payload).raise_for_status().json()
        assert active("a", [b, c, c]).json() == {"protected": 2, "restored": 0}
        assert client.post(url, json=payload | {"token": old["token"]}).status_code == 409
        assert active("b", [c]).is_success and active("a", [b]).is_success
        assert active("a", [999]).status_code == 409
        assert active("a", [True]).status_code == 422
        assert active("a", [0]).status_code == 422
        assert active("a", [2**63]).status_code == 422
        assert client.post(url, json=payload | {"mode": "delete"}).json()["removed"] == 3
        preview = client.post(url, json=payload).raise_for_status().json()
        assert (preview["kept"], preview["removed"]) == (3, 1)
        client.post(url, json=payload | {"token": preview["token"]}).raise_for_status()
        rows = {n["id"]: n for n in client.app.state.store.list_nodes({}, -1)["items"]}
        assert {i for i in rows if rows[i]["enabled"]} == {a, b, c}
        assert rows[d]["disabled_by"] == "retain"
        assert active("a", [d]).json()["restored"] == 1
        assert active("b", []).json()["protected"] == 0
        assert client.post(url, json=payload).json()["removed"] == 2


def test_stale_targeted_recheck_never_reactivates_manual_or_legacy_disables(tmp_path):
    async def probe(node, settings, level):
        return example_result(node, 12)

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        store = client.app.state.store
        a, b, c, d = client.post("/api/import", json={
            "kind": "cdn", "content": "192.0.2.1\n192.0.2.2\n192.0.2.3\n192.0.2.4",
        }).raise_for_status().json()["ids"]
        filters = {"ids": [a]}
        with store.connect(write=True) as db:
            db.execute("UPDATE nodes SET lifecycle='quarantined' WHERE id=?", (b,))
        store.retain_nodes(filters, store.retain_nodes(filters, None)["token"])
        with store.connect(write=True) as db:
            db.execute("UPDATE nodes SET lifecycle='quarantined' WHERE id=?", (c,))
            db.execute("UPDATE nodes SET disabled_by=NULL WHERE id=?", (d,))
        client.post("/api/nodes/actions", json={"ids": [c], "action": "disable"}).raise_for_status()

        def detect(retest):
            task = client.post("/api/tasks", json={"group": "cdn", "ids": [b, c, d], "retest_retained": retest})
            result = wait_for_task(client, task.raise_for_status().json()["task_id"])
            assert result["state"] == "completed"
            return [r["node_id"] for r in result["report"]["results"]]

        assert detect(False) == []
        assert detect(True) == [b]
        rows = {n["id"]: n for n in store.list_nodes({}, -1)["items"]}
        assert rows[b]["disabled_by"] == "retain" and rows[b]["lifecycle"] == "active"
        assert store.set_gist_active("a" * 64, [b, c, d])["restored"] == 1
        assert detect(False) == [b]
        rows = {n["id"]: n for n in store.list_nodes({}, -1)["items"]}
        assert rows[b]["enabled"] and rows[b]["disabled_by"] is None
        assert not rows[c]["enabled"] and rows[c]["disabled_by"] == "manual"
        assert not rows[d]["enabled"] and rows[d]["disabled_by"] is None


def test_gist_active_restore_retained_false_protects_without_reactivating(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        store = client.app.state.store
        a, b = client.post("/api/import", json={
            "kind": "cdn", "content": "192.0.2.10\n192.0.2.11",
        }).raise_for_status().json()["ids"]
        # Retain only `a`, so `b` becomes enabled=0, disabled_by='retain'
        filters = {"ids": [a]}
        preview = client.post("/api/nodes/retain", json={"filters": filters}).raise_for_status().json()
        client.post("/api/nodes/retain", json={"filters": filters, "token": preview["token"]}).raise_for_status()
        rows = {n["id"]: n for n in store.list_nodes({}, -1)["items"]}
        assert not rows[b]["enabled"] and rows[b]["disabled_by"] == "retain"

        # Pre-push protection with restore_retained=False must protect `b` without reactivating it
        scope = "c" * 64
        res = client.post(
            "/api/nodes/gist-active",
            json={"scope": scope, "ids": [a, b], "restore_retained": False},
        ).raise_for_status().json()
        assert res == {"protected": 2, "restored": 0}
        rows = {n["id"]: n for n in store.list_nodes({}, -1)["items"]}
        assert not rows[b]["enabled"] and rows[b]["disabled_by"] == "retain"
        # Because `b` is protected in gist_active, a subsequent retain preview won't disable/remove it again
        assert client.post("/api/nodes/retain", json={"filters": filters}).raise_for_status().json()["removed"] == 0

        # Rolling back to [a] with restore_retained=False removes protection on `b` while leaving it disabled_by='retain'
        rb = client.post(
            "/api/nodes/gist-active",
            json={"scope": scope, "ids": [a], "restore_retained": False},
        ).raise_for_status().json()
        assert rb == {"protected": 1, "restored": 0}
        rows = {n["id"]: n for n in store.list_nodes({}, -1)["items"]}
        assert not rows[b]["enabled"] and rows[b]["disabled_by"] == "retain"

        # Default restore_retained=True still restores `b` after a committed push
        final = client.post(
            "/api/nodes/gist-active",
            json={"scope": scope, "ids": [a, b]},
        ).raise_for_status().json()
        assert final == {"protected": 2, "restored": 1}
        rows = {n["id"]: n for n in store.list_nodes({}, -1)["items"]}
        assert rows[b]["enabled"] and rows[b]["disabled_by"] is None


def test_soft_deleting_nodes_cleans_up_gist_active_rows(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        store = client.app.state.store
        a, b, c = client.post("/api/import", json={
            "kind": "cdn", "content": "192.0.2.21\n192.0.2.22\n192.0.2.23",
        }).raise_for_status().json()["ids"]
        scope = "d" * 64
        client.post("/api/nodes/gist-active", json={"scope": scope, "ids": [a, b, c]}).raise_for_status()

        # Soft-delete `b` via node_action("delete") -> gist_active must remove `b`
        client.post("/api/nodes/actions", json={"ids": [b], "action": "delete", "confirm": True}).raise_for_status()
        with store.connect() as db:
            remaining = [r[0] for r in db.execute("SELECT node_id FROM gist_active ORDER BY node_id").fetchall()]
        assert remaining == [a, c]

        # Soft-delete `c` via retain_nodes(mode="delete") -> gist_active must remove `c`
        preview = client.post("/api/nodes/retain", json={"filters": {"ids": [a]}, "mode": "delete"}).raise_for_status().json()
        client.post("/api/nodes/retain", json={"filters": {"ids": [a]}, "mode": "delete", "token": preview["token"]}).raise_for_status()
        with store.connect() as db:
            remaining2 = [r[0] for r in db.execute("SELECT node_id FROM gist_active ORDER BY node_id").fetchall()]
        assert remaining2 == [a]
