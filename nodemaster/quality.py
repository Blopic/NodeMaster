import asyncio
import hashlib
import ipaddress
import json
import ssl
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import Any

import httpx

from .config import Settings
from .network_info import classify_ip
from .offline_geo import OfflineGeoDatabase
from .sources import public_address
from .store import Store

_ORIG_HTTPX_GET = httpx.AsyncClient.get
_ORIG_HTTPX_POST = httpx.AsyncClient.post

PROVIDERS = ("ipinfo", "abuseipdb")
KEY_PROVIDERS = (*PROVIDERS, "ipapi")
PUBLIC_PROVIDERS = ("ipapi", "ipwhois", "dbip")
LOCATION_PROVIDERS = ("offline", "dbip", "ipinfo", "ipapi", "ipwhois", "abuseipdb")
FLAGS = ("vpn", "proxy", "hosting", "datacenter", "tor", "relay", "mobile")
FLAG_COST = {"vpn": 15, "proxy": 15, "tor": 30, "relay": 10}
NEGATIVE_CACHE_TTL_SECONDS = 300


def _key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def country_code(value: Any) -> str | None:
    value = value.strip().upper() if isinstance(value, str) else ""
    return value if len(value) == 2 and value.isascii() and value.isalpha() else None


def normalize_quality(provider: str, raw: dict[str, Any]) -> dict[str, Any]:
    if provider == "ipinfo":
        asn = raw.get("asn") if isinstance(raw.get("asn"), dict) else {}
        geo = raw.get("geo") if isinstance(raw.get("geo"), dict) else {}
        privacy = raw.get("privacy") if isinstance(raw.get("privacy"), dict) else {}
        org = raw.get("org") if isinstance(raw.get("org"), str) else ""
        asn_id = raw.get("asn") if isinstance(raw.get("asn"), str) else asn.get("asn")
        if not asn_id and org.startswith("AS"):
            asn_id = org.split()[0]
        name = raw.get("as_name") or asn.get("name") or (org.partition(" ")[2] if asn_id and org else org)
        result = {"ip": raw.get("ip"), "country": geo.get("country_code") or raw.get("country_code") or raw.get("country"),
                  "region": geo.get("region") or raw.get("region"), "city": geo.get("city") or raw.get("city"),
                  "asn": asn_id, "isp": name, "organization": org or name,
                  "network_type": raw.get("usage_type") or asn.get("type") or raw.get("as_type")}
        for flag in FLAGS:
            result[flag] = privacy.get(flag, raw.get("is_" + flag))
        result["datacenter"] = result["datacenter"] if isinstance(result["datacenter"], bool) else raw.get("is_hosting")
    elif provider == "abuseipdb":
        payload = raw.get("data")
        if not isinstance(payload, dict):
            raise ValueError("Invalid provider response")
        score = payload.get("abuseConfidenceScore")
        risk = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) and isfinite(score) and 0 <= score <= 100 else None
        result = {"ip": payload.get("ipAddress"), "country": payload.get("countryCode"), "isp": payload.get("isp"),
                  "network_type": payload.get("usageType"), "tor": payload.get("isTor"),
                  "abuse_risk": risk, "total_reports": payload.get("totalReports"), "last_reported": payload.get("lastReportedAt")}
    elif provider == "ipapi":
        asn = raw.get("asn")
        location = raw.get("location") if isinstance(raw.get("location"), dict) else raw
        company = raw.get("company") if isinstance(raw.get("company"), dict) else {}
        result = {"ip": raw.get("ip"), "country": location.get("country_code") or location.get("country"),
                  "region": location.get("state") or location.get("region"), "city": location.get("city"),
                  "isp": company.get("name"), "asn": asn.get("asn") if isinstance(asn, dict) else asn,
                  "network_type": company.get("type") or (asn.get("type") if isinstance(asn, dict) else None)}
        result.update({flag: raw.get("is_" + flag) for flag in FLAGS})
    elif provider == "dbip":
        result = {"ip": raw.get("ipAddress"), "country": raw.get("countryCode"),
                  "region": raw.get("stateProv"), "city": raw.get("city")}
    elif provider == "ipquery":
        isp = raw.get("isp")
        risk = raw.get("risk")
        if not isinstance(isp, dict) or not isinstance(risk, dict):
            raise ValueError("Invalid provider response")
        result = {"ip": raw.get("ip"), "asn": isp.get("asn"), "isp": isp.get("isp"), "organization": isp.get("org"),
                  "datacenter": risk.get("is_datacenter"), "mobile": risk.get("is_mobile")}
    else:
        if raw.get("success") is not True:
            raise ValueError("Invalid provider response")
        connection = raw.get("connection") if isinstance(raw.get("connection"), dict) else {}
        security = raw.get("security") if isinstance(raw.get("security"), dict) else {}
        result = {"ip": raw.get("ip"), "country": raw.get("country_code"), "region": raw.get("region"),
                  "city": raw.get("city"), "asn": connection.get("asn"), "isp": connection.get("isp"),
                  "organization": connection.get("org"), "network_type": connection.get("type"),
                  "hosting": security.get("hosting"), "mobile": security.get("mobile")}
    if isinstance(asn := result.get("asn"), (int, str)):
        number = str(asn).split()[0].upper().removeprefix("AS") if str(asn).strip() else ""
        result["asn"] = "AS" + number if number.isascii() and number.isdigit() else None
    result["country"] = country_code(result.get("country"))
    return {key: value for key, value in result.items() if (isinstance(value, bool) if key in FLAGS else value not in (None, ""))}


def quality_profile(rows: list[dict[str, Any]]) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    successful: dict[str, Any] = {}
    for row in rows:
        latest.setdefault(row["provider"], row)
        if row["status"] == "passed":
            successful.setdefault(row["provider"], row)
    facts: dict[str, dict[str, Any]] = {}
    for provider, row in successful.items():
        for key, value in row["data"].items():
            facts.setdefault(key, {})[provider] = value
    differences = {key: values for key, values in facts.items() if key != "ip" and len({str(v).casefold() for v in values.values()}) > 1}
    reasons = []
    if abuse := facts.get("abuse_risk"):
        reasons.append({"metric": "abuse_risk", "values": abuse, "penalty": round(max(abuse.values()) * 0.6, 1)})
    for flag, cost in FLAG_COST.items():
        if values := {provider: value for provider, value in facts.get(flag, {}).items() if provider in PROVIDERS}:
            if any(values.values()):
                reasons.append({"metric": flag, "values": values, "penalty": cost})
    known_risk = "abuse_risk" in facts or any(set(facts.get(flag, {})).intersection(PROVIDERS) for flag in FLAG_COST)
    locations_by_provider = {}
    for row in rows:
        name = row["provider"]
        if row["status"] == "passed" and name in LOCATION_PROVIDERS and (country := country_code(row["data"].get("country"))):
            locations_by_provider.setdefault(name, {"country": country, "region": row["data"].get("region"),
                                                    "city": row["data"].get("city"), "provider": name})
    locations = [locations_by_provider[name] for name in LOCATION_PROVIDERS if name in locations_by_provider]
    location = locations[0] if locations else None
    return {"score": round(max(0, 100 - sum(row["penalty"] for row in reasons)), 1) if known_risk else None,
            "facts": facts, "differences": differences, "reasons": reasons, "location": location,
            "ip_type": classify_ip(list(successful.values())) or "unknown",
            "asn": next((facts["asn"][p] for p in LOCATION_PROVIDERS if p in facts.get("asn", {})), None),
            "providers": {k: {"status": row["status"], "checked": row["checked"],
                              "observed": successful[k]["checked"] if k in successful else None}
                          for k, row in latest.items()}}


class QualityService:
    def __init__(self, store: Store, settings: Settings, client: httpx.AsyncClient, *,
                 client_provider: Callable[[], Any] | None = None):
        self.store, self.settings, self.client = store, settings, client
        self._client_provider = client_provider
        sources = (*PROVIDERS, *PUBLIC_PROVIDERS, "ipquery")
        self.next_request = {p: 0.0 for p in sources}
        self.cooldown = {p: 0.0 for p in sources}
        self.cooldown_status = {p: "rate_limited" for p in sources}
        self.consecutive_timeouts = {p: 0 for p in sources}
        self.rate_locks = {p: asyncio.Lock() for p in sources}
        self.provider_semaphores = {p: asyncio.Semaphore(2) for p in sources}
        self.inflight: dict[tuple[str, str], asyncio.Task[tuple[str, int]]] = {}
        self._inflight_waiters: dict[asyncio.Task[tuple[str, int]], int] = {}
        self.auth_failed_keys: dict[str, str] = {}
        self.keys = store.get_provider_keys(KEY_PROVIDERS)
        self.offline_geo = OfflineGeoDatabase(store.directory / "geo")

    @asynccontextmanager
    async def _use_client(self):
        if self._client_provider is None:
            yield self.client
            return
        async with self._client_provider() as client:
            yield client

    async def check(self, ip: str, *, force: bool = False, turn_type: bool = False,
                    manual: bool = False, cdn_type: bool = False) -> dict[str, Any]:
        if not public_address(ip):
            return {"status": "non_public_ip", "calls": 0}
        ip = ipaddress.ip_address(ip).compressed
        settings = self.settings
        hit, offline = self.offline_geo.lookup_cached(ip)
        if not hit:
            offline = await asyncio.to_thread(self.offline_geo.lookup, ip)
        fp_hit, mmdb_version = self.offline_geo.fingerprint_cached()
        if not fp_hit:
            mmdb_version = await asyncio.to_thread(self.offline_geo.fingerprint)
        allow_third_party = not cdn_type or turn_type or manual or settings.quality_cdn_third_party_enabled
        if allow_third_party:
            enabled = {name: self.keys[name] for name in PROVIDERS if self.keys[name]}
            enabled.update({name: self.keys.get(name, "") for name in PUBLIC_PROVIDERS
                            if getattr(self.settings, "quality_" + name + "_enabled")})
            # A local MMDB is the primary location source and avoids third-party
            # per-IP rate limits.  Keep optional providers for additional risk/type data.
            if offline and offline.get("country"):
                enabled.pop("dbip", None)
        else:
            enabled = ({"dbip": ""} if settings.quality_dbip_enabled and not (offline and offline.get("country")) else {})
        type_fallback = turn_type and settings.quality_turn_type_fallback
        offline_cached = bool(offline and any(key in offline for key in ("country", "asn")))
        if not enabled and not type_fallback and not offline_cached:
            # If an updated MMDB dropped a previously stored offline IP, clear stale offline rows even when no online provider is enabled.
            if mmdb_version is not None:
                stale_rows = await self.store.run_async(self.store.quality_profile_rows, ip)
                old_offline = next((r for r in stale_rows if r["provider"] == "offline"), None)
                if old_offline and old_offline["data"].get("mmdb_version") != mmdb_version:
                    await self.store.run_async(self.store.clear_offline_quality, ip)
            return {"status": "no_providers", "calls": 0}
        now_utc = datetime.now(UTC)
        cutoff = now_utc - timedelta(hours=settings.quality_cache_hours)
        neg_cutoff = now_utc - timedelta(seconds=NEGATIVE_CACHE_TTL_SECONDS)
        rows = await self.store.run_async(self.store.quality_profile_rows, ip)
        cached_offline = next((row for row in rows if row["provider"] == "offline"), None)
        offline_mutated = False
        if offline_cached:
            stored_ver = cached_offline["data"].get("mmdb_version") if cached_offline else None
            version_mismatch = bool(mmdb_version and stored_ver != mmdb_version)
            if (not cached_offline or cached_offline["status"] != "passed"
                    or datetime.fromisoformat(cached_offline["checked"]) < cutoff
                    or version_mismatch or force):
                payload = dict(offline) if offline else {}
                if mmdb_version:
                    payload["mmdb_version"] = mmdb_version
                await self.store.run_async(self.store.save_quality, ip, "offline", "passed", payload, {})
                offline_mutated = True
        elif mmdb_version is not None and cached_offline is not None:
            if cached_offline["data"].get("mmdb_version") != mmdb_version:
                await self.store.run_async(self.store.clear_offline_quality, ip)
                offline_mutated = True
        if offline_mutated:
            rows = await self.store.run_async(self.store.quality_profile_rows, ip)
        latest = {}
        for row in rows:
            latest.setdefault(row["provider"], row)

        def fresh_location(row: dict[str, Any]) -> bool:
            return (row["status"] == "passed" and bool(country_code(row["data"].get("country")))
                    and datetime.fromisoformat(row["checked"]) >= cutoff)

        reloaded_from_inflight = False

        async def check_provider(name: str, key: str, *, for_location: bool = False) -> tuple[str, int]:
            nonlocal reloaded_from_inflight
            previous = latest.get(name)
            if not force and previous:
                prev_checked = datetime.fromisoformat(previous["checked"])
                if prev_checked >= cutoff:
                    if previous["status"] == "passed" and (not for_location or fresh_location(previous)):
                        return "cached", 0
                    if for_location and previous["status"] in {"passed", "no_location"}:
                        return "no_location", 0
                if not manual and previous["status"] in {"http_error", "invalid_data"} and prev_checked >= neg_cutoff:
                    return previous["status"], 0
            if not force and key and name in self.auth_failed_keys:
                if self.auth_failed_keys[name] == _key_digest(key):
                    return "provider_auth", 0
                self.auth_failed_keys.pop(name, None)
            if self.cooldown[name] > monotonic():
                return self.cooldown_status[name], 0
            token = (ip, name)
            existing = self.inflight.get(token)
            if existing is not None:
                reloaded_from_inflight = True
                self._inflight_waiters[existing] = self._inflight_waiters.get(existing, 0) + 1
                try:
                    state, _ = await asyncio.shield(existing)
                    return ("cached" if state in {"passed", "cached"} else state), 0
                except asyncio.CancelledError:
                    remaining = self._inflight_waiters.get(existing, 1) - 1
                    if remaining <= 0:
                        if self.inflight.get(token) is existing:
                            self.inflight.pop(token, None)
                        self._inflight_waiters.pop(existing, None)
                        if not existing.done():
                            existing.cancel()
                    else:
                        self._inflight_waiters[existing] = remaining
                    raise
                else:
                    if existing in self._inflight_waiters:
                        rem = self._inflight_waiters[existing] - 1
                        if rem <= 0:
                            self._inflight_waiters.pop(existing, None)
                        else:
                            self._inflight_waiters[existing] = rem
            task = asyncio.create_task(self.query(ip, name, key, settings))
            self.inflight[token] = task
            self._inflight_waiters[task] = 1

            def _cleanup_inflight(done: asyncio.Task[tuple[str, int]], tok=token, t=task) -> None:
                if self.inflight.get(tok) is t:
                    self.inflight.pop(tok, None)
                self._inflight_waiters.pop(t, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup_inflight)
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                remaining = self._inflight_waiters.get(task, 1) - 1
                if remaining <= 0:
                    if self.inflight.get(token) is task:
                        self.inflight.pop(token, None)
                    self._inflight_waiters.pop(task, None)
                    if not task.done():
                        task.cancel()
                else:
                    self._inflight_waiters[task] = remaining
                raise
            else:
                if task in self._inflight_waiters:
                    rem = self._inflight_waiters[task] - 1
                    if rem <= 0:
                        self._inflight_waiters.pop(task, None)
                    else:
                        self._inflight_waiters[task] = rem

        results = await asyncio.gather(*(check_provider(name, key, for_location=name in PUBLIC_PROVIDERS)
                                         for name, key in enabled.items()))
        states = {name: state for name, (state, _) in zip(enabled, results, strict=True)}
        if offline_cached:
            states["offline"] = "cached"
        calls = sum(count for _, count in results)
        rows = await self.store.run_async(self.store.quality_profile_rows, ip) if calls or reloaded_from_inflight else rows
        if (allow_third_party and settings.quality_dbip_enabled and settings.quality_location_fallback
                and "ipwhois" not in enabled and not any(map(fresh_location, rows))):
            states["ipwhois"], count = await check_provider("ipwhois", "", for_location=True)
            calls += count
            if count or reloaded_from_inflight:
                rows = await self.store.run_async(self.store.quality_profile_rows, ip)
        if type_fallback and quality_profile([row for row in rows if row["provider"] != "ipquery"])["ip_type"] == "unknown":
            states["ipquery"], count = await check_provider("ipquery", "")
            calls += count
            if count or reloaded_from_inflight:
                rows = await self.store.run_async(self.store.quality_profile_rows, ip)
        online_states = {name: state for name, state in states.items() if name != "offline"}
        if online_states:
            succeeded = sum(state in {"passed", "cached"} for state in online_states.values())
            status = "passed" if succeeded == len(online_states) else "partial" if succeeded else "failed"
        else:
            status = "passed" if offline_cached else "failed"
        current = {}
        for row in rows:
            current.setdefault(row["provider"], row)
        location_updated = any(states.get(name) == "passed" and row["status"] == "passed"
                               and bool(country_code(row["data"].get("country")))
                               for name, row in current.items())
        return {"status": status, "calls": calls, "providers": states, "profile": quality_profile(rows),
                "location_updated": location_updated}

    async def query(self, ip: str, name: str, key: str, settings: Settings) -> tuple[str, int]:
        data: dict[str, Any] = {}
        raw: dict[str, Any] = {}
        try:
            spec = {}
            use_post = False
            if name == "ipinfo":
                url = f"https://ipinfo.io/{ip}/json"
                spec = {"headers": {"Authorization": "Bearer " + key}}
            elif name == "abuseipdb":
                url = "https://api.abuseipdb.com/api/v2/check"
                spec = {"headers": {"Key": key, "Accept": "application/json"}, "params": {"ipAddress": ip, "maxAgeInDays": 90}}
            elif name == "ipapi":
                url = "https://api.ipapi.is/"
                spec = {"params": {"q": ip}}
                if key:
                    use_post = True
                    spec = {"json": {"q": ip, "key": key}}
            elif name == "dbip":
                url = f"https://api.db-ip.com/v2/free/{ip}"
            elif name == "ipquery":
                url = f"https://api.ipquery.io/{ip}"
            else:
                url = f"https://ipwho.is/{ip}"
            timeout_sec = settings.quality_timeout
            max_bytes = 1024 * 1024
            # Acquire per-provider concurrency slot BEFORE pacing so stalled requests do not burst queued callers.
            async with self.provider_semaphores[name]:
                async with self.rate_locks[name]:
                    if self.cooldown[name] > monotonic():
                        return self.cooldown_status[name], 0
                    await asyncio.sleep(max(0, self.next_request[name] - monotonic()))
                    if self.cooldown[name] > monotonic():
                        return self.cooldown_status[name], 0
                    self.next_request[name] = monotonic() + settings.quality_interval_seconds
                async with self._use_client() as client:
                    method_name = "POST" if use_post else "GET"
                    attr_name = "post" if use_post else "get"
                    default_method = _ORIG_HTTPX_POST if use_post else _ORIG_HTTPX_GET
                    use_stream = (
                        isinstance(client, httpx.AsyncClient)
                        and getattr(type(client), attr_name, None) is default_method
                        and attr_name not in getattr(client, "__dict__", {})
                    )
                    async with asyncio.timeout(timeout_sec):
                        if use_stream:
                            async with client.stream(method_name, url, **spec, follow_redirects=False,
                                                     timeout=httpx.Timeout(timeout_sec)) as response:
                                status_code = response.status_code
                                retry_after = response.headers.get("Retry-After", "")
                                if status_code != 429:
                                    response.raise_for_status()
                                    chunks = bytearray()
                                    async for chunk in response.aiter_bytes(chunk_size=16384):
                                        chunks.extend(chunk)
                                        if len(chunks) > max_bytes:
                                            raise ValueError("quality response too large")
                                    body_bytes = bytes(chunks)
                                else:
                                    body_bytes = b""
                        else:
                            method = client.post if use_post else client.get
                            response = await method(url, **spec, follow_redirects=False,
                                                    timeout=httpx.Timeout(timeout_sec))
                            status_code = response.status_code
                            retry_after = response.headers.get("Retry-After", "")
                            if status_code != 429:
                                response.raise_for_status()
                                body_bytes = response.content
                                if len(body_bytes) > max_bytes:
                                    raise ValueError("quality response too large")
                            else:
                                body_bytes = b""
            if status_code == 429:
                delay = retry_after[:9]
                self.consecutive_timeouts[name] = 0
                self.cooldown[name] = monotonic() + max(60, int(delay) if delay.isascii() and delay.isdigit() else 60)
                self.cooldown_status[name] = "rate_limited"
                status = "rate_limited"
            else:
                candidate = json.loads(body_bytes.decode("utf-8"))
                if not isinstance(candidate, dict):
                    raise ValueError
                if name == "dbip" and candidate.get("errorCode") == "OVER_QUERY_LIMIT":
                    raw = {"errorCode": "OVER_QUERY_LIMIT", "error": "maximum number of queries per day exceeded"}
                    self.consecutive_timeouts[name] = 0
                    self.cooldown[name] = monotonic() + 3600
                    self.cooldown_status[name] = "rate_limited"
                    status = "rate_limited"
                else:
                    data = normalize_quality(name, candidate)
                    if ipaddress.ip_address(data.get("ip", "")).compressed != ip:
                        raise ValueError
                    raw = candidate
                    status = "no_location" if name == "dbip" and not data.get("country") else "passed"
            if status in {"passed", "no_location"}:
                self.consecutive_timeouts[name] = 0
                self.cooldown[name] = 0.0
                self.cooldown_status[name] = "rate_limited"
                self.auth_failed_keys.pop(name, None)
        except httpx.HTTPStatusError as exc:
            self.consecutive_timeouts[name] = 0
            if exc.response.status_code in {401, 403}:
                status = "provider_auth"
                if key:
                    self.auth_failed_keys[name] = _key_digest(key)
                else:
                    self.cooldown[name] = monotonic() + NEGATIVE_CACHE_TTL_SECONDS
                    self.cooldown_status[name] = "provider_auth"
            else:
                status = "http_error"
        except (TimeoutError, httpx.TimeoutException):
            status = "timeout"
            self.consecutive_timeouts[name] += 1
            if self.consecutive_timeouts[name] >= 3:
                self.consecutive_timeouts[name] = 0
                self.cooldown[name] = monotonic() + 45
                self.cooldown_status[name] = "timeout_cooldown"
        except httpx.HTTPError as exc:
            self.consecutive_timeouts[name] = 0
            is_tls = False
            cur: BaseException | None = exc
            while cur is not None:
                if isinstance(cur, ssl.SSLError):
                    is_tls = True
                    break
                cur = cur.__cause__ or cur.__context__
            if not is_tls:
                msg = str(exc).lower()
                is_tls = "ssl" in msg or "tls" in msg
            status = "tls_failed" if is_tls else "network_error"
        except (ValueError, TypeError, OverflowError):
            self.consecutive_timeouts[name] = 0
            status = "invalid_data"
            data = {}
        await self.store.run_async(self.store.save_quality, ip, name, status, data, raw)
        return status, 1
