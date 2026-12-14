import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .media import MEDIA_TYPE, Clamd, Rejected, Retry, detect, image_outputs, video_outputs
from .records import LostLease, Records
from .server import Metrics
from .settings import Settings

log = logging.getLogger("worker")

SOURCE_KEY = re.compile(r"incoming/([A-Za-z0-9-]{1,64})/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
FILE_NAMES = {"thumbnail": "thumbnail.jpg", "poster": "poster.jpg", "metadata": "metadata.json"}


class Heartbeat(threading.Thread):
    """Renews the lease and keeps the message hidden until after it, for as long as the job runs."""

    def __init__(self, worker: "Worker", owner_id: str, asset_id: str, attempt_id: str, receipt: str):
        super().__init__(daemon=True)
        self._worker, self._receipt = worker, receipt
        self._ids = (owner_id, asset_id, attempt_id)
        self._stop = threading.Event()
        self.lost = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self._worker.settings.heartbeat_seconds):
            try:
                lease = self._worker.records.renew(*self._ids)
                self._worker.hide(self._receipt, lease)
            except LostLease:
                log.warning("asset=%s attempt=%s lost its lease", self._ids[1], self._ids[2])
                self.lost.set()
                return
            except (BotoCoreError, ClientError) as error:
                log.warning("asset=%s heartbeat failed: %s", self._ids[1], error)

    def stop(self) -> None:
        self._stop.set()
        if self.is_alive():
            self.join()


@dataclass
class Job:
    owner_id: str
    asset_id: str
    attempt_id: str
    receipt: str
    heartbeat: Heartbeat
    released: bool = False


class Worker:
    def __init__(self, settings: Settings, metrics: Metrics, clamd: Clamd):
        self.settings = settings
        self.metrics = metrics
        self.clamd = clamd
        self.records = Records(settings)
        self._s3 = boto3.client("s3", region_name=settings.region)
        self._sqs = boto3.client("sqs", region_name=settings.region)
        self._lock = threading.Lock()
        self._job: Job | None = None

    def release_for_shutdown(self) -> None:
        """Hands the current job back when it cannot finish before the pod is killed."""
        with self._lock:
            job = self._job
            if job is None:
                return
            job.heartbeat.stop()
            try:
                self.records.release(job.owner_id, job.asset_id, job.attempt_id)
                record = self.records.get(job.owner_id, job.asset_id)
                if record and record["status"] == "PROCESSING" and record.get("attempt_id") == job.attempt_id:
                    self._sqs.change_message_visibility(
                        QueueUrl=self.settings.queue_url, ReceiptHandle=job.receipt, VisibilityTimeout=0
                    )
                    job.released = True
                    log.warning("asset=%s attempt=%s released before shutdown", job.asset_id, job.attempt_id)
            except (BotoCoreError, ClientError) as error:
                log.warning("asset=%s shutdown release failed, the lease and visibility will lapse: %s",
                            job.asset_id, error)

    def poll(self) -> None:
        response = self._sqs.receive_message(
            QueueUrl=self.settings.queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        for message in response.get("Messages", []):
            self.handle(message)

    def hide(self, receipt: str, lease_expires_at: int) -> None:
        seconds = max(0, lease_expires_at - int(time.time())) + self.settings.visibility_margin_seconds
        self._sqs.change_message_visibility(
            QueueUrl=self.settings.queue_url, ReceiptHandle=receipt, VisibilityTimeout=seconds
        )

    def _delete(self, receipt: str) -> None:
        self._sqs.delete_message(QueueUrl=self.settings.queue_url, ReceiptHandle=receipt)

    def _tag_for_cleanup(self, key: str, version: str) -> None:
        self._s3.put_object_tagging(
            Bucket=self.settings.bucket_name, Key=key, VersionId=version,
            Tagging={"TagSet": [{"Key": "cleanup", "Value": "true"}]},
        )

    def _discard(self, receipt: str, key: str, version: str, why: str) -> None:
        log.info("key=%s version=%s discarded: %s", key, version, why)
        self._tag_for_cleanup(key, version)
        self._delete(receipt)
        self.metrics.count("discarded")

    def handle(self, message: dict) -> None:
        receipt, message_id = message["ReceiptHandle"], message["MessageId"]
        try:
            detail = json.loads(message["Body"])["detail"]
            key, version = detail["object"]["key"], detail["object"]["version-id"]
        except (ValueError, KeyError, TypeError):
            # Left in place so it reaches the DLQ for inspection.
            log.error("message=%s is not an S3 object event", message_id)
            return

        match = SOURCE_KEY.fullmatch(key)
        if not match:
            self._discard(receipt, key, version, "key is not an asset key")
            return
        owner_id, asset_id = match.groups()
        record = self.records.get(owner_id, asset_id)
        if record is None:
            self._discard(receipt, key, version, "no asset record")
            return

        bound = record.get("source_version")
        status = record["status"]
        if bound is not None and bound != version:
            self._discard(receipt, key, version, f"asset is bound to version {bound}")
            return
        if status in ("READY", "REJECTED"):
            self._discard(receipt, key, version, f"asset is already {status}")
            return
        lease = int(record.get("lease_expires_at", 0))
        if status == "PROCESSING" and lease >= int(time.time()):
            if record.get("work_message_id") != message_id:
                log.info("asset=%s duplicate message=%s deleted; the recorded message drives retries", asset_id, message_id)
                self._delete(receipt)
                self.metrics.count("discarded")
            else:
                self.hide(receipt, lease)
            return

        attempt_id = uuid.uuid4().hex
        lease = self.records.claim(owner_id, asset_id, version, message_id, attempt_id)
        if lease is None:
            log.info("asset=%s was not claimable; the message will be classified again", asset_id)
            return
        self.hide(receipt, lease)
        log.info("asset=%s version=%s attempt=%s claimed", asset_id, version, attempt_id)
        receives = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        pause = self.settings.test_pause_first_attempt_seconds if status == "PENDING" else 0
        self._run(record, key, version, attempt_id, receipt, receives, pause, message["Body"])

    def _run(self, record: dict, key: str, version: str, attempt_id: str, receipt: str, receives: int,
             pause: int, body: str) -> None:
        owner_id, asset_id = record["owner_id"], record["asset_id"]
        heartbeat = Heartbeat(self, owner_id, asset_id, attempt_id, receipt)
        job = Job(owner_id, asset_id, attempt_id, receipt, heartbeat)
        workdir = os.path.join(self.settings.scan_dir, attempt_id)
        os.makedirs(workdir)
        heartbeat.start()
        with self._lock:
            self._job = job
        try:
            try:
                outputs = self._process(record, key, version, attempt_id, workdir)
                if pause:
                    heartbeat.stop()
                    log.warning("TEST asset=%s attempt=%s paused %d s before publishing; event body: %s",
                                asset_id, attempt_id, pause, body)
                    time.sleep(pause)
                if heartbeat.lost.is_set() or job.released:
                    raise LostLease()
                self._tag_for_cleanup(key, version)
                self.records.finish(owner_id, asset_id, attempt_id, "READY", outputs=outputs)
                result = "ready"
            except Rejected as rejected:
                log.info("asset=%s rejected: %s", asset_id, rejected)
                self._tag_for_cleanup(key, version)
                self.records.finish(owner_id, asset_id, attempt_id, "REJECTED", reason=rejected.reason)
                result = "rejected"
            self._delete(receipt)
            self.metrics.count(result)
            log.info("asset=%s attempt=%s %s", asset_id, attempt_id, result.upper())
        except LostLease:
            log.warning("asset=%s attempt=%s lost its lease and did not publish", asset_id, attempt_id)
            self.metrics.count("lost")
        except Retry as error:
            log.warning("asset=%s attempt=%s will retry: %s", asset_id, attempt_id, error)
            self._release(job, receives)
            self.metrics.count("retry")
        except Exception as error:  # noqa: BLE001 - any other failure is retried
            log.exception("asset=%s attempt=%s will retry: %s", asset_id, attempt_id, error)
            self._release(job, receives)
            self.metrics.count("retry")
        finally:
            with self._lock:
                self._job = None
            heartbeat.stop()
            shutil.rmtree(workdir, ignore_errors=True)

    def _release(self, job: Job, receives: int) -> None:
        with self._lock:
            if job.released:
                return
        backoff = min(30 * 2 ** (receives - 1), self.settings.max_backoff_seconds)
        try:
            self.records.release(job.owner_id, job.asset_id, job.attempt_id)
            self._sqs.change_message_visibility(
                QueueUrl=self.settings.queue_url, ReceiptHandle=job.receipt, VisibilityTimeout=backoff
            )
        except (BotoCoreError, ClientError) as error:
            log.warning("asset=%s release failed, the lease and visibility will lapse: %s", job.asset_id, error)

    def _process(self, record: dict, key: str, version: str, attempt_id: str, workdir: str) -> dict:
        size = self._s3.head_object(Bucket=self.settings.bucket_name, Key=key, VersionId=version)["ContentLength"]
        if size > int(record["max_bytes"]):
            raise Rejected("size", f"{size} bytes over {record['max_bytes']}")

        source = os.path.join(workdir, "source")
        body = self._s3.get_object(Bucket=self.settings.bucket_name, Key=key, VersionId=version)["Body"]
        with open(source, "wb") as out:
            for chunk in body.iter_chunks(1024 * 1024):
                out.write(chunk)

        # Scan first: ClamAV only matches the EICAR test file at offset 0, which
        # the type check would otherwise refuse before it is scanned.
        self.clamd.scan(source)
        kind = detect(source)
        if kind is None or MEDIA_TYPE[kind] != record["media_type"]:
            raise Rejected("type", f"detected {kind}, expected {record['media_type']}")
        if self.settings.test_extra_job_seconds:
            log.warning("TEST asset=%s attempt=%s holding the job for %d s",
                        record["asset_id"], attempt_id, self.settings.test_extra_job_seconds)
            time.sleep(self.settings.test_extra_job_seconds)

        if MEDIA_TYPE[kind] == "image":
            files = image_outputs(source, kind, workdir, self.settings)
        else:
            files = video_outputs(source, kind, workdir, self.settings)

        prefix = f"processed/{record['asset_id']}/{attempt_id}"
        outputs = {}
        for name, (path, content_type) in files.items():
            output_key = f"{prefix}/{FILE_NAMES[name]}"
            self._s3.upload_file(path, self.settings.bucket_name, output_key, ExtraArgs={"ContentType": content_type})
            outputs[name] = output_key
        return outputs

