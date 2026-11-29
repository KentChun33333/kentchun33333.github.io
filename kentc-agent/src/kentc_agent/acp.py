"""ACP v1 stdio transport. kentc-agent owns the agent loop and conversation journal."""
from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import re
import signal
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from queue import SimpleQueue
from tempfile import NamedTemporaryFile
from threading import Condition, Thread
from typing import Any, BinaryIO, TextIO, cast
from uuid import uuid4

from . import __version__, cli
from .adapters.llm import LLMError, ModelInfo, Reply
from .adapters.session import Session
from .agent import Agent
from .config import STATE_DIR, Settings
from .errors import Aborted
from .ports import Events, LLM

_DEFAULT = "workspace-default"
_CHATGPT = "chatgpt/"
_SESSION_ID = re.compile(r"acp-[0-9a-f]{32}")
_IMAGES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_TOOL_KIND = {"bash": "execute", "write": "edit", "edit": "edit", "read": "read", "web_search": "search"}
_MUTATORS = {"bash", "write", "edit"}
_BASH_FAILURE = re.compile(r"\[(?:exit code -?[1-9]\d*|timed out[^\]]*)(?:, no output)?\]\Z")


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class _Denied(Exception):
    """A valid tool call that cannot be authorized, reported as a tool error."""


def _string(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise _RpcError(-32602, f"{key} must be a nonempty string")
    return value


def _text(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def _prompt(blocks: Any) -> str | list[dict[str, Any]]:
    if not isinstance(blocks, list) or not blocks:
        raise _RpcError(-32602, "prompt must be a nonempty array of content blocks")
    parts = []
    has_image = False
    for block in blocks:
        if not isinstance(block, dict):
            raise _RpcError(-32602, "invalid prompt content block")
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            parts.append(_text(block["text"]))
        elif kind == "resource_link":
            # A link is a reference, not authorization to fetch it or open a local path.
            parts.append(_text(f"{_string(block, 'name')}: {_string(block, 'uri')}"))
        elif kind == "image":
            mime, data = _string(block, "mimeType"), _string(block, "data")
            try:
                valid = mime in _IMAGES and bool(base64.b64decode(data, validate=True))
            except ValueError:
                valid = False
            if not valid:
                raise _RpcError(-32602, "image must contain base64-encoded PNG, JPEG, GIF, or WebP data")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
            has_image = True
        else:
            raise _RpcError(-32602, "unsupported or malformed prompt content block")
    return parts if has_image else "\n\n".join(part["text"] for part in parts)


def _history_content(content: Any) -> Iterator[dict[str, str]]:
    if isinstance(content, str):
        if content:
            yield _text(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                raise ValueError("invalid journal content block")
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                yield _text(part["text"])
            elif part.get("type") == "image_url":
                header, _, data = part["image_url"]["url"].partition(",")
                mime = header.removeprefix("data:").removesuffix(";base64")
                if header == f"data:{mime};base64" and mime in _IMAGES and data:
                    yield {"type": "image", "mimeType": mime, "data": data}
                else:
                    yield _text("[image]")


def _journal_path(cwd: Path, sid: str) -> Path:
    # Keep these normal Session journals out of the CLI's --continue file scan.
    path = cwd / STATE_DIR / "sessions" / "acp" / f"{sid}.jsonl"
    if path.resolve() != path or not path.is_relative_to(cwd):
        raise _RpcError(-32602, "session journal path must not traverse symlinks")
    return path


def _lock_journal(path: Path, *, create: bool) -> BinaryIO:
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= os.O_RDWR | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY
    stream = os.fdopen(os.open(path, flags, 0o600), "rb")
    try:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("session journal is not a regular file")
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise
    return stream


def _journal_history(stream: BinaryIO, cwd: Path, sid: str) -> list[tuple[int, dict[str, Any]]]:
    """The journal is the transcript; Session.load restores the compacted context view."""
    root = cwd / STATE_DIR / "memory" / sid
    history = []
    stream.seek(0)
    for line in stream:
        if not line.strip():
            continue
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("invalid session journal record")
        if "topic_root" in entry and (entry["topic_root"] != str(root) or root.resolve() != root):
            raise ValueError("journal topic directory must belong to this workspace and session")
        if entry.get("type") == "message":
            history.append((entry["id"], entry["message"]))
    return history


def _saved_model(path: Path) -> str:
    if path.resolve() != path:
        raise ValueError("session model path must not traverse symlinks")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),
                       encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("persisted session model is not a regular file")
            model = stream.read(1026).removesuffix("\n")
    except FileNotFoundError:
        return _DEFAULT
    if model == _DEFAULT or (model.startswith(_CHATGPT) and len(_CHATGPT) < len(model) <= 1024
                             and model.isprintable()):
        return model
    raise ValueError("invalid persisted session model")


def _save_model(path: Path, model: str) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(model + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass
class _Turn:
    request_id: int | str
    session_id: str
    cancelled: bool = False
    image: bool = False


@dataclass
class _ActiveSession:
    agent: Agent
    events: _Events
    base_settings: Settings
    base_llm: LLM
    journal: BinaryIO | None
    model: str = _DEFAULT

    def close(self) -> None:
        self.agent.close()
        if self.journal is not None:
            self.journal.close()


class _Backend:
    """Allow ACP cancellation during the otherwise blocking model calls, including compaction."""

    def __init__(self, server: _Server, llm: LLM) -> None:
        self.server = server
        self.llm = llm

    def info(self, *, refresh: bool = False) -> ModelInfo:
        with self.server.interruptible():
            info = self.llm.info(refresh=refresh)
        turn = self.server.turn
        if turn is not None and turn.image and not info.vision:
            raise _RpcError(-32602, "the selected model does not support images")
        return info

    def chat(self, messages: list[dict[str, Any]], *, tools: list[dict[str, Any]] | None = None,
             max_tokens: int, effort: str | None = None, on_delta: Callable[[str, str], None] | None = None) -> Reply:
        seen: set[str] = set()

        def relay(kind: str, text: str) -> None:
            if text:
                seen.add(kind)
                assert on_delta is not None
                on_delta(kind, text)

        with self.server.interruptible():
            reply = self.llm.chat(messages, tools=tools, max_tokens=max_tokens, effort=effort,
                                  on_delta=relay if on_delta is not None else None)
        if on_delta is not None:
            for kind, text in (("reasoning", reply.reasoning), ("content", reply.content)):
                if text and kind not in seen:
                    on_delta(kind, text)
        return reply


class _AcpAgent(Agent):
    def _call(self) -> Reply:
        cast(_Events, self.ctx.events).message_id = uuid4().hex
        return super()._call()

    def _tool(self, name: str, args: Any) -> tuple[str, bool]:
        events = cast(_Events, self.ctx.events)
        try:
            return super()._tool(name, args)
        except _Denied as exc:
            result = f"Error: {exc}"
            events.tool_end(self.name, name, result, True)
            return result, True
        finally:
            events.server.can_interrupt = False


class _Events(Events):
    def __init__(self, server: _Server, session_id: str, cwd: Path) -> None:
        self.server = server
        self.session_id = session_id
        self.cwd = cwd
        self.show_reasoning = True
        self.message_id = ""
        self.tool_id: str | None = None

    def update(self, update_type: str, **values: Any) -> None:
        self.server.send(method="session/update", params={"sessionId": self.session_id,
                         "update": {"sessionUpdate": update_type, **values}})

    def delta(self, agent: str, kind: str, text: str) -> None:
        self.server.check_cancelled()
        if text and agent == "main":
            if kind == "content":
                self.update("agent_message_chunk", messageId=self.message_id, content=_text(text))
            elif kind == "reasoning" and self.show_reasoning:
                self.update("agent_thought_chunk", messageId=self.message_id + "-thought", content=_text(text))

    def describe_tool(self, tool_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        # Include the actual command or path in the approval itself as well as its structured input.
        detail = args.get("command") if name == "bash" else args.get("path")
        info: dict[str, Any] = {"toolCallId": tool_id, "name": name, "kind": _TOOL_KIND.get(name, "other"),
                                "title": f"{name}: {detail}" if isinstance(detail, str) else name, "rawInput": args}
        if isinstance(args.get("path"), str) and Path(args["path"]).is_absolute():
            info["locations"] = [{"path": args["path"]}]
        return info

    def tool_start(self, agent: str, name: str, args: dict[str, Any]) -> None:
        self.server.check_cancelled()
        self.tool_id = uuid4().hex
        target = None
        if name in {"write", "edit"}:
            try:
                path = Path(args["path"]).expanduser()
                target = (self.cwd / path).resolve()
            except (OSError, RuntimeError, ValueError) as exc:
                self.update("tool_call", **self.describe_tool(self.tool_id, name, args), status="pending")
                raise _Denied(f"invalid write target: {exc}") from exc
            args["path"] = str(target)
        tool = self.describe_tool(self.tool_id, name, args)
        self.update("tool_call", **tool, status="pending")
        if name in _MUTATORS:
            if target is not None and not target.is_relative_to(self.cwd):
                raise _Denied("target is outside the workspace")
            if not self.server.approve(self.session_id, tool):
                raise _Denied("permission not granted by the ACP client")
            if target is not None and target.resolve() != target:
                raise _Denied("write target changed while awaiting permission")
        self.update("tool_call_update", toolCallId=self.tool_id, status="in_progress")
        # The core's shell executor kills its process group on an interrupt.
        self.server.can_interrupt = name == "bash"
        self.server.check_cancelled()

    def tool_end(self, agent: str, name: str, result: str, error: bool) -> None:
        self.server.can_interrupt = False
        tool_id, self.tool_id = self.tool_id, None
        if tool_id is not None:
            self.tool_result(tool_id, result, error or (name == "bash" and bool(_BASH_FAILURE.search(result))))

    def tool_result(self, tool_id: str, result: str, error: bool) -> None:
        self.update("tool_call_update", toolCallId=tool_id, status="failed" if error else "completed",
                    content=[{"type": "content", "content": _text(result)}])

    def turn_end(self, agent: str, tokens: int, window: int) -> None:
        if agent == "main":
            self.update("usage_update", used=tokens, size=window)

    def replay(self, history: list[tuple[int, dict[str, Any]]]) -> None:
        tools: dict[str, tuple[str, str]] = {}
        for mid, message in history:
            role = message["role"]
            content = message.get("content")
            if role == "tool":
                tool = tools.pop(message.get("tool_call_id"), None)
                if tool is not None and isinstance(content, str):
                    tool_id, name = tool
                    self.tool_result(tool_id, content, content.startswith(("Error:", "Aborted by")) or
                                     (name == "bash" and bool(_BASH_FAILURE.search(content))))
            elif role in ("user", "assistant"):
                kind = "user_message_chunk" if role == "user" else "agent_message_chunk"
                thought = message.get("reasoning_content")
                if role == "assistant" and self.show_reasoning and isinstance(thought, str) and thought:
                    self.update("agent_thought_chunk", messageId=f"journal-{mid}-thought", content=_text(thought))
                for part in _history_content(content):
                    self.update(kind, messageId=f"journal-{mid}", content=part)
                for index, entry in enumerate(message.get("tool_calls") or ()):
                    call = entry["function"]
                    tool_id, name = f"journal-{mid}-{index}", call["name"]
                    raw = json.loads(call["arguments"] or "{}")
                    tools[entry["id"]] = tool_id, name
                    self.update("tool_call", **self.describe_tool(tool_id, name, raw), status="pending")
        for tool_id, _ in tools.values():
            self.tool_result(tool_id, "Tool result was not recorded.", True)


class _Server:
    """A reader thread handles replies and cancellation while the core runs on the main thread."""

    def __init__(self, args: argparse.Namespace, out: TextIO) -> None:
        self.args = args
        self.out = out
        self.initialized = False
        self.sessions: dict[str, _ActiveSession] = {}
        self.inbox: SimpleQueue[tuple[dict[str, Any] | _RpcError, _Turn | None] | None] = SimpleQueue()
        self.condition = Condition()
        self.ended = False
        self.pending: dict[int | str, _Turn] = {}
        self.permission_id: str | None = None
        self.permission: dict[str, Any] | None = None
        self.turn: _Turn | None = None
        self.can_interrupt = False

    def send(self, **message: Any) -> None:
        # A cancellation must not split a protocol frame, even for a large tool result.
        previous = self.can_interrupt
        self.can_interrupt = False
        try:
            self.out.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=True, allow_nan=False) + "\n")
            self.out.flush()
        finally:
            self.can_interrupt = previous

    def read(self, source: BinaryIO) -> None:
        try:
            with source:
                for line in source:
                    try:
                        message = json.loads(line.decode("utf-8"))
                    except (UnicodeError, ValueError, RecursionError):
                        self.inbox.put((_RpcError(-32700, "Parse error"), None))
                        continue
                    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                        self.inbox.put((_RpcError(-32600, "Invalid request"), None))
                        continue
                    method, request_id = message.get("method"), message.get("id")
                    params = message.get("params")
                    params = params if isinstance(params, dict) else {}
                    with self.condition:
                        if "method" not in message:
                            if request_id == self.permission_id and self.permission_id is not None:
                                if self.permission is None:
                                    self.permission = message
                                    self.condition.notify_all()
                                continue
                            if "result" in message or "error" in message:
                                continue
                        if "id" not in message and method in ("session/cancel", "$/cancel_request"):
                            for turn in self.pending.values():
                                if ((method == "session/cancel" and turn.session_id == params.get("sessionId")) or
                                    (method == "$/cancel_request" and turn.request_id == params.get("requestId"))):
                                    turn.cancelled = True
                            self.condition.notify_all()
                            continue
                        turn = None
                        if method == "session/prompt" and type(request_id) in (int, str):
                            sid = params.get("sessionId")
                            if request_id not in self.pending and isinstance(sid, str):
                                turn = self.pending[request_id] = _Turn(request_id, sid)
                        self.inbox.put((message, turn))
        finally:
            with self.condition:
                self.ended = True
                self.condition.notify_all()
            self.inbox.put(None)

    def approve(self, sid: str, tool: dict[str, Any]) -> bool:
        request_id = f"permission-{uuid4().hex}"
        with self.condition:
            self.check_cancelled()
            self.permission_id, self.permission = request_id, None
        try:
            self.send(id=request_id, method="session/request_permission", params={
                "sessionId": sid, "toolCall": tool, "options": [
                    {"optionId": "allow-once", "kind": "allow_once", "name": "Allow once"},
                    {"optionId": "reject-once", "kind": "reject_once", "name": "Reject"},
                ],
            })
            with self.condition:
                self.condition.wait_for(lambda: self.permission is not None or self.cancelled())
                self.check_cancelled()
                response = self.permission
            if response is None or "error" in response:
                return False
            result = response.get("result")
            outcome = result.get("outcome") if isinstance(result, dict) else None
            if isinstance(outcome, dict):
                if outcome.get("outcome") == "cancelled":
                    raise Aborted()
                return outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow-once"
            return False
        finally:
            with self.condition:
                self.permission_id, self.permission = None, None

    def cancelled(self) -> bool:
        return self.ended or (self.turn is not None and self.turn.cancelled)

    def check_cancelled(self) -> None:
        if self.cancelled():
            self.can_interrupt = False
            raise Aborted()

    def alarm(self, _signum: int, _frame: Any) -> None:
        if self.can_interrupt:
            self.check_cancelled()

    @contextmanager
    def interruptible(self) -> Iterator[None]:
        previous = self.can_interrupt
        try:
            self.can_interrupt = True
            self.check_cancelled()
            yield
        finally:
            self.can_interrupt = previous

    def models(self) -> list[dict[str, str]]:
        from .adapters.codex import codex_models

        return [{"value": _DEFAULT, "name": "Workspace default"}, *(
            {"value": _CHATGPT + info.id, "name": f"ChatGPT / {info.id}"} for info in codex_models()
        )]

    def option(self, active: _ActiveSession, models: list[dict[str, str]]) -> dict[str, Any]:
        if not any(choice["value"] == active.model for choice in models):
            models = [*models, {"value": active.model, "name": f"{active.model} (unavailable)"}]
        return {"configOptions": [{"id": "model", "name": "Model", "category": "model", "type": "select",
                                   "currentValue": active.model, "options": models}]}

    def select(self, active: _ActiveSession, model: str, *, persist: bool) -> None:
        if model == active.model:
            return
        settings, llm = active.base_settings, active.base_llm
        if model != _DEFAULT:
            settings = settings.with_overrides(provider="chatgpt", model=model.removeprefix(_CHATGPT))
            llm = cli.create_llm(settings)
        session = active.agent.session
        if persist and session.path is not None:
            _save_model(session.path.with_suffix(".model"), model)
        active.agent.ctx.settings, active.agent.ctx.llm = settings, _Backend(self, llm)
        active.agent.density = 1.0
        session.usage.clear()
        active.model = model

    def session(self, params: dict[str, Any], *, load: bool) -> dict[str, Any]:
        cwd = Path(_string(params, "cwd"))
        if not cwd.is_absolute() or not cwd.is_dir():
            raise _RpcError(-32602, "cwd must be an existing absolute directory")
        cwd = cwd.resolve()
        if params.get("mcpServers", []) != [] or params.get("additionalDirectories", []) != [] or params.get("systemPrompt") is not None:
            raise _RpcError(-32602, "MCP servers, additional directories, and client system prompts are not supported")
        if load and self.args.no_session:
            raise _RpcError(-32601, "session persistence is disabled")
        sid = _string(params, "sessionId") if load else f"acp-{uuid4().hex}"
        if not _SESSION_ID.fullmatch(sid):
            raise _RpcError(-32602, "invalid ACP session ID")
        existing = self.sessions.get(sid)
        if existing is not None:
            if existing.events.cwd != cwd or existing.journal is None:
                raise _RpcError(-32002, "Session not found", {"sessionId": sid})
            models = self.models()
            existing.events.replay(_journal_history(existing.journal, cwd, sid))
            return self.option(existing, models)
        path = _journal_path(cwd, sid) if not self.args.no_session else None
        journal = None
        created = False
        try:
            if path is not None:
                try:
                    journal = _lock_journal(path, create=not load)
                    created = not load
                except FileNotFoundError as exc:
                    raise _RpcError(-32002, "Session not found", {"sessionId": sid}) from exc
                except BlockingIOError as exc:
                    raise _RpcError(-32602, "session journal is already in use") from exc
            if load:
                assert path is not None and journal is not None
                history = _journal_history(journal, cwd, sid)
                session = Session.load(path)
                if session.id != sid:
                    raise ValueError("journal identity does not match the session ID")
                model = _saved_model(path.with_suffix(".model"))
            else:
                history, session, model = [], Session(path), _DEFAULT
                session.id = sid
            events = _Events(self, sid, cwd)
            args = argparse.Namespace(**{**vars(self.args), "workspace": str(cwd)})
            ctx = cli.make_context(args, events)
            events.show_reasoning = ctx.settings.show_reasoning
            ctx.confine_reads = True
            base_llm = ctx.llm
            ctx.llm = _Backend(self, base_llm)
            active = _ActiveSession(cli.make_agent(args, ctx, session, agent_class=_AcpAgent), events,
                                    ctx.settings, base_llm, journal)
            for requirement in args.requirement:
                session.set_requirement(requirement)
            models = self.models()
            self.select(active, model, persist=False)
            if load:
                events.replay(history)
            self.sessions[sid] = active
        except BaseException:
            if journal is not None:
                journal.close()
            if created and path is not None:
                path.unlink(missing_ok=True)
            raise
        return {**({} if load else {"sessionId": sid}), **self.option(active, models)}

    def run_prompt(self, active: _ActiveSession, params: dict[str, Any], turn: _Turn) -> dict[str, str]:
        prompt = _prompt(params.get("prompt"))
        turn.image = isinstance(prompt, list)
        self.turn = turn
        try:
            # Signals can interrupt a silent read on the main thread; only model and shell I/O
            # are armed, never journal commits, permission waits, or protocol writes.
            signal.setitimer(signal.ITIMER_REAL, 0.05, 0.05)
            self.check_cancelled()
            active.agent.run(prompt)
            self.check_cancelled()
            return {"stopReason": "max_turn_requests" if active.agent.stopped else "end_turn"}
        except (Aborted, KeyboardInterrupt):
            return {"stopReason": "cancelled"}
        finally:
            self.can_interrupt = False
            signal.setitimer(signal.ITIMER_REAL, 0)
            self.turn = None
            if active.events.tool_id is not None:
                active.events.tool_end("main", "", "Tool execution interrupted.", True)

    def dispatch(self, method: str, params: dict[str, Any], turn: _Turn | None) -> dict[str, Any]:
        if method == "initialize":
            if type(params.get("protocolVersion")) is not int:
                raise _RpcError(-32602, "protocolVersion must be an integer")
            self.initialized = True
            return {"protocolVersion": 1, "agentInfo": {"name": "kentc-agent", "version": __version__},
                    "agentCapabilities": {"loadSession": not self.args.no_session,
                                          "promptCapabilities": {"image": True}}, "authMethods": []}
        if not self.initialized:
            raise _RpcError(-32600, "initialize must come first")
        if method == "session/new" or method == "session/load":
            return self.session(params, load=method == "session/load")
        if method not in ("session/prompt", "session/set_config_option", "session/set_model"):
            raise _RpcError(-32601, "Method not found")
        sid = _string(params, "sessionId")
        active = self.sessions.get(sid)
        if active is None:
            raise _RpcError(-32002, "Session not found", {"sessionId": sid})
        if method == "session/prompt":
            if turn is None:
                raise _RpcError(-32600, "invalid or duplicate prompt request ID")
            return self.run_prompt(active, params, turn)
        if method == "session/set_config_option" and params.get("configId") != "model":
            raise _RpcError(-32602, "unknown configId")
        model = _string(params, "value" if method == "session/set_config_option" else "modelId")
        models = self.models()
        if model != active.model and not any(choice["value"] == model for choice in models):
            raise _RpcError(-32602, f"model {model!r} is not available")
        self.select(active, model, persist=True)
        return self.option(active, models) if method == "session/set_config_option" else {}

    def handle(self, message: dict[str, Any] | _RpcError, turn: _Turn | None) -> None:
        request_id = None
        try:
            if isinstance(message, _RpcError):
                raise message
            method = message.get("method")
            if not isinstance(method, str):
                raise _RpcError(-32600, "Invalid request")
            if "id" not in message:
                return
            if type(message["id"]) not in (int, str):
                raise _RpcError(-32600, "Invalid request ID")
            request_id = message["id"]
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise _RpcError(-32602, "params must be an object")
            result = self.dispatch(method, params, turn)
            self.send(id=request_id, result=result)
        except _RpcError as exc:
            self.send(id=request_id, error={"code": exc.code, "message": str(exc),
                                           **({"data": exc.data} if exc.data is not None else {})})
        except BrokenPipeError:
            raise
        except (LLMError, OSError, ValueError) as exc:
            self.send(id=request_id, error={"code": -32603, "message": str(exc)[:2000]})
        except Exception as exc:
            print(f"ACP request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            self.send(id=request_id, error={"code": -32603, "message": "Internal error"})
        finally:
            if turn is not None:
                with self.condition:
                    self.pending.pop(turn.request_id, None)

    def run(self, source: BinaryIO) -> None:
        previous = signal.signal(signal.SIGALRM, self.alarm)
        Thread(target=self.read, args=(source,), name="acp-stdin", daemon=True).start()
        try:
            while (item := self.inbox.get()) is not None:
                self.handle(*item)
        finally:
            signal.signal(signal.SIGALRM, previous)
            for active in self.sessions.values():
                active.close()


def serve(args: argparse.Namespace) -> int:
    """Serve the client from the main thread; stdout is solely UTF-8 JSON-RPC."""
    if getattr(args, "prompt_api_key", False):
        raise ValueError("--prompt-api-key is not supported in ACP mode")
    if args.session or args.cont or args.attach:
        raise ValueError("ACP clients set sessions and prompt attachments through the protocol")
    stdout_fd = sys.stdout.fileno()
    try:
        with os.fdopen(os.dup(stdout_fd), "w", encoding="utf-8") as wire:
            os.dup2(sys.stderr.fileno(), stdout_fd)
            try:
                with redirect_stdout(sys.stderr):
                    source = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
                    _Server(args, wire).run(source)
            finally:
                os.dup2(wire.fileno(), stdout_fd)
    except BrokenPipeError:
        return 0
    return 0
