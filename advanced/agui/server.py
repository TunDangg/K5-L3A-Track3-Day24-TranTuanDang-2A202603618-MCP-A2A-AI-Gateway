"""HTTP side of the AG-UI demo: POST /agui streams Server-Sent Events.

    day24 mock-server --fault-rate 0.05          # terminal 1 (Evidence Gateway)
    python -m advanced.agui.server               # terminal 2 -> http://127.0.0.1:8004
"""

from __future__ import annotations

import argparse
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from ag_ui.core import RunAgentInput
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway

from .agent import AguiAgent

REPO_ROOT = Path(__file__).resolve().parents[2]
INDEX_HTML = Path(__file__).with_name("index.html")


def real_source_factory(root: Path):
    """A fresh MCP connection to the Evidence Gateway per investigation."""
    settings = Settings.load(root)
    contracts = Contracts(root / "contracts" / "schemas")
    return lambda: connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts)


def create_app(agent: AguiAgent) -> Starlette:
    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))

    async def cases(_: Request) -> JSONResponse:
        return JSONResponse({"cases": agent.list_case_ids()})

    async def agui(request: Request) -> StreamingResponse:
        run = RunAgentInput.model_validate(await request.json())
        encoder = EventEncoder(accept=request.headers.get("accept"))

        async def stream() -> AsyncIterator[str]:
            # If the browser disconnects, Starlette closes this generator; AguiAgent's
            # finally-block then cancels the running investigation.
            async for event in agent.run(run):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache"})

    return Starlette(routes=[Route("/", index), Route("/api/cases", cases),
                             Route("/agui", agui, methods=["POST"])])


def main() -> None:
    parser = argparse.ArgumentParser(description="AG-UI demo for solve_case")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--port", type=int, default=8004)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    agent = AguiAgent(root, real_source_factory(root))
    print(f"AG-UI demo: http://127.0.0.1:{args.port}  (trace -> {agent.trace_path})")
    uvicorn.run(create_app(agent), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
