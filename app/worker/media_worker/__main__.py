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
    metrics = server.Metrics()
    clamd = Clamd(settings)
    server.start(settings.port, metrics, clamd)

    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())

    while not clamd.ping():
        if stopping.is_set():
            return
        log.info("waiting for clamd")
        metrics.last_loop = time.monotonic()
        stopping.wait(5)
    log.info("clamd is ready; polling %s", settings.queue_url)

    worker = Worker(settings, metrics, clamd)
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
