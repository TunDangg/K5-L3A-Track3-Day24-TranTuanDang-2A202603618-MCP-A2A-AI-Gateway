"""L3A multi-agent workflow: coordinator -> specialist agents -> policy -> verifier.

Every fact comes from the MCP Evidence Gateway; every conclusion cites the evidence_ref the
server issued for it. The customer's message is only used to know what they claim, never as
a source of truth.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

COORDINATOR = "coordinator"
ORDER_AGENT = "order-agent"
PAYMENT_AGENT = "payment-agent"
SHIPMENT_AGENT = "shipment-agent"
REFUND_AGENT = "refund-agent"
POLICY_AGENT = "policy-agent"
VERIFIER = "verifier"

HIGH_CONFIDENCE = 0.95  # deterministic rule applied on complete, consistent evidence
CONFLICT_CONFIDENCE = 0.85  # same, but two sources disagreed and policy picked one
LOW_CONFIDENCE = 0.2  # not enough evidence to conclude

# What the customer claims. Only used to tell "claim contradicted by evidence" apart.
DELIVERY_CLAIM = re.compile(r"\blate\b|after the promised|never received|not received|"
                            r"didn'?t receive|where is my (order|package)", re.I)
PAYMENT_CLAIM = re.compile(r"charged|charge|payment|paid|amount|refund", re.I)


def _money(value: float) -> float:
    return round(value + 0.0, 2)


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _found(evidence: dict[str, Any]) -> bool:
    """An entity that exists has no `found` key; an absent one has `found: false`."""
    return evidence["data"].get("found") is not False


@dataclass
class CaseContext:
    """Everything one case accumulates. Never shared between cases."""

    case_id: str
    trace: TraceWriter
    gateway: ResilientGateway
    received: dict[str, dict[str, Any]] = field(default_factory=dict)  # tool -> evidence
    failed_tools: list[str] = field(default_factory=list)
    degraded_reason: str | None = None  # set when the coordinator gives up on a conclusion

    # --- trace helpers: observable events only, no reasoning text -------------------------
    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="task_assigned", actor=COORDINATOR,
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="handoff", actor=agent,
                        target=COORDINATOR, decision_code=code)

    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any] | None:
        """One MCP call through the resilient gateway, then `tool_result_consumed`.

        Uses try_call: a source that stays down after retries returns None so the
        coordinator can degrade the case instead of guessing.
        """
        outcome = await self.gateway.try_call(tool, case_id=self.case_id, **args)
        if not outcome.ok or outcome.evidence is None:
            self.failed_tools.append(tool)
            return None
        evidence = outcome.evidence
        key = tool if tool != "get_policy" else f"get_policy:{args['topic']}"
        self.received[key] = evidence
        self.trace.emit(case_id=self.case_id, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[evidence["evidence_ref"]])
        return evidence

    def ref(self, key: str) -> str:
        return self.received[key]["evidence_ref"]


# ============================ specialist agents ============================================

async def order_agent(ctx: CaseContext, order_id: str) -> dict[str, Any] | None:
    ctx.assign(ORDER_AGENT, "LOOKUP_ORDER")
    order = await ctx.fetch(ORDER_AGENT, "get_order", order_id=order_id)
    if order is None:
        ctx.handoff(ORDER_AGENT, "SOURCE_UNAVAILABLE")
        return None
    if not _found(order):
        ctx.handoff(ORDER_AGENT, "ORDER_NOT_FOUND")
        return order
    items = await ctx.fetch(ORDER_AGENT, "get_order_items", order_id=order_id)
    ctx.handoff(ORDER_AGENT, "ORDER_FOUND" if items is not None else "ITEMS_UNAVAILABLE")
    return order


async def payment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    """Summarise captures and compare them with items price + freight."""
    ctx.assign(PAYMENT_AGENT, "CHECK_PAYMENTS")
    ev = await ctx.fetch(PAYMENT_AGENT, "get_payments", order_id=order_id)
    if ev is None:
        ctx.handoff(PAYMENT_AGENT, "SOURCE_UNAVAILABLE")
        return {"ok": False}
    captures = [p for p in ev["data"].get("payments", []) if p.get("status") == "captured"]
    items = ctx.received["get_order_items"]["data"].get("items", [])
    expected = _money(sum(i["price"] + i["freight_value"] for i in items))
    captured = _money(sum(p["payment_value"] for p in captures))

    # Duplicate = same authorization_id AND same amount captured more than once.
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in sorted(captures, key=lambda p: p["payment_sequential"]):
        sig = (p["authorization_id"], _money(p["payment_value"]))
        if sig in seen:
            duplicates.append(p)  # the later capture is the duplicate one
        else:
            seen[sig] = p

    if duplicates:
        code = "DUPLICATE_CAPTURE"
    elif items and captured > expected + 0.01:
        code = "OVERCHARGE"
    elif len(captures) > 1 and abs(captured - expected) <= 0.01:
        code = "VALID_SPLIT"
    else:
        code = "PAYMENTS_CONSISTENT"
    ctx.handoff(PAYMENT_AGENT, code)
    return {"ok": True, "code": code, "captures": captures, "captured": captured,
            "expected": expected, "duplicates": duplicates}


async def refund_agent(ctx: CaseContext, order_id: str, received_at: str) -> dict[str, Any]:
    ctx.assign(REFUND_AGENT, "CHECK_REFUNDS")
    ev = await ctx.fetch(REFUND_AGENT, "get_refunds", order_id=order_id)
    if ev is None:
        ctx.handoff(REFUND_AGENT, "SOURCE_UNAVAILABLE")
        return {"ok": False}
    refunds = ev["data"].get("refunds", []) if _found(ev) else []
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    complaint_day = received_at[:10]
    if failed:
        code = "REFUND_FAILED"
    elif pending and all(r["expected_by"][:10] >= complaint_day for r in pending):
        code = "REFUND_PENDING_WITHIN_SLA"
    elif pending:
        code = "REFUND_PENDING_OVERDUE"
    else:
        code = "NO_REFUND"
    ctx.handoff(REFUND_AGENT, code)
    return {"ok": True, "code": code, "failed": failed, "pending": pending}


async def shipment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    """Lateness by calendar day; responsibility by exact handover time vs shipping limit."""
    ctx.assign(SHIPMENT_AGENT, "CHECK_SHIPMENT")
    ev = await ctx.fetch(SHIPMENT_AGENT, "get_shipment", order_id=order_id)
    if ev is None:
        ctx.handoff(SHIPMENT_AGENT, "SOURCE_UNAVAILABLE")
        return {"ok": False}
    if not _found(ev):
        ctx.handoff(SHIPMENT_AGENT, "NO_SHIPMENT")
        return {"ok": True, "code": "NO_SHIPMENT"}
    ship = ev["data"]
    order = ctx.received["get_order"]["data"]
    items = ctx.received["get_order_items"]["data"].get("items", [])

    conflicts = []
    for fld, order_field, ship_field in (
        ("delivered_at", "order_delivered_customer_date", "delivered_at"),
        ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at"),
        ("estimated_delivery_date", "order_estimated_delivery_date", "estimated_delivery_date"),
    ):
        a, b = order.get(order_field), ship.get(ship_field)
        if a and b and a != b:
            conflicts.append({"field": fld, "sources": [f"order.{order_field}",
                                                         f"shipment.{ship_field}"]})

    # Shipment (carrier tracking) is the authoritative source for these dates; see
    # get_policy("data_sources"), which the coordinator fetches when a conflict exists.
    delivered = _ts(ship.get("delivered_at"))
    estimated = _ts(ship.get("estimated_delivery_date")
                    or order.get("order_estimated_delivery_date"))
    handed = _ts(ship.get("handed_to_carrier_at"))
    limits = [_ts(i["shipping_limit_date"]) for i in items if i.get("shipping_limit_date")]
    latest_limit = max(limits) if limits else _ts(ship.get("shipping_limit_date"))

    if delivered is None or estimated is None:
        code, late_days, seller_late = "NOT_DELIVERED", None, None
    else:
        late_days = (delivered.date() - estimated.date()).days  # calendar days, not hours
        seller_late = bool(handed and latest_limit and handed > latest_limit)  # exact time
        if late_days <= 0:
            code = "ON_TIME"
        else:
            code = "LATE_SELLER_HANDOVER" if seller_late else "LATE_CARRIER"
    ctx.handoff(SHIPMENT_AGENT, code)
    return {"ok": True, "code": code, "late_days": late_days, "seller_late": seller_late,
            "shipment": ship, "conflicts": conflicts}


async def policy_agent(ctx: CaseContext, topics: list[str]) -> bool:
    ctx.assign(POLICY_AGENT, "LOOKUP_POLICY")
    ok = True
    for topic in topics:
        ev = await ctx.fetch(POLICY_AGENT, "get_policy", topic=topic)
        if ev is None:
            ok = False
            continue
        ctx.trace.emit(case_id=ctx.case_id, event_type="policy_decided", actor=POLICY_AGENT,
                       decision_code=f"POLICY_{topic.upper()}",
                       evidence_refs=[ev["evidence_ref"]])
    ctx.handoff(POLICY_AGENT, "POLICY_FOUND" if ok else "SOURCE_UNAVAILABLE")
    return ok


# ============================ coordinator ==================================================

def _base_output(case_id: str) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {"primary_issue": "insufficient_evidence",
                       "case_status": "needs_investigation", "confidence": LOW_CONFIDENCE},
        "affected_entities": {"order_ids": [], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "root_cause_analysis": {"ranked_causes": [], "responsible_parties": []},
        "evidence_refs": [],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 0.0,
                                 "refund_lines": []},
        "resolution_actions": [],
    }


def _degrade(ctx: CaseContext, reason: str) -> dict[str, Any]:
    """Not enough evidence: report it, refund nothing, cite only what was really received."""
    ctx.degraded_reason = ctx.degraded_reason or reason
    refs = [ev["evidence_ref"] for ev in ctx.received.values()]
    return insufficient_evidence_output(ctx.case_id, reason=reason, evidence_refs=refs)


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    cid = case["case_id"]
    ctx = CaseContext(cid, trace, gateway)
    message = case.get("customer_message", "")
    claims_delivery = bool(DELIVERY_CLAIM.search(message))
    claims_payment = bool(PAYMENT_CLAIM.search(message))

    # --- 1. Order agent: does the order exist at all? -------------------------------------
    order_ids = case.get("referenced_order_ids") or []
    if not order_ids:
        output = _degrade(ctx, "NO_ORDER_REFERENCED")
        return verifier(ctx, output)
    order_id = order_ids[0]
    order_ev = await order_agent(ctx, order_id)
    if order_ev is None:
        return verifier(ctx, _degrade(ctx, "ORDER_SOURCE_UNAVAILABLE"))
    if _found(order_ev) and "get_order_items" not in ctx.received:
        return verifier(ctx, _degrade(ctx, "ITEMS_SOURCE_UNAVAILABLE"))
    if not _found(order_ev):
        out = _base_output(cid)
        out["root_cause_analysis"]["ranked_causes"] = [{"cause_code": "ORDER_NOT_FOUND",
                                                        "rank": 1}]
        out["root_cause_analysis"]["responsible_parties"] = [{"party_type": "unknown",
                                                              "party_id": None}]
        out["evidence_refs"] = [ctx.ref("get_order")]  # evidence of absence
        out["resolution_actions"] = ["REQUEST_VALID_ORDER_ID", "ESCALATE_TO_MANUAL_REVIEW"]
        return verifier(ctx, out)

    order = order_ev["data"]
    items = ctx.received["get_order_items"]["data"].get("items", [])
    status = order.get("order_status")

    # --- 2. Specialists: payments and refunds always, shipment when it was shipped ---------
    pay = await payment_agent(ctx, order_id)
    refund = await refund_agent(ctx, order_id, case.get("received_at", ""))
    ship: dict[str, Any] = {"ok": True, "code": "NOT_REQUESTED"}
    if status not in ("canceled", "unavailable"):
        ship = await shipment_agent(ctx, order_id)
    if not (pay["ok"] and refund["ok"] and ship["ok"]):
        return verifier(ctx, _degrade(ctx, "TOOL_TRANSIENT"))

    # --- 3. Coordinator decides the primary issue (first matching rule wins) ---------------
    out = _base_output(cid)
    ent = out["affected_entities"]
    ent["order_ids"] = [order_id]
    refs = ["get_order"]
    lines: list[dict[str, Any]] = []
    parties: list[dict[str, Any]] = []
    actions: list[str] = []
    topics: list[str] = []
    confidence = HIGH_CONFIDENCE

    if refund["code"] == "REFUND_FAILED":
        issue, status_out, cause, topics = "refund_failed", "action_required", \
            "REFUND_FAILED_AT_PAYMENT_PROVIDER", ["refund_sla"]
        for r in refund["failed"]:
            lines.append({"reason_code": "REISSUE_FAILED_REFUND",
                          "amount_brl": _money(r["amount"]), "entity_id": r["refund_id"]})
            ent["payment_references"].append(r["payment_reference"])
        parties = [{"party_type": "payment_provider", "party_id": None}]
        actions = ["REISSUE_REFUND"]
        refs += ["get_refunds"]
    elif refund["code"] == "REFUND_PENDING_WITHIN_SLA":
        issue, status_out, cause, topics = "refund_pending", "no_action", \
            "REFUND_WITHIN_SLA", ["refund_sla"]
        for r in refund["pending"]:
            ent["payment_references"].append(r["payment_reference"])
        parties = [{"party_type": "platform", "party_id": None}]
        actions = ["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"]
        refs += ["get_refunds"]
    elif refund["code"] == "REFUND_PENDING_OVERDUE":
        # Not described by policy: do not invent an answer.
        return verifier(ctx, _degrade(ctx, "REFUND_PENDING_PAST_SLA"))
    elif status in ("canceled", "unavailable") and pay["captured"] > 0:
        issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
        cause = ("PAYMENT_CAPTURED_ON_CANCELED_ORDER" if status == "canceled"
                 else "PAYMENT_CAPTURED_ON_UNAVAILABLE_ORDER")
        status_out, topics = "action_required", ["refund"]
        lines.append({"reason_code": "REFUND_CAPTURED_AMOUNT",
                      "amount_brl": pay["captured"], "entity_id": order_id})
        ent["payment_references"] = [p["payment_reference"] for p in pay["captures"]]
        ent["item_ids"] = [i["item_id"] for i in items]
        parties = [{"party_type": "platform", "party_id": None}]
        actions = ["REFUND_FULL_CAPTURED_AMOUNT"]
        refs += ["get_payments"] + (["get_order_items"] if status == "unavailable" else [])
    elif pay["code"] == "DUPLICATE_CAPTURE":
        issue, status_out, cause, topics = "duplicate_charge", "action_required", \
            "DUPLICATE_CAPTURE", ["payments"]
        for p in pay["duplicates"]:
            lines.append({"reason_code": "REFUND_DUPLICATE_CAPTURE",
                          "amount_brl": _money(p["payment_value"]),
                          "entity_id": p["payment_reference"]})
        ent["payment_references"] = [p["payment_reference"] for p in pay["captures"]]
        parties = [{"party_type": "payment_provider", "party_id": None}]
        actions = ["REFUND_DUPLICATE_CAPTURE"]
        refs += ["get_payments"]
    elif pay["code"] == "OVERCHARGE":
        issue, status_out, cause, topics = "payment_mismatch", "action_required", \
            "CAPTURED_ABOVE_ORDER_TOTAL", ["payments"]
        captures = pay["captures"]
        entity = captures[0]["payment_reference"] if len(captures) == 1 else order_id
        lines.append({"reason_code": "REFUND_OVERCHARGE",
                      "amount_brl": _money(pay["captured"] - pay["expected"]),
                      "entity_id": entity})
        ent["payment_references"] = [p["payment_reference"] for p in captures]
        ent["item_ids"] = [i["item_id"] for i in items]
        parties = [{"party_type": "platform", "party_id": None}]
        actions = ["REFUND_OVERCHARGE_DIFFERENCE"]
        refs += ["get_payments", "get_order_items"]
    elif pay["code"] == "VALID_SPLIT":
        issue, status_out, cause, topics = "valid_split_payment", "no_action", \
            "VALID_SPLIT_PAYMENT", ["payments"]
        ent["payment_references"] = [p["payment_reference"] for p in pay["captures"]]
        ent["item_ids"] = [i["item_id"] for i in items]
        actions = ["EXPLAIN_SPLIT_PAYMENT"]
        refs += ["get_payments", "get_order_items"]
    elif ship["code"] in ("LATE_SELLER_HANDOVER", "LATE_CARRIER"):
        shipment = ship["shipment"]
        seller_late = ship["code"] == "LATE_SELLER_HANDOVER"
        issue = "late_delivery_seller" if seller_late else "late_delivery_logistics"
        cause = "SELLER_LATE_HANDOVER_TO_CARRIER" if seller_late else "CARRIER_DELIVERY_DELAY"
        status_out, topics = "action_required", ["late_delivery"]
        freight = _money(sum(i["freight_value"] for i in items))
        lines.append({"reason_code": "REFUND_FREIGHT_LATE_DELIVERY",
                      "amount_brl": freight, "entity_id": order_id})
        ent["item_ids"] = [i["item_id"] for i in items]
        ent["shipment_ids"] = [shipment["shipment_id"]]
        if seller_late:
            sellers = list(dict.fromkeys(i["seller_id"] for i in items))
            ent["seller_ids"] = sellers
            parties = [{"party_type": "seller", "party_id": s} for s in sellers]
        else:
            parties = [{"party_type": "logistics_provider",
                        "party_id": shipment.get("carrier_id")}]
        actions = ["REFUND_FREIGHT"]
        refs += ["get_order_items", "get_shipment"]
    elif ship["code"] == "ON_TIME" and claims_delivery:
        issue, status_out, cause, topics = "unsupported_claim", "no_action", \
            "CLAIM_CONTRADICTED_BY_TRACKING", ["late_delivery"]
        ent["shipment_ids"] = [ship["shipment"]["shipment_id"]]
        actions = ["EXPLAIN_DELIVERED_ON_TIME"]
        refs += ["get_shipment"]
    elif pay["code"] == "PAYMENTS_CONSISTENT" and claims_payment:
        issue, status_out, cause, topics = "unsupported_claim", "no_action", \
            "CLAIM_CONTRADICTED_BY_PAYMENTS", ["payments"]
        ent["payment_references"] = [p["payment_reference"] for p in pay["captures"]]
        ent["item_ids"] = [i["item_id"] for i in items]
        actions = ["EXPLAIN_PAYMENTS_MATCH_ORDER"]
        refs += ["get_payments", "get_order_items"]
    else:
        return verifier(ctx, _degrade(ctx, "NO_RULE_MATCHED"))

    # --- 4. Policy agent: the rule we applied, plus source priority on conflicts ----------
    conflicts: list[dict[str, Any]] = []
    if issue in ("late_delivery_seller", "late_delivery_logistics", "unsupported_claim"):
        conflicts = ship.get("conflicts", [])
    if conflicts:
        topics = topics + ["data_sources"]
        confidence = CONFLICT_CONFIDENCE
    if not await policy_agent(ctx, topics):
        return verifier(ctx, _degrade(ctx, "POLICY_SOURCE_UNAVAILABLE"))
    refs += [f"get_policy:{t}" for t in topics]
    out["data_conflicts"] = [
        {**c, "selected_source": c["sources"][1],
         "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}
        for c in conflicts[:5]
    ]

    # --- 5. Assemble ---------------------------------------------------------------------
    out["assessment"] = {"primary_issue": issue, "case_status": status_out,
                         "confidence": confidence}
    out["root_cause_analysis"] = {"ranked_causes": [{"cause_code": cause, "rank": 1}],
                                  "responsible_parties": parties}
    out["evidence_refs"] = list(dict.fromkeys(ctx.ref(k) for k in refs))
    out["financial_resolution"]["refund_lines"] = lines
    out["financial_resolution"]["recommended_refund_brl"] = _money(
        sum(line["amount_brl"] for line in lines))
    out["resolution_actions"] = actions
    for key in ent:
        ent[key] = list(dict.fromkeys(ent[key]))
    return verifier(ctx, out)


# ============================ verifier =====================================================

def verifier(ctx: CaseContext, out: dict[str, Any]) -> dict[str, Any]:
    """Cross-check the draft. On any failed invariant, downgrade; never patch the answer."""
    problems: list[str] = []
    received_refs = {ev["evidence_ref"] for ev in ctx.received.values()}
    fin = out["financial_resolution"]
    issue = out["assessment"]["primary_issue"]
    status = out["assessment"]["case_status"]
    conf = out["assessment"]["confidence"]

    if out["case_id"] != ctx.case_id:
        problems.append("CASE_ID_MISMATCH")
    if any(ref not in received_refs for ref in out["evidence_refs"]):
        problems.append("UNKNOWN_EVIDENCE_REF")  # only refs this case really received
    if not out["evidence_refs"]:
        problems.append("NO_EVIDENCE")
    total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(total - fin["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_TOTAL_MISMATCH")
    if any(line["amount_brl"] <= 0 for line in fin["refund_lines"]):
        problems.append("NON_POSITIVE_REFUND_LINE")
    if status == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not out["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if issue == "insufficient_evidence" and (conf > 0.3 or fin["recommended_refund_brl"] > 0):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if not 0 <= conf <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    order_ids = out["affected_entities"]["order_ids"]
    if order_ids and "get_order" in ctx.received and \
            ctx.received["get_order"]["data"].get("order_id") not in order_ids:
        problems.append("ENTITY_SCOPE_MISMATCH")

    if problems:
        out = _degrade(ctx, problems[0])
        code = f"DOWNGRADED_{problems[0]}"  # the draft broke an invariant
    elif ctx.degraded_reason:
        code = f"DEGRADED_{ctx.degraded_reason}"  # e.g. a source stayed down after retries
    else:
        code = "PASS"
    attributes: dict[str, str | int | float | bool | None] = {
        "primary_issue": out["assessment"]["primary_issue"]}
    if ctx.failed_tools:
        attributes["failed_tools"] = ",".join(ctx.failed_tools)[:200]
    ctx.trace.emit(case_id=ctx.case_id, event_type="verification_completed", actor=VERIFIER,
                   decision_code=code[:80], evidence_refs=out["evidence_refs"][:20],
                   attributes=attributes)
    return out
