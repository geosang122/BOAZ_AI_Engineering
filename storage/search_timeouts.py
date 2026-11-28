"""검색 시간 초과를 Trace별로 조회하고 같은 결과에서 실행별 요약을 계산한다."""

from dataclasses import dataclass

from storage.backend import Store
from storage.transform import SQL_DIR, check_run_id


@dataclass(frozen=True)
class SearchTimeoutTrace:
    run_id: str
    question_id: str
    trace_id: str
    search_calls: int
    timeout_calls: int
    answer_returned: bool


@dataclass(frozen=True)
class SearchTimeoutSummary:
    trace_count: int
    search_calls: int
    timeout_calls: int
    affected_traces: int
    affected_traces_with_answer: int


def read_search_timeouts(
    run_id: str, store: Store
) -> tuple[list[SearchTimeoutTrace], SearchTimeoutSummary]:
    """Trace 상세와 실행 요약을 반환한다. trace_count=0이면 조회 가능한 Trace가 없다."""
    check_run_id(run_id)
    sql = (SQL_DIR / "search_timeout_traces.sql").read_text(encoding="utf-8")
    traces = []
    trace_ids = set()
    for row in store.query(sql.format(run_id=run_id)):
        trace = SearchTimeoutTrace(*row)
        if trace.trace_id in trace_ids:
            raise ValueError(f"중복 에이전트 루트: run_id={run_id}, trace_id={trace.trace_id}")
        trace_ids.add(trace.trace_id)
        traces.append(trace)

    affected = [trace for trace in traces if trace.timeout_calls > 0]
    summary = SearchTimeoutSummary(
        trace_count=len(traces),
        search_calls=sum(trace.search_calls for trace in traces),
        timeout_calls=sum(trace.timeout_calls for trace in traces),
        affected_traces=len(affected),
        affected_traces_with_answer=sum(trace.answer_returned for trace in affected),
    )
    return traces, summary
