from __future__ import annotations

import json
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from kentc_agent import acp, cli
from kentc_agent.adapters import codex
from kentc_agent.adapters.llm import ModelInfo, Reply
from kentc_agent.config import Settings

from .conftest import FakeLLM, call


def _exercise(client_script):
    server, client = socket.socketpair()
    client.settimeout(5)

    def client_side():
        with client, client.makefile("rb") as source:
            def send(**message):
                client.sendall((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())

            def receive():
                return json.loads(source.readline())

            def until(predicate):
                messages = []
                while True:
                    msg = receive()
                    messages.append(msg)
                    if predicate(msg):
                        return messages

            return client_script(send, until)

    with server, server.makefile("w", encoding="utf-8") as out, ThreadPoolExecutor(1) as worker:
        result = worker.submit(client_side)
        acp._Server(cli.parser().parse_args(["--acp"]), out).run(server.makefile("rb"))
        return result.result()


def _request(send, until, number, method, **params):
    send(id=number, method=method, params=params)
    return until(lambda msg: msg.get("id") == number)


def _setup(send, until, cwd):
    response = _request(send, until, 1, "initialize", protocolVersion=1)[-1]["result"]
    assert response["agentCapabilities"] == {"loadSession": True, "promptCapabilities": {"image": True}}
    return _request(send, until, 2, "session/new", cwd=str(cwd), mcpServers=[])[-1]["result"]


def _models(monkeypatch, workspace, subscription=None):
    monkeypatch.setattr(cli, "load_settings", lambda *_: Settings(trace=False))
    monkeypatch.setattr(cli, "create_llm", lambda s: subscription if s.provider == "chatgpt" else workspace)
    discovered = [] if subscription is None else [ModelInfo("subscription", 65_536, True)]
    monkeypatch.setattr(codex, "codex_models", lambda: discovered)


def _updates(messages):
    return [msg["params"]["update"] for msg in messages if msg.get("method") == "session/update"]


def test_acp_requests_permission_before_each_mutating_tool(tmp_path, monkeypatch):
    result = tmp_path / "report.txt"
    bash_file = tmp_path / "shell.txt"
    reply = Reply(tool_calls=[
        call("write", '{"path":"report.txt","content":"original"}', "write"),
        call("edit", '{"path":"report.txt","old_text":"original","new_text":"changed"}', "edit"),
        call("bash", '{"command":"printf permitted > shell.txt"}', "bash"),
    ])
    responses = iter([reply, Reply(content="Done", finish="stop")])
    _models(monkeypatch, FakeLLM(lambda *_: next(responses), window=65_536))

    def client(send, until):
        sid = _setup(send, until, tmp_path)["sessionId"]
        send(id=3, method="session/prompt", params={"sessionId": sid, "prompt": [acp._text("Take action")]})

        def check(msg):
            return msg.get("method") == "session/request_permission"

        for tool, decision in (("write", "allow-once"), ("edit", "reject-once"), ("bash", "unknown")):
            pending = until(check)
            request = pending[-1]
            target = request["params"]["toolCall"]
            assert target["name"] == tool
            statuses = [u["status"] for u in _updates(pending) if u.get("toolCallId") == target["toolCallId"]]
            assert statuses == ["pending"]
            if tool == "write":
                assert target["locations"] == [{"path": str(result.resolve())}]
                assert not result.exists()
            else:
                assert result.read_text() == "original"
            assert not bash_file.exists()
            send(id=request["id"], result={"outcome": {"outcome": "selected", "optionId": decision}})
        updates = until(lambda msg: msg.get("id") == 3)
        assert updates[-1]["result"] == {"stopReason": "end_turn"}
        assert any(u.get("sessionUpdate") == "agent_message_chunk" for u in _updates(updates))
        assert result.read_text() == "original"
        assert not bash_file.exists()

    _exercise(client)


def test_acp_cancels_permission_model_and_running_shell_then_reuses_session(tmp_path, monkeypatch):
    started, finished_wait = Event(), Event()

    def silent():
        started.set()
        time.sleep(2)
        finished_wait.set()
        return Reply(content="too late", finish="stop")

    responses = iter([
        lambda: Reply(tool_calls=[call("write", '{"path":"bad.txt","content":"bad"}')]),
        silent,
        lambda: Reply(tool_calls=[call("bash", json.dumps({"command": 'echo $$ > shell.pid; exec sleep 5'}))]),
        lambda: Reply(content="ready again", finish="stop"),
    ])
    _models(monkeypatch, FakeLLM(lambda *_: next(responses)(), window=65_536))

    def client(send, until):
        sid = _setup(send, until, tmp_path)["sessionId"]
        for number in (3, 4):
            params = {"sessionId": sid, "prompt": [acp._text(f"Prompt {number}")]}
            send(id=number, method="session/prompt", params=params)
            if number == 3:
                permission = until(lambda msg: msg.get("method") == "session/request_permission")[-1]
            else:
                assert started.wait(2)
            send(method="session/cancel", params={"sessionId": sid})
            if number == 3:
                send(id=permission["id"], result={"outcome": {"outcome": "cancelled"}})
            assert until(lambda msg: msg.get("id") == number)[-1]["result"] == {"stopReason": "cancelled"}
        send(id=5, method="session/prompt", params={"sessionId": sid, "prompt": [acp._text("Run shell")]})
        permission = until(lambda msg: msg.get("method") == "session/request_permission")[-1]
        send(id=permission["id"], result={"outcome": {"outcome": "selected", "optionId": "allow-once"}})
        pid_file = tmp_path / "shell.pid"
        deadline = time.monotonic() + 3
        while not pid_file.exists() or not pid_file.stat().st_size:
            assert time.monotonic() < deadline, "approved shell did not start"
            time.sleep(0.01)
        send(method="session/cancel", params={"sessionId": sid})
        assert until(lambda msg: msg.get("id") == 5)[-1]["result"] == {"stopReason": "cancelled"}
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        reply = _request(send, until, 6, "session/prompt", sessionId=sid, prompt=[acp._text("Resume")])
        assert reply[-1]["result"] == {"stopReason": "end_turn"}
        assert not finished_wait.is_set()
        assert not (tmp_path / "bad.txt").exists()

    _exercise(client)


def test_acp_paseo_model_selector_and_image_history_round_trip(tmp_path, monkeypatch):
    class OfflineWorkspace(FakeLLM):
        def info(self, **_):
            raise AssertionError("workspace endpoint should not be probed during discovery or selection")

    class StreamingSubscription(FakeLLM):
        def chat(self, *args, on_delta=None, **kwargs):
            reply = super().chat(*args, **kwargs)
            on_delta("reasoning", reply.reasoning)
            on_delta("content", "Image ")
            on_delta("content", "received")
            return reply

    subscription = StreamingSubscription(lambda *_: Reply(content="Image received", reasoning="Thinking",
                                                            finish="stop"), window=65_536)
    _models(monkeypatch, OfflineWorkspace(), subscription)
    image = {"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="}

    def create(send, until):
        session = _setup(send, until, tmp_path)
        sid = session["sessionId"]
        model = session["configOptions"][0]
        assert model["category"] == "model" and model["currentValue"] == "workspace-default"
        assert [choice["value"] for choice in model["options"]] == ["workspace-default", "chatgpt/subscription"]
        selected = _request(send, until, 3, "session/set_config_option", sessionId=sid, configId="model",
                            value="chatgpt/subscription")
        assert selected[-1]["result"]["configOptions"][0]["currentValue"] == "chatgpt/subscription"
        prompt = _request(send, until, 4, "session/prompt", sessionId=sid, prompt=[acp._text("Look"), image])
        assert prompt[-1]["result"] == {"stopReason": "end_turn"}
        visible = [u["content"]["text"] for u in _updates(prompt) if "content" in u]
        assert visible == ["Thinking", "Image ", "received"]
        return sid

    sid = _exercise(create)
    parts = next(m["content"] for m in subscription.requests[0]["messages"] if isinstance(m["content"], list))
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,iVBORw0KGgo="

    def load(send, until):
        _request(send, until, 1, "initialize", protocolVersion=1)
        malformed = _request(send, until, 2, "session/load", cwd=str(tmp_path), sessionId="../../escape")
        assert malformed[-1]["error"]["code"] == -32602
        loaded = _request(send, until, 3, "session/load", cwd=str(tmp_path), sessionId=sid, mcpServers=[])
        assert loaded[-1]["result"]["configOptions"][0]["currentValue"] == "chatgpt/subscription"
        assert [u["content"] for u in _updates(loaded)] == [
            acp._text("Look"), image, acp._text("Thinking"), acp._text("Image received"),
        ]
        switched = _request(send, until, 4, "session/set_model", sessionId=sid, modelId="workspace-default")
        assert switched[-1]["result"] == {}

    _exercise(load)
