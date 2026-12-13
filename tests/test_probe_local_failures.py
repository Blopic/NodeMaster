import asyncio
import errno
import socket

import httpx
import pytest

from nodemaster.config import Settings
from nodemaster.nodes import parse_one
from nodemaster.probe_proxy import ProbeProxyError, close_probe_stream, local_probe_error, settle_task
from nodemaster.probes import ObservedUdp, RelayReceiver, classify, relay_peer, turn_sample
from nodemaster.store import classify_failure_tier
from nodemaster.turn_tcp import _classify_doh_error, close as close_turn_tcp


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (errno.ENETDOWN, "local_network_unavailable"),
        (errno.ENETUNREACH, "local_network_unavailable"),
        (errno.EMFILE, "local_resource_exhausted"),
        (errno.ENFILE, "local_resource_exhausted"),
        (errno.ENOBUFS, "local_resource_exhausted"),
        (errno.ENOMEM, "local_resource_exhausted"),
        (errno.EADDRNOTAVAIL, "local_resource_exhausted"),
    ],
)
def test_local_os_errors_have_distinct_probe_categories(code, expected):
    error = OSError(code, "simulated local failure")
    assert local_probe_error(error) == expected
    assert classify(error) == expected


@pytest.mark.parametrize("error", ["local_network_unavailable", "local_resource_exhausted"])
def test_local_probe_failures_do_not_increase_node_failure_streak(error):
    result = {"samples": [{"error": error}]}
    assert classify_failure_tier("failed", result) == ("env", 0)


def test_remote_errors_and_proxy_errors_keep_existing_categories():
    assert classify(ConnectionRefusedError(errno.ECONNREFUSED, "remote refused")) == "network_error"
    assert classify(TimeoutError()) == "timeout"
    assert classify(socket.gaierror(socket.EAI_NONAME, "unknown host")) == "dns_failed"
    assert classify(ProbeProxyError("proxy_connect_rejected")) == "proxy_connect_rejected"
    assert _classify_doh_error(httpx.ConnectTimeout("remote timeout")) == "timeout"
    assert _classify_doh_error(httpx.ConnectError("remote refused")) == "network_error"


async def test_udp_transport_errors_keep_local_categories():
    row = {}
    protocol = ObservedUdp(("127.0.0.1", 3478), None, None, 60, 30, observed=row)
    protocol.error_received(OSError(errno.ENETDOWN, "interface unavailable"))
    assert row["local_transport_error"] == "local_network_unavailable"

    receiver = RelayReceiver(("127.0.0.1", 3478), "echo")
    receiver.error_received(OSError(errno.EMFILE, "file descriptors exhausted"))
    assert receiver.error == "local_resource_exhausted"
    assert receiver.received.result() is False


@pytest.mark.parametrize("probe", [relay_peer, turn_sample])
async def test_empty_dns_results_raise_resolution_error_not_index_error(monkeypatch, probe):
    loop = asyncio.get_running_loop()

    async def no_addresses(*args, **kwargs):
        return []

    monkeypatch.setattr(loop, "getaddrinfo", no_addresses)
    if probe is relay_peer:
        with pytest.raises(socket.gaierror):
            await relay_peer("peer.example", 3478, 0.1)
    else:
        node = parse_one("stun://peer.example:3478")
        with pytest.raises(socket.gaierror):
            await turn_sample(node, Settings(connect_timeout=0.1), "quick", {}, 0, None)


class _Transport:
    def __init__(self):
        self.abort_calls = 0

    def abort(self):
        self.abort_calls += 1


class _SlowWriter:
    def __init__(self):
        self.transport = _Transport()
        self.closed = False
        self.wait_forever = asyncio.Event()

    def close(self):
        self.closed = True

    async def wait_closed(self):
        await self.wait_forever.wait()


@pytest.mark.parametrize("closer", [close_probe_stream, close_turn_tcp])
async def test_stream_close_timeout_aborts_transport(closer):
    writer = _SlowWriter()
    await closer(writer)
    assert writer.closed
    assert writer.transport.abort_calls == 1


@pytest.mark.parametrize("closer", [close_probe_stream, close_turn_tcp])
async def test_stream_close_propagates_cancellation_and_aborts(closer):
    writer = _SlowWriter()
    task = asyncio.create_task(closer(writer))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert writer.transport.abort_calls == 1


async def test_cancelled_background_task_is_joined():
    waiting = asyncio.Event()

    async def background():
        await waiting.wait()

    task = asyncio.create_task(background())
    await settle_task(task)
    assert task.cancelled()
