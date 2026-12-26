"""Android Chaquopy entrypoint for NodeMaster.

Starts and stops the FastAPI + Uvicorn local server inside a background thread
without desktop-only browser launch or stop-file polling.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
from typing import Any, Iterable, TextIO

DEFAULT_DNS_SERVERS = ("223.5.5.5", "1.1.1.1")
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 2
GRACEFUL_SHUTDOWN_TIMEOUT_SEC = 3
MOBILE_DEFAULT_CDN_CONCURRENCY = "6"
MOBILE_DEFAULT_DOWNLOAD_CONCURRENCY = "2"
MOBILE_DEFAULT_TURN_CONCURRENCY = "4"

_LOCK = threading.RLock()
_SERVER: Any = None
_APP: Any = None
_LOOP: asyncio.AbstractEventLoop | None = None
_THREAD: threading.Thread | None = None
_SOCKET: socket.socket | None = None
_ACTUAL_PORT: int | None = None
_ACTIVE_TOKEN: str = ""
_STOPPING: bool = False
_CALLBACKS: Any = None
_ACTIVITY_LOCK = threading.Lock()
_ACTIVITY_SESSION: object | None = None
_LAST_ACTIVITY_EMIT: float = 0.0
_LAST_ACTIVITY_KEY: tuple[int, int, str, int, int] | None = None
_LOG_PATH: Path | None = None
_LOG_WRITER: _RollingLogWriter | None = None
_ORIG_STDOUT: TextIO | None = None
_ORIG_STDERR: TextIO | None = None
_IFADDR_PATCHED = False


class _RollingLogWriter:
    """Single thread-safe size-capped rotating writer shared by stdout/stderr and logging."""

    def __init__(self, path: Path, max_bytes: int = LOG_MAX_BYTES, backup_count: int = LOG_BACKUP_COUNT):
        self.path = path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _rotate_if_needed(self, incoming: int) -> None:
        try:
            if not self.path.exists() or self.path.stat().st_size + incoming <= self.max_bytes:
                return
            for idx in range(self.backup_count, 0, -1):
                src = self.path if idx == 1 else self.path.with_name(f"{self.path.name}.{idx - 1}")
                dst = self.path.with_name(f"{self.path.name}.{idx}")
                if src.exists():
                    src.replace(dst)
        except OSError:
            pass

    def write_text(self, text: str) -> None:
        if not text:
            return
        token = _ACTIVE_TOKEN
        if token and token in text:
            text = text.replace(token, "[REDACTED]")
        data = text.encode("utf-8", errors="replace")
        with self._lock:
            self._rotate_if_needed(len(data))
            try:
                with open(self.path, "ab") as stream:
                    stream.write(data)
            except OSError:
                pass


class _RollingWriterLogHandler(logging.Handler):
    """Logging handler backed by the same _RollingLogWriter so rotation never races."""

    _nodemaster_android_log = True

    def __init__(self, writer: _RollingLogWriter):
        super().__init__()
        self._writer = writer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._writer.write_text(msg + "\n")
        except Exception:
            self.handleError(record)


class _TeeStream:
    """Mirrors writes to the original stream and the rolling app.log file."""

    def __init__(self, original: TextIO | None, writer: _RollingLogWriter):
        self._original = original
        self._writer = writer
        self.encoding = getattr(original, "encoding", "utf-8") or "utf-8"

    def write(self, data: str) -> int:
        text = data if isinstance(data, str) else str(data)
        self._writer.write_text(text)
        if self._original is not None:
            try:
                self._original.write(text)
            except Exception:
                pass
        return len(text)

    def flush(self) -> None:
        if self._original is not None:
            try:
                self._original.flush()
            except Exception:
                pass

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        if self._original is not None and hasattr(self._original, "fileno"):
            return self._original.fileno()
        raise OSError("Stream does not support fileno")


def _configure_logging(data_path: Path) -> Path:
    global _LOG_PATH, _LOG_WRITER, _ORIG_STDOUT, _ORIG_STDERR

    log_path = data_path / "logs" / "app.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _LOG_PATH = log_path

    if _ORIG_STDOUT is None:
        _ORIG_STDOUT = sys.stdout
    if _ORIG_STDERR is None:
        _ORIG_STDERR = sys.stderr

    writer = _RollingLogWriter(log_path)
    _LOG_WRITER = writer
    sys.stdout = _TeeStream(_ORIG_STDOUT, writer)
    sys.stderr = _TeeStream(_ORIG_STDERR, writer)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, "_nodemaster_android_log", False):
            root.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    handler = _RollingWriterLogHandler(writer)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    return log_path


def _normalize_dns_servers(dns_servers: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    if dns_servers is not None:
        for raw in dns_servers:
            text = str(raw).strip()
            if not text:
                continue
            try:
                ip = ipaddress.ip_address(text)
            except ValueError:
                continue
            cleaned = ip.compressed
            if cleaned not in result:
                result.append(cleaned)
    return result or list(DEFAULT_DNS_SERVERS)


def update_dns(dns_servers: Iterable[str] | None = None) -> list[str]:
    """Configure dnspython's default resolver without relying on /etc/resolv.conf."""
    # A new network can use the same DNS servers. Detach cached and in-flight
    # lookups on their owning event loop before the resolver's early return.
    loop = _LOOP
    if loop is not None and not loop.is_closed():
        from .probes import clear_dns_cache
        try:
            loop.call_soon_threadsafe(clear_dns_cache)
        except RuntimeError:
            pass  # The server shut down while handling the network callback.
    servers = _normalize_dns_servers(dns_servers)
    try:
        import dns.resolver  # type: ignore[import-untyped]

        current = dns.resolver.default_resolver
        if current is not None and list(current.nameservers) == servers:
            return servers
        resolver = dns.resolver.Resolver(configure=False)
        resolver.nameservers = list(servers)
        dns.resolver.default_resolver = resolver
    except Exception:
        logging.getLogger("nodemaster.android").debug("dnspython resolver injection skipped", exc_info=True)
    return servers


def _install_ifaddr_guard() -> None:
    """Guard ifaddr.get_adapters against Android 11+ SELinux netlink PermissionError/OSError."""
    global _IFADDR_PATCHED
    if _IFADDR_PATCHED:
        return
    try:
        import ifaddr  # type: ignore[import-untyped]
    except Exception:
        return

    original = getattr(ifaddr, "get_adapters", None)
    if not callable(original):
        return

    def _safe_get_adapters(*args: Any, **kwargs: Any):
        try:
            return original(*args, **kwargs)
        except OSError:
            logging.getLogger("nodemaster.android").warning(
                "ifaddr.get_adapters blocked by platform SELinux policy; falling back to empty adapter list"
            )
            return []

    ifaddr.get_adapters = _safe_get_adapters
    _IFADDR_PATCHED = True


def _bind_local_socket(preferred_port: int) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", preferred_port))
        except OSError:
            if preferred_port == 0:
                raise
            sock.close()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        return sock, int(sock.getsockname()[1])
    except BaseException:
        sock.close()
        raise


def _clear_dead_state_locked() -> None:
    """Clean up module refs only when no server thread is alive."""
    global _SERVER, _APP, _LOOP, _THREAD, _SOCKET, _ACTUAL_PORT, _ACTIVE_TOKEN, _STOPPING
    global _ACTIVITY_SESSION, _LAST_ACTIVITY_EMIT, _LAST_ACTIVITY_KEY
    if _THREAD is not None and _THREAD.is_alive():
        return
    if _SOCKET is not None:
        try:
            _SOCKET.close()
        except OSError:
            pass
    _SERVER = None
    _APP = None
    _LOOP = None
    _THREAD = None
    _SOCKET = None
    _ACTUAL_PORT = None
    _ACTIVE_TOKEN = ""
    _STOPPING = False
    with _ACTIVITY_LOCK:
        _ACTIVITY_SESSION = None
        _LAST_ACTIVITY_EMIT = 0.0
        _LAST_ACTIVITY_KEY = None


def set_callbacks(bridge: Any = None) -> None:
    """Register an optional Kotlin/host callback bridge (onTaskActivity, onServerExited)."""
    global _CALLBACKS, _LAST_ACTIVITY_KEY, _LAST_ACTIVITY_EMIT
    with _ACTIVITY_LOCK:
        _CALLBACKS = bridge
        _LAST_ACTIVITY_KEY = None
        _LAST_ACTIVITY_EMIT = 0.0


def _handle_task_activity(snapshot: dict[str, Any], *, session: object | None = None) -> None:
    global _LAST_ACTIVITY_EMIT, _LAST_ACTIVITY_KEY
    active_count = int(snapshot.get("active_count") or 0)
    task_id = snapshot.get("task_id")
    task_id_int = int(task_id) if isinstance(task_id, int) else 0
    kind = str(snapshot.get("kind") or "")
    done = int(snapshot.get("done") or 0)
    total = int(snapshot.get("total") or 0)
    key = (active_count, task_id_int, kind, total, done)
    # Startup hooks can emit activity while start_server holds the lifecycle lock.
    with _ACTIVITY_LOCK:
        # A late event from the previous manager must not reach a newly registered bridge.
        if session is not None and session is not _ACTIVITY_SESSION:
            return
        cb = _CALLBACKS
        if cb is None or key == _LAST_ACTIVITY_KEY:
            return
        now_mono = time.monotonic()
        new_stage = _LAST_ACTIVITY_KEY is None or key[:4] != _LAST_ACTIVITY_KEY[:4]
        finished = total > 0 and done >= total
        if not new_stage and not finished and (now_mono - _LAST_ACTIVITY_EMIT) < 0.5:
            return
        _LAST_ACTIVITY_EMIT = now_mono
        _LAST_ACTIVITY_KEY = key
    try:
        cb.onTaskActivity(active_count, task_id_int, kind, done, total)
    except Exception:
        logging.getLogger("nodemaster.android").debug("onTaskActivity callback failed", exc_info=True)


def _notify_unexpected_exit(reason: str) -> None:
    with _ACTIVITY_LOCK:
        cb = _CALLBACKS
    if cb is None:
        return
    try:
        cb.onServerExited(reason)
    except Exception:
        logging.getLogger("nodemaster.android").debug("onServerExited callback failed", exc_info=True)


def get_log_path(data_dir: str | os.PathLike[str] | None = None) -> str:
    if data_dir is not None:
        return str(Path(data_dir).resolve() / "logs" / "app.log")
    if _LOG_PATH is not None:
        return str(_LOG_PATH)
    env_dir = os.environ.get("NODEMASTER_DATA_DIR")
    if env_dir:
        return str(Path(env_dir).resolve() / "logs" / "app.log")
    return ""


def is_running() -> bool:
    with _LOCK:
        _clear_dead_state_locked()
        return _SERVER is not None and _THREAD is not None and _THREAD.is_alive() and not _STOPPING


def is_stopping() -> bool:
    with _LOCK:
        _clear_dead_state_locked()
        return _THREAD is not None and _THREAD.is_alive() and _STOPPING


def cancel_active_tasks(timeout: float = 5.0) -> int:
    """Cancel all currently running or queued tasks without shutting down the server."""
    with _LOCK:
        app = _APP
        loop = _LOOP
        if not (_SERVER is not None and _THREAD is not None and _THREAD.is_alive() and not _STOPPING):
            return 0
    manager = getattr(getattr(app, "state", None), "manager", None) if app is not None else None
    if manager is None or loop is None or loop.is_closed():
        return 0
    try:
        future = asyncio.run_coroutine_threadsafe(manager.cancel_active(), loop)
        return int(future.result(timeout=timeout))
    except Exception:
        logging.getLogger("nodemaster.android").warning("Failed to cancel active tasks", exc_info=True)
        return 0


def start_server(
    data_dir: str,
    auth_token: str,
    dns_servers: list[str] | None = None,
    preferred_port: int = 18765,
) -> int:
    """Start NodeMaster locally on 127.0.0.1 in a background thread and return the bound port."""
    global _SERVER, _APP, _LOOP, _THREAD, _SOCKET, _ACTUAL_PORT, _ACTIVE_TOKEN, _STOPPING, _ACTIVITY_SESSION

    normalized_token = str(auth_token or "").strip()

    with _LOCK:
        _clear_dead_state_locked()

        if _THREAD is not None and _THREAD.is_alive():
            if _STOPPING:
                raise RuntimeError("NodeMaster server is still shutting down; retry after stop completes")
            if _ACTUAL_PORT is not None and secrets.compare_digest(_ACTIVE_TOKEN, normalized_token):
                update_dns(dns_servers)
                return _ACTUAL_PORT
            raise RuntimeError("NodeMaster server is already running with a different session; call stop_server() first")

        data_path = Path(data_dir).resolve()
        data_path.mkdir(parents=True, exist_ok=True)
        _ACTIVE_TOKEN = normalized_token

        _configure_logging(data_path)

        # Configure all environment variables BEFORE delayed import of nodemaster.api / create_app.
        os.environ["NODEMASTER_DATA_DIR"] = str(data_path)
        os.environ["NODEMASTER_AUTH_TOKEN"] = _ACTIVE_TOKEN
        os.environ.setdefault("NODEMASTER_DEFAULT_CDN_CONCURRENCY", MOBILE_DEFAULT_CDN_CONCURRENCY)
        os.environ.setdefault("NODEMASTER_DEFAULT_DOWNLOAD_CONCURRENCY", MOBILE_DEFAULT_DOWNLOAD_CONCURRENCY)
        os.environ.setdefault("NODEMASTER_DEFAULT_TURN_CONCURRENCY", MOBILE_DEFAULT_TURN_CONCURRENCY)

        try:
            import certifi

            os.environ.setdefault("SSL_CERT_FILE", certifi.where())
        except Exception:
            pass

        update_dns(dns_servers)
        _install_ifaddr_guard()

        sock, actual_port = _bind_local_socket(preferred_port)
        os.environ["NODEMASTER_PORT"] = str(actual_port)

        try:
            import uvicorn
            from .api import create_app

            session = object()
            with _ACTIVITY_LOCK:
                _ACTIVITY_SESSION = session

            def on_activity(snapshot: dict[str, Any]) -> None:
                _handle_task_activity(snapshot, session=session)

            app = create_app(data_path, on_task_activity=on_activity)

            startup_done = threading.Event()
            exited = threading.Event()

            class _AndroidUvicornServer(uvicorn.Server):
                def install_signal_handlers(self) -> None:
                    # Signal handlers cannot be installed from a background thread.
                    return None

                async def startup(self, sockets: list[socket.socket] | None = None) -> None:
                    # Never acquire _LOCK here: start_server() holds _LOCK while waiting for server.started.
                    self._captured_loop = asyncio.get_running_loop()
                    await super().startup(sockets=sockets)
                    startup_done.set()

            config = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=actual_port,
                proxy_headers=False,
                access_log=False,
                log_config=None,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT_SEC,
            )
            server = _AndroidUvicornServer(config)

            startup_error: list[BaseException] = []

            def _run() -> None:
                global _LOOP, _APP
                crash_reason: str | None = None
                try:
                    server.run(sockets=[sock])
                except BaseException as exc:  # pragma: no cover - defensive capture
                    startup_error.append(exc)
                    crash_reason = f"{type(exc).__name__}: {exc}"
                    logging.getLogger("nodemaster.android").exception("Android Uvicorn server crashed")
                finally:
                    was_started = bool(getattr(server, "started", False))
                    # The starter holds _LOCK, so signal failure before attempting cleanup.
                    exited.set()
                    startup_done.set()
                    with _LOCK:
                        stopping = _STOPPING
                        is_current = _SERVER is server
                        if is_current:
                            _LOOP = None
                            _APP = None
                    if is_current and was_started and not stopping and not server.should_exit:
                        reason = crash_reason or "Uvicorn 后台线程意外退出"
                        logging.getLogger("nodemaster.android").error(
                            "Android Uvicorn server exited unexpectedly: %s", reason
                        )
                        _notify_unexpected_exit(reason)

            thread = threading.Thread(target=_run, name="nodemaster-android-uvicorn", daemon=True)
            thread.start()

            startup_done.wait(timeout=15.0)
            if not server.started or exited.is_set() or not thread.is_alive():
                server.should_exit = True
                if not exited.wait(timeout=3.0) and thread.is_alive():
                    _SERVER = server
                    _APP = app
                    _THREAD = thread
                    _SOCKET = sock
                    _ACTUAL_PORT = actual_port
                    _STOPPING = True
                else:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    _APP = None
                    _LOOP = None
                    _ACTIVE_TOKEN = ""
                if startup_error:
                    raise RuntimeError(f"NodeMaster server failed to start: {startup_error[0]}") from startup_error[0]
                raise TimeoutError("NodeMaster server did not become ready within 15 seconds")

            _SERVER = server
            _APP = app
            _LOOP = getattr(server, "_captured_loop", None)
            _THREAD = thread
            _SOCKET = sock
            _ACTUAL_PORT = actual_port
            _STOPPING = False
            logging.getLogger("nodemaster.android").info(
                "NodeMaster Android server started on 127.0.0.1:%d", actual_port
            )
            return actual_port
        except Exception:
            if _THREAD is None or not _THREAD.is_alive():
                try:
                    sock.close()
                except OSError:
                    pass
                _clear_dead_state_locked()
            raise


def stop_server(timeout: float = 8.0) -> bool:
    """Gracefully stop the background NodeMaster Uvicorn server.

    Returns True only when the server thread has fully exited and state is cleared.
    If the thread is still alive after timeout, retains references and stopping state
    so callers cannot launch a duplicate server over the same data directory.
    """
    global _STOPPING

    with _LOCK:
        _clear_dead_state_locked()
        server = _SERVER
        thread = _THREAD
        if server is None and thread is None:
            return True
        _STOPPING = True
        if server is not None:
            server.should_exit = True

    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
        if thread.is_alive() and server is not None:
            # Escalate force_exit if graceful shutdown exceeded timeout, then allow brief drain.
            server.force_exit = True
            thread.join(timeout=min(2.0, max(0.2, timeout * 0.25)))

    with _LOCK:
        if thread is not None and thread.is_alive():
            logging.getLogger("nodemaster.android").error(
                "NodeMaster Android server thread did not exit within %.1fs; retaining stopping state",
                timeout,
            )
            return False
        _clear_dead_state_locked()
        return True
