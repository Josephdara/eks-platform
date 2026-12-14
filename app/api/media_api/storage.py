import boto3
from botocore.config import Config

from .settings import Settings


class Storage:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._s3 = boto3.client("s3", region_name=settings.region, config=Config(signature_version="s3v4"))

    def upload_form(self, key: str, max_bytes: int) -> dict:
        """A POST form for exactly this key. The minimum of 1 byte keeps empty
        objects out, because the cleanup lifecycle rule only matches non-empty ones."""
        return self._s3.generate_presigned_post(
            Bucket=self._settings.bucket_name,
            Key=key,
            Conditions=[["eq", "$key", key], ["content-length-range", 1, max_bytes]],
            ExpiresIn=self._settings.form_seconds,
        )

    def download_url(self, key: str) -> str:
        return self._s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._settings.bucket_name, "Key": key},
            ExpiresIn=self._settings.download_seconds,
        )
