from __future__ import annotations

import asyncio
import importlib.util
import os
import socket
import sys
import threading
import types
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from nodemaster import android_entry
from nodemaster._compat_pydantic import CompatBaseModel, ValidationError, model_validator
from nodemaster.api import create_app
from nodemaster.config import Settings


@pytest.fixture
def clean_env(monkeypatch):
    keys = (
        "NODEMASTER_DATA_DIR",
        "NODEMASTER_PORT",
        "NODEMASTER_AUTH_TOKEN",
        "NODEMASTER_DEFAULT_CDN_CONCURRENCY",
        "NODEMASTER_DEFAULT_DOWNLOAD_CONCURRENCY",
        "NODEMASTER_DEFAULT_TURN_CONCURRENCY",
        "SSL_CERT_FILE",
    )
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        monkeypatch.delenv(k, raising=False)
    yield monkeypatch
    android_entry.stop_server()
    for k, val in saved.items():
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = val


def test_desktop_no_auth_token_keeps_local_access(tmp_path: Path, clean_env):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/summary").status_code == 200
        assert client.get("/api/maintenance/logs").status_code == 200
        assert client.get("/api/maintenance/logs").text == ""


def test_local_guard_optional_auth_cookie_and_stale_overwrite(tmp_path: Path, clean_env):
    clean_env.setenv("NODEMASTER_AUTH_TOKEN", "secret-token-alpha")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        # Health probe always allowed
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        # Unauthenticated requests rejected with 403
        assert client.get("/").status_code == 403
        assert client.get("/api/summary").status_code == 403
        assert client.get("/api/maintenance/logs").status_code == 403

        # Wrong token rejected with 403
        assert client.get("/?token=wrong-token", follow_redirects=False).status_code == 403

        # Valid token sets HttpOnly; SameSite=Strict cookie and redirects 302 to /
        # Even if a stale cookie from a previous run is sent, query token takes priority!
        client.cookies.set("nm_auth", "stale-old-token")
        resp = client.get("/?token=secret-token-alpha", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/"
        set_cookie = resp.headers.get("set-cookie", "")
        assert "nm_auth=secret-token-alpha" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "samesite=strict" in set_cookie.lower()

        # Subsequent API requests succeed with cookie
        assert client.get("/api/summary").status_code == 200
        assert client.get("/api/settings").status_code == 200

        # Maintenance logs redact active auth token
        log_file = tmp_path / "logs" / "app.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("line1\nleaked=secret-token-alpha\nline3\n", encoding="utf-8")
        log_resp = client.get("/api/maintenance/logs?lines=2&download=true")
        assert log_resp.status_code == 200
        assert "secret-token-alpha" not in log_resp.text
        assert "[REDACTED]" in log_resp.text
        assert "line3" in log_resp.text
        assert "line1" not in log_resp.text
        assert "attachment;" in log_resp.headers.get("content-disposition", "")


def test_mobile_default_concurrency_env_only_affects_defaults(clean_env):
    desktop = Settings()
    assert (desktop.cdn_concurrency, desktop.download_concurrency, desktop.turn_concurrency) == (10, 3, 6)

    clean_env.setenv("NODEMASTER_DEFAULT_CDN_CONCURRENCY", "6")
    clean_env.setenv("NODEMASTER_DEFAULT_DOWNLOAD_CONCURRENCY", "2")
    clean_env.setenv("NODEMASTER_DEFAULT_TURN_CONCURRENCY", "4")
    mobile = Settings()
    assert (mobile.cdn_concurrency, mobile.download_concurrency, mobile.turn_concurrency) == (6, 2, 4)

    # Explicit saved values override mobile defaults
    custom = Settings.model_validate({"cdn_concurrency": 15, "download_concurrency": 5, "turn_concurrency": 9})
    assert (custom.cdn_concurrency, custom.download_concurrency, custom.turn_concurrency) == (15, 5, 9)


def test_compat_multiple_and_inherited_after_model_validators():
    class BaseModelCheck(CompatBaseModel):
        a: int
        b: int

        @model_validator(mode="after")
        def check_base(self):
            if self.a < 0:
                raise ValueError("a must be >= 0")
            return self

    class ChildModelCheck(BaseModelCheck):
        c: int

        @model_validator(mode="after")
        def check_first(self):
            if self.b < self.a:
                raise ValueError("b must be >= a")
            return self

        @model_validator(mode="after")
        def check_second(self):
            if self.c != self.a + self.b:
                raise ValueError("c must equal a + b")
            return self

    ok = ChildModelCheck.model_validate({"a": 2, "b": 3, "c": 5})
    assert (ok.a, ok.b, ok.c) == (2, 3, 5)
    with pytest.raises(ValidationError):
        ChildModelCheck.model_validate({"a": -1, "b": 3, "c": 2})
    with pytest.raises(ValidationError):
        ChildModelCheck.model_validate({"a": 4, "b": 2, "c": 6})
    with pytest.raises(ValidationError):
        ChildModelCheck.model_validate({"a": 2, "b": 3, "c": 9})


def test_compat_pydantic_simulated_v1_field_validator_and_exit_url(monkeypatch):
    compat_path = Path(__file__).resolve().parents[1] / "nodemaster" / "_compat_pydantic.py"
    recorded: list[dict[str, object]] = []

    class FakeValidationError(ValueError):
        pass

    class FakeBaseModel:
        def __init__(self, **data):
            validators = getattr(self.__class__, "_fake_validators", [])
            for fields, fn in validators:
                for field_name in fields:
                    if field_name in data:
                        data[field_name] = fn(self.__class__, data[field_name])
            for k, v in data.items():
                setattr(self, k, v)

        @classmethod
        def parse_obj(cls, obj):
            return cls(**obj)

    def fake_validator(*fields, **kwargs):
        assert kwargs.get("allow_reuse") is True
        assert "check_fields" not in kwargs or kwargs["check_fields"] is not None

        def decorator(fn):
            assert not isinstance(fn, classmethod), "v1 compat layer must unwrap @classmethod"
            recorded.append({"fields": fields, "pre": kwargs.get("pre", False), "fn": fn})
            fn._fake_validator_fields = fields
            return classmethod(fn)

        return decorator

    def fake_root_validator(*args, **kwargs):
        def decorator(fn):
            return fn

        return decorator

    def fake_field(default=None, **kwargs):
        return default

    fake_pydantic = types.ModuleType("pydantic")
    fake_pydantic.__version__ = "1.10.17"
    fake_pydantic.BaseModel = FakeBaseModel
    fake_pydantic.Field = fake_field
    fake_pydantic.ValidationError = FakeValidationError
    fake_pydantic.validator = fake_validator
    fake_pydantic.root_validator = fake_root_validator

    monkeypatch.setitem(sys.modules, "pydantic", fake_pydantic)
    spec = importlib.util.spec_from_file_location("_test_compat_pydantic_v1_sim", compat_path)
    assert spec is not None and spec.loader is not None
    compat_v1 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compat_v1)

    assert compat_v1.PYDANTIC_V2 is False

    class SimulatedSettings(compat_v1.CompatBaseModel):
        model_config = compat_v1.ConfigDict(extra="forbid")

        @compat_v1.field_validator("exit_url", check_fields=None)
        @classmethod
        def validate_exit_url(cls, value: str) -> str:
            return Settings.validate_exit_url(value)

        @compat_v1.field_validator("tag", mode="before")
        @classmethod
        def normalize_tag(cls, value: str) -> str:
            return value.strip().lower()

    SimulatedSettings._fake_validators = [
        (item["fields"], item["fn"]) for item in recorded
    ]

    assert SimulatedSettings.Config.extra == "forbid"
    assert [item["pre"] for item in recorded] == [False, True]

    ok = SimulatedSettings.model_validate({"exit_url": "  https://api.ipify.org?format=json  ", "tag": "  CDN  "})
    assert ok.exit_url == "https://api.ipify.org?format=json"
    assert ok.tag == "cdn"

    for bad in (
        "http://api.ipify.org/",
        "https://127.0.0.1/",
        "https://127\u30020.0.1/",
        "https://localhost/",
        "https://api.ipify.org:8443/",
        "https://user:pass@api.ipify.org/",
    ):
        with pytest.raises(ValueError):
            SimulatedSettings.model_validate({"exit_url": bad})

    with pytest.raises(NotImplementedError):
        compat_v1.field_validator("exit_url", mode="wrap")


def test_settings_exit_url_and_patch_settings_validation(tmp_path: Path, clean_env):
    trimmed = Settings.model_validate({"exit_url": "  https://1.1.1.1/cdn-cgi/trace  "})
    assert trimmed.exit_url == "https://1.1.1.1/cdn-cgi/trace"

    with pytest.raises(ValidationError):
        Settings.model_validate({"exit_url": "http://127.0.0.1/"})

    with TestClient(create_app(tmp_path)) as client:
        bad_resp = client.patch("/api/settings", json={"exit_url": "https://127\u30020.0.1/"})
        assert bad_resp.status_code == 422

        ok_resp = client.patch("/api/settings", json={"exit_url": "  https://1.1.1.1/cdn-cgi/trace  "})
        assert ok_resp.status_code == 200
        assert ok_resp.json()["exit_url"] == "https://1.1.1.1/cdn-cgi/trace"


def test_dns_injection_and_fallback():
    import dns.resolver

    chosen = android_entry.update_dns(["8.8.8.8", "invalid-dns", "1.0.0.1", "8.8.8.8"])
    assert chosen == ["8.8.8.8", "1.0.0.1"]
    assert dns.resolver.default_resolver is not None
    assert list(dns.resolver.default_resolver.nameservers) == ["8.8.8.8", "1.0.0.1"]

    fallback = android_entry.update_dns([])
    assert fallback == ["223.5.5.5", "1.1.1.1"]
    assert list(dns.resolver.default_resolver.nameservers) == ["223.5.5.5", "1.1.1.1"]


async def test_network_switch_invalidates_even_same_dns_server(monkeypatch):
    from nodemaster.probes import cached_getaddrinfo

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(android_entry, "_LOOP", loop)
    address = "192.0.2.1"

    async def resolve(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(loop, "getaddrinfo", resolve)
    android_entry.update_dns(["192.0.2.53"])
    await asyncio.sleep(0)
    assert (await cached_getaddrinfo("relay.example.com", 3478))[0][1][0] == address
    address = "192.0.2.2"
    await asyncio.to_thread(android_entry.update_dns, ["192.0.2.53"])
    assert (await cached_getaddrinfo("relay.example.com", 3478))[0][1][0] == address


def test_duplicate_network_event_preserves_resolver(monkeypatch):
    import dns.resolver

    monkeypatch.setattr(dns.resolver, "default_resolver", None)
    android_entry.update_dns(["2001:db8::1", "192.0.2.1"])
    first = dns.resolver.default_resolver
    assert first is not None
    android_entry.update_dns(["2001:db8:0::1", "192.0.2.1", "192.0.2.1"])
    assert dns.resolver.default_resolver is first
    android_entry.update_dns(["192.0.2.1", "2001:db8::1"])
    assert dns.resolver.default_resolver is not first
    assert list(dns.resolver.default_resolver.nameservers) == ["192.0.2.1", "2001:db8::1"]


def test_listen_failure_releases_local_socket(monkeypatch):
    class FailingSocket(socket.socket):
        def listen(self, backlog):
            raise OSError("listen failed")

    sock = FailingSocket()
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    try:
        with pytest.raises(OSError, match="listen failed"):
            android_entry._bind_local_socket(0)
        assert sock.fileno() == -1
    finally:
        sock.close()


def test_ifaddr_selinux_guard(monkeypatch):
    import ifaddr

    android_entry._IFADDR_PATCHED = False

    def _boom(*args, **kwargs):
        raise PermissionError("SELinux denied netlink")

    monkeypatch.setattr(ifaddr, "get_adapters", _boom)
    android_entry._install_ifaddr_guard()
    assert ifaddr.get_adapters() == []


def test_android_entry_start_stop_restart_and_logging(tmp_path: Path, clean_env):
    # Occupy preferred port to test ephemeral fallback + NODEMASTER_PORT Origin guard alignment
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]

    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        token1 = "android-live-token-1"
        actual_port = android_entry.start_server(
            str(tmp_path),
            token1,
            dns_servers=["9.9.9.9"],
            preferred_port=busy_port,
        )
        assert actual_port != busy_port
        assert actual_port > 0
        assert android_entry.is_running() is True
        assert os.environ["NODEMASTER_PORT"] == str(actual_port)
        assert os.environ["NODEMASTER_DATA_DIR"] == str(tmp_path.resolve())
        assert os.environ["NODEMASTER_AUTH_TOKEN"] == token1

        # Calling start_server with a different session token while running must fail fast
        with pytest.raises(RuntimeError, match="different session"):
            android_entry.start_server(str(tmp_path), "different-token", preferred_port=actual_port)

        base = f"http://127.0.0.1:{actual_port}"
        with httpx.Client(base_url=base, trust_env=False, timeout=5.0) as client:
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/summary").status_code == 403

            boot = client.get(f"/?token={token1}", follow_redirects=False)
            assert boot.status_code == 302
            assert boot.headers["location"] == "/"

            cfg_resp = client.get("/api/settings", headers={"Origin": base})
            assert cfg_resp.status_code == 200
            cfg_data = cfg_resp.json()
            assert (cfg_data["cdn_concurrency"], cfg_data["download_concurrency"], cfg_data["turn_concurrency"]) == (6, 2, 4)

            print(f"hello-android-log token={token1}", flush=True)
            log_path = tmp_path / "logs" / "app.log"
            assert log_path.is_file()
            log_text = log_path.read_text(encoding="utf-8")
            assert "hello-android-log" in log_text
            assert token1 not in log_text
            assert "[REDACTED]" in log_text

            logs_http = client.get("/api/maintenance/logs?lines=50")
            assert logs_http.status_code == 200
            assert "hello-android-log" in logs_http.text
            assert token1 not in logs_http.text

        # Stop cleanly: verify return True, thread exited, and port released
        assert android_entry.stop_server(timeout=8.0) is True
        assert android_entry.is_running() is False
        assert android_entry._THREAD is None
        probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe_sock.bind(("127.0.0.1", actual_port))
        finally:
            probe_sock.close()

        # Quick restart with a brand-new token must succeed and reject old token
        token2 = "android-live-token-2"
        restarted_port = android_entry.start_server(str(tmp_path), token2, preferred_port=actual_port)
        assert restarted_port == actual_port
        with httpx.Client(base_url=f"http://127.0.0.1:{restarted_port}", trust_env=False, timeout=5.0) as client2:
            assert client2.get(f"/?token={token1}", follow_redirects=False).status_code == 403
            boot2 = client2.get(f"/?token={token2}", follow_redirects=False)
            assert boot2.status_code == 302
            assert client2.get("/api/summary").status_code == 200
        assert android_entry.stop_server(timeout=8.0) is True
    finally:
        android_entry.stop_server(timeout=8.0)
        sys.stdout = orig_out
        sys.stderr = orig_err
        blocker.close()


def test_stop_server_timeout_retains_state_and_blocks_restart(tmp_path: Path, clean_env):
    release = threading.Event()

    class _StubServer:
        should_exit = False
        force_exit = False

    def _stalled():
        release.wait(timeout=5.0)

    thread = threading.Thread(target=_stalled, daemon=True)
    thread.start()
    stub = _StubServer()

    with android_entry._LOCK:
        android_entry._SERVER = stub
        android_entry._THREAD = thread
        android_entry._ACTUAL_PORT = 18765
        android_entry._ACTIVE_TOKEN = "tok"
        android_entry._STOPPING = False

    try:
        # Stop times out while thread is still alive: must return False and retain state
        assert android_entry.stop_server(timeout=0.05) is False
        assert stub.should_exit is True
        assert stub.force_exit is True
        assert android_entry._STOPPING is True
        assert android_entry._THREAD is thread

        # Restarting while stopping must be rejected rather than launching a second backend
        with pytest.raises(RuntimeError, match="shutting down"):
            android_entry.start_server(str(tmp_path), "new-tok")

        # Once stalled thread exits, stop_server succeeds and clears all refs
        release.set()
        assert android_entry.stop_server(timeout=2.0) is True
        assert android_entry._THREAD is None
        assert android_entry._SERVER is None
        assert android_entry._STOPPING is False
    finally:
        release.set()
        thread.join(timeout=2.0)
        android_entry.stop_server(timeout=2.0)


def test_immediate_android_startup_failure_releases_socket_without_waiting_for_timeout(tmp_path, clean_env, monkeypatch):
    import time
    import uvicorn

    def crash(self, sockets=None):
        raise RuntimeError("simulated process exit before startup")

    monkeypatch.setattr(uvicorn.Server, "run", crash)
    monkeypatch.setattr(android_entry, "_configure_logging", lambda path: None)
    start = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="simulated process exit"):
            android_entry.start_server(str(tmp_path), "test-session", preferred_port=0)
        assert time.monotonic() - start < 5
        assert android_entry._SOCKET is None and android_entry._THREAD is None
        assert not android_entry.is_stopping()
    finally:
        android_entry.stop_server(2)


def test_task_notifications_suppress_unchanged_counts_and_allow_new_subscribers(monkeypatch):
    calls = []

    class Bridge:
        def onTaskActivity(self, *args):
            calls.append(args)

    class Clock:
        @staticmethod
        def monotonic():
            return 10.0

    monkeypatch.setattr(android_entry, "time", Clock)
    android_entry.set_callbacks(Bridge())
    try:
        current = {"active_count": 1, "task_id": 2**33, "kind": "detect", "done": 3, "total": 10}
        idle = {"active_count": 0}
        for event in (current, current, {**current, "done": 10}, {**current, "done": 10}, idle, idle):
            android_entry._handle_task_activity(event)
        assert len(calls) == 3 and calls[0][1] == 2**33 and calls[-1][0] == 0
        android_entry._handle_task_activity(current)
        android_entry.set_callbacks(Bridge())
        android_entry._handle_task_activity(current)
        assert len(calls) == 5
    finally:
        android_entry.set_callbacks(None)


def test_rapid_restart_drops_old_activity_and_cancel_drains_the_current_queue(tmp_path, clean_env, monkeypatch):
    import asyncio
    from nodemaster.nodes import parse_one

    monkeypatch.setattr(android_entry, "_configure_logging", lambda path: None)
    bridge_calls = []
    exits = []

    class Callbacks:
        def onTaskActivity(self, *args):
            bridge_calls.append(args)

        def onServerExited(self, reason):
            exits.append(reason)

    saved_handlers = []
    port = 0
    try:
        for iteration in range(3):
            android_entry.set_callbacks(Callbacks())
            port = android_entry.start_server(str(tmp_path), f"local-round-{iteration}", preferred_port=port)
            manager = android_entry._APP.state.manager
            loop = android_entry._LOOP
            assert loop is not None and loop.is_running()
            bridge_calls.clear()
            for old_callback in saved_handlers:
                old_callback({"active_count": 1, "task_id": 999, "kind": "detect", "total": 1})
            assert bridge_calls == []
            saved_handlers.append(manager.on_activity)
            started = threading.Event()

            async def slow_probe(*args):
                started.set()
                await asyncio.Event().wait()

            manager.probe = slow_probe
            ids = manager.store.import_nodes([parse_one(f"192.0.2.{i}", "cdn")
                                               for i in (2 * iteration + 1, 2 * iteration + 2)])["ids"]
            tids = [asyncio.run_coroutine_threadsafe(manager.enqueue("detect", {"ids": [nid]}), loop).result(5)
                    for nid in ids]
            assert started.wait(5)
            assert android_entry.cancel_active_tasks() == 2
            queue = manager.task_queue("detect", {"ids": ids[:1]})
            asyncio.run_coroutine_threadsafe(queue.join(), loop).result(5)
            assert [manager.store.task(t)["state"] for t in tids] == ["cancelled", "cancelled"]
            assert bridge_calls[0][0] == 1 and bridge_calls[-1][0] == 0
            assert android_entry.stop_server() and not android_entry.is_running()
            assert android_entry.cancel_active_tasks() == 0
        assert exits == []
    finally:
        android_entry.set_callbacks(None)
        android_entry.stop_server()
