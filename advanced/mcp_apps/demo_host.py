"""Local MCP Apps host for visually demoing `case-review` in any browser.

Serves an interactive host page that renders `ui://case-review/review.html` inside a
sandboxed iframe and bridges JSON-RPC `postMessage` calls to the in-process MCP server.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import uvicorn
from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from advanced.mcp_apps.server import REVIEW_URI, build_case_review_server

HOST_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <title>MCP Apps Host · Case Review Demo</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; background: #0f172a; color: #f8fafc; }
    .topbar { display: flex; gap: 12px; align-items: center; padding: 14px 20px; background: #1e293b; border-bottom: 1px solid #334155; flex-wrap: wrap; }
    .topbar h1 { font-size: 1.05rem; margin: 0; margin-right: auto; }
    select, button { padding: 7px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 0.9rem; }
    button { background: #2563eb; border-color: #2563eb; font-weight: 700; cursor: pointer; }
    .shell { max-width: 1020px; margin: 20px auto; padding: 0 16px; }
    iframe { width: 100%; min-height: 680px; border: 1px solid #334155; border-radius: 14px; background: #fff; }
  </style>
</head>
<body>
  <div class="topbar">
    <h1>MCP Apps Host · case-review (ui://case-review/review.html)</h1>
    <select id="caseSelect"></select>
    <button id="loadBtn">Review Case</button>
  </div>
  <div class="shell">
    <iframe id="appFrame" sandbox="allow-scripts" src="/app-resource"></iframe>
  </div>
  <script>
    const frame = document.getElementById("appFrame");
    const sel = document.getElementById("caseSelect");
    let appReady = false;

    async function loadCaseList() {
      const res = await fetch("/api/cases");
      const data = await res.json();
      (data.cases || []).forEach(c => {
        const opt = document.createElement("option");
        opt.value = c.case_id;
        opt.textContent = c.case_id + " · " + c.primary_issue + (c.has_conflicts ? " [CONFLICT]" : "");
        sel.appendChild(opt);
      });
      if (sel.options.length > 0) {
        sel.value = "L3A_MOCK_021";
        if (appReady) openCase(sel.value);
      }
    }

    async function openCase(caseId) {
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-input",
        params: { arguments: { case_id: caseId } },
      }, "*");
      const res = await fetch("/api/call", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: "review_case", arguments: { case_id: caseId } }),
      });
      const result = await res.json();
      frame.contentWindow.postMessage({
        jsonrpc: "2.0",
        method: "ui/notifications/tool-result",
        params: result,
      }, "*");
    }

    window.addEventListener("message", async (event) => {
      if (event.source !== frame.contentWindow) return;
      const msg = event.data;
      if (!msg || typeof msg !== "object") return;

      if (msg.method === "ui/initialize") {
        frame.contentWindow.postMessage({
          jsonrpc: "2.0",
          id: msg.id,
          result: { protocolVersion: "2026-01-26", hostCapabilities: {} },
        }, "*");
      } else if (msg.method === "ui/notifications/initialized") {
        appReady = true;
        if (sel.value) openCase(sel.value);
      } else if (msg.method === "ui/notifications/size-changed") {
        if (msg.params && msg.params.height) {
          frame.style.height = Math.max(640, msg.params.height) + "px";
        }
      } else if (msg.method === "tools/call") {
        const res = await fetch("/api/call", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(msg.params),
        });
        const result = await res.json();
        frame.contentWindow.postMessage({
          jsonrpc: "2.0",
          id: msg.id,
          result,
        }, "*");
      }
    });

    document.getElementById("loadBtn").addEventListener("click", () => {
      if (sel.value) openCase(sel.value);
    });
    loadCaseList();
  </script>
</body>
</html>
"""


def build_demo_app(root: Path | None = None) -> Starlette:
    mcp_server = build_case_review_server(root)

    async def index(_request: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML)

    async def app_resource(_request: Request) -> HTMLResponse:
        async with Client(mcp_server) as client:
            res = await client.read_resource(REVIEW_URI)
            html = res.contents[0].text  # type: ignore[union-attr]
            return HTMLResponse(html)

    async def api_cases(_request: Request) -> JSONResponse:
        async with Client(mcp_server) as client:
            res = await client.call_tool("list_cases", {})
            data = res.structured_content or json.loads(res.content[0].text)  # type: ignore[union-attr]
            return JSONResponse(data)

    async def api_call(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        name = str(body["name"])
        arguments = body.get("arguments") or {}
        async with Client(mcp_server) as client:
            res = await client.call_tool(name, arguments)
            return JSONResponse(
                {
                    "content": [c.model_dump() for c in res.content],
                    "structuredContent": res.structured_content,
                    "isError": bool(res.is_error),
                }
            )

    return Starlette(
        routes=[
            Route("/", index),
            Route("/app-resource", app_resource),
            Route("/api/cases", api_cases),
            Route("/api/call", api_call, methods=["POST"]),
        ]
    )


if __name__ == "__main__":
    uvicorn.run(build_demo_app(), host="127.0.0.1", port=8021)
