from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx2

from advanced.ag_ui.app import build_ag_ui_app
from student_agent.workflow import solve_case


class _FakeGateway:
    """In-memory mock gateway returning valid MCP evidence envelopes for offline AG-UI tests."""

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        oid = arguments.get("order_id", "82b564e3b8efa4e060e5c950cb6fa9ad")
        if tool_name == "get_order":
            return {
                "evidence_ref": "ev_MOCK_ORDER111111111111111111111111",
                "domain": "order",
                "data": {
                    "order_id": oid,
                    "order_status": "canceled",
                    "order_estimated_delivery_date": "2018-08-10 00:00:00",
                },
            }
        if tool_name == "get_refunds":
            return {
                "evidence_ref": "ev_MOCK_REFUND22222222222222222222222",
                "domain": "refund",
                "data": {"order_id": oid, "found": True, "refunds": []},
            }
        if tool_name == "get_payments":
            return {
                "evidence_ref": "ev_MOCK_PAY33333333333333333333333333",
                "domain": "payment",
                "data": {
                    "order_id": oid,
                    "found": True,
                    "payments": [
                        {
                            "payment_reference": "pay_test_1",
                            "authorization_id": "auth_1",
                            "payment_value": 56.47,
                            "status": "captured",
                        }
                    ],
                },
            }
        if tool_name == "get_policy":
            return {
                "evidence_ref": "ev_MOCK_POL44444444444444444444444444",
                "domain": "policy",
                "data": {"topic": arguments.get("topic", "refund")},
            }
        raise ValueError(f"Unexpected tool: {tool_name}")


def _parse_sse(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for chunk in raw_text.split("\n\n"):
        lines = [line[5:].strip() for line in chunk.splitlines() if line.startswith("data:")]
        if lines:
            events.append(json.loads("\n".join(lines)))
    return events


def _apply_patches(events: list[dict[str, Any]]) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for ev in events:
        if ev["type"] == "STATE_SNAPSHOT":
            state = json.loads(json.dumps(ev["snapshot"]))
        elif ev["type"] == "STATE_DELTA":
            for op in ev["delta"]:
                if op["op"] == "add" and op["path"] == "/timeline/-":
                    state["timeline"].append(op["value"])
                elif op["op"] == "replace" and op["path"] == "/output":
                    state["output"] = op["value"]
                elif op["op"] == "replace" and op["path"] == "/status":
                    state["status"] = op["value"]
    return state


def _seed_input(tmp_path: Path) -> None:
    (tmp_path / "inputs").mkdir(parents=True)
    (tmp_path / "contracts" / "schemas").mkdir(parents=True)
    repo_root = Path(__file__).resolve().parents[2]
    for schema in (repo_root / "contracts" / "schemas").glob("*.schema.json"):
        (tmp_path / "contracts" / "schemas" / schema.name).write_text(
            schema.read_text(encoding="utf-8"), encoding="utf-8"
        )
    case = {
        "case_id": "L3A_MOCK_001",
        "channel": "email",
        "received_at": "2018-07-21T10:32:58Z",
        "customer_id": "cust_1",
        "referenced_order_ids": ["82b564e3b8efa4e060e5c950cb6fa9ad"],
        "customer_message": "My order 82b564e3b8efa4e060e5c950cb6fa9ad was canceled but I was still charged R$ 56.47.",
    }
    (tmp_path / "inputs" / "L3A_MOCK_001.json").write_text(json.dumps(case), encoding="utf-8")


def test_ag_ui_event_ordering_state_patch_and_followup_chat(tmp_path: Path) -> None:
    _seed_input(tmp_path)
    app = build_ag_ui_app(tmp_path, solver=solve_case, gateway_factory=_FakeGateway)

    async def _run() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Full investigation stream
            resp = await client.post(
                "/ag-ui",
                json={
                    "threadId": "thr_1",
                    "runId": "run_1",
                    "state": {},
                    "messages": [{"id": "m1", "role": "user", "content": "Investigate L3A_MOCK_001"}],
                    "tools": [],
                    "context": [],
                    "forwardedProps": {"case_id": "L3A_MOCK_001"},
                },
            )
            assert resp.status_code == 200
            events = _parse_sse(resp.text)

            # Ordering rules
            assert events[0]["type"] == "RUN_STARTED"
            assert events[-1]["type"] == "RUN_FINISHED"
            assert all(ev["type"] != "RUN_ERROR" for ev in events)

            # Tool call lifecycle: every toolCallId has START -> ARGS -> END -> RESULT
            tool_seq: dict[str, list[str]] = {}
            for ev in events:
                if ev["type"].startswith("TOOL_CALL_"):
                    tool_seq.setdefault(ev["toolCallId"], []).append(ev["type"])
            assert len(tool_seq) >= 3
            for seq in tool_seq.values():
                assert seq == [
                    "TOOL_CALL_START",
                    "TOOL_CALL_ARGS",
                    "TOOL_CALL_END",
                    "TOOL_CALL_RESULT",
                ]

            # Step lifecycle: STEP_STARTED and STEP_FINISHED match stepName
            started_steps = [ev["stepName"] for ev in events if ev["type"] == "STEP_STARTED"]
            finished_steps = [ev["stepName"] for ev in events if ev["type"] == "STEP_FINISHED"]
            assert sorted(started_steps) == sorted(finished_steps)
            assert len(started_steps) >= 3

            # Text message lifecycle: START -> CONTENT+ -> END same messageId
            msg_seq: dict[str, list[str]] = {}
            for ev in events:
                if ev["type"].startswith("TEXT_MESSAGE_"):
                    msg_seq.setdefault(ev["messageId"], []).append(ev["type"])
            assert len(msg_seq) == 1
            for seq in msg_seq.values():
                assert seq[0] == "TEXT_MESSAGE_START"
                assert seq[-1] == "TEXT_MESSAGE_END"
                assert "TEXT_MESSAGE_CONTENT" in seq[1:-1]

            # 2. Apply STATE_SNAPSHOT + STATE_DELTA
            final_state = _apply_patches(events)
            assert final_state["status"] == "done"
            assert final_state["output"]["case_id"] == "L3A_MOCK_001"
            assert final_state["output"]["financial_resolution"]["recommended_refund_brl"] == 56.47
            timeline_types = {item["event_type"] for item in final_state["timeline"]}
            for req in (
                "case_received",
                "task_assigned",
                "handoff",
                "verification_completed",
                "case_finalized",
            ):
                assert req in timeline_types

            # 3. Follow-up question in the same threadId answered from output
            resp2 = await client.post(
                "/ag-ui",
                json={
                    "threadId": "thr_1",
                    "runId": "run_2",
                    "state": final_state,
                    "messages": [{"id": "m2", "role": "user", "content": "Hoàn bao nhiêu tiền?"}],
                    "tools": [],
                    "context": [],
                    "forwardedProps": {},
                },
            )
            assert resp2.status_code == 200
            ev2 = _parse_sse(resp2.text)
            assert ev2[0]["type"] == "RUN_STARTED"
            assert ev2[-1]["type"] == "RUN_FINISHED"
            reply = "".join(
                e["delta"] for e in ev2 if e["type"] == "TEXT_MESSAGE_CONTENT"
            )
            assert "56.47" in reply

    asyncio.run(_run())


def test_ag_ui_solver_error_ends_with_run_error(tmp_path: Path) -> None:
    _seed_input(tmp_path)

    async def _broken_solver(case: Any, gateway: Any, trace: Any) -> dict[str, Any]:
        del case, gateway, trace
        raise NotImplementedError("solver not ready")

    app = build_ag_ui_app(tmp_path, solver=_broken_solver, gateway_factory=_FakeGateway)

    async def _run() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/ag-ui",
                json={
                    "threadId": "thr_err",
                    "runId": "run_err",
                    "state": {},
                    "messages": [],
                    "tools": [],
                    "context": [],
                    "forwardedProps": {"case_id": "L3A_MOCK_001"},
                },
            )
            assert resp.status_code == 200
            events = _parse_sse(resp.text)
            assert events[0]["type"] == "RUN_STARTED"
            assert events[-1]["type"] == "RUN_ERROR"
            assert "solver not ready" in events[-1]["message"]
            assert all(ev["type"] != "RUN_FINISHED" for ev in events)

    asyncio.run(_run())
