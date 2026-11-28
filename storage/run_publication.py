"""호스트의 공용 로컬 디렉터리에서 검색 시간 초과 결과 공개를 검증한다.

생산자는 실행 전에 reserve_run을 호출하고, 모든 Span이 끝나면 seal_run을 호출한다.
종료된 Span에서 span_evidence로 기대 목록을 만든다. 공개 결과는 search-timeouts.json이다.
예약과 공개는 하드 링크를 지원하는 하나의 로컬 파일시스템을 공유한다고 가정한다.
"""

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from os import fsync
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from contracts.models import InvokeAgentAttrs, RunId
from storage.backend import Store
from storage.raw import RUN_ID_KEY, RawSpanWritePending, read_raw
from storage.search_timeouts import read_search_timeouts
from storage.transform import OP_KEY, check_run_id, raw_to_clean

MANIFEST_FILE = "expected-spans.json"
PUBLICATION_FILE = "search-timeouts.json"
ANSWER_KEY = InvokeAgentAttrs.model_fields["answer"].alias
ERROR_KEY = InvokeAgentAttrs.model_fields["error_type"].alias


class RunNotReady(Exception):
    """생산자 목록 또는 원본 Span의 도착을 기다리는 실행."""

    def __init__(self, message: str, *, observed_spans: int = 0):
        super().__init__(message)
        self.observed_spans = observed_spans


class ExpectedSpan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    trace_id: str
    span_id: str
    parent_span_id: str | None
    operation: Literal["invoke_agent", "chat", "execute_tool"]
    search_timed_out: bool | None
    answer_returned: bool | None


def span_evidence(
    trace_id: str, span_id: str, parent_span_id: str | None, attrs: Mapping[str, object]
) -> ExpectedSpan:
    """이 조회가 사용하는 Span 관계와 상태만 남긴다."""
    operation = attrs[OP_KEY]
    return ExpectedSpan(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        operation=operation,
        search_timed_out=(attrs.get(ERROR_KEY) == "timeout")
        if operation == "execute_tool"
        else None,
        answer_returned=(attrs.get(ANSWER_KEY) is not None)
        if operation == "invoke_agent"
        else None,
    )


class RunManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: RunId
    question_ids: tuple[str, ...]
    spans: tuple[ExpectedSpan, ...]

    @model_validator(mode="after")
    def check_trace_structure(self) -> Self:
        if not self.question_ids:
            raise ValueError("예정 문항은 한 개 이상이어야 한다")
        if len({(s.trace_id, s.span_id) for s in self.spans}) != len(self.spans):
            raise ValueError("생산자 목록에 중복 Span ID가 있다")
        roots = [s for s in self.spans if s.operation == "invoke_agent"]
        root_ids = {s.trace_id: s.span_id for s in roots}
        if len(roots) != len(root_ids) or len(roots) != len(self.question_ids):
            raise ValueError("문항마다 유일한 루트 Span이 필요하다")
        for span in self.spans:
            expected_parent = (
                None if span.operation == "invoke_agent" else root_ids.get(span.trace_id)
            )
            if span.trace_id not in root_ids or span.parent_span_id != expected_parent:
                raise ValueError("현재 에이전트의 Span은 루트와 그 직속 호출로 구성된다")
        return self


def reserve_run(state_dir: Path, run_id: str) -> Path:
    """같은 디렉터리 안에서 실행 ID를 한 생산자에게만 예약한다."""
    run_dir = state_dir / check_run_id(run_id)
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


def seal_run(state_dir: Path, manifest: RunManifest) -> Path:
    """실행 전에 예약한 디렉터리에 완성된 생산자 목록을 한 번만 기록한다."""
    path = state_dir / manifest.run_id / MANIFEST_FILE
    write_run_file(path, manifest.model_dump_json())
    return path


def publish_search_timeouts(
    run_id: str, source: Store, state_dir: Path, *, confirm_by: float | None = None
) -> Path:
    """검증된 원본의 상세와 요약을 함께 공개한다. 이전 공개 결과는 불변이다."""
    run_dir = state_dir / check_run_id(run_id)
    try:
        manifest = RunManifest.model_validate_json(
            (run_dir / MANIFEST_FILE).read_text(encoding="utf-8")
        )
    except FileNotFoundError as exc:
        raise RunNotReady(f"{run_id}: 생산자 목록이 아직 없다") from exc
    if manifest.run_id != run_id:
        raise ValueError("생산자 목록의 run_id가 예약 경로와 다르다")
    spans = verify_raw_spans(manifest, source, confirm_by=confirm_by)
    snapshot = json.dumps(build_search_timeout_snapshot(run_id, spans))
    path = run_dir / PUBLICATION_FILE
    try:
        write_run_file(path, snapshot)
    except FileExistsError:
        if path.read_text(encoding="utf-8") != snapshot:
            raise ValueError(f"{run_id}: 이전 공개 결과와 새 결과가 다르다") from None
    return path


def verify_raw_spans(
    manifest: RunManifest,
    source: Store,
    *,
    confirm_by: float | None = None,
    live_jsonl: Path | None = None,
) -> list[dict]:
    run_id = check_run_id(manifest.run_id)
    write_pending = False
    try:
        if live_jsonl is None:
            observed = read_raw(run_id, source)
        else:
            observed = read_raw(run_id, source, live_jsonl=live_jsonl)
    except RawSpanWritePending as exc:
        observed = exc.spans
        write_pending = True
    except FileNotFoundError as exc:
        raise RunNotReady(f"{run_id}: 원본이 아직 없다") from exc
    expected = {(s.trace_id, s.span_id): s for s in manifest.spans}
    matched: dict[tuple[str, str], dict] = {}
    question_ids = Counter()
    for span in observed:
        attrs = span["attributes"]
        found = span_evidence(
            span["trace_id"],
            span["span_id"],
            span["parent_span_id"],
            attrs,
        )
        key = found.trace_id, found.span_id
        if span["resource"][RUN_ID_KEY] != run_id or key not in expected:
            raise ValueError(f"{run_id}: 생산자 목록에 없는 원본 Span")
        if found != expected[key]:
            raise ValueError(f"{run_id}: Span 관계 또는 상태가 생산자 목록과 다르다")
        if key in matched:
            if matched[key] != span:
                raise ValueError(f"{run_id}: 같은 ID의 원본 Span 내용이 다르다")
            continue
        matched[key] = span
        if found.operation == "invoke_agent":
            question_ids[InvokeAgentAttrs.model_validate(attrs).question_id] += 1
    if len(matched) != len(expected):
        raise RunNotReady(
            f"{run_id}: 기대 Span {len(expected)}개 중 {len(matched)}개 도착",
            observed_spans=len(matched),
        )
    if write_pending:
        raise RunNotReady(f"{run_id}: 마지막 Span 기록 중", observed_spans=len(matched))
    if question_ids != Counter(manifest.question_ids):
        raise ValueError(f"{run_id}: 생산자 목록의 문항과 도착한 루트가 다르다")
    if confirm_by is not None and time() >= confirm_by:
        raise RunNotReady(f"{run_id}: 수집 확인 기한 초과", observed_spans=len(matched))
    return list(matched.values())


def build_search_timeout_snapshot(run_id: str, spans: list[dict]) -> dict:
    stage = Store("duckdb", Path(":memory:"))
    raw_to_clean(run_id, stage, spans=spans)
    traces, summary = read_search_timeouts(run_id, stage)
    return {"run_id": run_id, "summary": asdict(summary), "traces": [asdict(row) for row in traces]}


def write_run_file(
    path: Path, contents: str, *, replace: bool = False, public: bool = False
) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            fsync(stream.fileno())
            stream.close()
            if public:
                temporary.chmod(0o644)
            if replace:
                temporary.replace(path)
            else:
                path.hardlink_to(temporary)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)
