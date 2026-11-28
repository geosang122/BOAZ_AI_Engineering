"""동기 에이전트의 호출 시도와 종료된 Span을 문항별로 대조한다."""

from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor

from contracts.models import InvokeAgentAttrs
from storage.run_publication import ExpectedSpan, span_evidence
from storage.transform import OP_KEY

QUESTION_KEY = InvokeAgentAttrs.model_fields["question_id"].alias


class ProducerEvidence(SpanProcessor):
    def __init__(self):
        self.spans: list[ExpectedSpan] = []
        self._question_id: str | None = None
        self._roots = 0
        self._search_attempts = 0
        self._search_spans = 0
        self._invalid = False

    def start_question(self, question_id: str) -> None:
        self._question_id = question_id
        self._roots = 0
        self._search_attempts = 0
        self._search_spans = 0
        self._invalid = False

    def search_attempted(self) -> None:
        self._search_attempts += 1

    def on_end(self, span: ReadableSpan) -> None:
        attrs = span.attributes or {}
        operation = attrs.get(OP_KEY)
        if operation not in ("invoke_agent", "chat", "execute_tool"):
            return
        if span.context is None:
            self._invalid = True
            return
        if operation == "invoke_agent":
            self._roots += 1
            self._invalid |= attrs.get(QUESTION_KEY) != self._question_id
        if operation == "execute_tool":
            self._search_spans += 1
        self.spans.append(
            span_evidence(
                f"{span.context.trace_id:032x}",
                f"{span.context.span_id:016x}",
                f"{span.parent.span_id:016x}" if span.parent else None,
                attrs,
            )
        )

    def finish_question(self) -> None:
        if self._invalid or self._roots != 1 or self._search_attempts != self._search_spans:
            raise ValueError(
                f"생산자 검증 실패: 루트 {self._roots}개, "
                f"검색 시도 {self._search_attempts}회, 검색 Span {self._search_spans}개"
            )
