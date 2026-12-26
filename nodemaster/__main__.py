import argparse
import asyncio
import json
import os
import re
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic, sleep

import uvicorn
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"


class InstanceRunning(RuntimeError):
    pass


@contextmanager
def instance_lock(directory: Path) -> Iterator[None]:
    # Keep the lock file; replacing it risks locking two different files.
    with (directory / ".instance.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                from msvcrt import LK_NBLCK, locking
                locking(handle.fileno(), LK_NBLCK, 1)
            else:
                from fcntl import LOCK_EX, LOCK_NB, flock
                flock(handle, LOCK_EX | LOCK_NB)
        except OSError as exc:
            raise InstanceRunning from exc
        yield


def available_port(start: int) -> int:
    if not 1 <= start <= 65535:
        raise ValueError("NODEMASTER_PORT 需要为 1–65535")
    for port in range(start, min(start + 50, 65536)):
        with socket.socket() as sock:
            try:
                sock.bind((HOST, port))
                return port
            except OSError:
                continue
    raise RuntimeError("本机没有可用端口")


def read_instance(directory: Path) -> str:
    try:
        return (directory / ".instance").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""


def stop(directory: Path) -> int:
    if directory.is_dir():
        try:
            with instance_lock(directory):
                pass
        except InstanceRunning:
            token = read_instance(directory)
            if not re.fullmatch(r"[0-9a-f]{32}", token):
                print("NodeMaster 正在启动，请稍后重试。", flush=True)
                return 1
            signal = directory / f".stop-{token}"
            signal.touch()
            deadline = monotonic() + 15
            while read_instance(directory) == token and monotonic() < deadline:
                sleep(0.2)
            if read_instance(directory) == token:
                print("已请求停止，服务仍在关闭中。请在原运行窗口查看进度。", flush=True)
                return 1
            signal.unlink(missing_ok=True)
            print("NodeMaster 已停止。", flush=True)
            return 0
    print("此数据目录没有正在运行的 NodeMaster。", flush=True)
    return 0


def _write_runtime(directory: Path, port: int, url: str) -> Path:
    runtime_path = directory / ".runtime.json"
    tmp_path = directory / ".runtime.json.tmp"
    payload = json.dumps({"port": port, "url": url, "pid": os.getpid()}, ensure_ascii=False)
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(runtime_path)
    return runtime_path


def _open_running_instance(directory: Path) -> bool:
    """When another instance already owns the data directory, verify /api/health and open its UI."""
    runtime_path = directory / ".runtime.json"
    if not runtime_path.is_file():
        return False
    try:
        data = json.loads(runtime_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        raw_url = str(data.get("url") or "").strip().rstrip("/")
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or not parsed.port:
            return False
        url = f"http://{parsed.hostname}:{parsed.port}"
    except (OSError, ValueError, TypeError):
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{url}/api/health", timeout=1.5) as resp:
            if resp.status != 200:
                return False
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return False
    if os.environ.get("NODEMASTER_OPEN_BROWSER", "1") == "1":
        with suppress(OSError, webbrowser.Error):
            webbrowser.open(url)
    print(f"NodeMaster 已在运行，本机地址: {url}", flush=True)
    return True


async def serve(directory: Path, signal: Path) -> None:
    from .api import create_app

    port = available_port(int(os.environ.get("NODEMASTER_PORT", "8765")))
    os.environ["NODEMASTER_PORT"] = str(port)
    server = uvicorn.Server(uvicorn.Config(create_app(directory), host=HOST, port=port,
                                          proxy_headers=False, access_log=False))
    url = f"http://{HOST}:{port}"
    runtime_path = _write_runtime(directory, port, url)
    print(f"NodeMaster 本机地址: {url}\n本地数据目录: {directory}", flush=True)

    async def watch() -> None:
        open_page = os.environ.get("NODEMASTER_OPEN_BROWSER", "1") == "1"
        while not server.should_exit:
            if signal.exists():
                server.should_exit = True
                return
            if open_page and server.started:
                open_page = False
                with suppress(OSError, webbrowser.Error):
                    await asyncio.to_thread(webbrowser.open, url)
            await asyncio.sleep(0.2)

    watcher = asyncio.create_task(watch())
    try:
        await server.serve()
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        runtime_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    import sys
    from .cli import CLI_COMMANDS, run_cli

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    load_dotenv(ROOT / ".env", override=False)
    if raw_argv and (
        raw_argv[0] in CLI_COMMANDS
        or raw_argv[0] in {"--base-url", "--http-timeout"}
        or raw_argv[0].startswith(("--base-url=", "--http-timeout="))
    ):
        return run_cli(raw_argv)

    parser = argparse.ArgumentParser(
        prog="python -m nodemaster",
        description="NodeMaster 本机应用（无参数启动 Web 服务；支持 CLI 子命令与本地实例管理）",
        epilog=(
            "CLI 子命令：status / sources / run / task / recommend / export / import / maintain\n"
            "全局 CLI 选项：--base-url URL（默认自动发现活跃实例端口），--http-timeout SEC（默认 60）\n"
            "查看子命令详情：python -m nodemaster <子命令> --help"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--stop", action="store_true", help="停止同一数据目录中正在运行的实例")
    args = parser.parse_args(raw_argv)
    from .config import resolve_data_dir

    directory = resolve_data_dir()
    if args.stop:
        return stop(directory)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with instance_lock(directory):
            token = secrets.token_hex(16)
            state = directory / ".instance"
            pending = directory / ".instance.tmp"
            pending.write_text(token, encoding="ascii")
            pending.replace(state)
            signal = directory / f".stop-{token}"
            try:
                asyncio.run(serve(directory, signal))
            except KeyboardInterrupt:
                pass
            finally:
                state.unlink(missing_ok=True)
                signal.unlink(missing_ok=True)
    except InstanceRunning:
        if _open_running_instance(directory):
            return 0
        print("此数据目录已有正在运行的 NodeMaster（可能仍在启动中），请稍后重试。", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
