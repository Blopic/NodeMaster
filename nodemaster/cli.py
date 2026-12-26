"""Lightweight CLI client talking to the local NodeMaster HTTP API."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlsplit

import httpx

CLI_COMMANDS = ("status", "sources", "run", "task", "recommend", "export", "import", "maintain")
TERMINAL_STATES = {"completed", "failed", "cancelled", "interrupted"}


class CliError(RuntimeError):
    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5
            try:
                exit_code = wintypes.DWORD()
                return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _discover_runtime_url() -> str | None:
    from .config import resolve_data_dir

    directory = resolve_data_dir()
    runtime_file = directory / ".runtime.json"
    if not runtime_file.is_file():
        return None
    try:
        data = json.loads(runtime_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            pid = data.get("pid")
            if pid is not None and not _pid_alive(pid):
                return None
            url = data.get("url")
            if isinstance(url, str) and url.strip():
                return url.strip().rstrip("/")
            port = data.get("port")
            if isinstance(port, int) and 1 <= port <= 65535:
                return f"http://127.0.0.1:{port}"
    except (OSError, ValueError, TypeError):
        return None
    return None


def default_base_url() -> str:
    explicit = os.environ.get("NODEMASTER_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    discovered = _discover_runtime_url()
    if discovered:
        return discovered
    env_port = os.environ.get("NODEMASTER_PORT", "").strip()
    if env_port:
        return f"http://127.0.0.1:{env_port}"
    return "http://127.0.0.1:8765"


def validate_base_url(value: str) -> str:
    url = value.strip().rstrip("/")
    if not url or any(ch.isspace() for ch in url):
        raise CliError("无效的服务地址，请提供 http:// 或 https:// URL。", code=2)
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise CliError("无效的服务地址或端口，请检查 --base-url 或 NODEMASTER_PORT。", code=2) from None
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.fragment or (port is not None and not 1 <= port <= 65535)):
        raise CliError("无效的服务地址，请提供 http:// 或 https:// URL（端口 1–65535）。", code=2)
    return url


def _split_csv(value: str | None) -> list[str] | None:
    if not value:
        return None
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or None


_NODE_SCHEME_RE = re.compile(r"(?i)(?:^|[\s,;'\"`(<])(?:turns?|stun):(?://)?[^\s]+")
_STRUCTURED_NODE_PROTO_RE = re.compile(r'(?i)(?:"(?:protocol|type)"|\b(?:protocol|type))\s*[:=]\s*["\']?(?:turns?|stun)\b')


def _infer_import_kind(raw: str, in_format: str) -> str:
    """Infer whether an import payload is CDN endpoints or TURN/STUN nodes when --kind is omitted."""
    if in_format == "cidr":
        return "cdn"
    if in_format in {"auto", "txt"} and ":" not in raw:
        from .nodes import decode_b64
        try:
            if _NODE_SCHEME_RE.search(decode_b64(raw.strip().removeprefix("\ufeff"))):
                return "nodes"
        except ValueError:
            pass  # Plain CDN addresses are not encoded subscriptions.
    if _STRUCTURED_NODE_PROTO_RE.search(raw):
        return "nodes"
    lines = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]
    if lines and in_format in {"auto", "csv"}:
        header = next(csv.reader([lines[0].removeprefix("\ufeff")[:8192]]), [])
        if len(header) > 1 and {name.strip().lower() for name in header} & {"protocol", "type"}:
            return "nodes"
    for stripped in lines:
        if _NODE_SCHEME_RE.search(stripped):
            return "nodes"
    return "cdn"


def _read_text_file(path_str: str, encoding: str = "auto") -> str:
    if path_str == "-":
        return sys.stdin.read()
    raw = Path(path_str).read_bytes()
    if encoding == "auto":
        for codec in ("utf-8-sig", "gb18030"):
            try:
                return raw.decode(codec)
            except UnicodeDecodeError:
                continue
        raise CliError(
            f"无法解码文件 {path_str}（已尝试 UTF-8 与 GB18030），请使用 --encoding 指定编码。",
            code=1,
        )
    try:
        return raw.decode(encoding)
    except LookupError:
        raise CliError(f"不支持的文件编码：{encoding}", code=2) from None
    except UnicodeDecodeError as exc:
        raise CliError(f"文件 {path_str} 无法按 {encoding} 解码：{exc.reason}", code=1) from None


def _request(client: httpx.Client, method: str, path: str, **kwargs: Any) -> httpx.Response:
    try:
        resp = client.request(method, path, **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError) as exc:
        raise CliError(
            f"无法连接 NodeMaster 本机服务（{client.base_url}）。请先运行 run.bat 或 python -m nodemaster。({type(exc).__name__})",
            code=2,
        ) from None
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.TimeoutException) as exc:
        raise CliError(
            f"请求 NodeMaster 服务超时（{type(exc).__name__}，服务可能正在执行大任务或清理），可调大 --http-timeout 重试。",
            code=3,
        ) from None
    except httpx.HTTPError as exc:
        raise CliError(f"请求失败：{type(exc).__name__}", code=1) from None
    if resp.status_code >= 400:
        detail = None
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("detail"), str):
                detail = body["detail"]
        except ValueError:
            pass
        raise CliError(detail or f"接口返回 HTTP {resp.status_code}", code=1)
    return resp


def _request_json(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    resp = _request(client, method, path, **kwargs)
    try:
        return resp.json()
    except ValueError:
        raise CliError(
            f"服务返回了非 JSON 响应（HTTP {resp.status_code}），请检查 --base-url 是否指向 NodeMaster。",
            code=1,
        ) from None


def _request_text(client: httpx.Client, method: str, path: str, **kwargs: Any) -> str:
    return _request(client, method, path, **kwargs).text


def _wait_task(client: httpx.Client, task_id: int, poll: float, timeout: float, *,
               quiet: bool = False, full: bool = False) -> dict[str, Any]:
    interval = max(0.05, poll)
    deadline = monotonic() + timeout
    last_marker: tuple[Any, ...] | None = None
    state = "unknown"
    path = f"/api/tasks/{task_id}"

    def fetch(*, brief: bool) -> dict[str, Any]:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise CliError(f"等待任务 #{task_id} 超时（当前状态：{state}），可用 task {task_id} 查询进度。", code=3)
        limits = client.timeout.as_dict()
        budget = httpx.Timeout(**{key: min(value, remaining) if value is not None else remaining
                                  for key, value in limits.items()})
        return _request_json(client, "GET", path, params={"progress_only": "true"} if brief else None, timeout=budget)

    while True:
        task = fetch(brief=True)
        state = task.get("state")
        marker = (state, task.get("done"), task.get("total"), task.get("succeeded"), task.get("failed"))
        if not quiet and marker != last_marker:
            print(
                f"[task #{task_id}] {state} {task.get('done', 0)}/{task.get('total', 0)} "
                f"(ok={task.get('succeeded', 0)} fail={task.get('failed', 0)})",
                file=sys.stderr,
                flush=True,
            )
            last_marker = marker
        if state in TERMINAL_STATES:
            # Older servers ignore progress_only and already return the full report.
            return fetch(brief=False) if full and task.get("progress_only") else task
        sleep(min(interval, max(0.0, deadline - monotonic())))


def _copyable_address(item: dict[str, Any]) -> str:
    raw_host = str(item.get("host", "")).strip()
    bare = raw_host[1:-1] if raw_host.startswith("[") and raw_host.endswith("]") else raw_host
    port = item.get("port", "")
    endpoint = f"[{bare}]:{port}" if ":" in bare else f"{bare}:{port}"
    protocol = str(item.get("protocol", ""))
    if protocol in {"turn", "turns", "stun"}:
        default_transport = "tls" if protocol == "turns" else "udp"
        transport = str(item.get("transport") or default_transport)
        suffix = "" if transport == default_transport else f"?transport={transport}"
        return f"{protocol}://{endpoint}{suffix}"
    return endpoint


def _emit_output(text: str, out_path: str | None) -> None:
    payload = text if (not text or text.endswith("\n")) else text + "\n"
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(payload, encoding="utf-8", newline="\n")
    elif payload:
        sys.stdout.write(payload)
        sys.stdout.flush()


def _add_filter_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--country", help="按国家/地区代码筛选，逗号分隔（如 HK,JP,SG）")
    sub.add_argument("--ip-type", help="按 IP 类型筛选，逗号分隔（如 residential,isp,business）")
    sub.add_argument("--relay-mode", choices=["udp", "echo", "stun", "tcp"], help="TURN 验证模式")
    sub.add_argument("--min-success", type=float, help="最低成功率 (0-100)")
    sub.add_argument("--min-quality", type=float, help="最低 IP 风险参考分 (0-100)")
    sub.add_argument("--max-latency", type=float, help="最大延迟 (ms)")
    sub.add_argument("--min-speed", type=float, help="最低下载速度 (Mbps)")
    sub.add_argument("--per-region", type=int, help="每个地区最多保留条数")
    sub.add_argument("--region-limits", help='按地区延迟上限，如 "HK:100, SG:140, JP:160"')


def _build_suggestion_filters(args: argparse.Namespace) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    countries = _split_csv(args.country)
    if countries:
        filters["country"] = [c.upper() for c in countries]
    ip_types = _split_csv(args.ip_type)
    if ip_types:
        filters["ip_type"] = ip_types
    if args.relay_mode is not None:
        filters["relay_mode"] = args.relay_mode
    if args.min_success is not None:
        filters["min_success"] = args.min_success
    if args.min_quality is not None:
        filters["min_quality_score"] = args.min_quality
    if args.max_latency is not None:
        filters["max_latency"] = args.max_latency
    if args.min_speed is not None:
        filters["min_speed"] = args.min_speed
    if args.per_region is not None:
        filters["per_region_limit"] = args.per_region
    if args.region_limits:
        filters["region_latency_limits"] = args.region_limits
    return filters


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nodemaster",
        description="NodeMaster 命令行工具（通过本机 HTTP API 调度任务与导出节点）",
    )
    parser.add_argument("--base-url", default=None, help="本机服务地址（默认读 NODEMASTER_URL、活跃实例端口或 8765）")
    parser.add_argument("--http-timeout", type=float, default=60.0, help="单次 HTTP 请求读写超时秒数（默认 60）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", default=argparse.SUPPRESS, help="本机服务地址（同全局 --base-url）")
    common.add_argument("--http-timeout", type=float, default=argparse.SUPPRESS, help="单次 HTTP 请求读写超时秒数（同全局 --http-timeout）")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_status = subparsers.add_parser("status", parents=[common], help="查看服务健康状态与节点概览")
    p_status.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_sources = subparsers.add_parser("sources", parents=[common], help="列出已配置的来源与订阅")
    p_sources.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_run = subparsers.add_parser("run", parents=[common], help="触发刷新、测速、质量查询或工作流任务")
    p_run.add_argument("kind", choices=["refresh", "detect", "quality", "workflow", "watch"], help="任务类型")
    p_run.add_argument("--group", choices=["all", "cdn", "turn", "turn_server", "turn_relay"], default="all")
    p_run.add_argument("--level", choices=["quick", "standard", "full"], default="standard")
    p_run.add_argument("--fast", action="store_true", help="启用快速模式")
    p_run.add_argument("--all-items", action="store_true", help="忽略缓存过期判断并穿透节点冷却期，强制全量处理")
    p_run.add_argument("--only-passed", action="store_true", help="质量查询仅处理已通过节点")
    p_run.add_argument("--restore-deleted", action="store_true", help="refresh 时重新激活曾移出/已淘汰的节点")
    p_run.add_argument("--subtasks", help="workflow 子步骤，逗号分隔（如 refresh,detect,quality）")
    p_run.add_argument("--source-id", type=int, action="append", default=[], help="指定来源 ID（可重复）")
    p_run.add_argument("--node-id", type=int, action="append", default=[], help="指定节点 ID（可重复）")
    p_run.add_argument("--eliminate", type=int, default=0, help="watch 模式淘汰数量")
    p_run.add_argument("--wait", action="store_true", help="等待任务完成")
    p_run.add_argument("--poll", type=float, default=1.5, help="轮询间隔（秒）")
    p_run.add_argument("--timeout", type=float, default=1800.0, help="等待超时（秒）")
    p_run.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_task = subparsers.add_parser("task", parents=[common], help="查询、等待或取消指定任务")
    p_task.add_argument("id", type=int, help="任务 ID")
    p_task.add_argument("--wait", action="store_true", help="等待任务完成")
    p_task.add_argument("--cancel", action="store_true", help="取消正在排队或运行的任务")
    p_task.add_argument("--poll", type=float, default=1.5, help="轮询间隔（秒）")
    p_task.add_argument("--timeout", type=float, default=1800.0, help="等待超时（秒）")
    p_task.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_rec = subparsers.add_parser("recommend", parents=[common], help="按门槛获取推荐节点列表")
    p_rec.add_argument("--group", choices=["cdn", "turn", "turn_server", "all"], default="cdn")
    p_rec.add_argument("--mode", choices=["combined", "overall", "latency", "stability", "quality"], default=None)
    _add_filter_args(p_rec)
    p_rec.add_argument("--limit", type=int, default=20, help="返回条数 (1-500)")
    p_rec.add_argument("--offset", type=int, default=0, help="分页偏移")
    p_rec.add_argument("--format", choices=["table", "json", "address"], default="table", dest="out_format")
    p_rec.add_argument("--out", help="写入输出文件路径（UTF-8）")

    p_exp = subparsers.add_parser("export", parents=[common], help="调用 /api/export 导出节点或推荐结果")
    p_exp.add_argument("--format", choices=["txt", "csv", "json", "yaml", "template"], default="txt", dest="out_format")
    p_exp.add_argument("--group", choices=["cdn", "turn", "turn_server", "all"], default=None, help="按推荐分组导出")
    p_exp.add_argument("--mode", choices=["combined", "overall", "latency", "stability", "quality"], default=None)
    _add_filter_args(p_exp)
    p_exp.add_argument("--workspace", choices=["cdn", "turn", "all"], default=None, help="非推荐导出时指定工作区")
    p_exp.add_argument("--status", help="非推荐导出时按状态筛选，逗号分隔（如 passed,partial）")
    p_exp.add_argument("--limit", type=int, default=None, help="推荐导出条数上限 (1-500)")
    p_exp.add_argument("--all-matches", action="store_true", help="导出全部匹配推荐项")
    p_exp.add_argument("--addresses-only", action="store_true", help="仅输出地址")
    p_exp.add_argument("--template", default="$address", help="template 格式模板")
    p_exp.add_argument("--suffix", default="", help="追加后缀")
    p_exp.add_argument("--sensitive", action="store_true", help="包含 TURN 认证凭据（需同时传 --confirm）")
    p_exp.add_argument("--confirm", action="store_true", help="确认导出敏感字段")
    p_exp.add_argument("--out", help="写入输出文件路径（UTF-8）")

    p_imp = subparsers.add_parser("import", parents=[common], help="导入本地节点文件或批量 HTTPS 文件直链")
    p_imp.add_argument("--file", required=True, help="输入文件路径，或 - 表示 stdin")
    p_imp.add_argument("--encoding", default="auto", help="本地文件编码（默认 auto：先 UTF-8-SIG，再回退 GB18030）")
    p_imp.add_argument("--links", action="store_true", help="按每行一个 HTTPS 直链批量添加来源")
    p_imp.add_argument("--kind", choices=["cdn", "nodes"], default=None,
                       help="导入类型：cdn（优选 IP/域名）或 nodes（TURN/STUN）；省略时自动根据内容识别")
    p_imp.add_argument("--format", choices=["auto", "txt", "csv", "json", "yaml", "cidr"], default="auto", dest="in_format")
    p_imp.add_argument("--name", default="", help="来源名称或前缀")
    p_imp.add_argument("--wait", action="store_true", help="若触发刷新/检测任务则等待完成")
    p_imp.add_argument("--poll", type=float, default=1.5, help="轮询间隔（秒）")
    p_imp.add_argument("--timeout", type=float, default=1800.0, help="等待超时（秒）")
    p_imp.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_mnt = subparsers.add_parser("maintain", parents=[common], help="查看存储/备份/已移出节点状态，或执行清理/恢复/物理清除")
    p_mnt.add_argument("--cleanup", action="store_true", help="清理超期历史记录并修剪旧备份")
    p_mnt.add_argument("--restore-deleted", action="store_true", help="恢复已移出（软删除）节点并清除淘汰标记")
    p_mnt.add_argument("--include-quarantined", action="store_true", help="配合 --restore-deleted 同时复活冷却/软隔离节点")
    p_mnt.add_argument("--purge-deleted", action="store_true", help="物理清除已移出节点及其关联记录（需配合 --confirm，前自动备份）")
    p_mnt.add_argument("--clear-eliminated", action="store_true", help="配合 --purge-deleted 一并重置来源淘汰标记")
    p_mnt.add_argument("--workspace", choices=["all", "cdn", "turn"], default="all", help="恢复或清除的节点分类（默认 all）")
    p_mnt.add_argument("--source-id", type=int, default=None, help="配合 --restore-deleted 限定来源 ID")
    p_mnt.add_argument("--confirm", action="store_true", help="确认执行不可逆物理清除")
    p_mnt.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    return parser


def _execute(args: argparse.Namespace, client: httpx.Client) -> int:
    cmd = args.command
    if cmd == "status":
        health = _request_json(client, "GET", "/api/health")
        summary = _request_json(client, "GET", "/api/summary")
        if args.json:
            print(json.dumps({"health": health, "summary": summary}, ensure_ascii=False, indent=2))
            return 0
        net = summary.get("network_status") or {}
        groups = summary.get("groups") or []
        total = sum(int(g.get("count") or 0) for g in groups)
        passed = sum(int(g.get("count") or 0) for g in groups if g.get("status") == "passed")
        partial = sum(int(g.get("count") or 0) for g in groups if g.get("status") == "partial")
        failed = sum(int(g.get("count") or 0) for g in groups if g.get("status") == "failed")
        active_tasks = sum(int(t.get("count") or 0) for t in (summary.get("tasks") or [])
                           if t.get("state") in {"queued", "running"})
        print(
            f"NodeMaster v{health.get('version', '?')} | total={total} "
            f"passed={passed} partial={partial} failed={failed} active_tasks={active_tasks}"
        )
        print(
            f"latency_metric={net.get('latency_metric', '?')} cdn_direct={net.get('cdn_direct_probe', '?')} "
            f"proxy_env={net.get('proxy_env', False)} suspected_tun={net.get('suspected_tun_count', 0)}"
        )
        return 0

    if cmd == "sources":
        rows = _request_json(client, "GET", "/api/sources")
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        for row in rows:
            flag = "ON " if row.get("enabled") else "OFF"
            reason = (row.get("report") or {}).get("reason") or ""
            suffix = f" ({reason})" if reason else ""
            kind_text = str(row.get("kind") or "")
            status_text = str(row.get("status") or "")
            name_text = str(row.get("name") or "")
            print(f"[{row['id']:>3}] {flag} {kind_text:<8} {status_text:<8}{suffix} nodes={row.get('node_count', 0)}  {name_text}")
        return 0

    if cmd == "run":
        payload: dict[str, Any] = {
            "kind": args.kind,
            "group": args.group,
            "level": args.level,
            "fast": bool(args.fast),
            "only_expired": not args.all_items,
            "only_passed": bool(args.only_passed),
            "restore_deleted": bool(args.restore_deleted),
            "eliminate": max(0, int(args.eliminate)),
        }
        if args.source_id:
            payload["sources"] = args.source_id
        if args.node_id:
            payload["ids"] = args.node_id
        if args.subtasks:
            steps = _split_csv(args.subtasks) or []
            invalid = [s for s in steps if s not in {"refresh", "detect", "quality"}]
            if invalid:
                raise CliError(f"无效的子步骤：{', '.join(invalid)}")
            payload["subtasks"] = steps
        queued = _request_json(client, "POST", "/api/tasks", json=payload)
        task_id = queued["task_id"]
        if not args.wait:
            print(json.dumps(queued, ensure_ascii=False) if args.json else f"task_id={task_id}")
            return 0
        task = _wait_task(client, task_id, args.poll, args.timeout, quiet=args.json, full=args.json)
        if args.json:
            print(json.dumps(task, ensure_ascii=False, indent=2))
        else:
            print(
                f"task #{task_id}: state={task.get('state')} done={task.get('done', 0)}/{task.get('total', 0)} "
                f"ok={task.get('succeeded', 0)} fail={task.get('failed', 0)}"
            )
        return 0 if task.get("state") == "completed" else 1

    if cmd == "task":
        if args.cancel:
            if args.wait:
                raise CliError("--cancel 与 --wait 不能同时使用。", code=2)
            res = _request_json(client, "POST", f"/api/tasks/{args.id}/cancel")
            print(json.dumps(res, ensure_ascii=False) if args.json else f"task #{args.id}: cancelled")
            return 0
        if args.wait:
            task = _wait_task(client, args.id, args.poll, args.timeout, quiet=args.json, full=args.json)
        else:
            task = _request_json(client, "GET", f"/api/tasks/{args.id}", params=None if args.json else {"progress_only": "true"})
        if args.json:
            print(json.dumps(task, ensure_ascii=False, indent=2))
        else:
            print(
                f"task #{task['id']}: kind={task.get('kind')} state={task.get('state')} "
                f"done={task.get('done', 0)}/{task.get('total', 0)} ok={task.get('succeeded', 0)} fail={task.get('failed', 0)}"
            )
        return 0 if task.get("state") in {"completed", "queued", "running"} and (not args.wait or task.get("state") == "completed") else 1

    if cmd == "recommend":
        mode = args.mode or ("overall" if args.group == "all" else "combined")
        params: list[tuple[str, str]] = [
            ("group", args.group),
            ("mode", mode),
            ("limit", str(args.limit)),
            ("offset", str(args.offset)),
        ]
        filters = _build_suggestion_filters(args)
        for key, value in filters.items():
            if isinstance(value, list):
                for item in value:
                    params.append((key, str(item)))
            else:
                params.append((key, str(value)))
        data = _request_json(client, "GET", "/api/suggestions", params=params)
        items = data.get("items", [])
        if args.out_format == "json":
            _emit_output(json.dumps(data, ensure_ascii=False, indent=2), args.out)
        elif args.out_format == "address":
            _emit_output("\n".join(_copyable_address(item) for item in items), args.out)
        else:
            lines = [f"total={data.get('total', len(items))} showing={len(items)}"]
            for idx, item in enumerate(items, 1):
                loc = item.get("location") or {}
                cc = loc.get("country") or "--"
                colo = f"/{loc['colo']}" if loc.get("colo") else ""
                lat = f"{item['latency']:.1f}ms" if isinstance(item.get("latency"), (int, float)) else "-"
                spd = f"{item['speed']:.2f}Mbps" if isinstance(item.get("speed"), (int, float)) else "-"
                qual = f"q={item['quality_score']:.0f}" if isinstance(item.get("quality_score"), (int, float)) else "q=-"
                score = f"s={item['score']:.1f}" if isinstance(item.get("score"), (int, float)) else "s=-"
                lines.append(f"{idx:>3}. {_copyable_address(item):<32} {cc}{colo:<5} {lat:<9} {spd:<11} {score:<8} {qual}")
            _emit_output("\n".join(lines), args.out)
        return 0

    if cmd == "export":
        payload = {
            "format": args.out_format,
            "sensitive": bool(args.sensitive),
            "confirm": bool(args.confirm),
            "template": args.template,
            "suffix": args.suffix,
            "addresses_only": bool(args.addresses_only),
            "filters": {},
        }
        if args.group:
            if args.workspace is not None or args.status is not None:
                raise CliError("--group（推荐导出）不能与 --workspace 或 --status 同时使用。", code=2)
            mode = args.mode or ("overall" if args.group == "all" else "combined")
            rec: dict[str, Any] = {
                "group": args.group,
                "mode": mode,
                "filters": _build_suggestion_filters(args),
                "all_matches": bool(args.all_matches),
            }
            if args.limit is not None:
                rec["limit"] = args.limit
            payload["recommendation"] = rec
        else:
            flt = _build_suggestion_filters(args)
            if args.workspace:
                flt["workspace"] = args.workspace
            statuses = _split_csv(args.status)
            if statuses:
                flt["status"] = statuses
            payload["filters"] = flt
        text = _request_text(client, "POST", "/api/export", json=payload)
        _emit_output(text.rstrip("\r\n"), args.out)
        return 0

    if cmd == "import":
        raw = _read_text_file(args.file, args.encoding)
        if args.links:
            kind = args.kind or "cdn"
            res = _request_json(client, "POST", "/api/sources/batch", json={
                "urls": raw,
                "kind": kind,
                "format": args.in_format,
                "name": args.name[:80],
            })
        else:
            kind = args.kind or _infer_import_kind(raw, args.in_format)
            res = _request_json(client, "POST", "/api/import", json={
                "content": raw,
                "kind": kind,
                "format": args.in_format,
                "name": args.name or None,
            })
        task_id = res.get("task_id")
        task = _wait_task(client, task_id, args.poll, args.timeout, quiet=args.json, full=True) if (args.wait and task_id) else None
        if args.json:
            out = {**res, "task": task} if task is not None else res
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            parts = [
                f"added={res.get('added', 0)}",
                f"duplicates={res.get('duplicates', 0)}",
            ]
            if "restored" in res:
                parts.append(f"restored={res.get('restored', 0)}")
            if "excluded" in res:
                parts.append(f"excluded={res.get('excluded', 0)}")
            if "skipped" in res:
                parts.append(f"skipped={res.get('skipped', 0)}")
            parts.append(f"errors={len(res.get('errors') or [])}")
            if task_id:
                parts.append(f"task_id={task_id}")
            print(" ".join(parts))
            if task is not None:
                details = (task.get("report") or {}).get("details") or []
                t_added = sum(int(d.get("added") or 0) for d in details if isinstance(d, dict))
                t_restored = sum(int(d.get("restored") or 0) for d in details if isinstance(d, dict))
                t_excluded = sum(int(d.get("excluded") or 0) for d in details if isinstance(d, dict))
                extra = f" nodes_added={t_added} restored={t_restored} excluded={t_excluded}" if details else ""
                print(
                    f"task #{task_id}: state={task.get('state')} ok={task.get('succeeded', 0)} "
                    f"fail={task.get('failed', 0)}{extra}"
                )
        return 0 if (task is None or task.get("state") == "completed") else 1

    if cmd == "maintain":
        actions = [bool(args.cleanup), bool(args.restore_deleted), bool(args.purge_deleted)]
        if sum(actions) > 1:
            raise CliError("--cleanup、--restore-deleted 与 --purge-deleted 每次只能选择一个。", code=2)
        if args.restore_deleted:
            body: dict[str, Any] = {
                "workspace": args.workspace,
                "include_quarantined": bool(args.include_quarantined),
            }
            if args.source_id is not None:
                body["source_id"] = args.source_id
            data = _request_json(client, "POST", "/api/nodes/restore", json=body)
        elif args.purge_deleted:
            if not args.confirm:
                raise CliError("物理清除已移出节点属于不可逆操作，请同时传入 --confirm（执行前会自动备份数据库）。", code=2)
            data = _request_json(client, "POST", "/api/nodes/purge", json={
                "workspace": args.workspace,
                "clear_eliminated": bool(args.clear_eliminated),
                "confirm": True,
            })
        elif args.cleanup:
            data = _request_json(client, "POST", "/api/maintenance/cleanup")
        else:
            data = _request_json(client, "GET", "/api/maintenance/status")
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        st = data.get("status", data)
        if args.restore_deleted:
            print(
                f"restored={data.get('restored', 0)} reactivated={data.get('reactivated', 0)} "
                f"eliminated_cleared={data.get('eliminated_cleared', 0)}"
            )
        elif args.purge_deleted:
            print(
                f"purged={data.get('purged', 0)} results={data.get('results_deleted', 0)} "
                f"sources={data.get('sources_unlinked', 0)} recommendations={data.get('recommendations_deleted', 0)} "
                f"eliminated_cleared={data.get('eliminated_cleared', 0)}"
            )
        elif args.cleanup:
            print(
                f"cleaned quality={data.get('quality_deleted', 0)} results={data.get('results_deleted', 0)} "
                f"events={data.get('events_deleted', 0)} backups={data.get('backups_deleted', 0)} "
                f"freed={data.get('backups_freed_bytes', 0)}B"
            )
        print(
            f"db={st.get('db_bytes', 0)}B backups={st.get('backup_count', 0)} "
            f"({st.get('backup_bytes', 0)}B, keep={st.get('backup_keep_count', '?')}) "
            f"retention_days={st.get('history_retention_days', '?')} "
            f"deleted={st.get('deleted_total', 0)} (cdn={st.get('deleted_cdn', 0)}, turn={st.get('deleted_turn', 0)}) "
            f"eliminated={st.get('eliminated_count', 0)} "
            f"cooldown={st.get('cooldown_count', 0)} quarantined={st.get('quarantined_count', 0)}"
        )
        return 0

    raise CliError(f"未知子命令：{cmd}", code=2)


def run_cli(argv: list[str], *, client: httpx.Client | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        for key in ("http_timeout", "timeout", "poll"):
            value = getattr(args, key, None)
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise CliError(f"--{key.replace('_', '-')} 必须为大于 0 的有限数值。", code=2)
        if client is not None:
            return _execute(args, client)
        base_url = validate_base_url(args.base_url or default_base_url())
        timeout = httpx.Timeout(args.http_timeout, connect=min(10.0, args.http_timeout))
        with httpx.Client(base_url=base_url, trust_env=False, timeout=timeout,
                          headers={"User-Agent": "NodeMaster-CLI/1"}) as session:
            return _execute(args, session)
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return exc.code
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 130
