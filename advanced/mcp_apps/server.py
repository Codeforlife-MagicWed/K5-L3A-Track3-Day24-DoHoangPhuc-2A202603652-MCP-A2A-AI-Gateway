"""Bonus 1 · MCP Apps server (`case-review`) for human-in-the-loop case review.

Read-only over ``outputs/`` and ``traces/``; writes operator flags only to ``review/flags.jsonl``.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

REVIEW_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
REVIEW_HTML = (Path(__file__).with_name("review.html")).read_text(encoding="utf-8")


def _validate_case_id(case_id: str) -> str:
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ValueError(f"Invalid case_id: {case_id!r}")
    return case_id


def _validate_reason_code(reason_code: str) -> str:
    if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ValueError(
            f"Invalid reason_code: {reason_code!r} (must match ^[A-Z][A-Z0-9_]{{2,79}}$)"
        )
    return reason_code


def _load_trace_events(traces_dir: Path, case_id: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not traces_dir.is_dir():
        return events
    for path in sorted(traces_dir.glob("*.jsonl")):
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                item = json.loads(text)
                if item.get("case_id") == case_id:
                    events.append(item)
    return events


def _read_flags(flags_path: Path) -> list[dict[str, Any]]:
    if not flags_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with flags_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if text:
                records.append(json.loads(text))
    return records


def build_case_review_server(root: Path | None = None) -> MCPServer:
    """Create a read-only `case-review` MCP Apps server rooted at ``root``."""
    repo_root = (root or Path.cwd()).resolve()
    outputs_dir = repo_root / "outputs"
    traces_dir = repo_root / "traces"
    flags_path = repo_root / "review" / "flags.jsonl"

    apps = Apps()
    apps.add_html_resource(
        REVIEW_URI,
        REVIEW_HTML,
        name="case-review-ui",
        title="Case Review UI",
        description="Interactive case inspection and flagging interface for Day 24 outputs.",
    )

    @apps.tool(
        resource_uri=REVIEW_URI,
        description="Inspect a solved case output, trace timeline, and evidence linkage.",
    )
    def review_case(case_id: str) -> CallToolResult:
        cid = _validate_case_id(case_id)
        out_path = outputs_dir / f"{cid}.json"
        if not out_path.is_file():
            raise ValueError(f"Output not found for case_id: {cid}")

        output = json.loads(out_path.read_text(encoding="utf-8"))
        trace_events = _load_trace_events(traces_dir, cid)

        consumed_map: dict[str, list[str]] = {}
        timeline: list[dict[str, Any]] = []
        for ev in trace_events:
            timeline.append(
                {
                    "occurred_at": ev.get("occurred_at"),
                    "actor": ev.get("actor"),
                    "event_type": ev.get("event_type"),
                    "decision_code": ev.get("decision_code"),
                    "tool_name": ev.get("tool_name"),
                }
            )
            if ev.get("event_type") == "tool_result_consumed":
                actor = str(ev.get("actor") or "unknown")
                for ref in ev.get("evidence_refs") or []:
                    consumed_map.setdefault(str(ref), [])
                    if actor not in consumed_map[str(ref)]:
                        consumed_map[str(ref)].append(actor)

        evidence_entries: list[dict[str, Any]] = []
        unlinked: list[str] = []
        for ref in output.get("evidence_refs") or []:
            actors = consumed_map.get(ref, [])
            linked = len(actors) > 0
            if not linked:
                unlinked.append(ref)
            evidence_entries.append(
                {
                    "evidence_ref": ref,
                    "linked": linked,
                    "consumed_by": actors,
                    "status": "linked" if linked else "không liên kết",
                }
            )

        case_flags = [f for f in _read_flags(flags_path) if f.get("case_id") == cid]
        assessment = output.get("assessment", {})
        fin = output.get("financial_resolution", {})
        rca = output.get("root_cause_analysis", {})

        structured: dict[str, Any] = {
            "case_id": cid,
            "assessment": assessment,
            "financial_resolution": fin,
            "responsible_parties": rca.get("responsible_parties", []),
            "data_conflicts": output.get("data_conflicts", []),
            "resolution_actions": output.get("resolution_actions", []),
            "timeline": timeline,
            "evidence_refs": evidence_entries,
            "unlinked_evidence_refs": unlinked,
            "flags": case_flags,
        }

        summary = (
            f"Case {cid}: {assessment.get('primary_issue')} "
            f"({assessment.get('case_status')}, confidence={assessment.get('confidence')}), "
            f"refund={fin.get('recommended_refund_brl', 0.0)} BRL, "
            f"evidence_refs={len(evidence_entries)} (unlinked={len(unlinked)}), "
            f"timeline_events={len(timeline)}."
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structured_content=structured,
        )

    @apps.tool(
        resource_uri=REVIEW_URI,
        visibility=["app"],
        description="Flag a case for human review (idempotent, app-only).",
    )
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        cid = _validate_case_id(case_id)
        reason = _validate_reason_code(reason_code)
        out_path = outputs_dir / f"{cid}.json"
        if not out_path.is_file():
            raise ValueError(f"Output not found for case_id: {cid}")

        existing = _read_flags(flags_path)
        for rec in existing:
            if rec.get("case_id") == cid and rec.get("reason_code") == reason:
                payload = {
                    "case_id": cid,
                    "reason_code": reason,
                    "already_flagged": True,
                    "flagged_at": rec.get("flagged_at"),
                }
                return CallToolResult(
                    content=[TextContent(type="text", text=f"Already flagged: {cid} ({reason})")],
                    structured_content=payload,
                )

        record = {
            "case_id": cid,
            "reason_code": reason,
            "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        flags_path.parent.mkdir(parents=True, exist_ok=True)
        with flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

        payload = {**record, "already_flagged": False}
        return CallToolResult(
            content=[TextContent(type="text", text=f"Flagged: {cid} ({reason})")],
            structured_content=payload,
        )

    server = MCPServer("case-review", extensions=[apps])

    @server.tool(description="List available solved cases in outputs/ with brief assessment.")
    def list_cases() -> dict[str, Any]:
        cases: list[dict[str, Any]] = []
        if outputs_dir.is_dir():
            for path in sorted(outputs_dir.glob("*.json")):
                cid = path.stem
                if not CASE_ID_PATTERN.fullmatch(cid):
                    continue
                data = json.loads(path.read_text(encoding="utf-8"))
                ass = data.get("assessment", {})
                fin = data.get("financial_resolution", {})
                cases.append(
                    {
                        "case_id": cid,
                        "primary_issue": ass.get("primary_issue"),
                        "case_status": ass.get("case_status"),
                        "confidence": ass.get("confidence"),
                        "recommended_refund_brl": fin.get("recommended_refund_brl", 0.0),
                        "has_conflicts": bool(data.get("data_conflicts")),
                    }
                )
        return {"count": len(cases), "cases": cases}

    @server.tool(description="List all flagged cases recorded in review/flags.jsonl.")
    def list_flagged() -> dict[str, Any]:
        flags = _read_flags(flags_path)
        return {"count": len(flags), "flags": flags}

    return server


def main() -> None:
    server = build_case_review_server()
    server.run(transport="streamable-http")


if __name__ == "__main__":
    main()
