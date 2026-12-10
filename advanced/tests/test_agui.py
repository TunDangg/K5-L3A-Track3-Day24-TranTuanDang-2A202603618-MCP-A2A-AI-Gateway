"""AG-UI tests (bonus 2): event ordering, state reconstruction, follow-up chat, RUN_ERROR."""

from __future__ import annotations

import copy
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from advanced.agui.agent import AguiAgent
from ag_ui.core import EventType, RunAgentInput, UserMessage

from student_agent.contracts import Contracts

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).resolve().parents[2]
CASE_ID = "L3A_TEST_001"
ORDER_ID = "o" * 32
REQUIRED_WORKFLOW_EVENTS = {"case_received", "task_assigned", "handoff",
                            "verification_completed", "case_finalized"}

DATA = {  # a canceled order that was charged: refund the captured amount
    "get_order": {"order_id": ORDER_ID, "customer_id": "c1", "order_status": "canceled",
                  "order_estimated_delivery_date": "2018-08-10 00:00:00"},
    "get_order_items": {"order_id": ORDER_ID, "found": True, "items": [
        {"item_id": f"{ORDER_ID}#1", "seller_id": "s1", "product_id": "p1", "price": 40.0,
         "freight_value": 16.47, "shipping_limit_date": "2018-07-25 10:45:15"}]},
    "get_payments": {"order_id": ORDER_ID, "found": True, "payments": [
        {"payment_reference": "pay_1", "authorization_id": "auth_1", "payment_sequential": 1,
         "payment_value": 56.47, "status": "captured"}]},
    "get_refunds": {"order_id": ORDER_ID, "found": True, "refunds": []},
}


class FakeSource:
    """Evidence-shaped answers; optionally fails the first attempt of every call with a 503."""

    def __init__(self, flaky: bool = False) -> None:
        self.flaky = flaky
        self.seen: set[str] = set()

    async def list_tools(self) -> list[str]:
        return sorted(DATA) + ["get_policy"]

    async def call(self, tool: str, *, case_id: str, **args: str) -> dict[str, Any]:
        key = f"{tool}:{json.dumps(args, sort_keys=True)}"
        if self.flaky and key not in self.seen:
            self.seen.add(key)
            raise RuntimeError(f"MCP tool {tool} failed: 503 service unavailable, try again")
        data = ({"topic": args["topic"], "rule": "test"} if tool == "get_policy"
                else copy.deepcopy(DATA[tool]))
        return {"schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": f"ev_TEST_{tool}_{args.get('topic', 'x')}_000000000000",
                "domain": tool.removeprefix("get_"), "data": data}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / f"{CASE_ID}.json").write_text(json.dumps({
        "case_id": CASE_ID, "received_at": "2018-08-01T08:00:00Z", "customer_id": "c1",
        "referenced_order_ids": [ORDER_ID],
        "customer_message": f"My order {ORDER_ID} was canceled but I was still charged."}))
    return tmp_path


def make_agent(root: Path, *, flaky: bool = False, solver=None) -> AguiAgent:
    @asynccontextmanager
    async def factory():
        yield FakeSource(flaky)

    kwargs = {"solver": solver} if solver else {}
    return AguiAgent(root, factory, trace_path=root / "traces" / "agui-trace.jsonl",
                     contracts=Contracts(REPO_ROOT / "contracts" / "schemas"), **kwargs)


def run_input(thread: str, text: str, case_id: str | None = None) -> RunAgentInput:
    return RunAgentInput(threadId=thread, runId=f"run_{text[:6]}", state={}, tools=[],
                         context=[], forwardedProps={"case_id": case_id} if case_id else {},
                         messages=[UserMessage(id="u1", role="user", content=text)])


async def collect(agent: AguiAgent, run: RunAgentInput) -> list[dict[str, Any]]:
    return [e.model_dump(mode="json", by_alias=True, exclude_none=True)
            async for e in agent.run(run)]


def apply_patch(doc: Any, ops: list[dict[str, Any]]) -> Any:
    for op in ops:
        *parents, key = op["path"].split("/")[1:]
        target = doc
        for part in parents:
            target = target[part]
        if op["op"] == "add" and isinstance(target, list):
            target.append(op["value"]) if key == "-" else target.insert(int(key), op["value"])
        elif op["op"] in ("add", "replace"):
            target[key] = op["value"]
        elif op["op"] == "remove":
            del target[int(key) if isinstance(target, list) else key]
    return doc


def assert_ordering(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == EventType.RUN_STARTED
    assert types[-1] in (EventType.RUN_FINISHED, EventType.RUN_ERROR)
    assert types.count(EventType.RUN_FINISHED) + types.count(EventType.RUN_ERROR) == 1

    message: str | None = None  # TEXT_MESSAGE_START -> CONTENT+ -> END, same messageId
    contents = 0
    tool_calls: dict[str, list[str]] = {}
    open_steps: list[str] = []
    for e in events:
        t = e["type"]
        if t == EventType.TEXT_MESSAGE_START:
            assert message is None
            message, contents = e["messageId"], 0
        elif t == EventType.TEXT_MESSAGE_CONTENT:
            assert e["messageId"] == message
            contents += 1
        elif t == EventType.TEXT_MESSAGE_END:
            assert e["messageId"] == message and contents >= 1
            message = None
        elif t in (EventType.TOOL_CALL_START, EventType.TOOL_CALL_ARGS, EventType.TOOL_CALL_END,
                   EventType.TOOL_CALL_RESULT):
            tool_calls.setdefault(e["toolCallId"], []).append(t)
        elif t == EventType.STEP_STARTED:
            open_steps.append(e["stepName"])
        elif t == EventType.STEP_FINISHED:
            assert e["stepName"] in open_steps
            open_steps.remove(e["stepName"])
    assert message is None
    assert not open_steps
    for sequence in tool_calls.values():
        assert sequence == [EventType.TOOL_CALL_START, EventType.TOOL_CALL_ARGS,
                            EventType.TOOL_CALL_END, EventType.TOOL_CALL_RESULT]


async def test_investigation_follows_every_ordering_rule(root: Path) -> None:
    events = await collect(make_agent(root), run_input("t1", "investigate", CASE_ID))
    assert_ordering(events)
    assert events[-1]["type"] == EventType.RUN_FINISHED
    assert any(e["type"] == EventType.TOOL_CALL_START for e in events)
    assert any(e["type"] == EventType.STEP_STARTED for e in events)
    # the tool result is a summary, never the customer data
    result = next(e for e in events if e["type"] == EventType.TOOL_CALL_RESULT)
    assert set(json.loads(result["content"])) <= {"ok", "attempts", "retries", "evidence_ref",
                                                   "domain", "found", "error_kind"}


async def test_snapshot_plus_deltas_rebuild_the_final_state(root: Path) -> None:
    events = await collect(make_agent(root), run_input("t1", "investigate", CASE_ID))
    state: Any = None
    for e in events:
        if e["type"] == EventType.STATE_SNAPSHOT:
            state = copy.deepcopy(e["snapshot"])
        elif e["type"] == EventType.STATE_DELTA:
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    assert state["output"]["assessment"]["primary_issue"] == "canceled_order_paid"
    assert {t["event_type"] for t in state["timeline"]} >= REQUIRED_WORKFLOW_EVENTS
    # the demo trace goes to its own file, not traces/trace.jsonl
    assert (root / "traces" / "agui-trace.jsonl").is_file()
    assert not (root / "traces" / "trace.jsonl").exists()


async def test_follow_up_in_same_thread_is_answered_from_the_output(root: Path) -> None:
    agent = make_agent(root)
    await collect(agent, run_input("thread-A", "investigate", CASE_ID))
    events = await collect(agent, run_input("thread-A", "Hoàn bao nhiêu và ai chịu trách nhiệm?"))
    assert_ordering(events)
    text = "".join(e["delta"] for e in events if e["type"] == EventType.TEXT_MESSAGE_CONTENT)
    assert "56.47" in text and "platform" in text
    assert not any(e["type"] == EventType.TOOL_CALL_START for e in events)  # no new MCP calls
    other = await collect(agent, run_input("thread-B", "Hoàn bao nhiêu?"))
    other_text = "".join(e["delta"] for e in other if e["type"] == EventType.TEXT_MESSAGE_CONTENT)
    assert "chưa có kết quả" in other_text  # threads do not share outputs


async def test_solver_error_ends_with_run_error(root: Path) -> None:
    async def broken(case, gateway, trace):
        await gateway.try_call("get_order", case_id=case["case_id"], order_id=ORDER_ID)
        raise NotImplementedError("Implement the L3A multi-agent workflow in solve_case()")

    events = await collect(make_agent(root, solver=broken), run_input("t1", "go", CASE_ID))
    assert_ordering(events)
    assert events[-1]["type"] == EventType.RUN_ERROR
    assert "NotImplementedError" in events[-1]["message"]


async def test_retried_tool_calls_still_complete(root: Path) -> None:
    events = await collect(make_agent(root, flaky=True), run_input("t1", "go", CASE_ID))
    assert_ordering(events)
    assert events[-1]["type"] == EventType.RUN_FINISHED
    retries = [json.loads(e["content"])["retries"] for e in events
               if e["type"] == EventType.TOOL_CALL_RESULT]
    assert retries and all(r == 1 for r in retries)
    failed = [e for e in events if e["type"] == EventType.CUSTOM
              and e["name"] == "mcp_attempt_failed"]
    assert len(failed) == len(retries)


async def test_closing_the_stream_cancels_the_investigation(root: Path) -> None:
    agent = make_agent(root, flaky=True)  # flaky -> backoff sleeps keep the task running
    stream = agent.run(run_input("t1", "go", CASE_ID))
    async for event in stream:
        if event.type == EventType.TOOL_CALL_START:
            break
    await stream.aclose()  # like a browser tab closing; must not hang or leak the task
