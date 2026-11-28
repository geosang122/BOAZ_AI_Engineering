"""Agent 실행: 문항마다 run_question → Span. 끝나면 run_id를 출력한다.

예: uv run python scripts/run_agent.py --mock --limit 3
모드·장애는 .env의 AGENT_MODE, AGENT_FAULT. 보낼 곳은 AGENTSCOPE_BACKEND.
"""

import argparse
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from agent.llm import MOCK_REPLIES, MockLLM, OpenRouterClient
from agent.loop import run_question
from contracts.models import Fault, Mode, ResourceAttrs, make_run_id
from data.hotpotqa import load_sample
from storage.producer_evidence import ProducerEvidence
from storage.publication_status import record_publication_status
from storage.run_publication import RunManifest, reserve_run, seal_run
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
    items = (
        json.loads((root / "fixtures" / "hotpotqa_sample.json").read_text(encoding="utf-8"))
        if args.fixtures
        else load_sample()
    )[: args.limit]
    state_dir = args.publication_state_dir
    if state_dir is not None and not items:
        parser.error("공개할 실행의 문항이 하나 이상 필요하다")
    run_id = make_run_id("mock" if args.mock else os.environ["LLM_MODEL_ALIAS"], mode)
    evidence = None
    if state_dir is not None:
        try:
            reserve_run(state_dir, run_id)
        except FileExistsError:
            parser.exit(1, f"{run_id}: 이미 예약된 실행 ID\n")
        record_publication_status(state_dir, run_id, "running")
        evidence = ProducerEvidence()
    try:
        if args.mock:
            llm = MockLLM(MOCK_REPLIES[-1:] if mode == Mode.CLOSEDBOOK else None)
        else:
            llm = OpenRouterClient.from_env()
        provider = setup(
            ResourceAttrs(run_id=run_id, mode=mode, fault=fault),
            sampler=ALWAYS_ON if evidence is not None else None,
        )
        try:
            if evidence is not None:
                provider.add_span_processor(evidence)
            for item in items:
                if evidence is None:
                    run_question(item, llm, mode, fault)
                    continue
                evidence.start_question(item["id"])
                run_question(item, llm, mode, fault, on_search=evidence.search_attempted)
                evidence.finish_question()
        finally:
            provider.shutdown()
        if evidence is not None:
            seal_run(
                state_dir,
                RunManifest(
                    run_id=run_id,
                    question_ids=tuple(item["id"] for item in items),
                    spans=tuple(evidence.spans),
                ),
            )
    except Exception:
        if state_dir is not None:
            record_publication_status(state_dir, run_id, "failed", reason="producer_failed")
        raise
    print(run_id)


if __name__ == "__main__":
    main()
