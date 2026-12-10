"""A minimal MCP Apps host for local demos of the case-review UI.

It plays the host role of the ext-apps protocol: loads `ui://case-review/review.html` through
`resources/read`, renders it in a sandboxed iframe, answers `ui/initialize`, pushes
`tool-input` / `tool-result`, and forwards the view's `tools/call` to the MCP server, which it
reaches through an in-process MCP client (the same protocol a remote host would speak).

    python -m advanced.case_review.devhost          # http://127.0.0.1:8003
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import uvicorn
from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import REPO_ROOT, UI_URI, ReviewStore, build_server

HOST_HTML = Path(__file__).with_name("host.html")


def create_app(store: ReviewStore) -> Starlette:
    server = build_server(store)

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML.read_text(encoding="utf-8"))

    async def ui(_: Request) -> JSONResponse:
        async with Client(server) as client:
            result = await client.read_resource(UI_URI)
            tools = (await client.list_tools()).tools
        content = result.contents[0]
        visibility = {t.name: (t.meta or {}).get("ui", {}).get("visibility", ["model", "app"])
                      for t in tools}
        return JSONResponse({"uri": UI_URI, "mimeType": content.mime_type,
                             "html": content.text, "visibility": visibility})

    async def call(request: Request) -> JSONResponse:
        body: dict[str, Any] = await request.json()
        async with Client(server) as client:
            result = await client.call_tool(body["name"], body.get("arguments") or {})
        return JSONResponse(result.model_dump(mode="json", by_alias=True, exclude_none=True))

    return Starlette(routes=[Route("/", index), Route("/api/ui", ui),
                             Route("/api/call", call, methods=["POST"])])


def main() -> None:
    parser = argparse.ArgumentParser(description="local MCP Apps host for case-review")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--port", type=int, default=8003)
    args = parser.parse_args()
    print(f"case-review dev host: http://127.0.0.1:{args.port}")
    uvicorn.run(create_app(ReviewStore(Path(args.root))), host="127.0.0.1", port=args.port,
                log_level="warning")


if __name__ == "__main__":
    main()
