import threading

import httpx
import pytest
from fastapi import HTTPException

from nodemaster import api


class RequestChunks:
    def __init__(self, *chunks, length=None):
        self.headers = {} if length is None else {"content-length": length}
        self.chunks = chunks

    async def stream(self):
        for chunk in self.chunks:
            yield chunk


async def test_request_body_chunk_boundaries_and_declared_length():
    assert await api.read_limited_body(RequestChunks(b"a", b"", b"bc", length="003"), 3) == b"abc"
    for request in (RequestChunks(b"ab", b"cd"), RequestChunks(b"", length="4"), RequestChunks(length="")):
        with pytest.raises(HTTPException) as exc:
            await api.read_limited_body(request, 3)
        assert exc.value.status_code == 413


@pytest.mark.parametrize("filters", [
    {"ids": [True]}, {"ids": [0]}, {"ids": [1.5]}, {"ids": "null"}, {"ids": [2**63]},
    {"source_ids": [0]}, {"source": 2**63}, {"source": 0}, {"port": 65536}, {"port": 443.5},
    {"min_score": True}, {"min_success": 101}, {"min_quality_score": "100.5"}, {"family": 4.5},
])
def test_filters_reject_out_of_range_or_ambiguous_values(filters):
    with pytest.raises(HTTPException) as exc:
        api.check_filters(filters)
    assert exc.value.status_code == 422


def test_filters_keep_valid_numeric_strings_and_empty_selection():
    assert api.check_filters({"ids": "[]", "source": "1", "port": "65535", "min_success": "99.5"}) == {
        "ids": [], "source": 1, "port": 65535, "min_success": 99.5,
    }
    assert api.check_filters({"ids": [1, 2**63 - 1]})["ids"] == [1, 2**63 - 1]


async def test_import_parses_batch_off_event_loop_and_normalizes_tags(tmp_path, monkeypatch):
    app = api.create_app(tmp_path)
    event_loop = threading.get_ident()
    threads = []
    parse = api.parse_payload

    def record_parse(*args):
        threads.append(threading.get_ident())
        return parse(*args)

    monkeypatch.setattr(api, "parse_payload", record_parse)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/api/import", json={
            "kind": "cdn", "name": "batch", "tags": [" test ", "", "test"],
            "content": "\n".join(f"node{i}.example.test" for i in range(1001)),
        })
        report = response.raise_for_status().json()
        assert report["added"] == 1001 and report["source_id"] > 0
        assert len(threads) == 1 and threads[0] != event_loop
        assert app.state.store.list_nodes({}, 1)["items"][0]["tags"] == ["test"]


async def test_large_body_decoding_is_offloaded_to_worker():
    event_loop = threading.get_ident()
    observed = []

    def decode(payload):
        observed.append(threading.get_ident())
        return len(payload)

    assert await api._decode_body(b"x" * (64 * 1024), decode) == 64 * 1024
    assert observed and observed[0] != event_loop


@pytest.mark.parametrize("filters", [
    {"per_region_limit": 5001}, {"per_region_limit": "999999999999999999999999999"},
    {"ids": "[" + "9" * 5001 + "]"},
])
def test_filters_bound_batch_limits_and_reject_unusable_ids(filters):
    with pytest.raises(HTTPException) as exc:
        api.check_filters(filters)
    assert exc.value.status_code == 422


async def test_import_long_single_line_and_record_cap_return_422(tmp_path):
    app = api.create_app(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        # 140 KiB single-line payload previously triggered _csv.Error (HTTP 500) in guess_format
        res_long = await client.post("/api/import", json={
            "kind": "nodes", "format": "auto", "content": "a" * 140_000,
        })
        assert res_long.status_code == 200
        assert res_long.json()["added"] == 0 and res_long.json()["errors"]

        # 140 KiB single-line comma payload triggers csv.Error in text_records -> must convert to 422, not 500
        res_long_csv = await client.post("/api/import", json={
            "kind": "nodes", "format": "auto", "content": "a" * 140_000 + ",b",
        })
        assert res_long_csv.status_code == 422

        res_huge = await client.post("/api/import", json={
            "kind": "cdn", "format": "txt", "content": "\n".join(["192.0.2.1"] * 20_001),
        })
        assert res_huge.status_code == 422

        # Whitespace-only source name must NOT create an orphan source
        res_ws = await client.post("/api/import", json={
            "kind": "cdn", "name": "   ", "content": "192.0.2.1\n",
        })
        assert res_ws.status_code == 200
        assert "source_id" not in res_ws.json()
        assert app.state.store.list_sources() == []


async def test_overflow_ids_and_empty_dev_port_never_return_500(tmp_path, monkeypatch):
    monkeypatch.setenv("NODEMASTER_DEV_PORT", "")
    app = api.create_app(tmp_path)
    huge = 2**63
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        # Empty NODEMASTER_DEV_PORT must not crash local_guard with ValueError(int(""))
        health = await client.get("/api/health", headers={"Origin": "http://127.0.0.1:8765"})
        assert health.status_code == 200

        # Path IDs > int64 max must return 422 instead of SQLite OverflowError 500
        for method, path in [
            ("GET", f"/api/nodes/{huge}"),
            ("POST", f"/api/nodes/{huge}/configuration"),
            ("POST", f"/api/nodes/{huge}/ip-quality"),
            ("DELETE", f"/api/schedules/{huge}"),
            ("POST", f"/api/schedules/{huge}/run"),
            ("DELETE", f"/api/sources/{huge}"),
            ("POST", f"/api/sources/{huge}/refresh"),
            ("POST", f"/api/sources/{huge}/reset-eliminated"),
            ("GET", f"/api/tasks/{huge}"),
            ("POST", f"/api/tasks/{huge}/cancel"),
        ]:
            resp = await client.request(method, path)
            assert resp.status_code == 422, (method, path, resp.status_code)

        # Request body IDs > int64 max or bools must return 422
        assert (await client.post("/api/tasks", json={"kind": "detect", "ids": [huge]})).status_code == 422
        assert (await client.post("/api/tasks", json={"kind": "detect", "ids": [True]})).status_code == 422
        assert (await client.post("/api/nodes/actions", json={"ids": [huge], "action": "enable"})).status_code == 422
        assert (await client.post("/api/nodes/restore", json={"ids": [huge]})).status_code == 422
        assert (await client.post("/api/nodes/purge", json={"ids": [huge], "confirm": True})).status_code == 422
