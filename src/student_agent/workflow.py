from __future__ import annotations

from datetime import date, datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=None)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


def _parse_day(value: str | None) -> date | None:
    dt = _parse_dt(value)
    return dt.date() if dt is not None else None


def _classify_complaint_hint(message: str) -> str:
    """Rule-based triage of the complaint to decide which specialist to dispatch first."""
    msg = (message or "").lower()
    if any(
        k in msg
        for k in (
            "late",
            "promised date",
            "shipping",
            "arrived",
            "delay",
            "delivery",
            "never received",
            "not received",
            "didn't receive",
        )
    ):
        return "shipment"
    if any(k in msg for k in ("refund", "haven't received my refund", "havent received my refund")):
        return "refund"
    if any(
        k in msg
        for k in (
            "twice",
            "more than one",
            "more than the price",
            "does not match",
            "several payments",
            "payment",
            "charged",
        )
    ):
        return "payment"
    if any(k in msg for k in ("canceled", "cancelled", "out of stock", "unavailable")):
        return "order_status"
    return "general"


class _TraceHelper:
    """Helper to emit structured observable multi-agent trace events."""

    def __init__(self, trace: TraceWriter, case_id: str) -> None:
        self._trace = trace
        self._case_id = case_id

    def assign(self, target: str, decision_code: str) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def consumed(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[evidence["evidence_ref"]],
        )

    def handoff(self, actor: str, decision_code: str) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    def policy_decided(self, decision_code: str, evidence_refs: list[str]) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=evidence_refs,
        )

    def verified(self, decision_code: str, evidence_refs: list[str]) -> None:
        self._trace.emit(
            case_id=self._case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=decision_code,
            evidence_refs=evidence_refs[:20],
        )


async def _call_policy(
    gateway: ResilientGateway,
    tracer: _TraceHelper,
    case_id: str,
    topic: str,
    used_refs: list[str],
    known_refs: set[str],
    decision_code: str,
) -> dict[str, Any]:
    tracer.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}")
    ev = await gateway.call("get_policy", case_id=case_id, topic=topic)
    ref = ev["evidence_ref"]
    known_refs.add(ref)
    used_refs.append(ref)
    tracer.consumed("policy-agent", "get_policy", ev)
    tracer.policy_decided(decision_code, [ref])
    tracer.handoff("policy-agent", f"POLICY_{topic.upper()}_READY")
    return ev["data"]


def _verify_output(
    output: dict[str, Any],
    known_refs: set[str],
    tracer: _TraceHelper,
) -> dict[str, Any]:
    """Verifier agent: cross-checks invariants; degrades instead of fabricating."""
    issues: list[str] = []

    # 1. Deduplicate and validate evidence ownership within this case
    raw_refs = output.get("evidence_refs", [])
    clean_refs = [r for r in dict.fromkeys(raw_refs) if r in known_refs][:30]
    if len(clean_refs) != len(dict.fromkeys(raw_refs)):
        issues.append("UNKNOWN_EVIDENCE_REF_REMOVED")
    output["evidence_refs"] = clean_refs

    # 2. Deduplicate resolution_actions
    output["resolution_actions"] = list(dict.fromkeys(output.get("resolution_actions", [])))[:8]

    assessment = output["assessment"]
    fin = output["financial_resolution"]
    refund_lines = fin["refund_lines"]
    lines_sum = round(sum(float(line["amount_brl"]) for line in refund_lines), 2)
    rec_refund = round(float(fin["recommended_refund_brl"]), 2)
    fin["recommended_refund_brl"] = rec_refund

    # 3. Refund total consistency
    if abs(lines_sum - rec_refund) > 0.01:
        issues.append("REFUND_TOTAL_MISMATCH")

    # 4. Status vs refund / action consistency
    if assessment["case_status"] == "no_action" and (rec_refund > 0 or refund_lines):
        issues.append("NO_ACTION_WITH_REFUND")
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        issues.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
    if assessment["primary_issue"] == "insufficient_evidence":
        if rec_refund > 0 or refund_lines:
            issues.append("INSUFFICIENT_EVIDENCE_WITH_REFUND")
        if assessment["confidence"] > 0.4:
            assessment["confidence"] = 0.25

    # 5. Confidence bounds
    conf = float(assessment["confidence"])
    if not (0.0 <= conf <= 1.0):
        issues.append("CONFIDENCE_OUT_OF_BOUNDS")
        assessment["confidence"] = max(0.0, min(1.0, conf))

    # Degrade if any hard invariant failed
    if issues:
        assessment["primary_issue"] = "insufficient_evidence"
        assessment["case_status"] = "needs_investigation"
        assessment["confidence"] = min(assessment["confidence"], 0.25)
        fin["recommended_refund_brl"] = 0.0
        fin["refund_lines"] = []
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        decision_code = f"DEGRADED_{issues[0]}"[:80]
    else:
        decision_code = "PASS"

    tracer.verified(decision_code, clean_refs)
    return output


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Multi-agent coordinator + specialist workflow for Day 24 L3A."""
    cid = case["case_id"]
    tracer = _TraceHelper(trace, cid)
    hint = _classify_complaint_hint(case.get("customer_message", ""))

    ref_orders = case.get("referenced_order_ids") or []
    order_id = ref_orders[0] if ref_orders else None

    known_refs: set[str] = set()
    used_refs: list[str] = []

    affected_orders: list[str] = []
    affected_items: list[str] = []
    affected_sellers: list[str] = []
    affected_payments: list[str] = []
    affected_shipments: list[str] = []
    data_conflicts: list[dict[str, Any]] = []

    def _build_output(
        *,
        primary_issue: str,
        case_status: str,
        confidence: float,
        cause_code: str,
        responsible_parties: list[dict[str, Any]],
        refund_brl: float = 0.0,
        refund_lines: list[dict[str, Any]] | None = None,
        resolution_actions: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "case_id": cid,
            "assessment": {
                "primary_issue": primary_issue,
                "case_status": case_status,
                "confidence": round(confidence, 2),
            },
            "affected_entities": {
                "order_ids": list(dict.fromkeys(affected_orders)),
                "item_ids": list(dict.fromkeys(affected_items)),
                "seller_ids": list(dict.fromkeys(affected_sellers)),
                "payment_references": list(dict.fromkeys(affected_payments)),
                "shipment_ids": list(dict.fromkeys(affected_shipments)),
            },
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
                "responsible_parties": responsible_parties,
            },
            "evidence_refs": list(dict.fromkeys(used_refs)),
            "data_conflicts": data_conflicts,
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": round(refund_brl, 2),
                "refund_lines": refund_lines or [],
            },
            "resolution_actions": resolution_actions or [],
        }

    # --- Case with no referenced order_id ---
    if order_id is None:
        draft = _build_output(
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.2,
            cause_code="MISSING_ORDER_REFERENCE",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            resolution_actions=["REQUEST_ORDER_ID_FROM_CUSTOMER"],
        )
        return _verify_output(draft, known_refs, tracer)

    # --- 1. Order Agent: lookup order ---
    tracer.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await gateway.call("get_order", case_id=cid, order_id=order_id)
    order_ref = order_ev["evidence_ref"]
    known_refs.add(order_ref)
    used_refs.append(order_ref)
    tracer.consumed("order-agent", "get_order", order_ev)
    order_data = order_ev["data"]

    if not order_data.get("found", True):
        tracer.handoff("order-agent", "ORDER_NOT_FOUND")
        draft = _build_output(
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            cause_code="ORDER_NOT_FOUND",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            resolution_actions=["REQUEST_VALID_ORDER_ID"],
        )
        return _verify_output(draft, known_refs, tracer)

    affected_orders.append(order_id)
    order_status = str(order_data.get("order_status", "")).lower()
    tracer.handoff("order-agent", f"ORDER_FOUND_{order_status.upper() or 'UNKNOWN'}")

    # --- 2. Refund Agent: check existing refunds for canceled/unavailable or refund complaints ---
    if order_status in ("canceled", "unavailable") or hint == "refund":
        tracer.assign("refund-agent", "CHECK_REFUNDS")
        refund_ev = await gateway.call("get_refunds", case_id=cid, order_id=order_id)
        refund_ref = refund_ev["evidence_ref"]
        known_refs.add(refund_ref)
        refund_data = refund_ev["data"]
        refunds = refund_data.get("refunds") or []

        if refunds:
            used_refs.append(refund_ref)
            tracer.consumed("refund-agent", "get_refunds", refund_ev)
            for rf in refunds:
                if rf.get("payment_reference"):
                    affected_payments.append(str(rf["payment_reference"]))

            failed = [r for r in refunds if str(r.get("status", "")).lower() == "failed"]
            pending = [r for r in refunds if str(r.get("status", "")).lower() == "pending"]

            if failed:
                rf = failed[0]
                amount = round(float(rf.get("amount", 0.0)), 2)
                tracer.handoff("refund-agent", "REFUND_FAILED")
                await _call_policy(
                    gateway,
                    tracer,
                    cid,
                    "refund_sla",
                    used_refs,
                    known_refs,
                    "APPLY_REFUND_SLA_FAILED",
                )
                draft = _build_output(
                    primary_issue="refund_failed",
                    case_status="action_required",
                    confidence=0.95,
                    cause_code="PAYMENT_PROVIDER_REFUND_FAILED",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    refund_brl=amount,
                    refund_lines=[
                        {
                            "reason_code": "REISSUE_FAILED_REFUND",
                            "amount_brl": amount,
                            "entity_id": rf.get("refund_id") or order_id,
                        }
                    ],
                    resolution_actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
                )
                return _verify_output(draft, known_refs, tracer)

            if pending:
                tracer.handoff("refund-agent", "REFUND_PENDING")
                await _call_policy(
                    gateway,
                    tracer,
                    cid,
                    "refund_sla",
                    used_refs,
                    known_refs,
                    "APPLY_REFUND_SLA_PENDING",
                )
                draft = _build_output(
                    primary_issue="refund_pending",
                    case_status="no_action",
                    confidence=0.95,
                    cause_code="REFUND_PENDING_WITHIN_SLA",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    refund_brl=0.0,
                    refund_lines=[],
                    resolution_actions=["INFORM_CUSTOMER_REFUND_IN_PROGRESS"],
                )
                return _verify_output(draft, known_refs, tracer)

        tracer.handoff("refund-agent", "NO_ACTIVE_REFUND")

    # --- 3. Canceled or Unavailable order that was paid (no refund yet) ---
    if order_status in ("canceled", "unavailable"):
        if order_status == "unavailable":
            tracer.assign("order-agent", "LOOKUP_ORDER_ITEMS")
            items_ev = await gateway.call("get_order_items", case_id=cid, order_id=order_id)
            items_ref = items_ev["evidence_ref"]
            known_refs.add(items_ref)
            used_refs.append(items_ref)
            tracer.consumed("order-agent", "get_order_items", items_ev)
            items = items_ev["data"].get("items") or []
            for it in items:
                if it.get("item_id"):
                    affected_items.append(str(it["item_id"]))
                if it.get("seller_id"):
                    affected_sellers.append(str(it["seller_id"]))
            if affected_sellers:
                seller_ev = await gateway.call(
                    "get_seller", case_id=cid, seller_id=affected_sellers[0]
                )
                seller_ref = seller_ev["evidence_ref"]
                known_refs.add(seller_ref)
                used_refs.append(seller_ref)
                tracer.consumed("order-agent", "get_seller", seller_ev)
            tracer.handoff("order-agent", "UNAVAILABLE_ITEMS_CHECKED")

        tracer.assign("payment-agent", "CHECK_CAPTURED_PAYMENTS")
        pay_ev = await gateway.call("get_payments", case_id=cid, order_id=order_id)
        pay_ref = pay_ev["evidence_ref"]
        known_refs.add(pay_ref)
        used_refs.append(pay_ref)
        tracer.consumed("payment-agent", "get_payments", pay_ev)
        payments = pay_ev["data"].get("payments") or []
        captured = [p for p in payments if str(p.get("status", "captured")).lower() == "captured"]
        for p in captured:
            if p.get("payment_reference"):
                affected_payments.append(str(p["payment_reference"]))
        total_captured = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
        tracer.handoff(
            "payment-agent",
            "CAPTURED_PAYMENTS_FOUND" if total_captured > 0 else "NO_CAPTURED_PAYMENT",
        )

        if total_captured > 0:
            await _call_policy(
                gateway,
                tracer,
                cid,
                "refund",
                used_refs,
                known_refs,
                f"APPLY_REFUND_{order_status.upper()}",
            )
            if order_status == "canceled":
                issue = "canceled_order_paid"
                cause = "CANCELED_ORDER_CAPTURED_WITHOUT_REFUND"
                reason = "CANCELED_ORDER_FULL_REFUND"
                parties = [{"party_type": "platform", "party_id": None}]
            else:
                issue = "unavailable_order_paid"
                cause = "UNAVAILABLE_ITEM_CAPTURED_WITHOUT_REFUND"
                reason = "UNAVAILABLE_ORDER_FULL_REFUND"
                parties = (
                    [{"party_type": "seller", "party_id": affected_sellers[0]}]
                    if affected_sellers
                    else [{"party_type": "platform", "party_id": None}]
                )
            draft = _build_output(
                primary_issue=issue,
                case_status="action_required",
                confidence=0.95,
                cause_code=cause,
                responsible_parties=parties,
                refund_brl=total_captured,
                refund_lines=[
                    {"reason_code": reason, "amount_brl": total_captured, "entity_id": order_id}
                ],
                resolution_actions=["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
            )
            return _verify_output(draft, known_refs, tracer)

        draft = _build_output(
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.3,
            cause_code="NO_CAPTURED_PAYMENT_EVIDENCE",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_output(draft, known_refs, tracer)

    # --- 4. Shipment Agent (for delivery/late/non-receipt complaints) ---
    if hint == "shipment":
        tracer.assign("shipment-agent", "CHECK_SHIPMENT")
        ship_ev = await gateway.call("get_shipment", case_id=cid, order_id=order_id)
        ship_ref = ship_ev["evidence_ref"]
        known_refs.add(ship_ref)
        used_refs.append(ship_ref)
        tracer.consumed("shipment-agent", "get_shipment", ship_ev)
        ship_data = ship_ev["data"]

        ship_found = ship_data.get("found", True)
        if ship_found and ship_data.get("shipment_id"):
            affected_shipments.append(str(ship_data["shipment_id"]))

        order_deliv_str = order_data.get("order_delivered_customer_date")
        ship_deliv_str = ship_data.get("delivered_at") if ship_found else None
        order_deliv_day = _parse_day(order_deliv_str)
        ship_deliv_day = _parse_day(ship_deliv_str)

        # Detect data conflict between order record and carrier shipment tracking
        if (
            order_deliv_day is not None
            and ship_deliv_day is not None
            and order_deliv_day != ship_deliv_day
        ):
            await _call_policy(
                gateway,
                tracer,
                cid,
                "data_sources",
                used_refs,
                known_refs,
                "RESOLVE_DELIVERY_DATE_CONFLICT",
            )
            data_conflicts.append(
                {
                    "field": "delivered_at",
                    "sources": ["order", "shipment"],
                    "selected_source": "shipment",
                    "resolution_code": "PREFER_CARRIER_TRACKING",
                }
            )

        # Authoritative delivery date: shipment tracking overrides order record
        auth_deliv_day = ship_deliv_day or order_deliv_day
        est_day = _parse_day(
            order_data.get("order_estimated_delivery_date")
            or (ship_data.get("estimated_delivery_date") if ship_found else None)
        )

        if auth_deliv_day is None or est_day is None:
            tracer.handoff("shipment-agent", "DELIVERY_EVIDENCE_INCOMPLETE")
            draft = _build_output(
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.25,
                cause_code="MISSING_DELIVERY_TIMESTAMPS",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )
            return _verify_output(draft, known_refs, tracer)

        await _call_policy(
            gateway,
            tracer,
            cid,
            "late_delivery",
            used_refs,
            known_refs,
            "APPLY_LATE_DELIVERY_POLICY",
        )

        # Delivered on or before estimated date -> customer claim is contradicted by evidence
        if auth_deliv_day <= est_day:
            tracer.handoff("shipment-agent", "DELIVERED_ON_TIME")
            draft = _build_output(
                primary_issue="unsupported_claim",
                case_status="no_action",
                confidence=0.95,
                cause_code="DELIVERED_WITHIN_ESTIMATED_DATE",
                responsible_parties=[{"party_type": "customer", "party_id": None}],
                refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["EXPLAIN_ON_TIME_DELIVERY"],
            )
            return _verify_output(draft, known_refs, tracer)

        # Late delivery confirmed! Now fetch order items for freight_value & shipping_limit_date
        tracer.assign("order-agent", "LOOKUP_ORDER_ITEMS")
        items_ev = await gateway.call("get_order_items", case_id=cid, order_id=order_id)
        items_ref = items_ev["evidence_ref"]
        known_refs.add(items_ref)
        used_refs.append(items_ref)
        tracer.consumed("order-agent", "get_order_items", items_ev)
        items = items_ev["data"].get("items") or []
        for it in items:
            if it.get("item_id"):
                affected_items.append(str(it["item_id"]))
            if it.get("seller_id"):
                affected_sellers.append(str(it["seller_id"]))
        freight_total = round(sum(float(it.get("freight_value", 0.0)) for it in items), 2)
        tracer.handoff("order-agent", "ITEMS_LOADED")

        handed_dt = _parse_dt(
            (ship_data.get("handed_to_carrier_at") if ship_found else None)
            or order_data.get("order_delivered_carrier_date")
        )
        limit_dts = [
            dt
            for dt in (_parse_dt(it.get("shipping_limit_date")) for it in items)
            if dt is not None
        ]
        if not limit_dts and ship_found:
            ship_limit = _parse_dt(ship_data.get("shipping_limit_date"))
            if ship_limit is not None:
                limit_dts.append(ship_limit)
        latest_limit_dt = max(limit_dts) if limit_dts else None

        if handed_dt is not None and latest_limit_dt is not None and handed_dt > latest_limit_dt:
            tracer.handoff("shipment-agent", "LATE_DELIVERY_SELLER")
            seller_id = affected_sellers[0] if affected_sellers else None
            draft = _build_output(
                primary_issue="late_delivery_seller",
                case_status="action_required",
                confidence=0.95,
                cause_code="SELLER_LATE_HANDOVER_TO_CARRIER",
                responsible_parties=[{"party_type": "seller", "party_id": seller_id}],
                refund_brl=freight_total,
                refund_lines=[
                    {
                        "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                        "amount_brl": freight_total,
                        "entity_id": order_id,
                    }
                ],
                resolution_actions=["REFUND_FREIGHT", "NOTIFY_SELLER"],
            )
            return _verify_output(draft, known_refs, tracer)

        tracer.handoff("shipment-agent", "LATE_DELIVERY_LOGISTICS")
        carrier_id = ship_data.get("carrier_id") if ship_found else None
        draft = _build_output(
            primary_issue="late_delivery_logistics",
            case_status="action_required",
            confidence=0.95,
            cause_code="CARRIER_TRANSIT_DELAY",
            responsible_parties=[{"party_type": "logistics_provider", "party_id": carrier_id}],
            refund_brl=freight_total,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": freight_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["REFUND_FREIGHT", "LOG_CARRIER_DELAY"],
        )
        return _verify_output(draft, known_refs, tracer)

    # --- 5. Order Items + Payment Agent (duplicate, mismatch, split payment) ---
    tracer.assign("order-agent", "LOOKUP_ORDER_ITEMS")
    items_ev = await gateway.call("get_order_items", case_id=cid, order_id=order_id)
    items_ref = items_ev["evidence_ref"]
    known_refs.add(items_ref)
    used_refs.append(items_ref)
    tracer.consumed("order-agent", "get_order_items", items_ev)
    items = items_ev["data"].get("items") or []
    for it in items:
        if it.get("item_id"):
            affected_items.append(str(it["item_id"]))
        if it.get("seller_id"):
            affected_sellers.append(str(it["seller_id"]))
    items_total = round(
        sum(float(it.get("price", 0.0)) + float(it.get("freight_value", 0.0)) for it in items), 2
    )
    tracer.handoff("order-agent", "ITEMS_LOADED")

    # --- 6. Payment Agent ---
    tracer.assign("payment-agent", "CHECK_PAYMENTS")
    pay_ev = await gateway.call("get_payments", case_id=cid, order_id=order_id)
    pay_ref = pay_ev["evidence_ref"]
    known_refs.add(pay_ref)
    used_refs.append(pay_ref)
    tracer.consumed("payment-agent", "get_payments", pay_ev)
    payments = pay_ev["data"].get("payments") or []
    captured = [p for p in payments if str(p.get("status", "captured")).lower() == "captured"]
    for p in captured:
        if p.get("payment_reference"):
            affected_payments.append(str(p["payment_reference"]))

    if not captured:
        tracer.handoff("payment-agent", "NO_PAYMENTS_FOUND")
        draft = _build_output(
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            cause_code="PAYMENT_RECORDS_MISSING",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_output(draft, known_refs, tracer)

    total_captured = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)

    # Check duplicate capture: same authorization_id + same amount
    seen_auth_amt: set[tuple[str, float]] = set()
    duplicates: list[dict[str, Any]] = []
    for p in captured:
        auth = p.get("authorization_id")
        amt = round(float(p.get("payment_value", 0.0)), 2)
        if auth:
            key = (str(auth), amt)
            if key in seen_auth_amt:
                duplicates.append(p)
            else:
                seen_auth_amt.add(key)

    await _call_policy(
        gateway, tracer, cid, "payments", used_refs, known_refs, "APPLY_PAYMENTS_POLICY"
    )

    if duplicates:
        tracer.handoff("payment-agent", "DUPLICATE_CAPTURE_DETECTED")
        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": round(float(d["payment_value"]), 2),
                "entity_id": d.get("payment_reference") or order_id,
            }
            for d in duplicates
        ]
        dup_total = round(sum(line["amount_brl"] for line in refund_lines), 2)
        draft = _build_output(
            primary_issue="duplicate_charge",
            case_status="action_required",
            confidence=0.95,
            cause_code="DUPLICATE_PAYMENT_CAPTURE",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            refund_brl=dup_total,
            refund_lines=refund_lines,
            resolution_actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
        )
        return _verify_output(draft, known_refs, tracer)

    # Check overcharge: total captured > items price + freight
    overcharge = round(total_captured - items_total, 2)
    if items and overcharge > 0.02:
        tracer.handoff("payment-agent", "PAYMENT_OVERCHARGE_DETECTED")
        target_entity = captured[-1].get("payment_reference") or order_id
        draft = _build_output(
            primary_issue="payment_mismatch",
            case_status="action_required",
            confidence=0.95,
            cause_code="CAPTURED_EXCEEDS_ORDER_TOTAL",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            refund_brl=overcharge,
            refund_lines=[
                {
                    "reason_code": "PAYMENT_OVERCHARGE_REFUND",
                    "amount_brl": overcharge,
                    "entity_id": target_entity,
                }
            ],
            resolution_actions=["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"],
        )
        return _verify_output(draft, known_refs, tracer)

    # Check valid split payment: multiple captures summing to order total
    if len(captured) >= 2 and items and abs(total_captured - items_total) <= 0.02:
        tracer.handoff("payment-agent", "VALID_SPLIT_PAYMENT")
        draft = _build_output(
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=0.95,
            cause_code="VALID_MULTI_PAYMENT_SPLIT",
            responsible_parties=[{"party_type": "customer", "party_id": None}],
            refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_SPLIT_PAYMENT"],
        )
        return _verify_output(draft, known_refs, tracer)

    # Payment matches order total (single capture) -> unsupported claim
    if items and abs(total_captured - items_total) <= 0.02:
        tracer.handoff("payment-agent", "PAYMENT_MATCHES_ORDER_TOTAL")
        draft = _build_output(
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            cause_code="PAYMENT_MATCHES_ORDER_TOTAL",
            responsible_parties=[{"party_type": "customer", "party_id": None}],
            refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_BILLING_BREAKDOWN"],
        )
        return _verify_output(draft, known_refs, tracer)

    # Fallback if evidence is inconclusive
    tracer.handoff("payment-agent", "PAYMENT_INCONCLUSIVE")
    draft = _build_output(
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=0.25,
        cause_code="INCONCLUSIVE_PAYMENT_EVIDENCE",
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )
    return _verify_output(draft, known_refs, tracer)
