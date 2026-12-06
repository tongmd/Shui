"""Exercise Shui's Antigravity ACP adapter without a model or network."""

import asyncio
import json
import sys

import pytest

from shui.agents import AgentError, RunRequest, provider_status, run_agent

FAKE_ACP = """
import json, os, sys
from pathlib import Path

capture = Path(os.environ["ACP_CAPTURE"])
mode = os.environ.get("ACP_TEST_MODE", "")
session_id = "agy-session-123"

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

assert sys.argv[1:] == ["--sandbox", "--dangerously-skip-permissions", "acp"]
for line in sys.stdin:
    request = json.loads(line)
    with capture.open("a") as log:
        log.write(line)
    method = request["method"]
    params = request["params"]
    result = {}
    if method == "initialize":
        assert params["clientCapabilities"] == {}
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    elif method == "session/new":
        result = {"sessionId": session_id}
    elif method == "session/load":
        assert params["sessionId"] == session_id
        if mode == "resume_error":
            send({"id": request["id"], "error": {"code": -1, "message": "private detail"}})
            continue
        send({"method": "session/update", "params": {"sessionId": session_id,
              "update": {"sessionUpdate": "agent_message_chunk",
                         "content": {"type": "text", "text": "Prior answer"}}}})
    elif method == "session/set_model":
        assert params == {"sessionId": session_id, "modelId": "fixture/model"}
    elif method == "session/prompt":
        assert params["sessionId"] == session_id
        assert params["prompt"] == [{"type": "text", "text": "Current question"}]
        assert capture.with_suffix(".bound").read_text() == session_id
        if mode == "approval":
            send({"id": 999, "method": "session/request_permission", "params": {}})
            continue
        send({"method": "session/update", "params": {"sessionId": session_id,
              "update": {"sessionUpdate": "agent_message_chunk",
                         "content": {"type": "text", "text": "Current answer"}}}})
        result = {"stopReason": "end_turn"}
    else:
        raise RuntimeError(method)
    send({"id": request["id"], "result": result})
"""


@pytest.fixture
def acp(tmp_path, monkeypatch):
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n{FAKE_ACP}")
    binary.chmod(0o700)
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("SHUI_ANTIGRAVITY_BIN", str(binary))
    monkeypatch.setenv("SHUI_PROXY_URL", "http://localhost:7890")
    monkeypatch.setenv("SHUI_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("ACP_CAPTURE", str(capture))
    return capture


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_antigravity_binds_before_prompt_and_resumes_exact_session(tmp_path, acp, existing):
    events = []

    async def emit(kind, data):
        events.append((kind, data))
        if kind == "session":
            acp.with_suffix(".bound").write_text(data["session_id"])

    result = await run_agent(
        RunRequest(
            "antigravity",
            tmp_path,
            "Current question",
            session_id="agy-session-123" if existing else None,
            model="fixture/model",
        ),
        emit,
        asyncio.Event(),
    )
    methods = [json.loads(line)["method"] for line in acp.read_text().splitlines()]
    assert methods == [
        "initialize", "session/load" if existing else "session/new",
        "session/set_model", "session/prompt",
    ]
    assert result.session_id == "agy-session-123"
    assert result.status == "complete"
    assert result.text == "Current answer"
    assert next(kind for kind, _ in events if kind in {"session", "delta"}) == "session"
    assert {"id": "antigravity", "name": "Antigravity", "installed": True} in provider_status()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "read_only", "expected", "methods"),
    [
        ("resume_error", False, "rejected session/load", ["initialize", "session/load"]),
        ("approval", False, "unsupported client action", ["initialize", "session/load", "session/prompt"]),
        ("", True, "read-only assistance", []),
    ],
)
async def test_antigravity_fails_closed(tmp_path, acp, monkeypatch, mode, read_only, expected, methods):
    monkeypatch.setenv("ACP_TEST_MODE", mode)

    async def emit(kind, data):
        if kind == "session":
            acp.with_suffix(".bound").write_text(data["session_id"])

    with pytest.raises(AgentError, match=expected):
        await run_agent(
            RunRequest(
                "antigravity", tmp_path, "Current question",
                session_id="agy-session-123", read_only=read_only,
            ),
            emit,
            asyncio.Event(),
        )
    actual = [json.loads(line)["method"] for line in acp.read_text().splitlines()] if acp.exists() else []
    assert actual == methods
