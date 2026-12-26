"""Optional local DB-IP/MaxMind-compatible country and ASN databases."""
from __future__ import annotations

import gzip
import ipaddress
import os
import re
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from weakref import WeakSet

import httpx

COUNTRY_FILENAME = "dbip-country-lite.mmdb"
ASN_FILENAME = "dbip-asn-lite.mmdb"
COUNTRY_URL = "https://download.db-ip.com/free/dbip-country-lite-{month}.mmdb.gz"
ASN_URL = "https://download.db-ip.com/free/dbip-asn-lite-{month}.mmdb.gz"
SOURCE_URL = "https://db-ip.com/db/download/ip-to-country-lite"
ASN_SOURCE_URL = "https://db-ip.com/db/download/ip-to-asn-lite"
LICENSE_URL = "https://db-ip.com/db/download/ip-to-country-lite#terms"
MAX_COMPRESSED_BYTES = 20 * 1024 * 1024
MAX_DATABASE_BYTES = 100 * 1024 * 1024
LOOKUP_CACHE_MAX = 4096

_DIR_STATE_GUARD = threading.Lock()
_DIR_LOCKS: dict[str, threading.RLock] = {}
_DIR_INSTANCES: dict[str, WeakSet[OfflineGeoDatabase]] = {}
_DIR_GENERATIONS: dict[str, int] = {}


def _dir_key(directory: Path) -> str:
    return os.path.normcase(str(directory.resolve()))


def _dir_lock(directory: Path) -> threading.RLock:
    key = _dir_key(directory)
    with _DIR_STATE_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DIR_LOCKS[key] = lock
        return lock


def _register_instance(directory: Path, instance: OfflineGeoDatabase) -> None:
    key = _dir_key(directory)
    with _DIR_STATE_GUARD:
        bucket = _DIR_INSTANCES.get(key)
        if bucket is None:
            bucket = WeakSet()
            _DIR_INSTANCES[key] = bucket
        bucket.add(instance)


def _dir_generation(directory: Path) -> int:
    key = _dir_key(directory)
    with _DIR_STATE_GUARD:
        return _DIR_GENERATIONS.get(key, 0)


def _close_directory_instances(directory: Path) -> None:
    key = _dir_key(directory)
    with _DIR_STATE_GUARD:
        _DIR_GENERATIONS[key] = _DIR_GENERATIONS.get(key, 0) + 1
        instances = list(_DIR_INSTANCES.get(key, ()))
    for inst in instances:
        inst.close()


def _country(value: Any) -> str | None:
    value = value.strip().upper() if isinstance(value, str) else ""
    return value if len(value) == 2 and value.isascii() and value.isalpha() else None


def _module():
    try:
        import maxminddb  # type: ignore[import-not-found]
        return maxminddb
    except ImportError:
        return None


def _metadata(reader: Any) -> dict[str, Any]:
    meta = reader.metadata()
    result = {}
    for key in ("database_type", "build_epoch", "binary_format_major_version", "binary_format_minor_version"):
        value = getattr(meta, key, None)
        if value is not None:
            result[key] = value
    if result.get("build_epoch"):
        result["build_at"] = datetime.fromtimestamp(result["build_epoch"], UTC).isoformat()
    return result


@dataclass(frozen=True)
class OfflineGeoStatus:
    country: bool
    asn: bool
    country_path: str | None
    asn_path: str | None
    country_metadata: dict[str, Any] | None = None
    asn_metadata: dict[str, Any] | None = None
    errors: dict[str, str] | None = None

    @property
    def available(self) -> bool:
        return self.country or self.asn


class OfflineGeoDatabase:
    """Read local MMDB files and degrade safely if absent or invalid."""

    def __init__(self, directory: str | os.PathLike[str]):
        self.directory = Path(directory)
        self.country_path = self.directory / COUNTRY_FILENAME
        self.asn_path = self.directory / ASN_FILENAME
        self._country_reader = None
        self._asn_reader = None
        self._lock = _dir_lock(self.directory)
        self._cache_lock = threading.Lock()
        self._lookup_cache: OrderedDict[tuple[int, str], dict[str, Any] | None] = OrderedDict()
        self._local_gen = 0
        self._fp_cache: tuple[int, tuple[tuple[int, int] | None, tuple[int, int] | None], str | None] | None = None
        _register_instance(self.directory, self)

    def _file_sig(self) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
        def stat_pair(path: Path) -> tuple[int, int] | None:
            try:
                st = path.stat()
                return (st.st_mtime_ns, st.st_size)
            except OSError:
                return None

        return (stat_pair(self.country_path), stat_pair(self.asn_path))

    def _generation(self) -> int:
        return _dir_generation(self.directory) + self._local_gen

    def fingerprint_cached(self) -> tuple[bool, str | None]:
        """Fast synchronous check returning (hit, fingerprint) without acquiring I/O locks."""
        gen = self._generation()
        sig = self._file_sig()
        cached = self._fp_cache
        if cached is not None and cached[0] == gen and cached[1] == sig:
            return True, cached[2]
        return False, None

    def fingerprint(self) -> str | None:
        """Return a version fingerprint of the currently loaded MMDB file(s), or None if unavailable."""
        gen = self._generation()
        sig = self._file_sig()
        cached = self._fp_cache
        if cached is not None and cached[0] == gen and cached[1] == sig:
            return cached[2]
        with self._lock:
            gen = self._generation()
            sig = self._file_sig()
            parts: list[str] = []
            for kind, file_sig in (("country", sig[0]), ("asn", sig[1])):
                if file_sig is None:
                    continue
                reader = self._reader(kind)
                if reader is not None:
                    meta = _metadata(reader)
                    epoch = meta.get("build_epoch", 0)
                    parts.append(f"{kind[0]}:{epoch}:{file_sig[0]}:{file_sig[1]}")
            fp = "|".join(parts) if parts else None
            self._fp_cache = (gen, sig, fp)
            return fp

    def lookup_cached(self, address: str) -> tuple[bool, dict[str, Any] | None]:
        """Fast synchronous cache lookup avoiding threadpool hop on cache hit."""
        try:
            ip = ipaddress.ip_address(address).compressed
        except ValueError:
            return True, None
        gen = self._generation()
        key = (gen, ip)
        with self._cache_lock:
            if key in self._lookup_cache:
                self._lookup_cache.move_to_end(key)
                value = self._lookup_cache[key]
                return True, (dict(value) if value is not None else None)
        return False, None

    def _inspect(self, kind: str, *, open_reader: bool = False):
        with self._lock:
            path = self.country_path if kind == "country" else self.asn_path
            if not path.is_file():
                return False, {}, "缺少离线库文件"
            module = _module()
            if module is None:
                return False, {}, "未安装 maxminddb"
            attr = "_" + kind + "_reader"
            reader = getattr(self, attr) if open_reader else None
            try:
                if reader is None:
                    reader = module.open_database(str(path))
                metadata = _metadata(reader)
                db_type = str(metadata.get("database_type") or "")
                expected = "asn" if kind == "asn" else "country"
                if expected not in db_type.casefold():
                    raise ValueError("MMDB 类型与目标库不匹配")
                if open_reader:
                    setattr(self, attr, reader)
                else:
                    reader.close()
                return True, metadata, None
            except Exception as exc:
                if reader is not None and getattr(self, attr, None) is not reader:
                    try:
                        reader.close()
                    except Exception:
                        pass
                return False, {}, str(exc)

    @property
    def status(self) -> OfflineGeoStatus:
        with self._lock:
            country, country_meta, country_error = self._inspect("country")
            asn, asn_meta, asn_error = self._inspect("asn")
            errors = {k: v for k, v in (("country", country_error), ("asn", asn_error)) if v}
            return OfflineGeoStatus(country, asn, str(self.country_path) if country else None,
                                    str(self.asn_path) if asn else None,
                                    country_meta or None, asn_meta or None, errors or None)

    def _reader(self, kind: str):
        attr = "_" + kind + "_reader"
        reader = getattr(self, attr)
        if reader is not None:
            return reader
        ok, _, _ = self._inspect(kind, open_reader=True)
        return getattr(self, attr) if ok else None

    def lookup(self, address: str) -> dict[str, Any] | None:
        try:
            ip = ipaddress.ip_address(address).compressed
        except ValueError:
            return None
        gen = self._generation()
        cache_key = (gen, ip)
        with self._cache_lock:
            if cache_key in self._lookup_cache:
                self._lookup_cache.move_to_end(cache_key)
                cached = self._lookup_cache[cache_key]
                return dict(cached) if cached is not None else None
        result: dict[str, Any] = {"ip": ip}
        with self._lock:
            gen = self._generation()
            reader = self._reader("country")
            if reader is not None:
                try:
                    raw = reader.get(ip) or {}
                except Exception:
                    raw = {}
                if isinstance(raw, dict):
                    country = raw.get("country") if isinstance(raw.get("country"), dict) else raw
                    if isinstance(country, dict):
                        code = _country(country.get("iso_code") or country.get("country_code"))
                        if code:
                            result["country"] = code
                    subdivisions = raw.get("subdivisions")
                    if isinstance(subdivisions, list) and subdivisions and isinstance(subdivisions[0], dict):
                        names = subdivisions[0].get("names")
                        if isinstance(names, dict) and names.get("en"):
                            result["region"] = names["en"]
                    city = raw.get("city")
                    if isinstance(city, dict):
                        names = city.get("names")
                        if isinstance(names, dict) and names.get("en"):
                            result["city"] = names["en"]
            reader = self._reader("asn")
            if reader is not None:
                try:
                    raw = reader.get(ip) or {}
                except Exception:
                    raw = {}
                if isinstance(raw, dict):
                    number = raw.get("autonomous_system_number") or raw.get("asn")
                    if isinstance(number, int) or (isinstance(number, str) and number.isdigit()):
                        result["asn"] = "AS" + str(number)
                    name = raw.get("autonomous_system_organization") or raw.get("organization")
                    if isinstance(name, str) and name.strip():
                        result["isp"] = name.strip()
        final = result if len(result) > 1 else None
        with self._cache_lock:
            if self._generation() == gen:
                self._lookup_cache[(gen, ip)] = dict(final) if final is not None else None
                self._lookup_cache.move_to_end((gen, ip))
                if len(self._lookup_cache) > LOOKUP_CACHE_MAX:
                    self._lookup_cache.popitem(last=False)
        return final

    def close(self) -> None:
        with self._lock:
            self._local_gen += 1
            self._fp_cache = None
            for attr in ("_country_reader", "_asn_reader"):
                reader = getattr(self, attr)
                if reader is not None:
                    try:
                        reader.close()
                    except Exception:
                        pass
                setattr(self, attr, None)
        with self._cache_lock:
            self._lookup_cache.clear()

    def reload(self) -> OfflineGeoStatus:
        with self._lock:
            self.close()
            return self.status


def database_status(directory: str | os.PathLike[str]) -> dict[str, Any]:
    db = OfflineGeoDatabase(directory)
    status = db.status

    def info(available: bool, metadata: dict[str, Any] | None, path: str | None) -> dict[str, Any]:
        mtime = Path(path).stat().st_mtime if path and Path(path).is_file() else None
        return {"available": available, "metadata": metadata, "path": path,
                "updated": datetime.fromtimestamp(mtime, UTC).isoformat() if mtime else None}

    return {"available": status.available, "country": status.country, "asn": status.asn,
            "country_path": status.country_path, "asn_path": status.asn_path,
            "country_metadata": status.country_metadata, "asn_metadata": status.asn_metadata,
            "errors": status.errors, "directory": str(db.directory),
            "databases": {"country": info(status.country, status.country_metadata, status.country_path),
                          "asn": info(status.asn, status.asn_metadata, status.asn_path)},
            "source": {"country": SOURCE_URL, "asn": ASN_SOURCE_URL},
            "license": "CC BY 4.0; attribute DB-IP (https://db-ip.com)", "license_url": LICENSE_URL}


def _month_candidates(month: str | None) -> list[str]:
    if month:
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise ValueError("月份格式无效")
        return [month]
    now = datetime.now(UTC)
    return [now.strftime("%Y-%m"), (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")]


def _download_validated(url: str, target: Path, client: httpx.Client, expected_kind: str) -> dict[str, Any]:
    compressed_tmp: Path | None = None
    database_tmp: Path | None = None
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = _dir_lock(target.parent)
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.name + ".download.", delete=False) as packed:
            compressed_tmp = Path(packed.name)
            with client.stream("GET", url, headers={"User-Agent": "NodeMaster/1"}) as response:
                response.raise_for_status()
                compressed_size = 0
                for chunk in response.iter_bytes(64 * 1024):
                    compressed_size += len(chunk)
                    if compressed_size > MAX_COMPRESSED_BYTES:
                        raise ValueError("离线库压缩包超过大小限制")
                    packed.write(chunk)

        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.name + ".validated.", delete=False) as unpacked:
            database_tmp = Path(unpacked.name)
            expanded_size = 0
            source_context = gzip.open(compressed_tmp, "rb") if url.casefold().endswith(".gz") else compressed_tmp.open("rb")
            with source_context as source:
                while chunk := source.read(64 * 1024):
                    expanded_size += len(chunk)
                    if expanded_size > MAX_DATABASE_BYTES:
                        raise ValueError("离线库解压后超过大小限制")
                    unpacked.write(chunk)

        module = _module()
        if module is None:
            raise RuntimeError("未安装 maxminddb，无法校验 MMDB")
        reader = module.open_database(str(database_tmp))
        try:
            metadata = _metadata(reader)
            db_type = str(metadata.get("database_type") or "")
            expected = "asn" if expected_kind == "asn" else "country"
            if expected not in db_type.casefold():
                raise ValueError("下载 MMDB 类型与目标库不匹配")
            reader.get("1.1.1.1")
        finally:
            reader.close()

        # Hold directory lock only for the brief close -> atomic replace critical section so
        # concurrent lookups/status checks cannot re-mmap the old file on Windows.
        with lock:
            _close_directory_instances(target.parent)
            database_tmp.replace(target)
            database_tmp = None
        return metadata
    finally:
        if compressed_tmp is not None:
            compressed_tmp.unlink(missing_ok=True)
        if database_tmp is not None:
            database_tmp.unlink(missing_ok=True)


def update_databases(directory: str | os.PathLike[str], *, month: str | None = None,
                     client: httpx.Client | None = None, database: OfflineGeoDatabase | None = None,
                     proxy_url: str = "") -> dict[str, Any]:
    """Update DB-IP Lite files while retaining valid prior files on failure."""
    candidates = _month_candidates(month)
    db = database or OfflineGeoDatabase(directory)
    if db.directory.resolve() != Path(directory).resolve():
        raise ValueError("离线库目录与数据库实例不匹配")
    db.directory.mkdir(parents=True, exist_ok=True)
    own = client is None
    if own:
        client = (httpx.Client(timeout=30, follow_redirects=False, trust_env=False, proxy=proxy_url)
                  if proxy_url else httpx.Client(timeout=30, follow_redirects=False, trust_env=True))
    result: dict[str, Any] = {"updated": {}, "errors": {}}
    try:
        specs = (("country", COUNTRY_FILENAME, COUNTRY_URL, SOURCE_URL),
                 ("asn", ASN_FILENAME, ASN_URL, ASN_SOURCE_URL))
        for kind, filename, template, source_url in specs:
            target = db.directory / filename
            for candidate in candidates:
                try:
                    url = template.format(month=candidate)
                    metadata = _download_validated(url, target, client, kind)
                    result["updated"][kind] = {"month": candidate, "metadata": metadata,
                        "source": source_url, "license": "CC BY 4.0; attribute DB-IP (https://db-ip.com)",
                        "license_url": LICENSE_URL, "updated": datetime.now(UTC).isoformat()}
                    result["errors"].pop(kind, None)
                    break
                except Exception as exc:
                    result["errors"][kind] = str(exc)
        result["status"] = database_status(db.directory)
        return result
    finally:
        if own:
            client.close()


def download_mmdb(url: str, destination: str | os.PathLike[str], *, client: httpx.Client | None = None) -> Path:
    """Backward-compatible single-file downloader with MMDB validation."""
    target = Path(destination)
    kind = "asn" if "asn" in target.name.casefold() else "country"
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=False, trust_env=True)
    try:
        _download_validated(url, target, client, kind)
        return target
    finally:
        if own:
            client.close()
