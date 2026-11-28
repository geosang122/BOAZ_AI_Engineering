"""데모 공개 상태를 파일로 기록하고 기대 Span이 도착할 때까지 기다린다."""

import json
from collections.abc import Callable
from pathlib import Path
from time import sleep, time
from typing import Literal

from clickhouse_connect.driver.exceptions import OperationalError

from storage.backend import Store
from storage.run_publication import (
    MANIFEST_FILE,
    PUBLICATION_FILE,
    RunManifest,
    RunNotReady,
    publish_search_timeouts,
    write_run_file,
)
from storage.transform import check_run_id

PublicationState = Literal["running", "collecting", "ready", "incomplete", "failed"]


def record_publication_status(
    state_dir: Path,
    run_id: str,
    state: PublicationState,
    *,
    reason: str = "",
    expected_spans: int | None = None,
    observed_spans: int | None = None,
    deadline: float | None = None,
    summary: dict | None = None,
) -> dict:
    folder = state_dir / "grafana"
    folder.mkdir(parents=True, exist_ok=True)
    data = {
        "run_id": check_run_id(run_id),
        "state": state,
        "reason": reason,
        "expected_spans": expected_spans,
        "observed_spans": observed_spans,
        "deadline": deadline,
        "search_calls": None,
        "timeout_calls": None,
        "affected_traces": None,
        "affected_traces_with_answer": None,
        "trace_count": None,
    }
    if state == "ready" and summary is not None:
        data.update(summary)
    phase = {"running": 0, "collecting": 1}.get(state, 2)
    path = folder / f"{run_id}-{phase}.jsonl"
    try:
        write_run_file(path, json.dumps(data) + "\n", replace=phase == 1, public=True)
    except FileExistsError:
        return json.loads(path.read_text(encoding="utf-8"))
    return data


def follow_publication(
    run_id: str, source_factory: Callable[[], Store], state_dir: Path, wait_seconds: float
) -> dict:
    """같은 실행의 공개 기한을 보존하고 준비된 결과나 종료 사유를 반환한다."""
    check_run_id(run_id)
    terminal = state_dir / "grafana" / f"{run_id}-2.jsonl"
    if terminal.is_file():
        return json.loads(terminal.read_text(encoding="utf-8"))
    manifest_path = state_dir / run_id / MANIFEST_FILE
    try:
        manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RunNotReady(f"{run_id}: 생산자 목록이 아직 없다") from exc
    except ValueError:
        return record_publication_status(state_dir, run_id, "failed", reason="invalid_manifest")
    if manifest.run_id != run_id:
        return record_publication_status(state_dir, run_id, "failed", reason="invalid_manifest")

    collecting = state_dir / "grafana" / f"{run_id}-1.jsonl"
    deadline = manifest_path.stat().st_mtime + wait_seconds
    expected = len(manifest.spans)
    observed = 0
    reason = ""
    if collecting.is_file():
        previous = json.loads(collecting.read_text(encoding="utf-8"))
        deadline = previous["deadline"]
        observed = previous["observed_spans"]
        reason = previous["reason"]

    snapshot = state_dir / run_id / PUBLICATION_FILE
    if snapshot.is_file():
        summary = json.loads(snapshot.read_text(encoding="utf-8"))["summary"]
        return record_publication_status(
            state_dir,
            run_id,
            "ready",
            expected_spans=expected,
            observed_spans=expected,
            deadline=deadline,
            summary=summary,
        )

    status = record_publication_status(
        state_dir,
        run_id,
        "collecting",
        expected_spans=expected,
        observed_spans=observed,
        deadline=deadline,
        reason=reason,
    )
    source = None
    delay = 1.0
    while time() < deadline:
        try:
            if source is None:
                source = source_factory()
            snapshot = publish_search_timeouts(run_id, source, state_dir, confirm_by=deadline)
            summary = json.loads(snapshot.read_text(encoding="utf-8"))["summary"]
            return record_publication_status(
                state_dir,
                run_id,
                "ready",
                expected_spans=expected,
                observed_spans=expected,
                deadline=deadline,
                summary=summary,
            )
        except RunNotReady as exc:
            status["observed_spans"] = exc.observed_spans
            status["reason"] = ""
        except (OperationalError, ConnectionError, TimeoutError):
            source = None
            status["reason"] = "source_unavailable"
        except (ValueError, KeyError, OSError):
            return record_publication_status(
                state_dir,
                run_id,
                "failed",
                expected_spans=expected,
                observed_spans=status["observed_spans"],
                deadline=deadline,
                reason="verification_failed",
            )
        record_publication_status(
            state_dir,
            run_id,
            "collecting",
            expected_spans=expected,
            observed_spans=status["observed_spans"],
            deadline=deadline,
            reason=status["reason"],
        )
        sleep(min(delay, max(0, deadline - time())))
        delay = min(delay * 2, 5)
    unavailable = status["reason"] == "source_unavailable"
    return record_publication_status(
        state_dir,
        run_id,
        "failed" if unavailable else "incomplete",
        expected_spans=expected,
        observed_spans=status["observed_spans"],
        deadline=deadline,
        reason="source_unavailable" if unavailable else "deadline_expired",
    )
