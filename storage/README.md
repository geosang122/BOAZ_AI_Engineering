# storage/ — raw → clean → mart

담당: 역할3

- **입력**: raw Span (ClickHouse `otel_traces` 또는 `runs/<run_id>.jsonl`), HotpotQA 문항
- **출력**: `gold_*`, `clean_*`, `mart_run_question` (`contracts/tables.sql`)
- **실행**: `uv run python scripts/transform.py <run_id>`, `uv run python scripts/seed_data.py`
- **mock**: `Store("duckdb")` — 서버 없이 같은 테이블. 샘플 입력은 `fixtures/spans.jsonl`
  (`runs/20261118_mock_toolcall_090000.jsonl`로 복사하면 `read_raw`가 그대로 읽는다)

| 파일 | 내용 |
|---|---|
| `backend.py` | `Store`: 두 DB를 `execute`/`query`/`insert`로, `load_fixtures` |
| `raw.py` | `read_raw()`: 두 곳의 Span을 같은 모양 dict로 |
| `transform.py` | `raw_to_clean()` 파이썬, `clean_to_mart()` SQL |
| `gold.py` | `load_gold()` |
| `sql/mart_run_question.sql` | 두 DB 공통 SQL |

같은 run_id로 다시 돌려도 결과가 같아야 한다 (먼저 지우고 넣기).

## 검색 장애 검증

팀 샘플 [4문항](../fixtures/hotpotqa_sample.json)을 같은 `MockLLM`과 `toolcall` 모드로 실행했다. 조건별로 검색 호출 4회, LLM 호출 8회가 기록됐다.

| 장애 설정 | 검색 시간 초과 | 반환 제목 | 근거 제목을 모두 찾은 문항 | 답을 반환한 문항 |
|---|---:|---:|---:|---:|
| `none` | 0 | 8 | 0 | 4 |
| `distractor_only` | 0 | 8 | 0 | 4 |
| `tool_timeout` | 4 | 0 | 0 | 4 |

시간 초과 조건에서도 두 LLM 호출이 모두 HTTP 200이고 최종 답을 반환한 문항이 4개였다. 첫 문항의 답 `yes`는 정답과 일치했다. 검색 시간 초과는 `clean_tool_calls.error_type`에서 확인한다. `mart_run_question.error_type`은 최상위 에이전트 Span의 오류이고, `all_http_200`은 LLM 호출의 최종 HTTP 상태다. 검색 결과는 `clean_retrievals`에서 `run_id`, `trace_id`, `span_id`로 해당 검색 호출과 연결할 수 있다.

### 재현 절차

1. 조건별로 별도 프로세스와 `run_id`를 사용한다. `AGENTSCOPE_BACKEND=duckdb`에서 샘플 4문항을 `run_question`에 넘기고, `ResourceAttrs.fault`와 실행 인자의 `Fault` 값을 맞춘다. `provider.shutdown()`으로 Span 내보내기를 완료한다.
2. 같은 문항을 `load_gold`로 적재한 뒤 `raw_to_clean`과 `clean_to_mart`를 실행한다. 조건별로 Trace 4개와 Span 16개를 확인하고 위 표의 검색 건수와 문항별 결과를 대조한다.
3. ClickHouse 검증에는 같은 JSONL의 Span을 OTLP로 변환해 Collector로 한 번 보낸다. 해당 `run_id`의 고유 Span 16개가 도착한 뒤 같은 정답을 적재하고 변환한다. 각 장애 조건에서 `mart_run_question` 4행의 17개 필드와 검색 오류, 문단 제목 및 순위가 DuckDB 결과와 일치해야 한다.
4. ClickHouse에서 원본을 다시 보내지 않고 변환만 한 번 더 실행한다. 행 수와 값이 유지되는지 확인한다.

`uv run pytest -q`로 기본 회귀 검사를 실행할 수 있다. 위의 장애 조건 비교와 두 저장소 대조는 별도로 수행한 통합 검증이다.
