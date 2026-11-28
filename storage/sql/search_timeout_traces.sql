-- Trace별 검색 호출과 시간 초과. DuckDB와 ClickHouse 공통 쿼리.
WITH search_counts AS (
    SELECT
        run_id,
        trace_id,
        count(DISTINCT span_id) AS search_calls,
        count(DISTINCT CASE WHEN error_type = 'timeout' THEN span_id END) AS timeout_calls
    FROM clean_tool_calls
    WHERE run_id = '{run_id}' AND tool_name = 'search'
    GROUP BY run_id, trace_id
)
SELECT
    a.run_id AS run_id,
    a.question_id AS question_id,
    a.trace_id AS trace_id,
    CAST(COALESCE(s.search_calls, 0) AS BIGINT) AS search_calls,
    CAST(COALESCE(s.timeout_calls, 0) AS BIGINT) AS timeout_calls,
    CAST(a.answer IS NOT NULL AS BOOLEAN) AS answer_returned
FROM clean_agent_runs AS a
LEFT JOIN search_counts AS s ON s.run_id = a.run_id AND s.trace_id = a.trace_id
WHERE a.run_id = '{run_id}'
ORDER BY a.question_id, a.trace_id
