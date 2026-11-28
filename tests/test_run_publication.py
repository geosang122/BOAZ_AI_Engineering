import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

from storage import publication_status, run_publication, run_recovery, run_registry
from storage.backend import Store
from storage.run_publication import (
    PUBLICATION_FILE,
    RunManifest,
    RunNotReady,
    publish_search_timeouts,
    reserve_run,
    seal_run,
    span_evidence,
)
from telemetry import otel

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
OPERATION = "gen_ai.operation.name"


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(otel, "RUNS_DIR", tmp_path / "raw")
    otel.RUNS_DIR.mkdir()
    return Store("duckdb", tmp_path / "source.duckdb")


def producer_trace(*, search: bool = True) -> tuple[RunManifest, list[dict]]:
    records = [
        json.loads(line)
        for line in (FIXTURES / "spans.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    first_trace = records[0]["context"]["trace_id"]
    records = [row for row in records if row["context"]["trace_id"] == first_trace]
    if search:
        tool = next(row for row in records if row["attributes"][OPERATION] == "execute_tool")
        tool["attributes"].update({"error.type": "timeout", "agentscope.retrieved_titles": []})
    else:
        records = [row for row in records if row["attributes"][OPERATION] != "execute_tool"]

    root = next(row for row in records if row["parent_id"] is None)
    manifest = RunManifest(
        run_id=root["resource"]["attributes"]["agentscope.run_id"],
        question_ids=(root["attributes"]["agentscope.question_id"],),
        spans=tuple(
            span_evidence(
                first_trace.removeprefix("0x"),
                row["context"]["span_id"].removeprefix("0x"),
                row["parent_id"].removeprefix("0x") if row["parent_id"] else None,
                row["attributes"],
            )
            for row in records
        ),
    )
    return manifest, records


def put_raw(run_id: str, rows: list[dict]) -> None:
    otel.jsonl_path(run_id).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def test_publication_waits_for_delayed_search_span(source, tmp_path):
    manifest, records = producer_trace()
    run_id = manifest.run_id
    run_dir = reserve_run(tmp_path, run_id)
    publication = run_dir / PUBLICATION_FILE
    with pytest.raises(RunNotReady, match="생산자 목록"):
        publish_search_timeouts(run_id, source, tmp_path)
    seal_run(tmp_path, manifest)

    delayed = next(row for row in records if row["attributes"].get("error.type") == "timeout")
    put_raw(run_id, [row for row in records if row is not delayed])
    with pytest.raises(RunNotReady, match="도착"):
        publish_search_timeouts(run_id, source, tmp_path)
    assert not publication.exists()

    put_raw(run_id, [*records, delayed])
    assert publish_search_timeouts(run_id, source, tmp_path) == publication
    snapshot = json.loads(publication.read_text(encoding="utf-8"))
    assert snapshot["summary"] == {
        "trace_count": 1,
        "search_calls": 2,
        "timeout_calls": 1,
        "affected_traces": 1,
        "affected_traces_with_answer": 1,
    }
    assert source.query("SELECT count(*) FROM clean_tool_calls") == [(0,)]


def test_publication_accepts_a_completed_run_without_search(source, tmp_path):
    manifest, records = producer_trace(search=False)
    reserve_run(tmp_path, manifest.run_id)
    seal_run(tmp_path, manifest)
    put_raw(manifest.run_id, records)

    publication = publish_search_timeouts(manifest.run_id, source, tmp_path)
    assert json.loads(publication.read_text(encoding="utf-8"))["summary"] == {
        "trace_count": 1,
        "search_calls": 0,
        "timeout_calls": 0,
        "affected_traces": 0,
        "affected_traces_with_answer": 0,
    }


def test_transform_failure_and_retry_preserve_publication(source, tmp_path, monkeypatch):
    manifest, records = producer_trace()
    run_id = manifest.run_id
    publication = reserve_run(tmp_path, run_id) / PUBLICATION_FILE
    seal_run(tmp_path, manifest)
    put_raw(run_id, records)
    original_insert = Store.insert

    def fail_during_transform(self, table, rows):
        if table == "clean_tool_calls":
            assert self.query("SELECT count(*) FROM clean_agent_runs") == [(1,)]
            raise RuntimeError("중간 적재 실패")
        original_insert(self, table, rows)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "insert", fail_during_transform)
        with pytest.raises(RuntimeError, match="중간 적재 실패"):
            publish_search_timeouts(run_id, source, tmp_path)
    assert not publication.exists()

    assert publish_search_timeouts(run_id, source, tmp_path) == publication
    complete = publication.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(Store, "insert", fail_during_transform)
        with pytest.raises(RuntimeError, match="중간 적재 실패"):
            publish_search_timeouts(run_id, source, tmp_path)
    assert publication.read_bytes() == complete
    assert publish_search_timeouts(run_id, source, tmp_path).read_bytes() == complete


def test_unexpected_span_with_correct_total_cannot_publish(source, tmp_path):
    manifest, records = producer_trace()
    reserve_run(tmp_path, manifest.run_id)
    seal_run(tmp_path, manifest)
    records[0]["context"]["span_id"] = "0xfedcba9876543210"
    put_raw(manifest.run_id, records)

    with pytest.raises(ValueError, match="생산자 목록에 없는 원본 Span"):
        publish_search_timeouts(manifest.run_id, source, tmp_path)
    assert not (tmp_path / manifest.run_id / PUBLICATION_FILE).exists()


@pytest.mark.parametrize("attribute", ["error.type", "agentscope.answer"])
def test_matching_ids_with_missing_outcome_cannot_publish(source, tmp_path, attribute):
    manifest, records = producer_trace()
    reserve_run(tmp_path, manifest.run_id)
    seal_run(tmp_path, manifest)
    affected = next(row for row in records if attribute in row["attributes"])
    del affected["attributes"][attribute]
    put_raw(manifest.run_id, records)

    with pytest.raises(ValueError, match="Span 관계 또는 상태"):
        publish_search_timeouts(manifest.run_id, source, tmp_path)
    assert not (tmp_path / manifest.run_id / PUBLICATION_FILE).exists()


def test_only_one_concurrent_producer_can_reserve_run(tmp_path):
    manifest, _ = producer_trace()
    gate = Barrier(2)

    def start_producer():
        gate.wait(timeout=5)
        try:
            reserve_run(tmp_path, manifest.run_id)
        except FileExistsError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(start_producer) for _ in range(2)]
        assert sorted(job.result(timeout=5) for job in attempts) == [False, True]


def test_follow_shows_progress_before_ready(source, tmp_path, monkeypatch):
    manifest, records = producer_trace()
    run_id = manifest.run_id
    reserve_run(tmp_path, run_id)
    seal_run(tmp_path, manifest)
    put_raw(run_id, records[:-2] + records[-1:])

    def deliver_delayed(_seconds):
        waiting = json.loads(
            (tmp_path / "grafana" / f"{run_id}-1.jsonl").read_text(encoding="utf-8")
        )
        assert waiting["state"] == "collecting"
        assert (waiting["observed_spans"], waiting["expected_spans"]) == (5, 6)
        assert waiting["timeout_calls"] is None
        put_raw(run_id, records)

    monkeypatch.setattr(publication_status, "sleep", deliver_delayed)
    status = publication_status.follow_publication(run_id, lambda: source, tmp_path, 60)
    assert status["state"] == "ready"
    assert status["timeout_calls"] == 1


def test_expired_collection_stays_unpublished_on_retry(source, tmp_path, monkeypatch):
    manifest, records = producer_trace()
    run_id = manifest.run_id
    reserve_run(tmp_path, run_id)
    path = seal_run(tmp_path, manifest)
    put_raw(run_id, records[-1:])
    now = path.stat().st_mtime

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(publication_status, "time", lambda: now)
    monkeypatch.setattr(publication_status, "sleep", advance)
    status = publication_status.follow_publication(run_id, lambda: source, tmp_path, 2)
    assert status["state"] == "incomplete"
    assert status["observed_spans"] == 1 and status["timeout_calls"] is None
    put_raw(run_id, records)
    assert publication_status.follow_publication(run_id, lambda: source, tmp_path, 60) == status
    assert not (tmp_path / run_id / PUBLICATION_FILE).exists()


def test_follow_recovers_ready_snapshot_after_deadline(source, tmp_path, monkeypatch):
    manifest, records = producer_trace(search=False)
    run_id = manifest.run_id
    reserve_run(tmp_path, run_id)
    path = seal_run(tmp_path, manifest)
    put_raw(run_id, records)
    publish_search_timeouts(run_id, source, tmp_path)
    monkeypatch.setattr(publication_status, "time", lambda: path.stat().st_mtime + 61)

    status = publication_status.follow_publication(run_id, lambda: source, tmp_path, 60)
    assert status["state"] == "ready"
    assert status["search_calls"] == status["timeout_calls"] == 0


def test_query_started_before_deadline_cannot_publish_after(source, tmp_path, monkeypatch):
    manifest, records = producer_trace()
    run_id = manifest.run_id
    run_dir = reserve_run(tmp_path, run_id)
    sealed = seal_run(tmp_path, manifest)
    put_raw(run_id, records)
    now = sealed.stat().st_mtime
    original_read = run_publication.read_raw

    def slow_read(run_id, store):
        nonlocal now
        rows = original_read(run_id, store)
        now += 5
        return rows

    monkeypatch.setattr(run_publication, "read_raw", slow_read)
    monkeypatch.setattr(run_publication, "time", lambda: now)
    monkeypatch.setattr(publication_status, "time", lambda: now)

    status = publication_status.follow_publication(run_id, lambda: source, tmp_path, 2)
    assert status["state"] == "incomplete"
    assert status["observed_spans"] == len(records)
    assert status["timeout_calls"] is None
    assert not (run_dir / PUBLICATION_FILE).exists()


@pytest.fixture
def registry_clock(monkeypatch):
    clock = [1_000.0]
    for module in (run_registry, run_recovery, run_publication):
        monkeypatch.setattr(module, "time", lambda: clock[0])
    return clock


def test_registry_reports_interruption_after_restart_without_new_deadline(tmp_path, registry_clock):
    manifest, _records = producer_trace()
    first = run_registry.RunRegistry(tmp_path)
    reserved = first.reserve(manifest.run_id, 2, 60)
    first.claim(manifest.run_id, reserved.token)
    first.replay(manifest.run_id)
    registry_clock[0] += 3
    restarted = run_registry.RunRegistry(tmp_path)
    final = run_recovery.recover_run(restarted, manifest.run_id, lambda: pytest.fail("raw read"))

    assert final.state == "interrupted" and final.producer_deadline == reserved.producer_deadline
    latest = sorted((tmp_path / "grafana").glob("*.jsonl"))[-1]
    assert json.loads(latest.read_text(encoding="utf-8"))["timeout_calls"] is None
    with pytest.raises(ValueError):
        restarted.claim(manifest.run_id, reserved.token)


def test_registry_allows_one_reservation_and_one_producer_claim(tmp_path):
    manifest, _records = producer_trace()
    registry = run_registry.RunRegistry(tmp_path)
    barrier = Barrier(2)

    def reserve():
        barrier.wait(timeout=5)
        try:
            return registry.reserve(manifest.run_id, 20, 60)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        records = [pool.submit(reserve) for _ in range(2)]
        (reservation,) = [event for future in records if (event := future.result()) is not None]
    registry.claim(manifest.run_id, reservation.token)
    with pytest.raises(ValueError, match="이미 시작"):
        registry.claim(manifest.run_id, reservation.token)


def test_late_producer_cannot_seal_after_original_deadline(tmp_path, registry_clock):
    manifest, _records = producer_trace()
    registry = run_registry.RunRegistry(tmp_path)
    reserved = registry.reserve(manifest.run_id, 2, 60)
    started = registry.claim(manifest.run_id, reserved.token)
    registry_clock[0] = reserved.producer_deadline

    with pytest.raises(ValueError, match="기한이 종료"):
        registry.seal(started, manifest)
    run_recovery.reconcile_run(registry, manifest.run_id, lambda: pytest.fail("raw read"))
    final = registry.get(manifest.run_id)
    assert final.state == "interrupted" and final.manifest is None


def test_verified_run_resumes_transform_and_replays_ready_once(
    source, tmp_path, monkeypatch, registry_clock
):
    manifest, records = producer_trace()
    run_id = manifest.run_id
    registry = run_registry.RunRegistry(tmp_path)
    reserved = registry.reserve(run_id, 3, 10)
    started = registry.claim(run_id, reserved.token)
    registry.seal(started, manifest)
    run_recovery.producer_exited(registry, run_id, "producer_exited")
    assert registry.get(run_id).state == "collecting"
    put_raw(run_id, records)
    registry_clock[0] += 9
    run_recovery.reconcile_run(registry, run_id, lambda: source)
    verified = registry.get(run_id)
    assert verified.state == "verified" and verified.evidence_digest

    def interrupt(*_args):
        raise RuntimeError("transform interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(run_recovery, "build_search_timeout_snapshot", interrupt)
        with pytest.raises(RuntimeError, match="transform interrupted"):
            run_recovery.recover_run(registry, run_id, lambda: source)
    assert registry.get(run_id) == verified
    registry_clock[0] += 2
    assert registry_clock[0] > verified.collection_deadline
    restarted = run_registry.RunRegistry(tmp_path)
    original_publish = restarted._publish_event

    def publish_without_ack(event):
        original_publish(event)
        if event.state == "ready":
            raise RuntimeError("no publication ack")

    with monkeypatch.context() as patch:
        patch.setattr(restarted, "_publish_event", publish_without_ack)
        with pytest.raises(RuntimeError, match="no publication ack"):
            run_recovery.recover_run(restarted, run_id, lambda: source)
    latest = sorted((tmp_path / "grafana").glob("*.jsonl"))[-1]
    data = latest.read_bytes()
    assert json.loads(data)["timeout_calls"] == 1

    recovered = run_registry.RunRegistry(tmp_path)
    final = run_recovery.recover_run(recovered, run_id, lambda: pytest.fail("duplicate raw read"))
    recovered._publish_event(reserved)
    assert final.state == "ready" and final.revision == verified.revision + 1
    assert sorted((tmp_path / "grafana").glob("*.jsonl"))[-1] == latest
    assert latest.read_bytes() == data
    latest.unlink()
    recovered.replay(run_id)
    assert latest.read_bytes() == data


def test_managed_run_waits_for_partial_final_line(source, tmp_path):
    manifest, records = producer_trace()
    registry = run_registry.RunRegistry(tmp_path)
    reserved = registry.reserve(manifest.run_id, 30, 60)
    registry.seal(registry.claim(manifest.run_id, reserved.token), manifest)
    put_raw(manifest.run_id, records[:-1])
    encoded = (json.dumps(records[-1]) + "\n").encode("utf-8")
    path = otel.jsonl_path(manifest.run_id)
    with path.open("ab") as stream:
        stream.write(encoded[:43])

    assert run_recovery.recover_pending(registry, lambda _record: source) == {
        manifest.run_id: "collecting"
    }
    pending = registry.get(manifest.run_id)
    assert pending.observed_spans == len(records) - 1
    with path.open("ab") as stream:
        stream.write(encoded[43:])

    run_recovery.recover_pending(registry, lambda _record: source)
    assert run_recovery.recover_pending(registry, lambda _record: source) == {
        manifest.run_id: "ready"
    }
    assert registry.get(manifest.run_id).collection_deadline == pending.collection_deadline
    assert run_recovery.recover_pending(registry, lambda _record: pytest.fail("read again")) == {}
    (latest,) = [
        p for p in (tmp_path / "grafana").glob("*.jsonl") if '"state": "ready"' in p.read_text()
    ]
    before = latest.read_bytes()
    latest.unlink()
    run_recovery.recover_pending(
        registry, lambda _record: pytest.fail("read again"), restore_missing=True
    )
    assert latest.read_bytes() == before


@pytest.mark.parametrize("end, expected", [(b"\n", "failed"), (b"", "incomplete")])
def test_managed_run_distinguishes_corrupt_and_missing_tail(
    source, tmp_path, registry_clock, end, expected
):
    manifest, records = producer_trace()
    registry = run_registry.RunRegistry(tmp_path)
    reserved = registry.reserve(manifest.run_id, 30, 2)
    registry.seal(registry.claim(manifest.run_id, reserved.token), manifest)
    put_raw(manifest.run_id, records[:-1])
    with otel.jsonl_path(manifest.run_id).open("ab") as stream:
        stream.write(b"{broken" + end)
    run_recovery.reconcile_run(registry, manifest.run_id, lambda: source)
    assert registry.get(manifest.run_id).state == ("failed" if end else "collecting")
    registry_clock[0] += 2
    run_recovery.reconcile_run(registry, manifest.run_id, lambda: source)
    assert registry.get(manifest.run_id).state == expected


def test_collection_window_starts_after_sqlite_writer_lock(tmp_path, monkeypatch, registry_clock):
    manifest, _ = producer_trace()
    registry = run_registry.RunRegistry(tmp_path)
    reserved = registry.reserve(manifest.run_id, 30, 2)
    started = registry.claim(manifest.run_id, reserved.token)
    attempting_lock = Event()
    original = sqlite3.connect

    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(
            lambda statement: attempting_lock.set() if statement == "BEGIN IMMEDIATE" else None
        )
        return connection

    with original(registry.path) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        writer.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(run_registry.sqlite3, "connect", connect)
        future = pool.submit(registry.seal, started, manifest)
        assert attempting_lock.wait(3)
        registry_clock[0] += 5
        writer.commit()
        future.result(timeout=3)
    assert registry.get(manifest.run_id).collection_deadline == registry_clock[0] + 2


def test_slow_source_does_not_block_other_recovery(source, tmp_path):
    healthy, records = producer_trace()
    slow_id = "20000101_mock_toolcall_000000"
    slow = healthy.model_copy(update={"run_id": slow_id})
    registry = run_registry.RunRegistry(tmp_path)
    for manifest in (slow, healthy):
        reserved = registry.reserve(manifest.run_id, 30, 60)
        registry.seal(registry.claim(manifest.run_id, reserved.token), manifest)
    put_raw(healthy.run_id, records)
    run_recovery.reconcile_run(registry, healthy.run_id, lambda: source)
    waiting = Event()
    another_finished = Event()

    def open_source(record):
        if record.run_id == slow_id:
            waiting.set()
            assert another_finished.wait(3)
            raise TimeoutError
        assert waiting.wait(3)
        return source

    with ThreadPoolExecutor(max_workers=1) as pool:
        recovery = pool.submit(run_recovery.recover_pending, registry, open_source)
        try:
            assert waiting.wait(3)
            for _ in range(100):
                if registry.get(healthy.run_id).state == "ready":
                    break
                Event().wait(0.02)
            assert registry.get(healthy.run_id).state == "ready"
        finally:
            another_finished.set()
        assert recovery.result(timeout=3) == {healthy.run_id: "ready", slow_id: "collecting"}
    assert registry.get(slow_id).reason == "source_unavailable"
