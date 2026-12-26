import asyncio
import base64
import hashlib
import heapq
import hmac
import ipaddress
import json
import math
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet

from .config import Settings
from .db import SCHEMA
from .network_info import EDGE_CITIES, classify_ip
from .nodes import Node, canonical_json, parse_one
from .offline_geo import OfflineGeoDatabase

QUALITY_IP = "COALESCE(n.quality_address,r.endpoint_ip,n.host)"
LIFECYCLE_STATES = ("active", "cooldown", "quarantined")
ENV_FAILURE_ERRORS = frozenset({
    "udp_proxy_required", "proxy_connect_failed", "proxy_connect_rejected", "proxy_config_invalid",
    "relay_peer_dns_failed", "echo_unconfigured", "echo_family_mismatch",
    "relay_peer_unresolved", "relay_peer_non_public", "invalid_config",
    "tcp_port_closed", "local_network_unavailable", "local_resource_exhausted",
})
HARD_FAILURE_ERRORS = frozenset({
    "authentication", "tls_certificate", "tcp_relay_unsupported",
    "tcp_allocate_rejected", "tcp_permission_rejected", "tcp_connect_rejected",
    "tcp_bind_rejected", "channel_rejected",
})


def classify_failure_tier(status: str, data: dict[str, Any] | None) -> tuple[str, int]:
    """Classify a probe result into (tier, fail_streak_weight)."""
    if status == "passed":
        return "passed", 0
    if status not in {"failed", "partial"}:
        return "other", 0
    payload = data if isinstance(data, dict) else {}
    entries = payload.get("samples") or payload.get("trials") or []
    errors = [
        str(item.get("error") or item.get("peer_dns_error") or item.get("binding_error") or "").strip()
        for item in entries if isinstance(item, dict)
    ]
    errors = [code for code in errors if code]
    if errors and all(code in ENV_FAILURE_ERRORS for code in errors):
        return "env", 0
    if any(code in HARD_FAILURE_ERRORS for code in errors):
        return "hard", 2
    return "transient", 1


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def result_has_suspected_tun(data: dict[str, Any] | None) -> bool:
    if not isinstance(data, dict):
        return False
    samples = data.get("samples")
    if not isinstance(samples, list):
        return False
    for sample in samples:
        if not isinstance(sample, dict) or not sample.get("success"):
            continue
        if sample.get("proxy_suspected"):
            return True
        tcp_ms = sample.get("tcp_ms")
        tls_ms = sample.get("tls_ms")
        if _is_real_number(tcp_ms) and _is_real_number(tls_ms) and float(tcp_ms) < 3.0 and float(tls_ms) > 50.0:
            return True
    return False


def _workspace_clause(workspace: str, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    if workspace == "all":
        return "1=1"
    if workspace == "cdn":
        return f"{prefix}protocol='cdn'"
    if workspace == "turn":
        return f"{prefix}protocol IN ('turn','turns','stun')"
    raise ValueError("节点分类无效")


NODE_JOINS = ("FROM nodes n LEFT JOIN results r ON r.id=n.latest_id "
              f"LEFT JOIN ip_quality_scores q ON q.ip={QUALITY_IP} "
              f"LEFT JOIN ip_network_types nt ON nt.ip={QUALITY_IP} "
              f"LEFT JOIN ip_locations loc ON loc.ip={QUALITY_IP}")
VALID_COUNTRY = "json_type(data,'$.country')='text' AND upper(trim(json_extract(data,'$.country'))) GLOB '[A-Z][A-Z]'"
DATABASE_LOCATION = "loc.location_json"
EDGE_LOCATION = "CASE WHEN r.edge_location IS NOT NULL AND json_type(r.edge_location,'$.country')='text' AND upper(trim(json_extract(r.edge_location,'$.country'))) NOT IN ('','UNKNOWN','未知','地区未知') THEN r.edge_location END"
EDGE_COUNTRY = "CASE WHEN r.edge_location IS NOT NULL AND json_type(r.edge_location,'$.country')='text' AND upper(trim(json_extract(r.edge_location,'$.country'))) NOT IN ('','UNKNOWN','未知','地区未知') THEN upper(trim(json_extract(r.edge_location,'$.country'))) END"
NODE_LOCATION = f"COALESCE({EDGE_LOCATION},{DATABASE_LOCATION},r.edge_location)"
LOCATION_COUNTRY = f"upper(trim(json_extract({NODE_LOCATION},'$.country')))"
NODE_COUNTRY = f"COALESCE({EDGE_COUNTRY},loc.country_code)"
NODE_IP_TYPE = "COALESCE(nt.type, CASE WHEN r.edge_location IS NOT NULL THEN 'hosting' END, 'unknown')"
NODE_STATUS = "COALESCE(r.status,CASE WHEN n.protocol IN ('cdn','turn','turns','stun') THEN 'untested' ELSE 'unsupported' END)"
REGION_LIMIT_RE = re.compile(r"^([A-Za-z]{2})\s*[:：]\s*(\d+(?:\.\d+)?)$")
REGION_ALIASES = {"UK": "GB"}
_EDGE_CITIES_VERSION = hashlib.sha256(canonical_json(sorted(EDGE_CITIES.items())).encode()).hexdigest()[:16]
_EDGE_BACKFILL_WHERE = """level='http' AND status='passed' AND (edge_location IS NULL
            OR json_type(edge_location,'$.country') IS NOT 'text'
            OR upper(trim(json_extract(edge_location,'$.country'))) IN ('','UNKNOWN','未知','地区未知'))"""


def location_expressions(priority: str) -> tuple[str, str, str]:
    """Return the main location, its country, and the other location source."""
    if priority == "database_first":
        location = f"COALESCE({DATABASE_LOCATION},{EDGE_LOCATION},r.edge_location)"
        alternate = f"CASE WHEN {DATABASE_LOCATION} IS NOT NULL THEN {EDGE_LOCATION} END"
        node_country = f"COALESCE(loc.country_code,{EDGE_COUNTRY})"
    else:
        location = f"COALESCE({EDGE_LOCATION},{DATABASE_LOCATION},r.edge_location)"
        alternate = f"CASE WHEN {EDGE_LOCATION} IS NOT NULL THEN {DATABASE_LOCATION} END"
        node_country = f"COALESCE({EDGE_COUNTRY},loc.country_code)"
    return location, node_country, alternate


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def unpack(row: sqlite3.Row | None, *fields: str) -> dict[str, Any] | None:
    if row is None:
        return None
    value = dict(row)
    for field in fields:
        if value.get(field) is not None:
            value[field] = json.loads(value[field])
    return value


def parse_region_latency_limits(value: Any) -> dict[str, float]:
    if value is None or value == "":
        return {}
    if not isinstance(value, str):
        raise ValueError("地区延迟规则格式无效")
    rules: dict[str, float] = {}
    for item in re.split(r"[,，;；\n\r]+", value):
        item = item.strip()
        if not item:
            continue
        match = REGION_LIMIT_RE.fullmatch(item)
        if not match:
            raise ValueError("地区延迟规则需使用 CC:毫秒，多个规则用逗号分隔")
        country, raw_limit = match.groups()
        country = REGION_ALIASES.get(country.upper(), country.upper())
        if country.upper() in rules:
            raise ValueError("地区延迟规则不能重复")
        limit = float(raw_limit)
        if not limit >= 0:
            raise ValueError("地区延迟上限须为非负数")
        rules[country] = limit
    return rules


def _region_key(row: dict[str, Any]) -> str:
    if "_country" in row:
        return row["_country"]
    location = row.get("location") or {}
    value = str(location.get("country") or "").strip().upper()
    return value if re.fullmatch(r"[A-Z]{2}", value) else "UNKNOWN"


def _region_rank_key(row: dict[str, Any], sort: str | None, ascending: bool) -> tuple[Any, ...]:
    default_tie = (
        -(row["score"] if row.get("score") is not None else -1.0),
        row["latency"] if row.get("latency") is not None else float("inf"),
        row["id"],
    )
    metric_fields = {
        "score": "score",
        "latency": "latency",
        "speed": "speed",
        "success": "success_rate",
        "jitter": "jitter",
        "quality": "quality_score",
    }
    field = metric_fields.get(sort or "")
    if field is None:
        return default_tie
    value = row.get(field)
    if value is None:
        return (1, 0.0, *default_tie)
    return (0, float(value) if ascending else -float(value), *default_tie)


def filter_region_rows(rows: list[dict[str, Any]], filters: dict[str, Any]) -> list[dict[str, Any]]:
    rules = parse_region_latency_limits(filters.get("region_latency_limits"))
    per_region = filters.get("per_region_limit")
    if isinstance(per_region, str):
        per_region = int(per_region.strip() or 0)
    if not rules and not per_region:
        return rows
    selected: list[dict[str, Any]] = []
    global_limit = filters.get("max_latency")
    for row in rows:
        if row.get("protocol") == "cdn" and rules:
            country = _region_key(row)
            if country in rules:
                latency = row.get("latency")
                if row.get("status") != "passed" or latency is None or latency > rules[country]:
                    continue
            elif global_limit is not None:
                latency = row.get("latency")
                if latency is None or latency > global_limit:
                    continue
        elif global_limit is not None:
            latency = row.get("latency")
            if latency is None or latency > global_limit:
                continue
        selected.append(row)
    if not per_region:
        return selected
    sort = filters.get("sort")
    ascending = bool(filters.get("ascending"))
    by_region: dict[str, list[dict[str, Any]]] = {}
    for row in selected:
        by_region.setdefault(_region_key(row), []).append(row)
    kept: set[int] = set()
    for rows_in_region in by_region.values():
        if sort in {"tested", "name", "recent"}:
            # SQL already ordered these candidates (including NULL placement and tie breaks).
            kept.update(map(id, rows_in_region[:per_region]))
        elif len(rows_in_region) <= per_region:
            kept.update(map(id, rows_in_region))
        else:
            best = heapq.nsmallest(per_region, rows_in_region, key=lambda row: _region_rank_key(row, sort, ascending))
            kept.update(map(id, best))
    return [row for row in selected if id(row) in kept]


def region_filter_diagnostics(rows: list[dict[str, Any]], filters: dict[str, Any], selected: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize why region latency rules removed rows from a result set."""
    rules = parse_region_latency_limits(filters.get("region_latency_limits"))
    if not rules:
        return {}
    selected_ids = {id(row) for row in selected}
    counts: dict[str, int] = {}
    regions: dict[str, dict[str, Any]] = {}
    for row in rows:
        if id(row) in selected_ids or row.get("protocol") != "cdn":
            continue
        country = _region_key(row)
        if country not in rules:
            continue
        detail = regions.setdefault(country, {"code": country, "limit": rules[country], "count": 0,
                                              "min_latency": None, "reasons": {}})
        latency = row.get("latency")
        if latency is not None and (detail["min_latency"] is None or latency < detail["min_latency"]):
            detail["min_latency"] = latency
        if row.get("status") != "passed":
            reason = "status"
        elif latency is None:
            reason = "missing_latency"
        elif latency > rules[country]:
            reason = "over_limit"
        else:
            reason = "other"
        detail["count"] += 1
        detail["reasons"][reason] = detail["reasons"].get(reason, 0) + 1
        counts[reason] = counts.get(reason, 0) + 1
    return {"total_before": len(rows), "filtered": sum(item["count"] for item in regions.values()),
            "counts": counts, "regions": list(regions.values())}


class Store:
    _write_locks: dict[str, Any] = {}
    _write_versions: dict[str, int] = {}
    _settings_versions: dict[str, int] = {}
    _write_locks_guard = threading.Lock()

    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "nodemaster.sqlite3"
        self._lock_key = os.path.normcase(str(self.path.resolve()))
        with self._write_locks_guard:
            self._write_lock = self._write_locks.setdefault(self._lock_key, threading.Lock())
            self._write_versions.setdefault(self._lock_key, 0)
            self._settings_versions.setdefault(self._lock_key, 0)
        self._offline_geo: OfflineGeoDatabase | None = None
        self._settings_cache: tuple[int, Settings] | None = None
        self._keys_cache: tuple[int, dict[str, str]] | None = None
        self._region_cache: dict[str, tuple[int, list[dict[str, Any]]]] = {}

    @property
    def write_version(self) -> int:
        return self._write_versions.get(self._lock_key, 0)

    @property
    def _settings_version(self) -> int:
        return self._settings_versions[self._lock_key]

    def close_offline_geo(self) -> None:
        """Close cached MMDB readers so Windows database replacement is not blocked by mmap locks."""
        geo = self._offline_geo
        self._offline_geo = None
        if geo is not None:
            geo.close()

    async def run_async(self, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a Store operation off-loop and let any in-flight thread call finish on cancellation."""
        worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # asyncio.to_thread cannot stop a running thread. Wait before the caller
            # records a terminal task state or closes its event loop around a DB write.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            raise

    @staticmethod
    def _normalize_app_settings(values: Any) -> Any:
        if isinstance(values, dict) and values.get("update_policy") == "mark":
            return {**values, "update_policy": "keep"}
        return values

    def get_settings_model(self, connection: sqlite3.Connection | None = None) -> Settings:
        if connection is None:
            ver = self._settings_version
            cached = self._settings_cache
            if cached is not None and cached[0] == ver:
                return cached[1]
            values = self.get_setting("app", {})
            cfg = Settings.model_validate(values)
            if self._settings_version == ver:
                self._settings_cache = (ver, cfg)
            return cfg
        row = connection.execute("SELECT value FROM settings WHERE key='app'").fetchone()
        values = self._normalize_app_settings(json.loads(row[0])) if row else {}
        return Settings.model_validate(values)

    def _settings(self, connection: sqlite3.Connection | None = None) -> Settings:
        return self.get_settings_model(connection)

    def get_provider_keys(self, providers: tuple[str, ...]) -> dict[str, str]:
        ver = self._settings_version
        cached = self._keys_cache
        if cached is not None and cached[0] == ver and set(cached[1].keys()) == set(providers):
            return dict(cached[1])
        db_keys = [f"{name}_key" for name in providers]
        result = {name: "" for name in providers}
        if db_keys:
            placeholders = ",".join("?" for _ in db_keys)
            with self.connect() as db:
                rows = db.execute(f"SELECT key, value FROM settings WHERE key IN ({placeholders})", db_keys).fetchall()
            for row in rows:
                provider = row["key"][:-4]
                if provider in result:
                    result[provider] = self.decrypt(row["value"])
        if self._settings_version == ver:
            self._keys_cache = (ver, dict(result))
        return result

    def _backfill_offline_locations(self, addresses) -> int:
        """Persist local MMDB results for IPs seen during import or probing in a single write transaction."""
        unique_ips = set()
        for address in addresses:
            try:
                ip = ipaddress.ip_address(address)
                if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                    ip = ip.ipv4_mapped
                if ip in ipaddress.ip_network("198.18.0.0/15"):
                    continue
                unique_ips.add(ip.compressed)
            except (ValueError, TypeError):
                continue
        if not unique_ips:
            return 0
        geo = self._offline_geo
        if geo is None:
            geo = OfflineGeoDatabase(self.directory / "geo")
            self._offline_geo = geo
        mmdb_version = geo.fingerprint() if hasattr(geo, "fingerprint") else None
        cutoff = (datetime.now(UTC) - timedelta(hours=self._settings().quality_cache_hours)).isoformat(timespec="milliseconds")
        ips_json = canonical_json(sorted(unique_ips))
        with self.connect() as db:
            rows = db.execute(
                """SELECT ip, json_extract(data, '$.mmdb_version') AS mv FROM quality_checks
                   WHERE id IN (
                       SELECT MAX(id) FROM quality_checks
                       WHERE provider='offline' AND status='passed'
                         AND ip IN (SELECT value FROM json_each(?))
                       GROUP BY ip
                   ) AND checked>=?""",
                (ips_json, cutoff),
            ).fetchall()
            fresh = {
                row["ip"] for row in rows
                if not mmdb_version or row["mv"] == mmdb_version
            }
        to_write: list[tuple[str, dict[str, Any]]] = []
        for ip in sorted(unique_ips - fresh):
            data = geo.lookup(ip)
            if data and any(key in data for key in ("country", "asn")):
                payload = dict(data)
                if mmdb_version:
                    payload["mmdb_version"] = mmdb_version
                to_write.append((ip, payload))
        if not to_write:
            return 0
        stamp = now()
        with self.connect(write=True) as db:
            db.executemany(
                "INSERT INTO quality_checks(ip,provider,checked,status,data,raw) VALUES(?,?,?,?,?,?)",
                [(ip, "offline", stamp, "passed", canonical_json(data), "{}") for ip, data in to_write],
            )
            for ip, _ in to_write:
                self.update_quality_score(db, ip)
                self.update_network_type(db, ip)
                self.update_location(db, ip)
        return len(to_write)

    def initialize(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / "local.key"
        if not path.exists():
            if self.path.exists():
                raise RuntimeError("找不到 local.key，请从同一份备份恢复数据库和密钥")
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as key_file:
                    key_file.write(Fernet.generate_key())
            except FileExistsError:
                pass
        key = path.read_bytes().strip()
        self.cipher = Fernet(key)
        self.mac = hmac.digest(base64.urlsafe_b64decode(key), b"nodemaster/node-fingerprint/v1", "sha256")
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self.connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(SCHEMA):
                raise RuntimeError("数据库来自更新版本的 NodeMaster")
            for number, sql in enumerate(SCHEMA[version:], version + 1):
                for statement in sql.split(";"):
                    if statement.strip():
                        db.execute(statement)
                if number == 2:
                    for (ip,) in db.execute("SELECT DISTINCT ip FROM quality_checks"):
                        self.update_quality_score(db, ip)
                if number == 3:
                    for row in db.execute("SELECT id,input FROM sources WHERE kind!='official'").fetchall():
                        value = self.decrypt(row["input"]).strip()
                        if value.startswith(("https://", "http://")) and "\n" not in value:
                            db.execute("UPDATE sources SET remote=1 WHERE id=?", (row["id"],))
                if number == 5:
                    for (ip,) in db.execute("SELECT DISTINCT ip FROM quality_checks").fetchall():
                        self.update_network_type(db, ip)
                if number == 7:
                    for row in db.execute("SELECT id,secret FROM nodes WHERE protocol IN ('turn','turns')").fetchall():
                        try:
                            opts, _ = self.decrypt(row["secret"])
                        except Exception:
                            continue
                        if isinstance(opts, dict) and (opts.get("username") or opts.get("password")):
                            db.execute("UPDATE nodes SET has_auth=1 WHERE id=?", (row["id"],))
                if number == 9:
                    self._rebuild_all_locations(db)
                    db.execute("ANALYZE")
                db.execute(f"PRAGMA user_version={number}")
            # The existing (deleted,protocol,enabled,id) index cannot stream a page in id
            # order when the user has not filtered on enabled, or is browsing all protocols.
            db.execute("CREATE INDEX IF NOT EXISTS nodes_active_id ON nodes(deleted,id)")
            db.execute("CREATE INDEX IF NOT EXISTS nodes_active_protocol_id ON nodes(deleted,protocol,id)")
            # The primary key starts with scope, but node lists look up ranks across scopes.
            db.execute("CREATE INDEX IF NOT EXISTS recommendations_node_result ON recommendations(node_id,result_id)")
            with suppress(sqlite3.OperationalError):
                db.execute(f"CREATE INDEX IF NOT EXISTS results_edge_backfill ON results (id) WHERE {_EDGE_BACKFILL_WHERE}")
            self._backfill_edge_locations(db)

    @staticmethod
    def _rebuild_all_locations(db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM ip_locations")
        db.execute(f"""INSERT OR REPLACE INTO ip_locations(ip,provider,country_code,region,city,location_json)
            SELECT ip,provider,country_code,region,city,
                   json_object('provider',provider,'country',country_code,'region',region,'city',city)
            FROM (
                SELECT g.ip AS ip,
                       g.provider AS provider,
                       upper(trim(json_extract(g.data,'$.country'))) AS country_code,
                       json_extract(g.data,'$.region') AS region,
                       json_extract(g.data,'$.city') AS city,
                       ROW_NUMBER() OVER (
                           PARTITION BY g.ip
                           ORDER BY CASE g.provider WHEN 'offline' THEN 0 WHEN 'dbip' THEN 1 WHEN 'ipinfo' THEN 2
                             WHEN 'ipapi' THEN 3 WHEN 'ipwhois' THEN 4 WHEN 'abuseipdb' THEN 5 ELSE 6 END,
                             (json_extract(g.data,'$.region') IS NOT NULL)+(json_extract(g.data,'$.city') IS NOT NULL) DESC,
                             g.id DESC
                       ) AS rn
                FROM quality_checks g
                INNER JOIN (
                    SELECT ip,provider,MAX(id) AS max_id
                    FROM quality_checks
                    WHERE status='passed' AND {VALID_COUNTRY}
                    GROUP BY ip,provider
                ) latest ON latest.max_id=g.id
            ) ranked
            WHERE rn=1""")

    @staticmethod
    def _backfill_edge_locations(db: sqlite3.Connection) -> int:
        """Fill country data for old CDN results that only stored a CF-Ray colo."""
        stats = db.execute(f"SELECT COUNT(*) AS cnt, MAX(id) AS max_id, COALESCE(SUM(id),0) AS sum_id FROM results WHERE {_EDGE_BACKFILL_WHERE}").fetchone()
        sig = [_EDGE_CITIES_VERSION, int(stats["cnt"]), stats["max_id"], int(stats["sum_id"])]
        if int(stats["cnt"]) == 0:
            db.execute("INSERT INTO _meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       ("edge_cities_backfill_version", canonical_json(sig)))
            return 0
        saved_row = db.execute("SELECT value FROM _meta WHERE key='edge_cities_backfill_version'").fetchone()
        if saved_row is not None:
            with suppress(ValueError, TypeError):
                if json.loads(saved_row[0]) == sig:
                    return 0
        rows = db.execute(f"SELECT id,data,edge_location FROM results WHERE {_EDGE_BACKFILL_WHERE}").fetchall()
        updates = []
        for row in rows:
            try:
                data = json.loads(row["data"])
            except (TypeError, json.JSONDecodeError):
                continue
            samples = [*data.get("samples", []), *data.get("trials", [])]
            observed = next((sample for sample in samples if sample.get("success") and sample.get("cdn_colo")), None)
            edge = json.loads(row["edge_location"]) if row["edge_location"] else {}
            colo = str(edge.get("colo") or (observed or {}).get("cdn_colo") or "").strip().upper()
            country, city = EDGE_CITIES.get(colo, (None, None))
            if not country:
                continue
            updates.append((canonical_json({"country": country, "region": None, "city": city,
                                             "provider": "cloudflare", "colo": colo}), row["id"]))
        if updates:
            db.executemany("UPDATE results SET edge_location=? WHERE id=?", updates)
        post = db.execute(f"SELECT COUNT(*) AS cnt, MAX(id) AS max_id, COALESCE(SUM(id),0) AS sum_id FROM results WHERE {_EDGE_BACKFILL_WHERE}").fetchone()
        post_sig = [_EDGE_CITIES_VERSION, int(post["cnt"]), post["max_id"], int(post["sum_id"])]
        db.execute("INSERT INTO _meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   ("edge_cities_backfill_version", canonical_json(post_sig)))
        return len(updates)

    @contextmanager
    def connect(self, write: bool = False, *, invalidate: Literal["all", "nodes", "none"] = "all") -> Iterator[sqlite3.Connection]:
        """Invalidate cached data only after commit. Unclassified writes invalidate everything."""
        if write:
            self._write_lock.acquire()
        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA temp_store=MEMORY")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
                if invalidate == "all":
                    self._settings_versions[self._lock_key] += 1
                if invalidate != "none":
                    self._write_versions[self._lock_key] += 1
        except BaseException:
            if write and db is not None:
                db.rollback()
            raise
        finally:
            try:
                if db is not None:
                    db.close()
            finally:
                if write:
                    self._write_lock.release()

    def encrypt(self, value: Any) -> bytes:
        return self.cipher.encrypt(canonical_json(value).encode())

    def decrypt(self, value: bytes) -> Any:
        return json.loads(self.cipher.decrypt(value))

    @staticmethod
    def audit(db: sqlite3.Connection, operation: str, info: dict[str, Any]) -> None:
        db.execute("INSERT INTO audit(time,operation,detail) VALUES(?,?,?)", (now(), operation, canonical_json(info)))

    def prune_backups(self, keep: int | None = None) -> tuple[int, int]:
        dest = self.directory / "backups"
        if not dest.is_dir():
            return 0, 0
        limit = self._settings().backup_keep_count if keep is None else max(1, int(keep))
        files = sorted(
            (p for p in dest.glob("*.sqlite3") if p.is_file() and not p.is_symlink()),
            key=lambda p: p.name,
            reverse=True,
        )
        deleted = freed = 0
        for stale in files[limit:]:
            try:
                size = stale.stat().st_size
                stale.unlink(missing_ok=True)
                deleted += 1
                freed += size
            except OSError:
                continue
        return deleted, freed

    def backup(self, keep: int | None = None) -> Path:
        dest = self.directory / "backups"
        dest.mkdir(exist_ok=True)
        path = dest / (datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + ".sqlite3")
        tmp_path = path.with_suffix(".sqlite3.tmp")
        try:
            with self.connect() as db:
                backup = sqlite3.connect(tmp_path)
                try:
                    db.backup(backup)
                finally:
                    backup.close()
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)
        self.prune_backups(keep)
        return path

    def maintenance_status(self) -> dict[str, Any]:
        cfg = self._settings()
        db_bytes = self.path.stat().st_size if self.path.is_file() else 0
        for suffix in ("-wal", "-shm"):
            sidecar = self.directory / (self.path.name + suffix)
            if sidecar.is_file():
                db_bytes += sidecar.stat().st_size
        dest = self.directory / "backups"
        backups = [p for p in dest.glob("*.sqlite3") if p.is_file() and not p.is_symlink()] if dest.is_dir() else []
        backup_bytes = sum(p.stat().st_size for p in backups)
        now_iso = now()
        with self.connect() as db:
            deleted_cdn = deleted_turn = 0
            for row in db.execute("SELECT protocol,count(*) cnt FROM nodes WHERE deleted IS NOT NULL GROUP BY protocol"):
                if row["protocol"] == "cdn":
                    deleted_cdn += int(row["cnt"])
                else:
                    deleted_turn += int(row["cnt"])
            eliminated_count = int(db.execute("SELECT count(*) FROM node_sources WHERE eliminated=1").fetchone()[0])
            cooldown_count = int(db.execute(
                "SELECT count(*) FROM nodes WHERE deleted IS NULL AND enabled=1 AND lifecycle='cooldown' AND cooldown_until IS NOT NULL AND cooldown_until>?",
                (now_iso,),
            ).fetchone()[0])
            quarantined_count = int(db.execute(
                "SELECT count(*) FROM nodes WHERE deleted IS NULL AND lifecycle='quarantined'"
            ).fetchone()[0])
        return {
            "db_bytes": db_bytes,
            "backup_count": len(backups),
            "backup_bytes": backup_bytes,
            "backup_keep_count": cfg.backup_keep_count,
            "history_retention_days": cfg.history_retention_days,
            "quality_retention_days": cfg.quality_retention_days,
            "deleted_total": deleted_cdn + deleted_turn,
            "deleted_cdn": deleted_cdn,
            "deleted_turn": deleted_turn,
            "eliminated_count": eliminated_count,
            "cooldown_count": cooldown_count,
            "quarantined_count": quarantined_count,
        }

    def clean_history(self, quality_days: int, history_days: int, backup_keep: int) -> dict[str, Any]:
        quality_deleted = self.clean_quality(quality_days)
        now_utc = datetime.now(UTC)
        failed_quality_cutoff = (now_utc - timedelta(days=min(history_days, 7))).isoformat()
        history_cutoff = (now_utc - timedelta(days=history_days)).isoformat()
        with self.connect(write=True) as db:
            cfg = self._settings(db)
            extra_q = db.execute(
                "DELETE FROM quality_checks WHERE status!='passed' AND data='{}' AND raw='{}' AND checked < ?",
                (failed_quality_cutoff,),
            ).rowcount
            quality_deleted += extra_q
            if cfg.update_policy == "archive_stale" and cfg.stale_days >= history_days:
                stale_guard_cutoff = (now_utc - timedelta(days=cfg.stale_days + 1)).isoformat()
                results_deleted = db.execute(
                    """DELETE FROM results
                       WHERE tested < ?
                         AND id NOT IN (SELECT latest_id FROM nodes WHERE latest_id IS NOT NULL)
                         AND id NOT IN (SELECT result_id FROM recommendations)""",
                    (stale_guard_cutoff,),
                ).rowcount
            else:
                results_deleted = db.execute(
                    """DELETE FROM results
                       WHERE tested < ?
                         AND id NOT IN (SELECT latest_id FROM nodes WHERE latest_id IS NOT NULL)
                         AND id NOT IN (SELECT result_id FROM recommendations)""",
                    (history_cutoff,),
                ).rowcount
            events_deleted = db.execute(
                "DELETE FROM task_events WHERE time < ?",
                (history_cutoff,),
            ).rowcount
            tasks_deleted = db.execute(
                """DELETE FROM tasks
                   WHERE state NOT IN ('queued', 'running')
                     AND COALESCE(finished, created) < ?
                     AND id NOT IN (SELECT DISTINCT task_id FROM results)
                     AND id NOT IN (SELECT DISTINCT task_id FROM task_events)""",
                (history_cutoff,),
            ).rowcount
            if tasks_deleted:
                db.execute("""UPDATE schedules SET last_task_id=NULL WHERE last_task_id IS NOT NULL
                              AND NOT EXISTS (SELECT 1 FROM tasks WHERE id=schedules.last_task_id)""")
            audit_deleted = db.execute(
                "DELETE FROM audit WHERE time < ?",
                (history_cutoff,),
            ).rowcount
            self.audit(db, "clean_history", {
                "quality_deleted": quality_deleted,
                "results_deleted": results_deleted,
                "events_deleted": events_deleted,
                "tasks_deleted": tasks_deleted,
                "audit_deleted": audit_deleted,
                "history_days": history_days,
                "backup_keep": backup_keep,
            })
        try:
            with self.connect() as db:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        backups_deleted, backups_freed = self.prune_backups(backup_keep)
        return {
            "quality_deleted": quality_deleted,
            "results_deleted": results_deleted,
            "events_deleted": events_deleted,
            "tasks_deleted": tasks_deleted,
            "audit_deleted": audit_deleted,
            "backups_deleted": backups_deleted,
            "backups_freed_bytes": backups_freed,
            "status": self.maintenance_status(),
        }

    def import_nodes(self, nodes: list[Node], source: int | None = None, replace: bool = False,
                     *, restore_deleted: bool | None = None, snapshot: str | None = None, staged: bool = False,
                     source_spec: tuple[str, str, str, str, int] | None = None,
                     write_audit: bool = True) -> dict[str, Any]:
        report: dict[str, Any] = {"added": 0, "duplicates": 0, "restored": 0, "excluded": 0, "ids": [], "new_ids": []}
        checked = now()
        # Preserve legacy manual imports when omitted, but honor an explicit False.
        if restore_deleted is None:
            restore_deleted = source is None and source_spec is None
        # Precompute HMAC fingerprints, tag JSON, and source encryption outside the SQLite write lock.
        prepared_source: tuple[str, str, str, bytes, int, bool] | None = None
        if source is None and source_spec is not None:
            s_name, s_kind, s_fmt, s_content, s_cap = source_spec
            stripped = s_content.strip()
            is_remote = s_kind != "official" and stripped.startswith(("https://", "http://")) and "\n" not in stripped
            stored_content = stripped if is_remote else s_content
            prepared_source = (s_name, s_kind, s_fmt, self.encrypt(stored_content), s_cap, is_remote)
        prepared_items = [
            (
                item,
                hmac.new(self.mac, item.identity().encode(), hashlib.sha256).hexdigest(),
                canonical_json(item.tags),
                int(item.protocol in {"turn", "turns"} and bool(
                    item.config.get("username") or item.config.get("password")
                )),
            )
            for item in nodes
        ]
        unique_fingers = list(dict.fromkeys(finger for _, finger, _, _ in prepared_items))
        existing_map: dict[str, tuple[int, str | None]] = {}
        if unique_fingers:
            with self.connect() as read_db:
                for row in read_db.execute(
                    "SELECT fingerprint, id, deleted FROM nodes WHERE fingerprint IN (SELECT value FROM json_each(?))",
                    (canonical_json(unique_fingers),),
                ):
                    existing_map[row["fingerprint"]] = (row["id"], row["deleted"])
        # Encrypt secrets for likely-new items outside the write lock to avoid holding the DB mutex during Fernet.
        pre_encrypted: dict[str, bytes] = {}
        for item, finger, _, _ in prepared_items:
            if finger not in existing_map and finger not in pre_encrypted:
                pre_encrypted[finger] = self.encrypt([item.config, item.original])

        with self.connect(write=True) as db:
            if source is None and prepared_source is not None:
                s_name, s_kind, s_fmt, s_blob, s_cap, is_remote = prepared_source
                source = db.execute(
                    "INSERT INTO sources(name,kind,format,input,max_candidates,enabled,remote) VALUES(?,?,?,?,?,?,?)",
                    (s_name, s_kind, s_fmt, s_blob, s_cap, True, is_remote),
                ).lastrowid
                report["source_id"] = source
            elif source is not None and not db.execute("SELECT 1 FROM sources WHERE id=? AND enabled=1", (source,)).fetchone():
                raise LookupError("来源不存在或已暂停")
            prior = {row[0] for row in db.execute("SELECT node_id FROM node_sources WHERE source_id=? AND present=1", (source,))} if replace else set()
            excluded = {row[0] for row in db.execute(
                "SELECT node_id FROM node_sources WHERE source_id=? AND eliminated=1", (source,)
            )} if source is not None else set()
            # Re-read exact fingerprint state inside write transaction in case of concurrent writer.
            tx_existing: dict[str, tuple[int, str | None]] = {}
            if unique_fingers:
                for row in db.execute(
                    "SELECT fingerprint, id, deleted FROM nodes WHERE fingerprint IN (SELECT value FROM json_each(?))",
                    (canonical_json(unique_fingers),),
                ):
                    tx_existing[row["fingerprint"]] = (row["id"], row["deleted"])
            seen = set()
            for item, finger, tags_json, has_auth in prepared_items:
                found = tx_existing.get(finger)
                if found is not None:
                    node_id, deleted = found
                    if not restore_deleted and (deleted or node_id in excluded):
                        report["excluded"] += 1
                        continue
                    report["duplicates"] += 1
                    if deleted and restore_deleted:
                        db.execute(
                            """UPDATE nodes SET deleted=NULL,enabled=1,disabled_by=NULL,fail_streak=0,
                               last_fail_counted=NULL,cooldown_until=NULL,lifecycle='active' WHERE id=?""",
                            (node_id,),
                        )
                        tx_existing[finger] = (node_id, None)
                        report["restored"] += 1
                        report["new_ids"].append(node_id)
                    elif source is not None and restore_deleted and node_id in excluded:
                        db.execute(
                            """UPDATE nodes SET enabled=1,disabled_by=NULL,fail_streak=0,
                               last_fail_counted=NULL,cooldown_until=NULL,lifecycle='active' WHERE id=?""",
                            (node_id,),
                        )
                        excluded.discard(node_id)
                        report["restored"] += 1
                        report["new_ids"].append(node_id)
                else:
                    secret_blob = pre_encrypted.get(finger) or self.encrypt([item.config, item.original])
                    insert = db.execute(
                        """INSERT INTO nodes(fingerprint,name,protocol,host,port,transport,secret,notes,tags,created,has_auth)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (finger, item.name, item.protocol, item.host, item.port, item.transport,
                         secret_blob, item.notes, tags_json, checked, has_auth),
                    )
                    node_id = insert.lastrowid
                    tx_existing[finger] = (node_id, None)
                    report["added"] += 1
                    report["new_ids"].append(node_id)
                if source is not None:
                    if staged:
                        db.execute("INSERT OR IGNORE INTO node_sources(node_id,source_id,seen,present) VALUES(?,?,?,0)",
                                   (node_id, source, checked))
                    elif restore_deleted:
                        db.execute("""INSERT INTO node_sources(node_id,source_id,seen,present,eliminated) VALUES(?,?,?,1,0)
                                      ON CONFLICT(node_id,source_id) DO UPDATE SET seen=excluded.seen,present=1,eliminated=0""",
                                   (node_id, source, checked))
                    else:
                        db.execute("""INSERT INTO node_sources(node_id,source_id,seen,present) VALUES(?,?,?,1)
                                      ON CONFLICT(node_id,source_id) DO UPDATE SET seen=excluded.seen,present=1""",
                                   (node_id, source, checked))
                seen.add(node_id)
            absent = sorted(prior - seen)
            if absent:
                db.executemany("UPDATE node_sources SET present=0 WHERE node_id=? AND source_id=?", [(i, source) for i in absent])
            report["ids"] = sorted(seen)
            report["missing"] = len(absent)
            if snapshot is not None:
                db.execute("UPDATE sources SET snapshot=? WHERE id=?", (canonical_json({"hash": snapshot, "ids": report["ids"]}), source))
            if write_audit:
                self.audit(db, "import", {"source": source, **{k: v for k, v in report.items() if not isinstance(v, list)}})
        self._backfill_offline_locations(item.host for item in nodes)
        return report

    def resolve_endpoints(self, nodes: list[Node], *, restore_deleted: bool = True) -> list[int | None]:
        """Resolve or create node IDs in a single transaction, returning one ID (or None if excluded) per input node."""
        if not nodes:
            return []
        checked = now()
        prepared_items = [
            (
                item,
                hmac.new(self.mac, item.identity().encode(), hashlib.sha256).hexdigest(),
                canonical_json(item.tags),
                int(item.protocol in {"turn", "turns"} and bool(
                    item.config.get("username") or item.config.get("password")
                )),
            )
            for item in nodes
        ]
        unique_fingers = list(dict.fromkeys(finger for _, finger, _, _ in prepared_items))
        existing_map: dict[str, tuple[int, str | None]] = {}
        with self.connect() as read_db:
            for row in read_db.execute(
                "SELECT fingerprint, id, deleted FROM nodes WHERE fingerprint IN (SELECT value FROM json_each(?))",
                (canonical_json(unique_fingers),),
            ):
                existing_map[row["fingerprint"]] = (row["id"], row["deleted"])
        # Fast read-only path: if every endpoint already exists and none need restoring.
        if all(
            (finger in existing_map) and (not existing_map[finger][1] or not restore_deleted)
            for _, finger, _, _ in prepared_items
        ):
            return [
                None if (existing_map[finger][1] and not restore_deleted) else existing_map[finger][0]
                for _, finger, _, _ in prepared_items
            ]
        pre_encrypted: dict[str, bytes] = {}
        for item, finger, _, _ in prepared_items:
            if finger not in existing_map and finger not in pre_encrypted:
                pre_encrypted[finger] = self.encrypt([item.config, item.original])

        resolved: list[int | None] = []
        created_hosts: list[str] = []
        with self.connect(write=True) as db:
            tx_existing: dict[str, tuple[int, str | None]] = {}
            for row in db.execute(
                "SELECT fingerprint, id, deleted FROM nodes WHERE fingerprint IN (SELECT value FROM json_each(?))",
                (canonical_json(unique_fingers),),
            ):
                tx_existing[row["fingerprint"]] = (row["id"], row["deleted"])
            for item, finger, tags_json, has_auth in prepared_items:
                found = tx_existing.get(finger)
                if found is not None:
                    node_id, deleted = found
                    if deleted and not restore_deleted:
                        resolved.append(None)
                        continue
                    if deleted and restore_deleted:
                        db.execute(
                            """UPDATE nodes SET deleted=NULL,enabled=1,disabled_by=NULL,fail_streak=0,
                               last_fail_counted=NULL,cooldown_until=NULL,lifecycle='active' WHERE id=?""",
                            (node_id,),
                        )
                        tx_existing[finger] = (node_id, None)
                    resolved.append(node_id)
                else:
                    secret_blob = pre_encrypted.get(finger) or self.encrypt([item.config, item.original])
                    insert = db.execute(
                        """INSERT INTO nodes(fingerprint,name,protocol,host,port,transport,secret,notes,tags,created,has_auth)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (finger, item.name, item.protocol, item.host, item.port, item.transport,
                         secret_blob, item.notes, tags_json, checked, has_auth),
                    )
                    node_id = insert.lastrowid
                    tx_existing[finger] = (node_id, None)
                    created_hosts.append(item.host)
                    resolved.append(node_id)
        if created_hosts:
            self._backfill_offline_locations(created_hosts)
        return resolved

    def filters(self, filters: dict[str, Any], *, location_priority: str | None = None,
                connection: sqlite3.Connection | None = None) -> tuple[str, list[Any]]:
        where, params = ["n.deleted IS NULL"], []
        _, node_country, _ = location_expressions(location_priority or self._settings(connection).location_priority)
        if search := filters.get("q"):
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(n.name LIKE ? ESCAPE '\\' OR n.host LIKE ? ESCAPE '\\' OR n.notes LIKE ? ESCAPE '\\')")
            params.extend([f"%{escaped}%"] * 3)
        for key, column in (("transport", "n.transport"), ("port", "n.port"), ("enabled", "n.enabled")):
            if filters.get(key) is not None:
                where.append(f"{column}=?")
                params.append(filters[key])
        for key, column in (("protocol", "n.protocol"), ("status", NODE_STATUS),
                            ("country", f"COALESCE({node_country},'unknown') COLLATE NOCASE"),
                            ("ip_type", NODE_IP_TYPE), ("lifecycle", "n.lifecycle")):
            if key == "status" and filters.get("relay_mode"):
                continue
            if values := filters.get(key):
                where.append(f"{column} IN (SELECT value FROM json_each(?))")
                params.append(canonical_json(values if isinstance(values, list) else [values]))
        if mode := filters.get("relay_mode"):
            # Echo and STUN share the UDP capability. Select the latest completed sample
            # for that transport first, then test mode and status (never revive an older pass).
            statuses = filters.get("status") or "passed"
            transport = "cap.relay_mode='tcp'" if mode == "tcp" else "cap.relay_mode IS NOT 'tcp'"
            where.append(f"""n.protocol IN ('turn','turns') AND EXISTS (
                SELECT 1 FROM results latest WHERE latest.id=(
                    SELECT cap.id FROM results cap JOIN tasks ct ON ct.id=cap.task_id
                    WHERE cap.node_id=n.id AND cap.level='full' AND ct.state='completed' AND {transport}
                    ORDER BY cap.id DESC LIMIT 1)
                AND latest.status IN (SELECT value FROM json_each(?))
                AND (?='udp' OR CASE latest.relay_mode WHEN 'tcp' THEN 'tcp' WHEN 'stun' THEN 'stun' ELSE 'echo' END=?)
            )""")
            params.extend((canonical_json(statuses if isinstance(statuses, list) else [statuses]), mode, mode))
        workspace = filters.get("workspace")
        if workspace == "cdn":
            where.append("n.protocol='cdn'")
        if workspace == "turn" or filters.get("group") == "turn":
            where.append("n.protocol IN ('turn','turns','stun')")
        if family := filters.get("family"):
            where.append("n.protocol='cdn'")
            address = "COALESCE(r.endpoint_ip,n.host)"
            where.append(f"instr({address},':')>0" if family == 6 else
                         f"instr({address},'.')>0 AND {address} NOT GLOB '*[^0-9.]*'")
        if tag := filters.get("tag"):
            where.append("EXISTS(SELECT 1 FROM json_each(n.tags) j WHERE j.value=?)")
            params.append(tag)
        if source := filters.get("source"):
            where.append("EXISTS(SELECT 1 FROM node_sources ns WHERE ns.node_id=n.id AND ns.source_id=? AND ns.present=1)")
            params.append(source)
        if sources := filters.get("source_ids"):
            where.append("EXISTS(SELECT 1 FROM node_sources ns WHERE ns.node_id=n.id AND ns.present=1 AND ns.source_id IN (SELECT value FROM json_each(?)))")
            params.append(canonical_json(sources))
        if filters.get("protocols") is not None:
            where.append("n.protocol IN (SELECT value FROM json_each(?))")
            params.append(canonical_json(filters["protocols"]))
        if filters.get("recommended"):
            where.append("n.enabled=1 AND EXISTS(SELECT 1 FROM recommendations p WHERE p.node_id=n.id AND p.result_id=r.id)")
        if filters.get("ids") is not None:
            where.append("n.id IN (SELECT value FROM json_each(?))")
            params.append(canonical_json(filters["ids"]))
        for key, column, operator in (
            ("min_score", "r.score", ">="), ("min_speed", "r.speed", ">="), ("max_latency", "r.latency", "<="),
            ("min_success", "r.success_rate", ">="), ("max_jitter", "r.jitter", "<="), ("scope", "r.scope", "="),
            ("min_quality_score", "q.score", ">="),
        ):
            if key == "max_latency" and filters.get(key) is not None and parse_region_latency_limits(filters.get("region_latency_limits")):
                where.append("(n.protocol='cdn' OR r.latency<=?)")
                params.append(filters[key])
                continue
            if filters.get(key) is not None:
                where.append(f"{column}{operator}?")
                params.append(filters[key])
        return " AND ".join(where), params

    def relay_capabilities(self, node_ids: list[int], *,
                           connection: sqlite3.Connection | None = None) -> dict[int, dict[str, dict[str, Any]]]:
        if not node_ids:
            return {}
        # Keep only the latest TCP and UDP payloads per node. Legacy full results default to echo.
        sql = """SELECT id,node_id,status,data,tested FROM results WHERE id IN (
                     SELECT MAX(r.id) FROM results r JOIN tasks t ON t.id=r.task_id
                     WHERE t.state='completed' AND r.level='full' AND r.node_id IN (SELECT value FROM json_each(?))
                     GROUP BY r.node_id, CASE r.relay_mode WHEN 'tcp' THEN 1 ELSE 0 END
                 ) ORDER BY id DESC"""
        values = (canonical_json(node_ids),)
        if connection is None:
            with self.connect() as db:
                rows = db.execute(sql, values).fetchall()
        else:
            rows = connection.execute(sql, values).fetchall()
        result: dict[int, dict[str, dict[str, Any]]] = {}
        for row in rows:
            data = json.loads(row["data"])
            target = data.get("target") or {}
            mode = target.get("relay_mode")
            if mode not in {"echo", "stun", "tcp"}:
                mode = "echo"
            key = "tcp" if mode == "tcp" else "udp"
            capabilities = result.setdefault(row["node_id"], {})
            samples = data.get("samples") or []
            error = next((sample.get("error") or sample.get("binding_error") for sample in samples
                          if sample.get("error") or sample.get("binding_error")), None)
            auth = next((sample.get("auth") for sample in samples if sample.get("auth")), None)
            cap_entry: dict[str, Any] = {"status": row["status"], "mode": mode, "error": error, "tested": row["tested"]}
            if auth is not None:
                cap_entry["auth"] = auth
            capabilities[key] = cap_entry
        return result

    def _hydrate_node_extras(self, db: sqlite3.Connection, items: list[dict[str, Any]], *,
                             include_capabilities: bool = True) -> None:
        if not items:
            return
        node_ids = [row["id"] for row in items]
        ids_json = canonical_json(node_ids)
        source_map: dict[int, list[str]] = {}
        for row in db.execute(
            """SELECT ns.node_id, s.name FROM node_sources ns
               JOIN sources s ON s.id=ns.source_id
               WHERE ns.present=1 AND ns.node_id IN (SELECT value FROM json_each(?))
               ORDER BY ns.node_id, s.id""",
            (ids_json,),
        ):
            source_map.setdefault(row["node_id"], []).append(row["name"])
        rank_map: dict[tuple[int, int], int] = {}
        for row in db.execute(
            """SELECT node_id, result_id, ranking FROM recommendations
               WHERE node_id IN (SELECT value FROM json_each(?))""",
            (ids_json,),
        ):
            rank_map[(row["node_id"], row["result_id"])] = row["ranking"]
        capabilities: dict[int, dict[str, dict[str, Any]]] = {}
        if include_capabilities:
            turn_ids = [row["id"] for row in items if row["protocol"] in {"turn", "turns"}]
            if turn_ids:
                capabilities = self.relay_capabilities(turn_ids, connection=db)
        for item in items:
            rid = item.pop("_result_id", None)
            item["has_auth"] = bool(item.get("has_auth"))
            item["source_names"] = source_map.get(item["id"], [])
            item["rank"] = rank_map.get((item["id"], rid)) if rid is not None else None
            if include_capabilities:
                item["relay_capabilities"] = capabilities.get(item["id"], {})
            if not item.get("relay_mode") and item.get("relay_capabilities"):
                latest = next(iter(item["relay_capabilities"].values()))
                item["relay_mode"] = latest.get("mode")

    def list_nodes(self, filters: dict[str, Any], limit: int = 50, offset: int = 0, *,
                   result_levels: tuple[str, ...] = (), result_task: int | None = None,
                   ranking_only: Literal["score", "region"] | None = None,
                   connection: sqlite3.Connection | None = None) -> dict[str, Any]:
        offset = max(0, offset)
        region_filter = bool(filters.get("region_latency_limits") or filters.get("per_region_limit"))
        connection_context = nullcontext(connection) if connection is not None else self.connect()
        with connection_context as db:
            # Pin settings, count, page and capabilities to one WAL snapshot. Retain already owns its transaction.
            if connection is None:
                db.execute("BEGIN")
            if ranking_only:
                _, rows = self._node_page(db, filters, -1, 0, result_levels, result_task,
                                          candidates="region" if region_filter else ranking_only)
                return self._filter_node_page(rows, filters, -1, 0) if region_filter else {"total": len(rows), "items": rows}
            if not region_filter:
                count, items = self._node_page(db, filters, limit, offset, result_levels, result_task)
                self._hydrate_node_extras(db, items)
                return {"total": count, "items": items}

            # Select winners using narrow rows. Fetch tags, notes, secondary locations and
            # relay diagnostics only for the displayed page, in the same read snapshot.
            _, candidates = self._node_page(db, filters, -1, 0, result_levels, result_task, candidates="region")
            filtered = self._filter_node_page(candidates, filters, limit, offset)
            ids = [row["id"] for row in filtered["items"]]
            filtered["items"] = self.ranked_page(db, ids, result_levels, result_task)
            return filtered

    def ranked_page(self, db: sqlite3.Connection, ids: list[int], result_levels: tuple[str, ...],
                    result_task: int | None = None) -> list[dict[str, Any]]:
        """Expand only visible rows, preserving the original ordering and read transaction."""
        if not ids:
            return []
        _, page = self._node_page(db, {"ids": ids}, -1, 0, result_levels, result_task)
        by_id = {row["id"]: row for row in page}
        items = [by_id[ident] for ident in ids]
        self._hydrate_node_extras(db, items)
        return items

    def select_probe_nodes(self, filters: dict[str, Any], *, include_location: bool = False,
                           include_sources: bool = False) -> list[dict[str, Any]]:
        """Lightweight node selection for detect/quality tasks, avoiding heavy joins and capabilities."""
        if filters.get("region_latency_limits") or filters.get("per_region_limit"):
            return self.list_nodes(filters, -1)["items"]
        with self.connect() as db:
            db.execute("BEGIN")
            location_priority = self._settings(db).location_priority
            location_sql, _, _ = location_expressions(location_priority)
            where, params = self.filters(filters, location_priority=location_priority, connection=db)
            extra_cols = ""
            if include_location:
                extra_cols = f""",
                      COALESCE(n.quality_address,r.endpoint_ip,CASE WHEN instr(n.host, ':')>0 OR
                        (instr(n.host,'.')>0 AND n.host NOT GLOB '*[^0-9.]*') THEN n.host END) AS quality_ip,
                      {location_sql} AS location"""
            rows = db.execute(
                f"""SELECT n.id,n.protocol,n.host,n.enabled,n.lifecycle,n.disabled_by,n.cooldown_until{extra_cols}
                    {NODE_JOINS} WHERE {where} ORDER BY n.id DESC""",
                params,
            ).fetchall()
            items = [unpack(row, "location") if include_location else dict(row) for row in rows]
            if include_sources and items:
                source_map: dict[int, list[str]] = {}
                for srow in db.execute(
                    """SELECT ns.node_id, s.name FROM node_sources ns
                       JOIN sources s ON s.id=ns.source_id
                       WHERE ns.present=1 AND ns.node_id IN (SELECT value FROM json_each(?))
                       ORDER BY ns.node_id, s.id""",
                    (canonical_json([row["id"] for row in items]),),
                ):
                    source_map.setdefault(srow["node_id"], []).append(srow["name"])
                for item in items:
                    item["source_names"] = source_map.get(item["id"], [])
            return items

    def _node_page(self, db: sqlite3.Connection, filters: dict[str, Any], limit: int, offset: int,
                   result_levels: tuple[str, ...], result_task: int | None, *,
                   candidates: Literal["score", "region"] | None = None) -> tuple[int, list[dict[str, Any]]]:
        location_priority = self._settings(db).location_priority
        location_sql, node_country_sql, alternate_location_sql = location_expressions(location_priority)
        where, params = self.filters(filters, location_priority=location_priority, connection=db)
        sort_key = filters.get("sort") or "recent"
        sort_col = {"name": "n.name COLLATE NOCASE", "latency": "r.latency", "speed": "r.speed", "score": "r.score",
                    "success": "r.success_rate", "jitter": "r.jitter", "quality": "q.score", "tested": "r.tested",
                    "recent": "n.id"}.get(sort_key, "n.id")
        direction = "ASC" if filters.get("ascending") else "DESC"
        if sort_key == "region":
            region_dir = "DESC" if filters.get("ascending") is False else "ASC"
            order = f"{node_country_sql} IS NULL, {node_country_sql} COLLATE NOCASE {region_dir}, n.id DESC"
        elif sort_key == "recent" or sort_col == "n.id":
            order = f"n.id {direction}"
        elif sort_key == "name":
            order = f"{sort_col} {direction}, n.id"
        else:
            order = f"({sort_col}) IS NULL, {sort_col} {direction}, n.id"
        joins = NODE_JOINS
        database_location_sql = (
            f"CASE WHEN {EDGE_LOCATION} IS NOT NULL THEN {DATABASE_LOCATION} END"
            if location_priority == "edge_first" else "NULL"
        )
        prefix_params: list[Any] = []
        r_join = "LEFT JOIN results r ON r.id=n.latest_id"
        if result_levels:
            level_placeholders = ",".join("?" for _ in result_levels)
            task_filter = " AND sample.task_id=?" if result_task is not None else ""
            r_join = f"""LEFT JOIN results r ON r.id=(SELECT sample.id FROM results sample
                JOIN tasks task ON task.id=sample.task_id
                WHERE sample.node_id=n.id AND sample.level IN ({level_placeholders}) AND task.state='completed'
                AND (sample.level<>'quick' OR n.protocol='stun'){task_filter}
                ORDER BY sample.id DESC LIMIT 1)"""
            joins = joins.replace("LEFT JOIN results r ON r.id=n.latest_id", r_join)
            prefix_params = list(result_levels)
            if result_task is not None:
                prefix_params.append(result_task)
        query_params = [*prefix_params, *params]
        base = f"{joins} WHERE {where}"
        if candidates == "score":
            # The scorer orders ties by id. No country extraction or intermediate SQL sort is needed.
            rows = db.execute(f"""SELECT n.id,n.protocol,r.latency,r.speed,r.success_rate,r.jitter,q.score AS quality_score
                                   {base}""", query_params)
            items = [dict(row) for row in rows]
            return len(items), items
        if candidates == "region":
            rows = db.execute(f"""SELECT n.id,n.protocol,{NODE_STATUS} AS status,r.score,r.latency,r.speed,
                           r.success_rate,r.jitter,q.score AS quality_score,{node_country_sql} AS _country
                           {base} ORDER BY {order}""", query_params)
            items = []
            for row in rows:
                item = dict(row)
                country = (item["_country"] or "").strip().upper()
                item["_country"] = country if re.fullmatch(r"[A-Z]{2}", country) else "UNKNOWN"
                items.append(item)
            return len(items), items
        rows = db.execute(f"""SELECT n.id,n.name,n.protocol,n.host,n.port,n.transport,n.notes,n.tags,n.created,n.enabled,
                      n.fail_streak,n.cooldown_until,n.lifecycle,n.has_auth,n.disabled_by,
                      r.id AS _result_id,
                      {NODE_STATUS} AS status,
                      r.level,r.scope,r.score,r.latency,r.speed,r.success_rate,r.jitter,r.tested,q.score AS quality_score,
                      r.relay_mode AS relay_mode,
                      COALESCE(r.endpoint_ip,n.host) AS test_address,
                      COALESCE(n.quality_address,r.endpoint_ip,CASE WHEN instr(n.host, ':')>0 OR
                        (instr(n.host,'.')>0 AND n.host NOT GLOB '*[^0-9.]*') THEN n.host END) AS quality_ip,
                      {location_sql} AS location, {NODE_IP_TYPE} AS ip_type,
                      {database_location_sql} AS database_location,
                      {alternate_location_sql} AS alternate_location
                    {base} ORDER BY {order} LIMIT ? OFFSET ?""", (*query_params, limit, offset))
        items = [unpack(row, "tags", "location", "database_location", "alternate_location") for row in rows]
        # A short page gives the total unless the requested offset is past the end.
        if limit != 0 and (limit < 0 or len(items) < limit) and (items or offset == 0):
            return offset + len(items), items
        need_q = bool(re.search(r"\bq\.", where))
        need_nt = bool(re.search(r"\bnt\.", where))
        need_loc = bool(re.search(r"\bloc\.", where))
        need_r = need_q or need_nt or need_loc or bool(re.search(r"\br\.", where))
        count_parts = ["FROM nodes n"]
        count_params: list[Any] = []
        if need_r:
            count_parts.append(r_join)
            count_params.extend(prefix_params)
        if need_q:
            count_parts.append(f"LEFT JOIN ip_quality_scores q ON q.ip={QUALITY_IP}")
        if need_nt:
            count_parts.append(f"LEFT JOIN ip_network_types nt ON nt.ip={QUALITY_IP}")
        if need_loc:
            count_parts.append(f"LEFT JOIN ip_locations loc ON loc.ip={QUALITY_IP}")
        count_params.extend(params)
        return db.execute(f"SELECT count(*) {' '.join(count_parts)} WHERE {where}", count_params).fetchone()[0], items

    @staticmethod
    def _filter_node_page(items: list[dict[str, Any]], filters: dict[str, Any], limit: int,
                          offset: int) -> dict[str, Any]:
        before_region = items
        all_items = filter_region_rows(before_region, filters)
        total = len(all_items)
        items = all_items[offset:offset + limit] if limit >= 0 else all_items[offset:]
        result = {"total": total, "items": items}
        if filters.get("region_latency_limits") or filters.get("per_region_limit"):
            counts: dict[str, int] = {}
            for item in all_items:
                country = _region_key(item)
                counts[country] = counts.get(country, 0) + 1
            result["regions"] = [{"country": None if key == "UNKNOWN" else key, "count": counts[key]}
                                 for key in sorted(counts)]
            if filters.get("region_latency_limits") and total == 0:
                diagnostics = region_filter_diagnostics(before_region, filters, items)
                if diagnostics.get("regions"):
                    first = diagnostics["regions"][0]
                    diagnostics["region_latency"] = {"code": first["code"], "min_latency": first["min_latency"],
                                                       "limit": first["limit"], "count": first["count"]}
                result["filter_diagnostics"] = diagnostics
        return result

    def node_regions(self, workspace: str | None = None) -> list[dict[str, Any]]:
        workspace = workspace if workspace in ("cdn", "turn") else "all"
        version = self.write_version
        cached = self._region_cache.get(workspace)
        if cached is not None and cached[0] == version:
            return [row.copy() for row in cached[1]]
        with self.connect() as db:
            db.execute("BEGIN")
            priority = self._settings(db).location_priority
            _, node_country, _ = location_expressions(priority)
            where, params = self.filters({"workspace": workspace}, location_priority=priority, connection=db)
            rows = db.execute(f"""SELECT {node_country} AS country, count(*) AS count
                               FROM nodes n LEFT JOIN results r ON r.id=n.latest_id
                               LEFT JOIN ip_locations loc ON loc.ip={QUALITY_IP}
                               WHERE {where} GROUP BY 1 COLLATE NOCASE
                               ORDER BY 1 IS NULL, 1 COLLATE NOCASE""", params)
            counts = [dict(row) for row in rows]
        if version == self.write_version:
            self._region_cache[workspace] = (version, counts)
        return [row.copy() for row in counts]

    def set_gist_active(self, scope: str, ids: list[int], *, restore_retained: bool = True) -> dict[str, int]:
        # Replace one file's membership atomically. Leave unknown legacy disables alone.
        selected = sorted(set(ids))
        with self.connect(write=True) as db:
            found = db.execute("""SELECT count(*) FROM nodes WHERE deleted IS NULL
                                AND id IN (SELECT value FROM json_each(?))""", (canonical_json(selected),)).fetchone()[0]
            if found != len(selected):
                raise LookupError("Gist 节点已变化，请重新同步")
            db.execute("DELETE FROM gist_active WHERE scope=?", (scope,))
            db.executemany("INSERT INTO gist_active(scope,node_id) VALUES(?,?)", ((scope, i) for i in selected))
            restored = 0
            if restore_retained:
                restored = db.execute("""UPDATE nodes SET enabled=1,disabled_by=NULL
                    WHERE disabled_by='retain' AND enabled=0 AND lifecycle='active'
                    AND id IN (SELECT node_id FROM gist_active WHERE scope=?)""", (scope,)).rowcount
            return {"protected": len(selected), "restored": restored}

    def retain_nodes(self, filters: dict[str, Any], token: str | None, *, mode: str = "disable") -> dict[str, Any]:
        if mode not in {"disable", "delete"}:
            raise ValueError("不支持的保留覆盖模式")
        scope_filters: dict[str, Any] = {"workspace": filters.get("workspace")}
        if mode == "disable":
            scope_filters["enabled"] = 1
        scope, scope_params = self.filters(scope_filters)

        def snapshot(db: sqlite3.Connection) -> dict[str, Any]:
            kept = [row["id"] for row in self.list_nodes(filters, -1, connection=db)["items"]]
            active = [row[0] for row in db.execute(
                f"SELECT n.id FROM nodes n WHERE {scope} ORDER BY n.id", scope_params)]
            protected = {row[0] for row in db.execute("SELECT DISTINCT node_id FROM gist_active")}
            protected_kept = 0
            if mode == "disable" and kept:
                matched = set(kept)
                extra_protected = [i for i in active if i in protected and i not in matched]
                kept.extend(extra_protected)
                protected_kept = len(extra_protected)
            keep_set = set(kept)
            removed = [node_id for node_id in active if node_id not in keep_set]
            protected_removed = [node_id for node_id in removed if node_id in protected]
            snapshot_data = [mode, kept, removed, protected_removed]
            current = hmac.digest(self.mac, canonical_json(snapshot_data).encode(), "sha256").hex()
            return {
                "kept": kept,
                "removed_ids": removed,
                "token": current,
                "gist_protected_count": len(protected_removed) if mode == "delete" else protected_kept,
            }

        def report(snapshot_result: dict[str, Any]) -> dict[str, Any]:
            return {"kept": len(snapshot_result["kept"]),
                    "removed": len(snapshot_result["removed_ids"]),
                    "mode": mode, "token": snapshot_result["token"],
                    "gist_protected_count": snapshot_result["gist_protected_count"]}

        if token is None:
            with self.connect() as db:
                db.execute("BEGIN")
                return report(snapshot(db))

        with self.connect() as db:
            db.execute("BEGIN")
            preview = snapshot(db)
        if not hmac.compare_digest(preview["token"], token):
            raise LookupError("节点或筛选结果已变化，请重新预览")
        if not preview["kept"]:
            raise ValueError("筛选结果为空，无法覆盖节点列表")
        if preview["removed_ids"]:
            self.backup()

        with self.connect(write=True) as db:
            current = snapshot(db)
            if not hmac.compare_digest(current["token"], token):
                raise LookupError("节点或筛选结果已变化，请重新预览")
            if not current["kept"]:
                raise ValueError("筛选结果为空，无法覆盖节点列表")
            if current["removed_ids"]:
                ids = canonical_json(current["removed_ids"])
                selector = "IN (SELECT value FROM json_each(?))"
                if mode == "disable":
                    db.execute(f"UPDATE nodes SET enabled=0,disabled_by='retain' WHERE id {selector}", (ids,))
                else:
                    db.execute(f"UPDATE nodes SET deleted=?,enabled=0 WHERE id {selector}", (now(), ids))
                    db.execute(f"UPDATE node_sources SET present=0 WHERE node_id {selector}", (ids,))
                    db.execute(f"DELETE FROM gist_active WHERE node_id {selector}", (ids,))
                self.audit(db, "retain_nodes", {"mode": mode, "kept": len(current["kept"]), "removed": len(current["removed_ids"])})
            return report(current)

    def restore_nodes(self, *, workspace: str = "all", source_id: int | None = None,
                      ids: list[int] | None = None, include_quarantined: bool = False) -> dict[str, Any]:
        ws_clause = _workspace_clause(workspace, "n")
        clauses = [ws_clause]
        params: list[Any] = []
        if source_id is not None:
            clauses.append("EXISTS(SELECT 1 FROM node_sources ns WHERE ns.node_id=n.id AND ns.source_id=?)")
            params.append(source_id)
        if ids is not None:
            if not ids:
                return {"restored": 0, "reactivated": 0, "eliminated_cleared": 0, "status": self.maintenance_status()}
            clauses.append("n.id IN (SELECT value FROM json_each(?))")
            params.append(canonical_json(ids))
        where_base = " AND ".join(clauses)
        with self.connect(write=True) as db:
            if source_id is not None and not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
                raise LookupError("来源不存在")
            del_ids = [r[0] for r in db.execute(f"SELECT n.id FROM nodes n WHERE n.deleted IS NOT NULL AND {where_base}", params)]
            restored = 0
            if del_ids:
                del_json = canonical_json(del_ids)
                restored = db.execute(
                    """UPDATE nodes SET deleted=NULL,enabled=1,disabled_by=NULL,fail_streak=0,
                       last_fail_counted=NULL,cooldown_until=NULL,lifecycle='active'
                       WHERE id IN (SELECT value FROM json_each(?))""",
                    (del_json,),
                ).rowcount
                present_clauses = ["node_id IN (SELECT value FROM json_each(?))"]
                present_params: list[Any] = [del_json]
                if source_id is not None:
                    present_clauses.append("source_id=?")
                    present_params.append(source_id)
                db.execute(
                    f"UPDATE node_sources SET present=1 WHERE {' AND '.join(present_clauses)}",
                    present_params,
                )
            reactivated = 0
            if include_quarantined:
                reactivated = db.execute(
                    f"""UPDATE nodes SET enabled=1,disabled_by=NULL,fail_streak=0,
                        last_fail_counted=NULL,cooldown_until=NULL,lifecycle='active'
                        WHERE id IN (
                            SELECT n.id FROM nodes n
                            WHERE n.deleted IS NULL AND COALESCE(n.disabled_by,'') NOT IN ('manual','retain')
                            AND n.lifecycle IN ('cooldown','quarantined') AND {where_base}
                        )""",
                    params,
                ).rowcount
            elim_clauses = ["eliminated=1", f"node_id IN (SELECT n.id FROM nodes n WHERE {ws_clause})"]
            elim_params: list[Any] = []
            if source_id is not None:
                elim_clauses.append("source_id=?")
                elim_params.append(source_id)
            if ids is not None:
                elim_clauses.append("node_id IN (SELECT value FROM json_each(?))")
                elim_params.append(canonical_json(ids))
            eliminated_cleared = db.execute(
                f"UPDATE node_sources SET eliminated=0 WHERE {' AND '.join(elim_clauses)}",
                elim_params,
            ).rowcount
            if restored or eliminated_cleared:
                if source_id is not None:
                    db.execute("UPDATE sources SET snapshot=NULL WHERE id=?", (source_id,))
                else:
                    db.execute("UPDATE sources SET snapshot=NULL WHERE snapshot IS NOT NULL")
            self.audit(db, "restore_nodes", {
                "workspace": workspace, "source_id": source_id,
                "include_quarantined": include_quarantined,
                "restored": restored, "reactivated": reactivated, "eliminated_cleared": eliminated_cleared,
            })
        return {
            "restored": restored,
            "reactivated": reactivated,
            "eliminated_cleared": eliminated_cleared,
            "status": self.maintenance_status(),
        }

    def purge_deleted_nodes(self, *, workspace: str = "all", ids: list[int] | None = None,
                            clear_eliminated: bool = False) -> dict[str, Any]:
        """Physically remove soft-deleted nodes in strict FK order after creating a safety backup."""
        ws_clause = _workspace_clause(workspace)
        clauses = ["deleted IS NOT NULL", ws_clause]
        params: list[Any] = []
        elim_clauses = ["eliminated=1", f"node_id IN (SELECT id FROM nodes WHERE {ws_clause})"]
        elim_params: list[Any] = []
        if ids is not None:
            if not ids:
                return {"purged": 0, "recommendations_deleted": 0, "sources_unlinked": 0,
                        "results_deleted": 0, "eliminated_cleared": 0, "status": self.maintenance_status()}
            ids_filter = canonical_json(ids)
            clauses.append("id IN (SELECT value FROM json_each(?))")
            params.append(ids_filter)
            elim_clauses.append("node_id IN (SELECT value FROM json_each(?))")
            elim_params.append(ids_filter)
        where_sql = " AND ".join(clauses)
        elim_where = " AND ".join(elim_clauses)
        with self.connect() as db:
            if db.execute("SELECT 1 FROM tasks WHERE state IN ('queued','running') LIMIT 1").fetchone():
                raise RuntimeError("存在正在排队或运行的任务，请等待任务完成后再彻底清除已移出节点")
            has_targets = bool(db.execute(f"SELECT 1 FROM nodes WHERE {where_sql} LIMIT 1", params).fetchone())
            has_elim = clear_eliminated and bool(db.execute(
                f"SELECT 1 FROM node_sources WHERE {elim_where} LIMIT 1", elim_params
            ).fetchone())
        if not has_targets and not has_elim:
            return {"purged": 0, "recommendations_deleted": 0, "sources_unlinked": 0,
                    "results_deleted": 0, "eliminated_cleared": 0, "status": self.maintenance_status()}
        self.backup()
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM tasks WHERE state IN ('queued','running') LIMIT 1").fetchone():
                raise RuntimeError("存在正在排队或运行的任务，请等待任务完成后再彻底清除已移出节点")
            target_ids = [r[0] for r in db.execute(f"SELECT id FROM nodes WHERE {where_sql}", params)]
            rec_del = ns_del = res_del = purged = 0
            if target_ids:
                ids_json = canonical_json(target_ids)
                sel = "IN (SELECT value FROM json_each(?))"
                # Strict FK order matching db.py: gist_active -> recommendations -> node_sources -> results -> nodes
                db.execute(f"DELETE FROM gist_active WHERE node_id {sel}", (ids_json,))
                rec_del = db.execute(
                    f"DELETE FROM recommendations WHERE node_id {sel} OR result_id IN (SELECT id FROM results WHERE node_id {sel})",
                    (ids_json, ids_json),
                ).rowcount
                ns_del = db.execute(f"DELETE FROM node_sources WHERE node_id {sel}", (ids_json,)).rowcount
                db.execute(f"UPDATE nodes SET latest_id=NULL WHERE id {sel}", (ids_json,))
                res_del = db.execute(f"DELETE FROM results WHERE node_id {sel}", (ids_json,)).rowcount
                purged = db.execute(f"DELETE FROM nodes WHERE id {sel}", (ids_json,)).rowcount
            elim_del = 0
            if clear_eliminated:
                elim_del = db.execute(f"UPDATE node_sources SET eliminated=0 WHERE {elim_where}", elim_params).rowcount
            if purged or elim_del:
                db.execute("UPDATE sources SET snapshot=NULL WHERE snapshot IS NOT NULL")
            self.audit(db, "purge_deleted", {
                "workspace": workspace, "purged": purged, "recommendations_deleted": rec_del,
                "sources_unlinked": ns_del, "results_deleted": res_del, "eliminated_cleared": elim_del,
            })
        return {
            "purged": purged,
            "recommendations_deleted": rec_del,
            "sources_unlinked": ns_del,
            "results_deleted": res_del,
            "eliminated_cleared": elim_del,
            "status": self.maintenance_status(),
        }

    def reset_source_eliminated(self, source_id: int) -> dict[str, Any]:
        with self.connect(write=True) as db:
            if not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
                raise LookupError("来源不存在")
            cleared = db.execute("UPDATE node_sources SET eliminated=0 WHERE source_id=? AND eliminated=1", (source_id,)).rowcount
            db.execute("UPDATE sources SET snapshot=NULL WHERE id=?", (source_id,))
            self.audit(db, "reset_source_eliminated", {"source_id": source_id, "eliminated_cleared": cleared})
        return {"source_id": source_id, "eliminated_cleared": cleared}

    def get_node(self, node_id: int, include_deleted: bool = False) -> Node | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM nodes WHERE id=? AND (deleted IS NULL OR ?)", (node_id, include_deleted)).fetchone()
        if row is None:
            return None
        options, original = self.decrypt(row["secret"])
        return Node(row["name"], row["protocol"], row["host"], row["port"], row["transport"],
                    options, original, row["notes"], json.loads(row["tags"]), row["id"], row["fingerprint"])

    def get_nodes(self, node_ids: list[int], include_deleted: bool = False) -> dict[int, Node]:
        """Load multiple nodes and decrypt their configurations with one SQLite connection."""
        if not node_ids:
            return {}
        if any(type(node_id) is not int or not 1 <= node_id <= 2**63 - 1 for node_id in node_ids):
            raise ValueError("节点 ID 无效")
        selected = canonical_json(list(dict.fromkeys(node_ids)))
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM nodes
                   WHERE id IN (SELECT value FROM json_each(?)) AND (deleted IS NULL OR ?)
                   ORDER BY id""",
                (selected, include_deleted),
            ).fetchall()
        nodes = {}
        for row in rows:
            options, original = self.decrypt(row["secret"])
            nodes[row["id"]] = Node(row["name"], row["protocol"], row["host"], row["port"], row["transport"],
                                     options, original, row["notes"], json.loads(row["tags"]), row["id"], row["fingerprint"])
        return nodes

    def export_nodes(self, rows: list[dict[str, Any]], sensitive: bool, *,
                     connection: sqlite3.Connection | None = None) -> list[Node]:
        secrets = {}
        if sensitive:
            with (nullcontext(connection) if connection is not None else self.connect()) as db:
                secrets = {row["id"]: self.decrypt(row["secret"]) for row in db.execute(
                    "SELECT id,secret FROM nodes WHERE id IN (SELECT value FROM json_each(?)) AND deleted IS NULL",
                    (canonical_json([row["id"] for row in rows]),))}
        return [Node(row["name"], row["protocol"], row["host"], row["port"], row["transport"],
                     *secrets.get(row["id"], ({}, None)), row["notes"], row["tags"], row["id"])
                for row in rows if not sensitive or row["id"] in secrets]

    def update_node(self, node_id: int, fields: dict[str, Any]) -> bool:
        """Update editable fields of a single active node, re-validating identity & credentials."""
        host_changed = False
        new_host_for_geo = ""
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM nodes WHERE id=? AND deleted IS NULL", (node_id,)).fetchone()
            if row is None:
                return False
            proto = row["protocol"]
            if proto not in {"turn", "turns"} and (
                fields.get("auth_username") or fields.get("auth_password") or fields.get("clear_auth")
            ):
                raise ValueError("仅 TURN / TURNS 节点支持配置认证凭据")
            current_config, current_original = self.decrypt(row["secret"])
            current_config = dict(current_config) if isinstance(current_config, dict) else {}
            current_tags = json.loads(row["tags"]) if row["tags"] else []

            new_name = row["name"] if fields.get("name") is None else str(fields["name"]).strip()
            new_host = row["host"] if fields.get("host") is None else str(fields["host"]).strip()
            new_port = row["port"] if fields.get("port") is None else fields["port"]
            new_transport = row["transport"] if fields.get("transport") is None else str(fields["transport"]).strip()
            if proto == "cdn" and new_transport.lower() != "tcp":
                raise ValueError("CDN 节点仅支持 TCP 传输")
            new_notes = row["notes"] if fields.get("notes") is None else str(fields["notes"])
            new_tags = current_tags if fields.get("tags") is None else fields["tags"]

            if "config" in fields and fields["config"] is not None:
                new_config = dict(fields["config"])
            else:
                new_config = dict(current_config)
            if fields.get("clear_auth"):
                new_config.pop("username", None)
                new_config.pop("password", None)
            else:
                if fields.get("auth_username"):
                    new_config["username"] = str(fields["auth_username"])
                if fields.get("auth_password"):
                    new_config["password"] = str(fields["auth_password"])

            parsed = parse_one({
                "name": new_name,
                "protocol": proto,
                "host": new_host,
                "port": new_port,
                "transport": new_transport,
                "config": new_config,
                "notes": new_notes,
                "tags": new_tags,
            })
            endpoint_changed = (
                parsed.host != row["host"]
                or parsed.port != row["port"]
                or parsed.transport != row["transport"]
                or parsed.config != current_config
            )
            new_original = None if endpoint_changed else current_original
            new_finger = hmac.new(self.mac, parsed.identity().encode(), hashlib.sha256).hexdigest()
            has_auth = int(parsed.protocol in {"turn", "turns"} and bool(
                parsed.config.get("username") or parsed.config.get("password")
            ))
            secret_blob = self.encrypt([parsed.config, new_original])
            tags_json = canonical_json(parsed.tags)
            host_changed = parsed.host != row["host"]
            new_host_for_geo = parsed.host

            conflict = db.execute("SELECT id, deleted FROM nodes WHERE fingerprint=? AND id<>?", (new_finger, node_id)).fetchone()
            if conflict is not None:
                if conflict["deleted"] is not None:
                    raise LookupError("已存在相同地址与配置的已移出节点，请先在「设置 → 任务与限制」中恢复或彻底清除")
                raise LookupError("已存在相同地址与配置的节点")

            if endpoint_changed:
                if db.execute("SELECT 1 FROM gist_active WHERE node_id=? LIMIT 1", (node_id,)).fetchone():
                    raise LookupError("节点仍在 Gist 保护中，请新增节点或先更新发布清单再修改连接信息")
                # Invalidate old-endpoint verdicts & recommendations so untested edits never inherit stale passed metrics.
                db.execute("DELETE FROM recommendations WHERE node_id=?", (node_id,))
                db.execute(
                    """UPDATE nodes
                       SET fingerprint=?, name=?, host=?, port=?, transport=?, secret=?, notes=?, tags=?, has_auth=?,
                           latest_id=NULL, quality_address=NULL, fail_streak=0, last_fail_counted=NULL,
                           cooldown_until=NULL, lifecycle='active',
                           enabled=CASE WHEN disabled_by='quarantine' THEN 1 ELSE enabled END,
                           disabled_by=CASE WHEN disabled_by='quarantine' THEN NULL ELSE disabled_by END
                       WHERE id=? AND deleted IS NULL""",
                    (new_finger, parsed.name, parsed.host, parsed.port, parsed.transport,
                     secret_blob, parsed.notes, tags_json, has_auth, node_id),
                )
                db.execute("DELETE FROM results WHERE node_id=?", (node_id,))
            else:
                db.execute(
                    """UPDATE nodes
                       SET fingerprint=?, name=?, host=?, port=?, transport=?, secret=?, notes=?, tags=?, has_auth=?
                       WHERE id=? AND deleted IS NULL""",
                    (new_finger, parsed.name, parsed.host, parsed.port, parsed.transport,
                     secret_blob, parsed.notes, tags_json, has_auth, node_id),
                )
            audit_fields = sorted(k for k in fields if k not in {"auth_password", "config"})
            if "config" in fields or "auth_password" in fields or "auth_username" in fields or fields.get("clear_auth"):
                audit_fields.append("credentials_or_config")
            self.audit(db, "node_update", {"id": node_id, "fields": sorted(set(audit_fields)), "endpoint_changed": endpoint_changed})
        if host_changed and new_host_for_geo:
            self._backfill_offline_locations([new_host_for_geo])
        return True

    def node_action(self, ids: list[int], action: str, tags: list[str], notes: str | None = None, *,
                    tag_mode: str = "add", clear_notes: bool = False) -> int:
        selector = "id IN (SELECT value FROM json_each(?)) AND deleted IS NULL"
        selected = canonical_json(ids)
        if action == "metadata" and tag_mode not in {"add", "remove", "replace"}:
            raise ValueError("不支持的标签操作模式")
        if action == "delete":
            with self.connect() as db:
                has_targets = bool(db.execute(f"SELECT 1 FROM nodes WHERE {selector} LIMIT 1", (selected,)).fetchone())
            if not has_targets:
                with self.connect(write=True) as db:
                    self.audit(db, action, {"changed": 0, "ids": ids})
                return 0
            self.backup()
        with self.connect(write=True) as db:
            if action == "delete":
                count = db.execute(f"UPDATE nodes SET deleted=?,enabled=0 WHERE {selector}", (now(), selected)).rowcount
                db.execute("UPDATE node_sources SET present=0 WHERE node_id IN (SELECT value FROM json_each(?))", (selected,))
                db.execute("DELETE FROM gist_active WHERE node_id IN (SELECT value FROM json_each(?))", (selected,))
            elif action == "enable":
                count = db.execute(
                    f"""UPDATE nodes SET enabled=1,disabled_by=NULL,fail_streak=0,last_fail_counted=NULL,
                        cooldown_until=NULL,lifecycle='active' WHERE {selector}""",
                    (selected,),
                ).rowcount
            elif action == "disable":
                count = db.execute(f"UPDATE nodes SET enabled=0,disabled_by='manual' WHERE {selector}", (selected,)).rowcount
            elif action == "metadata":
                rows = db.execute(f"SELECT id,tags FROM nodes WHERE {selector}", (selected,)).fetchall()
                cleaned_new = [str(t).strip()[:60] for t in tags if str(t).strip()]
                unique_new = list(dict.fromkeys(cleaned_new))
                remove_set = set(unique_new)
                effective_notes = "" if clear_notes else notes
                for row in rows:
                    existing = list(dict.fromkeys(json.loads(row["tags"]) if row["tags"] else []))
                    if tag_mode == "remove":
                        merged = sorted(t for t in existing if t not in remove_set)
                    elif tag_mode == "replace":
                        merged = sorted(unique_new[:30])
                    else:
                        seen = set(existing)
                        added = [tag for tag in unique_new if tag not in seen]
                        merged = sorted([*existing, *added[:max(0, 30 - len(existing))]])
                    db.execute("UPDATE nodes SET tags=?,notes=COALESCE(?,notes) WHERE id=?",
                               (canonical_json(merged), effective_notes, row["id"]))
                count = len(rows)
            else:
                raise ValueError("不支持此节点操作")
            self.audit(db, action, {"changed": count, "ids": ids})
        return count

    def node_detail(self, node_id: int, since: str | None = None, until: str | None = None,
                    limit: int = 100) -> dict[str, Any] | None:
        """Read the node, verdicts and quality data at one point in time."""
        from .quality import quality_profile

        with self.connect() as db:
            db.execute("BEGIN")
            rows = self.list_nodes({"ids": [node_id]}, 1, connection=db)["items"]
            if not rows:
                return None
            item = rows[0]
            item["history"] = self.history(node_id, since, until, limit, connection=db)
            address = self.node_address(node_id, item["host"], connection=db)
            item["quality_ip"] = address
            item["quality_history"] = self.quality(address, connection=db) if address else []
            profile = self.quality_profile_rows(address, connection=db) if address and item["quality_history"] else []
        item["quality"] = quality_profile(profile) if profile else None
        return item

    def history(self, node_id: int, since: str | None = None, until: str | None = None, limit: int = 100,
                *, connection: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with nullcontext(connection) if connection is not None else self.connect() as db:
            rows = db.execute("""SELECT r.*,t.state AS task_state FROM results r JOIN tasks t ON t.id=r.task_id
                                 WHERE r.node_id=? AND (? IS NULL OR r.tested>=?) AND (? IS NULL OR r.tested<?)
                                 ORDER BY r.id DESC LIMIT ?""", (node_id, since, since, until, until, limit))
            return [unpack(row, "data") for row in rows]

    def node_address(self, node_id: int, host: str, *, connection: sqlite3.Connection | None = None) -> str | None:
        try:
            return ipaddress.ip_address(host).compressed
        except ValueError:
            pass
        with nullcontext(connection) if connection is not None else self.connect() as db:
            row = db.execute("""SELECT COALESCE(n.quality_address,r.endpoint_ip) FROM nodes n
                                LEFT JOIN results r ON r.id=n.latest_id WHERE n.id=? AND n.host=? AND n.deleted IS NULL""",
                             (node_id, host)).fetchone()
            return row[0] if row else None

    def save_quality_address(self, node_id: int, address: str) -> None:
        with self.connect(write=True, invalidate="nodes") as db:
            db.execute("UPDATE nodes SET quality_address=? WHERE id=? AND deleted IS NULL AND quality_address IS NOT ?",
                       (address, node_id, address))

    def save_resolved_addresses(self, resolved: dict[int, tuple[str, str]]) -> set[int]:
        """Apply DNS results only to active nodes that still have the requested host."""
        if not resolved:
            return set()
        with self.connect(write=True, invalidate="nodes") as db:
            rows = db.execute("""SELECT id,host,quality_address FROM nodes WHERE deleted IS NULL
                                 AND id IN (SELECT value FROM json_each(?))""", (canonical_json(list(resolved)),))
            matched: set[int] = set()
            changes = []
            for ident, host, previous in rows:
                expected, address = resolved[ident]
                if host == expected:
                    matched.add(ident)
                    if previous != address:
                        changes.append((address, ident))
            db.executemany("UPDATE nodes SET quality_address=? WHERE id=?", changes)
            return matched

    def add_source(self, name: str, kind: str, fmt: str, content: str, cap: int, *, enabled: bool = True) -> int:
        return self.add_sources([(name, kind, fmt, content, cap, enabled)])[0]

    def add_sources(self, sources: list[tuple[str, str, str, str, int, bool]]) -> list[int]:
        with self.connect(write=True) as db:
            rows = []
            for name, kind, fmt, content, cap, enabled in sources:
                stripped = content.strip()
                is_remote = kind != "official" and stripped.startswith(("https://", "http://")) and "\n" not in stripped
                stored_content = stripped if is_remote else content
                rows.append(db.execute(
                    "INSERT INTO sources(name,kind,format,input,max_candidates,enabled,remote) VALUES(?,?,?,?,?,?,?)",
                    (name, kind, fmt, self.encrypt(stored_content), cap, enabled, is_remote),
                ).lastrowid)
            return rows

    def list_sources(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [unpack(row, "report") for row in db.execute("""SELECT id,name,kind,format,max_candidates,enabled,
                       refreshed,status,report,remote,(SELECT count(*) FROM node_sources ns JOIN nodes n ON n.id=ns.node_id
                         WHERE ns.source_id=s.id AND ns.present=1 AND n.deleted IS NULL) AS node_count
                       FROM sources s ORDER BY id""")]

    def get_source(self, ident: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM sources WHERE id=?", (ident,)).fetchone()
        data = unpack(row, "report", "snapshot")
        if data:
            data["input"] = self.decrypt(data["input"])
        return data

    @staticmethod
    def _redact_preview_text(raw_input: str) -> str:
        secret_keys = {
            "password", "passwd", "pwd", "secret", "token", "username",
            "user", "auth", "authorization", "api_key", "apikey", "credential", "credentials",
        }
        uri_re = re.compile(r"(?i)\b((?:turns?|stun|https?):(?://)?)[^\s/\"',@]+@")
        kv_re = re.compile(
            r'(?im)(["\']?(?:password|passwd|pwd|secret|token|username|auth|authorization|api_key|apikey)["\']?\s*[:=]\s*)'
            r'(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,}\]]+)'
        )

        def _walk(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {
                    k: ("***" if str(k).strip().lower() in secret_keys else _walk(v))
                    for k, v in obj.items()
                }
            if isinstance(obj, list):
                return [_walk(v) for v in obj]
            if isinstance(obj, str):
                return kv_re.sub(r'\1"***"', uri_re.sub(r"\1***@", obj))
            return obj

        stripped = raw_input.strip()
        text = raw_input
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
                text = json.dumps(_walk(parsed), ensure_ascii=False)
            except ValueError:
                pass
        redacted = kv_re.sub(r'\1"***"', uri_re.sub(r"\1***@", text))
        return redacted if len(redacted) <= 240 else redacted[:240] + "…"

    def get_source_masked(self, ident: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT id,name,kind,format,input,max_candidates,enabled,refreshed,status,report,remote,
                   (SELECT count(*) FROM node_sources ns JOIN nodes n ON n.id=ns.node_id
                    WHERE ns.source_id=s.id AND ns.present=1 AND n.deleted IS NULL) AS node_count
                   FROM sources s WHERE s.id=?""",
                (ident,),
            ).fetchone()
        if row is None:
            return None
        data = unpack(row, "report")
        raw_input = str(self.decrypt(data.pop("input")) or "")
        if data.get("remote"):
            try:
                parts = urlsplit(raw_input.strip())
                host_part = parts.hostname or ""
                if ":" in host_part:
                    host_part = f"[{host_part}]"
                netloc = f"{host_part}:{parts.port}" if parts.port else host_part
                masked_query = "…" if parts.query else ""
                preview = urlunsplit((parts.scheme, netloc, parts.path, masked_query, ""))
            except ValueError:
                preview = "(远程直链)"
        else:
            preview = self._redact_preview_text(raw_input)
        data["input_preview"] = preview
        data["input_lines"] = len(raw_input.splitlines()) if raw_input else 0
        data["input_chars"] = len(raw_input)
        return data

    def source_status(self, ident: int, status: str, report: dict[str, Any]) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE sources SET refreshed=?,status=?,report=? WHERE id=?", (now(), status, canonical_json(report), ident))

    def source_candidates(self, ident: int, ids: list[int]) -> list[int]:
        with self.connect() as db:
            return [row[0] for row in db.execute("""SELECT n.id FROM nodes n
                LEFT JOIN node_sources ns ON ns.node_id=n.id AND ns.source_id=?
                WHERE n.deleted IS NULL AND COALESCE(ns.eliminated,0)=0
                  AND n.id IN (SELECT value FROM json_each(?)) ORDER BY n.id""", (ident, canonical_json(ids)))]

    def source_action(self, ident: int, enabled: bool | None = None) -> bool:
        with self.connect(write=True) as db:
            if enabled is None:
                changed = db.execute("DELETE FROM sources WHERE id=?", (ident,)).rowcount
            else:
                changed = db.execute("UPDATE sources SET enabled=? WHERE id=?", (enabled, ident)).rowcount
            if changed:
                self.audit(db, "source_change", {"id": ident, "enabled": enabled})
        return bool(changed)

    def source_update(self, ident: int, values: dict[str, Any]) -> bool:
        columns = {"name", "kind", "format", "max_candidates", "enabled"}
        if not values or not values.keys() <= columns:
            raise ValueError("不支持的来源设置")
        assignments = ",".join(f"{key}=?" for key in values)
        with self.connect(write=True) as db:
            count = db.execute(f"UPDATE sources SET {assignments} WHERE id=?", (*values.values(), ident)).rowcount
            if count:
                self.audit(db, "source_update", {"id": ident, "fields": list(values)})
            return bool(count)

    def get_setting(self, key: str, default: Any = None, secret: bool = False) -> Any:
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        value = self.decrypt(row[0]) if secret else json.loads(row[0])
        return self._normalize_app_settings(value) if key == "app" and not secret else value

    def set_settings(self, values: dict[str, Any], secrets: dict[str, str] | None = None) -> None:
        rows = [(key, canonical_json(value)) for key, value in values.items()]
        rows.extend((key, self.encrypt(value)) for key, value in (secrets or {}).items())
        with self.connect(write=True) as db:
            db.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", rows)

    _TASK_PROGRESS = "id,kind,state,created,started,finished,total,done,succeeded,failed"

    def tasks(self, limit: int = 50, *, summary: bool = False, progress_only: bool = False) -> list[dict[str, Any]]:
        with self.connect() as db:
            if progress_only:
                return [dict(row, progress_only=True) for row in db.execute(
                    f"SELECT {self._TASK_PROGRESS} FROM tasks ORDER BY id DESC LIMIT ?", (limit,))]
            report = "NULL AS report" if summary else "report"
            return [unpack(row, "report", "options") for row in db.execute(
                f"SELECT {self._TASK_PROGRESS},options,{report} FROM tasks ORDER BY id DESC LIMIT ?", (limit,))]

    def task_progress(self, ident: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(f"SELECT {self._TASK_PROGRESS} FROM tasks WHERE id=?", (ident,)).fetchone()
            return dict(row, progress_only=True) if row else None

    def task(self, ident: int, *, include_results: bool = True,
             current_results_only: bool = False) -> dict[str, Any] | None:
        with self.connect() as db:
            db.execute("BEGIN")
            # Keep large result arrays out of Python when only event/statistics text was requested.
            fields = "*" if include_results else f"""{self._TASK_PROGRESS},options,
                json_remove(report,'$.results') AS report,
                json_array_length(report,'$.results') AS _results_count"""
            task = unpack(db.execute(f"SELECT {fields} FROM tasks WHERE id=?", (ident,)).fetchone(), "report", "options")
            if task:
                events = db.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 50", (ident,))
                task["events"] = [unpack(row, "data") for row in events]
                count = task.pop("_results_count", None)
                if count is not None and isinstance(task["report"], dict):
                    task["report"].update(results_omitted=True, results_count=count)
                if current_results_only and include_results and task["state"] == "completed" and task["report"]:
                    # The history view stays immutable. Sync consumers need the ids that still
                    # describe the same live endpoint at the instant they fetch this report.
                    current = dict(db.execute(
                        """SELECT r.node_id,r.id FROM results r JOIN nodes n ON n.id=r.node_id AND n.latest_id=r.id
                           WHERE r.task_id=? AND n.deleted IS NULL AND n.disabled_by IS NOT 'manual'""", (ident,)
                    ))
                    counts = {key: task[key] for key in ("succeeded", "failed")}
                    report, counts = self._reconcile_probe_report(task["report"], counts, current)
                    task.update(counts)
                    if report.get("recommendations"):
                        report["recommendations"] = self._valid_recommendations(db, ident, report["recommendations"])
                    task["report"] = report
            return task

    def create_task(self, kind: str, options: dict[str, Any]) -> int:
        with self.connect(write=True, invalidate="none") as db:
            return db.execute("INSERT INTO tasks(kind,state,options,created) VALUES(?,'queued',?,?)", (kind, canonical_json(options), now())).lastrowid

    def task_update(self, ident: int, **values: Any) -> None:
        if not values.keys() <= {"state", "total", "done", "succeeded", "failed", "started", "finished", "report"}:
            raise ValueError("Unknown task field")
        if "report" in values:
            values["report"] = canonical_json(values["report"])
        assignments = ",".join(f"{key}=?" for key in values)
        with self.connect(write=True, invalidate="nodes" if "state" in values else "none") as db:
            db.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*values.values(), ident))

    def task_event(self, ident: int, event: str, data: dict[str, Any]) -> None:
        self.task_events_batch(ident, [(event, data)])

    def task_events_batch(self, ident: int, events: list[tuple[str, dict[str, Any]]]) -> None:
        if not events:
            return
        rows = [(ident, now(), event, canonical_json(data)) for event, data in events]
        with self.connect(write=True, invalidate="none") as db:
            db.executemany("INSERT INTO task_events(task_id,time,event,data) VALUES(?,?,?,?)", rows)

    def record_progress(self, ident: int, snapshot: dict[str, int], event: str, data: dict[str, Any]) -> None:
        """Publish a counter snapshot and its matching event together, or neither."""
        payload = canonical_json(data)
        with self.connect(write=True, invalidate="none") as db:
            db.execute("UPDATE tasks SET total=?,done=?,succeeded=?,failed=? WHERE id=?",
                       (snapshot["total"], snapshot["done"], snapshot["succeeded"], snapshot["failed"], ident))
            db.execute("INSERT INTO task_events(task_id,time,event,data) VALUES(?,?,?,?)", (ident, now(), event, payload))

    def recover_tasks(self) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='interrupted',finished=? WHERE state IN ('queued','running')", (now(),))

    @staticmethod
    def _prepare_result_rows(results: list[tuple[int, int, dict[str, Any]]]) -> tuple[list[tuple[int, int, dict[str, Any], str | None, str | None, str, int, str | None]], set[str]]:
        prepared = []
        endpoint_ips = set()
        for node_id, task_id, result in results:
            data = result["data"]
            samples = [*data.get("samples", []), *data.get("trials", [])]
            observed = next((sample for sample in samples if sample.get("resolved_ip") and sample.get("success") and sample.get("cdn_colo")), None)
            attempts = data.get("trials") or samples
            best = observed or next((sample for sample in samples if sample.get("resolved_ip") and sample.get("success")), None)
            endpoint_ip = best["resolved_ip"] if best else next((sample["resolved_ip"] for sample in attempts if sample.get("resolved_ip")), None)
            edge_location = None
            if observed and result.get("status") == "passed" and result.get("level") == "http":
                colo = str(observed["cdn_colo"]).strip().upper()
                country, city = EDGE_CITIES.get(colo, (None, None))
                edge_location = canonical_json({"country": country, "region": None, "city": city,
                                                "provider": "cloudflare", "colo": colo})
            proxy_suspected = int(result_has_suspected_tun(data))
            target = data.get("target") if isinstance(data, dict) else None
            raw_relay_mode = target.get("relay_mode") if isinstance(target, dict) else None
            relay_mode = raw_relay_mode if isinstance(raw_relay_mode, str) and raw_relay_mode else None
            prepared.append((node_id, task_id, result, endpoint_ip, edge_location, canonical_json(data), proxy_suspected, relay_mode))
            if endpoint_ip:
                endpoint_ips.add(endpoint_ip)
        return prepared, endpoint_ips

    @staticmethod
    def _insert_prepared_results(
        db: sqlite3.Connection,
        prepared: list[tuple[int, int, dict[str, Any], str | None, str | None, str, int, str | None]],
    ) -> list[int | None]:
        batch_node_ids = sorted({entry[0] for entry in prepared})
        if not batch_node_ids:
            return []
        ids_json = canonical_json(batch_node_ids)
        fingerprints = dict(db.execute(
            "SELECT id,fingerprint FROM nodes WHERE deleted IS NULL AND id IN (SELECT value FROM json_each(?))",
            (ids_json,),
        ))
        stamp = now()
        identifiers: list[int | None] = []
        conflicts: list[tuple[int, int, int]] = []
        for node_id, task_id, result, endpoint_ip, edge_location, data_json, proxy_suspected, relay_mode in prepared:
            # A user can replace an endpoint or its credentials while the probe is in flight.
            # Test the original identity inside the same transaction as the result insert.
            expected = result.get("_node_fingerprint")
            if node_id not in fingerprints or (expected is not None and expected != fingerprints[node_id]):
                identifiers.append(None)
                continue
            row = db.execute(
                """INSERT INTO results(node_id,task_id,scope,level,status,latency,speed,success_rate,jitter,score,data,tested,endpoint_ip,edge_location,proxy_suspected,relay_mode)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(task_id,node_id) DO NOTHING""",
                (node_id, task_id, result.get("scope"), result.get("level"), result.get("status"),
                 result.get("latency"), result.get("speed"), result.get("success_rate"), result.get("jitter"),
                 result.get("score"), data_json, stamp, endpoint_ip, edge_location, proxy_suspected, relay_mode),
            )
            if row.rowcount:
                identifiers.append(row.lastrowid)
            else:
                conflicts.append((len(identifiers), task_id, node_id))
                identifiers.append(None)
        if conflicts:
            # Usually every insert is new. On retries recover only the exact conflicting pairs.
            for position, ident in db.execute(
                """SELECT json_extract(c.value,'$[0]'),r.id FROM json_each(?) c JOIN results r
                   ON r.task_id=json_extract(c.value,'$[1]') AND r.node_id=json_extract(c.value,'$[2]')""",
                (canonical_json(conflicts),),
            ):
                identifiers[position] = ident
        return identifiers

    def save_results_batch(self, results: list[tuple[int, int, dict[str, Any]]]) -> list[int | None]:
        if not results:
            return []
        prepared, endpoint_ips = self._prepare_result_rows(results)
        with self.connect(write=True, invalidate="nodes") as db:
            identifiers = self._insert_prepared_results(db, prepared)
        if endpoint_ips:
            self._backfill_offline_locations(sorted(endpoint_ips))
        return identifiers

    def commit_probe_batch(
        self,
        task_id: int,
        results: list[dict[str, Any]],
        progress_base: dict[str, int],
    ) -> tuple[list[int | None], dict[str, int], list[str]]:
        """Persist a probe batch's results, task progress, and progress events in one SQLite transaction."""
        if not results:
            return [], dict(progress_base), []
        prepared, endpoint_ips = self._prepare_result_rows(
            [(result["node_id"], task_id, result) for result in results]
        )
        with self.connect(write=True, invalidate="nodes") as db:
            identifiers = self._insert_prepared_results(db, prepared)
            snapshot = dict(progress_base)
            stamp = now()
            event_rows: list[tuple[int, str, str, str]] = []
            for result, result_id in zip(results, identifiers, strict=True):
                snapshot["done"] += 1
                if result_id is None:
                    snapshot["failed"] += 1
                else:
                    passed = result["status"] == "passed"
                    snapshot["succeeded" if passed else "failed"] += 1
                    event_rows.extend((task_id, stamp, name, canonical_json(data))
                                      for name, data in result.get("_node_events", ()))
                    event_rows.append((
                        task_id,
                        stamp,
                        "progress",
                        canonical_json({
                            "node_id": result["node_id"],
                            "node": result["node_name"],
                            "status": result["status"],
                            "latency": result.get("latency"),
                            "score": result.get("score"),
                            "level": result.get("level"),
                            "done": snapshot["done"],
                            "total": snapshot["total"],
                        }),
                    ))
            db.execute(
                "UPDATE tasks SET total=?, done=?, succeeded=?, failed=? WHERE id=?",
                (snapshot["total"], snapshot["done"], snapshot["succeeded"], snapshot["failed"], task_id),
            )
            if event_rows:
                db.executemany("INSERT INTO task_events(task_id,time,event,data) VALUES(?,?,?,?)", event_rows)
        return identifiers, snapshot, sorted(endpoint_ips)

    def save_result(self, node_id: int, task_id: int, result: dict[str, Any]) -> int:
        return self.save_results_batch([(node_id, task_id, result)])[0]

    def comparison_inputs(self, scope: str, node_ids: list[int], task_id: int | None):
        """Read the baseline, existing ranks and live result identities from one WAL snapshot."""
        with self.connect() as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT r.id,r.task_id,r.node_id,r.status,r.latency,r.speed,r.success_rate,r.jitter,r.score,
                                        n.name AS node_name,
                                        n.deleted IS NULL AND n.enabled=1 AND n.latest_id=r.id AS eligible
                                  FROM results r JOIN nodes n ON n.id=r.node_id
                                  WHERE r.scope=? AND r.id IN (
                                    SELECT MAX(prior.id) FROM results prior JOIN tasks task ON task.id=prior.task_id
                                    WHERE prior.scope=? AND task.state='completed' GROUP BY prior.node_id)
                                  ORDER BY r.node_id""", (scope, scope))
            baseline = {row["node_id"]: dict(row) for row in rows}
            ranks = dict(db.execute("SELECT node_id,ranking FROM recommendations WHERE scope=?", (scope,)))
            current = {nid: (latest, own) for nid, latest, own in db.execute(
                """SELECT n.id,n.latest_id,r.id FROM nodes n
                   LEFT JOIN results r ON r.node_id=n.id AND r.task_id=? AND r.scope=?
                   WHERE n.id IN (SELECT value FROM json_each(?)) AND n.deleted IS NULL
                     AND (n.enabled=1 OR n.disabled_by='quarantine')""", (task_id, scope, canonical_json(node_ids))
            )}
            return baseline, ranks, current

    def recommendation_ranks(self, scope: str) -> dict[int, int]:
        with self.connect() as db:
            return dict(db.execute("SELECT node_id,ranking FROM recommendations WHERE scope=?", (scope,)))

    def stale_candidates(self, scope: str, failures: list[int], days: int) -> list[int]:
        if not failures:
            return []
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="milliseconds")
        with self.connect() as db:
            rows = db.execute("""SELECT DISTINCT r.node_id, r.data
                FROM results r JOIN tasks t ON t.id=r.task_id
                WHERE r.node_id IN (SELECT value FROM json_each(?)) AND r.scope=?
                    AND r.status='failed' AND t.state='completed' AND r.tested<=?
                    AND NOT EXISTS (SELECT 1 FROM results newer JOIN tasks tn ON tn.id=newer.task_id
                        WHERE newer.node_id=r.node_id AND newer.scope=r.scope AND newer.id>r.id
                              AND newer.status!='failed' AND tn.state='completed')
                ORDER BY r.node_id""", (canonical_json(failures), scope, cutoff)).fetchall()
        eligible: list[int] = []
        seen: set[int] = set()
        for row in rows:
            nid = row["node_id"]
            if nid in seen:
                continue
            try:
                data = json.loads(row["data"]) if row["data"] else {}
            except (TypeError, json.JSONDecodeError):
                data = {}
            tier, _ = classify_failure_tier("failed", data)
            if tier != "env":
                seen.add(nid)
                eligible.append(nid)
        return eligible

    @staticmethod
    def _reconcile_probe_report(report: dict[str, Any], progress: dict[str, int] | None,
                                owned: dict[int, int]) -> tuple[dict[str, Any], dict[str, int] | None]:
        """An edit between a batch commit and task completion invalidates the old observation."""
        results = report.get("results", [])
        replaced = {}
        lost_passes = 0
        for index, result in enumerate(results):
            rid = result.get("result_id")
            if rid is None or owned.get(result.get("node_id")) == rid:
                continue
            lost_passes += int(result.get("status") == "passed")
            replaced[index] = {**result, "status": "skipped", "failure": "node_changed", "result_id": None,
                               "score": None, "speed": None, "latency": None, "jitter": None, "success_rate": None,
                               "proxy_suspected": False}
            replaced[index].pop("comparison", None)
        if replaced:
            report = {**report, "results": [replaced.get(i, r) for i, r in enumerate(results)]}
            if progress is not None and lost_passes:
                lost_passes = min(lost_passes, progress.get("succeeded", 0))
                progress = {**progress, "succeeded": progress.get("succeeded", 0) - lost_passes,
                            "failed": progress.get("failed", 0) + lost_passes}
        return report, progress

    @staticmethod
    def _valid_recommendations(db: sqlite3.Connection, ident: int, proposed: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Endpoint edits can free even the highest result id. Recheck the exact owner
        # after latest_id and lifecycle changes, under the same BEGIN IMMEDIATE.
        valid = set()
        if proposed:
            valid = {tuple(row) for row in db.execute(
                """SELECT r.task_id,r.node_id,r.scope,r.id FROM results r
                   JOIN nodes n ON n.id=r.node_id AND n.latest_id=r.id
                   JOIN tasks t ON t.id=r.task_id
                   WHERE r.id IN (SELECT value FROM json_each(?)) AND r.status='passed'
                     AND n.deleted IS NULL AND n.enabled=1 AND (r.task_id=? OR (r.task_id<? AND t.state='completed'))""",
                (canonical_json([r.get("result_id") for r in proposed]), ident, ident),
            )}
        return [r for r in proposed if (r.get("task_id", ident), r["node_id"], r["scope"], r.get("result_id")) in valid]

    def _apply_recommendations(self, db: sqlite3.Connection, ident: int, report: dict[str, Any]) -> dict[str, Any]:
        proposed = report.get("recommendations", [])
        scopes = report.get("recommendation_scopes", [])
        if not proposed and not scopes:
            return report
        accepted = self._valid_recommendations(db, ident, proposed)
        rejected_scopes = {r["scope"] for r in proposed} - {r["scope"] for r in accepted}
        updated = []
        for scope in scopes:
            # Losing every candidate to an edit is different from an intentionally empty threshold result.
            if scope in rejected_scopes:
                continue
            max_id = db.execute(
                """SELECT CASE WHEN SUM(r.status='passed')>0 THEN MAX(r.id) END
                   FROM results r JOIN nodes n ON n.id=r.node_id AND n.latest_id=r.id
                   WHERE r.task_id=? AND r.scope=? AND n.deleted IS NULL AND n.enabled=1""", (ident, scope),
            ).fetchone()[0]
            if max_id is None:
                continue
            updated.append(scope)
            db.execute(
                """DELETE FROM recommendations WHERE scope=? AND result_id<=?
                   AND NOT EXISTS (SELECT 1 FROM results r WHERE r.id=recommendations.result_id AND r.task_id>?)""",
                (scope, max_id, ident),
            )
        # A valid baseline cannot authorize a rerank by itself. The last pass from
        # this round may have disappeared after comparison but before this transaction.
        applied = set(updated)
        accepted = [r for r in accepted if r["scope"] in applied]
        db.executemany(
            """INSERT INTO recommendations(scope,node_id,result_id,ranking) VALUES(:scope,:node_id,:result_id,:rank)
               ON CONFLICT(scope,node_id) DO UPDATE SET result_id=excluded.result_id,ranking=excluded.ranking
               WHERE excluded.result_id>=recommendations.result_id""", accepted,
        )
        if len(accepted) != len(proposed) or updated != scopes:
            report = {**report, "recommendations": accepted, "recommendation_scopes": updated}
            if "comparison" in report:
                kept = {(r["scope"], r["node_id"]) for r in accepted}
                groups = []
                for group in report["comparison"]:
                    scope = group["scope"]
                    if scope in applied:
                        changes = [change for change in group.get("rank_changes", [])
                                   if change.get("rank") is None or (scope, change["node_id"]) in kept]
                        group = dict(group, rank_changes=changes)
                    elif scope in scopes:
                        existing = db.execute("SELECT 1 FROM recommendations WHERE scope=? LIMIT 1", (scope,)).fetchone()
                        group = dict(group, rank_changes=[], recommendations_kept=existing is not None)
                    groups.append(group)
                report["comparison"] = groups
        return report

    def finish_task(self, ident: int, state: str, report: dict[str, Any],
                    updates: list[dict[str, Any]] | None = None, *,
                    progress: dict[str, int] | None = None) -> None:
        with self.connect(write=True, invalidate="nodes") as db:
            if state == "completed":
                report, progress = self._apply_task_results(db, ident, report, updates, progress)
            if progress is not None:
                db.execute(
                    "UPDATE tasks SET state=?,finished=?,report=?,total=?,done=?,succeeded=?,failed=? WHERE id=?",
                    (state, now(), canonical_json(report),
                     int(progress.get("total", 0)), int(progress.get("done", 0)),
                     int(progress.get("succeeded", 0)), int(progress.get("failed", 0)), ident),
                )
            else:
                db.execute("UPDATE tasks SET state=?,finished=?,report=? WHERE id=?", (state, now(), canonical_json(report), ident))
            scopes = report.get("recommendation_scopes", [])
            self.audit(db, "task_finish", {"id": ident, "state": state, "comparison_groups": len(report.get("comparison", [])),
                                          "updated_recommendation_scopes": scopes})

    def _apply_task_results(self, db: sqlite3.Connection, ident: int, report: dict[str, Any],
                            updates: list[dict[str, Any]] | None, progress: dict[str, int] | None
                            ) -> tuple[dict[str, Any], dict[str, int] | None]:
        rows = db.execute(
            """SELECT r.node_id, r.id AS result_id, n.latest_id FROM results r JOIN nodes n ON n.id=r.node_id
               WHERE r.task_id=? AND n.deleted IS NULL""", (ident,)
        ).fetchall()
        if report.get("results"):
            report, progress = self._reconcile_probe_report(
                report, progress, {row["node_id"]: row["result_id"] for row in rows}
            )
        fresh_rows = [row for row in rows if row["latest_id"] is None or row["result_id"] > row["latest_id"]]
        fresh_ids = canonical_json([row["result_id"] for row in fresh_rows])
        fresh_node_ids = {row["node_id"] for row in fresh_rows}
        db.execute("""UPDATE nodes SET latest_id=(SELECT r.id FROM results r WHERE r.task_id=? AND r.node_id=nodes.id),
                      quality_address=COALESCE((
                          SELECT CASE
                              WHEN r.endpoint_ip LIKE '198.18.%' OR r.endpoint_ip LIKE '198.19.%' THEN NULL
                              ELSE r.endpoint_ip
                          END
                          FROM results r WHERE r.task_id=? AND r.node_id=nodes.id
                      ),quality_address)
                      WHERE id IN (SELECT node_id FROM results WHERE id IN (SELECT value FROM json_each(?)))""",
                   (ident, ident, fresh_ids))
        # Scheme A lifecycle update: 3-tier error weights + 1h dedup + exponential cooldown + soft quarantine
        cfg = self._settings(db)
        finished_dt = datetime.now(UTC)
        finished_iso = finished_dt.isoformat(timespec="milliseconds")
        # Most passes are already active. Do not copy their sample JSON into Python
        # or rewrite unchanged rows. A manual pause or a retained exclusion still wins.
        db.execute("""UPDATE nodes SET fail_streak=0,last_fail_counted=NULL,cooldown_until=NULL,
                     lifecycle='active',enabled=CASE WHEN disabled_by='retain' THEN 0
                       WHEN lifecycle IN ('cooldown','quarantined') THEN 1 ELSE enabled END,
                     disabled_by=CASE WHEN disabled_by='retain' THEN 'retain' ELSE NULL END
                     WHERE deleted IS NULL AND disabled_by IS NOT 'manual'
                       AND (fail_streak<>0 OR last_fail_counted IS NOT NULL OR cooldown_until IS NOT NULL
                            OR lifecycle<>'active' OR disabled_by IS NOT NULL)
                       AND id IN (SELECT node_id FROM results WHERE status='passed'
                                  AND id IN (SELECT value FROM json_each(?)))""", (fresh_ids,))
        lifecycle_rows = db.execute(
            """SELECT r.node_id, r.status, r.data, n.fail_streak, n.last_fail_counted, n.lifecycle, n.disabled_by
               FROM results r JOIN nodes n ON n.id=r.node_id
               WHERE r.id IN (SELECT value FROM json_each(?)) AND r.status IN ('failed','partial')
               AND n.deleted IS NULL AND n.disabled_by IS NOT 'manual'""",
            (fresh_ids,),
        ).fetchall()
        quarantined_ids: list[int] = []
        for row in lifecycle_rows:
            status = row["status"]
            try:
                rdata = json.loads(row["data"]) if row["data"] else {}
            except (TypeError, json.JSONDecodeError):
                rdata = {}
            _, weight = classify_failure_tier(status, rdata)
            if weight <= 0:
                continue
            prev_ts = row["last_fail_counted"]
            if prev_ts:
                try:
                    prev_dt = datetime.fromisoformat(prev_ts)
                    if prev_dt.tzinfo is None:
                        prev_dt = prev_dt.replace(tzinfo=UTC)
                    if timedelta(0) <= (finished_dt - prev_dt) < timedelta(hours=1):
                        continue
                except (ValueError, TypeError):
                    pass
            new_streak = int(row["fail_streak"] or 0) + weight
            if new_streak >= cfg.fail_quarantine_threshold or row["lifecycle"] == "quarantined":
                db.execute(
                    """UPDATE nodes SET fail_streak=?,last_fail_counted=?,
                       cooldown_until=NULL,lifecycle='quarantined',enabled=0,disabled_by=? WHERE id=?""",
                    (new_streak, finished_iso, "retain" if row["disabled_by"] == "retain" else "quarantine", row["node_id"]),
                )
                if row["lifecycle"] != "quarantined":
                    quarantined_ids.append(row["node_id"])
            elif new_streak >= cfg.fail_cooldown_threshold:
                step = new_streak - cfg.fail_cooldown_threshold
                mult = (1, 2, 6)[min(step, 2)]
                cd_until = (finished_dt + timedelta(hours=cfg.cooldown_base_hours * mult)).isoformat(timespec="milliseconds")
                db.execute(
                    """UPDATE nodes SET fail_streak=?,last_fail_counted=?,
                       cooldown_until=?,lifecycle='cooldown' WHERE id=?""",
                    (new_streak, finished_iso, cd_until, row["node_id"]),
                )
            else:
                db.execute(
                    """UPDATE nodes SET fail_streak=?,last_fail_counted=?,
                       cooldown_until=NULL,lifecycle='active' WHERE id=?""",
                    (new_streak, finished_iso, row["node_id"]),
                )
        if quarantined_ids:
            self.audit(db, "auto_quarantine", {"task": ident, "ids": quarantined_ids})
        for update in updates or ():
            source = update["source"]
            db.execute("""UPDATE node_sources SET eliminated=1
                           WHERE source_id=? AND node_id IN (SELECT value FROM json_each(?))
                           AND EXISTS(SELECT 1 FROM sources WHERE id=? AND enabled=1)""",
                       (source, canonical_json(update["dropped"]), source))
            db.execute("""UPDATE node_sources SET present=(eliminated=0 AND node_id IN (SELECT value FROM json_each(?))
                           AND EXISTS(SELECT 1 FROM nodes n WHERE n.id=node_sources.node_id AND n.deleted IS NULL))
                           WHERE source_id=? AND EXISTS(SELECT 1 FROM sources WHERE id=? AND enabled=1)""",
                       (canonical_json(update["retained"]), source, source))
            db.execute("UPDATE sources SET snapshot=? WHERE id=? AND enabled=1",
                       (canonical_json(update["snapshot"]), source))
        if auto_disabled := [nid for nid in report.get("auto_disabled", []) if nid in fresh_node_ids]:
            db.execute("UPDATE nodes SET enabled=0,disabled_by='archive' WHERE deleted IS NULL AND enabled=1 AND id IN (SELECT value FROM json_each(?))",
                       (canonical_json(auto_disabled),))
            self.audit(db, "auto_disable", {"task": ident, "ids": auto_disabled})
        return self._apply_recommendations(db, ident, report), progress

    def summary(self) -> dict[str, Any]:
        with self.connect() as db:
            db.execute("BEGIN")
            # Visit the active rows in id order to avoid a second random pass for each protocol.
            rows = db.execute(f"""SELECT n.protocol,r.status,count(*) count,avg(r.latency) latency,
                          sum(CASE WHEN r.score>=80 AND r.status='passed' THEN 1 ELSE 0 END) high_quality,
                          max(r.tested) tested,
                          sum(CASE WHEN n.enabled=1 AND q.score>=80 THEN 1 ELSE 0 END) high_ip_quality,
                          sum(CASE WHEN n.protocol='cdn' AND r.status='passed' AND r.proxy_suspected=1 THEN 1 ELSE 0 END) suspected_tun
                          FROM nodes n INDEXED BY nodes_active_id LEFT JOIN results r ON r.id=n.latest_id
                          LEFT JOIN ip_quality_scores q ON q.ip={QUALITY_IP}
                          WHERE n.deleted IS NULL GROUP BY n.protocol,r.status""").fetchall()
            tasks = [dict(row) for row in db.execute("SELECT state,count(*) count FROM tasks GROUP BY state")]
            cfg = self._settings(db)
        groups = []
        high_ip_quality = 0
        suspected_tun = 0
        for row in rows:
            item = dict(row)
            high_ip_quality += int(item.pop("high_ip_quality") or 0)
            suspected_tun += int(item.pop("suspected_tun") or 0)
            groups.append(item)
        return {
            "groups": groups,
            "tasks": tasks,
            "high_ip_quality": high_ip_quality,
            "network_status": {
                "proxy_env": False,
                "quality_proxy_configured": bool(cfg.quality_proxy_url),
                "cdn_direct_probe": cfg.cdn_direct_probe,
                "latency_metric": cfg.latency_metric,
                "suspected_tun_count": suspected_tun,
            },
        }

    def quality(self, ip: str, limit: int = 30, *, connection: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with nullcontext(connection) if connection is not None else self.connect() as db:
            rows = db.execute("SELECT * FROM quality_checks WHERE ip=? ORDER BY id DESC LIMIT ?", (ip, limit))
            return [unpack(row, "data", "raw") for row in rows]

    def quality_profile_rows(self, ip: str, *, connection: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with nullcontext(connection) if connection is not None else self.connect() as db:
            rows = db.execute(f"""SELECT id,ip,provider,checked,status,data FROM quality_checks WHERE id IN (
                SELECT MAX(id) FROM quality_checks WHERE ip=? GROUP BY provider
                UNION SELECT MAX(id) FROM quality_checks WHERE ip=? AND status='passed' GROUP BY provider
                UNION SELECT MAX(id) FROM quality_checks WHERE ip=? AND status='passed' AND {VALID_COUNTRY} GROUP BY provider
                ) ORDER BY id DESC""", (ip, ip, ip))
            return [unpack(row, "data") for row in rows]

    def save_quality(self, ip: str, provider: str, status: str, data: dict[str, Any], raw: dict[str, Any]) -> None:
        with self.connect(write=True, invalidate="nodes") as db:
            db.execute("INSERT INTO quality_checks(ip,provider,checked,status,data,raw) VALUES(?,?,?,?,?,?)",
                       (ip, provider, now(), status, canonical_json(data), canonical_json(raw)))
            self.update_quality_score(db, ip)
            self.update_network_type(db, ip)
            self.update_location(db, ip)

    def clear_offline_quality(self, ip: str) -> int:
        """Remove stale offline MMDB rows for an IP dropped from an updated database."""
        with self.connect(write=True) as db:
            deleted = db.execute("DELETE FROM quality_checks WHERE ip=? AND provider='offline'", (ip,)).rowcount
            if deleted:
                self.update_quality_score(db, ip)
                self.update_network_type(db, ip)
                self.update_location(db, ip)
            return deleted

    @staticmethod
    def update_location(db: sqlite3.Connection, ip: str) -> None:
        row = db.execute(f"""SELECT g.provider,
            upper(trim(json_extract(g.data,'$.country'))) AS country_code,
            json_extract(g.data,'$.region') AS region,
            json_extract(g.data,'$.city') AS city,
            json_object('provider',g.provider,
                'country',upper(trim(json_extract(g.data,'$.country'))),
                'region',json_extract(g.data,'$.region'),
                'city',json_extract(g.data,'$.city')) AS location_json
            FROM quality_checks g
            WHERE g.ip=? AND g.status='passed' AND {VALID_COUNTRY}
              AND g.id=(SELECT MAX(v.id) FROM quality_checks v
                        WHERE v.ip=g.ip AND v.provider=g.provider AND v.status='passed' AND {VALID_COUNTRY})
            ORDER BY CASE g.provider WHEN 'offline' THEN 0 WHEN 'dbip' THEN 1 WHEN 'ipinfo' THEN 2
              WHEN 'ipapi' THEN 3 WHEN 'ipwhois' THEN 4 WHEN 'abuseipdb' THEN 5 ELSE 6 END,
              (json_extract(g.data,'$.region') IS NOT NULL)+(json_extract(g.data,'$.city') IS NOT NULL) DESC,
              g.id DESC LIMIT 1""", (ip,)).fetchone()
        if row is None:
            db.execute("DELETE FROM ip_locations WHERE ip=?", (ip,))
        else:
            db.execute(
                """INSERT INTO ip_locations(ip,provider,country_code,region,city,location_json)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(ip) DO UPDATE SET
                       provider=excluded.provider,country_code=excluded.country_code,
                       region=excluded.region,city=excluded.city,
                       location_json=excluded.location_json""",
                (ip, row["provider"], row["country_code"], row["region"], row["city"], row["location_json"]),
            )

    @staticmethod
    def update_network_type(db: sqlite3.Connection, ip: str) -> None:
        rows = db.execute("""SELECT data,status FROM quality_checks WHERE id IN (
            SELECT MAX(id) FROM quality_checks WHERE ip=? AND status='passed' GROUP BY provider)""", (ip,))
        kind = classify_ip([unpack(row, "data") for row in rows])
        if kind:
            db.execute("INSERT INTO ip_network_types VALUES(?,?) ON CONFLICT(ip) DO UPDATE SET type=excluded.type", (ip, kind))
        else:
            db.execute("DELETE FROM ip_network_types WHERE ip=?", (ip,))

    @staticmethod
    def update_quality_score(db: sqlite3.Connection, ip: str) -> None:
        from .quality import quality_profile

        rows = db.execute("""SELECT * FROM quality_checks WHERE ip=? AND id IN (
                            SELECT MAX(id) FROM quality_checks WHERE ip=? AND status='passed' GROUP BY provider)""", (ip, ip))
        score = quality_profile([unpack(row, "data") for row in rows])["score"]
        if score is None:
            db.execute("DELETE FROM ip_quality_scores WHERE ip=?", (ip,))
        else:
            db.execute("INSERT INTO ip_quality_scores VALUES(?,?) ON CONFLICT(ip) DO UPDATE SET score=excluded.score", (ip, score))

    def clean_quality(self, max_days: int) -> int:
        cutoff = (datetime.now(UTC) - timedelta(days=max_days)).isoformat()
        with self.connect(write=True) as db:
            affected = [row[0] for row in db.execute("SELECT DISTINCT ip FROM quality_checks WHERE checked < ?", (cutoff,))]
            count = db.execute("DELETE FROM quality_checks WHERE checked < ?", (cutoff,)).rowcount
            for ip in affected:
                self.update_quality_score(db, ip)
                self.update_network_type(db, ip)
                self.update_location(db, ip)
            self.audit(db, "clean_quality", {"deleted": count})
            return count

    def schedules(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [unpack(row, "options") for row in db.execute("SELECT * FROM schedules ORDER BY id")]

    def save_schedule(self, data: dict[str, Any], ident: int | None = None) -> int | None:
        values = (data["name"], data["kind"], data["minutes"], data.get("cron"), data["enabled"], canonical_json(data["options"]))
        with self.connect(write=True) as db:
            if ident is None:
                return db.execute("INSERT INTO schedules(name,kind,minutes,cron,enabled,options) VALUES(?,?,?,?,?,?)", values).lastrowid
            count = db.execute("UPDATE schedules SET name=?,kind=?,minutes=?,cron=?,enabled=?,options=? WHERE id=?", (*values, ident)).rowcount
            return ident if count else None

    def delete_schedule(self, ident: int) -> bool:
        with self.connect(write=True) as db:
            return bool(db.execute("DELETE FROM schedules WHERE id=?", (ident,)).rowcount)

    def record_schedule_run(self, ident: int, task_id: int, run_at: str | None = None) -> None:
        with self.connect(write=True) as db:
            db.execute(
                "UPDATE schedules SET last_run_at=?, last_task_id=? WHERE id=?",
                (run_at or now(), task_id, ident),
            )
