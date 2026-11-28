"""Agent 실행: 문항마다 run_question → Span. 끝나면 run_id를 출력한다.

예: uv run python scripts/run_agent.py --mock --limit 3
모드·장애는 .env의 AGENT_MODE, AGENT_FAULT. 보낼 곳은 AGENTSCOPE_BACKEND.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from agent.llm import MOCK_REPLIES, MockLLM, OpenRouterClient
from agent.loop import run_question
from contracts.models import Fault, Mode, ResourceAttrs, make_run_id
from data.hotpotqa import load_sample
from storage.producer_evidence import ProducerEvidence
from storage.producer_guard import ProducerGuard, ProducerStopped
from storage.publication_status import record_publication_status
from storage.run_publication import RunManifest, reserve_run, seal_run
from storage.run_recovery import producer_exited
from storage.run_registry import RUN_ID_ENV, RUN_TOKEN_ENV, RunRegistry
from telemetry import otel
from telemetry.otel import setup


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="앞에서 N문항만")
    parser.add_argument("--mock", action="store_true", help="네트워크 없이 MockLLM")
    parser.add_argument("--fixtures", action="store_true", help="저장소의 샘플 문항을 사용한다")
    parser.add_argument(
        "--publication-state-dir",
        type=Path,
        metavar="STATE_DIR",
        help="실행을 예약하고 검색 장애 공개에 사용할 기대 Span 목록을 기록한다",
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env")

    mode = Mode(os.environ.get("AGENT_MODE", "toolcall"))
    fault = Fault(os.environ.get("AGENT_FAULT", "none"))
    state_dir = args.publication_state_dir
    managed_id, token = os.environ.get(RUN_ID_ENV), os.environ.get(RUN_TOKEN_ENV)
    registry = None
    started = None
    guard = None
    run_id = managed_id or make_run_id("mock" if args.mock else os.environ["LLM_MODEL_ALIAS"], mode)
    if managed_id is not None or token is not None:
        if not managed_id or not token or state_dir is None:
            parser.error("감독 실행의 ID, 토큰, 상태 경로가 필요하다")
        registry = RunRegistry(state_dir)
        try:
            record = registry.get(run_id)
            guard = ProducerGuard(sys.stdin.fileno(), record.producer_deadline)
            guard.check_active()
            started = registry.claim(run_id, token)
        except ProducerStopped as exc:
            parser.exit(1, f"{exc.reason}\n")
        except ValueError as exc:
            parser.exit(1, f"{exc}\n")
        otel.RUNS_DIR = state_dir / "raw"
    elif state_dir is not None:
        try:
            reserve_run(state_dir, run_id)
        except FileExistsError:
            parser.exit(1, f"{run_id}: 이미 예약된 실행 ID\n")
        record_publication_status(state_dir, run_id, "running")
    evidence = ProducerEvidence() if state_dir is not None else None
    try:
        items = (
            json.loads((root / "fixtures" / "hotpotqa_sample.json").read_text(encoding="utf-8"))
            if args.fixtures
            else load_sample()
        )[: args.limit]
        if state_dir is not None and not items:
            raise ValueError("공개할 실행의 문항이 하나 이상 필요하다")
        if args.mock:
            llm = MockLLM(MOCK_REPLIES[-1:] if mode == Mode.CLOSEDBOOK else None)
        else:
            llm = OpenRouterClient.from_env(before_attempt=guard.check_active if guard else None)
        provider = setup(
            ResourceAttrs(run_id=run_id, mode=mode, fault=fault),
            sampler=ALWAYS_ON if evidence is not None else None,
        )
        try:
            if evidence is not None:
                provider.add_span_processor(evidence)
            for item in items:
                if guard is not None:
                    guard.check_active()
                if evidence is None:
                    run_question(item, llm, mode, fault)
                    continue
                evidence.start_question(item["id"])
                run_question(item, llm, mode, fault, on_search=evidence.search_attempted)
                evidence.finish_question()
            if evidence is not None:
                manifest = RunManifest(
                    run_id=run_id,
                    question_ids=tuple(item["id"] for item in items),
                    spans=tuple(evidence.spans),
                )
                if registry is not None:
                    guard.begin_drain(started.collection_seconds)
                    registry.seal(started, manifest)
        finally:
            provider.shutdown()
        if state_dir is not None and registry is None:
            seal_run(state_dir, manifest)
    except ProducerStopped as exc:
        producer_exited(registry, run_id, exc.reason)
        parser.exit(1, f"{exc.reason}\n")
    except Exception:
        if registry is not None:
            producer_exited(registry, run_id, "producer_failed")
        elif state_dir is not None:
            record_publication_status(state_dir, run_id, "failed", reason="producer_failed")
        raise
    finally:
        if guard is not None:
            guard.finish()
    print(run_id)


if __name__ == "__main__":
    main()
