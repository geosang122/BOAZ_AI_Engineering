import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from storage.run_publication import MANIFEST_FILE, RunManifest

ROOT = Path(__file__).resolve().parents[1]
RUN = """
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from opentelemetry.trace import INVALID_SPAN_CONTEXT, NonRecordingSpan

from scripts.run_agent import main
from telemetry import otel

state = Path(sys.argv[1])
omit_span = sys.argv[2] == "True"
otel.RUNS_DIR = state / "raw"
sys.argv = [
    "run_agent.py", "--mock", "--fixtures", "--limit", "1",
    "--publication-state-dir", str(state),
]
if omit_span:
    without_span = nullcontext(NonRecordingSpan(INVALID_SPAN_CONTEXT))
    with patch("agent.loop.tool_span", return_value=without_span):
        main()
else:
    main()
"""


@pytest.mark.parametrize("mode, expected_searches", [("toolcall", 1), ("closedbook", 0)])
def test_runner_seals_actual_span_evidence(tmp_path, mode, expected_searches):
    result = subprocess.run(
        [sys.executable, "-c", RUN, str(tmp_path), "False"],
        cwd=ROOT,
        env={
            **os.environ,
            "AGENTSCOPE_BACKEND": "duckdb",
            "AGENT_MODE": mode,
            "AGENT_FAULT": "none",
            "OTEL_TRACES_SAMPLER": "always_off",
        },
        capture_output=True,
        check=True,
        text=True,
        timeout=20,
    )
    run_id = result.stdout.strip()
    manifest = RunManifest.model_validate_json(
        (tmp_path / run_id / MANIFEST_FILE).read_text(encoding="utf-8")
    )
    assert sum(s.operation == "execute_tool" for s in manifest.spans) == expected_searches
    (root,) = [s for s in manifest.spans if s.operation == "invoke_agent"]
    assert root.answer_returned is True and len(manifest.question_ids) == 1


def test_runner_reports_missing_search_span_even_when_search_runs(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", RUN, str(tmp_path), "True"],
        cwd=ROOT,
        env={
            **os.environ,
            "AGENTSCOPE_BACKEND": "duckdb",
            "AGENT_MODE": "toolcall",
            "AGENT_FAULT": "none",
        },
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert "검색 시도 1회, 검색 Span 0개" in result.stderr
    (failed,) = (tmp_path / "grafana").glob("*-2.jsonl")
    status = json.loads(failed.read_text(encoding="utf-8"))
    assert status["state"] == "failed" and status["timeout_calls"] is None
    assert not (tmp_path / status["run_id"] / MANIFEST_FILE).exists()
