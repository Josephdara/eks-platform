#!/usr/bin/env python3
"""Burst uploads through the media API and record how the platform scales.

  fixtures   generate test images and videos with the local worker image's ffmpeg
  run        upload a burst, record the cluster until it is back to zero, summarize
  record     record the cluster only (for drills that do not upload through this script)
  summarize  rebuild summary.json for an existing results folder

Access tokens are read from the environment variables named by --token-env and
are never written to disk or printed. Results go to tmp/results/burst-<UTC time>/.
"""
import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tmp" / "fixtures"
RESULTS = REPO / "tmp" / "results"
CONTEXT = "eks-platform"
NAMESPACE = "media"
NODEPOOL = "workers"
TERMINAL = {"READY", "REJECTED", "FAILED"}
OUTPUT_FOR = {"image": "thumbnail", "video": "poster"}


def now() -> float:
    return time.time()


def iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def log(message: str) -> None:
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {message}", flush=True)


def append_jsonl(path: Path, record: dict, lock: threading.Lock) -> None:
    with lock, path.open("a") as out:
        out.write(json.dumps(record) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def terraform_output(name: str) -> str:
    return subprocess.run(
        ["terraform", f"-chdir={REPO / 'retained'}", "output", "-raw", name],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def command_json(args: list[str]) -> dict:
    result = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "command failed")
    return json.loads(result.stdout or "{}")


# ---------------------------------------------------------------- fixtures

def fixtures(args: argparse.Namespace) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    ffmpeg = ["docker", "run", "--rm", "--network", "none", "--platform", "linux/amd64", "--entrypoint", "ffmpeg",
              "-v", f"{FIXTURES}:/out", args.image, "-v", "error", "-y"]
    log(f"Generating {args.images} images and {args.videos} videos in {FIXTURES}")
    subprocess.run(ffmpeg + ["-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=25",
                             "-frames:v", str(args.images), "-q:v", "3", "/out/image-%03d.jpg"], check=True)
    for number in range(1, args.videos + 1):
        subprocess.run(ffmpeg + ["-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=25:duration={args.video_seconds}",
                                 "-vf", f"hue=h={number * 37 % 360}", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                                 f"/out/video-{number:03d}.mp4"], check=True)
    files = sorted(FIXTURES.glob("image-*.jpg")) + sorted(FIXTURES.glob("video-*.mp4"))
    log(f"{len(files)} fixtures, {sum(f.stat().st_size for f in files)} bytes in total")


# ---------------------------------------------------------------- API client

class Api:
    def __init__(self, base: str, token: str):
        self.base = base.rstrip("/")
        self._token = token

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict, dict]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read() or b"{}"), dict(response.headers)
        except urllib.error.HTTPError as error:
            payload = error.read()
            try:
                parsed = json.loads(payload or b"{}")
            except ValueError:
                parsed = {"detail": payload[:200].decode(errors="replace")}
            return error.code, parsed, dict(error.headers)


def post_form(upload: dict, path: Path, content_type: str) -> int:
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in upload["fields"].items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                 f"Content-Type: {content_type}\r\n\r\n".encode())
    parts.append(path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    request = urllib.request.Request(upload["url"], data=b"".join(parts), method="POST")
    request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


# ---------------------------------------------------------------- recorder

class Recorder:
    """Samples worker pods, Spot worker nodes and queue depth, and probes /healthz."""

    def __init__(self, folder: Path, api_base: str, interval: float, settle_seconds: float, max_minutes: float):
        self.folder = folder
        self.api_base = api_base.rstrip("/")
        self.interval = interval
        self.settle_seconds = settle_seconds
        self.deadline = now() + max_minutes * 60
        self.work_queue = terraform_output("work_queue_url")
        self.work_dlq = terraform_output("work_dlq_url")
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.pods: dict[str, dict] = {}
        self.nodes: dict[str, dict] = {}

    def queue(self, url: str) -> tuple[int, int]:
        attributes = command_json([
            "aws", "sqs", "get-queue-attributes", "--queue-url", url, "--output", "json",
            "--attribute-names", "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible",
        ])["Attributes"]
        return int(attributes["ApproximateNumberOfMessages"]), int(attributes["ApproximateNumberOfMessagesNotVisible"])

    def kubectl(self, *args: str) -> dict:
        return command_json(["kubectl", "--context", CONTEXT, *args, "-o", "json"])

    @staticmethod
    def condition(item: dict, kind: str) -> str | None:
        for condition in item.get("status", {}).get("conditions", []):
            if condition["type"] == kind and condition["status"] == "True":
                return condition.get("lastTransitionTime")
        return None

    def sample(self) -> dict:
        record: dict = {"t": iso(now())}
        try:
            pods = self.kubectl("-n", NAMESPACE, "get", "pods", "-l", "app.kubernetes.io/name=worker")["items"]
            for pod in pods:
                facts = self.pods.setdefault(pod["metadata"]["name"], {"created": pod["metadata"]["creationTimestamp"]})
                facts.update({k: v for k, v in {
                    "node": pod["spec"].get("nodeName"),
                    "scheduled": self.condition(pod, "PodScheduled"),
                    "ready": self.condition(pod, "Ready"),
                    "phase": pod["status"].get("phase"),
                }.items() if v})
            record["pods_pending"] = sum(p["status"].get("phase") == "Pending" for p in pods)
            record["pods_running"] = sum(p["status"].get("phase") == "Running" for p in pods)
            record["pods_ready"] = sum(bool(self.condition(p, "Ready")) for p in pods)
            deployment = self.kubectl("-n", NAMESPACE, "get", "deployment", "worker")
            record["desired_replicas"] = deployment["spec"].get("replicas", 0)
            nodes = self.kubectl("get", "nodes", "-l", f"karpenter.sh/nodepool={NODEPOOL}")["items"]
            for node in nodes:
                labels = node["metadata"]["labels"]
                facts = self.nodes.setdefault(node["metadata"]["name"], {
                    "created": node["metadata"]["creationTimestamp"],
                    "instance_type": labels.get("node.kubernetes.io/instance-type"),
                    "zone": labels.get("topology.kubernetes.io/zone"),
                    "capacity_type": labels.get("karpenter.sh/capacity-type"),
                })
                if ready := self.condition(node, "Ready"):
                    facts.setdefault("ready", ready)
            record["worker_nodes"] = len(nodes)
            record["worker_nodes_ready"] = sum(bool(self.condition(n, "Ready")) for n in nodes)
            record["queue_visible"], record["queue_in_flight"] = self.queue(self.work_queue)
            dlq_visible, dlq_in_flight = self.queue(self.work_dlq)
            record["dlq_messages"] = dlq_visible + dlq_in_flight
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            record["error"] = str(error)
        return record

    def probe(self) -> None:
        while not self.stop.is_set():
            started = now()
            entry = {"t": iso(started)}
            try:
                with urllib.request.urlopen(self.api_base + "/healthz", timeout=5) as response:
                    entry["status"] = response.status
            except urllib.error.HTTPError as error:
                entry["status"] = error.code
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                entry["error"] = str(error)
            entry["ms"] = round((now() - started) * 1000)
            append_jsonl(self.folder / "health.jsonl", entry, self.lock)
            self.stop.wait(2)

    def busy(self, record: dict) -> bool:
        return any(record.get(k, 0) for k in ("queue_visible", "queue_in_flight", "pods_pending",
                                              "pods_running", "worker_nodes", "desired_replicas"))

    def run(self, require_activity: bool = True) -> None:
        threading.Thread(target=self.probe, daemon=True).start()
        seen_activity = not require_activity
        idle_since = None
        while now() < self.deadline:
            record = self.sample()
            append_jsonl(self.folder / "samples.jsonl", record, self.lock)
            self.save_objects()
            if "error" not in record:
                if self.busy(record):
                    seen_activity, idle_since = True, None
                elif seen_activity:
                    idle_since = idle_since or now()
                    if now() - idle_since >= self.settle_seconds:
                        log("Back to zero worker pods and nodes with an empty queue")
                        break
            if self.stop.wait(self.interval):
                break
        else:
            log("Recorder reached its time limit")
        self.stop.set()
        self.save_objects()

    def save_objects(self) -> None:
        (self.folder / "objects.json").write_text(json.dumps({"pods": self.pods, "nodes": self.nodes}, indent=2))


# ---------------------------------------------------------------- run

def load_tokens(names: list[str]) -> list[tuple[str, Api]]:
    users = []
    for name in names:
        token = os.environ.get(name, "")
        if not token:
            sys.exit(f"Environment variable {name} is empty. Get an access token first (see the runbook).")
        users.append(name)
    return users


def upload_one(api: Api, user: str, path: Path, record_path: Path, lock: threading.Lock, retries: int) -> dict:
    media_type = "video" if path.suffix == ".mp4" else "image"
    content_type = "video/mp4" if media_type == "video" else "image/jpeg"
    entry = {"user": user, "file": path.name, "media_type": media_type, "bytes": path.stat().st_size,
             "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    for _ in range(retries):
        status, body, headers = api.call("POST", "/assets", {"media_type": media_type})
        if status == 429:
            wait = int(headers.get("Retry-After", "5"))
            entry["form_waits"] = entry.get("form_waits", 0) + 1
            time.sleep(min(wait, 60))
            continue
        break
    entry["form_status"] = status
    if status != 201:
        entry["error"] = str(body.get("detail"))
        append_jsonl(record_path, entry, lock)
        return entry
    entry["asset_id"] = body["asset_id"]
    entry["form_at"] = iso(now())
    entry["upload_status"] = post_form(body["upload"], path, content_type)
    entry["uploaded_at"] = iso(now())
    append_jsonl(record_path, entry, lock)
    return entry


def run(args: argparse.Namespace) -> None:
    files = sorted(FIXTURES.glob("image-*.jpg"))
    videos = sorted(FIXTURES.glob("video-*.mp4"))
    if not files or (args.videos and not videos):
        sys.exit("No fixtures found. Run: scripts/burst.py fixtures")
    token_names = args.token_env
    load_tokens(token_names)
    users = {name: Api(args.api, os.environ[name]) for name in token_names}

    plan = [files[i % len(files)] for i in range(args.images)] + [videos[i % len(videos)] for i in range(args.videos)]
    random.Random(args.seed).shuffle(plan)
    folder = RESULTS / f"burst-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    folder.mkdir(parents=True)
    profile = {
        "started_at": iso(now()), "api": args.api, "images": args.images, "videos": args.videos,
        "image_bytes": sorted({f.stat().st_size for f in plan if f.suffix == ".jpg"}),
        "video_bytes": sorted({f.stat().st_size for f in plan if f.suffix == ".mp4"}),
        "concurrency": args.concurrency, "users": len(users), "start_state": args.start_state,
        "note": "READY times come from the record's updated_at, which has one-second resolution.",
    }
    (folder / "profile.json").write_text(json.dumps(profile, indent=2))
    log(f"Results in {folder}")

    recorder = Recorder(folder, args.api, args.interval, args.settle_seconds, args.max_minutes)
    recorder_thread = threading.Thread(target=recorder.run, daemon=True)
    recorder_thread.start()

    lock = threading.Lock()
    manifest = folder / "uploads.jsonl"
    names = list(users)
    log(f"Uploading {len(plan)} files with concurrency {args.concurrency} across {len(names)} users")
    with concurrent.futures.ThreadPoolExecutor(args.concurrency) as pool:
        futures = [pool.submit(upload_one, users[names[i % len(names)]], names[i % len(names)], path,
                               manifest, lock, args.form_retries) for i, path in enumerate(plan)]
        entries = [f.result() for f in futures]
    accepted = [e for e in entries if e.get("upload_status") == 204]
    log(f"{len(accepted)} of {len(plan)} uploads accepted by S3")

    pending = {e["asset_id"]: e for e in accepted}
    deadline = now() + args.max_minutes * 60
    final = folder / "assets.jsonl"
    while pending and now() < deadline:
        for asset_id, entry in list(pending.items()):
            status, body, _ = users[entry["user"]].call("GET", f"/assets/{asset_id}")
            if status == 200 and body.get("status") in TERMINAL:
                result = {"asset_id": asset_id, "status": body["status"], "updated_at": body.get("updated_at"),
                          "outputs": body.get("outputs", []), "reason": body.get("reason")}
                if args.verify and body["status"] == "READY":
                    name = OUTPUT_FOR[entry["media_type"]]
                    code, link, _ = users[entry["user"]].call("GET", f"/assets/{asset_id}/outputs/{name}")
                    result["output_jpeg"] = code == 200 and download(link["url"])[:2] == b"\xff\xd8"
                append_jsonl(final, result, lock)
                del pending[asset_id]
        if pending:
            time.sleep(3)
    log(f"{len(accepted) - len(pending)} assets finished, {len(pending)} not finished")

    recorder_thread.join()
    summarize_folder(folder)


def record(args: argparse.Namespace) -> None:
    folder = RESULTS / f"record-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    folder.mkdir(parents=True)
    log(f"Recording to {folder}; stops after {args.settle_seconds:.0f} s back at zero, or Ctrl-C")
    recorder = Recorder(folder, args.api, args.interval, args.settle_seconds, args.max_minutes)
    try:
        recorder.run()
    except KeyboardInterrupt:
        recorder.stop.set()
        recorder.save_objects()
    summarize_folder(folder)


# ---------------------------------------------------------------- summary

def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def summarize_folder(folder: Path) -> dict:
    profile = json.loads((folder / "profile.json").read_text()) if (folder / "profile.json").exists() else {}
    uploads = read_jsonl(folder / "uploads.jsonl")
    assets = read_jsonl(folder / "assets.jsonl")
    samples = [s for s in read_jsonl(folder / "samples.jsonl") if "error" not in s]
    health = read_jsonl(folder / "health.jsonl")
    objects = json.loads((folder / "objects.json").read_text()) if (folder / "objects.json").exists() else {"pods": {}, "nodes": {}}

    start = parse_time(profile.get("started_at")) or (parse_time(samples[0]["t"]) if samples else None)

    def first(values):
        values = [v for v in values if v is not None and (start is None or v >= start - 1)]
        return min(values) if values else None

    def since(epoch):
        return None if epoch is None or start is None else round(epoch - start, 1)

    uploaded = {u["asset_id"]: parse_time(u["uploaded_at"]) for u in uploads if u.get("upload_status") == 204}
    finished = {a["asset_id"]: a for a in assets}
    latencies = [parse_time(a["updated_at"]) - uploaded[i] for i, a in finished.items()
                 if a["status"] == "READY" and i in uploaded and a.get("updated_at")]
    counts: dict[str, int] = {}
    for a in assets:
        counts[a["status"]] = counts.get(a["status"], 0) + 1
    seen: dict[str, int] = {}
    for a in assets:
        seen[a["asset_id"]] = seen.get(a["asset_id"], 0) + 1

    pods, nodes = objects["pods"].values(), objects["nodes"].values()
    peak = max(samples, key=lambda s: s.get("pods_running", 0), default={})
    busy = [s for s in samples if s.get("queue_visible", 0) + s.get("queue_in_flight", 0) > 0]
    drained = next((s for s in samples if busy and parse_time(s["t"]) > parse_time(busy[-1]["t"])), None)
    had_nodes = [s for s in samples if s.get("worker_nodes", 0) > 0]
    zero_nodes = next((s for s in samples if had_nodes and parse_time(s["t"]) > parse_time(had_nodes[-1]["t"])), None)
    probe_failures = [h for h in health if h.get("status") != 200]

    summary = {
        "profile": profile,
        "timeline_seconds_from_start": {
            "first_upload_complete": since(first(uploaded.values())),
            "first_worker_pod_created": since(first(parse_time(p.get("created")) for p in pods)),
            "first_worker_node_created": since(first(parse_time(n.get("created")) for n in nodes)),
            "first_worker_node_ready": since(first(parse_time(n.get("ready")) for n in nodes)),
            "first_worker_pod_ready_clamd_answering": since(first(parse_time(p.get("ready")) for p in pods)),
            "first_asset_ready": since(first(parse_time(a["updated_at"]) for a in assets
                                             if a["status"] == "READY" and a.get("updated_at"))),
            "queue_drained": since(parse_time(drained["t"])) if drained else None,
            "back_to_zero_worker_nodes": since(parse_time(zero_nodes["t"])) if zero_nodes else None,
        },
        "peak": {
            "worker_pods_running": peak.get("pods_running"),
            "desired_replicas": max((s.get("desired_replicas", 0) for s in samples), default=None),
            "worker_nodes": max((s.get("worker_nodes", 0) for s in samples), default=None),
        },
        "worker_nodes": list(nodes),
        "assets": {
            "uploaded": len(uploaded),
            "upload_failures": len([u for u in uploads if u.get("upload_status") != 204]),
            "by_status": counts,
            "not_finished": len(set(uploaded) - set(finished)),
            "duplicates": sum(1 for n in seen.values() if n > 1),
            "outputs_checked": sum(1 for a in assets if "output_jpeg" in a),
            "outputs_valid_jpeg": sum(1 for a in assets if a.get("output_jpeg")),
        },
        "upload_to_ready_seconds": {
            "count": len(latencies),
            "p50": percentile(latencies, 0.5),
            "p95": percentile(latencies, 0.95),
            "max": max(latencies, default=None),
        },
        "api_health_probe": {
            "requests": len(health),
            "failures": len(probe_failures),
            "max_ms": max((h.get("ms", 0) for h in health), default=None),
        },
        "dlq_messages_max": max((s.get("dlq_messages", 0) for s in samples), default=None),
        "sampler_errors": len(read_jsonl(folder / "samples.jsonl")) - len(samples),
    }
    (folder / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps({k: summary[k] for k in ("timeline_seconds_from_start", "peak", "assets",
                                               "upload_to_ready_seconds", "api_health_probe")}, indent=2))
    try:
        bucket = terraform_output("evidence_bucket_name")
        log(f"To keep these results: aws s3 cp --recursive {folder} s3://{bucket}/scaling/{folder.name}/")
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return summary


def summarize(args: argparse.Namespace) -> None:
    summarize_folder(Path(args.folder).resolve())


# ---------------------------------------------------------------- main

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("fixtures", help="generate test images and videos")
    p.add_argument("--images", type=int, default=40)
    p.add_argument("--videos", type=int, default=5)
    p.add_argument("--video-seconds", type=int, default=5)
    p.add_argument("--image", default="eks-platform-worker:local", help="local worker image that has ffmpeg")
    p.set_defaults(func=fixtures)

    def recorder_options(p):
        p.add_argument("--api", default=os.environ.get("API", "https://api.eks.josephdara.com"))
        p.add_argument("--interval", type=float, default=5, help="seconds between cluster samples")
        p.add_argument("--settle-seconds", type=float, default=120, help="time at zero before stopping")
        p.add_argument("--max-minutes", type=float, default=45)

    p = commands.add_parser("run", help="upload a burst and record the cluster")
    p.add_argument("--images", type=int, default=40)
    p.add_argument("--videos", type=int, default=10)
    p.add_argument("--concurrency", type=int, default=10)
    p.add_argument("--token-env", nargs="+", default=["TOKEN_1", "TOKEN_2"],
                   help="environment variables holding access tokens, one per test user")
    p.add_argument("--start-state", choices=["cold", "warm"], default="cold",
                   help="cold: no worker pods or worker nodes at the start")
    p.add_argument("--form-retries", type=int, default=20, help="attempts when the API returns 429")
    p.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True,
                   help="download each READY asset's derivative and check it is a JPEG")
    p.add_argument("--seed", type=int, default=1)
    recorder_options(p)
    p.set_defaults(func=run)

    p = commands.add_parser("record", help="record the cluster without uploading")
    recorder_options(p)
    p.set_defaults(func=record)

    p = commands.add_parser("summarize", help="rebuild summary.json for a results folder")
    p.add_argument("folder")
    p.set_defaults(func=summarize)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
