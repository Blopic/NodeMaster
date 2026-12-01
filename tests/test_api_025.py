from fastapi.testclient import TestClient

import nodemaster.api as api_module
from nodemaster.api import create_app
from tests.test_release_023 import save_cdn_result


def test_offline_geo_status_endpoint_reports_missing_database_without_network(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/quality/offline-geo")
        assert response.status_code == 200
        data = response.json()
        assert data["available"] is False
        assert data["country"] is False
        assert data["asn"] is False


def test_settings_response_contains_offline_geo_status(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/settings")
        assert response.status_code == 200
        assert response.json()["offline_geo"]["available"] is False


def test_offline_geo_update_uses_local_updater_and_returns_attribution(tmp_path, monkeypatch):
    observed = {}

    def update(directory, *, database=None):
        observed["directory"] = directory
        observed["database"] = database
        return {"updated": {"country": {"month": "2026-11"}}, "errors": {"asn": "fixture failure"}}

    monkeypatch.setattr(api_module, "update_databases", update, raising=False)
    with TestClient(create_app(tmp_path)) as client:
        response = client.post("/api/quality/offline-geo/update")
        assert response.status_code == 200
        assert observed["directory"] == tmp_path / "geo"
        assert observed["database"] is client.app.state.quality_service.offline_geo
        data = response.json()
        assert data["update"]["updated"]["country"]["month"] == "2026-11"
        assert data["source_label"] == "DB-IP Lite MMDB"
        assert data["source"]["country"].startswith("https://db-ip.com/")
        assert "CC BY 4.0" in data["license"]


def test_region_latency_presets_are_persisted_in_data_directory(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        saved = client.put("/api/region-latency-presets", json={"presets": [{"name": "华南", "value": "HK：100，UK:330"}]})
        assert saved.status_code == 200
        assert client.get("/api/region-latency-presets").json() == {"presets": [{"name": "华南", "value": "HK：100，UK:330"}]}
        assert client.put("/api/nodes/filter-preset?workspace=cdn", json={"filters": {"country": ["HK"]}}).status_code == 200
        assert client.get("/api/nodes/filter-preset?workspace=cdn").json()["filters"] == {"country": ["HK"]}
        assert client.put("/api/suggestions/filter-preset?group=cdn", json={"mode": "combined", "filters": {"country": ["HK"]}}).status_code == 200
        assert client.get("/api/suggestions/filter-preset?group=cdn").json()["filters"] == {"country": ["HK"]}


def test_suggestion_modes_preserve_empty_region_filter_diagnostics(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        node_id = client.post("/api/import", json={"kind": "cdn", "content": "192.0.2.1"}).raise_for_status().json()["ids"][0]
        app.state.store.save_quality("192.0.2.1", "dbip", "passed", {"country": "KR"}, {})
        save_cdn_result(app.state.store, node_id, 185, "ICN")

        for mode, per_region_limit in (("latency", 1), ("combined", None)):
            params = {"group": "cdn", "mode": mode, "region_latency_limits": "KR:160"}
            if per_region_limit is not None:
                params["per_region_limit"] = per_region_limit
            response = client.get("/api/suggestions", params=params).raise_for_status().json()
            assert response["items"] == []
            assert response["filter_diagnostics"]["regions"][0]["min_latency"] == 185
