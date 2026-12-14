import calendar
import json
import os
import socket
import subprocess
import time

import pyvips

from .settings import Settings

# VIPS_BLOCK_UNTRUSTED only covers loaders libvips marks untrusted; GIF, TIFF,
# HEIF and others stay enabled, so every loader is blocked except the accepted three.
pyvips.operation_block_set("VipsForeignLoad", True)
for _loader in ("VipsForeignLoadJpeg", "VipsForeignLoadPng", "VipsForeignLoadWebp"):
    pyvips.operation_block_set(_loader, False)

MEDIA_TYPE = {"jpeg": "image", "png": "image", "webp": "image", "mp4": "video", "webm": "video"}
LOADER = {"jpeg": "jpegload", "png": "pngload", "webp": "webpload"}
DEMUXER = {"mp4": "mov", "webm": "matroska"}
VIDEO_CODECS = {"mp4": {"h264"}, "webm": {"vp8", "vp9"}}


class Rejected(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class Retry(Exception):
    """A transient failure: the message is released and received again later."""


def detect(path: str) -> str | None:
    with open(path, "rb") as source:
        head = source.read(64)
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] != b"qt  ":
        return "mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3") and b"\x42\x82" in head and b"webm" in head:
        return "webm"
    return None


class Clamd:
    def __init__(self, settings: Settings):
        self._path = settings.clamd_socket
        self._timeout = settings.scan_timeout_seconds
        self._unavailable = settings.test_scanner_unavailable

    def _command(self, command: str) -> str:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(self._timeout)
            conn.connect(self._path)
            conn.sendall(b"z" + command.encode() + b"\0")
            reply = b""
            while not reply.endswith(b"\0"):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                reply += chunk
        return reply.rstrip(b"\0").decode(errors="replace")

    def ping(self) -> bool:
        try:
            return self._command("PING") == "PONG"
        except OSError:
            return False

    def database(self) -> tuple[int, int] | None:
        """The loaded daily database version and its build time, from
        a reply like 'ClamAV 1.5.5/28210/Sun Dec 13 06:26:32 2026'."""
        try:
            _, version, built = self._command("VERSION").split("/", 2)
            return int(version), calendar.timegm(time.strptime(built, "%a %b %d %H:%M:%S %Y"))
        except (OSError, ValueError):
            return None

    def scan(self, path: str) -> None:
        if self._unavailable:
            raise Retry("clamd unavailable: TEST_SCANNER_UNAVAILABLE is on")
        try:
            reply = self._command(f"SCAN {path}")
        except OSError as error:
            raise Retry(f"clamd unavailable: {error}") from None
        result = reply[len(path) + 2:] if reply.startswith(f"{path}: ") else reply
        if result == "OK":
            return
        if result.endswith(" FOUND"):
            signature = result[: -len(" FOUND")]
            reason = "scan-limits" if signature.startswith("Heuristics.Limits.Exceeded") else "malware"
            raise Rejected(reason, signature)
        raise Retry(f"clamd: {reply}")


def image_outputs(path: str, kind: str, workdir: str, settings: Settings) -> dict:
    try:
        header = pyvips.Image.new_from_file(path, access="sequential", fail_on="error")
        loader = header.get("vips-loader")
        width, height = header.width, header.height
    except pyvips.Error as error:
        raise Rejected("decode", str(error).splitlines()[0]) from None
    if loader != LOADER[kind]:
        raise Rejected("type", f"{loader} for {kind}")
    if width * height > settings.max_pixels:
        raise Rejected("pixels", f"{width}x{height}")
    thumbnail = os.path.join(workdir, "thumbnail.jpg")
    try:
        image = pyvips.Image.thumbnail(
            path, settings.preview_size, height=settings.preview_size, size="down", fail_on="error"
        )
        image.jpegsave(thumbnail, Q=85, keep="none")
    except pyvips.Error as error:
        raise Rejected("decode", str(error).splitlines()[0]) from None
    return {
        "thumbnail": (thumbnail, "image/jpeg"),
        "metadata": _metadata(workdir, {"type": kind, "width": width, "height": height}),
    }


def _run(command: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Retry(f"{command[0]} timed out after {timeout} s") from None


def video_outputs(path: str, kind: str, workdir: str, settings: Settings) -> dict:
    demuxer = DEMUXER[kind]
    restricted_input = ["-protocol_whitelist", "file", "-f", demuxer, "-format_whitelist", demuxer]
    probe = _run(
        ["ffprobe", "-v", "error", *restricted_input,
         "-show_entries", "stream=codec_type,codec_name,width,height:format=duration",
         "-of", "json", path],
        settings.tool_timeout_seconds,
    )
    if probe.returncode != 0:
        raise Rejected("decode", probe.stderr.decode(errors="replace").strip()[:200])
    info = json.loads(probe.stdout)
    videos = [stream for stream in info.get("streams", []) if stream.get("codec_type") == "video"]
    if not videos or any(stream.get("codec_name") not in VIDEO_CODECS[kind] for stream in videos):
        raise Rejected("type", f"video codecs {[stream.get('codec_name') for stream in videos]} in {kind}")
    width, height = int(videos[0].get("width", 0)), int(videos[0].get("height", 0))
    if width * height > settings.max_pixels:
        raise Rejected("pixels", f"{width}x{height}")
    try:
        duration = float(info.get("format", {}).get("duration", 0))
    except ValueError:
        duration = 0.0

    poster = os.path.join(workdir, "poster.jpg")
    seek = "1" if duration > 1 else "0"
    frame = _run(
        ["ffmpeg", "-v", "error", "-nostdin", *restricted_input, "-ss", seek, "-i", path,
         "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={settings.preview_size}:-2", "-y", poster],
        settings.tool_timeout_seconds,
    )
    if frame.returncode != 0 or not os.path.exists(poster) or os.path.getsize(poster) == 0:
        raise Rejected("decode", frame.stderr.decode(errors="replace").strip()[:200])
    return {
        "poster": (poster, "image/jpeg"),
        "metadata": _metadata(workdir, {
            "type": kind, "width": width, "height": height,
            "codec": videos[0]["codec_name"], "duration_seconds": round(duration, 3),
        }),
    }


def _metadata(workdir: str, values: dict) -> tuple[str, str]:
    path = os.path.join(workdir, "metadata.json")
    with open(path, "w") as out:
        json.dump(values, out)
    return path, "application/json"
