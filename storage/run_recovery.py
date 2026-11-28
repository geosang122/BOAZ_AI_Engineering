"""등록된 상태를 이어서 처리한다. 에이전트 시작은 별도 진입점에서만 수행한다."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from time import sleep, time

from clickhouse_connect.driver.exceptions import ClickHouseError

from contracts.models import InvokeAgentAttrs
from storage.backend import Store, clickhouse_address
from storage.run_publication import (
    RunManifest,
    RunNotReady,
    build_search_timeout_snapshot,
    span_evidence,
    verify_raw_spans,
)
from storage.run_registry import TERMINAL, UNSEALED, RunRecord, RunRegistry

QUESTION_KEY = InvokeAgentAttrs.model_fields["question_id"].alias
SOURCE_FAILURES = {"source_unavailable", "source_mismatch"}


class RawSourceMismatch(Exception):
    """The current settings cannot identify the registered ClickHouse source."""


def clickhouse_source_identity() -> str:
    host, port = clickhouse_address()
    source = json.dumps([host.lower(), port, "default", "otel_traces"])
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def producer_exited(registry: RunRegistry, run_id: str, reason: str) -> None:
    record = registry.get(run_id)
    if record.state in UNSEALED:
        registry.advance(record, state="interrupted", reason=reason)


def reconcile_run(registry: RunRegistry, run_id: str, source_factory: Callable[[], Store]) -> None:
    record = registry.get(run_id)
    if record.state in TERMINAL:
        return
    if record.state in UNSEALED:
        if time() >= record.producer_deadline:
            producer_exited(registry, run_id, "producer_deadline")
        return

    collecting = record.state == "collecting"
    if collecting and time() >= record.collection_deadline:
        unavailable = record.reason in SOURCE_FAILURES
        registry.advance(
            record,
            state="failed" if unavailable else "incomplete",
            reason=record.reason if unavailable else "deadline_expired",
        )
        return
    verify_deadline = None if collecting else record.verified_at + record.collection_seconds
    if verify_deadline is not None and time() >= verify_deadline:
        reason = record.reason if record.reason in SOURCE_FAILURES else "verification_deadline"
        registry.advance(record, state="failed", reason=reason)
        return

    try:
        manifest = RunManifest.model_validate_json(record.manifest)
        spans = verify_raw_spans(
            manifest,
            source_factory(),
            confirm_by=record.collection_deadline if collecting else None,
            live_jsonl=registry.state_dir / "raw" / f"{run_id}.jsonl"
            if record.backend == "duckdb"
            else None,
        )
        digest = _evidence_digest(spans)
        if collecting:
            registry.advance(
                record,
                before=record.collection_deadline,
                state="verified",
                reason="",
                observed_spans=len(spans),
                evidence_digest=digest,
            )
        elif digest != record.evidence_digest:
            registry.advance(record, state="failed", reason="verified_evidence_changed")
        else:
            snapshot = build_search_timeout_snapshot(run_id, spans)
            registry.advance(
                record, before=verify_deadline, state="ready", reason="", snapshot=snapshot
            )
    except RunNotReady as exc:
        observed = exc.observed_spans
        if collecting and (observed != record.observed_spans or record.reason):
            registry.advance(record, observed_spans=observed, reason="")
    except (RawSourceMismatch, ClickHouseError, ConnectionError, TimeoutError) as exc:
        reason = "source_mismatch" if isinstance(exc, RawSourceMismatch) else "source_unavailable"
        if record.reason != reason:
            registry.advance(record, reason=reason)
    except (ValueError, KeyError, TypeError, OSError):
        registry.advance(record, state="failed", reason="verification_failed")


def recover_run(
    registry: RunRegistry, run_id: str, source_factory: Callable[[], Store]
) -> RunRecord:
    while True:
        reconcile_run(registry, run_id, source_factory)
        registry.replay(run_id)
        record = registry.get(run_id)
        if record.state in TERMINAL:
            return record
        sleep(0.2 if record.state == "verified" else 1)


def recover_pending(
    registry: RunRegistry,
    source_factory: Callable[[RunRecord], Store],
    *,
    restore_missing: bool = False,
) -> dict[str, str]:
    """Process one bounded pass so an unfinished run cannot hold up the others."""

    def recover_one(record: RunRecord) -> str:
        reconcile_run(registry, record.run_id, lambda: source_factory(record))
        registry.replay(record.run_id)
        return registry.get(record.run_id).state

    outcomes = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {
            pool.submit(recover_one, record): record.run_id
            for record in registry.recovery_candidates(restore_missing=restore_missing)
        }
        for future in as_completed(tasks):
            run_id = tasks[future]
            try:
                outcomes[run_id] = future.result()
            except (sqlite3.OperationalError, OSError, ValueError) as exc:
                # Avoid leaking raw storage configuration through the recovery CLI.
                outcomes[run_id] = f"error: {type(exc).__name__}"
    return outcomes


def _evidence_digest(spans: list[dict]) -> str:
    rows = []
    for span in sorted(spans, key=lambda s: (s["trace_id"], s["span_id"])):
        attrs = span["attributes"]
        evidence = span_evidence(span["trace_id"], span["span_id"], span["parent_span_id"], attrs)
        rows.append((evidence.model_dump(mode="json"), attrs.get(QUESTION_KEY)))
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
