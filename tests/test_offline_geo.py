import gzip
import shutil
from pathlib import Path

import httpx
import pytest

from nodemaster.offline_geo import (ASN_FILENAME, COUNTRY_FILENAME, OfflineGeoDatabase,
    database_status, download_mmdb, update_databases)

FIXTURES = Path(__file__).parent / "fixtures" / "offline_geo"


def test_missing_offline_database_is_safe(tmp_path):
    db = OfflineGeoDatabase(tmp_path / "geo")
    assert db.lookup("8.8.8.8") is None
    assert db.status.available is False
    assert database_status(tmp_path / "geo")["available"] is False


def test_lookup_normalizes_country_and_asn_from_mmdb_readers(tmp_path, monkeypatch):
    db = OfflineGeoDatabase(tmp_path / "geo")
    db.country_path.parent.mkdir()
    db.country_path.touch()
    db.asn_path.touch()

    class Reader:
        def __init__(self, value):
            self.value = value

        def get(self, _ip):
            return self.value

    monkeypatch.setattr(db, "_reader", lambda kind: Reader(
        {"country": {"iso_code": "sg"}, "city": {"names": {"en": "Singapore"}}}
        if kind == "country" else
        {"autonomous_system_number": 64500, "autonomous_system_organization": "Fixture ISP"}))
    result = db.lookup("8.8.8.8")
    assert result == {"ip": "8.8.8.8", "country": "SG", "city": "Singapore", "asn": "AS64500", "isp": "Fixture ISP"}


def test_download_mmdb_decompresses_and_replaces_atomically(tmp_path, monkeypatch):
    payload = b"fixture-mmdb" * 20

    def handler(_request):
        return httpx.Response(200, content=gzip.compress(payload))

    class Metadata:
        database_type = "DB-IP Country"
        build_epoch = 1

    class Reader:
        def metadata(self):
            return Metadata()

        def close(self):
            pass

        def get(self, _ip):
            return None

    class Module:
        @staticmethod
        def open_database(_path):
            return Reader()

    monkeypatch.setattr("nodemaster.offline_geo._module", lambda: Module)
    target = tmp_path / "geo" / "dbip-country-lite.mmdb"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert download_mmdb("https://example.test/fixture.mmdb.gz", target, client=client) == target
    assert target.read_bytes() == payload
    assert not list(target.parent.glob(target.name + ".*"))


def test_real_small_mmdb_fixtures_are_validated_and_looked_up(tmp_path):
    directory = tmp_path / "geo"
    directory.mkdir()
    shutil.copyfile(FIXTURES / "GeoIP2-Country-Test.mmdb", directory / COUNTRY_FILENAME)
    shutil.copyfile(FIXTURES / "GeoLite2-ASN-Test.mmdb", directory / ASN_FILENAME)
    db = OfflineGeoDatabase(directory)
    assert db.status.country is True
    assert db.status.asn is True
    country = db.lookup("81.2.69.160")
    asn = db.lookup("1.128.0.1")
    assert country["country"] == "GB"
    assert asn["asn"] == "AS1221"
    status = database_status(directory)
    assert status["databases"]["country"]["metadata"]["database_type"] == "GeoIP2-Country"
    assert status["source"]["country"].startswith("https://db-ip.com/")
    assert "CC BY 4.0" in status["license"]
    db.close()


def test_corrupt_mmdb_is_reported_unavailable(tmp_path):
    directory = tmp_path / "geo"
    directory.mkdir()
    (directory / COUNTRY_FILENAME).write_bytes(b"broken")
    status = database_status(directory)
    assert status["available"] is False
    assert status["country"] is False
    assert "country" in status["errors"]


def test_update_validates_before_replace_and_reopens_existing_database(tmp_path):
    directory = tmp_path / "geo"
    directory.mkdir()
    country_path = directory / COUNTRY_FILENAME
    country_fixture = (FIXTURES / "GeoIP2-Country-Test.mmdb").read_bytes()
    asn_fixture = (FIXTURES / "GeoLite2-ASN-Test.mmdb").read_bytes()
    country_path.write_bytes(country_fixture)
    db = OfflineGeoDatabase(directory)
    assert db.lookup("81.2.69.160")["country"] == "GB"

    def handler(request):
        if "country" in request.url.path:
            return httpx.Response(200, content=gzip.compress(asn_fixture))
        return httpx.Response(200, content=gzip.compress(asn_fixture))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = update_databases(directory, month="2026-12", client=client, database=db)
    assert country_path.read_bytes() == country_fixture
    assert result["errors"]["country"]
    assert result["status"]["country"] is True
    assert result["status"]["asn"] is True
    assert db.lookup("81.2.69.160")["country"] == "GB"
    db.close()


def test_oversized_stream_does_not_replace_existing_database(tmp_path, monkeypatch):
    target = tmp_path / "geo" / COUNTRY_FILENAME
    target.parent.mkdir()
    target.write_bytes(b"old validated database")
    monkeypatch.setattr("nodemaster.offline_geo.MAX_COMPRESSED_BYTES", 4)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"12345"))) as client:
        try:
            download_mmdb("https://example.test/db.mmdb.gz", target, client=client)
        except ValueError as exc:
            assert "超过大小限制" in str(exc)
        else:
            raise AssertionError("oversized download should be rejected")
    assert target.read_bytes() == b"old validated database"
    assert not list(target.parent.glob(target.name + ".*"))


def test_oversized_expanded_database_does_not_replace_existing_database(tmp_path, monkeypatch):
    target = tmp_path / "geo" / COUNTRY_FILENAME
    target.parent.mkdir()
    target.write_bytes(b"old validated database")
    monkeypatch.setattr("nodemaster.offline_geo.MAX_DATABASE_BYTES", 4)
    packed = gzip.compress(b"expanded payload")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=packed))) as client:
        with pytest.raises(ValueError, match="解压后超过大小限制"):
            download_mmdb("https://example.test/db.mmdb.gz", target, client=client)
    assert target.read_bytes() == b"old validated database"
    assert not list(target.parent.glob(target.name + ".*"))
