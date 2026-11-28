"""같은 호스트에서 에이전트를 감독하고 중단된 수집·변환·공개를 이어간다."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep, time

from dotenv import load_dotenv

from contracts.models import Mode, make_run_id
from storage.backend import Store
from storage.producer_guard import DRAIN_SECONDS, START_PRODUCER
from storage.run_publication import reserve_run
from storage.run_recovery import (
    RawSourceMismatch,
    clickhouse_source_identity,
    producer_exited,
    recover_pending,
    recover_run,
)
from storage.run_registry import RUN_ID_ENV, RUN_TOKEN_ENV, UNSEALED, RunRecord, RunRegistry
from telemetry import otel

ROOT = Path(__file__).resolve().parents[1]


def _stop(child: subprocess.Popen, *, grace: float) -> None:
    if child.stdin is not None:
        child.stdin.close()
    if child.poll() is not None:
        return
    try:
        child.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def _source(record: RunRecord, *, allow_legacy: bool = False) -> Store:
    if record.backend == "clickhouse":
        if record.source_identity is None:
            if not allow_legacy:
                raise RawSourceMismatch()
        elif record.source_identity != clickhouse_source_identity():
            raise RawSourceMismatch()
    return Store(record.backend, Path(":memory:"), timeout=2)


def _recover(registry: RunRegistry, run_id: str) -> str:
    record = registry.get(run_id)
    return recover_run(registry, run_id, lambda: _source(record, allow_legacy=True)).state


def start_run(registry: RunRegistry, args: argparse.Namespace) -> str:
    mode = Mode(os.environ.get("AGENT_MODE", "toolcall"))
    run_id = make_run_id("mock" if args.mock else os.environ["LLM_MODEL_ALIAS"], mode)
    backend = otel.backend()
    record = registry.reserve(
        run_id,
        args.producer_seconds,
        args.collection_seconds,
        backend=backend,
        source_identity=clickhouse_source_identity() if backend == "clickhouse" else None,
    )
    run_until = monotonic() + max(0.0, record.producer_deadline - time())

    def producer_expired() -> bool:
        return monotonic() >= run_until or time() >= record.producer_deadline

    try:
        reserve_run(registry.state_dir, run_id)
    except FileExistsError:
        producer_exited(registry, run_id, "duplicate_run_id")
        registry.replay(run_id)
        raise
    registry.replay(run_id)
    command = [
        sys.executable,
        str(ROOT / "scripts" / "run_agent.py"),
        "--publication-state-dir",
        str(registry.state_dir),
    ]
    if args.mock:
        command.append("--mock")
    if args.fixtures:
        command.append("--fixtures")
    if args.limit is not None:
        command.extend(("--limit", str(args.limit)))
    print(run_id, flush=True)
    try:
        child = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            bufsize=0,
            close_fds=True,
            env={
                **os.environ,
                RUN_ID_ENV: run_id,
                RUN_TOKEN_ENV: record.token,
                "AGENTSCOPE_BACKEND": record.backend,
            },
        )
    except OSError:
        producer_exited(registry, run_id, "producer_failed")
        registry.replay(run_id)
        raise
    try:
        try:
            if not producer_expired():
                child.stdin.write(START_PRODUCER)
        except BrokenPipeError:
            pass
        while child.poll() is None and not producer_expired():
            if registry.get(run_id).state not in UNSEALED:
                break
            sleep(0.1)
        if registry.get(run_id).state in UNSEALED:
            _stop(child, grace=1)
            reason = "producer_deadline" if producer_expired() else "producer_exited"
            producer_exited(registry, run_id, reason)
        state = _recover(registry, run_id)
    except KeyboardInterrupt:
        child.stdin.close()
        producer_exited(registry, run_id, "producer_exited")
        registry.replay(run_id)
        raise
    finally:
        _stop(child, grace=min(DRAIN_SECONDS, record.collection_seconds))
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    subcommands = parser.add_subparsers(dest="command", required=True)
    start = subcommands.add_parser("start")
    start.add_argument("--mock", action="store_true")
    start.add_argument("--fixtures", action="store_true")
    start.add_argument("--limit", type=int)
    start.add_argument("--producer-seconds", type=int, required=True)
    start.add_argument("--collection-seconds", type=int, default=60)
    recover = subcommands.add_parser("recover")
    recover.add_argument("run_id")
    recover_all = subcommands.add_parser("recover-all", help="미완료 실행을 찾아 한 단계씩 복구")
    recover_all.add_argument("--watch", action="store_true", help="종료하기 전까지 복구를 반복")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    registry = RunRegistry(args.state_dir.resolve())
    if args.command == "recover-all":
        restore_missing = True
        previous = {}
        try:
            while True:
                outcomes = recover_pending(registry, _source, restore_missing=restore_missing)
                if not args.watch or (outcomes and outcomes != previous):
                    print(json.dumps(outcomes, sort_keys=True), flush=True)
                if not args.watch:
                    return int(any(state.startswith("error:") for state in outcomes.values()))
                restore_missing = False
                previous = outcomes
                sleep(1)
        except KeyboardInterrupt:
            return 0
    try:
        if args.command == "start":
            state = start_run(registry, args)
        else:
            state = _recover(registry, args.run_id)
    except (ValueError, FileExistsError) as exc:
        parser.exit(1, f"{exc}\n")
    print(state)
    if state != "ready":
        parser.exit(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
