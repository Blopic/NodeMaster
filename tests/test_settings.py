import pytest
from pydantic import ValidationError

from nodemaster.config import Settings


def test_download_and_latency_settings_have_safe_defaults_and_bounds():
    settings = Settings()
    assert settings.latency_metric == 'tcp'
    assert settings.download_bytes == 262144
    assert settings.download_duration == 2.5
    assert settings.download_concurrency == 3
    assert settings.two_stage_speedtest is True

    Settings(download_bytes=10_485_760, download_duration=15, download_concurrency=10)
    Settings(two_stage_speedtest=False)
    with pytest.raises(ValidationError):
        Settings(latency_metric='http')
    with pytest.raises(ValidationError):
        Settings(download_bytes=10_485_761)
    with pytest.raises(ValidationError):
        Settings(download_duration=0.49)
    with pytest.raises(ValidationError):
        Settings(download_concurrency=11)
