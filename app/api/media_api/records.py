import random
import secrets
import time
import uuid
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from .settings import Settings

# Slot items share the owner's partition. Asset IDs are hex UUIDs, which sort
# below this prefix, so listing assets is a key range that never reaches them.
SLOT_PREFIX = "slot#"
CLAIM_ATTEMPTS = 3

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


class FormLimitReached(Exception):
    def __init__(self, retry_after: int):
        super().__init__("too many outstanding upload forms")
        self.retry_after = retry_after


def new_asset_id() -> str:
    """UUID version 7 layout: the creation time in milliseconds leads, so IDs sort by age."""
    raw = bytearray((time.time_ns() // 1_000_000).to_bytes(6, "big") + secrets.token_bytes(10))
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def _item(values: dict) -> dict:
    return {name: _serializer.serialize(value) for name, value in values.items()}


def _plain(item: dict) -> dict:
    return {name: _deserializer.deserialize(value) for name, value in item.items()}


class Records:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._table = settings.table_name
        self._ddb = boto3.client("dynamodb", region_name=settings.region)

    def create_pending(self, owner_id: str, asset_id: str, media_type: str, source_key: str) -> dict:
        """Claims one of the owner's form slots and writes the PENDING record in one transaction."""
        now = int(time.time())
        form_expires_at = now + self._settings.form_seconds
        record = {
            "owner_id": owner_id,
            "asset_id": asset_id,
            "status": "PENDING",
            "media_type": media_type,
            "source_key": source_key,
            "max_bytes": self._settings.max_bytes[media_type],
            "created_at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "form_expires_at": form_expires_at,
            "expires_at": form_expires_at + self._settings.dlq_retention_seconds,
        }
        for _ in range(CLAIM_ATTEMPTS):
            slot = self._free_slot(owner_id, now)
            try:
                self._ddb.transact_write_items(
                    TransactItems=[
                        {
                            "Put": {
                                "TableName": self._table,
                                "Item": _item({
                                    "owner_id": owner_id,
                                    "asset_id": slot,
                                    "asset": asset_id,
                                    "form_expires_at": form_expires_at,
                                    "expires_at": form_expires_at,
                                }),
                                "ConditionExpression": "attribute_not_exists(asset_id) OR form_expires_at < :now",
                                "ExpressionAttributeValues": {":now": {"N": str(now)}},
                            }
                        },
                        {
                            "Put": {
                                "TableName": self._table,
                                "Item": _item(record),
                                "ConditionExpression": "attribute_not_exists(asset_id)",
                            }
                        },
                    ]
                )
                return record
            except ClientError as error:
                if error.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
        raise FormLimitReached(retry_after=1)

    def _free_slot(self, owner_id: str, now: int) -> str:
        response = self._ddb.query(
            TableName=self._table,
            KeyConditionExpression="owner_id = :owner AND begins_with(asset_id, :prefix)",
            ExpressionAttributeValues={":owner": {"S": owner_id}, ":prefix": {"S": SLOT_PREFIX}},
            ConsistentRead=True,
        )
        taken = {}
        for item in response["Items"]:
            expires = int(item["form_expires_at"]["N"])
            if expires >= now:
                taken[item["asset_id"]["S"]] = expires
        free = [
            slot
            for number in range(self._settings.max_outstanding_forms)
            if (slot := f"{SLOT_PREFIX}{number:02d}") not in taken
        ]
        if not free:
            raise FormLimitReached(retry_after=min(taken.values()) - now + 1)
        return random.choice(free)

    def get(self, owner_id: str, asset_id: str) -> dict | None:
        response = self._ddb.get_item(
            TableName=self._table,
            Key={"owner_id": {"S": owner_id}, "asset_id": {"S": asset_id}},
            ConsistentRead=True,
        )
        return _plain(response["Item"]) if "Item" in response else None

    def list(self, owner_id: str, limit: int, after: str | None) -> tuple[list[dict], str | None]:
        """Newest first. `after` is the last asset ID of the previous page."""
        request = {
            "TableName": self._table,
            "KeyConditionExpression": "owner_id = :owner AND asset_id < :slots",
            "ExpressionAttributeValues": {":owner": {"S": owner_id}, ":slots": {"S": SLOT_PREFIX}},
            "ScanIndexForward": False,
            "Limit": limit,
        }
        if after:
            request["ExclusiveStartKey"] = {"owner_id": {"S": owner_id}, "asset_id": {"S": after}}
        response = self._ddb.query(**request)
        next_after = response.get("LastEvaluatedKey", {}).get("asset_id", {}).get("S")
        return [_plain(item) for item in response["Items"]], next_after
