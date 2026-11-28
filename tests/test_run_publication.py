import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from storage import publication_status, run_publication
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
