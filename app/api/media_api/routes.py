import uuid
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from pydantic import BaseModel

from . import settings as settings_module
from .records import FormLimitReached, Records, new_asset_id
from .storage import Storage

settings = settings_module.load()
records = Records(settings)
storage = Storage(settings)
app = FastAPI(title="Media API")


def current_owner() -> str:
    # Replaced by the Cognito token's subject once the API sits behind the ALB.
    return settings.test_owner_id


Owner = Annotated[str, Depends(current_owner)]
OutputName = Annotated[str, Path(pattern=r"^[a-z0-9_-]{1,32}$")]


class NewAsset(BaseModel):
    media_type: Literal["image", "video"]


def _iso(epoch) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _view(record: dict) -> dict:
    view = {
        "asset_id": record["asset_id"],
        "status": record["status"],
        "media_type": record["media_type"],
        "created_at": record["created_at"],
    }
    if record["status"] == "PENDING":
        view["upload_expires_at"] = _iso(record["form_expires_at"])
    if "updated_at" in record:
        view["updated_at"] = record["updated_at"]
    if "reason" in record:
        view["reason"] = record["reason"]
    if record["status"] == "READY":
        view["outputs"] = sorted(record.get("outputs", {}))
    return view


def _owned(owner: str, asset_id: uuid.UUID) -> dict:
    record = records.get(owner, str(asset_id))
    if record is None:
        raise HTTPException(status_code=404, detail="asset not found")
    return record


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.post("/assets", status_code=201)
def create_asset(body: NewAsset, owner: Owner) -> dict:
    asset_id = new_asset_id()
    key = f"incoming/{owner}/{asset_id}"
    try:
        record = records.create_pending(owner, asset_id, body.media_type, key)
    except FormLimitReached as limit:
        raise HTTPException(
            status_code=429, detail=str(limit), headers={"Retry-After": str(limit.retry_after)}
        ) from None
    upload = storage.upload_form(key, record["max_bytes"])
    return {**_view(record), "max_bytes": record["max_bytes"], "upload": upload}


@app.get("/assets")
def list_assets(
    owner: Owner,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    after: uuid.UUID | None = None,
) -> dict:
    items, next_after = records.list(owner, limit, str(after) if after else None)
    return {"assets": [_view(item) for item in items], "next_after": next_after}


@app.get("/assets/{asset_id}")
def get_asset(asset_id: uuid.UUID, owner: Owner) -> dict:
    return _view(_owned(owner, asset_id))


@app.get("/assets/{asset_id}/outputs/{name}")
def get_output(asset_id: uuid.UUID, name: OutputName, owner: Owner) -> dict:
    record = _owned(owner, asset_id)
    key = record.get("outputs", {}).get(name) if record["status"] == "READY" else None
    if not isinstance(key, str) or not key.startswith(f"processed/{record['asset_id']}/"):
        raise HTTPException(status_code=404, detail="output not found")
    return {"url": storage.download_url(key), "expires_in": settings.download_seconds}
