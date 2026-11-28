"""Keep a supervised producer tied to the lifetime of its control pipe."""

import os
from threading import Event, Lock, Thread
from time import monotonic, time

START_PRODUCER = b"G"
DRAIN_SECONDS = 5


class ProducerStopped(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ProducerGuard:
    def __init__(self, control_fd: int, producer_deadline: float):
        try:
            command = os.read(control_fd, 1)
        except OSError as exc:
            raise ProducerStopped("producer_exited") from exc
        if command != START_PRODUCER:
            raise ProducerStopped("producer_exited")
        self._deadline = monotonic() + max(0.0, producer_deadline - time())
        self._stopped = Event()
        self._finished = Event()
        self._lock = Lock()
        self._drain_deadline: float | None = None
        Thread(target=self._watch, args=(control_fd,), daemon=True).start()

    def check_active(self) -> None:
        if self._stopped.is_set():
            raise ProducerStopped("producer_exited")
        if monotonic() >= self._deadline:
            raise ProducerStopped("producer_deadline")

    def begin_drain(self, collection_seconds: int) -> None:
        with self._lock:
            self.check_active()
            self._drain_deadline = monotonic() + min(DRAIN_SECONDS, collection_seconds)

    def finish(self) -> None:
        self._finished.set()

    def _watch(self, control_fd: int) -> None:
        # The start byte is the only command. EOF or a broken pipe revokes permission.
        try:
            os.read(control_fd, 1)
        except OSError:
            pass
        with self._lock:
            self._stopped.set()
            drain_deadline = self._drain_deadline
        remaining = 0.0 if drain_deadline is None else max(0.0, drain_deadline - monotonic())
        if not self._finished.wait(remaining):
            # The main thread may be blocked in an HTTP request. Do not wait for it.
            os._exit(1)
