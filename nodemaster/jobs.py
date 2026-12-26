import asyncio
import logging
from collections import deque
from collections.abc import Iterable
from ipaddress import IPv6Address, ip_address
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import Settings
from .nodes import TURN_TYPES, Node, NodeInputError, canonical_json
from .probes import detect, scope_for
from .store import Store, classify_failure_tier, now, result_has_suspected_tun

Probe = Callable[[Node, Settings, str], Awaitable[dict[str, Any]]]
GROUP_PROTOCOLS = {
    "cdn": ["cdn"], "turn": sorted(TURN_TYPES), "turn_server": sorted(TURN_TYPES), "turn_relay": ["turn", "turns"],
}
NODE_LOAD_BATCH_SIZE = 64


async def complete_before_cancel(awaitable):
    """Finish a short result-and-progress commit before propagating cancellation."""
    commit = asyncio.create_task(awaitable)
    try:
        return await asyncio.shield(commit)
    except asyncio.CancelledError:
        while not commit.done():
            try:
                await asyncio.shield(commit)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if commit.done() and not commit.cancelled():
            try:
                commit.result()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Result and progress commit failed while cancellation was pending")
        raise


def fast_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={
        "attempts": 1,
        "retries": 0,
        "download_bytes": min(settings.download_bytes, 65_536),
        "two_stage_speedtest": False,
    })


def preflight_cdn_path(domain: str, path: str) -> str:
    if domain.lower() != "speed.cloudflare.com":
        return path
    parsed = urlsplit(path)
    if parsed.path != "/__down" or not parsed.query:
        return path
    params = parse_qsl(parsed.query, keep_blank_values=True)
    updated = [(k, "1" if k == "bytes" and v.isdigit() else v) for k, v in params]
    if updated == params:
        return path
    return urlunsplit(("", "", parsed.path, urlencode(updated), ""))


def compare_results(current: dict[str, Any], previous: dict[str, Any], settings: Settings) -> dict[str, Any]:
    old_ms, new_ms = previous.get("latency"), current.get("latency")
    old_score, new_score = previous.get("score"), current.get("score")
    delta = new_score - old_score if new_score is not None and old_score is not None else None
    return {"previous": {key: previous.get(key) for key in ("status", "latency", "speed", "score", "success_rate", "jitter")},
            "current": {key: current.get(key) for key in ("status", "latency", "speed", "score", "success_rate", "jitter")},
            "latency_delta_ms": round(new_ms - old_ms, 2) if new_ms is not None and old_ms is not None else None,
            "score_delta": round(delta, 2) if delta is not None else None, "new": False,
            "still_available": current["status"] == previous["status"] == "passed",
            "lost": previous["status"] == "passed" and current["status"] != "passed",
            "improved": (new_ms is not None and old_ms is not None and old_ms - new_ms >= settings.change_ms) or
                        (delta is not None and delta >= settings.change_score),
            "worse": current["status"] == previous["status"] == "passed" and
                     ((new_ms is not None and old_ms is not None and new_ms - old_ms >= settings.change_ms) or
                      (delta is not None and delta <= -settings.change_score))}


class TaskManager:
    """Persistent two-channel task queue. Cancellation signals are local to one process."""
    def __init__(self, store: Store, probe: Probe = detect, quality=None, source_refresh=None,
                 resolve_quality=None, on_activity: Callable[[dict[str, Any]], None] | None = None):
        self.store, self.probe = store, probe
        self.quality, self.source_refresh = quality, source_refresh
        self.resolve_quality = resolve_quality
        self.on_activity = on_activity
        self.heavy_queue: asyncio.Queue[int | None] = asyncio.Queue()
        self.light_queue: asyncio.Queue[int | None] = asyncio.Queue()
        self.queue = self.heavy_queue
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.active: set[int] = set()
        self.cancel_events: dict[int, asyncio.Event] = {}
        self._user_cancelled: set[int] = set()
        self._committed_terminal: set[int] = set()
        self._task_meta: dict[int, dict[str, Any]] = {}
        self.in_flight: set[str] = set()
        self.lifecycle_lock = asyncio.Lock()
        self._progress_lock = asyncio.Lock()
        self._progress_locks: dict[int, asyncio.Lock] = {}
        self._commit_lock = asyncio.Lock()
        self.worker: asyncio.Task[None] | None = None
        self.light_worker: asyncio.Task[None] | None = None
        self.closed = False
        self._shutting_down = False

    def _emit_activity(self, ident: int | None = None, *, kind: str | None = None,
                       done: int | None = None, total: int | None = None) -> None:
        cb = self.on_activity
        if cb is None:
            return
        if ident is not None and ident in self.active:
            meta = self._task_meta.setdefault(ident, {})
            if kind is not None:
                meta["kind"] = kind
            if done is not None:
                meta["done"] = done
            if total is not None:
                meta["total"] = total
        primary_id = ident if (ident is not None and ident in self.active) else (
            max(self.active) if self.active else None
        )
        primary_meta = self._task_meta.get(primary_id, {}) if primary_id is not None else {}
        payload = {
            "active_count": len(self.active),
            "queued_count": len(self.cancel_events),
            "task_id": primary_id,
            "kind": primary_meta.get("kind"),
            "done": int(primary_meta.get("done", 0)),
            "total": int(primary_meta.get("total", 0)),
        }
        try:
            cb(payload)
        except Exception:
            logging.getLogger(__name__).debug("on_activity callback failed", exc_info=True)

    async def cancel_active(self) -> int:
        """Cancel all currently active or queued tasks without stopping the server."""
        async with self.lifecycle_lock:
            targets = list(self.cancel_events.keys())
        cancelled = 0
        for ident in targets:
            if await self.cancel(ident):
                cancelled += 1
        return cancelled

    async def start(self):
        await self.store.run_async(self.store.recover_tasks)
        self.closed = False
        self._shutting_down = False
        self.worker = asyncio.create_task(self.run(self.heavy_queue))
        self.light_worker = asyncio.create_task(self.run(self.light_queue))
        return self

    async def close(self):
        async with self.lifecycle_lock:
            self.closed = True
            self._shutting_down = True
            for ident, event in list(self.cancel_events.items()):
                event.set()
                task = self.tasks.get(ident)
                if task:
                    task.cancel()
                else:
                    await self.store.run_async(self.store.task_update, ident, state="interrupted", finished=now())
            self.heavy_queue.put_nowait(None)
            self.light_queue.put_nowait(None)
            workers = [worker for worker in (self.worker, self.light_worker) if worker]
        if workers:
            try:
                await asyncio.wait_for(asyncio.gather(*workers), timeout=5)
            except TimeoutError:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
        self.worker = self.light_worker = None

    async def enqueue(self, kind: str, options: dict[str, Any]) -> int:
        async with self.lifecycle_lock:
            if self.closed:
                raise RuntimeError("任务队列已关闭")
            identity = kind + ":" + canonical_json(options)
            if identity in self.in_flight:
                existing = next((ident for ident, val in self.in_flight_by_id.items() if val == identity), None)
                if existing is not None:
                    event = self.cancel_events.get(existing)
                    if event is not None and not event.is_set():
                        row = await self.store.run_async(self.store.task, existing)
                        if row and row["state"] in {"queued", "running"}:
                            return existing
                    self._detach_identity(existing)
                else:
                    self.in_flight.discard(identity)
            async def register():
                ident = await self.store.run_async(self.store.create_task, kind, options)
                self.in_flight.add(identity)
                self.in_flight_by_id[ident] = identity
                self.cancel_events[ident] = asyncio.Event()
                self.task_queue(kind, options).put_nowait(ident)
                await self.store.run_async(self.store.task_event, ident, "queued", {"kind": kind})
                return ident

            return await complete_before_cancel(register())

    def task_queue(self, kind: str, options: dict[str, Any]) -> asyncio.Queue[int | None]:
        if kind == "refresh" or (kind in {"detect", "quality"} and len(options.get("ids", [])) == 1):
            return self.light_queue
        return self.heavy_queue

    @property
    def in_flight_by_id(self):
        if not hasattr(self, "_in_flight_by_id"):
            self._in_flight_by_id = {}
        return self._in_flight_by_id

    async def run(self, queue: asyncio.Queue[int | None]):
        while True:
            ident = await queue.get()
            try:
                if ident is None:
                    return
                task: asyncio.Task[None] | None = None
                async with self.lifecycle_lock:
                    event = self.cancel_events.get(ident)
                    if event is not None and not event.is_set():
                        self.active.add(ident)
                        task = asyncio.create_task(self.execute(ident, event))
                        self.tasks[ident] = task
                if task is not None:
                    try:
                        await task
                    except asyncio.CancelledError:
                        if ident not in self._committed_terminal:
                            state = "interrupted" if (self._shutting_down and ident not in self._user_cancelled) else "cancelled"
                            await self._commit_terminal(ident, state, {"reason": state})
            except Exception as exc:
                logging.getLogger(__name__).exception("Task worker failed for task %s", ident)
                try:
                    await self._commit_terminal(
                        ident, "failed", {"reason": type(exc).__name__, "message": safe_error(exc)},
                        event_name="failed", event_data={"error": type(exc).__name__})
                except Exception:
                    logging.getLogger(__name__).exception("Failed to record terminal state for task %s", ident)
            finally:
                if ident is not None:
                    async with self.lifecycle_lock:
                        self.finish_tracking(ident)
                        self.active.discard(ident)
                        self._committed_terminal.discard(ident)
                    self._emit_activity()
                queue.task_done()

    def _detach_identity(self, ident: int) -> None:
        identity = self.in_flight_by_id.pop(ident, None)
        if identity and identity not in self.in_flight_by_id.values():
            self.in_flight.discard(identity)

    def finish_tracking(self, ident: int) -> None:
        self._detach_identity(ident)
        self.cancel_events.pop(ident, None)
        self.tasks.pop(ident, None)
        self._user_cancelled.discard(ident)
        self._progress_locks.pop(ident, None)
        self._task_meta.pop(ident, None)

    def _task_progress_lock(self, ident: int) -> asyncio.Lock:
        lock = self._progress_locks.get(ident)
        if lock is None:
            lock = asyncio.Lock()
            self._progress_locks[ident] = lock
        return lock

    async def _commit_terminal(
        self,
        ident: int,
        state: str,
        report: dict[str, Any],
        updates: list[dict[str, Any]] | None = None,
        *,
        progress: dict[str, int] | None = None,
        event_name: str | None = None,
        event_data: dict[str, Any] | None = None,
    ) -> bool:
        async def _commit() -> bool:
            committed = False
            async with self.lifecycle_lock:
                if ident not in self._committed_terminal:
                    await self.store.run_async(
                        self.store.finish_task, ident, state, report, updates or [], progress=progress
                    )
                    self._committed_terminal.add(ident)
                    self.finish_tracking(ident)
                    self.active.discard(ident)
                    committed = True
            if committed and event_name is not None:
                await self.store.run_async(self.store.task_event, ident, event_name, event_data or {})
            return committed

        return await complete_before_cancel(_commit())

    async def cancel(self, ident: int) -> bool:
        async with self.lifecycle_lock:
            event = self.cancel_events.get(ident)
            if not event or event.is_set():
                return False
            task = await self.store.run_async(self.store.task_progress, ident)
            if not task or task["state"] not in {"queued", "running"}:
                return False
            self._user_cancelled.add(ident)
            event.set()
            if ident in self.active:
                self._detach_identity(ident)
                running = self.tasks.get(ident)
                if running:
                    running.cancel()
            else:
                await self.store.run_async(self.store.task_update, ident, state="cancelled", finished=now())
                await self.store.run_async(self.store.task_event, ident, "cancelled", {})
                self.finish_tracking(ident)
            return True

    async def execute(self, ident: int, cancel_event: asyncio.Event | None = None):
        terminal_committed = False
        try:
            task = await self.store.run_async(self.store.task, ident)
            if task is None:
                return
            options = task["options"]
            settings = await self.store.run_async(self.store.get_settings_model)
            cancel = cancel_event or self.cancel_events.get(ident)
            if cancel is None or cancel.is_set():
                return
            await self.store.run_async(self.store.task_update, ident, state="running", started=now())
            await self.store.run_async(self.store.task_event, ident, "started", {"kind": task["kind"]})
            self._emit_activity(ident, kind=task["kind"], done=0, total=0)
            results, details, updates = [], [], []
            cooldown_skipped = 0
            progress = {"total": 0, "done": 0, "succeeded": 0, "failed": 0}
            filters = dict(options.get("filters", {}))
            source_ids = options.get("source_ids", options.get("sources"))
            if source_ids:
                filters["source_ids"] = source_ids
            group, level, ids = options.get("group", "all"), options.get("level", "standard"), options.get("ids", [])
            kind = task["kind"]
            steps = [kind]
            if kind == "workflow":
                steps = options.get("subtasks") or ["refresh", "detect", "quality"]
            if kind == "watch":
                results, details, updates = await self.watch_sources(ident, source_ids, options.get("eliminate", 0), settings, cancel, progress)
            if "refresh" in steps:
                restore_deleted = bool(options.get("restore_deleted", False))
                sources = [s for s in await self.store.run_async(self.store.list_sources) if s["enabled"]
                           and (not source_ids or s["id"] in source_ids)]
                await self.plan_step(ident, progress, "refresh", len(sources))
                pending_sources = iter(sources)

                async def refresh_worker():
                    for source in pending_sources:
                        if cancel.is_set():
                            raise asyncio.CancelledError
                        report = (await self.source_refresh(source["id"], restore_deleted=True)
                                  if restore_deleted else await self.source_refresh(source["id"]))
                        details.append({"source": source["id"], "source_name": source["name"],
                                        **{k: v for k, v in report.items() if k not in {"ids", "new_ids"}}})
                        await self.advance(ident, progress, report["status"] in {"passed", "partial"},
                                           "source_refresh", {"source": source["id"], "source_name": source["name"],
                                                              "status": report["status"],
                                                              **({"reason": report["reason"]} if report.get("reason") else {})})

                if sources:
                    async with asyncio.TaskGroup() as workers:
                        for _ in range(min(4, len(sources))):
                            workers.create_task(refresh_worker())
                if cancel.is_set():
                    raise asyncio.CancelledError
            if "detect" in steps:
                probe_settings = fast_settings(settings) if options.get("fast") else settings
                bypass_cooldown = bool(ids) or (options.get("only_expired") is False)
                skip_counter: list[int] = [0]
                results = await self.detect(ident, filters, group, level, probe_settings, cancel, ids, progress,
                                            fast=bool(options.get("fast")), bypass_cooldown=bypass_cooldown,
                                            retest_retained=options.get("retest_retained", False),
                                            cooldown_counter=skip_counter)
                cooldown_skipped = skip_counter[0]
            if "quality" in steps:
                manual_quality = kind == "quality"
                resolution_failures: list[dict[str, Any]] = []
                if "detect" in steps:
                    hosts = public_ips(sample.get("resolved_ip") for result in results
                                       for key in ("samples", "trials") for sample in result["data"].get(key, []))
                    turn_hosts = set(public_ips(sample.get("resolved_ip") for result in results if result["protocol"] in TURN_TYPES
                                                for key in ("samples", "trials") for sample in result["data"].get(key, [])))
                    if not settings.quality_cdn_third_party_enabled:
                        edge_known_hosts = set(public_ips(sample.get("resolved_ip") for result in results
                            if result["protocol"] == "cdn" for key in ("samples", "trials")
                            for sample in result["data"].get(key, []) if sample.get("cdn_colo")))
                        hosts = [host for host in hosts if host not in edge_known_hosts or host in turn_hosts]
                else:
                    selection = filters | {"enabled": 1}
                    if options.get("only_passed"):
                        selection["status"] = "passed"
                    if ids:
                        selection["ids"] = ids
                    if group != "all":
                        selection["protocols"] = GROUP_PROTOCOLS[group]
                    if filters.get("enabled") is False:
                        nodes = []
                    elif "list_nodes" in self.store.__dict__:
                        nodes = (await self.store.run_async(self.store.list_nodes, selection, -1))["items"]
                    else:
                        nodes = await self.store.run_async(self.store.select_probe_nodes, selection, include_location=True)
                    hosts, turn_hosts = await self.quality_addresses(
                        nodes, skip_edge_known=not manual_quality and not settings.quality_cdn_third_party_enabled,
                        failures=resolution_failures)
                await self.plan_step(ident, progress, "quality", len(hosts) + len(resolution_failures))
                for failure in resolution_failures:
                    details.append(failure)
                    await self.advance(ident, progress, False, "quality", failure)
                remaining = iter(hosts)

                async def query_worker():
                    for host in remaining:
                        if cancel.is_set():
                            raise asyncio.CancelledError
                        quality_args = {"force": not options.get("only_expired", True), "turn_type": host in turn_hosts,
                                        "cdn_type": host not in turn_hosts, "manual": manual_quality}
                        try:
                            report = await self.quality(host, **quality_args)
                        except TypeError as exc:
                            if not any(f"unexpected keyword argument '{name}'" in str(exc) for name in ("cdn_type", "manual")):
                                raise
                            report = await self.quality(host, force=quality_args["force"], turn_type=quality_args["turn_type"])
                        profile = report.get("profile", {})
                        details.append({"ip": host, **{k: v for k, v in report.items() if k != "profile"},
                                        "location": profile.get("location"), "asn": profile.get("asn")})
                        await self.advance(ident, progress, report["status"] in {"passed", "partial"},
                                     "quality", {"ip": host, "status": report["status"],
                                                 "calls": report.get("calls", 0), "providers": report.get("providers", {})})

                async with asyncio.TaskGroup() as workers:
                    for _ in range(min(8, len(hosts))):
                        workers.create_task(query_worker())
            if cancel.is_set():
                raise asyncio.CancelledError
            if results:
                await self.store.run_async(self.store.task_event, ident, "stage", {"step": "ranking", "count": len(results)})
            async with self._commit_lock:
                comparison, rankings, updated, auto_disabled = await self.compare(results, settings, ident)
                report = {"results": sorted((
                    {k: v for k, v in r.items() if k not in {"data", "_node_fingerprint", "_node_events"}} | {"proxy_suspected": result_has_suspected_tun(r.get("data"))}
                    for r in results
                ), key=lambda r: (r["status"] == "passed", r["node_id"])),
                          "comparison": comparison, "recommendations": rankings,
                          "recommendation_scopes": updated, "details": details, "auto_disabled": auto_disabled}
                if cooldown_skipped:
                    report["cooldown_skipped"] = cooldown_skipped
                state = "completed"
                if "quality" in steps:
                    checks = [item for item in details if "ip" in item]
                    warnings = [{"ip": item["ip"], "provider": provider, "status": status}
                                for item in checks for provider, status in item.get("providers", {}).items()
                                if status not in {"passed", "cached"}]
                    warnings.extend({"ip": item["ip"], "status": item["status"]} for item in checks
                                    if not item.get("providers") and item["status"] not in {"passed", "partial"})
                    warnings.extend(resolution_failures)
                    report["quality_summary"] = {
                        "processed": len(checks) + len(resolution_failures),
                        "updated": sum(bool(item.get("location_updated")) for item in checks),
                        "cached": sum(any(status == "cached" for status in item.get("providers", {}).values()) for item in checks),
                        "calls": sum(item.get("calls", 0) for item in checks), "warnings": warnings,
                    }
                    if manual_quality and not any(item["status"] in {"passed", "partial"} for item in checks):
                        state = "failed"
                if not progress["total"]:
                    report["reason"] = {"detect": "no_eligible_nodes", "quality": "no_public_addresses",
                                        "watch": "no_remote_sources", "refresh": "no_sources"}.get(kind, "no_eligible_nodes")
                async with self.lifecycle_lock:
                    if cancel.is_set():
                        raise asyncio.CancelledError
                    await self.store.run_async(self.store.finish_task, ident, state, report, updates, progress=dict(progress))
                    terminal_committed = True
                    self._committed_terminal.add(ident)
                    self.finish_tracking(ident)
                    self.active.discard(ident)
            await self.store.run_async(self.store.task_event, ident, "finished", {"state": state, "count": progress["done"]})
        except asyncio.CancelledError:
            if not terminal_committed:
                state = "interrupted" if (self._shutting_down and ident not in self._user_cancelled) else "cancelled"
                terminal_committed = await self._commit_terminal(
                    ident, state, {"reason": state}, event_name=state, event_data={}
                )
        except Exception as exc:
            if not terminal_committed:
                terminal_committed = await self._commit_terminal(
                    ident,
                    "failed",
                    {"reason": type(exc).__name__, "message": safe_error(exc)},
                    event_name="failed",
                    event_data={"error": type(exc).__name__},
                )

    async def plan_step(self, ident: int, progress: dict[str, int], step: str, count: int) -> None:
        async with self._task_progress_lock(ident):
            snapshot = {**progress, "total": progress["total"] + count}
            await self.store.run_async(self.store.record_progress, ident, snapshot, "stage", {"step": step, "count": count})
            progress.update(snapshot)
            self._emit_activity(ident, done=snapshot["done"], total=snapshot["total"])

    async def advance(self, ident: int, progress: dict[str, int], passed: bool, event: str, data: dict[str, Any]) -> None:
        async with self._task_progress_lock(ident):
            snapshot = dict(progress)
            snapshot["done"] += 1
            snapshot["succeeded" if passed else "failed"] += 1
            await self.store.run_async(self.store.record_progress, ident, snapshot, event,
                                       {**data, "done": snapshot["done"], "total": snapshot["total"]})
            progress.update(snapshot)
            self._emit_activity(ident, done=snapshot["done"], total=snapshot["total"])

    async def quality_addresses(self, nodes, *, skip_edge_known: bool = False, failures=None):
        addresses = []
        turn_addresses = []
        unknown = {}
        for node in nodes:
            if (skip_edge_known and node["protocol"] == "cdn" and
                    (node.get("location") or {}).get("provider") == "cloudflare"):
                continue
            address = node["quality_ip"]
            if public_ips([address]):
                addresses.append(address)
                if node["protocol"] in TURN_TYPES:
                    turn_addresses.append(address)
            elif self.resolve_quality and address != node["host"]:
                unknown.setdefault(node["host"], []).append(node)
        pending = iter(unknown.items())
        resolved: dict[int, tuple[str, str]] = {}
        turn_ids: set[int] = set()

        async def resolve():
            for host, entries in pending:
                try:
                    address = await self.resolve_quality(host)
                except (OSError, TimeoutError, NodeInputError) as exc:
                    if failures is not None:
                        failures.append({"host": host, "status": "dns_timeout" if isinstance(exc, TimeoutError) else "dns_failed",
                                         "node_ids": [node["id"] for node in entries]})
                    continue
                for node in entries:
                    resolved[node["id"]] = (host, address)
                    if node["protocol"] in TURN_TYPES:
                        turn_ids.add(node["id"])

        async with asyncio.TaskGroup() as workers:
            for _ in range(min(12, len(unknown))):
                workers.create_task(resolve())
        if resolved:
            matched = await self.store.run_async(self.store.save_resolved_addresses, resolved)
            for ident, (_, address) in resolved.items():
                if ident in matched:
                    addresses.append(address)
                    if ident in turn_ids:
                        turn_addresses.append(address)
        return public_ips(addresses), set(public_ips(turn_addresses))

    async def watch_sources(self, ident, source_ids, eliminate, settings, cancel, progress):
        sources = [source for source in await self.store.run_async(self.store.list_sources) if source["enabled"] and source["remote"]
                   and (not source_ids or source["id"] in source_ids)]
        await self.plan_step(ident, progress, "refresh", len(sources))
        details, candidates = [], set()
        changed = []
        for source in sources:
            if cancel.is_set():
                raise asyncio.CancelledError
            report = await self.source_refresh(source["id"], watch=True)
            snapshot = report.pop("snapshot", None)
            previous = report.pop("previous_ids", [])
            current = report.pop("ids", [])
            report.pop("new_ids", None)
            detail = {"source": source["id"], "source_name": source["name"], **report}
            details.append(detail)
            if snapshot:
                union = set(current).union(previous)
                candidates.update(union)
                detail["candidates"] = len(union)
                changed.append((snapshot, union, detail))
            await self.advance(ident, progress, report["status"] == "passed", "source_refresh", detail)
        results = await self.detect(ident, {}, "all", "standard", fast_settings(settings), cancel,
                                    sorted(candidates), progress, fast=True, bypass_cooldown=True) if candidates else []
        scores = {result["node_id"]: result for result in results}

        def worst(node_id):
            result = scores[node_id]
            status = {"failed": 0, "partial": 1, "passed": 2}.get(result["status"], 3)
            score, latency = result.get("score"), result.get("latency")
            return status, score if score is not None else -1, -(latency if latency is not None else float("inf")), node_id

        updates = []
        for snapshot, union, detail in changed:
            measured = sorted(
                (i for i in union if i in scores
                 and classify_failure_tier(scores[i]["status"], scores[i].get("data"))[0] != "env"),
                key=worst,
            )
            dropped = set(measured[:eliminate])
            detail.update(eliminated=len(dropped), retained=len(union - dropped))
            snapshot["eliminated"] = len(dropped)
            updates.append({"source": detail["source"], "snapshot": snapshot, "retained": sorted(union - dropped),
                            "dropped": sorted(dropped)})
        return results, details, updates

    async def detect(self, ident: int, filters: dict[str, Any], group: str, level: str,
                     settings: Settings, cancel: asyncio.Event, ids: list[int], progress: dict[str, int], *,
                     fast: bool = False, bypass_cooldown: bool = False,
                     cooldown_counter: list[int] | None = None, retest_retained: bool = False):
        clean = dict(filters)
        if ids:
            clean["ids"] = ids
            if filters.get("enabled") is None:
                clean.pop("enabled", None)
            else:
                clean["enabled"] = filters["enabled"]
        else:
            clean.update({"enabled": 1})
        groups = {}
        now_iso = now()
        skipped_cd = 0
        for category, protocols in (("cdn", ["cdn"]), ("turn", sorted(TURN_TYPES))):
            if group not in {"all", category} and not (category == "turn" and group in {"turn_server", "turn_relay"}):
                continue
            if filters.get("enabled") is False:
                rows = []
            elif "list_nodes" in self.store.__dict__:
                rows = (await self.store.run_async(
                    self.store.list_nodes, clean | {"protocols": GROUP_PROTOCOLS.get(group, protocols)}, -1))["items"]
            else:
                rows = await self.store.run_async(
                    self.store.select_probe_nodes, clean | {"protocols": GROUP_PROTOCOLS.get(group, protocols)},
                    include_sources=True)
            if ids and filters.get("enabled") is None:
                # STALE slots can be probed after retain without enabling them until publication.
                rows = [r for r in rows if r.get("enabled")
                        or (r.get("lifecycle") == "quarantined" and r.get("disabled_by") in {None, "quarantine"})
                        or (retest_retained and r.get("disabled_by") == "retain")]
            if not bypass_cooldown:
                active_rows = []
                for r in rows:
                    cd_until = r.get("cooldown_until")
                    if r.get("lifecycle") == "cooldown" and isinstance(cd_until, str) and cd_until > now_iso:
                        skipped_cd += 1
                    else:
                        active_rows.append(r)
                rows = active_rows
            groups[category] = rows
        if cooldown_counter is not None:
            cooldown_counter[0] = skipped_cd
        total = sum(map(len, groups.values()))
        level = {"turn_server": "standard", "turn_relay": "full"}.get(group, level)
        await self.plan_step(ident, progress, "turn_relay" if level == "full" and group != "cdn" else "detect", total)
        if skipped_cd:
            await self.store.run_async(self.store.task_event, ident, "cooldown_skipped", {"count": skipped_cd})
        saved_result_ids: dict[int, int | None] = {}
        counted_result_keys: set[int] = set()
        emitted_event_keys: set[int] = set()
        progress_lock = self._task_progress_lock(ident)
        use_combined_commit = (
            hasattr(self.store, "commit_probe_batch")
            and not any(
                name in self.store.__dict__
                for name in ("run_async", "save_results_batch", "task_update", "task_events_batch")
            )
            and type(self.store).save_results_batch is Store.save_results_batch
            and type(self.store).task_update is Store.task_update
            and type(self.store).task_events_batch is Store.task_events_batch
        )

        async def persist_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not results:
                return results

            async def persist() -> list[dict[str, Any]]:
                unsaved = [result for result in results if id(result) not in saved_result_ids]
                if use_combined_commit and unsaved and len(unsaved) == len(results):
                    async with progress_lock:
                        new_ids, snapshot, endpoint_ips = await self.store.run_async(
                            self.store.commit_probe_batch, ident, unsaved, dict(progress)
                        )
                        for result, result_id in zip(unsaved, new_ids, strict=True):
                            key = id(result)
                            saved_result_ids[key] = result_id
                            counted_result_keys.add(key)
                            if result_id is not None:
                                result["result_id"] = result_id
                                emitted_event_keys.add(key)
                        progress.update(snapshot)
                        self._emit_activity(ident, done=snapshot["done"], total=snapshot["total"])
                    if endpoint_ips:
                        await self.store.run_async(self.store._backfill_offline_locations, endpoint_ips)
                    return results
                if unsaved:
                    new_ids = await self.store.run_async(
                        self.store.save_results_batch,
                        [(result["node_id"], ident, result) for result in unsaved],
                    )
                    for result, result_id in zip(unsaved, new_ids, strict=True):
                        saved_result_ids[id(result)] = result_id
                        if result_id is not None:
                            result["result_id"] = result_id
                async with progress_lock:
                    events: list[tuple[str, dict[str, Any]]] = []
                    event_keys: list[int] = []
                    for result in results:
                        key = id(result)
                        result_id = saved_result_ids[key]
                        if key not in counted_result_keys:
                            counted_result_keys.add(key)
                            if result_id is None:
                                progress["done"] += 1
                                progress["failed"] += 1
                            else:
                                passed = result["status"] == "passed"
                                progress["done"] += 1
                                progress["succeeded" if passed else "failed"] += 1
                        if result_id is not None and key not in emitted_event_keys:
                            event_keys.append(key)
                            events.extend(result.get("_node_events", ()))
                            events.append(("progress", {"node_id": result["node_id"], "node": result["node_name"],
                                "status": result["status"], "latency": result.get("latency"),
                                "score": result.get("score"), "level": result.get("level"),
                                "done": progress["done"], "total": progress["total"]}))
                    snapshot = dict(progress)
                    await self.store.run_async(self.store.task_update, ident, **snapshot)
                    if events:
                        await self.store.run_async(self.store.task_events_batch, ident, events)
                        emitted_event_keys.update(event_keys)
                    self._emit_activity(ident, done=snapshot["done"], total=snapshot["total"])
                return results

            saved = await complete_before_cancel(persist())
            for result in saved:
                result.pop("_node_fingerprint", None)
                result.pop("_node_events", None)
                if saved_result_ids.get(id(result)) is None:
                    result.update(status="skipped", failure="node_changed", data={}, score=None,
                                  latency=None, speed=None, success_rate=None, jitter=None)
            return saved

        async def inspect(entry: dict[str, Any], node: Node | None, probe_settings: Settings = settings, *,
                          persist: bool = True) -> dict[str, Any] | None:
            if not node:
                if persist:
                    await self.advance(ident, progress, False, "progress", {"node_id": entry["id"], "status": "skipped"})
                return None
            try:
                if cancel.is_set():
                    raise asyncio.CancelledError
                result = await self.probe(node, probe_settings, level)
                if node.protocol == "cdn" and (probe_settings.download_bytes != settings.download_bytes or probe_settings.cdn_path != settings.cdn_path):
                    result["scope"] = scope_for(node, settings, level)[0]
                if fast:
                    result["scope"] += ":fast"
                result.update(node_id=node.id, node_name=node.name, host=node.host, port=node.port, protocol=node.protocol)
                if node.protocol in TURN_TYPES and level == "full":
                    result["relay_mode"] = probe_settings.relay_mode
                samples = result["data"].get("samples", [])
                node_events: list[tuple[str, dict[str, Any]]] = []
                for sample in samples:
                    if sample.get("relay_peer_addresses") or sample.get("peer_dns_error"):
                        node_events.append(("tcp_target", {"node_id": node.id,
                            **{key: sample[key] for key in ("relay_peer", "peer_dns_source", "peer_local_addresses",
                               "peer_dns_warning", "peer_dns_error", "peer_dns_detail") if key in sample}}))
                    for step in sample.get("tcp_steps", []):
                        node_events.append(("tcp_step", {"node_id": node.id, **step}))
                    if sample.get("connection_bind_ok"):
                        node_events.append(("tcp_probe", {"node_id": node.id,
                            **{key: sample[key] for key in ("probe", "http_status", "tls_server_hello",
                               "relay_ok", "error") if key in sample}}))
                if node.protocol == "cdn":
                    response = next((sample for sample in samples if sample.get("success")), samples[0] if samples else {})
                    result["http_status"] = response.get("http_status")
                if entry.get("source_names"):
                    result["source"] = entry["source_names"]
                if result["status"] in {"failed", "partial"}:
                    failures = [sample.get("error") or sample.get("binding_error")
                                for sample in samples if not sample.get("success")]
                    result["failure"] = next((reason for reason in failures if reason), None)
                    node_events.append(("diagnostic", {"node_id": node.id, "status": result["status"],
                        "failures": failures}))
                if node_events:
                    result["_node_events"] = node_events
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = {"scope": node.protocol + ":task-error", "status": "failed", "level": level,
                          "_node_events": [("node_error", {"node_id": node.id, "error": type(exc).__name__})],
                          "latency": None, "speed": None, "success_rate": 0, "jitter": None, "score": None,
                          "data": {"error": type(exc).__name__}, "node_id": node.id, "node_name": node.name,
                          "host": node.host, "port": node.port, "protocol": node.protocol}
            result["_node_fingerprint"] = node.stored_fingerprint
            return result

        async def run_category(entries, probe_settings: Settings, concurrency: int, *, persist: bool = True,
                               persist_failures_live: bool = False):
            if not entries:
                return []
            collected = []
            local_pending: list[dict[str, Any]] = []
            local_persist_lock = asyncio.Lock()
            flush_error: BaseException | None = None
            exiting_with_error = False

            async def flush_local() -> None:
                async with local_persist_lock:
                    while local_pending:
                        batch = list(local_pending[:8])
                        await persist_results(batch)
                        del local_pending[:len(batch)]

            async def flush_local_periodically() -> None:
                nonlocal flush_error
                while True:
                    await asyncio.sleep(0.5)
                    try:
                        await flush_local()
                    except Exception as exc:
                        flush_error = exc
                        break

            should_flush = persist or persist_failures_live
            flush_task = asyncio.create_task(flush_local_periodically()) if should_flush else None
            worker_count = min(len(entries), max(1, concurrency))
            prefetch_size = min(NODE_LOAD_BATCH_SIZE, max(1, concurrency))
            fetch_lock = asyncio.Lock()
            ready_items: deque[tuple[dict[str, Any], Node | None]] = deque()
            next_offset = 0
            try:
                async def next_item() -> tuple[dict[str, Any], Node | None] | None:
                    nonlocal next_offset
                    async with fetch_lock:
                        if not ready_items:
                            if next_offset >= len(entries):
                                return None
                            if cancel.is_set():
                                raise asyncio.CancelledError
                            chunk = entries[next_offset:next_offset + prefetch_size]
                            next_offset += len(chunk)
                            nodes = await self.store.run_async(self.store.get_nodes, [entry["id"] for entry in chunk])
                            ready_items.extend((entry, nodes.get(entry["id"])) for entry in chunk)
                        return ready_items.popleft()

                async def worker() -> None:
                    while True:
                        if cancel.is_set():
                            raise asyncio.CancelledError
                        item = await next_item()
                        if item is None:
                            return
                        if cancel.is_set():
                            raise asyncio.CancelledError
                        entry, node = item
                        if (result := await inspect(entry, node, probe_settings,
                                                    persist=persist or persist_failures_live)) is not None:
                            collected.append(result)
                            if persist or (persist_failures_live and result["status"] != "passed"):
                                local_pending.append(result)
                                if len(local_pending) >= 8:
                                    await flush_local()

                async with asyncio.TaskGroup() as tg:
                    for _ in range(worker_count):
                        tg.create_task(worker())
                if cancel.is_set():
                    raise asyncio.CancelledError
            except BaseException:
                exiting_with_error = True
                raise
            finally:
                if flush_task:
                    flush_task.cancel()
                    await asyncio.gather(flush_task, return_exceptions=True)
                if should_flush:
                    if exiting_with_error:
                        try:
                            await flush_local()
                        except BaseException:
                            logging.getLogger(__name__).exception("Result cleanup failed during category exit")
                    else:
                        # Retry a failed periodic batch, which remains pending until persisted.
                        await flush_local()
                        if flush_error is not None:
                            logging.getLogger(__name__).warning("Recovered periodic result flush: %s", type(flush_error).__name__)
            return collected

        async def run_two_stage_cdn(entries, preflight_settings: Settings) -> list[dict[str, Any]]:
            """Streaming two-stage CDN pipeline: passed preflight nodes flow immediately to download workers."""
            if not entries:
                return []
            collected: list[dict[str, Any]] = []
            local_pending: list[dict[str, Any]] = []
            local_persist_lock = asyncio.Lock()
            flush_error: BaseException | None = None
            exiting_with_error = False

            async def flush_local() -> None:
                async with local_persist_lock:
                    while local_pending:
                        batch = list(local_pending[:8])
                        await persist_results(batch)
                        del local_pending[:len(batch)]

            async def flush_local_periodically() -> None:
                nonlocal flush_error
                while True:
                    await asyncio.sleep(0.5)
                    try:
                        await flush_local()
                    except Exception as exc:
                        flush_error = exc
                        break

            flush_task = asyncio.create_task(flush_local_periodically())
            preflight_workers = min(len(entries), max(1, settings.cdn_concurrency))
            download_workers = min(len(entries), max(1, settings.download_concurrency))
            prefetch_size = min(NODE_LOAD_BATCH_SIZE, max(1, settings.cdn_concurrency))
            fetch_lock = asyncio.Lock()
            ready_items: deque[tuple[dict[str, Any], Node | None]] = deque()
            next_offset = 0
            download_queue: asyncio.Queue[tuple[dict[str, Any], Node] | None] = asyncio.Queue(
                maxsize=max(download_workers * 8, 64)
            )
            active_preflight = preflight_workers
            preflight_aborted = False
            preflight_tasks: list[asyncio.Task[None]] = []
            download_tasks: list[asyncio.Task[None]] = []
            try:
                async def next_preflight_item() -> tuple[dict[str, Any], Node | None] | None:
                    nonlocal next_offset
                    async with fetch_lock:
                        if not ready_items:
                            if next_offset >= len(entries):
                                return None
                            if cancel.is_set():
                                raise asyncio.CancelledError
                            chunk = entries[next_offset:next_offset + prefetch_size]
                            next_offset += len(chunk)
                            nodes = await self.store.run_async(self.store.get_nodes, [entry["id"] for entry in chunk])
                            ready_items.extend((entry, nodes.get(entry["id"])) for entry in chunk)
                        return ready_items.popleft()

                async def preflight_worker() -> None:
                    nonlocal active_preflight, preflight_aborted
                    completed_normally = False
                    try:
                        while True:
                            if cancel.is_set():
                                raise asyncio.CancelledError
                            item = await next_preflight_item()
                            if item is None:
                                completed_normally = True
                                return
                            if cancel.is_set():
                                raise asyncio.CancelledError
                            entry, node = item
                            result = await inspect(entry, node, preflight_settings, persist=True)
                            if result is None:
                                continue
                            if result["status"] == "passed" and node is not None:
                                await download_queue.put((entry, node))
                            else:
                                collected.append(result)
                                local_pending.append(result)
                                if len(local_pending) >= 8:
                                    await flush_local()
                    finally:
                        if not completed_normally or cancel.is_set():
                            preflight_aborted = True
                            for sibling in preflight_tasks:
                                if sibling is not asyncio.current_task() and not sibling.done():
                                    sibling.cancel()
                            for dl in download_tasks:
                                if not dl.done():
                                    dl.cancel()
                        active_preflight -= 1
                        if active_preflight == 0 and not preflight_aborted and not cancel.is_set():
                            for _ in range(download_workers):
                                await download_queue.put(None)

                async def download_worker() -> None:
                    completed_normally = False
                    try:
                        while True:
                            if cancel.is_set():
                                raise asyncio.CancelledError
                            item = await download_queue.get()
                            if item is None:
                                completed_normally = True
                                return
                            if cancel.is_set():
                                raise asyncio.CancelledError
                            entry, node = item
                            result = await inspect(entry, node, settings, persist=True)
                            if result is not None:
                                collected.append(result)
                                local_pending.append(result)
                                if len(local_pending) >= 8:
                                    await flush_local()
                    finally:
                        if not completed_normally or cancel.is_set():
                            for pf in preflight_tasks:
                                if not pf.done():
                                    pf.cancel()
                            for dl in download_tasks:
                                if dl is not asyncio.current_task() and not dl.done():
                                    dl.cancel()

                async with asyncio.TaskGroup() as tg:
                    for _ in range(preflight_workers):
                        preflight_tasks.append(tg.create_task(preflight_worker()))
                    for _ in range(download_workers):
                        download_tasks.append(tg.create_task(download_worker()))
                if cancel.is_set():
                    raise asyncio.CancelledError
            except BaseException:
                exiting_with_error = True
                raise
            finally:
                if flush_task:
                    flush_task.cancel()
                    await asyncio.gather(flush_task, return_exceptions=True)
                if exiting_with_error:
                    try:
                        await flush_local()
                    except BaseException:
                        logging.getLogger(__name__).exception("Result cleanup failed during two-stage exit")
                else:
                    await flush_local()
                    if flush_error is not None:
                        logging.getLogger(__name__).warning("Recovered periodic result flush: %s", type(flush_error).__name__)
            return collected

        batch = not ids or len(ids) > 1
        two_stage = settings.two_stage_speedtest and batch and bool(groups.get("cdn"))
        if two_stage:
            preflight_settings = settings.model_copy(update={
                "attempts": 1, "retries": 0, "download_bytes": 1,
                "download_duration": 0.5,
                "cdn_path": preflight_cdn_path(settings.cdn_domain, settings.cdn_path),
            })
            try:
                async with asyncio.TaskGroup() as tg:
                    cdn_task = tg.create_task(run_two_stage_cdn(groups.get("cdn", []), preflight_settings))
                    other_task = tg.create_task(
                        run_category(groups.get("turn", []), settings, settings.turn_concurrency)
                    )
                cdn_results, other = cdn_task.result(), other_task.result()
            except* Exception as eg:
                raise eg.exceptions[0] from None
            return [*other, *cdn_results]

        try:
            async with asyncio.TaskGroup() as tg:
                category_tasks = [
                    tg.create_task(
                        run_category(entries, settings, settings.cdn_concurrency if category == "cdn" else settings.turn_concurrency)
                    )
                    for category, entries in groups.items()
                ]
            groups_results = [t.result() for t in category_tasks]
        except* Exception as eg:
            raise eg.exceptions[0] from None
        return [result for values in groups_results for result in values]

    async def compare(self, results: list[dict[str, Any]], settings: Settings, task_id: int | None = None):
        groups: dict[str, list[dict[str, Any]]] = {}
        rankings, updated, auto_disabled = [], [], []
        for result in results:
            if not result.get("node_id") or result.get("status") == "skipped":
                continue
            groups.setdefault(result["scope"], []).append(result)
        comparisons = []
        for scope, values in groups.items():
            baseline, previous_ranks, current = await self.store.run_async(
                self.store.comparison_inputs, scope, [r["node_id"] for r in values], task_id
            )
            examined = {r["node_id"] for r in values}
            new = improved = worse = lost = stable = 0
            available = []
            for result in values:
                old = baseline.get(result["node_id"])
                rid = result.get("result_id")
                latest_global, owned = current.get(result["node_id"], (None, None))
                if task_id is not None and (rid is None or rid != owned):
                    examined.discard(result["node_id"])
                    continue
                if rid is not None and (
                    (old is not None and old.get("id") is not None and old["id"] > rid)
                    or (latest_global is not None and latest_global > rid)
                ):
                    examined.discard(result["node_id"])
                    continue
                comparison = compare_results(result, old, settings) if old else {"new": True, "still_available": False, "lost": False, "improved": False, "worse": False}
                result["comparison"] = comparison
                new += int(old is None)
                improved += int(comparison["improved"])
                worse += int(comparison["worse"])
                lost += int(comparison["lost"])
                stable += int(comparison["still_available"])
                if result["status"] == "passed" and result.get("result_id") is not None:
                    available.append(result)
            changed = []
            if available:
                updated.append(scope)
                policy = settings.update_policy if scope.startswith("cdn:") else "top"
                if policy == "archive_stale":
                    failures = [r["node_id"] for r in values if r["status"] == "failed" and r["node_id"] in examined]
                    auto_disabled.extend(await self.store.run_async(self.store.stale_candidates, scope, failures, settings.stale_days))
                if policy != "latest":
                    available.extend({**row, "result_id": row["id"]} for row in baseline.values()
                                     if row["node_id"] not in examined and row["eligible"] and row["status"] == "passed"
                                     and (task_id is None or row["task_id"] < task_id))
                if policy == "threshold":
                    available = [r for r in available if r.get("score") is not None and r["score"] >= settings.min_recommend_score]

                def order(result: dict[str, Any]) -> tuple[float, float, int]:
                    latency = result.get("latency")
                    return -(result.get("score") or 0), latency if latency is not None else float("inf"), result["node_id"]

                available.sort(key=order)
                if policy == "keep":
                    available.sort(key=lambda r: r["node_id"] in examined or r["node_id"] not in previous_ranks)
                selected = available if policy == "successful" else available[:settings.top_n]
                known = {}
                for rank, result in enumerate(sorted(selected, key=order), 1):
                    known[result["node_id"]] = rank
                    entry = {"scope": scope, "node_id": result["node_id"], "result_id": result["result_id"], "rank": rank}
                    # Only an actual baseline row may nominate a different result owner.
                    if result["node_id"] not in examined:
                        entry["task_id"] = result["task_id"]
                    rankings.append(entry)
                names = {**{i: r["node_name"] for i, r in baseline.items()}, **{r["node_id"]: r["node_name"] for r in values}}
                changed = [{"node_id": node_id, "name": names.get(node_id),
                            "previous_rank": previous_ranks.get(node_id), "rank": known.get(node_id)}
                           for node_id in sorted(previous_ranks.keys() | known.keys()) if previous_ranks.get(node_id) != known.get(node_id)]
            comparisons.append({"scope": scope, "new": new, "stable": stable, "improved": improved,
                                "worse": worse, "lost": lost, "disappeared": sum(r["node_id"] not in examined for r in baseline.values()),
                                "rank_changes": changed, "recommendations_kept": bool(previous_ranks) and scope not in updated})
        return comparisons, rankings, updated, auto_disabled


def public_ips(values: Iterable[str | None]) -> list[str]:
    addresses: dict[str, None] = {}
    for value in values:
        if value is None:
            continue
        try:
            ip = ip_address(value)
        except ValueError:
            continue
        if isinstance(ip, IPv6Address):
            if ip.scope_id:
                continue
            ip = ip.ipv4_mapped or ip
        if ip.is_global and not (ip.is_multicast or ip.is_reserved):
            addresses[ip.compressed] = None
    return list(addresses)


def safe_error(exc):
    text = (str(exc).splitlines() or [type(exc).__name__])[0][:200]
    for token in text.split():
        if "@" in token or "://" in token or len(token) >= 32 and all(c.isalnum() or c in "-_=" for c in token):
            return type(exc).__name__
    return text
