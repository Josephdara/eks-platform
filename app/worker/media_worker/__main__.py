import logging
import signal
import threading
import time

from . import server
from .media import Clamd
from .settings import load
from .worker import Worker


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log = logging.getLogger("worker")
    settings = load()
    for name, value in settings.test_switches().items():
        log.warning("test switch %s=%s is on", name, value)
    metrics = server.Metrics(settings.test_switches())
    clamd = Clamd(settings)
    server.start(settings.port, metrics, clamd)
    worker = Worker(settings, metrics, clamd)

    stopping = threading.Event()

    def on_sigterm(*_) -> None:
        if stopping.is_set():
            return
        stopping.set()
        # The current job keeps running; it is handed back only if it would outlast the grace period.
        timer = threading.Timer(
            settings.shutdown_grace_seconds - settings.shutdown_margin_seconds, worker.release_for_shutdown
        )
        timer.daemon = True
        timer.start()

    signal.signal(signal.SIGTERM, on_sigterm)

    while not clamd.ping():
        if stopping.is_set():
            return
        log.info("waiting for clamd")
        metrics.last_loop = time.monotonic()
        stopping.wait(5)
    log.info("clamd is ready; polling %s", settings.queue_url)

    while not stopping.is_set():
        metrics.last_loop = time.monotonic()
        try:
            worker.poll()
        except Exception:  # noqa: BLE001 - the message is received again after its visibility timeout
            log.exception("message handling failed")
            stopping.wait(5)
    log.info("stopped after SIGTERM")


if __name__ == "__main__":
    main()
