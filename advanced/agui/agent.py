"""AG-UI agent: streams a live `solve_case` investigation, then answers follow-up questions.

`solve_case` is used unchanged. Two observing wrappers turn what it does into AG-UI events:

- `ObservingGateway` wraps the ResilientGateway: every MCP call becomes
  TOOL_CALL_START -> TOOL_CALL_ARGS -> TOOL_CALL_END -> TOOL_CALL_RESULT, the result carrying only
  a summary ({evidence_ref, domain, found, attempts}), never the customer data itself.
- `ObservingSource` wraps the raw MCP source *inside* the ResilientGateway, so each server attempt
  is seen: failed attempts become a CUSTOM `mcp_attempt_failed` event (the UI shows the retry).
- `ObservingTrace` writes the trace as usual (to a demo-only file) and turns every event into
  STATE_DELTA `add /timeline/-`, task_assigned/handoff into STEP_STARTED/STEP_FINISHED.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.cases import CASE_ID_PATTERN
from student_agent.contracts import Contracts
from student_agent.fallback import emit_fallback_trace, insufficient_evidence_output
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
SourceFactory = Callable[[], AbstractAsyncContextManager[Any]]

CASE_IN_TEXT = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_-]*\d\b")
_CURRENT_CALL: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "agui_current_call", default=None)
_DONE = object()


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class ObservingSource:
    """Sits between ResilientGateway and the MCP client: sees every server attempt."""

    def __init__(self, inner: Any, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        current = _CURRENT_CALL.get()
        if current is not None:
            current["attempts"] += 1
        try:
            return await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            if current is not None:
                current["failed_attempts"] += 1
                self._queue.put_nowait(CustomEvent(name="mcp_attempt_failed", value={
                    "toolCallId": current["id"], "tool": tool_name,
                    "attempt": current["attempts"], "error": str(exc)[:160]}))
            raise


class ObservingGateway:
    """Same interface as ResilientGateway (call / try_call); emits TOOL_CALL_* events."""

    def __init__(self, inner: ResilientGateway, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)

    def _start(self, tool_name: str, case_id: str, arguments: dict[str, str]) -> dict[str, Any]:
        call = {"id": _uid("call"), "tool": tool_name, "attempts": 0, "failed_attempts": 0}
        self._queue.put_nowait(ToolCallStartEvent(toolCallId=call["id"], toolCallName=tool_name))
        self._queue.put_nowait(ToolCallArgsEvent(
            toolCallId=call["id"], delta=json.dumps({"case_id": case_id, **arguments})))
        self._queue.put_nowait(ToolCallEndEvent(toolCallId=call["id"]))
        return call

    def _finish(self, call: dict[str, Any], evidence: dict[str, Any] | None,
                error_kind: str | None) -> None:
        summary: dict[str, Any] = {
            "ok": evidence is not None,
            "attempts": call["attempts"],  # 0 = served from the idempotency cache
            "retries": max(0, call["attempts"] - 1),
        }
        if evidence is not None:
            summary.update(evidence_ref=evidence["evidence_ref"], domain=evidence.get("domain"),
                           found=evidence["data"].get("found") is not False)
        else:
            summary["error_kind"] = error_kind
        self._queue.put_nowait(ToolCallResultEvent(
            messageId=_uid("msg"), toolCallId=call["id"], role="tool",
            content=json.dumps(summary)))
        self._queue.put_nowait(StateDeltaEvent(delta=[{
            "op": "add", "path": "/tool_calls/-",
            "value": {"id": call["id"], "tool": call["tool"], **summary}}]))

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call = self._start(tool_name, case_id, arguments)
        token = _CURRENT_CALL.set(call)
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            self._finish(call, None, str(exc.kind))
            raise
        finally:
            _CURRENT_CALL.reset(token)
        self._finish(call, evidence, None)
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        call = self._start(tool_name, case_id, arguments)
        token = _CURRENT_CALL.set(call)
        try:
            outcome = await self._inner.try_call(tool_name, case_id=case_id, **arguments)
        finally:
            _CURRENT_CALL.reset(token)
        self._finish(call, outcome.evidence if outcome.ok else None,
                     str(outcome.error_kind) if outcome.error_kind else None)
        return outcome


class ObservingTrace:
    """Writes the trace like TraceWriter, and mirrors it to the UI."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue
        self.open_steps: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        kind = event["event_type"]
        if kind == "task_assigned" and event.get("target"):
            self.open_steps.append(event["target"])
            self._queue.put_nowait(StepStartedEvent(stepName=event["target"]))
        elif kind == "handoff" and event["actor"] in self.open_steps:
            self.open_steps.remove(event["actor"])
            self._queue.put_nowait(StepFinishedEvent(stepName=event["actor"]))
        item = {key: event.get(key) for key in (
            "occurred_at", "actor", "event_type", "target", "decision_code", "tool_name")}
        item["evidence_refs"] = event.get("evidence_refs", [])
        self._queue.put_nowait(StateDeltaEvent(delta=[
            {"op": "add", "path": "/timeline/-", "value": item}]))
        return event

    def close_open_steps(self) -> list[BaseEvent]:
        events: list[BaseEvent] = [StepFinishedEvent(stepName=name)
                                   for name in reversed(self.open_steps)]
        self.open_steps.clear()
        return events


# ============================ answers from the output only =================================

def answer_question(question: str, output: dict[str, Any] | None) -> str:
    """Rule-based answer, built ONLY from the finished output (no LLM, no new MCP calls)."""
    if output is None:
        return ("Thread này chưa có kết quả điều tra. Hãy chọn một case_id và bấm Điều tra "
                "trước, rồi hỏi tiếp.")
    q = question.lower()
    a = output["assessment"]
    fin = output["financial_resolution"]
    parts: list[str] = []
    if any(k in q for k in ("hoàn", "bao nhiêu", "refund", "tiền", "how much")):
        if fin["refund_lines"]:
            lines = "; ".join(f"{line['reason_code']} {line['amount_brl']} BRL "
                              f"(entity {line['entity_id']})" for line in fin["refund_lines"])
            total = f"{fin['recommended_refund_brl']} {fin['currency']}"
            parts.append(f"Đề xuất hoàn {total}: {lines}.")
        else:
            parts.append("Không đề xuất hoàn tiền cho case này (0 BRL).")
    if any(k in q for k in ("ai chịu", "trách nhiệm", "lỗi của ai", "responsible", "who")):
        parties = output["root_cause_analysis"]["responsible_parties"]
        parts.append("Bên chịu trách nhiệm: " + (", ".join(
            f"{p['party_type']}" + (f" ({p['party_id']})" if p["party_id"] else "")
            for p in parties) if parties else "không xác định bên nào") + ".")
    if any(k in q for k in ("bằng chứng", "evidence", "ref", "chứng cứ")):
        parts.append(f"Bằng chứng ({len(output['evidence_refs'])} ref do MCP cấp): "
                     + ", ".join(output["evidence_refs"]) + ".")
    if any(k in q for k in ("xung đột", "conflict", "lệch")):
        conflicts = output.get("data_conflicts", [])
        parts.append("Xung đột dữ liệu: " + ("; ".join(
            f"{c['field']} ({' vs '.join(c['sources'])}) → chọn {c['selected_source']}"
            for c in conflicts) if conflicts else "không có") + ".")
    if any(k in q for k in ("vấn đề", "kết luận", "issue", "trạng thái", "tin cậy", "confidence",
                            "status", "vì sao", "why")):
        causes = ", ".join(c["cause_code"] for c in output["root_cause_analysis"]["ranked_causes"])
        parts.append(f"Kết luận: {a['primary_issue']} ({a['case_status']}), confidence "
                     f"{a['confidence']}; nguyên nhân: {causes or 'không rõ'}.")
    if not parts:
        parts.append(f"Case {output['case_id']}: {a['primary_issue']} ({a['case_status']}), hoàn "
                     f"{fin['recommended_refund_brl']} BRL. Bạn có thể hỏi: hoàn bao nhiêu, ai "
                     "chịu trách nhiệm, bằng chứng nào, có xung đột dữ liệu không.")
    return " ".join(parts)


def _text_message(text: str) -> list[BaseEvent]:
    message_id = _uid("msg")
    chunks = [text[i:i + 48] for i in range(0, len(text), 48)] or [""]
    return [TextMessageStartEvent(messageId=message_id, role="assistant"),
            *[TextMessageContentEvent(messageId=message_id, delta=c) for c in chunks if c],
            TextMessageEndEvent(messageId=message_id)]


# ============================ the agent ====================================================

class AguiAgent:
    def __init__(self, root: Path, source_factory: SourceFactory, *,
                 solver: Solver = solve_case, trace_path: Path | None = None,
                 contracts: Contracts | None = None) -> None:
        self.root = root.resolve()
        self.source_factory = source_factory
        self.solver = solver
        self.trace_path = trace_path or self.root / "traces" / "agui-trace.jsonl"
        self.contracts = contracts or Contracts(self.root / "contracts" / "schemas")
        self.threads: dict[str, dict[str, Any]] = {}  # threadId -> {"case_id", "output"}

    def list_case_ids(self) -> list[str]:
        return sorted(p.stem for p in (self.root / "inputs").glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def _load_case(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"invalid case_id {case_id!r}")
        path = self.root / "inputs" / f"{case_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def _last_user_text(run: RunAgentInput) -> str:
        for message in reversed(run.messages):
            if message.role == "user":
                return message.content if isinstance(message.content, str) else ""
        return ""

    def _requested_case(self, run: RunAgentInput) -> str | None:
        props = run.forwarded_props if isinstance(run.forwarded_props, dict) else {}
        if isinstance(props.get("case_id"), str):
            return props["case_id"]
        match = CASE_IN_TEXT.search(self._last_user_text(run))
        return match.group(0) if match else None

    async def run(self, run: RunAgentInput) -> AsyncIterator[BaseEvent]:
        yield RunStartedEvent(threadId=run.thread_id, runId=run.run_id)
        case_id = self._requested_case(run)
        if case_id is None:
            output = self.threads.get(run.thread_id, {}).get("output")
            for event in _text_message(answer_question(self._last_user_text(run), output)):
                yield event
            yield RunFinishedEvent(threadId=run.thread_id, runId=run.run_id)
            return
        async for event in self._investigate(run, case_id):
            yield event

    async def _investigate(self, run: RunAgentInput, case_id: str) -> AsyncIterator[BaseEvent]:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), queue)
        yield StateSnapshotEvent(snapshot={"status": "running", "case_id": case_id,
                                           "timeline": [], "tool_calls": [], "output": None,
                                           "error": None})

        async def work() -> None:
            try:
                case = self._load_case(case_id)
                async with self.source_factory() as raw:
                    gateway = ResilientGateway(ObservingSource(raw, queue))
                    observed = ObservingGateway(gateway, queue)
                    trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                    try:
                        output = await self.solver(case, observed, trace)
                    except GatewayError as exc:  # same policy as the CLI: report, never guess
                        output = insufficient_evidence_output(case_id, reason=f"TOOL_{exc.kind}")
                        emit_fallback_trace(trace, case_id, f"TOOL_{exc.kind}")
                    finally:
                        gateway.forget_case(case_id)
                    self.contracts.validate_output(output, f"output {case_id}")
                    if output.get("case_id") != case_id:
                        raise ValueError("solver returned a mismatched case_id")
                    trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                queue.put_nowait((_DONE, output, None))
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - every failure must end the stream
                queue.put_nowait((_DONE, None, f"{type(exc).__name__}: {exc}"))

        task = asyncio.create_task(work())
        try:
            while True:
                item = await queue.get()
                if isinstance(item, tuple) and item and item[0] is _DONE:
                    _, output, error = item
                    break
                yield item
            for event in trace.close_open_steps():
                yield event
            if error is not None:
                yield StateDeltaEvent(delta=[{"op": "replace", "path": "/status", "value": "error"},
                                             {"op": "replace", "path": "/error", "value": error}])
                yield RunErrorEvent(message=f"Investigation of {case_id} failed: {error}",
                                    code="SOLVER_ERROR")
                return  # nothing after RUN_ERROR
            self.threads[run.thread_id] = {"case_id": case_id, "output": output}
            yield StateDeltaEvent(delta=[{"op": "replace", "path": "/output", "value": output},
                                         {"op": "replace", "path": "/status", "value": "done"}])
            for event in _text_message(answer_question("kết luận hoàn bao nhiêu ai chịu", output)):
                yield event
            yield RunFinishedEvent(threadId=run.thread_id, runId=run.run_id)
        finally:
            if not task.done():  # client went away mid-run: stop the investigation
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
