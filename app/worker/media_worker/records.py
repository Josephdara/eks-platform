import time
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from .settings import Settings

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


class LostLease(Exception):
    """Another attempt owns the asset now; this one must not publish."""


def _timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _values(values: dict) -> dict:
    return {name: _serializer.serialize(value) for name, value in values.items()}


def _conditional_failure(error: ClientError) -> bool:
    return error.response["Error"]["Code"] == "ConditionalCheckFailedException"


class Records:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._table = settings.table_name
        self._ddb = boto3.client("dynamodb", region_name=settings.region)

    def _key(self, owner_id: str, asset_id: str) -> dict:
        return {"owner_id": {"S": owner_id}, "asset_id": {"S": asset_id}}

    def get(self, owner_id: str, asset_id: str) -> dict | None:
        response = self._ddb.get_item(TableName=self._table, Key=self._key(owner_id, asset_id), ConsistentRead=True)
        if "Item" not in response:
            return None
        return {name: _deserializer.deserialize(value) for name, value in response["Item"].items()}

    def claim(self, owner_id: str, asset_id: str, version: str, message_id: str, attempt_id: str) -> int | None:
        """Binds or verifies the source version, starts a new attempt and removes the
        pending TTL in one update. Returns the lease expiry, or None if the asset is
        not claimable."""
        now = int(time.time())
        lease = now + self._settings.lease_seconds
        try:
            self._ddb.update_item(
                TableName=self._table,
                Key=self._key(owner_id, asset_id),
                UpdateExpression=(
                    "SET #status = :processing, source_version = :version, attempt_id = :attempt,"
                    " work_message_id = :message, lease_expires_at = :lease, updated_at = :updated"
                    " REMOVE expires_at, reason"
                ),
                ConditionExpression=(
                    "attribute_exists(asset_id)"
                    " AND (attribute_not_exists(source_version) OR source_version = :version)"
                    " AND (#status IN (:pending, :failed) OR (#status = :processing AND lease_expires_at < :now))"
                ),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=_values({
                    ":processing": "PROCESSING",
                    ":pending": "PENDING",
                    ":failed": "FAILED",
                    ":version": version,
                    ":attempt": attempt_id,
                    ":message": message_id,
                    ":lease": lease,
                    ":updated": _timestamp(now),
                    ":now": now,
                }),
            )
        except ClientError as error:
            if _conditional_failure(error):
                return None
            raise
        return lease

    def renew(self, owner_id: str, asset_id: str, attempt_id: str) -> int:
        now = int(time.time())
        lease = now + self._settings.lease_seconds
        self._owned_update(
            owner_id, asset_id, attempt_id, now,
            "SET lease_expires_at = :lease",
            {":lease": lease},
        )
        return lease

    def release(self, owner_id: str, asset_id: str, attempt_id: str) -> None:
        now = int(time.time())
        try:
            self._ddb.update_item(
                TableName=self._table,
                Key=self._key(owner_id, asset_id),
                UpdateExpression="SET lease_expires_at = :expired, updated_at = :updated",
                ConditionExpression="attempt_id = :attempt AND #status = :processing",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=_values({
                    ":expired": 0,
                    ":updated": _timestamp(now),
                    ":attempt": attempt_id,
                    ":processing": "PROCESSING",
                }),
            )
        except ClientError as error:
            if not _conditional_failure(error):
                raise

    def finish(self, owner_id: str, asset_id: str, attempt_id: str, status: str,
               outputs: dict | None = None, reason: str | None = None) -> None:
        """Records a terminal state, only while this attempt holds a valid lease."""
        now = int(time.time())
        assignments = ["#status = :status", "updated_at = :updated"]
        values = {":status": status, ":updated": _timestamp(now)}
        if outputs is not None:
            assignments.append("outputs = :outputs")
            values[":outputs"] = outputs
        if reason is not None:
            assignments.append("reason = :reason")
            values[":reason"] = reason
        self._owned_update(
            owner_id, asset_id, attempt_id, now,
            "SET " + ", ".join(assignments) + " REMOVE lease_expires_at",
            values,
        )

    def _owned_update(self, owner_id: str, asset_id: str, attempt_id: str, now: int,
                      expression: str, values: dict) -> None:
        try:
            self._ddb.update_item(
                TableName=self._table,
                Key=self._key(owner_id, asset_id),
                UpdateExpression=expression,
                ConditionExpression="attempt_id = :attempt AND #status = :processing AND lease_expires_at >= :now",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=_values({
                    **values, ":attempt": attempt_id, ":processing": "PROCESSING", ":now": now,
                }),
            )
        except ClientError as error:
            if _conditional_failure(error):
                raise LostLease() from None
            raise

    def fail_processing(self, owner_id: str, asset_id: str, version: str, message_id: str) -> bool:
        """Sets FAILED after the recorded work message exhausted its receives and its lease lapsed."""
        now = int(time.time())
        return self._conditional_update(
            owner_id, asset_id,
            "SET #status = :failed, reason = :reason, updated_at = :updated REMOVE lease_expires_at",
            "#status = :processing AND source_version = :version AND work_message_id = :message"
            " AND lease_expires_at < :now",
            {
                ":failed": "FAILED", ":reason": "retries-exhausted", ":updated": _timestamp(now),
                ":processing": "PROCESSING", ":version": version, ":message": message_id, ":now": now,
            },
        )

    def fail_pending(self, owner_id: str, asset_id: str, source_key: str, version: str) -> bool:
        """Sets FAILED for an asset whose every receive failed before the first claim: binds
        the version and removes the pending TTL, only while no worker has claimed it."""
        now = int(time.time())
        return self._conditional_update(
            owner_id, asset_id,
            "SET #status = :failed, source_version = :version, reason = :reason, updated_at = :updated"
            " REMOVE expires_at",
            "#status = :pending AND source_key = :key"
            " AND attribute_not_exists(source_version) AND attribute_not_exists(attempt_id)",
            {
                ":failed": "FAILED", ":reason": "retries-exhausted", ":updated": _timestamp(now),
                ":pending": "PENDING", ":key": source_key, ":version": version,
            },
        )

    def _conditional_update(self, owner_id: str, asset_id: str, expression: str, condition: str,
                            values: dict) -> bool:
        try:
            self._ddb.update_item(
                TableName=self._table,
                Key=self._key(owner_id, asset_id),
                UpdateExpression=expression,
                ConditionExpression=condition,
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=_values(values),
            )
        except ClientError as error:
            if _conditional_failure(error):
                return False
            raise
        return True
