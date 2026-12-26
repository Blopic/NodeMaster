import asyncio
from array import array
import ipaddress
import json
import logging
import os
import sqlite3
import secrets
import threading
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException, Path as FastAPIPath, Query, Request
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import FileResponse, RedirectResponse, Response

from ._compat_pydantic import (
    CompatBaseModel as BaseModel,
    Field,
    ValidationError,
    collection_field,
    pattern_field,
    strict_int_type,
)

from . import __version__
from .config import Settings, resolve_data_dir
from .jobs import TaskManager
from .ranking import RankingCache, RankingEntry, score_node
from .network_info import IP_TYPES
from .nodes import MAX_INPUT, PROTOCOLS, TURN_TYPES, NodeInputError, TEXT_ENDPOINT, canonical_json, endpoint, parse_one, parse_payload, render_export
from .probes import check_relay_target, detect
from .quality import KEY_PROVIDERS, QualityService
from .offline_geo import OfflineGeoDatabase, database_status, update_databases
from .sources import FakeIPResolution, limited_get, normalize_url, pasted_source_url, public_address, public_get, public_host, refresh_source, resolve_public
from .turn_tcp import resolve_tcp_target
from .store import LIFECYCLE_STATES, Store, parse_region_latency_limits

LOG = logging.getLogger("nodemaster")
WEB_ROOT = Path(__file__).parent / "static"
PLAN_ZONE = datetime.now().astimezone().tzinfo
FILTER_NUMBERS = {"min_score", "min_quality_score", "max_latency", "min_speed", "min_success", "max_jitter"}
FILTER_CHOICES = {"protocol": PROTOCOLS, "status": {"untested", "unsupported", "passed", "partial", "failed"},
                  "country": None, "ip_type": IP_TYPES, "relay_mode": {"udp", "echo", "stun", "tcp"},
                  "lifecycle": set(LIFECYCLE_STATES)}
PRESET_FILTERS = FILTER_NUMBERS | {"q", "protocol", "status", "country", "ip_type", "enabled", "source", "tag", "family", "port", "scope", "sort", "ascending", "recommended", "region_latency_limits", "per_region_limit", "relay_mode", "lifecycle"}
SUGGESTION_FILTERS = {"country", "ip_type", "min_success", "min_quality_score", "max_latency", "min_speed", "per_region_limit", "region_latency_limits", "relay_mode"}
Workspace = Literal["cdn", "turn", "all"]
SuggestionGroup = Literal["cdn", "turn", "turn_server", "all"]
SuggestionPresetGroup = Literal["cdn", "turn", "turn_server"]
SuggestionMode = Literal["combined", "overall", "latency", "stability", "quality"]
MAX_DB_ID = 2**63 - 1
MAX_NAMED_SOURCE_BYTES = 1024 * 1024
DbId = strict_int_type(ge=1, le=MAX_DB_ID)
PathId = Annotated[int, FastAPIPath(ge=1, le=MAX_DB_ID)]


def error(status: int, message: str) -> HTTPException:
    return HTTPException(status, message)


def safe_host(url: str) -> str:
    try:
        return public_host(url)
    except NodeInputError as exc:
        raise error(422, str(exc)) from exc


def validate_https_target(url: str, proxy_url: str = "") -> str:
    host = safe_host(url)
    if proxy_url:
        proxy_host = urlsplit(proxy_url).hostname
        if proxy_host and proxy_host.casefold() == host:
            raise error(422, "查询地址不能与本地代理地址相同")
    return url


class Body(BaseModel):
    model_config = {"extra": "forbid"}


class ImportBody(Body):
    content: str = Field(max_length=MAX_INPUT)
    format: Literal["auto", "txt", "csv", "json", "yaml", "cidr"] = "auto"
    kind: Literal["nodes", "cdn"] = "nodes"
    name: str | None = Field(default=None, max_length=100)
    tags: list[str] = collection_field(default_factory=list, max_length=30)
    max_candidates: int | None = Field(default=None, ge=1, le=256)
    restore_deleted: bool = True


class ResolveEndpointItem(Body):
    content: str = Field(min_length=1, max_length=2048)
    kind: Literal["nodes", "cdn"] = "nodes"


class ResolveEndpointsBody(Body):
    items: list[ResolveEndpointItem] = collection_field(min_length=1, max_length=2000)
    restore_deleted: bool = True


class NodeBody(Body):
    name: str = Field(default="", max_length=160)
    protocol: str
    host: str
    port: int = Field(ge=1, le=65535)
    transport: str | None = None
    config: dict[str, Any] = collection_field(default_factory=dict, max_length=50)
    notes: str = Field(default="", max_length=2000)
    tags: list[str] = collection_field(default_factory=list, max_length=30)


class NodeUpdateBody(Body):
    name: str | None = Field(default=None, max_length=160)
    host: str | None = Field(default=None, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    transport: str | None = Field(default=None, max_length=20)
    config: dict[str, Any] | None = collection_field(default=None, max_length=50)
    notes: str | None = Field(default=None, max_length=2000)
    tags: list[str] | None = collection_field(default=None, max_length=30)
    auth_username: str | None = Field(default=None, max_length=256)
    auth_password: str | None = Field(default=None, max_length=256)
    clear_auth: bool = False


class TurnEchoCheckBody(Body):
    relay_mode: Literal["echo", "stun", "tcp"] | None = None
    relay_host: str | None = Field(default=None, max_length=255)
    relay_port: int | None = Field(default=None, ge=1, le=65535)
    relay_echo_timeout: float | None = Field(default=None, ge=0.05, le=15)
    relay_tcp_host: str | None = Field(default=None, max_length=255)
    relay_tcp_port: int | None = Field(default=None, ge=1, le=65535)
    relay_tcp_probe: Literal["auto", "http", "tls", "http_ip"] | None = None
    relay_tcp_path: str | None = Field(default=None, max_length=1500)
    connect_timeout: float | None = Field(default=None, ge=0.05, le=20)
    request_timeout: float | None = Field(default=None, ge=0.05, le=30)


class SourceBody(Body):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["nodes", "cdn", "official"]
    format: Literal["auto", "txt", "csv", "json", "yaml", "cidr"]
    content: str = Field(max_length=2048)
    max_candidates: int | None = Field(default=None, ge=1, le=256)
    enabled: bool = True


class SourceUpdate(Body):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    max_candidates: int | None = Field(default=None, ge=1, le=256)
    enabled: bool | None = None


class SourceBatch(Body):
    urls: str = Field(min_length=1, max_length=2_097_152)
    name: str = Field(default="", max_length=80)
    kind: Literal["nodes", "cdn"] = "cdn"
    format: Literal["auto", "txt", "csv", "json", "yaml", "cidr"] = "auto"


class NodeActions(Body):
    ids: list[DbId] = collection_field(min_length=1, max_length=1000)
    action: Literal["enable", "disable", "metadata", "delete"]
    tags: list[str] = collection_field(default_factory=list, max_length=30)
    tag_mode: Literal["add", "remove", "replace"] = "add"
    notes: str | None = Field(default=None, max_length=2000)
    clear_notes: bool = False
    confirm: bool = False


class NodeSelection(Body):
    filters: dict[str, Any] = collection_field(default_factory=dict, max_length=24)


class GistActiveBody(Body):
    scope: str = pattern_field(r"^[a-f0-9]{64}$")
    ids: list[DbId] = collection_field(max_length=100000)
    restore_retained: bool = True


class RetainBody(NodeSelection):
    token: str | None = pattern_field(r"^[0-9a-f]{64}$", default=None)
    mode: Literal["disable", "delete"] = "disable"


class RestoreBody(Body):
    workspace: Workspace = "all"
    source_id: DbId | None = None
    ids: list[DbId] | None = collection_field(default=None, max_length=5000)
    include_quarantined: bool = False


class PurgeBody(Body):
    workspace: Workspace = "all"
    ids: list[DbId] | None = collection_field(default=None, max_length=5000)
    clear_eliminated: bool = False
    confirm: bool = False


class SuggestionPreset(NodeSelection):
    mode: SuggestionMode = "combined"


class RecommendationSelection(NodeSelection):
    group: SuggestionGroup = "cdn"
    mode: SuggestionMode = "overall"
    all_matches: bool = False
    offset: int = Field(default=0, ge=0, le=1_000_000)
    limit: int | None = Field(default=None, ge=1, le=500)


class ExportBody(NodeSelection):
    format: Literal["txt", "csv", "json", "yaml", "template"]
    sensitive: bool = False
    confirm: bool = False
    template: str = Field(default="$address", max_length=1000)


    suffix: str = Field(default="", max_length=500)
    preferred_endpoint: str = Field(default="", max_length=300)
    recommendation: RecommendationSelection | None = None
    task_id: DbId | None = None
    addresses_only: bool = False


class TaskBody(Body):
    model_config = {"extra": "forbid", "populate_by_name": True}
    kind: Literal["detect", "refresh", "quality", "workflow", "watch"] = "detect"
    group: Literal["all", "cdn", "turn", "turn_server", "turn_relay"] = "all"
    ids: list[DbId] = collection_field(default_factory=list, max_length=5000)
    source_ids: list[DbId] = collection_field(default_factory=list, max_length=100, alias="sources")
    level: Literal["quick", "standard", "full"] = "standard"
    fast: bool = False
    only_expired: bool = True
    retest_retained: bool = False
    filters: dict[str, Any] = collection_field(default_factory=dict, max_length=24)
    subtasks: list[Literal["refresh", "detect", "quality"]] = collection_field(default_factory=list, max_length=3)
    eliminate: int = Field(default=0, ge=0)
    only_passed: bool = False
    restore_deleted: bool = False


class ScheduleBody(Body):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["detect", "refresh", "quality", "workflow", "watch"]
    minutes: int = Field(default=60, ge=1, le=525600)
    cron: str | None = Field(default=None, max_length=120)
    enabled: bool = True
    options: dict[str, Any] = collection_field(default_factory=dict, max_length=20)


async def read_limited_body(request: Request, max_bytes: int = 3 * 1024 * 1024, *, message: str = "请求体过大") -> bytes:
    length = request.headers.get("content-length")
    if length is not None:
        digits = length.lstrip("0") or "0"
        if (not length.isascii() or not length.isdecimal()
                or len(digits) > len(str(max_bytes)) or int(digits) > max_bytes):
            raise error(413, message)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise error(413, message)
        body.extend(chunk)
    return bytes(body)


async def _decode_body(body: bytes, decode):
    if len(body) >= 64 * 1024:
        return await asyncio.to_thread(decode, body)
    return decode(body)


async def read_json_body(request: Request, *, max_bytes: int = 3 * 1024 * 1024, invalid_message: str = "请求体格式无效") -> Any:
    body = await read_limited_body(request, max_bytes)
    try:
        return await _decode_body(body, json.loads)
    except (ValueError, TypeError, RecursionError) as exc:
        raise error(422, invalid_message) from exc


async def get_model(request: Request, model):
    body = await read_limited_body(request)
    try:
        return await _decode_body(body, model.model_validate_json)
    except (ValidationError, RecursionError) as exc:
        raise error(422, "请求参数无效") from exc


def check_filters(query: dict[str, Any]) -> dict[str, Any]:
    values = dict(query)
    max_id = 2**63 - 1  # SQLite INTEGER PRIMARY KEY
    try:
        for key in FILTER_NUMBERS:
            if values.get(key) is not None:
                if isinstance(values[key], bool):
                    raise ValueError
                number = float(values[key])
                if not isfinite(number) or number < 0:
                    raise ValueError
                if key in {"min_score", "min_quality_score", "min_success"} and number > 100:
                    raise ValueError
                values[key] = number
        for key, maximum in (("port", 65535), ("source", max_id), ("family", 6)):
            if values.get(key) is not None:
                value = values[key]
                if isinstance(value, str):
                    value = int(value)
                if type(value) is not int or not 1 <= value <= maximum:
                    raise ValueError
                values[key] = value
        for key in ("q", "transport", "tag", "scope", "sort", "group", "workspace", "region_latency_limits"):
            if values.get(key) is not None and not isinstance(values[key], str):
                raise ValueError
        if values.get("region_latency_limits") is not None:
            parse_region_latency_limits(values["region_latency_limits"])
        if values.get("per_region_limit") is not None:
            limit = values["per_region_limit"]
            if isinstance(limit, str):
                limit = int(limit.strip() or 0)
            if type(limit) is not int or not 0 <= limit <= 5000:
                raise ValueError
            values["per_region_limit"] = limit
        for key, choices in FILTER_CHOICES.items():
            value = values.get(key)
            if value is None:
                continue
            if key == "relay_mode" and not isinstance(value, str):
                raise ValueError
            options = value if isinstance(value, list) else [value]
            if len(options) > 250 or any(not isinstance(item, str) or not item.strip() or len(item) > 100 for item in options):
                raise ValueError
            options = list(dict.fromkeys(item.strip() for item in options))
            if choices is not None and any(item not in choices for item in options):
                raise ValueError
            values[key] = options if isinstance(value, list) else options[0]
        for key in ("enabled", "recommended", "ascending"):
            if values.get(key) is not None and not isinstance(values[key], bool):
                if type(values[key]) is int and values[key] in (0, 1):
                    values[key] = bool(values[key])
                else:
                    raise ValueError
        for key in ("ids", "source_ids"):
            ids = values.get(key)
            if ids is None:
                continue
            if isinstance(ids, str):
                ids = json.loads(ids)
            if not isinstance(ids, list):
                raise ValueError
            if len(ids) > 5000:
                raise error(422, "节点筛选上限为 5000 条" if key == "ids" else "来源筛选上限为 5000 条")
            if any(type(ident) is not int or not 1 <= ident <= max_id for ident in ids):
                raise ValueError
            values[key] = ids
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise error(422, "筛选参数格式无效") from exc
    if values.get("sort") not in {None, "name", "latency", "speed", "score", "success", "jitter", "quality", "tested", "recent", "region"}:
        raise error(422, "排序字段无效")
    if values.get("family") not in {None, 4, 6} or values.get("group") not in {None, "turn"}:
        raise error(422, "地址版本或协议组无效")
    if values.get("workspace") not in {None, "cdn", "turn", "all"}:
        raise error(422, "节点分类无效")
    return values


def check_suggestion_filters(filters: dict[str, Any]) -> dict[str, Any]:
    values = check_filters({key: value for key, value in filters.items() if key in SUGGESTION_FILTERS and value is not None})
    if any(values.get(key, 0) > 100 for key in ("min_success", "min_quality_score")):
        raise error(422, "推荐筛选的成功率和 IP 风险参考分须在 0–100 之间")
    if "per_region_limit" in values:
        limit = values["per_region_limit"]
        if isinstance(limit, str):
            try:
                limit = int(limit.strip()) if limit.strip() else 0
            except ValueError:
                limit = None
        if type(limit) is not int or not 0 <= limit <= 5000:
            raise error(422, "每地区择优数量须为非负整数")
        values["per_region_limit"] = limit
    return values


def limit_ranked_regions(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if not limit:
        return rows
    counts: dict[str, int] = {}
    kept = []
    for row in rows:
        location = row.get("location") or {}
        country = row.get("_country") or (location.get("country") or "").strip().upper()
        if country in {"UNKNOWN", "未知", "地区未知"}:
            country = ""
        count = counts.get(country, 0)
        if count < limit:
            counts[country] = count + 1
            kept.append(row)
    return kept


def create_app(data_dir: str | os.PathLike | None = None, *, allowed_hosts: list[str] | None = None,
               probe=None, on_task_activity=None) -> FastAPI:
    directory = resolve_data_dir(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    store = Store(directory)
    store.initialize()
    # Reserve space for displayed pages even when one packed order fills its row budget.
    ranked_cache = RankingCache(max_rows=100_000, max_bytes=1 * 1024 * 1024, max_entries=16)
    page_cache = RankingCache(max_rows=1_000, max_bytes=1 * 1024 * 1024, max_entries=48)
    port = int(os.environ.get("NODEMASTER_PORT", "8765"))
    auth_token = os.environ.get("NODEMASTER_AUTH_TOKEN", "").strip()
    auth_cookie_name = "nm_auth"
    security_headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; base-uri 'self'; frame-ancestors 'none'",
    }
    hostnames = sorted(set(allowed_hosts or ["127.0.0.1", "localhost", "[::1]", f"127.0.0.1:{port}", "testserver"]))
    scheduler = AsyncIOScheduler(timezone=PLAN_ZONE)
    schedule_lock = asyncio.Lock()

    class _ClientGen:
        def __init__(self, proxy_url: str, quality_http: httpx.AsyncClient, source_http: httpx.AsyncClient):
            self.proxy_url = proxy_url
            self.quality_http = quality_http
            self.source_http = source_http
            self.active = 0
            self.retired = False
            self.closed = False

    preset_lock = threading.Lock()
    client_lock: asyncio.Lock | None = None
    client_lock_loop: asyncio.AbstractEventLoop | None = None
    settings_lock: asyncio.Lock | None = None
    settings_lock_loop: asyncio.AbstractEventLoop | None = None
    current_gen: _ClientGen | None = None
    retired_gens: set[_ClientGen] = set()
    closing_tasks: set[asyncio.Task[None]] = set()

    def get_client_lock() -> asyncio.Lock:
        nonlocal client_lock, client_lock_loop
        loop = asyncio.get_running_loop()
        if client_lock is None or client_lock_loop is not loop:
            client_lock = asyncio.Lock()
            client_lock_loop = loop
        return client_lock

    def get_settings_lock() -> asyncio.Lock:
        nonlocal settings_lock, settings_lock_loop
        loop = asyncio.get_running_loop()
        if settings_lock is None or settings_lock_loop is not loop:
            settings_lock = asyncio.Lock()
            settings_lock_loop = loop
        return settings_lock

    async def _close_gen(gen: _ClientGen) -> None:
        try:
            await gen.source_http.aclose()
        finally:
            await gen.quality_http.aclose()

    def _start_close(gen: _ClientGen) -> asyncio.Task[None] | None:
        if not gen.retired or gen.active > 0 or gen.closed:
            return None
        gen.closed = True
        retired_gens.discard(gen)
        task = asyncio.create_task(_close_gen(gen))
        closing_tasks.add(task)
        task.add_done_callback(closing_tasks.discard)
        return task

    def build_http_clients(proxy_url: str) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
        common: dict[str, Any] = {"headers": {"User-Agent": "NodeMaster/1"}}
        if proxy_url:
            common.update(trust_env=False, proxy=proxy_url)
        else:
            common["trust_env"] = True
        quality_client = httpx.AsyncClient(
            timeout=httpx.Timeout(12), follow_redirects=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=12), **common,
        )
        # Pinned requests always send Connection: close; domain-based proxy requests can safely reuse TLS pools.
        source_client = httpx.AsyncClient(
            timeout=httpx.Timeout(15),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8), **common,
        )
        return quality_client, source_client

    async def sync_http_clients(proxy_url: str) -> None:
        nonlocal current_gen
        if current_gen is None or proxy_url == current_gen.proxy_url:
            return
        async with get_client_lock():
            if current_gen is None or proxy_url == current_gen.proxy_url:
                return
            old_gen = current_gen
            new_q, new_s = build_http_clients(proxy_url)
            new_gen = _ClientGen(proxy_url, new_q, new_s)
            current_gen = new_gen
            app.state.http = new_q
            app.state.source_http = new_s
            app.state.quality_service.client = new_q
            old_gen.retired = True
            retired_gens.add(old_gen)
            close_task = _start_close(old_gen)
        if close_task is not None:
            await asyncio.shield(close_task)

    @asynccontextmanager
    async def lease_quality_client():
        gen = current_gen
        service = app.state.quality_service
        if gen is None or service.client is not gen.quality_http:
            yield service.client
            return
        gen.active += 1
        try:
            yield gen.quality_http
        finally:
            gen.active -= 1
            close_task = _start_close(gen)
            if close_task is not None:
                await asyncio.shield(close_task)

    @asynccontextmanager
    async def lease_source_client():
        gen = current_gen
        if gen is None or app.state.source_http is not gen.source_http:
            yield app.state.source_http
            return
        gen.active += 1
        try:
            yield gen.source_http
        finally:
            gen.active -= 1
            close_task = _start_close(gen)
            if close_task is not None:
                await asyncio.shield(close_task)

    async def quality(ip: str, **kwargs):
        service = app.state.quality_service
        cfg = await async_settings()
        await sync_http_clients(cfg.quality_proxy_url)
        service.settings = cfg
        service.keys = await db(store.get_provider_keys, KEY_PROVIDERS)
        return await service.check(ip, **kwargs)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal current_gen
        initial = await async_settings()
        quality_http, source_http = build_http_clients(initial.quality_proxy_url)
        current_gen = _ClientGen(initial.quality_proxy_url, quality_http, source_http)
        app.state.http = quality_http
        app.state.source_http = source_http
        app.state.quality_service = QualityService(store, initial, quality_http,
                                                   client_provider=lease_quality_client)
        async def refresh(source_id: int, **kwargs):
            cfg = await async_settings()
            await sync_http_clients(cfg.quality_proxy_url)
            async with lease_source_client() as client:
                return await refresh_source(store, source_id, cfg, client, use_proxy_host=True, **kwargs)
        app.state.manager = TaskManager(store, probe=detect if probe is None else probe,
                                        quality=quality, source_refresh=refresh, resolve_quality=resolve_quality,
                                        on_activity=on_task_activity)
        await app.state.manager.start()
        async def clean_maintenance():
            try:
                cfg = await async_settings()
                await db(store.clean_history, cfg.quality_retention_days, cfg.history_retention_days, cfg.backup_keep_count)
            except Exception:
                LOG.exception("Local maintenance cleanup failed")
        scheduler.add_job(clean_maintenance, "interval", hours=12, id="clean-quality", replace_existing=True)
        scheduler.start(paused=True)
        try:
            for row in await db(store.schedules):
                attach_schedule(row, allow_overdue_catchup=True)
            scheduler.resume()
            yield
        finally:
            scheduler.shutdown(wait=False)
            await app.state.manager.close()
            inflight = list(app.state.quality_service.inflight.values())
            for task in inflight:
                task.cancel()
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
            pending = list(retired_gens)
            if current_gen is not None:
                current_gen.retired = True
                pending.append(current_gen)
                current_gen = None
            for gen in pending:
                if not gen.closed:
                    gen.closed = True
                    retired_gens.discard(gen)
                    task = asyncio.create_task(_close_gen(gen))
                    closing_tasks.add(task)
                    task.add_done_callback(closing_tasks.discard)
            if closing_tasks:
                await asyncio.gather(*list(closing_tasks), return_exceptions=True)
            await db(store.close_offline_geo)
            service = getattr(app.state, "quality_service", None)
            if service is not None:
                await asyncio.to_thread(service.offline_geo.close)

    app = FastAPI(title="NodeMaster", version=__version__, lifespan=lifespan)
    app.state.store, app.state.directory, app.state.scheduler = store, directory, scheduler
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hostnames)

    async def db(operation, *args, **kwargs):
        return await store.run_async(operation, *args, **kwargs)

    @app.middleware("http")
    async def local_guard(request: Request, call_next):
        if request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            return Response("只允许本机使用", status_code=403)
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("sec-fetch-site") == "cross-site":
            return Response("拒绝跨来源请求", status_code=403)
        if origin:
            try:
                part = urlsplit(origin)
                origin_port = part.port or (443 if part.scheme == "https" else 80)
            except ValueError:
                return Response("拒绝跨来源请求", status_code=403)
            expected_ports = {port}
            raw_dev_port = os.environ.get("NODEMASTER_DEV_PORT", "").strip()
            if raw_dev_port.isascii() and raw_dev_port.isdigit():
                dev_port = int(raw_dev_port)
                if 1 <= dev_port <= 65535:
                    expected_ports.add(dev_port)
            if part.scheme not in {"http", "https"} or part.hostname not in {"localhost", "127.0.0.1", "::1"} or origin_port not in expected_ports:
                return Response("拒绝跨来源请求", status_code=403)
        if auth_token:
            path = request.url.path
            if request.method == "GET" and path == "/api/health":
                pass
            elif request.method == "GET" and path == "/" and "token" in request.query_params:
                candidate = request.query_params.get("token", "")
                if not secrets.compare_digest(candidate, auth_token):
                    return Response("未授权的本地访问", status_code=403)
                redirect = RedirectResponse(url="/", status_code=302)
                redirect.set_cookie(
                    key=auth_cookie_name,
                    value=auth_token,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
                redirect.headers.update(security_headers)
                return redirect
            else:
                cookie_val = request.cookies.get(auth_cookie_name, "")
                if not cookie_val or not secrets.compare_digest(cookie_val, auth_token):
                    return Response("未授权的本地访问", status_code=403)
        response = await call_next(request)
        response.headers.update(security_headers)
        return response

    def settings() -> Settings:
        return store.get_settings_model()

    async def async_settings() -> Settings:
        return await db(store.get_settings_model)

    def filter_presets() -> dict[str, Any]:
        try:
            data = json.loads((directory / "node-filters.json").read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            for key, value in data.items():
                region_presets = (key == "region-latency-presets" and isinstance(value, list)
                                  and all(isinstance(item, dict) for item in value))
                if not isinstance(value, dict) and not region_presets:
                    raise ValueError
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise error(500, "无法读取 node-filters.json，请检查文件格式") from exc

    def write_filter_preset(key: str, value: Any) -> None:
        with preset_lock:
            presets = filter_presets()
            presets[key] = value
            temporary = None
            try:
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
                    temporary = Path(stream.name)
                    json.dump(presets, stream, ensure_ascii=False, indent=2, allow_nan=False)
                    stream.write("\n")
                temporary.replace(directory / "node-filters.json")
            except OSError as exc:
                raise error(500, "无法写入 node-filters.json") from exc
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    async def resolve_quality(host: str) -> str:
        app_settings = await async_settings()
        try:
            async with asyncio.timeout(app_settings.connect_timeout):
                return (await resolve_public(host))[0]
        except FakeIPResolution:
            try:
                kwargs = {"proxy_url": app_settings.quality_proxy_url} if app_settings.quality_proxy_url else {}
                return (await resolve_tcp_target(host, 443, app_settings.connect_timeout, {}, **kwargs))[0]
            except ValueError as exc:
                raise NodeInputError(str(exc)) from exc

    def attach_schedule(row: dict[str, Any], *, allow_overdue_catchup: bool = False) -> None:
        async def submit():
            async with schedule_lock:
                current = scheduler.get_job(f"schedule-{row['id']}")
                if current is None or current.func is not submit or not row["enabled"]:
                    return  # The trigger was replaced or removed while this callback was queued.
                task_id = await app.state.manager.enqueue(row["kind"], row["options"])
                await db(store.record_schedule_run, row["id"], task_id)

        trigger = CronTrigger.from_crontab(row["cron"], timezone=PLAN_ZONE) if row.get("cron") else "interval"
        job_kwargs: dict[str, Any] = {}
        if trigger == "interval":
            job_kwargs["minutes"] = row["minutes"]
            if row["enabled"] and row.get("last_run_at"):
                try:
                    last_dt = datetime.fromisoformat(row["last_run_at"])
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=UTC)
                    due = last_dt.astimezone(PLAN_ZONE) + timedelta(minutes=row["minutes"])
                    now_local = datetime.now(PLAN_ZONE)
                    if due > now_local:
                        job_kwargs["next_run_time"] = due
                    elif allow_overdue_catchup:
                        job_kwargs["next_run_time"] = now_local + timedelta(seconds=5)
                except (ValueError, TypeError):
                    pass
        if not row["enabled"]:
            job_kwargs["next_run_time"] = None
        scheduler.add_job(submit, trigger, **job_kwargs,
            id=f"schedule-{row['id']}", replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=90)

    async def make_schedule(body: ScheduleBody, ident: int | None) -> int:
        if body.cron:
            try:
                CronTrigger.from_crontab(body.cron, timezone=PLAN_ZONE)
            except ValueError as exc:
                raise error(422, "Cron 需要 5 个有效时间字段") from exc
        if "kind" in body.options:
            raise error(422, "计划类型应单独设置")
        try:
            task = TaskBody.model_validate({**body.options, "kind": body.kind})
        except ValidationError as exc:
            raise error(422, "计划参数无效") from exc
        async with schedule_lock:
            saved = await db(store.save_schedule, {**body.model_dump(exclude={"options"}),
                                                   "options": await task_options(task)}, ident)
            if saved is None:
                raise error(404, "计划不存在")
            schedules = await db(store.schedules)
            row = next((r for r in schedules if r["id"] == saved), None)
            if row is None:
                raise error(404, "计划不存在")
            attach_schedule(row)
            return saved

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "version": app.version, "local_only": True}

    @app.get("/api/summary")
    async def summary():
        data = await db(store.summary)
        proxies = getproxies()
        data["network_status"]["proxy_env"] = any(bool(proxies.get(k)) for k in ("http", "https", "all"))
        return data

    @app.get("/api/nodes")
    async def list_nodes(q: str | None = None, protocol: list[str] | None = Query(default=None), transport: str | None = None,
        group: Literal["turn"] | None = None,
        status: list[str] | None = Query(default=None), family: int | None = Query(default=None, ge=4, le=6),
        port: int | None = Query(default=None, ge=1, le=65535), source: int | None = Query(default=None, ge=1, le=MAX_DB_ID),
        tag: str | None = None, country: list[str] | None = Query(default=None), ip_type: list[str] | None = Query(default=None),
        lifecycle: list[str] | None = Query(default=None),
        workspace: Workspace | None = None,
        enabled: bool | None = None, recommended: bool = False,
        min_score: float | None = Query(default=None, ge=0, le=100), max_latency: float | None = Query(default=None, ge=0),
        min_quality_score: float | None = Query(default=None, ge=0, le=100),
        min_speed: float | None = Query(default=None, ge=0), min_success: float | None = Query(default=None, ge=0, le=100),
        max_jitter: float | None = Query(default=None, ge=0), scope: str | None = None,
        relay_mode: Literal["udp", "echo", "stun", "tcp"] | None = None,
        region_latency_limits: str | None = Query(default=None, max_length=2048),
        per_region_limit: str | None = Query(default=None, max_length=32),
        sort: str | None = None, ascending: bool | None = None,
        limit: int = Query(default=50, ge=1, le=250), offset: int = Query(default=0, ge=0, le=1_000_000)):
        filters = check_filters(locals())
        filters.pop("limit", None); filters.pop("offset", None)
        return await db(store.list_nodes, filters, limit, offset)

    @app.get("/api/nodes/regions")
    async def node_regions(workspace: Workspace | None = None):
        return await db(store.node_regions, workspace)

    @app.get("/api/nodes/filter-preset")
    async def read_filter_preset(workspace: Workspace = "all"):
        presets = await asyncio.to_thread(filter_presets)
        fallback = await db(store.get_setting, "node_filter_preset", {}) if workspace in {"all", "cdn"} else {}
        return {"filters": presets.get(workspace, fallback)}

    @app.put("/api/nodes/filter-preset")
    async def save_filter_preset(request: Request, workspace: Workspace = "all"):
        body = await get_model(request, NodeSelection)
        if body.filters.keys() - PRESET_FILTERS:
            raise error(422, "包含不支持的筛选参数")
        filters = check_filters(body.filters)
        await asyncio.to_thread(write_filter_preset, workspace, filters)
        return {"filters": filters}

    @app.post("/api/nodes/gist-active")
    async def gist_active(request: Request):
        body = await get_model(request, GistActiveBody)
        try:
            return await db(store.set_gist_active, body.scope, body.ids, restore_retained=body.restore_retained)
        except LookupError as exc:
            raise error(409, str(exc)) from exc

    @app.post("/api/nodes/retain")
    async def retain_nodes(request: Request):
        body = await get_model(request, RetainBody)
        filters = check_filters(body.filters)
        try:
            return await db(store.retain_nodes, filters, body.token, mode=body.mode)
        except LookupError as exc:
            raise error(409, str(exc)) from exc
        except ValueError as exc:
            raise error(422, str(exc)) from exc

    @app.post("/api/nodes/restore")
    async def restore_nodes(request: Request):
        body = await get_model(request, RestoreBody)
        try:
            return await db(
                store.restore_nodes,
                workspace=body.workspace,
                source_id=body.source_id,
                ids=body.ids,
                include_quarantined=body.include_quarantined,
            )
        except LookupError as exc:
            raise error(404, str(exc)) from exc
        except ValueError as exc:
            raise error(422, str(exc)) from exc

    @app.post("/api/nodes/purge")
    async def purge_nodes(request: Request):
        body = await get_model(request, PurgeBody)
        if not body.confirm:
            raise error(422, "彻底清除已移出节点需要显式确认（confirm=true）")
        try:
            return await db(
                store.purge_deleted_nodes,
                workspace=body.workspace,
                ids=body.ids,
                clear_eliminated=body.clear_eliminated,
            )
        except RuntimeError as exc:
            raise error(409, str(exc)) from exc
        except ValueError as exc:
            raise error(422, str(exc)) from exc

    def prepare_import(body: ImportBody, app_settings: Settings):
        cap = body.max_candidates if body.max_candidates is not None else app_settings.max_candidates
        if body.format == "cidr":
            from .sources import sample_cidrs
            addresses = sample_cidrs(body.content, cap)
            nodes = [parse_one(ip, "cdn", app_settings.cdn_port) for ip in addresses]
            rows = []
        else:
            nodes, rows = parse_payload(body.content, body.format, body.kind, app_settings.cdn_port)
        tags = {tag.strip()[:60] for tag in body.tags if tag.strip()}
        if tags:
            for item in nodes:
                item.tags = sorted(set(item.tags) | tags)[:30]
        # A pasted list is never a subscription, even when it contains a single HTTPS proxy URI.
        clean_name = (body.name or "").strip()
        content = json.dumps([node.original for node in nodes], ensure_ascii=False) if clean_name and nodes else None
        if content is not None and len(content.encode("utf-8")) > MAX_NAMED_SOURCE_BYTES:
            raise NodeInputError("保存为命名来源的内容上限为 1 MiB，请取消来源名称或拆分导入")
        return nodes, rows[:30], content, clean_name, cap

    @app.post("/api/nodes/resolve-endpoints")
    async def resolve_endpoints(request: Request):
        body = await get_model(request, ResolveEndpointsBody)
        app_settings = await async_settings()

        def _parse_batch():
            return [parse_one(item.content, item.kind, app_settings.cdn_port) for item in body.items]

        try:
            parsed = await asyncio.to_thread(_parse_batch) if len(body.items) >= 64 else _parse_batch()
        except NodeInputError as exc:
            raise error(422, str(exc)) from exc
        ids = await db(store.resolve_endpoints, parsed, restore_deleted=body.restore_deleted)
        return {"ids": ids}

    @app.post("/api/import")
    async def import_nodes(request: Request):
        body = await get_model(request, ImportBody)
        try:
            nodes, rows, content, clean_name, cap = await asyncio.to_thread(prepare_import, body, await async_settings())
            source_spec = (
                (clean_name, "cdn" if body.format == "cidr" else body.kind, "json", content, cap)
                if content is not None
                else None
            )
            result = await db(store.import_nodes, nodes, None, restore_deleted=body.restore_deleted, source_spec=source_spec)
            return {**result, "errors": rows, "truncated": 0}
        except NodeInputError as exc:
            raise error(422, str(exc)) from exc

    @app.post("/api/nodes")
    async def add_node(request: Request):
        body = await get_model(request, NodeBody)
        try:
            parsed = parse_one(body.model_dump())
        except NodeInputError as exc:
            raise error(422, str(exc)) from exc
        report = await db(store.import_nodes, [parsed], restore_deleted=True)
        rows = await db(store.list_nodes, {"ids": report["ids"]}, 1)
        if not rows["items"]:
            raise error(404, "节点不存在")
        return {"node": rows["items"][0], **report}

    @app.get("/api/nodes/{ident}")
    async def node_detail(ident: PathId, start: str | None = None, end: str | None = None,
                          history_limit: int = Query(default=100, ge=1, le=500)):
        item = await db(store.node_detail, ident, start, end, history_limit)
        if item is None:
            raise error(404, "节点不存在")
        return item

    @app.patch("/api/nodes/{ident}")
    async def update_node(ident: PathId, request: Request):
        body = await get_model(request, NodeUpdateBody)
        fields = body.model_dump(exclude_unset=True)
        if not fields:
            raise error(422, "请至少提供一项需要修改的节点字段")
        try:
            updated = await db(store.update_node, ident, fields)
        except NodeInputError as exc:
            raise error(422, str(exc)) from exc
        except LookupError as exc:
            raise error(409, str(exc)) from exc
        except ValueError as exc:
            raise error(422, str(exc)) from exc
        if not updated:
            raise error(404, "节点不存在")
        rows = (await db(store.list_nodes, {"ids": [ident]}, 1))["items"]
        if not rows:
            raise error(404, "节点不存在")
        return rows[0]

    @app.post("/api/nodes/{ident}/configuration")
    async def node_configuration(ident: PathId):
        node = await db(store.get_node, ident)
        if not node:
            raise error(404, "节点不存在")
        return {"config": node.config, "original": node.original}

    @app.post("/api/nodes/actions")
    async def node_actions(request: Request):
        body = await get_model(request, NodeActions)
        if len(set(body.ids)) != len(body.ids):
            raise error(422, "所选节点中存在重复项")
        if body.action == "delete" and not body.confirm:
            raise error(400, "删除节点需要明确确认")
        return {"changed": await db(
            store.node_action, body.ids, body.action, body.tags, body.notes,
            tag_mode=body.tag_mode, clear_notes=body.clear_notes,
        )}

    @app.get("/api/schedules")
    async def list_schedules():
        rows = await db(store.schedules)
        for row in rows:
            job = scheduler.get_job(f"schedule-{row['id']}")
            nrt = getattr(job, "next_run_time", None) if job is not None else None
            row["next_run_at"] = nrt.astimezone(UTC).isoformat(timespec="seconds") if nrt is not None else None
        return rows

    @app.post("/api/schedules")
    async def create_schedule(request: Request):
        return {"id": await make_schedule(await get_model(request, ScheduleBody), None)}

    @app.put("/api/schedules/{ident}")
    async def update_schedule(ident: PathId, request: Request):
        body = await get_model(request, ScheduleBody)
        return {"id": await make_schedule(body, ident), "enabled": body.enabled}

    @app.delete("/api/schedules/{ident}")
    async def delete_schedule(ident: PathId):
        async with schedule_lock:
            if not await db(store.delete_schedule, ident):
                raise error(404, "计划不存在")
            job = f"schedule-{ident}"
            if scheduler.get_job(job):
                scheduler.remove_job(job)
            return {"deleted": True}

    @app.post("/api/schedules/{ident}/run")
    async def run_schedule(ident: PathId):
        async with schedule_lock:
            row = next((item for item in await db(store.schedules) if item["id"] == ident), None)
            if not row:
                raise error(404, "计划不存在")
            task_id = await app.state.manager.enqueue(row["kind"], row["options"])
            run_iso = datetime.now(UTC).isoformat(timespec="milliseconds")
            await db(store.record_schedule_run, ident, task_id, run_iso)
            if row["enabled"] and not row.get("cron"):
                attach_schedule({**row, "last_run_at": run_iso, "last_task_id": task_id}, allow_overdue_catchup=False)
            return {"task_id": task_id}

    async def lookup_quality(address: str, *, force: bool, turn_type: bool = False, manual: bool = False):
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError as exc:
            raise error(422, "IP 地址无效") from exc
        if not public_address(address):
            return {"status": "non_public_ip", "calls": 0, "history": []}
        result = await quality(parsed.compressed, force=force, turn_type=turn_type, manual=manual)
        return {**result, "history": await db(store.quality, parsed.compressed)}

    @app.post("/api/nodes/{ident}/ip-quality")
    async def check_node_quality(ident: PathId, force: bool = False):
        node = await db(store.get_node, ident)
        if not node:
            raise error(404, "节点不存在")
        address = await db(store.node_address, ident, node.host)
        if not address or (address != node.host and not public_address(address)):
            try:
                address = await resolve_quality(node.host)
                if not await db(store.save_resolved_addresses, {ident: (node.host, address)}):
                    raise error(409, "节点地址已更改或节点已被移出，请刷新后重试")
            except (OSError, TimeoutError, NodeInputError) as exc:
                raise error(422, "节点域名未解析到可查询的公网 IP") from exc
        result = await lookup_quality(address, force=force, turn_type=node.protocol in TURN_TYPES, manual=True)
        rows = (await db(store.list_nodes, {"ids": [ident]}, 1))["items"]
        if not rows or rows[0]["host"] != node.host or (address != node.host and rows[0]["quality_ip"] != address):
            raise error(409, "节点地址已更改或节点已被移出，请刷新后重试")
        return {"address": address, **result, "ip_type": rows[0]["ip_type"]}

    @app.get("/api/ip-quality/usage")
    async def ip_quality_usage():
        month = datetime.now(UTC).strftime("%Y-%m-01T00:00:00")
        def query_usage():
            with store.connect() as connection:
                return [dict(row) for row in connection.execute(
                    "SELECT provider,status,count(*) AS count FROM quality_checks WHERE checked>=? GROUP BY provider,status",
                    (month,)).fetchall()]
        rows = await asyncio.to_thread(query_usage)
        return {"records": [dict(row) for row in rows],
                "configured": {key: bool(token) for key, token in zip(
                    KEY_PROVIDERS,
                    await asyncio.gather(*(db(store.get_setting, key + "_key", "", secret=True)
                                           for key in KEY_PROVIDERS)),
                    strict=True,
                )}}

    def offline_geo_info() -> dict[str, Any]:
        status = database_status(directory / "geo")
        paths = [Path(value) for value in (status.get("country_path"), status.get("asn_path")) if value]
        updated = max((path.stat().st_mtime for path in paths if path.is_file()), default=None)
        return {**status, "source_label": "DB-IP Lite MMDB", "country_count": None,
                "asn_available": status["asn"], "path": status.get("country_path"),
                "updated": datetime.fromtimestamp(updated, UTC).isoformat() if updated else None,
                "message": None if status["available"] else "未安装离线库，地区查询将按现有服务降级"}

    @app.get("/api/quality/offline-geo")
    async def offline_geo_status():
        return await asyncio.to_thread(offline_geo_info)

    @app.post("/api/quality/offline-geo/update")
    async def offline_geo_update():
        geo_dir = directory / "geo"
        service = getattr(app.state, "quality_service", None)
        cfg = await async_settings()
        await db(store.close_offline_geo)
        try:
            kwargs = {"proxy_url": cfg.quality_proxy_url} if cfg.quality_proxy_url else {}
            result = await asyncio.to_thread(update_databases, geo_dir,
                database=service.offline_geo if service is not None else None, **kwargs)
        except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
            raise error(502, "离线库下载失败，请检查网络或代理设置") from exc
        if not result.get("updated"):
            raise error(502, "离线库更新失败，现有有效库已保留")
        await db(store.close_offline_geo)
        info = await asyncio.to_thread(offline_geo_info)
        info["update"] = {"updated": result.get("updated", {}),
                              "errors": result.get("errors", {})}
        return info

    @app.get("/api/region-latency-presets")
    async def read_region_latency_presets():
        presets = (await asyncio.to_thread(filter_presets)).get("region-latency-presets", [])
        return {"presets": presets if isinstance(presets, list) else []}

    @app.put("/api/region-latency-presets")
    async def save_region_latency_presets(request: Request):
        body = await read_json_body(request, invalid_message="地区延迟预设需要使用 JSON 对象")
        presets = body.get("presets") if isinstance(body, dict) else None
        if not isinstance(presets, list) or len(presets) > 12:
            raise error(422, "常用预设最多保存 12 条")
        cleaned = []
        seen = set()
        for item in presets:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("value"), str):
                raise error(422, "地区延迟预设格式无效")
            name, value = item["name"].strip(), item["value"].strip()
            if not 1 <= len(name) <= 40 or len(value) > 2048 or not value:
                raise error(422, "地区延迟预设长度无效")
            try:
                parse_region_latency_limits(value)
            except ValueError as exc:
                raise error(422, "地区延迟预设规则无效") from exc
            if name in seen:
                continue
            seen.add(name)
            cleaned.append({"name": name, "value": value})
        await asyncio.to_thread(write_filter_preset, "region-latency-presets", cleaned)
        return {"presets": cleaned}

    @app.get("/api/suggestions/filter-preset")
    async def read_suggestion_preset(group: SuggestionPresetGroup = "cdn"):
        presets = await asyncio.to_thread(filter_presets)
        return presets.get(f"recommendation:{group}", {"mode": "combined", "filters": {}})

    @app.put("/api/suggestions/filter-preset")
    async def save_suggestion_preset(request: Request, group: SuggestionPresetGroup = "cdn"):
        body = await get_model(request, SuggestionPreset)
        allowed = SUGGESTION_FILTERS if group == "cdn" else SUGGESTION_FILTERS - {"min_speed"}
        if body.filters.keys() - allowed:
            raise error(422, "包含不支持的推荐筛选参数")
        preset = {"mode": body.mode, "filters": check_suggestion_filters(body.filters)}
        await asyncio.to_thread(write_filter_preset, f"recommendation:{group}", preset)
        return preset

    @app.get("/api/suggestions")
    def suggestions(group: SuggestionGroup = "cdn", mode: SuggestionMode = "overall",
                    country: list[str] | None = Query(default=None), ip_type: list[str] | None = Query(default=None),
                    min_success: float | None = Query(default=None, ge=0, le=100),
                    min_quality_score: float | None = Query(default=None, ge=0, le=100),
                    max_latency: float | None = Query(default=None, ge=0),
                    min_speed: float | None = Query(default=None, ge=0),
                    per_region_limit: str | None = Query(default=None, max_length=32),
                    region_latency_limits: str | None = Query(default=None, max_length=2048),
                    relay_mode: Literal["udp", "echo", "stun", "tcp"] | None = None,
                    limit: int | None = Query(default=None, ge=1, le=500),
                    offset: int = Query(default=0, ge=0, le=1_000_000)):
        filters = {"country": country, "ip_type": ip_type, "min_success": min_success,
                   "min_quality_score": min_quality_score, "max_latency": max_latency, "min_speed": min_speed,
                   "per_region_limit": per_region_limit, "region_latency_limits": region_latency_limits,
                   "relay_mode": relay_mode}
        return ranked_nodes(group, mode, filters, limit, offset)

    def ranked_nodes(group: SuggestionGroup, mode: SuggestionMode, filters: dict[str, Any], limit: int | None,
                     offset: int = 0, *, connection: sqlite3.Connection | None = None):
        protocols, levels = {
            "cdn": (["cdn"], ("http",)), "turn": (["turn", "turns"], ("full",)),
            "turn_server": (sorted(TURN_TYPES), ("standard", "quick")),
            "all": (["cdn", "turn", "turns"], ("http", "full")),
        }[group]
        if mode == "combined" and group == "all":
            raise error(422, "综合推荐请分别选择 CDN、TURN 中继或 TURN 服务")
        filters = check_suggestion_filters(filters)
        per_region = filters.pop("per_region_limit", 0)
        filters.update(protocols=protocols, enabled=True, status="passed")
        if mode == "quality" and filters.get("min_quality_score") is None:
            filters["min_quality_score"] = 0
        scored = mode in {"combined", "stability"}
        if not scored:
            filters.update(sort={"overall": "score", "latency": "latency", "quality": "quality"}[mode], ascending=mode == "latency")
        ver = store.write_version
        key = (ver, group, mode, canonical_json(filters), per_region)

        def assemble(conn: sqlite3.Connection) -> dict[str, Any]:
            config = store.get_settings_model(conn)  # Pin one snapshot for ordering and visible details.
            page_size = limit or config.top_n
            if not scored and not per_region:
                return store.list_nodes(filters, page_size, offset, result_levels=levels, connection=conn) | {
                    "page_size": page_size}
            weights = config.recommendation_weights.model_dump()
            selected = {"stability": 100} if mode == "stability" else weights

            def build_order() -> RankingEntry:
                listing = store.list_nodes(filters, -1, result_levels=levels, connection=conn,
                                           ranking_only="region" if per_region else "score")
                rows = listing["items"]
                if scored:
                    ranked = []
                    for row in rows:
                        score, weight, _ = score_node(row, config, selected)
                        if weight:
                            ranked.append((-score, -weight, row["id"], row))
                    ranked.sort()
                    rows = [item[3] for item in ranked]
                ids = array("q", (row["id"] for row in limit_ranked_regions(rows, per_region)))
                diagnostics = listing.get("filter_diagnostics")
                return RankingEntry(len(ids), ids.tobytes(), canonical_json(diagnostics).encode() if diagnostics else b"")

            entry = (ranked_cache.get_or_build(key, build_order, lambda: store.write_version)
                     if connection is None and ver == store.write_version else build_order())
            page_ids = memoryview(entry.data).cast("q")[offset:offset + page_size].tolist()
            items = store.ranked_page(conn, page_ids, levels)
            response = {"total": entry.count, "items": items, "page_size": page_size}
            if scored:
                response["weights"] = weights
                for item in items:
                    score, _, parts = score_node(item, config, selected)
                    item["combined_score"] = round(score, 2)
                    item["recommendation_parts"] = {name: round(value, 2) for name, value in parts.items()}
            if entry.diagnostics:
                response["filter_diagnostics"] = json.loads(entry.diagnostics)
            return response

        # Exports containing private fields use the caller's snapshot, never a cached page.
        if connection is not None:
            return assemble(connection)

        def read_page() -> dict[str, Any]:
            with store.connect() as conn:
                conn.execute("BEGIN")
                return assemble(conn)

        if limit and limit > 500:
            return read_page()

        def build_page() -> RankingEntry:
            page = read_page()
            return RankingEntry(len(page["items"]), json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode())

        entry = page_cache.get_or_build((*key, limit, offset), build_page, lambda: store.write_version)
        return json.loads(entry.data)

    @app.post("/api/turn/echo-check")
    async def turn_echo_check(request: Request):
        config = await async_settings()
        raw = await read_limited_body(request, 8192, message="请求过大")
        if raw.strip():
            try:
                payload = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise error(422, "请求体格式无效") from exc
            if not isinstance(payload, dict):
                raise error(422, "验证目标参数需要使用对象")
            try:
                draft = TurnEchoCheckBody.model_validate(payload)
                overrides = draft.model_dump(exclude_unset=True)
                if overrides:
                    config = Settings.model_validate({**config.model_dump(), **overrides})
            except ValidationError as exc:
                raise error(422, "TURN 验证目标参数无效") from exc
        if config.relay_mode == "tcp" and not config.relay_tcp_host:
            return {"status": "tcp_unconfigured"}
        if config.relay_mode != "tcp" and not config.relay_host:
            return {"status": "echo_unconfigured"}
        return await check_relay_target(config)

    @app.post("/api/exit-ip")
    async def exit_ip(request: Request):
        raw = await read_limited_body(request, 3072, message="请求过大")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise error(422, "请求体格式无效") from exc
        if not isinstance(payload, dict) or payload.keys() - {"kind", "proxy_url", "test_url"}:
            raise error(422, "出口查询参数无效")
        kind, proxy = payload.get("kind", "direct"), payload.get("proxy_url", "")
        if kind not in {"direct", "proxy"} or kind == "proxy" and not isinstance(proxy, str):
            raise error(422, "出口查询模式无效")
        if kind == "proxy":
            if not 1 <= len(proxy) <= 1024:
                raise error(422, "代理地址长度无效")
            try:
                part = urlsplit(proxy)
                if part.scheme not in {"http", "https", "socks5", "socks5h"} or not part.hostname or part.port not in range(1, 65536):
                    raise ValueError
            except ValueError as exc:
                raise error(422, "代理格式需为 HTTP、HTTPS 或 SOCKS5") from exc
        config = await async_settings()
        target = payload.get("test_url", config.exit_url)
        if not isinstance(target, str) or len(target) > 1500:
            raise error(422, "IP 查询地址长度无效")
        validate_https_target(target, proxy if kind == "proxy" else "")
        start = monotonic()
        try:
            async with httpx.AsyncClient(timeout=config.request_timeout, follow_redirects=False,
                 trust_env=False, proxy=proxy if kind == "proxy" else None) as session:
                timeout = config.request_timeout
                if kind == "proxy":
                    text = await limited_get(session, target, timeout, 65536)
                else:
                    text = await public_get(session, target, timeout, 65536, follow_redirects=False)
            try:
                content = json.loads(text)
                value = content.get("ip") if isinstance(content, dict) else text.strip()
            except json.JSONDecodeError:
                value = text.strip()
            ip = ipaddress.ip_address(value)
            return {"kind": kind, "ip": ip.compressed, "family": ip.version, "latency_ms": round((monotonic() - start) * 1000, 2)}
        except (ValueError, NodeInputError, httpx.HTTPError, TimeoutError, OSError) as exc:
            raise error(502, "出口查询失败，请检查网络或代理设置") from exc

    def select_export(body: ExportBody, preferred: str, limit: int):
        # Keep both reads on the same worker and WAL snapshot. A concurrent edit must
        # never combine the old endpoint with authentication fields from a new one.
        with (store.connect() if body.sensitive else nullcontext()) as conn:
            if conn is not None:
                conn.execute("BEGIN")
            if body.task_id:
                exists = (conn.execute("SELECT 1 FROM tasks WHERE id=?", (body.task_id,)).fetchone()
                          if conn is not None else store.task_progress(body.task_id))
                if exists is None:
                    raise error(404, "检测任务不存在")
                selection = store.list_nodes({"protocols": ["turn", "turns"], "status": "passed", "sort": "score"},
                                             limit, result_levels=("full",), result_task=body.task_id, connection=conn)
            elif query := body.recommendation:
                selection = ranked_nodes(query.group, query.mode, query.filters, limit if query.all_matches else query.limit,
                                         0 if query.all_matches else query.offset, connection=conn)
            else:
                selection = store.list_nodes(check_filters(body.filters), limit, connection=conn)
            rows = selection["items"]
            page_only = body.recommendation and not body.recommendation.all_matches
            count = len(rows) if page_only else selection["total"]
            if count > limit:
                qualifier = "含认证信息的" if body.sensitive else ""
                raise error(413, f"{qualifier}导出每次最多 {limit} 个节点，请缩小范围")
            if preferred:
                rows = [row for row in rows if row["level"] == "full" and row["status"] == "passed"
                        and row["protocol"] in {"turn", "turns"}]
            if not rows:
                raise error(422, "没有通过完整中继验证的节点" if preferred or body.task_id else "没有可导出的节点")
            return rows, store.export_nodes(rows, body.sensitive, connection=conn)

    @app.post("/api/export")
    async def export_nodes(request: Request):
        body = await get_model(request, ExportBody)
        if body.sensitive and not body.confirm:
            raise error(400, "导出认证信息需要明确确认")
        if body.task_id and body.recommendation:
            raise error(422, "请选择一个导出来源")
        preferred = body.preferred_endpoint.strip()
        if preferred and (body.format != "txt" or not TEXT_ENDPOINT.fullmatch(preferred)):
            raise error(422, "配对导出需要填写优选地址和端口，并选择 TXT 格式")
        limit = 200 if body.sensitive else 5000
        try:
            if preferred:
                candidate = parse_one(preferred, "cdn")
                preferred = endpoint(candidate.host, candidate.port)
            rows, complete = await db(select_export, body, preferred, limit)
            metadata_keys = ["status", "location", "ip_type"]
            if body.format in {"txt", "csv", "template"} or body.recommendation or body.task_id:
                metadata_keys += ["score", "quality_score", "combined_score", "latency", "speed", "success_rate", "level"]
            metadata = {row["id"]: {key: row[key] for key in metadata_keys if key in row} for row in rows}
            text = await asyncio.to_thread(render_export, complete, body.format, body.sensitive, body.template, metadata,
                                           suffix=body.suffix, preferred_endpoint=preferred, addresses_only=body.addresses_only)
        except NodeInputError as exc:
            raise error(422, str(exc)) from exc
        media = {"json": "application/json", "yaml": "application/yaml", "csv": "text/csv", "txt": "text/plain", "template": "text/plain"}[body.format]
        suffix = {"template": "txt"}.get(body.format, body.format)
        name = f'nodemaster-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{suffix}'
        return Response(text, media_type=f"{media}; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/sources")
    async def list_sources():
        return await db(store.list_sources)

    @app.get("/api/sources/{ident}")
    async def get_source(ident: PathId):
        item = await db(store.get_source_masked, ident)
        if item is None:
            raise error(404, "来源不存在")
        return item

    @app.post("/api/sources")
    async def create_source(request: Request):
        body = await get_model(request, SourceBody)
        if body.kind == "official":
            if body.format != "cidr" or body.content not in {"both", "ipv4", "ipv6"}:
                raise error(422, "官方来源格式设为 CIDR，内容选择 both、ipv4 或 ipv6")
        else:
            stripped = body.content.strip()
            if stripped.startswith(("https://", "http://")) and "\n" not in stripped:
                try:
                    body.content = normalize_url(stripped)
                    safe_host(body.content)
                except NodeInputError as exc:
                    raise error(422, str(exc)) from exc
                if body.format == "cidr" and body.kind != "cdn":
                    raise error(422, "远程 CIDR 请配置为优选 IP 来源")
        max_candidates = body.max_candidates if body.max_candidates is not None else (await async_settings()).max_candidates
        ident = await db(store.add_source, body.name, body.kind, body.format, body.content, max_candidates, enabled=body.enabled)
        return {"id": ident, "name": body.name, "kind": body.kind, "format": body.format,
                "enabled": body.enabled, "max_candidates": max_candidates}

    @app.post("/api/sources/batch")
    async def create_sources(request: Request):
        body = await get_model(request, SourceBatch)
        if body.format == "cidr" and body.kind != "cdn":
            raise error(422, "远程 CIDR 请配置为优选 IP 来源")
        source_rows = await db(store.list_sources)
        source_details = await asyncio.gather(*(db(store.get_source, source["id"])
                                                for source in source_rows if source["remote"]))
        existing = {item["input"]: item for item in source_details if item and
                    item["kind"] == body.kind and item["format"] == body.format}
        app_settings = await async_settings()
        entries, errors = [], []
        seen, retry = set(), []
        duplicates = 0
        for row, line in enumerate(body.urls.splitlines(), 1):
            if not (line := pasted_source_url(line)) or line.startswith("#"):
                continue
            try:
                if len(line) > 2048:
                    raise NodeInputError("链接长度超过 2048 字符")
                url = normalize_url(line, https_only=True)
                host = public_host(url)
            except NodeInputError as exc:
                errors.append({"row": row, "message": str(exc)})
                continue
            if url in seen:
                duplicates += 1
                continue
            seen.add(url)
            if url in existing:
                duplicates += 1
                if existing[url]["enabled"]:
                    retry.append(existing[url]["id"])
                continue
            stem = body.name.strip()
            name = f"{stem} {row}" if stem else f"{host}{urlsplit(url).path}"
            entries.append((name[:100], body.kind, body.format, url, app_settings.max_candidates, True))
        ids = await db(store.add_sources, entries)
        task = await app.state.manager.enqueue("refresh", {"source_ids": ids + retry}) if ids or retry else None
        return {"added": len(ids), "duplicates": duplicates, "errors": errors, "task_id": task}

    @app.patch("/api/sources/{ident}")
    async def update_source(ident: PathId, request: Request):
        body = await get_model(request, SourceUpdate)
        try:
            updated = await db(store.source_update, ident, body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise error(422, str(exc)) from exc
        if not updated:
            raise error(404, "来源不存在")
        row = next((row for row in await db(store.list_sources) if row["id"] == ident), None)
        if row is None:
            raise error(404, "来源不存在")
        return row

    @app.delete("/api/sources/{ident}")
    async def delete_source(ident: PathId):
        if not await db(store.source_action, ident):
            raise error(404, "来源不存在")
        return {"deleted": True}

    @app.post("/api/sources/{ident}/refresh")
    async def source_refresh(ident: PathId, restore_deleted: bool = False):
        item = await db(store.get_source, ident)
        if not item:
            raise error(404, "来源不存在")
        if not item["enabled"]:
            raise error(409, "请先启用此来源")
        opts: dict[str, Any] = {"source_ids": [ident]}
        if restore_deleted:
            opts["restore_deleted"] = True
        return {"task_id": await app.state.manager.enqueue("refresh", opts)}

    @app.post("/api/sources/{ident}/reset-eliminated")
    async def source_reset_eliminated(ident: PathId):
        try:
            return await db(store.reset_source_eliminated, ident)
        except LookupError as exc:
            raise error(404, str(exc)) from exc

    @app.get("/api/tasks")
    async def list_tasks(summary: bool = False, progress_only: bool = False):
        return await db(store.tasks, summary=summary, progress_only=progress_only)

    @app.get("/api/tasks/{ident}")
    async def get_task(ident: PathId, include_results: bool = True, progress_only: bool = False,
                       current_results_only: bool = False):
        item = (await db(store.task_progress, ident) if progress_only else
                await db(store.task, ident, include_results=include_results, current_results_only=current_results_only))
        if not item:
            raise error(404, "任务不存在")
        return item

    async def task_options(body: TaskBody) -> dict[str, Any]:
        if len(set(body.ids)) != len(body.ids) or len(set(body.source_ids)) != len(body.source_ids):
            raise error(422, "节点或来源列表中存在重复 ID")
        allowed = PRESET_FILTERS | {"transport", "group", "workspace"}
        if body.filters.keys() - allowed:
            raise error(422, "不支持的任务筛选条件")
        source_rows = await db(store.list_sources) if body.source_ids or body.kind == "watch" else []
        sources = {source["id"]: source for source in source_rows}
        if any(value not in sources or (body.kind != "watch" and not sources[value]["enabled"]) for value in body.source_ids):
            raise error(422, "任务引用了不存在或已暂停的来源")
        if body.kind == "watch" and body.source_ids and any(not sources[value]["remote"] for value in body.source_ids):
            raise error(422, "直链更新计划只能选择 HTTPS 文件来源")
        if body.kind == "workflow" and not body.subtasks:
            body.subtasks = ["refresh", "detect", "quality"]
        return body.model_dump(exclude={"kind"}) | {"filters": check_filters(body.filters)}

    @app.post("/api/tasks")
    async def start_task(request: Request):
        body = await get_model(request, TaskBody)
        return {"task_id": await app.state.manager.enqueue(body.kind, await task_options(body))}

    @app.post("/api/tasks/{ident}/cancel")
    async def cancel_task(ident: PathId):
        if not await app.state.manager.cancel(ident):
            raise error(409, "任务不存在或已结束")
        return {"cancelled": True}

    @app.get("/api/maintenance/status")
    async def maintenance_status():
        return await db(store.maintenance_status)

    @app.post("/api/maintenance/cleanup")
    async def maintenance_cleanup():
        cfg = await async_settings()
        return await db(store.clean_history, cfg.quality_retention_days, cfg.history_retention_days, cfg.backup_keep_count)

    @app.get("/api/maintenance/logs")
    async def maintenance_logs(
        lines: int = Query(default=500, ge=1, le=5000),
        download: bool = Query(default=False),
    ):
        log_path = (directory / "logs" / "app.log").resolve()
        max_bytes = 512 * 1024

        def _read_tail() -> str:
            if not log_path.is_file():
                return ""
            try:
                with open(log_path, "rb") as stream:
                    stream.seek(0, os.SEEK_END)
                    size = stream.tell()
                    stream.seek(max(0, size - max_bytes), os.SEEK_SET)
                    raw = stream.read()
            except OSError:
                return ""
            text = raw.decode("utf-8", errors="replace")
            if auth_token:
                text = text.replace(auth_token, "[REDACTED]")
            tail = text.splitlines()[-lines:]
            return ("\n".join(tail) + "\n") if tail else ""

        content = await asyncio.to_thread(_read_tail)
        headers: dict[str, str] = {}
        if download:
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            headers["Content-Disposition"] = f'attachment; filename="nodemaster-logs-{stamp}.log"'
        return Response(content=content, media_type="text/plain; charset=utf-8", headers=headers)

    @app.get("/api/settings")
    async def read_settings():
        values = (await async_settings()).model_dump()
        keys = await db(store.get_provider_keys, KEY_PROVIDERS)
        values["provider_keys"] = {key: bool(keys.get(key)) for key in KEY_PROVIDERS}
        values["offline_geo"] = await asyncio.to_thread(offline_geo_info)
        return values

    async def _save_settings(request: Request, *, partial: bool) -> dict[str, Any]:
        values = await read_json_body(request, invalid_message="检测设置需要使用 JSON 对象")
        if not isinstance(values, dict):
            raise error(422, "检测设置需要使用对象")
        values = dict(values)
        values.pop("provider_keys", None)
        values.pop("offline_geo", None)
        secrets = {}
        for key in KEY_PROVIDERS:
            if key + "_key" in values:
                token = values.pop(key + "_key")
                if not isinstance(token, str) or len(token) > 512:
                    raise error(422, "服务密钥长度无效")
                secrets[key + "_key"] = token
        async with get_settings_lock():
            payload = {**(await async_settings()).model_dump(), **values} if partial else values
            try:
                value = Settings.model_validate(payload)
            except ValidationError as exc:
                raise error(422, "检测设置超出有效范围") from exc
            await db(store.set_settings, {"app": value.model_dump()}, secrets)
            await sync_http_clients(value.quality_proxy_url)
            return await read_settings()

    @app.put("/api/settings")
    async def update_settings(request: Request):
        return await _save_settings(request, partial=False)

    @app.patch("/api/settings")
    async def patch_settings(request: Request):
        return await _save_settings(request, partial=True)



    @app.get("/", include_in_schema=False)
    async def index():
        path = WEB_ROOT / "index.html"
        if not path.is_file():
            return Response("正在准备界面文件。请先运行 npm install 和 npm run build。", media_type="text/plain", status_code=503)
        return FileResponse(path)

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend_file(path: str):
        if path.startswith("api/") or path in {"", "index.html"} or "/" in path and not path.startswith("assets/"):
            raise error(404, "页面不存在")
        target = (WEB_ROOT / path).resolve()
        allowed = (WEB_ROOT / "assets").resolve() if path.startswith("assets/") else WEB_ROOT.resolve()
        if not target.is_relative_to(allowed) or not target.is_file():
            raise error(404, "资源不存在")
        return FileResponse(target)

    return app
