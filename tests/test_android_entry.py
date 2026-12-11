from __future__ import annotations

import os
import socket
import sys
import threading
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


def test_dns_injection_and_fallback():
    import dns.resolver

    chosen = android_entry.update_dns(["8.8.8.8", "invalid-dns", "1.0.0.1", "8.8.8.8"])
    assert chosen == ["8.8.8.8", "1.0.0.1"]
    assert dns.resolver.default_resolver is not None
    assert list(dns.resolver.default_resolver.nameservers) == ["8.8.8.8", "1.0.0.1"]

    fallback = android_entry.update_dns([])
    assert fallback == ["223.5.5.5", "1.1.1.1"]
    assert list(dns.resolver.default_resolver.nameservers) == ["223.5.5.5", "1.1.1.1"]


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
