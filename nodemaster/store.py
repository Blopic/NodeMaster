import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from cryptography.fernet import Fernet

from .config import Settings
from .db import SCHEMA
from .network_info import EDGE_CITIES, classify_ip
from .nodes import Node, canonical_json
from .offline_geo import OfflineGeoDatabase

QUALITY_IP = "COALESCE(n.quality_address,r.endpoint_ip,n.host)"
NODE_JOINS = ("FROM nodes n LEFT JOIN results r ON r.id=n.latest_id "
              f"LEFT JOIN ip_quality_scores q ON q.ip={QUALITY_IP} "
              f"LEFT JOIN ip_network_types nt ON nt.ip={QUALITY_IP}")
VALID_COUNTRY = "json_type(data,'$.country')='text' AND upper(trim(json_extract(data,'$.country'))) GLOB '[A-Z][A-Z]'"
DATABASE_LOCATION = f"""(SELECT json_object('provider',g.provider,
    'country',upper(trim(json_extract(g.data,'$.country'))), 'region',json_extract(g.data,'$.region'),
    'city',json_extract(g.data,'$.city')) FROM quality_checks g
    WHERE g.ip={QUALITY_IP} AND g.status='passed' AND {VALID_COUNTRY}
      AND g.id=(SELECT MAX(v.id) FROM quality_checks v
                WHERE v.ip=g.ip AND v.provider=g.provider AND v.status='passed' AND {VALID_COUNTRY})
    ORDER BY CASE g.provider WHEN 'offline' THEN 0 WHEN 'dbip' THEN 1 WHEN 'ipinfo' THEN 2
      WHEN 'ipapi' THEN 3 WHEN 'ipwhois' THEN 4 WHEN 'abuseipdb' THEN 5 ELSE 6 END,
      (json_extract(g.data,'$.region') IS NOT NULL)+(json_extract(g.data,'$.city') IS NOT NULL) DESC,
      g.id DESC LIMIT 1)"""
EDGE_LOCATION = "CASE WHEN r.edge_location IS NOT NULL AND json_type(r.edge_location,'$.country')='text' AND upper(trim(json_extract(r.edge_location,'$.country'))) NOT IN ('','UNKNOWN','未知','地区未知') THEN r.edge_location END"
NODE_LOCATION = f"COALESCE({EDGE_LOCATION},{DATABASE_LOCATION},r.edge_location)"
LOCATION_COUNTRY = f"upper(trim(json_extract({NODE_LOCATION},'$.country')))"
NODE_COUNTRY = f"CASE WHEN {LOCATION_COUNTRY} NOT IN ('','UNKNOWN','未知','地区未知') THEN {LOCATION_COUNTRY} END"
NODE_IP_TYPE = "COALESCE(nt.type, CASE WHEN r.edge_location IS NOT NULL THEN 'hosting' END, 'unknown')"
NODE_STATUS = "COALESCE(r.status,CASE WHEN n.protocol IN ('cdn','turn','turns','stun') THEN 'untested' ELSE 'unsupported' END)"
REGION_LIMIT_RE = re.compile(r"^([A-Za-z]{2})\s*[:：]\s*(\d+(?:\.\d+)?)$")
REGION_ALIASES = {"UK": "GB"}


def location_expressions(priority: str) -> tuple[str, str, str]:
    """Return the main location, its country, and the other location source."""
    if priority == "database_first":
        location = f"COALESCE({DATABASE_LOCATION},{EDGE_LOCATION},r.edge_location)"
        alternate = f"CASE WHEN {DATABASE_LOCATION} IS NOT NULL THEN {EDGE_LOCATION} END"
    else:
        location = f"COALESCE({EDGE_LOCATION},{DATABASE_LOCATION},r.edge_location)"
        alternate = f"CASE WHEN {EDGE_LOCATION} IS NOT NULL THEN {DATABASE_LOCATION} END"
    country = f"upper(trim(json_extract({location},'$.country')))"
    node_country = f"CASE WHEN {country} NOT IN ('','UNKNOWN','未知','地区未知') THEN {country} END"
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
    location = row.get("location") or {}
    value = str(location.get("country") or "").strip().upper()
    return value if re.fullmatch(r"[A-Z]{2}", value) else "UNKNOWN"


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
        selected.append(row)
    if not per_region:
        return selected
    by_region: dict[str, list[dict[str, Any]]] = {}
    for row in selected:
        if row.get("protocol") == "cdn":
            by_region.setdefault(_region_key(row), []).append(row)
    kept = {id(row) for row in selected if row.get("protocol") != "cdn"}
    for rows_in_region in by_region.values():
        ranked = sorted(rows_in_region, key=lambda row: (
            -(row["score"] if row.get("score") is not None else -1),
            row["latency"] if row.get("latency") is not None else float("inf"), row["id"]))
        kept.update(id(row) for row in ranked[:per_region])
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
    _write_locks_guard = threading.Lock()

    def __init__(self, directory: Path):
        self.directory = directory
        self.path = directory / "nodemaster.sqlite3"
        lock_key = os.path.normcase(str(self.path.resolve()))
        with self._write_locks_guard:
            self._write_lock = self._write_locks.setdefault(lock_key, threading.Lock())
        self._offline_geo: OfflineGeoDatabase | None = None

    async def run_async(self, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous Store operation outside the asyncio event loop."""
        return await asyncio.to_thread(operation, *args, **kwargs)

    def _settings(self, connection: sqlite3.Connection | None = None) -> Settings:
        if connection is None:
            values = self.get_setting("app", {})
        else:
            row = connection.execute("SELECT value FROM settings WHERE key='app'").fetchone()
            values = json.loads(row[0]) if row else {}
        return Settings.model_validate(values)

    def _backfill_offline_locations(self, addresses) -> int:
        """Persist local MMDB results for IPs seen during import or probing."""
        unique_ips = set()
        for address in addresses:
            try:
                unique_ips.add(ipaddress.ip_address(address).compressed)
            except (ValueError, TypeError):
                continue
        if not unique_ips:
            return 0
        if self._offline_geo is None:
            self._offline_geo = OfflineGeoDatabase(self.directory / "geo")
        cutoff = datetime.now(UTC) - timedelta(hours=self._settings().quality_cache_hours)
        written = 0
        for ip in unique_ips:
            data = self._offline_geo.lookup(ip)
            if not data or not any(key in data for key in ("country", "asn")):
                continue
            existing = next((row for row in self.quality_profile_rows(ip) if row["provider"] == "offline"), None)
            if (existing and existing["status"] == "passed"
                    and datetime.fromisoformat(existing["checked"]) >= cutoff):
                continue
            self.save_quality(ip, "offline", "passed", data, {})
            written += 1
        return written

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
                db.execute(f"PRAGMA user_version={number}")
            self._backfill_edge_locations(db)

    @staticmethod
    def _backfill_edge_locations(db: sqlite3.Connection) -> int:
        """Fill country data for old CDN results that only stored a CF-Ray colo."""
        rows = db.execute("""SELECT id,data,edge_location FROM results WHERE edge_location IS NULL
            OR json_type(edge_location,'$.country') IS NOT 'text'
            OR upper(trim(json_extract(edge_location,'$.country'))) IN ('','UNKNOWN','未知','地区未知')""").fetchall()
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
        return len(updates)

    @contextmanager
    def connect(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            self._write_lock.acquire()
        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=10000")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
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

    def backup(self) -> Path:
        dest = self.directory / "backups"
        dest.mkdir(exist_ok=True)
        path = dest / (datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + ".sqlite3")
        with self.connect() as db:
            backup = sqlite3.connect(path)
            try:
                db.backup(backup)
            finally:
                backup.close()
        return path

    def import_nodes(self, nodes: list[Node], source: int | None = None, replace: bool = False,
                     *, restore_deleted: bool = False, snapshot: str | None = None, staged: bool = False) -> dict[str, Any]:
        report: dict[str, Any] = {"added": 0, "duplicates": 0, "restored": 0, "excluded": 0, "ids": [], "new_ids": []}
        checked = now()
        with self.connect(write=True) as db:
            if source is not None and not db.execute("SELECT 1 FROM sources WHERE id=? AND enabled=1", (source,)).fetchone():
                raise LookupError("来源不存在或已暂停")
            prior = {row[0] for row in db.execute("SELECT node_id FROM node_sources WHERE source_id=? AND present=1", (source,))} if replace else set()
            excluded = {row[0] for row in db.execute(
                "SELECT node_id FROM node_sources WHERE source_id=? AND eliminated=1", (source,)
            )} if source is not None else set()
            seen = set()
            for item in nodes:
                finger = hmac.new(self.mac, item.identity().encode(), hashlib.sha256).hexdigest()
                found = db.execute("SELECT id,deleted FROM nodes WHERE fingerprint=?", (finger,)).fetchone()
                if found:
                    node_id = found["id"]
                    if source is not None and not restore_deleted and (found["deleted"] or node_id in excluded):
                        report["excluded"] += 1
                        continue
                    report["duplicates"] += 1
                    if found["deleted"] and (source is None or restore_deleted):
                        db.execute("UPDATE nodes SET deleted=NULL,enabled=1 WHERE id=?", (node_id,))
                        report["restored"] += 1
                        report["new_ids"].append(node_id)
                else:
                    insert = db.execute(
                        "INSERT INTO nodes(fingerprint,name,protocol,host,port,transport,secret,notes,tags,created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (finger, item.name, item.protocol, item.host, item.port, item.transport,
                         self.encrypt([item.config, item.original]), item.notes, canonical_json(item.tags), checked),
                    )
                    node_id = insert.lastrowid
                    report["added"] += 1
                    report["new_ids"].append(node_id)
                if source is not None:
                    if staged:
                        db.execute("INSERT OR IGNORE INTO node_sources(node_id,source_id,seen,present) VALUES(?,?,?,0)",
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
            self.audit(db, "import", {"source": source, **{k: v for k, v in report.items() if not isinstance(v, list)}})
        self._backfill_offline_locations(item.host for item in nodes)
        return report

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
                            ("country", f"COALESCE({node_country},'unknown') COLLATE NOCASE"), ("ip_type", NODE_IP_TYPE)):
            if key == "status" and filters.get("relay_mode"):
                continue
            if values := filters.get(key):
                where.append(f"{column} IN (SELECT value FROM json_each(?))")
                params.append(canonical_json(values if isinstance(values, list) else [values]))
        workspace = filters.get("workspace")
        if workspace == "cdn":
            where.append("n.protocol='cdn'")
        if workspace == "turn" or filters.get("group") == "turn":
            where.append("n.protocol IN ('turn','turns','stun')")
        if workspace == "other":
            where.append("n.protocol NOT IN ('cdn','turn','turns','stun')")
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
            if key == "max_latency" and filters.get("region_latency_limits"):
                continue
            if filters.get(key) is not None:
                where.append(f"{column}{operator}?")
                params.append(filters[key])
        return " AND ".join(where), params

    def relay_capabilities(self, node_ids: list[int], *,
                           connection: sqlite3.Connection | None = None) -> dict[int, dict[str, dict[str, Any]]]:
        if not node_ids:
            return {}
        sql = """SELECT r.id,r.node_id,r.level,r.status,r.data,r.tested
                 FROM results r JOIN tasks t ON t.id=r.task_id
                 WHERE t.state='completed' AND r.node_id IN (SELECT value FROM json_each(?))
                 ORDER BY r.id DESC"""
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
            if row["level"] == "full" and mode not in {"echo", "stun", "tcp"}:
                mode = "echo"
            if mode not in {"echo", "stun", "tcp"}:
                continue
            key = "tcp" if mode == "tcp" else "udp"
            capabilities = result.setdefault(row["node_id"], {})
            if key in capabilities:
                continue
            samples = data.get("samples") or []
            error = next((sample.get("error") or sample.get("binding_error") for sample in samples
                          if sample.get("error") or sample.get("binding_error")), None)
            capabilities[key] = {"status": row["status"], "mode": mode, "error": error, "tested": row["tested"]}
        return result

    def list_nodes(self, filters: dict[str, Any], limit: int = 50, offset: int = 0, *,
                   result_levels: tuple[str, ...] = (), result_task: int | None = None,
                   connection: sqlite3.Connection | None = None) -> dict[str, Any]:
        settings = self._settings(connection)
        location_priority = settings.location_priority
        location_sql, _, alternate_location_sql = location_expressions(location_priority)
        where, params = self.filters(filters, location_priority=location_priority, connection=connection)
        sort = {"name": "n.name COLLATE NOCASE", "latency": "r.latency", "speed": "r.speed", "score": "r.score",
                "success": "r.success_rate", "jitter": "r.jitter", "quality": "q.score", "recent": "n.id"}.get(filters.get("sort"), "n.id")
        direction = "ASC" if filters.get("ascending") else "DESC"
        order = ("json_extract(location,'$.country') IS NULL, json_extract(location,'$.country') COLLATE NOCASE ASC, n.id DESC"
                 if filters.get("sort") == "region" else f"({sort}) IS NULL, {sort} {direction}, n.id")
        joins = NODE_JOINS
        database_location_sql = (
            f"CASE WHEN {EDGE_LOCATION} IS NOT NULL THEN {DATABASE_LOCATION} END"
            if location_priority == "edge_first" else "NULL"
        )
        if result_levels:
            joins = joins.replace("r.id=n.latest_id", """r.id=(SELECT sample.id FROM results sample
                JOIN tasks task ON task.id=sample.task_id
                WHERE sample.node_id=n.id AND sample.level IN (SELECT value FROM json_each(?)) AND task.state='completed'
                AND (sample.level<>'quick' OR n.protocol='stun') AND (? IS NULL OR sample.task_id=?)
                ORDER BY sample.id DESC LIMIT 1)""")
            params[:0] = [canonical_json(result_levels), result_task, result_task]
        base = f"{joins} WHERE {where}"
        post_filter = bool(filters.get("region_latency_limits") or filters.get("per_region_limit")
                           or filters.get("relay_mode"))
        connection_context = nullcontext(connection) if connection is not None else self.connect()
        with connection_context as db:
            query_limit, query_offset = (-1, 0) if post_filter else (limit, offset)
            count = db.execute("SELECT count(*) " + base, params).fetchone()[0]
            rows = db.execute(f"""SELECT n.id,n.name,n.protocol,n.host,n.port,n.transport,n.notes,n.tags,n.created,n.enabled,
                      {NODE_STATUS} AS status,
                      r.level,r.scope,r.score,r.latency,r.speed,r.success_rate,r.jitter,r.tested,q.score AS quality_score,
                      json_extract(r.data,'$.target.relay_mode') AS relay_mode,
                      COALESCE(r.endpoint_ip,n.host) AS test_address,
                      COALESCE(n.quality_address,r.endpoint_ip,CASE WHEN instr(n.host, ':')>0 OR
                        (instr(n.host,'.')>0 AND n.host NOT GLOB '*[^0-9.]*') THEN n.host END) AS quality_ip,
                      {location_sql} AS location, {NODE_IP_TYPE} AS ip_type,
                      {database_location_sql} AS database_location,
                      {alternate_location_sql} AS alternate_location,
                      COALESCE((SELECT json_group_array(name) FROM (SELECT s.name FROM node_sources ns
                      JOIN sources s ON s.id=ns.source_id WHERE ns.node_id=n.id AND ns.present=1 ORDER BY s.id)),'[]') AS source_names,
                      (SELECT MAX(a.tested) FROM results a JOIN tasks t ON t.id=a.task_id
                       WHERE a.node_id=n.id AND a.status='passed' AND t.state='completed') AS last_available,
                      (SELECT p.ranking FROM recommendations p WHERE p.node_id=n.id AND p.result_id=r.id) AS rank
                    {base} ORDER BY {order} LIMIT ? OFFSET ?""", (*params, query_limit, query_offset))
            items = [unpack(row, "tags", "source_names", "location", "database_location",
                             "alternate_location") for row in rows]
            capabilities = self.relay_capabilities([row["id"] for row in items], connection=db)
        for item in items:
            item["relay_capabilities"] = capabilities.get(item["id"], {})
            if not item.get("relay_mode") and item["relay_capabilities"]:
                latest = next(iter(item["relay_capabilities"].values()))
                item["relay_mode"] = latest.get("mode")
        if filters.get("relay_mode"):
            mode = filters["relay_mode"]
            requested_status = filters.get("status")
            statuses = set(requested_status if isinstance(requested_status, list) else
                           [requested_status] if requested_status else ["passed"])
            def mode_passes(item: dict[str, Any]) -> bool:
                values = item.get("relay_capabilities") or {}
                if mode == "udp":
                    return values.get("udp", {}).get("status") in statuses
                key = "tcp" if mode == "tcp" else "udp"
                capability = values.get(key, {})
                return capability.get("status") in statuses and capability.get("mode") == mode
            items = [item for item in items if mode_passes(item)]
        all_items = items
        if post_filter:
            before_region = items
            items = filter_region_rows(before_region, filters)
            all_items = items
            total = len(items)
            if limit >= 0:
                items = items[offset:offset + limit]
        else:
            total = count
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
        _, node_country, _ = location_expressions(self._settings().location_priority)
        where, params = self.filters({"workspace": workspace}, location_priority=self._settings().location_priority)
        with self.connect() as db:
            rows = db.execute(f"""SELECT {node_country} AS country, count(*) AS count
                               {NODE_JOINS} WHERE {where} GROUP BY country COLLATE NOCASE
                               ORDER BY country IS NULL, country COLLATE NOCASE""", params)
            return [dict(row) for row in rows]

    def node_addresses(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        return [{key: row[key] for key in ("host", "port", "protocol", "transport")}
                for row in self.list_nodes(filters, -1)["items"]]

    def retain_nodes(self, filters: dict[str, Any], token: str | None) -> dict[str, Any]:
        scope, scope_params = self.filters({"workspace": filters.get("workspace")})

        def snapshot(db: sqlite3.Connection) -> dict[str, Any]:
            kept = [row["id"] for row in self.list_nodes(filters, -1, connection=db)["items"]]
            active = [row[0] for row in db.execute(
                f"SELECT n.id FROM nodes n WHERE {scope} ORDER BY n.id", scope_params)]
            keep_set = set(kept)
            removed = [node_id for node_id in active if node_id not in keep_set]
            current = hmac.digest(self.mac, canonical_json([kept, removed]).encode(), "sha256").hex()
            return {"kept": kept, "removed_ids": removed, "token": current}

        def report(snapshot_result: dict[str, Any]) -> dict[str, Any]:
            return {"kept": len(snapshot_result["kept"]),
                    "removed": len(snapshot_result["removed_ids"]), "token": snapshot_result["token"]}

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
                db.execute(f"UPDATE nodes SET deleted=?,enabled=0 WHERE id {selector}", (now(), ids))
                db.execute(f"UPDATE node_sources SET present=0 WHERE node_id {selector}", (ids,))
                self.audit(db, "retain_nodes", {"kept": len(current["kept"]), "removed": len(current["removed_ids"])})
            return report(current)

    def get_node(self, node_id: int, include_deleted: bool = False) -> Node | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM nodes WHERE id=? AND (deleted IS NULL OR ?)", (node_id, include_deleted)).fetchone()
        if row is None:
            return None
        options, original = self.decrypt(row["secret"])
        return Node(row["name"], row["protocol"], row["host"], row["port"], row["transport"],
                    options, original, row["notes"], json.loads(row["tags"]), row["id"])

    def export_nodes(self, rows: list[dict[str, Any]], sensitive: bool) -> list[Node]:
        secrets = {}
        if sensitive:
            with self.connect() as db:
                secrets = {row["id"]: self.decrypt(row["secret"]) for row in db.execute(
                    "SELECT id,secret FROM nodes WHERE id IN (SELECT value FROM json_each(?)) AND deleted IS NULL",
                    (canonical_json([row["id"] for row in rows]),))}
        return [Node(row["name"], row["protocol"], row["host"], row["port"], row["transport"],
                     *secrets.get(row["id"], ({}, None)), row["notes"], row["tags"], row["id"])
                for row in rows if not sensitive or row["id"] in secrets]

    def node_action(self, ids: list[int], action: str, tags: list[str], notes: str | None = None) -> int:
        selector = "id IN (SELECT value FROM json_each(?)) AND deleted IS NULL"
        selected = canonical_json(ids)
        if action == "delete":
            self.backup()
        with self.connect(write=True) as db:
            if action == "delete":
                count = db.execute(f"UPDATE nodes SET deleted=?,enabled=0 WHERE {selector}", (now(), selected)).rowcount
            elif action in {"enable", "disable"}:
                count = db.execute(f"UPDATE nodes SET enabled=? WHERE {selector}", (action == "enable", selected)).rowcount
            elif action == "metadata":
                count = db.execute(f"UPDATE nodes SET tags=?,notes=COALESCE(?,notes) WHERE {selector}", (canonical_json(tags), notes, selected)).rowcount
            else:
                raise ValueError("不支持此节点操作")
            self.audit(db, action, {"changed": count, "ids": ids})
        return count

    def history(self, node_id: int, since: str | None = None, until: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("""SELECT r.*,t.state AS task_state FROM results r JOIN tasks t ON t.id=r.task_id
                                 WHERE r.node_id=? AND (? IS NULL OR r.tested>=?) AND (? IS NULL OR r.tested<?)
                                 ORDER BY r.id DESC LIMIT ?""", (node_id, since, since, until, until, limit))
            return [unpack(row, "data") for row in rows]

    def node_address(self, node_id: int, host: str) -> str | None:
        import ipaddress

        try:
            return ipaddress.ip_address(host).compressed
        except ValueError:
            pass
        with self.connect() as db:
            row = db.execute("SELECT COALESCE(n.quality_address,r.endpoint_ip) FROM nodes n LEFT JOIN results r ON r.id=n.latest_id WHERE n.id=?", (node_id,)).fetchone()
            return row[0] if row else None

    def save_quality_address(self, node_id: int, address: str) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE nodes SET quality_address=? WHERE id=? AND quality_address IS NOT ?", (address, node_id, address))

    def add_source(self, name: str, kind: str, fmt: str, content: str, cap: int, *, enabled: bool = True) -> int:
        return self.add_sources([(name, kind, fmt, content, cap, enabled)])[0]

    def add_sources(self, sources: list[tuple[str, str, str, str, int, bool]]) -> list[int]:
        with self.connect(write=True) as db:
            return [db.execute("INSERT INTO sources(name,kind,format,input,max_candidates,enabled,remote) VALUES(?,?,?,?,?,?,?)",
                               (name, kind, fmt, self.encrypt(content), cap, enabled,
                                kind != "official" and content.startswith(("https://", "http://")) and "\n" not in content)).lastrowid
                    for name, kind, fmt, content, cap, enabled in sources]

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
        return self.decrypt(row[0]) if secret else json.loads(row[0])

    def set_settings(self, values: dict[str, Any], secrets: dict[str, str] | None = None) -> None:
        rows = [(key, canonical_json(value)) for key, value in values.items()]
        rows.extend((key, self.encrypt(value)) for key, value in (secrets or {}).items())
        with self.connect(write=True) as db:
            db.executemany("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", rows)

    def tasks(self, limit: int = 50, *, summary: bool = False) -> list[dict[str, Any]]:
        report = "NULL AS report" if summary else "report"
        with self.connect() as db:
            return [unpack(row, "report", "options") for row in db.execute(f"""SELECT id,kind,state,options,created,started,finished,
                total,done,succeeded,failed,{report} FROM tasks ORDER BY id DESC LIMIT ?""", (limit,))]

    def task(self, ident: int) -> dict[str, Any] | None:
        with self.connect() as db:
            task = unpack(db.execute("SELECT * FROM tasks WHERE id=?", (ident,)).fetchone(), "report", "options")
            if task:
                events = db.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 50", (ident,))
                task["events"] = [unpack(row, "data") for row in events]
            return task

    def create_task(self, kind: str, options: dict[str, Any]) -> int:
        with self.connect(write=True) as db:
            return db.execute("INSERT INTO tasks(kind,state,options,created) VALUES(?,'queued',?,?)", (kind, canonical_json(options), now())).lastrowid

    def task_update(self, ident: int, **values: Any) -> None:
        if not values.keys() <= {"state", "total", "done", "succeeded", "failed", "started", "finished", "report"}:
            raise ValueError("Unknown task field")
        if "report" in values:
            values["report"] = canonical_json(values["report"])
        assignments = ",".join(f"{key}=?" for key in values)
        with self.connect(write=True) as db:
            db.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*values.values(), ident))

    def task_event(self, ident: int, event: str, data: dict[str, Any]) -> None:
        self.task_events_batch(ident, [(event, data)])

    def task_events_batch(self, ident: int, events: list[tuple[str, dict[str, Any]]]) -> None:
        if not events:
            return
        rows = [(ident, now(), event, canonical_json(data)) for event, data in events]
        with self.connect(write=True) as db:
            db.executemany("INSERT INTO task_events(task_id,time,event,data) VALUES(?,?,?,?)", rows)

    def recover_tasks(self) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE tasks SET state='interrupted',finished=? WHERE state IN ('queued','running')", (now(),))

    def save_results_batch(self, results: list[tuple[int, int, dict[str, Any]]]) -> list[int]:
        if not results:
            return []
        fields = ("scope", "level", "status", "latency", "speed", "success_rate", "jitter", "score")
        prepared = []
        endpoint_ips = set()
        for node_id, task_id, result in results:
            samples = [*result["data"].get("samples", []), *result["data"].get("trials", [])]
            observed = next((sample for sample in samples if sample.get("resolved_ip") and sample.get("success") and sample.get("cdn_colo")), None)
            attempts = result["data"].get("trials") or samples
            best = observed or next((sample for sample in samples if sample.get("resolved_ip") and sample.get("success")), None)
            endpoint_ip = best["resolved_ip"] if best else next((sample["resolved_ip"] for sample in attempts if sample.get("resolved_ip")), None)
            edge_location = None
            if observed and result.get("status") == "passed" and result.get("level") == "http":
                colo = str(observed["cdn_colo"]).strip().upper()
                country, city = EDGE_CITIES.get(colo, (None, None))
                edge_location = canonical_json({"country": country, "region": None, "city": city,
                                                "provider": "cloudflare", "colo": colo})
            prepared.append((node_id, task_id, result, endpoint_ip, edge_location))
            if endpoint_ip:
                endpoint_ips.add(endpoint_ip)
        identifiers = []
        with self.connect(write=True) as db:
            for node_id, task_id, result, endpoint_ip, edge_location in prepared:
                row = db.execute("""INSERT INTO results(node_id,task_id,scope,level,status,latency,speed,success_rate,jitter,score,data,tested,endpoint_ip,edge_location)
                                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                 (node_id, task_id, *(result.get(f) for f in fields), canonical_json(result["data"]), now(), endpoint_ip, edge_location))
                identifiers.append(row.lastrowid)
        if endpoint_ips:
            self._backfill_offline_locations(sorted(endpoint_ips))
        return identifiers

    def save_result(self, node_id: int, task_id: int, result: dict[str, Any]) -> int:
        return self.save_results_batch([(node_id, task_id, result)])[0]

    def comparison_snapshot(self, scope: str) -> dict[int, dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("""SELECT r.id,r.node_id,r.status,r.latency,r.speed,r.success_rate,r.jitter,r.score,
                                        n.name AS node_name,
                                        n.deleted IS NULL AND n.enabled=1 AND n.latest_id=r.id AS eligible
                                  FROM results r JOIN nodes n ON n.id=r.node_id
                                  WHERE r.scope=? AND r.id IN (
                                    SELECT MAX(prior.id) FROM results prior JOIN tasks task ON task.id=prior.task_id
                                    WHERE prior.scope=? AND task.state='completed' GROUP BY prior.node_id)
                                  ORDER BY r.node_id""", (scope, scope))
            return {row["node_id"]: dict(row) for row in rows}

    def recommendation_ranks(self, scope: str) -> dict[int, int]:
        with self.connect() as db:
            return dict(db.execute("SELECT node_id,ranking FROM recommendations WHERE scope=?", (scope,)))

    def stale_candidates(self, scope: str, failures: list[int], days: int) -> list[int]:
        if not failures:
            return []
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="milliseconds")
        with self.connect() as db:
            return [row[0] for row in db.execute("""SELECT DISTINCT r.node_id
                FROM results r JOIN tasks t ON t.id=r.task_id
                WHERE r.node_id IN (SELECT value FROM json_each(?)) AND r.scope=?
                    AND r.status='failed' AND t.state='completed' AND r.tested<=?
                    AND NOT EXISTS (SELECT 1 FROM results newer JOIN tasks tn ON tn.id=newer.task_id
                        WHERE newer.node_id=r.node_id AND newer.scope=r.scope AND newer.id>r.id
                              AND newer.status!='failed' AND tn.state='completed')
                ORDER BY r.node_id""", (canonical_json(failures), scope, cutoff))]

    def finish_task(self, ident: int, state: str, report: dict[str, Any], updates: list[dict[str, Any]] | None = None) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE tasks SET state=?,finished=?,report=? WHERE id=?", (state, now(), canonical_json(report), ident))
            scopes = report.get("recommendation_scopes", [])
            self.audit(db, "task_finish", {"id": ident, "state": state, "comparison_groups": len(report.get("comparison", [])),
                                          "updated_recommendation_scopes": scopes})
            if state != "completed":
                return
            db.execute("""UPDATE nodes SET latest_id=(SELECT r.id FROM results r WHERE r.task_id=? AND r.node_id=nodes.id),
                          quality_address=COALESCE((SELECT r.endpoint_ip FROM results r WHERE r.task_id=? AND r.node_id=nodes.id),quality_address)
                          WHERE id IN (SELECT node_id FROM results WHERE task_id=?)""", (ident, ident, ident))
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
            if auto_disabled := report.get("auto_disabled"):
                db.execute("UPDATE nodes SET enabled=0 WHERE deleted IS NULL AND id IN (SELECT value FROM json_each(?))",
                           (canonical_json(auto_disabled),))
                self.audit(db, "auto_disable", {"task": ident, "ids": auto_disabled})
            recommendation = report.get("recommendations", [])
            for scope in scopes:
                db.execute("DELETE FROM recommendations WHERE scope=?", (scope,))
            if recommendation:
                for item in recommendation:
                    db.execute("""INSERT INTO recommendations(scope,node_id,result_id,ranking) VALUES(?,?,?,?)
                                  ON CONFLICT(scope,node_id) DO UPDATE SET result_id=excluded.result_id,ranking=excluded.ranking""",
                               (item["scope"], item["node_id"], item["result_id"], item["rank"]))

    def summary(self) -> dict[str, Any]:
        with self.connect() as db:
            rows = db.execute("""SELECT n.protocol,r.status,count(*) count,avg(r.latency) latency,
                          sum(CASE WHEN r.score>=80 AND r.status='passed' THEN 1 ELSE 0 END) high_quality,
                          max(r.tested) tested FROM nodes n LEFT JOIN results r ON r.id=n.latest_id
                          WHERE n.deleted IS NULL GROUP BY n.protocol,r.status""").fetchall()
            tasks = [dict(row) for row in db.execute("SELECT state,count(*) count FROM tasks GROUP BY state")]
            high_ip_quality = db.execute(f"""SELECT count(*) FROM nodes n LEFT JOIN results r ON r.id=n.latest_id
                JOIN ip_quality_scores q ON q.ip={QUALITY_IP}
                WHERE n.deleted IS NULL AND n.enabled=1 AND q.score>=80""").fetchone()[0]
        return {"groups": [dict(row) for row in rows], "tasks": tasks, "high_ip_quality": high_ip_quality}

    def quality(self, ip: str, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM quality_checks WHERE ip=? ORDER BY id DESC LIMIT ?", (ip, limit))
            return [unpack(row, "data", "raw") for row in rows]

    def quality_profile_rows(self, ip: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(f"""SELECT id,ip,provider,checked,status,data FROM quality_checks WHERE id IN (
                SELECT MAX(id) FROM quality_checks WHERE ip=? GROUP BY provider
                UNION SELECT MAX(id) FROM quality_checks WHERE ip=? AND status='passed' GROUP BY provider
                UNION SELECT MAX(id) FROM quality_checks WHERE ip=? AND status='passed' AND {VALID_COUNTRY} GROUP BY provider
                ) ORDER BY id DESC""", (ip, ip, ip))
            return [unpack(row, "data") for row in rows]

    def save_quality(self, ip: str, provider: str, status: str, data: dict[str, Any], raw: dict[str, Any]) -> None:
        with self.connect(write=True) as db:
            db.execute("INSERT INTO quality_checks(ip,provider,checked,status,data,raw) VALUES(?,?,?,?,?,?)",
                       (ip, provider, now(), status, canonical_json(data), canonical_json(raw)))
            self.update_quality_score(db, ip)
            self.update_network_type(db, ip)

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
            self.audit(db, "clean_quality", {"deleted": count})
            return count

    def schedules(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [unpack(row, "options") for row in db.execute("SELECT * FROM schedules ORDER BY id")]

    def changes(self, days: int = 7) -> dict[str, Any]:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with self.connect() as db:
            rows = db.execute("""SELECT r.*,n.name,n.host FROM results r JOIN tasks t ON t.id=r.task_id
                                  JOIN nodes n ON n.id=r.node_id WHERE r.tested>=? AND t.state='completed'
                                  ORDER BY r.task_id,r.scope,r.node_id""", (cutoff,)).fetchall()
        grouped: dict[tuple[int, str], list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault((row["task_id"], row["scope"]), []).append(row)
        return {"groups": [{"task": key[0], "scope": key[1], "results": [unpack(row, "data") for row in values]}
                           for key, values in grouped.items()]}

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
