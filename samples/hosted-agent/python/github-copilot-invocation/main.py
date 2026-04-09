# Copyright (c) Microsoft. All rights reserved.

"""Getting-started: GitHub Copilot SDK with the Foundry invocations protocol."""

import asyncio
import json
import logging
import os
import pathlib
import sys
import uuid

from dotenv import load_dotenv
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from azure.ai.agentserver.invocations import InvocationAgentServerHost
from copilot import CopilotClient, SubprocessConfig
from copilot.session import PermissionHandler
from copilot.generated.session_events import SessionEventType

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

load_dotenv()

_openapi_spec = json.loads(
    (pathlib.Path(__file__).parent / "openapi.json").read_text(encoding="utf-8")
)

app = InvocationAgentServerHost(openapi_spec=_openapi_spec)

_client: CopilotClient | None = None
_lock = asyncio.Lock()
_sessions: dict = {}
_skills_dir = str(pathlib.Path(__file__).parent / "skills")


async def _get_client() -> CopilotClient:
    """Return the shared CopilotClient, starting it lazily on first call."""
    global _client
    if _client is not None:
        return _client
    async with _lock:
        if _client is None:
            _client = CopilotClient(
                SubprocessConfig(github_token=os.environ["GITHUB_TOKEN"]),
                auto_start=False,
            )
            await _client.start()
    return _client


async def _get_session(session_id: str):
    """Resume an existing session or create a new one for the given ID."""
    if session_id in _sessions:
        return _sessions[session_id]

    client = await _get_client()
    async with _lock:
        if session_id in _sessions:
            return _sessions[session_id]
        try:
            session = await client.resume_session(
                session_id,
                on_permission_request=PermissionHandler.approve_all,
                streaming=True,
                skill_directories=[_skills_dir],
            )
            logger.info("Resumed session: %s", session_id)
        except Exception:
            session = await client.create_session(
                session_id=session_id,
                on_permission_request=PermissionHandler.approve_all,
                streaming=True,
                skill_directories=[_skills_dir],
            )
            logger.info("Created session: %s", session_id)
        _sessions[session_id] = session
    return session


async def _stream_response(invocation_id: str, session_id: str, input_text: str):
    """Forward Copilot SDK session events as SSE."""
    session = await _get_session(session_id)
    queue: asyncio.Queue = asyncio.Queue()

    def on_event(event):
        if event.type == SessionEventType.SESSION_IDLE:
            queue.put_nowait(None)
        elif event.type == SessionEventType.SESSION_ERROR:
            queue.put_nowait(RuntimeError(
                getattr(event.data, "message", "error")))
        else:
            queue.put_nowait(event)

    unsubscribe = session.on(on_event)
    try:
        await session.send(input_text)
        while True:
            item = await queue.get()
            if item is None:
                break
            if isinstance(item, Exception):
                yield f"data: {json.dumps({'type': 'error', 'message': str(item)})}\n\n".encode()
                break
            yield f"data: {json.dumps(item.to_dict())}\n\n".encode()

        yield f"event: done\ndata: {json.dumps({'invocation_id': invocation_id, 'session_id': session_id})}\n\n".encode()
    finally:
        unsubscribe()


@app.invoke_handler
async def handle_invoke(request: Request) -> Response:
    data = await request.json()
    input_text = data.get("input", "")
    if not input_text:
        return Response(
            content=json.dumps({"error": "Missing 'input' field"}),
            status_code=400,
            media_type="application/json",
        )

    # Session ID resolution: query param → env var → generate
    session_id = (
        request.query_params.get("agent_session_id")
        or os.environ.get("FOUNDRY_AGENT_SESSION_ID")
        or str(uuid.uuid4())
    )

    return StreamingResponse(
        _stream_response(request.state.invocation_id, session_id, input_text),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


if __name__ == "__main__":
    if not os.environ.get("GITHUB_TOKEN"):
        sys.exit(
            "Error: GITHUB_TOKEN env var is required (fine-grained PAT with Copilot Requests read)")
    app.run()
