"""In-process tests for the case-review MCP Apps server (bonus 1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from advanced.case_review.server import UI_URI, ReviewStore, build_server
from mcp import Client

pytestmark = pytest.mark.anyio

LINKED = "ev_MOCK_linkedlinkedlinkedlinked01"
UNLINKED = "ev_MOCK_unlinkedunlinkedunlinked02"


def _event(event_type: str, actor: str, **extra: object) -> dict[str, object]:
    return {"schema_version": "day24-trace-event-v1", "event_id": "evt_xxxxxxxxxxxxxxxx",
            "case_id": "L3A_MOCK_001", "event_type": event_type,
            "occurred_at": "2026-12-10T04:00:00.000Z", "actor": actor, **extra}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": "day24-l3a-output-v2", "case_id": "L3A_MOCK_001",
        "assessment": {"primary_issue": "canceled_order_paid", "case_status": "action_required",
                       "confidence": 0.95},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "root_cause_analysis": {"ranked_causes": [{"cause_code": "X_Y", "rank": 1}],
                                "responsible_parties": [{"party_type": "platform",
                                                         "party_id": None}]},
        "evidence_refs": [LINKED, UNLINKED],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 56.47,
                                 "refund_lines": [{"reason_code": "REFUND", "amount_brl": 56.47,
                                                   "entity_id": "o1"}]},
        "resolution_actions": ["REFUND_FULL_CAPTURED_AMOUNT"],
    }
    (tmp_path / "outputs" / "L3A_MOCK_001.json").write_text(json.dumps(output))
    events = [
        _event("case_received", "coordinator"),
        _event("task_assigned", "coordinator", target="order-agent", decision_code="LOOKUP_ORDER"),
        _event("tool_result_consumed", "order-agent", tool_name="get_order",
               evidence_refs=[LINKED]),
        _event("handoff", "order-agent", target="coordinator", decision_code="ORDER_FOUND"),
        _event("verification_completed", "verifier", decision_code="PASS"),
        _event("case_finalized", "coordinator"),
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n")
    (tmp_path / "secrets").write_text("do not read")
    return tmp_path


@pytest.fixture
def server(root: Path):
    return build_server(ReviewStore(root))


async def test_tools_declare_ui_metadata(server) -> None:
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(tools)
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
    assert "ui" not in (tools["list_cases"].meta or {})


async def test_ui_resource_is_mcp_app_html(server) -> None:
    async with Client(server) as client:
        result = await client.read_resource(UI_URI)
    content = result.contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert content.text.lstrip().startswith("<!DOCTYPE html>")
    assert "innerHTML" not in content.text.replace("never innerHTML", "")
    assert "<script src" not in content.text  # self-contained, no CDN


async def test_review_case_detects_unlinked_evidence(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool("review_case", {"case_id": "L3A_MOCK_001"})
    assert not result.is_error
    data = result.structured_content
    assert data["unlinked_evidence_refs"] == [UNLINKED]
    by_ref = {e["evidence_ref"]: e for e in data["evidence"]}
    assert by_ref[LINKED]["consumed_by"] == ["order-agent"]
    assert by_ref[UNLINKED]["link_status"] == "không liên kết"
    assert [t["event_type"] for t in data["timeline"]][0] == "case_received"
    assert data["refund_lines"][0]["amount_brl"] == 56.47
    # meaningful text for hosts without MCP Apps
    assert "not linked to a tool_result_consumed: 1" in result.content[0].text


@pytest.mark.parametrize("bad", ["../secrets", "..", "L3A/../../secrets", "l3a_lower", "", "A"])
async def test_path_traversal_is_rejected(server, bad: str) -> None:
    async with Client(server) as client:
        result = await client.call_tool("review_case", {"case_id": bad})
        flag = await client.call_tool("flag_case", {"case_id": bad, "reason_code": "BAD_CASE"})
    assert result.is_error and "invalid case_id" in result.content[0].text
    assert flag.is_error


async def test_flag_case_is_idempotent_and_never_touches_outputs(root: Path, server) -> None:
    before = (root / "outputs" / "L3A_MOCK_001.json").read_bytes()
    async with Client(server) as client:
        first = await client.call_tool("flag_case", {"case_id": "L3A_MOCK_001",
                                                     "reason_code": "NEEDS_HUMAN_REVIEW"})
        second = await client.call_tool("flag_case", {"case_id": "L3A_MOCK_001",
                                                      "reason_code": "NEEDS_HUMAN_REVIEW"})
        bad = await client.call_tool("flag_case", {"case_id": "L3A_MOCK_001",
                                                   "reason_code": "not-a-code"})
        flagged = await client.call_tool("list_flagged", {})
    assert first.structured_content["created"] is True
    assert second.structured_content["created"] is False
    assert bad.is_error
    lines = (root / "review" / "flags.jsonl").read_text().splitlines()
    assert len(lines) == 1
    assert flagged.structured_content["flags"][0]["reason_code"] == "NEEDS_HUMAN_REVIEW"
    assert (root / "outputs" / "L3A_MOCK_001.json").read_bytes() == before


async def test_list_cases(server) -> None:
    async with Client(server) as client:
        result = await client.call_tool("list_cases", {})
    assert result.structured_content["cases"][0]["case_id"] == "L3A_MOCK_001"
