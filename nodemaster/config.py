from ipaddress import IPv6Address, ip_address
import os
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit

from ._compat_pydantic import (
    CompatBaseModel as BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from .nodes import clean_host

_NUMERIC_HOST_LABEL = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def resolve_data_dir(data_dir: str | os.PathLike[str] | None = None) -> Path:
    """Resolve an explicit path or NODEMASTER_DATA_DIR consistently against the package root."""
    if data_dir is not None:
        return Path(data_dir).resolve()
    raw = os.environ.get("NODEMASTER_DATA_DIR", "").strip()
    if not raw:
        return (PACKAGE_ROOT / "runtime").resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = PACKAGE_ROOT / candidate
    return candidate.resolve()


def _default_int_env(name: str, fallback: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return fallback
    return max(minimum, min(maximum, value))


class PositiveWeights(BaseModel):
    @model_validator(mode="after")
    def positive(self):
        if not any(self.model_dump().values()):
            raise ValueError("至少配置一个大于零的权重")
        return self


class Weights(PositiveWeights):
    latency: float = Field(35, ge=0, le=100)
    speed: float = Field(25, ge=0, le=100)
    success: float = Field(30, ge=0, le=100)
    jitter: float = Field(10, ge=0, le=100)


class RecommendationWeights(PositiveWeights):
    stability: float = Field(35, ge=0, le=100)
    speed: float = Field(25, ge=0, le=100)
    latency: float = Field(25, ge=0, le=100)
    quality: float = Field(15, ge=0, le=100)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connect_timeout: float = Field(3, ge=0.05, le=20)
    request_timeout: float = Field(5, ge=0.05, le=30)
    probe_timeout: float = Field(20, ge=0.1, le=90)
    retries: int = Field(1, ge=0, le=3)
    retry_delay: float = Field(0.3, ge=0, le=10)
    attempts: int = Field(2, ge=1, le=8)
    cdn_concurrency: int = Field(
        default_factory=lambda: _default_int_env("NODEMASTER_DEFAULT_CDN_CONCURRENCY", 10, 1, 50),
        ge=1,
        le=50,
    )
    download_concurrency: int = Field(
        default_factory=lambda: _default_int_env("NODEMASTER_DEFAULT_DOWNLOAD_CONCURRENCY", 3, 1, 10),
        ge=1,
        le=10,
    )
    turn_concurrency: int = Field(
        default_factory=lambda: _default_int_env("NODEMASTER_DEFAULT_TURN_CONCURRENCY", 6, 1, 20),
        ge=1,
        le=20,
    )
    max_candidates: int = Field(32, ge=1, le=256)
    cdn_domain: str = "speed.cloudflare.com"
    cdn_sni: str = ""
    cdn_host: str = ""
    cdn_scheme: Literal["http", "https"] = "https"
    cdn_port: int = Field(443, ge=1, le=65535)
    cdn_path: str = Field("/__down?bytes=262144", max_length=1500)
    download_bytes: int = Field(262144, ge=1, le=10_485_760)
    download_duration: float = Field(2.5, ge=0.5, le=15)
    latency_metric: Literal["tcp", "ttfb"] = "ttfb"
    cdn_direct_probe: bool = True
    two_stage_speedtest: bool = True
    relay_mode: Literal["echo", "stun", "tcp"] = "tcp"
    relay_host: str = ""
    relay_port: int = Field(9000, ge=1, le=65535)
    relay_echo_timeout: float = Field(1.5, ge=0.05, le=15)
    relay_tcp_host: str = "1.1.1.1"
    relay_tcp_port: int = Field(80, ge=1, le=65535)
    relay_tcp_probe: Literal["auto", "http", "tls", "http_ip"] = "auto"
    relay_tcp_path: str = Field("/", max_length=1500)
    weights: Weights = Field(default_factory=Weights)
    recommendation_weights: RecommendationWeights = Field(default_factory=RecommendationWeights)
    latency_target: float = Field(200, gt=0, le=5000)
    speed_target: float = Field(10, gt=0, le=1000)
    jitter_target: float = Field(40, gt=0, le=1000)
    change_ms: float = Field(20, ge=1, le=2000)
    change_score: float = Field(10, ge=1, le=100)
    top_n: int = Field(20, ge=1, le=500)
    update_policy: Literal["keep", "latest", "successful", "threshold", "top", "archive_stale"] = "top"
    min_recommend_score: float = Field(60, ge=0, le=100)
    stale_days: int = Field(30, ge=1, le=3650)
    fail_cooldown_threshold: int = Field(3, ge=1, le=20)
    fail_quarantine_threshold: int = Field(6, ge=2, le=50)
    cooldown_base_hours: float = Field(12, ge=0.5, le=168)
    quality_cache_hours: int = Field(24, ge=1, le=8760)
    location_priority: Literal["edge_first", "database_first"] = "edge_first"
    quality_retention_days: int = Field(90, ge=1, le=3650)
    quality_timeout: float = Field(10, ge=0.05, le=60)
    source_timeout: float = Field(15, ge=0.05, le=60)
    quality_proxy_url: str = Field("", max_length=1024)
    quality_interval_seconds: float = Field(1.5, ge=1, le=60)
    backup_keep_count: int = Field(3, ge=1, le=50)
    history_retention_days: int = Field(30, ge=1, le=3650)
    quality_ipapi_enabled: bool = False
    quality_ipwhois_enabled: bool = False
    quality_dbip_enabled: bool = True
    quality_cdn_third_party_enabled: bool = False
    quality_location_fallback: bool = True
    quality_turn_type_fallback: bool = True
    auto_test_new: bool = False
    refresh_mode: Literal["append", "replace"] = "append"
    exit_url: str = Field("https://api64.ipify.org?format=json", max_length=1500)

    @field_validator("cdn_domain", "cdn_sni", "cdn_host", "relay_host", "relay_tcp_host")
    @classmethod
    def validate_dns_name(cls, value: str) -> str:
        return clean_host(value) if value else value

    @field_validator("exit_url")
    @classmethod
    def validate_exit_url(cls, value: str) -> str:
        url = value.strip()
        if not url or any(ord(char) < 33 for char in url) or "\\" in url:
            raise ValueError("出口查询地址需为有效的公网 HTTPS 地址")
        part = urlsplit(url)
        try:
            port = part.port
        except ValueError as exc:
            raise ValueError("出口查询地址端口无效") from exc
        raw_host = (part.hostname or "").strip()
        if (part.scheme != "https" or not raw_host or part.fragment
                or part.username is not None or part.password is not None
                or port not in (None, 443)):
            raise ValueError("出口查询地址需为公网 HTTPS 地址（端口 443，无内嵌凭据或片段）")
        try:
            host = clean_host(raw_host)
        except ValueError as exc:
            raise ValueError("出口查询地址需为有效的公网 HTTPS 地址") from exc
        try:
            ip = ip_address(host)
        except ValueError:
            labels = host.split(".")
            if ("." not in host or host.endswith((".localhost", ".local", ".internal"))
                    or all(_NUMERIC_HOST_LABEL.fullmatch(label) for label in labels)):
                raise ValueError("出口查询地址不能使用本地或内网域名") from None
        else:
            if isinstance(ip, IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not (ip.is_global and not (ip.is_multicast or ip.is_reserved)):
                raise ValueError("出口查询地址必须使用公网 IP")
        return url

    @field_validator("quality_proxy_url")
    @classmethod
    def validate_quality_proxy(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        part = urlsplit(value)
        try:
            port = part.port
        except ValueError as exc:
            raise ValueError("代理端口无效") from exc
        if (part.scheme not in {"http", "https", "socks5", "socks5h"}
                or not part.hostname or port not in range(1, 65536)
                or part.path not in {"", "/"} or part.query or part.fragment):
            raise ValueError("代理地址需为有效的 HTTP、HTTPS 或 SOCKS5 地址（含端口）")
        return value

    @field_validator("cdn_domain")
    @classmethod
    def require_domain(cls, value: str) -> str:
        if not value:
            raise ValueError("检测域名不能为空")
        return value

    @field_validator("cdn_path", "relay_tcp_path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//") or "#" in value or any(ord(c) < 33 or ord(c) > 126 for c in value):
            raise ValueError("请输入以 / 开头的请求路径，特殊字符需使用 URL 编码")
        return value

    @model_validator(mode="after")
    def validate_relay_host(self):
        if self.relay_tcp_host:
            try:
                tcp_ip = ip_address(self.relay_tcp_host)
            except ValueError:
                pass
            else:
                if tcp_ip.is_multicast or tcp_ip.is_unspecified or tcp_ip.is_link_local:
                    raise ValueError("TCP 中继验证端点需要可路由的单播地址")
        if self.relay_host:
            try:
                ip = ip_address(self.relay_host)
            except ValueError:
                if self.relay_mode == "echo":
                    raise ValueError("UDP 原样回显需要填写 IP 地址") from None
            else:
                if ip.is_multicast or ip.is_unspecified or ip.is_link_local:
                    raise ValueError("中继验证端点需要可路由的单播地址")
        if self.fail_quarantine_threshold < self.fail_cooldown_threshold:
            raise ValueError("软隔离连续失败阈值不能低于冷却阈值")
        return self
