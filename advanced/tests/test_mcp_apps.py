from __future__ import annotations

import asyncio
import json
from pathlib import Path

from mcp import Client
from mcp.server.apps import APP_MIME_TYPE

from advanced.mcp_apps.server import REVIEW_URI, build_case_review_server


def _seed_workspace(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()

    linked_ref = "ev_MOCK_AAAAAAAAAAAAAAAAAAAAAAAA1111"
    unlinked_ref = "ev_MOCK_BBBBBBBBBBBBBBBBBBBBBBBB2222"

    output = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_MOCK_001",
        "assessment": {
            "primary_issue": "canceled_order_paid",
            "case_status": "action_required",
            "confidence": 0.95,
        },
        "affected_entities": {
            "order_ids": ["ord_1"],
            "item_ids": [],
            "seller_ids": [],
            "payment_references": ["pay_1"],
            "shipment_ids": [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "CANCELED_ORDER_PAID", "rank": 1}],
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
        },
        "evidence_refs": [linked_ref, unlinked_ref],
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 56.47,
            "refund_lines": [
                {"reason_code": "CANCELED_ORDER_FULL_REFUND", "amount_brl": 56.47, "entity_id": "ord_1"}
            ],
        },
        "resolution_actions": ["ISSUE_FULL_REFUND"],
    }
    (tmp_path / "outputs" / "L3A_MOCK_001.json").write_text(json.dumps(output), encoding="utf-8")

    trace_events = [
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_11111111111111",
            "case_id": "L3A_MOCK_001",
            "event_type": "task_assigned",
            "occurred_at": "2026-12-10T05:00:00Z",
            "actor": "coordinator",
            "target": "order-agent",
            "decision_code": "LOOKUP_ORDER",
        },
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_22222222222222",
            "case_id": "L3A_MOCK_001",
            "event_type": "tool_result_consumed",
            "occurred_at": "2026-12-10T05:00:01Z",
            "actor": "order-agent",
            "tool_name": "get_order",
            "evidence_refs": [linked_ref],
        },
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in trace_events) + "\n", encoding="utf-8"
    )


def test_mcp_apps_tools_resources_linkage_security_and_idempotency(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    server = build_case_review_server(tmp_path)

    async def _run() -> None:
        async with Client(server) as client:
            # 1. list_tools metadata check
            tools_res = await client.list_tools()
            by_name = {t.name: t for t in tools_res.tools}
            assert "review_case" in by_name
            assert "flag_case" in by_name
            assert "list_cases" in by_name
            assert "list_flagged" in by_name

            review_meta = (by_name["review_case"].meta or {}).get("ui", {})
            assert review_meta.get("resourceUri") == REVIEW_URI

            flag_meta = (by_name["flag_case"].meta or {}).get("ui", {})
            assert flag_meta.get("visibility") == ["app"]

            # 2. read_resource MIME check
            res = await client.read_resource(REVIEW_URI)
            assert len(res.contents) == 1
            content = res.contents[0]
            assert content.mime_type == APP_MIME_TYPE
            assert "ui/initialize" in content.text
            assert "innerHTML" not in content.text

            # 3. review_case detects unlinked evidence_ref
            rev = await client.call_tool("review_case", {"case_id": "L3A_MOCK_001"})
            assert not rev.is_error
            sc = rev.structured_content
            assert sc is not None
            assert sc["unlinked_evidence_refs"] == ["ev_MOCK_BBBBBBBBBBBBBBBBBBBBBBBB2222"]
            ev_by_ref = {e["evidence_ref"]: e for e in sc["evidence_refs"]}
            assert ev_by_ref["ev_MOCK_AAAAAAAAAAAAAAAAAAAAAAAA1111"]["linked"] is True
            assert ev_by_ref["ev_MOCK_AAAAAAAAAAAAAAAAAAAAAAAA1111"]["consumed_by"] == ["order-agent"]
            assert ev_by_ref["ev_MOCK_BBBBBBBBBBBBBBBBBBBBBBBB2222"]["linked"] is False

            # 4. Path traversal rejected
            bad = await client.call_tool("review_case", {"case_id": "../secrets"})
            assert bad.is_error

            # 5. flag_case is idempotent
            f1 = await client.call_tool(
                "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "LOW_CONFIDENCE"}
            )
            assert not f1.is_error
            assert f1.structured_content["already_flagged"] is False

            f2 = await client.call_tool(
                "flag_case", {"case_id": "L3A_MOCK_001", "reason_code": "LOW_CONFIDENCE"}
            )
            assert not f2.is_error
            assert f2.structured_content["already_flagged"] is True

            lines = (tmp_path / "review" / "flags.jsonl").read_text(encoding="utf-8").strip().splitlines()
            assert len(lines) == 1

            # 6. list_cases & list_flagged
            lc = await client.call_tool("list_cases", {})
            assert not lc.is_error
            assert lc.structured_content["count"] == 1

            lf = await client.call_tool("list_flagged", {})
            assert not lf.is_error
            assert lf.structured_content["count"] == 1

    asyncio.run(_run())
