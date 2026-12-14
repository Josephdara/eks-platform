"""Prepares the work DLQ for redrive.

Reads every DLQ message, sets FAILED where retries are confirmed exhausted, makes the
messages visible again and ends with a verdict: ready, not-ready or empty. It never
deletes, sends or redrives messages. Exits 0 for ready or empty, 1 otherwise.
"""
import argparse
import json
import os
import sys
import time
from collections import Counter

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .records import Records
from .settings import Settings
from .worker import SOURCE_KEY

READ_VISIBILITY_SECONDS = 120


def _settings() -> Settings:
    values = {}
    for name in ("AWS_REGION", "ASSETS_TABLE", "ASSET_BUCKET", "WORK_DLQ_URL"):
        values[name] = os.environ.get(name, "")
        if not values[name]:
            raise RuntimeError(f"{name} is not set")
    return Settings(
        region=values["AWS_REGION"], table_name=values["ASSETS_TABLE"], bucket_name=values["ASSET_BUCKET"],
        queue_url=values["WORK_DLQ_URL"], clamd_socket="", scan_dir="",
    )


class Reconciler:
    def __init__(self, settings: Settings, pause_seconds: int):
        self._settings = settings
        self._pause_seconds = pause_seconds
        self._records = Records(settings)
        self._sqs = boto3.client("sqs", region_name=settings.region)
        self._s3 = boto3.client("s3", region_name=settings.region)

    def run(self) -> int:
        receipts: dict[str, str] = {}
        results = []
        try:
            while True:
                messages = self._sqs.receive_message(
                    QueueUrl=self._settings.queue_url,
                    MaxNumberOfMessages=10,
                    VisibilityTimeout=READ_VISIBILITY_SECONDS,
                    WaitTimeSeconds=2,
                ).get("Messages", [])
                new = [message for message in messages if message["MessageId"] not in receipts]
                for message in messages:
                    receipts[message["MessageId"]] = message["ReceiptHandle"]
                if not new:
                    break
                for message in new:
                    result = self._reconcile(message)
                    print(json.dumps(result), flush=True)
                    results.append(result)
        except (BotoCoreError, ClientError) as error:
            results.append({"action": "error", "detail": str(error), "safe": False})
        finally:
            still_hidden = self._show_again(receipts)

        actions = Counter(result["action"] for result in results)
        if not results and not still_hidden:
            verdict = "empty"
        elif all(result["safe"] for result in results) and not still_hidden:
            verdict = "ready"
        else:
            verdict = "not-ready"
        print(json.dumps({
            "summary": True,
            "messages": len(receipts),
            "actions": dict(sorted(actions.items())),
            "still_hidden": still_hidden,
            "verdict": verdict,
        }), flush=True)
        return 0 if verdict in ("ready", "empty") else 1

    def _show_again(self, receipts: dict[str, str]) -> list[str]:
        """A redrive is not documented to move hidden messages, so every message read is made visible."""
        failed = []
        for message_id, receipt in receipts.items():
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self._settings.queue_url, ReceiptHandle=receipt, VisibilityTimeout=0
                )
            except (BotoCoreError, ClientError):
                failed.append(message_id)
        return failed

    def _reconcile(self, message: dict) -> dict:
        result = {"message_id": message["MessageId"]}
        try:
            return self._classify(message, result)
        except (BotoCoreError, ClientError) as error:
            return {**result, "action": "error", "detail": str(error), "safe": False}

    def _classify(self, message: dict, result: dict) -> dict:
        def done(action: str, safe: bool, **extra) -> dict:
            return {**result, **extra, "action": action, "safe": safe}

        try:
            detail = json.loads(message["Body"])["detail"]
            key, version = detail["object"]["key"], detail["object"]["version-id"]
        except (ValueError, KeyError, TypeError):
            return done("unreadable", False)
        result.update(key=key, version=version)

        match = SOURCE_KEY.fullmatch(key)
        if not match:
            return done("not-an-asset-key", True)
        owner_id, asset_id = match.groups()
        record = self._records.get(owner_id, asset_id)
        if record is None:
            return done("no-record", True)

        status = record["status"]
        result["status_before"] = status
        bound = record.get("source_version")
        if status in ("READY", "REJECTED"):
            return done("terminal", True)
        if bound is not None and bound != version:
            return done("other-version", True, bound_version=bound)
        if status == "FAILED":
            return done("already-failed", True)

        if status == "PROCESSING":
            recorded = record.get("work_message_id")
            if recorded != message["MessageId"]:
                return done("stale-message", True, work_message_id=recorded)
            if int(record.get("lease_expires_at", 0)) >= int(time.time()):
                return done("lease-active", False, lease_expires_at=int(record["lease_expires_at"]))
            self._pause()
            if self._records.fail_processing(owner_id, asset_id, version, message["MessageId"]):
                return done("set-failed", True)
            return self._changed(done, owner_id, asset_id)

        if status == "PENDING":
            if record.get("source_key") != key:
                return done("key-mismatch", False, source_key=record.get("source_key"))
            try:
                self._s3.head_object(Bucket=self._settings.bucket_name, Key=key, VersionId=version)
            except ClientError as error:
                return done("version-unconfirmed", False, detail=error.response["Error"]["Code"])
            self._pause()
            if self._records.fail_pending(owner_id, asset_id, key, version):
                return done("set-failed", True)
            return self._changed(done, owner_id, asset_id)

        return done("unknown-status", False)

    def _changed(self, done, owner_id: str, asset_id: str) -> dict:
        record = self._records.get(owner_id, asset_id)
        return done("changed-meanwhile", False, status_now=record["status"] if record else None)

    def _pause(self) -> None:
        if self._pause_seconds:
            print(f"drill pause: waiting {self._pause_seconds} s before the update", file=sys.stderr, flush=True)
            time.sleep(self._pause_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m media_worker.reconcile", description=__doc__.splitlines()[0])
    parser.add_argument("--pause-before-update", type=int, default=0, metavar="SECONDS",
                        help="drill option: wait between reading a record and updating it")
    args = parser.parse_args()
    if args.pause_before_update < 0:
        parser.error("--pause-before-update must not be negative")
    return Reconciler(_settings(), args.pause_before_update).run()


if __name__ == "__main__":
    sys.exit(main())
