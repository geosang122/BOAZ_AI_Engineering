# dashboard/ — Grafana 대시보드와 알림

담당: 역할4. Grafana가 뜰 때 이 폴더를 읽는다 (provisioning, `docker-compose.yml`).

- **입력**: ClickHouse의 `mart_run_question`, `mart_eval`
- **확인**: `scripts/up.py` → `scripts/seed_data.py --fixtures` → http://localhost:3000 대시보드 `AgentScope`

| 파일 | 내용 |
|---|---|
| `agentscope.json` | 대시보드. 지금은 '실행별 결과' 표 하나 |
| `alerts.yaml` | 알림 규칙. 지금은 'HTTP 200인데 틀린 답 비율 50% 초과' 하나 |
| `provider.yaml` | 이 폴더의 *.json을 대시보드로 올리는 설정 |

TODO: 실패 유형 막대, 모드별(toolcall/react/closedbook)·장애별 비교, 토큰·지연·재시도 패널, 알림 받을 곳(contact point).
Grafana 화면에서 고친 뒤 JSON으로 내보내 `agentscope.json`에 덮어쓰면 된다.

## 실행 수집 상태 데모

Compose를 띄우고 모의 에이전트 실행과 수집 상태 관찰을 순서대로 실행한다.

```sh
uv run python scripts/run_agent.py --mock --fixtures --limit 1 --publication-state-dir runs/publications
uv run python scripts/transform.py <run_id> --publish-search-timeouts runs/publications --wait-for-spans 60
```

Grafana의 **AgentScope 실행 수집 상태** 표는 검증이 끝난 실행의 검색 횟수와 시간 초과 건수를 표시한다. 수집 중이거나 실패한 실행에서는 확인한 Span 수와 상태가 표시된다. 로컬 상태 경로를 바꿨다면 Compose의 `AGENTSCOPE_PUBLICATION_STATE_DIR`과 두 명령의 경로를 맞춘다. ClickHouse에는 `grafana/` 하위의 공개 파일만 읽기 전용으로 연결한다.

검색을 하지 않는 정상 사례는 `AGENT_MODE=closedbook`, 검색 시간 초과 사례는 `AGENT_MODE=toolcall`과 `AGENT_FAULT=tool_timeout`으로 실행한다. 수집 기한은 기대 목록이 확정된 시점부터 계산한다. 같은 실행을 다시 조회하면 앞서 공개된 최종 상태를 반환한다.
