import os
import re
from dataclasses import dataclass

MIB = 1024 * 1024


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
    test_owner_id: str
    form_seconds: int = 300
    # A DLQ message keeps its original enqueue time, so an unclaimed record must
    # outlive the form by the DLQ retention period.
    dlq_retention_seconds: int = 14 * 24 * 3600
    max_outstanding_forms: int = 25
    download_seconds: int = 300
    max_bytes = {"image": 10 * MIB, "video": 50 * MIB}


def load() -> Settings:
    settings = Settings(
        region=_required("AWS_REGION"),
        table_name=_required("ASSETS_TABLE"),
        bucket_name=_required("ASSET_BUCKET"),
        test_owner_id=_required("TEST_OWNER_ID"),
    )
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", settings.test_owner_id):
        raise RuntimeError("TEST_OWNER_ID must be 1 to 64 letters, digits or hyphens")
    return settings
