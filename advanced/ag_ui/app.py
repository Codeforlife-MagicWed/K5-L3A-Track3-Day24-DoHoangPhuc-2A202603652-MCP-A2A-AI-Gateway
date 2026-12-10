"""Bonus 2 · AG-UI SSE backend streaming `solve_case()` live + grounded follow-up chat."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import uvicorn
from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.encoder import AGUI_MEDIA_TYPE, EventEncoder
from dotenv import dotenv_values
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from advanced.ag_ui.observers import ObservingGateway, ObservingTrace
from student_agent.cases import CASE_ID_PATTERN
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import ResilientGateway
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

INDEX_HTML = (Path(__file__).with_name("index.html")).read_text(encoding="utf-8")


def _extract_last_user_message(payload: RunAgentInput) -> str:
    for msg in reversed(payload.messages or []):
        role = getattr(msg, "role", None)
        if role == "user":
            content = getattr(msg, "content", "")
            return content if isinstance(content, str) else str(content)
    return ""


def _answer_followup_from_output(question: str, output: dict[str, Any]) -> str:
    """Answer follow-up questions strictly from the solved case output (rule-based)."""
    q = (question or "").lower()
    cid = output.get("case_id", "unknown")
    ass = output.get("assessment", {})
    fin = output.get("financial_resolution", {})
    rca = output.get("root_cause_analysis", {})
    refs = output.get("evidence_refs", [])
    conflicts = output.get("data_conflicts", [])
    actions = output.get("resolution_actions", [])

    if any(k in q for k in ("hoàn", "tiền", "refund", "brl", "bao nhiêu")):
        amt = fin.get("recommended_refund_brl", 0.0)
        lines = fin.get("refund_lines", [])
        detail = ", ".join(
            f"{ln.get('reason_code')}: {ln.get('amount_brl')} BRL ({ln.get('entity_id')})"
            for ln in lines
        )
        return (
            f"Case {cid} đề xuất hoàn {amt:.2f} BRL."
            + (f" Chi tiết: {detail}." if detail else " Không có dòng hoàn tiền.")
        )

    if any(k in q for k in ("ai", "trách nhiệm", "responsible", "lỗi của", "party")):
        parties = rca.get("responsible_parties", [])
        text = ", ".join(
            f"{p.get('party_type')}" + (f" ({p.get('party_id')})" if p.get("party_id") else "")
            for p in parties
        )
        return f"Bên chịu trách nhiệm cho case {cid}: {text or 'unknown'}."

    if any(k in q for k in ("bằng chứng", "evidence", "ref")):
        return (
            f"Case {cid} trích dẫn {len(refs)} evidence_ref: "
            + (", ".join(refs) if refs else "(không có)")
        )

    if any(k in q for k in ("xung đột", "conflict", "lệch")):
        if not conflicts:
            return f"Case {cid} không ghi nhận xung đột nguồn dữ liệu (data_conflicts rỗng)."
        desc = "; ".join(
            f"{c.get('field')} ({c.get('sources')} → chọn {c.get('selected_source')})"
            for c in conflicts
        )
        return f"Case {cid} có {len(conflicts)} xung đột dữ liệu: {desc}."

    return (
        f"Tóm tắt case {cid}: primary_issue={ass.get('primary_issue')}, "
        f"status={ass.get('case_status')}, confidence={ass.get('confidence')}, "
        f"refund={fin.get('recommended_refund_brl', 0.0):.2f} BRL, "
        f"actions={', '.join(actions) or 'none'}."
    )


def build_ag_ui_app(
    root: Path | None = None,
    *,
    solver: Callable[..., Any] = solve_case,
    gateway_factory: Callable[[], Any] | None = None,
) -> Starlette:
    """Build the AG-UI Starlette app. Accepts optional custom solver/gateway_factory for testing."""
    repo_root = (root or Path.cwd()).resolve()
    inputs_dir = repo_root / "inputs"
    contracts = Contracts(repo_root / "contracts" / "schemas")
    agui_trace_path = repo_root / "traces" / "agui-trace.jsonl"
    thread_store: dict[str, dict[str, Any]] = {}

    def _load_case(case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"Invalid case_id: {case_id!r}")
        path = inputs_dir / f"{case_id}.json"
        if not path.is_file():
            raise FileNotFoundError(f"Case input not found: {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    async def _run_stream(payload: RunAgentInput) -> AsyncIterator[str]:
        encoder = EventEncoder()
        thread_id = payload.thread_id
        run_id = payload.run_id
        forwarded = payload.forwarded_props if isinstance(payload.forwarded_props, dict) else {}
        requested_case_id = forwarded.get("case_id")
        user_msg = _extract_last_user_message(payload)

        yield encoder.encode(RunStartedEvent(thread_id=thread_id, run_id=run_id))

        # Case A: Follow-up chat question on an already-solved thread
        if not requested_case_id and thread_id in thread_store and thread_store[thread_id].get("output"):
            output = thread_store[thread_id]["output"]
            answer = _answer_followup_from_output(user_msg, output)
            msg_id = f"msg_{secrets.token_hex(6)}"
            yield encoder.encode(TextMessageStartEvent(message_id=msg_id, role="assistant"))
            yield encoder.encode(TextMessageContentEvent(message_id=msg_id, delta=answer))
            yield encoder.encode(TextMessageEndEvent(message_id=msg_id))
            yield encoder.encode(RunFinishedEvent(thread_id=thread_id, run_id=run_id))
            return

        # Case B: Run full live investigation
        if not requested_case_id:
            yield encoder.encode(
                RunErrorEvent(
                    message="No case_id provided and no solved case in this thread yet.",
                    code="MISSING_CASE_ID",
                )
            )
            return

        try:
            case = _load_case(str(requested_case_id))
        except Exception as exc:
            yield encoder.encode(RunErrorEvent(message=str(exc), code=type(exc).__name__))
            return

        cid = case["case_id"]
        yield encoder.encode(
            StateSnapshotEvent(
                snapshot={"status": "running", "case_id": cid, "timeline": [], "output": None}
            )
        )

        queue: asyncio.Queue[BaseEvent | None] = asyncio.Queue()
        trace_writer = TraceWriter(agui_trace_path, contracts)
        obs_trace = ObservingTrace(trace_writer, queue)
        result_box: dict[str, Any] = {}
        error_box: list[BaseException] = []

        async def _worker() -> None:
            try:
                obs_trace.emit(case_id=cid, event_type="case_received", actor="cli")
                if gateway_factory is not None:
                    gw = gateway_factory()
                    obs_gw = ObservingGateway(gw, queue)
                    output = await solver(case, obs_gw, obs_trace)
                else:
                    env_file = dotenv_values(repo_root / ".env") if (repo_root / ".env").is_file() else {}
                    endpoint = env_file.get("MCP_ENDPOINT") or "http://127.0.0.1:8001/mcp"
                    api_key = env_file.get("MCP_API_KEY") or ""
                    async with connect_gateway(endpoint, api_key, contracts) as raw_gw:
                        resilient_gw = ResilientGateway(raw_gw)
                        obs_gw = ObservingGateway(resilient_gw, queue)
                        output = await solver(case, obs_gw, obs_trace)

                obs_trace.close_open_steps()
                obs_trace.emit(case_id=cid, event_type="case_finalized", actor="cli")
                result_box["output"] = output
            except BaseException as exc:  # noqa: BLE001
                obs_trace.close_open_steps()
                error_box.append(exc)
            finally:
                await queue.put(None)

        task = asyncio.create_task(_worker())
        while True:
            event = await queue.get()
            if event is None:
                break
            yield encoder.encode(event)
        await task

        if error_box:
            exc = error_box[0]
            yield encoder.encode(
                RunErrorEvent(message=str(exc) or type(exc).__name__, code=type(exc).__name__)
            )
            return

        output = result_box["output"]
        thread_store[thread_id] = {"case_id": cid, "output": output}

        yield encoder.encode(
            StateDeltaEvent(
                delta=[
                    {"op": "replace", "path": "/output", "value": output},
                    {"op": "replace", "path": "/status", "value": "done"},
                ]
            )
        )

        summary = _answer_followup_from_output("tóm tắt", output)
        msg_id = f"msg_{secrets.token_hex(6)}"
        yield encoder.encode(TextMessageStartEvent(message_id=msg_id, role="assistant"))
        yield encoder.encode(TextMessageContentEvent(message_id=msg_id, delta=summary))
        yield encoder.encode(TextMessageEndEvent(message_id=msg_id))
        yield encoder.encode(RunFinishedEvent(thread_id=thread_id, run_id=run_id))

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(INDEX_HTML)

    async def list_input_cases(_request: Request) -> JSONResponse:
        ids = sorted(p.stem for p in inputs_dir.glob("*.json") if CASE_ID_PATTERN.fullmatch(p.stem))
        return JSONResponse({"cases": ids})

    async def ag_ui_endpoint(request: Request) -> StreamingResponse:
        raw = await request.json()
        payload = RunAgentInput.model_validate(raw)
        return StreamingResponse(_run_stream(payload), media_type=AGUI_MEDIA_TYPE)

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/cases", list_input_cases),
            Route("/ag-ui", ag_ui_endpoint, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    uvicorn.run(build_ag_ui_app(), host="127.0.0.1", port=8022)
