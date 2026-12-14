import os
from dataclasses import dataclass


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


@dataclass(frozen=True)
class Settings:
    region: str
    table_name: str
    bucket_name: str
    queue_url: str
    clamd_socket: str
    scan_dir: str
    port: int = 8080
    lease_seconds: int = 90
    heartbeat_seconds: int = 30
    # The message must stay hidden until after the lease expires, so a lapsed
    # lease is noticed by the next receive rather than racing it.
    visibility_margin_seconds: int = 30
    max_backoff_seconds: int = 300
    tool_timeout_seconds: int = 60
    # Longer than clamd's default MaxScanTime of 120 s, so clamd reports first.
    scan_timeout_seconds: int = 150
    max_pixels: int = 40_000_000
    preview_size: int = 512


def load() -> Settings:
    return Settings(
        region=_required("AWS_REGION"),
        table_name=_required("ASSETS_TABLE"),
        bucket_name=_required("ASSET_BUCKET"),
        queue_url=_required("WORK_QUEUE_URL"),
        clamd_socket=os.environ.get("CLAMD_SOCKET", "/run/clamav/clamd.sock"),
        scan_dir=os.environ.get("SCAN_DIR", "/scan"),
    )
