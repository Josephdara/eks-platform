import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LIVENESS_WINDOW_SECONDS = 600


class Metrics:
    def __init__(self, test_switches: dict[str, int] | None = None):
        self._lock = threading.Lock()
        self._jobs: dict[str, int] = {}
        self.last_loop = time.monotonic()
        self.test_switches = test_switches or {}

    def count(self, result: str) -> None:
        with self._lock:
            self._jobs[result] = self._jobs.get(result, 0) + 1

    def jobs(self) -> dict[str, int]:
        with self._lock:
            return dict(self._jobs)


def start(port: int, metrics: Metrics, clamd) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/healthz":
                alive = time.monotonic() - metrics.last_loop < LIVENESS_WINDOW_SECONDS
                self._reply(200 if alive else 503, "ok\n" if alive else "the poll loop has stalled\n")
            elif self.path == "/metrics":
                self._reply(200, _exposition(metrics, clamd), "text/plain; version=0.0.4")
            else:
                self._reply(404, "not found\n")

        def _reply(self, code: int, body: str, content_type: str = "text/plain") -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def _exposition(metrics: Metrics, clamd) -> str:
    lines = []
    database = clamd.database()
    if database:
        version, built = database
        lines += [
            "# HELP clamav_database_version Version of the daily signature database clamd has loaded.",
            "# TYPE clamav_database_version gauge",
            f'clamav_database_version{{database="daily"}} {version}',
            "# HELP clamav_database_build_timestamp_seconds Build time of the loaded daily database.",
            "# TYPE clamav_database_build_timestamp_seconds gauge",
            f'clamav_database_build_timestamp_seconds{{database="daily"}} {built}',
        ]
    lines += [
        "# HELP media_worker_jobs_total Messages handled, by result.",
        "# TYPE media_worker_jobs_total counter",
    ]
    lines += [f'media_worker_jobs_total{{result="{result}"}} {n}' for result, n in sorted(metrics.jobs().items())]
    if metrics.test_switches:
        lines += [
            "# HELP media_worker_test_switch Recovery drill switches that are on, with their values.",
            "# TYPE media_worker_test_switch gauge",
        ]
        lines += [f'media_worker_test_switch{{name="{name}"}} {value}'
                  for name, value in sorted(metrics.test_switches.items())]
    return "\n".join(lines) + "\n"
