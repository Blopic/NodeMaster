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
