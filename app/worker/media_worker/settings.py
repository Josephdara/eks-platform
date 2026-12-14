import os
from dataclasses import dataclass


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _seconds(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    if not raw.isdigit():
        raise RuntimeError(f"{name} must be a whole number of seconds")
    return int(raw)


def _flag(name: str) -> bool:
    raw = os.environ.get(name, "").lower()
    if raw not in ("", "true", "false"):
        raise RuntimeError(f"{name} must be true or false")
    return raw == "true"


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
    # Must match the pod's terminationGracePeriodSeconds.
    shutdown_grace_seconds: int = 300
    # Time left after a shutdown release to update the record and the message.
    shutdown_margin_seconds: int = 30
    tool_timeout_seconds: int = 60
    # Longer than clamd's default MaxScanTime of 120 s, so clamd reports first.
    scan_timeout_seconds: int = 150
    max_pixels: int = 40_000_000
    preview_size: int = 512
    # Recovery drill switches. All off in normal operation.
    test_pause_first_attempt_seconds: int = 0
    test_extra_job_seconds: int = 0
    test_scanner_unavailable: bool = False

    def test_switches(self) -> dict[str, int]:
        switches = {
            "TEST_PAUSE_FIRST_ATTEMPT_SECONDS": self.test_pause_first_attempt_seconds,
            "TEST_EXTRA_JOB_SECONDS": self.test_extra_job_seconds,
            "TEST_SCANNER_UNAVAILABLE": int(self.test_scanner_unavailable),
        }
        return {name: value for name, value in switches.items() if value}


def _check(settings: Settings) -> None:
    if settings.lease_seconds < 1 or settings.max_backoff_seconds < 1:
        raise RuntimeError("LEASE_SECONDS and MAX_BACKOFF_SECONDS must be at least 1")
    if not 1 <= settings.heartbeat_seconds * 2 < settings.lease_seconds:
        raise RuntimeError("HEARTBEAT_SECONDS must be under half of LEASE_SECONDS")
    if settings.shutdown_grace_seconds <= settings.shutdown_margin_seconds:
        raise RuntimeError(f"SHUTDOWN_GRACE_SECONDS must be over {settings.shutdown_margin_seconds}")
    pause = settings.test_pause_first_attempt_seconds
    if pause and pause <= settings.lease_seconds + settings.visibility_margin_seconds:
        raise RuntimeError("TEST_PAUSE_FIRST_ATTEMPT_SECONDS must outlast the lease and the visibility margin")


def load() -> Settings:
    settings = Settings(
        region=_required("AWS_REGION"),
        table_name=_required("ASSETS_TABLE"),
        bucket_name=_required("ASSET_BUCKET"),
        queue_url=_required("WORK_QUEUE_URL"),
        clamd_socket=os.environ.get("CLAMD_SOCKET", "/run/clamav/clamd.sock"),
        scan_dir=os.environ.get("SCAN_DIR", "/scan"),
        lease_seconds=_seconds("LEASE_SECONDS", 90),
        heartbeat_seconds=_seconds("HEARTBEAT_SECONDS", 30),
        visibility_margin_seconds=_seconds("VISIBILITY_MARGIN_SECONDS", 30),
        max_backoff_seconds=_seconds("MAX_BACKOFF_SECONDS", 300),
        shutdown_grace_seconds=_seconds("SHUTDOWN_GRACE_SECONDS", 300),
        test_pause_first_attempt_seconds=_seconds("TEST_PAUSE_FIRST_ATTEMPT_SECONDS", 0),
        test_extra_job_seconds=_seconds("TEST_EXTRA_JOB_SECONDS", 0),
        test_scanner_unavailable=_flag("TEST_SCANNER_UNAVAILABLE"),
    )
    _check(settings)
    return settings
