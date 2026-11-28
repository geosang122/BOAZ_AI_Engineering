"""검색 호출, 영향받은 Trace, 답변 반환을 별개의 지표로 검증한다."""

from datetime import datetime
from unittest.mock import Mock

import pytest

from contracts.models import CleanAgentRun, CleanToolCall, Fault, Mode
from storage.backend import Store
from storage.search_timeouts import SearchTimeoutSummary, SearchTimeoutTrace, read_search_timeouts

RUN_ID = "20261128_mock_toolcall_120000"
OTHER_RUN_ID = "20261128_mock_toolcall_120001"
NORMAL_RUN_ID = "20261128_mock_toolcall_120002"
DUPLICATE_ROOT_RUN_ID = "20261128_mock_toolcall_120003"
UNOBSERVED_RUN_ID = "20261128_mock_toolcall_120004"


@pytest.fixture
def store(tmp_path):
    return Store("duckdb", tmp_path / "search-timeouts.duckdb")


def agent_run(
    run_id: str, question_id: str, trace_id: str, answer: str | None = "yes"
) -> CleanAgentRun:
    return CleanAgentRun(
        run_id=run_id,
        question_id=question_id,
        trace_id=trace_id,
        mode=Mode.TOOLCALL,
        fault=Fault.NONE,
        model="mock/mock-model",
        start_time=datetime(2026, 11, 28, 3),
        duration_ms=50.0,
        answer=answer,
        error_type="no_answer" if answer is None else None,
    )


def search_call(run: CleanAgentRun, span_id: str, error_type: str | None = None) -> CleanToolCall:
    return CleanToolCall(
        run_id=run.run_id,
        question_id=run.question_id,
        trace_id=run.trace_id,
        span_id=span_id,
        tool_name="search",
        duration_ms=5.0,
        error_type=error_type,
    )


def test_search_timeouts_count_calls_and_traces_separately(store):
    first = agent_run(RUN_ID, "q1", "trace-a")
    same_question = agent_run(RUN_ID, "q1", "trace-b")
    no_answer = agent_run(RUN_ID, "q2", "trace-c", answer=None)
    no_search = agent_run(RUN_ID, "q3", "trace-d")
    other_run = agent_run(OTHER_RUN_ID, "q1", "trace-b")
    repeated_span = search_call(first, "a1", "timeout")
    store.insert("clean_agent_runs", [first, same_question, no_answer, no_search, other_run])
    store.insert(
        "clean_tool_calls",
        [
            repeated_span,
            repeated_span,
            search_call(first, "a2"),
            search_call(same_question, "b1"),
            search_call(no_answer, "c1", "timeout"),
            search_call(no_answer, "c2", "timeout"),
            search_call(other_run, "b1", "timeout"),
        ],
    )

    details, summary = read_search_timeouts(RUN_ID, store)

    assert details == [
        SearchTimeoutTrace(RUN_ID, "q1", "trace-a", 2, 1, True),
        SearchTimeoutTrace(RUN_ID, "q1", "trace-b", 1, 0, True),
        SearchTimeoutTrace(RUN_ID, "q2", "trace-c", 2, 2, False),
        SearchTimeoutTrace(RUN_ID, "q3", "trace-d", 0, 0, True),
    ]
    assert summary == SearchTimeoutSummary(
        trace_count=4,
        search_calls=5,
        timeout_calls=3,
        affected_traces=2,
        affected_traces_with_answer=1,
    )


def test_search_timeouts_distinguish_zero_timeouts_from_missing_traces(store):
    observed = agent_run(NORMAL_RUN_ID, "q1", "trace-a")
    store.insert("clean_agent_runs", [observed])
    store.insert("clean_tool_calls", [search_call(observed, "a1")])

    details, summary = read_search_timeouts(NORMAL_RUN_ID, store)
    assert details == [SearchTimeoutTrace(NORMAL_RUN_ID, "q1", "trace-a", 1, 0, True)]
    assert summary == SearchTimeoutSummary(1, 1, 0, 0, 0)
    assert read_search_timeouts(UNOBSERVED_RUN_ID, store) == (
        [],
        SearchTimeoutSummary(0, 0, 0, 0, 0),
    )


def test_search_timeouts_reject_duplicate_roots(store):
    root = agent_run(DUPLICATE_ROOT_RUN_ID, "q1", "trace-a")
    store.insert("clean_agent_runs", [root, root])

    with pytest.raises(ValueError, match="중복 에이전트 루트.*trace_id=trace-a"):
        read_search_timeouts(DUPLICATE_ROOT_RUN_ID, store)


def test_search_timeouts_validate_run_id_before_querying():
    store = Mock(spec=Store)

    with pytest.raises(ValueError, match="run_id 규칙 위반"):
        read_search_timeouts("not-a-run-id", store)

    store.query.assert_not_called()
