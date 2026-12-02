import asyncio
import threading

import httpx
import shutil
from pathlib import Path

from nodemaster.config import Settings
from nodemaster.quality import QualityService
from nodemaster.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "offline_geo"


async def test_quality_store_io_runs_outside_the_event_loop(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "fixture-key"})
    main_thread = threading.current_thread()
    operations = []

    for method_name in ("quality_profile_rows", "save_quality"):
        original = getattr(store, method_name)

        def checked(*args, _method=method_name, _original=original, **kwargs):
            assert threading.current_thread() is not main_thread
            operations.append(_method)
            return _original(*args, **kwargs)

        monkeypatch.setattr(store, method_name, checked)

    async def handler(_request):
        return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await QualityService(store, Settings(quality_dbip_enabled=False), client).check("8.8.8.8")

    assert result["status"] == "passed"
    assert set(operations) == {"quality_profile_rows", "save_quality"}


async def test_concurrent_same_ip_quality_checks_share_upstream_call(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "fixture-key"})
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US", "org": "AS15169 Google"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        service = QualityService(store, Settings(quality_dbip_enabled=False), client)
        first, second = await asyncio.gather(service.check("8.8.8.8"), service.check("8.8.8.8"))
    assert calls == 1
    assert sorted([first["calls"], second["calls"]]) == [0, 1]
    assert {first["providers"]["ipinfo"], second["providers"]["ipinfo"]} == {"cached", "passed"}


async def test_concurrent_shared_provider_failure_is_not_reported_as_cached_success(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "fixture-key"})
    calls = 0

    async def handler(_request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = QualityService(store, Settings(quality_dbip_enabled=False), client)
        first, second = await asyncio.gather(service.check("8.8.8.8"), service.check("8.8.8.8"))
    assert calls == 1
    assert sorted([first["calls"], second["calls"]]) == [0, 1]
    assert first["providers"]["ipinfo"] == second["providers"]["ipinfo"] == "http_error"
    assert first["status"] == second["status"] == "failed"


async def test_offline_country_lookup_succeeds_without_network_and_persists_across_services(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    geo = tmp_path / "geo"
    geo.mkdir()
    shutil.copyfile(FIXTURES / "GeoIP2-Country-Test.mmdb", geo / "dbip-country-lite.mmdb")

    def no_network(_request):
        raise AssertionError("local offline lookup must not call a provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as client:
        first_service = QualityService(store, Settings(quality_dbip_enabled=False), client)
        first = await first_service.check("81.2.69.160")
        second_service = QualityService(store, Settings(quality_dbip_enabled=False), client)
        second = await second_service.check("81.2.69.160")
    assert first["status"] == second["status"] == "passed"
    assert first["calls"] == second["calls"] == 0
    assert first["profile"]["location"]["country"] == "GB"
    assert second["profile"]["location"]["country"] == "GB"
    assert store.quality("81.2.69.160")[0]["provider"] == "offline"


async def test_asn_only_offline_database_is_preserved_as_successful_local_data(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    geo = tmp_path / "geo"
    geo.mkdir()
    shutil.copyfile(FIXTURES / "GeoLite2-ASN-Test.mmdb", geo / "dbip-asn-lite.mmdb")

    def no_network(_request):
        raise AssertionError("local ASN lookup must not call a provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as client:
        service = QualityService(store, Settings(quality_dbip_enabled=False), client)
        result = await service.check("1.128.0.1")
    assert result["status"] == "passed"
    assert result["calls"] == 0
    assert result["profile"]["asn"] == "AS1221"
    assert store.quality("1.128.0.1")[0]["provider"] == "offline"
