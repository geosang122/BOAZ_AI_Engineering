"""한 호스트에서 실행 상태와 아직 전달하지 않은 Grafana 이벤트를 보관한다."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import time
from uuid import uuid4

from storage.run_publication import RunManifest, write_run_file
from storage.transform import check_run_id

UNSEALED = {"reserved", "running"}
TERMINAL = {"ready", "interrupted", "incomplete", "failed"}
RUN_ID_ENV = "AGENTSCOPE_MANAGED_RUN_ID"
RUN_TOKEN_ENV = "AGENTSCOPE_MANAGED_RUN_TOKEN"


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    token: str = field(repr=False)
    producer_deadline: float
    collection_seconds: int
    backend: str = "duckdb"
    revision: int = 0
    state: str = "reserved"
    reason: str = ""
    manifest: str | None = None
    collection_deadline: float | None = None
    expected_spans: int | None = None
    observed_spans: int | None = None
    verified_at: float | None = None
    evidence_digest: str | None = None
    snapshot: dict | None = None
    source_identity: str | None = None


class RunRegistry:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = state_dir / "run-registry.sqlite3"
        # 로컬 감독자 내부 저널. ClickHouse와 OTel의 공용 스키마와 별개다.
        with self._transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS run_events (
                    run_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    record TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (run_id, revision)
                )
                """)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            yield connection

    @staticmethod
    def _latest(connection: sqlite3.Connection, run_id: str) -> RunRecord:
        row = connection.execute(
            "SELECT record FROM run_events WHERE run_id = ? ORDER BY revision DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"{run_id}: 등록된 실행이 없다")
        return RunRecord(**json.loads(row[0]))

    @staticmethod
    def _append(connection: sqlite3.Connection, record: RunRecord) -> None:
        connection.execute(
            "INSERT INTO run_events (run_id, revision, record) VALUES (?, ?, ?)",
            (record.run_id, record.revision, json.dumps(asdict(record))),
        )

    def reserve(
        self,
        run_id: str,
        producer_seconds: int,
        collection_seconds: int,
        *,
        backend: str = "duckdb",
        source_identity: str | None = None,
    ) -> RunRecord:
        check_run_id(run_id)
        if min(producer_seconds, collection_seconds) < 1:
            raise ValueError("실행 기한과 수집 기한은 1초 이상이어야 한다")
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            record = RunRecord(
                run_id,
                uuid4().hex,
                time() + producer_seconds,
                collection_seconds,
                backend,
                source_identity=source_identity,
            )
            try:
                self._append(connection, record)
            except sqlite3.IntegrityError as exc:
                raise FileExistsError(f"{run_id}: 이미 예약된 실행 ID") from exc
        return record

    def get(self, run_id: str) -> RunRecord:
        with self._transaction() as connection:
            return self._latest(connection, check_run_id(run_id))

    def recovery_candidates(self, *, restore_missing: bool) -> list[RunRecord]:
        with self._transaction() as connection:
            rows = connection.execute("""
                SELECT event.record, EXISTS (
                    SELECT 1 FROM run_events AS pending
                    WHERE pending.run_id = event.run_id AND pending.delivered = 0
                ) AS undelivered
                FROM run_events AS event
                JOIN (SELECT run_id, max(revision) AS revision FROM run_events GROUP BY run_id)
                    AS latest USING (run_id, revision)
                ORDER BY event.run_id
                """).fetchall()
        records = []
        for document, undelivered in rows:
            record = RunRecord(**json.loads(document))
            if (
                undelivered
                or record.state not in TERMINAL
                or (restore_missing and not self._event_path(record).is_file())
            ):
                records.append(record)
        return records

    def advance(
        self, current: RunRecord, *, before: float | None = None, **changes
    ) -> RunRecord | None:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            latest = self._latest(connection, current.run_id)
            if latest.revision != current.revision or latest.state in TERMINAL:
                return None
            now = time()
            if before is not None and now >= before:
                return None
            if changes.get("state") == "collecting":
                changes["collection_deadline"] = now + latest.collection_seconds
            elif changes.get("state") == "verified":
                changes["verified_at"] = now
            updated = replace(latest, revision=latest.revision + 1, **changes)
            self._append(connection, updated)
        return updated

    def claim(self, run_id: str, token: str) -> RunRecord:
        record = self.get(run_id)
        if record.state != "reserved" or record.token != token:
            raise ValueError(f"{run_id}: 시작 권한이 없거나 에이전트가 이미 시작됐다")
        started = self.advance(record, before=record.producer_deadline, state="running")
        if started is None:
            raise ValueError(f"{run_id}: 시작 권한이 만료됐거나 에이전트가 이미 시작됐다")
        return started

    def seal(self, started: RunRecord, manifest: RunManifest) -> None:
        if started.state != "running" or manifest.run_id != started.run_id:
            raise ValueError("실행과 기대 Span 목록의 ID가 다르다")
        if (
            self.advance(
                started,
                before=started.producer_deadline,
                state="collecting",
                manifest=manifest.model_dump_json(),
                expected_spans=len(manifest.spans),
                observed_spans=0,
            )
            is None
        ):
            raise ValueError(f"{started.run_id}: 생산자 기한이 종료됐다")

    def replay(self, run_id: str) -> None:
        """같은 revision은 동일 파일로 재전송하고 공개 확인을 나중에 기록한다."""
        with self._transaction() as connection:
            events = connection.execute(
                "SELECT record, delivered FROM run_events WHERE run_id = ? AND "
                "(delivered = 0 OR revision = (SELECT max(revision) FROM run_events "
                "WHERE run_id = ?)) ORDER BY revision",
                (run_id, run_id),
            ).fetchall()
        for document, delivered in events:
            record = RunRecord(**json.loads(document))
            if delivered and self._event_path(record).is_file():
                continue
            self._publish_event(record)
            with self._transaction() as connection:
                connection.execute(
                    "UPDATE run_events SET delivered = 1 WHERE run_id = ? AND revision = ?",
                    (run_id, record.revision),
                )

    def _event_path(self, record: RunRecord) -> Path:
        return self.state_dir / "grafana" / f"{record.run_id}-{record.revision:020d}.jsonl"

    def _publish_event(self, record: RunRecord) -> None:
        path = self._event_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        state = {"reserved": "running", "verified": "collecting"}.get(record.state, record.state)
        deadline = None
        if record.state in UNSEALED:
            deadline = record.producer_deadline
        elif record.state == "collecting":
            deadline = record.collection_deadline
        elif record.state == "verified":
            deadline = record.verified_at + record.collection_seconds
        data = {
            "run_id": record.run_id,
            "state": state,
            "reason": record.reason,
            "expected_spans": record.expected_spans,
            "observed_spans": record.observed_spans,
            "deadline": deadline,
            "trace_count": None,
            "search_calls": None,
            "timeout_calls": None,
            "affected_traces": None,
            "affected_traces_with_answer": None,
        }
        if record.state == "ready" and record.snapshot is not None:
            data.update(record.snapshot["summary"])
        text = json.dumps(data, sort_keys=True) + "\n"
        try:
            write_run_file(path, text, public=True)
        except FileExistsError:
            if path.read_text(encoding="utf-8") != text:
                raise ValueError(f"{record.run_id}: 같은 revision의 공개 내용이 다르다") from None
