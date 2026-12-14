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
    cognito_issuer: str
    cognito_client_id: str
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
        cognito_issuer=_required("COGNITO_ISSUER"),
        cognito_client_id=_required("COGNITO_CLIENT_ID"),
    )
    region = re.escape(settings.region)
    if not re.fullmatch(rf"https://cognito-idp\.{region}\.amazonaws\.com/{region}_[A-Za-z0-9]+", settings.cognito_issuer):
        raise RuntimeError("COGNITO_ISSUER must be a user pool issuer in AWS_REGION")
    if not re.fullmatch(r"[A-Za-z0-9]{1,128}", settings.cognito_client_id):
        raise RuntimeError("COGNITO_CLIENT_ID must be 1 to 128 letters or digits")
    return settings
