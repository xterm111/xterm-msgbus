"""Entry point: python -m xterm_msgbus [--config PATH]."""

import argparse
import os
import signal
import sys
import threading

from . import __version__
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, load_config
from .logjson import configure, log_event
from .server import BusServer
from .spool import Spool
from .worker import Worker

WORKER_JOIN_SECONDS = 15


class App:
    """The assembled service: spool, delivery worker and HTTP server."""

    def __init__(self, cfg: Config):
        configure(cfg.log_level, cfg.secrets())
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.spool = Spool(cfg.spool_dir)
        self.worker = Worker(
            self.spool,
            cfg.outputs,
            cfg.retry_delays_seconds,
            cfg.failed_retention_days,
            self.stop_event,
        )
        self.server = BusServer(
            (cfg.listen_host, cfg.listen_port),
            api_password=cfg.api_password,
            spool=self.spool,
            worker=self.worker,
            output_names=cfg.outputs,
            max_pending=cfg.max_pending,
        )
        self._serve_thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def prepare(self) -> None:
        """Recover the spool and announce the start."""
        self.spool.setup()
        self.worker.recover()
        self.spool.prune(self.cfg.failed_retention_days)
        try:
            pending = self.spool.count_pending()
        except OSError:
            pending = 0
        log_event(
            "info",
            "startup",
            version=__version__,
            listen=f"{self.cfg.listen_host}:{self.port}",
            pending_count=pending,
            failed_count=self.spool.count_failed(),
            outputs=[
                {"name": name, "type": output.type_name}
                for name, output in self.cfg.outputs.items()
            ],
        )

    def start(self) -> None:
        """Run everything in background threads (used by the tests)."""
        self.prepare()
        self.worker.start()
        self._serve_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._serve_thread.start()

    def stop(self) -> None:
        if self._serve_thread is not None:
            self.server.shutdown()
            self._serve_thread.join()
        self.server.server_close()
        self.worker.stop()
        self.worker.join(WORKER_JOIN_SECONDS)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="xterm_msgbus", description="Notification service")
    parser.add_argument("--config", help=f"config file (default: {DEFAULT_CONFIG_PATH})")
    args = parser.parse_args(argv)
    path = args.config or os.environ.get("MSGBUS_CONFIG") or DEFAULT_CONFIG_PATH

    try:
        cfg = load_config(path)
    except ConfigError as error:
        print(f"config error: {error}", file=sys.stderr)
        return 1
    try:
        app = App(cfg)
    except OSError as error:
        print(f"cannot listen on the configured address: {error.strerror}", file=sys.stderr)
        return 1

    def request_stop(signum, frame):
        app.stop_event.set()
        # shutdown() blocks until serve_forever returns, so never call it here.
        threading.Thread(target=app.server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    app.prepare()
    app.worker.start()
    app.server.serve_forever()
    app.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
