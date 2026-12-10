"""`case-review`: an MCP Apps server for a human to review agent outputs before submission.

Separate from the Evidence Gateway on purpose: it only READS `outputs/` and `traces/`, never
calls the gateway and never creates or edits an `ev_...` reference. The only thing it writes is
`review/flags.jsonl`.

Run over Streamable HTTP for an MCP Apps host (e.g. ext-apps `examples/basic-host`):

    python -m advanced.case_review.server --port 8002      # http://127.0.0.1:8002/mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
HTML_PATH = Path(__file__).with_name("review.html")
REPO_ROOT = Path(__file__).resolve().parents[2]


class ReviewStore:
    """Read-only view over outputs/ and traces/, plus the append-only flag log."""

    def __init__(self, root: Path, flags_path: Path | None = None) -> None:
        self.root = root.resolve()
        self.outputs_dir = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = flags_path or self.root / "review" / "flags.jsonl"
        self._lock = asyncio.Lock()

    # --- validation -------------------------------------------------------------------------
    @staticmethod
    def check_case_id(case_id: str) -> str:
        """Reject anything that is not a case id BEFORE touching the filesystem.

        CASE_ID_PATTERN only allows [A-Z0-9_-], so '../secrets', '/etc/passwd' or 'a/b' can
        never become a path.
        """
        if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
            raise ToolError(f"invalid case_id {case_id!r}: expected {CASE_ID_PATTERN.pattern}")
        return case_id

    @staticmethod
    def check_reason_code(reason_code: str) -> str:
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ToolError(
                f"invalid reason_code {reason_code!r}: expected {REASON_CODE_PATTERN.pattern}")
        return reason_code

    # --- reads ------------------------------------------------------------------------------
    def output(self, case_id: str) -> dict[str, Any]:
        self.check_case_id(case_id)
        path = (self.outputs_dir / f"{case_id}.json").resolve()
        if path.parent != self.outputs_dir.resolve():  # defence in depth
            raise ToolError("case_id resolves outside outputs/")
        if not path.is_file():
            raise ToolError(f"no output for {case_id}: run `day24 run` first")
        return json.loads(path.read_text(encoding="utf-8"))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        self.check_case_id(case_id)
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event = json.loads(line)
                    if event.get("case_id") == case_id:
                        events.append(event)
        return events

    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        with self.flags_path.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def list_cases(self) -> list[dict[str, Any]]:
        rows = []
        for path in sorted(self.outputs_dir.glob("*.json")):
            if not CASE_ID_PATTERN.fullmatch(path.stem):
                continue
            out = json.loads(path.read_text(encoding="utf-8"))
            rows.append({
                "case_id": out["case_id"],
                "primary_issue": out["assessment"]["primary_issue"],
                "case_status": out["assessment"]["case_status"],
                "confidence": out["assessment"]["confidence"],
                "recommended_refund_brl": out["financial_resolution"]["recommended_refund_brl"],
                "data_conflicts": len(out.get("data_conflicts", [])),
            })
        return rows

    def review(self, case_id: str) -> dict[str, Any]:
        out = self.output(case_id)
        events = self.trace(case_id)
        consumers: dict[str, set[str]] = {}
        tools: dict[str, set[str]] = {}
        for event in events:
            if event.get("event_type") == "tool_result_consumed":
                for ref in event.get("evidence_refs") or []:
                    consumers.setdefault(ref, set()).add(event["actor"])
                    if event.get("tool_name"):
                        tools.setdefault(ref, set()).add(event["tool_name"])
        evidence = [{
            "evidence_ref": ref,
            "consumed_by": sorted(consumers.get(ref, ())),
            "tools": sorted(tools.get(ref, ())),
            "linked": ref in consumers,
            "link_status": ", ".join(sorted(consumers[ref])) if ref in consumers
            else "không liên kết",
        } for ref in out["evidence_refs"]]
        timeline = [{
            "occurred_at": e.get("occurred_at"),
            "actor": e.get("actor"),
            "event_type": e.get("event_type"),
            "decision_code": e.get("decision_code"),
            "target": e.get("target"),
            "tool_name": e.get("tool_name"),
        } for e in events]  # attributes are left out: nothing private reaches the UI
        fin = out["financial_resolution"]
        return {
            "case_id": case_id,
            "assessment": out["assessment"],
            "recommended_refund_brl": fin["recommended_refund_brl"],
            "currency": fin.get("currency", "BRL"),
            "refund_lines": fin["refund_lines"],
            "responsible_parties": out["root_cause_analysis"]["responsible_parties"],
            "ranked_causes": out["root_cause_analysis"]["ranked_causes"],
            "data_conflicts": out.get("data_conflicts", []),
            "resolution_actions": out.get("resolution_actions", []),
            "timeline": timeline,
            "evidence": evidence,
            "unlinked_evidence_refs": [e["evidence_ref"] for e in evidence if not e["linked"]],
            "flags": [f for f in self.flags() if f["case_id"] == case_id],
        }

    # --- the only write -----------------------------------------------------------------------
    async def flag(self, case_id: str, reason_code: str) -> tuple[bool, dict[str, Any]]:
        """Idempotent: the same (case_id, reason_code) is written at most once."""
        self.check_case_id(case_id)
        self.check_reason_code(reason_code)
        self.output(case_id)  # only existing cases can be flagged
        async with self._lock:
            for existing in self.flags():
                if existing["case_id"] == case_id and existing["reason_code"] == reason_code:
                    return False, existing
            record = {"case_id": case_id, "reason_code": reason_code,
                      "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
            self.flags_path.parent.mkdir(parents=True, exist_ok=True)
            with self.flags_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return True, record


def _text_summary(review: dict[str, Any]) -> str:
    """Meaningful text for hosts that do not render MCP Apps."""
    a = review["assessment"]
    lines = [
        f"Case {review['case_id']}: {a['primary_issue']} / {a['case_status']} "
        f"(confidence {a['confidence']})",
        f"Refund: {review['recommended_refund_brl']} {review['currency']} "
        f"in {len(review['refund_lines'])} line(s)",
        "Responsible: " + (", ".join(
            f"{p['party_type']}:{p['party_id'] or '-'}" for p in review["responsible_parties"])
            or "none"),
        f"Data conflicts: {len(review['data_conflicts'])}",
        f"Trace events: {len(review['timeline'])}",
        f"Evidence refs: {len(review['evidence'])}, not linked to a "
        f"tool_result_consumed: {len(review['unlinked_evidence_refs'])}",
    ]
    if review["flags"]:
        lines.append("Flags: " + ", ".join(f["reason_code"] for f in review["flags"]))
    return "\n".join(lines)


def build_server(store: ReviewStore) -> MCPServer:
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, name="review_case",
               description="Review one case: assessment, refund lines, responsible parties, "
               "data conflicts, trace timeline and evidence linkage. Read-only.")
    def review_case(case_id: str) -> CallToolResult:
        review = store.review(case_id)
        return CallToolResult(content=[TextContent(type="text", text=_text_summary(review))],
                              structured_content=review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"], name="flag_case",
               description="Flag a case for human follow-up (UI only). Writes review/flags.jsonl; "
               "never changes outputs/.")
    async def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        created, record = await store.flag(case_id, reason_code)
        text = (f"Flagged {case_id} with {reason_code}." if created
                else f"{case_id} was already flagged with {reason_code}; nothing written.")
        return CallToolResult(content=[TextContent(type="text", text=text)],
                              structured_content={"created": created, "flag": record})

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"),
                           name="case-review", title="Case review",
                           description="Operator review screen for one case.")

    server = MCPServer(
        "case-review",
        instructions="Read-only review of agent outputs. Use list_cases, then review_case.",
        extensions=[apps],
    )

    @server.tool(description="List reviewed cases with issue, status, confidence and refund.")
    def list_cases() -> CallToolResult:
        rows = store.list_cases()
        text = "\n".join(f"{r['case_id']}: {r['primary_issue']} ({r['case_status']}, "
                         f"{r['recommended_refund_brl']} BRL)" for r in rows) or "No outputs."
        return CallToolResult(content=[TextContent(type="text", text=text)],
                              structured_content={"cases": rows})

    @server.tool(description="List cases a reviewer has flagged, with reason codes.")
    def list_flagged() -> CallToolResult:
        flags = store.flags()
        text = "\n".join(f"{f['case_id']}: {f['reason_code']} ({f['flagged_at']})"
                         for f in flags) or "No flagged cases."
        return CallToolResult(content=[TextContent(type="text", text=text)],
                              structured_content={"flags": flags})

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="case-review MCP Apps server")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()
    server = build_server(ReviewStore(Path(args.root)))
    print(f"case-review MCP server: http://{args.host}:{args.port}/mcp")
    server.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
