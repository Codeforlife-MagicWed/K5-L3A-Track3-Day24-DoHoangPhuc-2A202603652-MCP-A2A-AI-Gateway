"""Observing wrappers around ResilientGateway and TraceWriter for AG-UI streaming.

Allows streaming live MCP tool calls and trace steps without modifying ``solve_case()``.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any

from ag_ui.core import (
    BaseEvent,
    StateDeltaEvent,
    StepFinishedEvent,
    StepStartedEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)

from student_agent.resilience import ToolOutcome
from student_agent.trace import TraceWriter


def _safe_args(case_id: str, arguments: dict[str, Any]) -> str:
    safe: dict[str, Any] = {"case_id": case_id}
    for k, v in arguments.items():
        if k in ("order_id", "seller_id", "product_id", "topic", "customer_id"):
            safe[k] = str(v)
    return json.dumps(safe, ensure_ascii=False)


def _summarize_evidence(evidence: dict[str, Any]) -> str:
    data = evidence.get("data") if isinstance(evidence, dict) else {}
    summary = {
        "evidence_ref": evidence.get("evidence_ref"),
        "domain": evidence.get("domain"),
        "found": data.get("found", True) if isinstance(data, dict) else True,
    }
    return json.dumps(summary, ensure_ascii=False)


class ObservingGateway:
    """Drop-in wrapper around ResilientGateway that emits AG-UI TOOL_CALL_* events."""

    def __init__(self, inner: Any, queue: asyncio.Queue[BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tc_id = f"tc_{secrets.token_hex(6)}"
        msg_id = f"tcm_{secrets.token_hex(6)}"
        await self._queue.put(
            ToolCallStartEvent(tool_call_id=tc_id, tool_call_name=tool_name)
        )
        await self._queue.put(
            ToolCallArgsEvent(tool_call_id=tc_id, delta=_safe_args(case_id, arguments))
        )
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except Exception as exc:
            await self._queue.put(ToolCallEndEvent(tool_call_id=tc_id))
            await self._queue.put(
                ToolCallResultEvent(
                    message_id=msg_id,
                    tool_call_id=tc_id,
                    content=json.dumps({"error": type(exc).__name__}),
                    role="tool",
                )
            )
            raise

        await self._queue.put(ToolCallEndEvent(tool_call_id=tc_id))
        await self._queue.put(
            ToolCallResultEvent(
                message_id=msg_id,
                tool_call_id=tc_id,
                content=_summarize_evidence(evidence),
                role="tool",
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        tc_id = f"tc_{secrets.token_hex(6)}"
        msg_id = f"tcm_{secrets.token_hex(6)}"
        await self._queue.put(
            ToolCallStartEvent(tool_call_id=tc_id, tool_call_name=tool_name)
        )
        await self._queue.put(
            ToolCallArgsEvent(tool_call_id=tc_id, delta=_safe_args(case_id, arguments))
        )
        outcome: ToolOutcome = await self._inner.try_call(
            tool_name, case_id=case_id, **arguments
        )
        await self._queue.put(ToolCallEndEvent(tool_call_id=tc_id))
        content = (
            _summarize_evidence(outcome.evidence)
            if outcome.ok and outcome.evidence is not None
            else json.dumps({"ok": False, "kind": outcome.kind})
        )
        await self._queue.put(
            ToolCallResultEvent(
                message_id=msg_id, tool_call_id=tc_id, content=content, role="tool"
            )
        )
        return outcome


class ObservingTrace:
    """Drop-in wrapper around TraceWriter that emits AG-UI STEP_* and STATE_DELTA events."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue
        self._open_steps: list[str] = []

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        safe_event = {
            "event_type": event.get("event_type"),
            "actor": event.get("actor"),
            "target": event.get("target"),
            "decision_code": event.get("decision_code"),
            "tool_name": event.get("tool_name"),
            "evidence_refs": event.get("evidence_refs", []),
            "occurred_at": event.get("occurred_at"),
        }

        ev_type = event.get("event_type")
        if ev_type == "task_assigned" and event.get("target"):
            step_name = str(event["target"])
            self._open_steps.append(step_name)
            self._queue.put_nowait(StepStartedEvent(step_name=step_name))

        self._queue.put_nowait(
            StateDeltaEvent(
                delta=[{"op": "add", "path": "/timeline/-", "value": safe_event}]
            )
        )

        if ev_type == "handoff" and event.get("actor"):
            actor = str(event["actor"])
            if actor in self._open_steps:
                self._open_steps.remove(actor)
                self._queue.put_nowait(StepFinishedEvent(step_name=actor))

        return event

    def close_open_steps(self) -> None:
        while self._open_steps:
            step_name = self._open_steps.pop()
            self._queue.put_nowait(StepFinishedEvent(step_name=step_name))
