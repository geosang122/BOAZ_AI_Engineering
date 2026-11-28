import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import httpx
import pytest

from agent import llm
from scripts import supervise_run
from storage.producer_guard import ProducerStopped
from storage.run_recovery import RawSourceMismatch, clickhouse_source_identity
from storage.run_registry import RunRegistry

PRODUCER = """
import sys
from pathlib import Path
from time import monotonic, sleep, time
from storage.producer_guard import ProducerGuard, ProducerStopped

mode, path = sys.argv[1:]
directory = Path(path)
try:
    guard = ProducerGuard(sys.stdin.fileno(), time() + 30)
except ProducerStopped:
    sys.exit(1)
if mode == 'drain':
    guard.begin_drain(4)
(directory / 'ready').touch()
end = monotonic() + 8
while monotonic() < end:
    if mode == 'drain' and (directory / 'flush').exists():
        (directory / 'flushed').touch()
        guard.finish()
        sys.exit(0)
    sleep(0.02)
sys.exit(9)
"""

SUPERVISOR = """
import subprocess
import sys
from time import sleep
from storage.producer_guard import START_PRODUCER

child = subprocess.Popen([sys.executable, '-c', *sys.argv[1:]], stdin=subprocess.PIPE,
                         bufsize=0, close_fds=True)
child.stdin.write(START_PRODUCER)
sleep(8)
"""


def test_producer_requires_start_byte(tmp_path):
    process = subprocess.run(
        [sys.executable, "-c", PRODUCER, "active", os.fspath(tmp_path)],
        input=b"",
        capture_output=True,
        timeout=5,
    )
    assert process.returncode == 1, process.stderr.decode()
    assert not (tmp_path / "ready").exists()


@pytest.mark.parametrize("mode", ["active", "drain"])
def test_supervisor_death_closes_producer_control_pipe(tmp_path: Path, mode: str):
    with subprocess.Popen(
        [sys.executable, "-c", SUPERVISOR, PRODUCER, mode, os.fspath(tmp_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as supervisor:
        try:
            cutoff = monotonic() + 5
            while not (tmp_path / "ready").is_file() and monotonic() < cutoff:
                assert supervisor.poll() is None
                sleep(0.02)
            assert (tmp_path / "ready").is_file()
            supervisor.kill()
            supervisor.wait(timeout=2)
            if mode == "drain":
                (tmp_path / "flush").touch()
            # The stdout pipe closes only after the producer also exits.
            supervisor.communicate(timeout=4)
            assert (tmp_path / "flushed").exists() == (mode == "drain")
        finally:
            if supervisor.poll() is None:
                supervisor.kill()


@pytest.mark.parametrize("permitted_attempts", [0, 1])
def test_model_guard_applies_to_initial_request_and_retry(monkeypatch, permitted_attempts):
    attempts = []

    def check_active():
        if len(attempts) == permitted_attempts:
            raise ProducerStopped("producer_exited")

    def post(*_args, **_kwargs):
        attempts.append(True)
        return httpx.Response(503)

    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.setattr(llm.time, "sleep", lambda _seconds: None)
    client = llm.OpenRouterClient(
        "http://unused", "fake", "mock", "mock", before_attempt=check_active
    )
    with pytest.raises(ProducerStopped):
        client.chat([])
    assert len(attempts) == permitted_attempts


def test_recovery_rejects_different_clickhouse_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("CLICKHOUSE_HOST", "first.example")
    record = RunRegistry(tmp_path).reserve(
        "20261129_mock_toolcall_000000",
        10,
        10,
        backend="clickhouse",
        source_identity=clickhouse_source_identity(),
    )
    monkeypatch.setenv("CLICKHOUSE_HOST", "second.example")
    with pytest.raises(RawSourceMismatch):
        supervise_run._source(record)
