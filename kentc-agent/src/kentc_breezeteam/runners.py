"""Provider runners for BreezeTeam: native kentc-agent, Antigravity CLI (`agy`), and Codex CLI (`codex`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kentc_agent.adapters.llm import LLMError, create_llm
from kentc_agent.adapters.session import Session
from kentc_agent.adapters.tools import CORE_TOOLS, ToolContext
from kentc_agent.adapters.web_research import web_search_tool
from kentc_agent.agent import Aborted, Agent, build_tools
from kentc_agent.config import Settings
from kentc_agent.ports import Events

from .models import PROVIDERS, TeamMember

DeltaCallback = Callable[[str], None]
ToolCallback = Callable[[dict[str, Any]], None]


@dataclass
class RunResult:
    text: str
    session_id: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    stopped: bool = False
    error: str = ""


def _cli_version(binary: str) -> tuple[bool, str, str]:
    resolved = shutil.which(binary) if not Path(binary).is_file() else binary
    if not resolved:
        return False, "", f"{binary} not found on PATH"
    try:
        out = subprocess.run(
            [resolved, "--version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        ver = (out.stdout or out.stderr or "").strip().splitlines()
        return True, resolved, (ver[0].strip() if ver else "installed")
    except (OSError, subprocess.SubprocessError) as e:
        return False, resolved, str(e)


def probe_providers(base_settings: Settings) -> list[dict[str, Any]]:
    """Inspect host availability of every supported BreezeTeam provider without leaking secrets."""
    agy_ok, agy_path, agy_info = _cli_version("agy")
    codex_ok, codex_path, codex_info = _cli_version("codex")
    openrouter_key = bool(os.getenv("OPENROUTER_API_KEY", "").strip())

    return [
        {
            "id": "antigravity_cli",
            "label": "Antigravity CLI (agy)",
            "kind": "cli",
            "available": agy_ok,
            "detail": f"{agy_info} ({agy_path})" if agy_ok else agy_info,
            "default_bin": "agy",
        },
        {
            "id": "codex_cli",
            "label": "Codex CLI (codex)",
            "kind": "cli",
            "available": codex_ok,
            "detail": f"{codex_info} ({codex_path})" if codex_ok else codex_info,
            "default_bin": "codex",
        },
        {
            "id": "openai",
            "label": "Local / OpenAI-Compatible",
            "kind": "native",
            "available": True,
            "detail": base_settings.base_url,
            "default_bin": "",
        },
        {
            "id": "qwen38",
            "label": "Qwen38 (Coordinator / LiteLLM)",
            "kind": "native",
            "available": True,
            "detail": f"backend={base_settings.qwen_backend}, ctx={base_settings.qwen_context_window}",
            "default_bin": "",
        },
        {
            "id": "openrouter",
            "label": "OpenRouter",
            "kind": "native",
            "available": openrouter_key,
            "detail": "OPENROUTER_API_KEY detected" if openrouter_key else "Set api_key_env or OPENROUTER_API_KEY",
            "default_bin": "",
        },
        {
            "id": "chatgpt",
            "label": "ChatGPT OAuth (Pi Codex SDK)",
            "kind": "native",
            "available": bool(shutil.which("node") and shutil.which("pi")),
            "detail": "node + pi detected" if (shutil.which("node") and shutil.which("pi")) else "Requires node + pi CLI",
            "default_bin": "",
        },
    ]


# ---------------------------------------------------------------------- Native kentc-agent runner
class _TeamNativeEvents(Events):
    def __init__(self, on_delta: DeltaCallback | None, on_tool: ToolCallback | None, stop_event: threading.Event) -> None:
        self._on_delta = on_delta
        self._on_tool = on_tool
        self._stop = stop_event
        self.tools: list[dict[str, Any]] = []

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise Aborted

    def delta(self, agent: str, kind: str, text: str) -> None:
        self._check_stop()
        if agent == "main" and kind == "text" and text and self._on_delta:
            self._on_delta(text)

    def tool_start(self, agent: str, name: str, args: dict[str, Any]) -> None:
        self._check_stop()
        item = {"name": name, "status": "running", "args": _short_args(args)}
        self.tools.append(item)
        if self._on_tool:
            self._on_tool(item)

    def tool_end(self, agent: str, name: str, result: str, error: bool) -> None:
        item = {"name": name, "status": "error" if error else "ok", "preview": (result or "")[:180]}
        self.tools.append(item)
        if self._on_tool:
            self._on_tool(item)


def _short_args(args: dict[str, Any]) -> str:
    for key in ("command", "path", "query", "url"):
        if key in args and isinstance(args[key], str):
            return args[key][:100]
    try:
        return json.dumps(args, ensure_ascii=False)[:100]
    except TypeError:
        return str(args)[:100]


def _allowed_native_tools(permission: str) -> list[str]:
    if permission == "read_only":
        return ["read"]
    if permission == "workspace_write":
        return ["read", "write", "edit"]
    return ["read", "write", "edit", "bash", "web_search"]


def run_native_member(
    member: TeamMember,
    prompt: str,
    *,
    workspace: Path,
    base_settings: Settings,
    sessions_dir: Path,
    system_instructions: str,
    on_delta: DeltaCallback | None,
    on_tool: ToolCallback | None,
    stop_event: threading.Event,
) -> RunResult:
    settings = member.to_settings(base_settings)
    events = _TeamNativeEvents(on_delta, on_tool, stop_event)
    try:
        llm = create_llm(settings)
    except (LLMError, ValueError) as e:
        return RunResult(text="", error=str(e))

    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_path = sessions_dir / f"{member.id}.jsonl"
    session = Session.load(session_path) if session_path.is_file() else Session(path=session_path)
    ctx = ToolContext(
        workspace=workspace,
        settings=settings,
        llm=llm,
        events=events,
        confine_reads=False,
    )
    all_tools = {**CORE_TOOLS, "web_search": web_search_tool()}
    tools = build_tools(_allowed_native_tools(member.permission), all_tools)
    try:
        with Agent(ctx, tools=tools, session=session, instructions=system_instructions, name="main") as agent:
            answer = agent.run(prompt)
        return RunResult(text=(answer or "").strip(), session_id=session.id, tools=events.tools)
    except Aborted:
        return RunResult(text="", session_id=session.id, tools=events.tools, stopped=True)
    except (LLMError, ValueError, RuntimeError) as e:
        return RunResult(text="", session_id=session.id, tools=events.tools, error=str(e))


# ---------------------------------------------------------------------- Subprocess helper
def _terminate_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass


def _watch_stop(proc: subprocess.Popen[str], stop_event: threading.Event, done_event: threading.Event) -> threading.Thread:
    def _watcher() -> None:
        while not done_event.is_set():
            if stop_event.wait(0.15):
                _terminate_proc(proc)
                return

    t = threading.Thread(target=_watcher, daemon=True)
    t.start()
    return t


def _extract_text_from_event(obj: dict[str, Any]) -> tuple[str, bool]:
    """Extract `(chunk, is_final_full_text)` from heterogeneous CLI stream-json events."""
    ev_type = str(obj.get("type") or obj.get("event") or "").lower()

    # Real Antigravity CLI (`agy --output-format stream-json`) envelope:
    #   {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "..."}}
    #   {"event": "result", "result": {"status": "SUCCESS", "response": "...", "conversation_id": "..."}}
    if ev_type == "step_update":
        su = obj.get("step_update")
        if isinstance(su, dict):
            delta_txt = su.get("text_delta")
            if isinstance(delta_txt, str) and delta_txt:
                return delta_txt, False
            resp_txt = su.get("response") or su.get("text")
            if isinstance(resp_txt, str) and resp_txt and str(su.get("step_type") or "").lower() == "agent_response":
                return resp_txt, True

    # Antigravity / Claude-like stream-json envelopes
    if ev_type in ("content_block_delta", "text_delta", "delta"):
        delta = obj.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("text"), str):
            return delta["text"], False
        if isinstance(obj.get("text"), str):
            return obj["text"], False
    if ev_type == "result":
        res = obj.get("result")
        if isinstance(res, dict):
            resp = res.get("response") or res.get("text") or res.get("result")
            if isinstance(resp, str) and resp.strip():
                return resp, True
        if isinstance(res, str) and res.strip():
            return res, True
        if isinstance(obj.get("text"), str) and obj["text"].strip():
            return obj["text"], True
    if ev_type == "assistant":
        msg = obj.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content:
                return content, True
            if isinstance(content, list):
                parts = [str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"]
                joined = "".join(parts)
                if joined:
                    return joined, True
        if isinstance(obj.get("text"), str) and obj["text"]:
            return obj["text"], False

    # Codex CLI `--json` JSONL events (`item.completed` / `item.updated` / `message`)
    item = obj.get("item")
    if isinstance(item, dict):
        itype = str(item.get("type") or "").lower()
        if itype in ("agent_message", "assistant_message", "message"):
            if isinstance(item.get("text"), str) and item["text"]:
                return item["text"], ev_type.endswith("completed")
            content = item.get("content")
            if isinstance(content, list):
                parts = [str(c.get("text", "")) for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
                if parts:
                    return "".join(parts), ev_type.endswith("completed")
    return "", False


def _extract_session_id(obj: dict[str, Any]) -> str:
    containers: list[dict[str, Any]] = [obj]
    for nested_key in ("step_update", "result", "init"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            containers.append(nested)
    for container in containers:
        for key in ("conversation_id", "conversationId", "thread_id", "threadId", "session_id", "sessionId"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_tool_event(obj: dict[str, Any]) -> dict[str, Any] | None:
    ev_type = str(obj.get("type") or obj.get("event") or "").lower()
    if ev_type == "step_update":
        su = obj.get("step_update")
        if isinstance(su, dict) and str(su.get("step_type") or "").lower() == "tool":
            tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            name = str(su.get("tool_name") or tinfo.get("name") or "tool")
            state = str(su.get("state") or "").upper()
            status = "ok" if state == "DONE" else ("error" if state in ("ERROR", "FAILED") else "running")
            args = _short_args(tinfo.get("parameters") or tinfo.get("args") or {})
            return {"name": name, "status": status, "args": args}
    item = obj.get("item")
    if isinstance(item, dict):
        itype = str(item.get("type") or "").lower()
        if itype in ("command_execution", "tool_call", "mcp_tool_call", "file_change"):
            name = str(item.get("tool") or item.get("name") or itype)
            args = str(item.get("command") or item.get("path") or "")[:100]
            status = "ok" if ev_type.endswith("completed") else "running"
            if item.get("exit_code") not in (None, 0):
                status = "error"
            return {"name": name, "status": status, "args": args}
    if ev_type in ("tool_use", "tool_call"):
        name = str(obj.get("name") or obj.get("tool") or "tool")
        return {"name": name, "status": "running", "args": str(obj.get("input") or "")[:100]}
    if ev_type in ("tool_result",):
        name = str(obj.get("name") or obj.get("tool") or "tool")
        return {"name": name, "status": "error" if obj.get("is_error") else "ok", "preview": str(obj.get("content") or "")[:140]}
    return None


# ---------------------------------------------------------------------- Antigravity CLI runner
def build_antigravity_cmd(member: TeamMember, prompt: str, *, session_id: str = "") -> list[str]:
    binary = member.cli_bin or shutil.which("agy") or "agy"
    cmd = [binary, "--output-format", "stream-json"]
    if session_id:
        cmd += ["--conversation", session_id]
    if member.model:
        cmd += ["--model", member.model]
    if member.reasoning_effort in ("low", "medium", "high", "xhigh", "max"):
        cmd += ["--effort", member.reasoning_effort]
    if member.permission == "read_only":
        cmd += ["--mode", "plan", "--sandbox"]
    elif member.permission == "workspace_write":
        cmd += ["--mode", "accept-edits"]
    else:
        cmd += ["--mode", "auto", "--dangerously-skip-permissions"]
    # Attach prompt directly to --print= so agy never treats the next flag as the prompt
    cmd.append(f"--print={prompt}")
    return cmd


def run_antigravity_member(
    member: TeamMember,
    prompt: str,
    *,
    workspace: Path,
    session_id: str = "",
    on_delta: DeltaCallback | None = None,
    on_tool: ToolCallback | None = None,
    stop_event: threading.Event,
) -> RunResult:
    cmd = build_antigravity_cmd(member, prompt, session_id=session_id)
    return _run_streaming_cli(
        cmd,
        cwd=workspace,
        initial_session_id=session_id,
        on_delta=on_delta,
        on_tool=on_tool,
        stop_event=stop_event,
    )


# ---------------------------------------------------------------------- Codex CLI runner
def build_codex_cmd(
    member: TeamMember,
    prompt: str,
    *,
    workspace: Path,
    session_id: str = "",
    last_message_file: Path | None = None,
) -> list[str]:
    binary = member.cli_bin or shutil.which("codex") or "codex"
    effort_args = (
        ["-c", f"model_reasoning_effort={member.reasoning_effort}"]
        if member.reasoning_effort in ("low", "medium", "high", "xhigh")
        else []
    )
    if session_id:
        cmd = [binary, "exec", "resume", "--json", "--skip-git-repo-check"]
        if member.model:
            cmd += ["-m", member.model]
        cmd += effort_args
        if last_message_file is not None:
            cmd += ["-o", str(last_message_file)]
        cmd += [session_id, prompt]
        return cmd

    cmd = [binary, "exec", "--json", "--skip-git-repo-check", "-C", str(workspace)]
    if member.model:
        cmd += ["-m", member.model]
    cmd += effort_args
    if member.permission == "read_only":
        cmd += ["-s", "read-only"]
    else:
        # Both workspace_write and full_auto stay inside Codex's workspace-write sandbox for safety.
        cmd += ["-s", "workspace-write", "--approve-for-me"]
    if last_message_file is not None:
        cmd += ["-o", str(last_message_file)]
    cmd.append(prompt)
    return cmd


def run_codex_member(
    member: TeamMember,
    prompt: str,
    *,
    workspace: Path,
    session_id: str = "",
    on_delta: DeltaCallback | None = None,
    on_tool: ToolCallback | None = None,
    stop_event: threading.Event,
) -> RunResult:
    with tempfile.TemporaryDirectory(prefix="breezeteam-codex-") as tmpdir:
        last_msg = Path(tmpdir) / "last_message.txt"
        cmd = build_codex_cmd(
            member,
            prompt,
            workspace=workspace,
            session_id=session_id,
            last_message_file=last_msg,
        )
        result = _run_streaming_cli(
            cmd,
            cwd=workspace,
            initial_session_id=session_id,
            on_delta=on_delta,
            on_tool=on_tool,
            stop_event=stop_event,
        )
        if not result.text and last_msg.is_file():
            fallback = last_msg.read_text(encoding="utf-8", errors="replace").strip()
            if fallback:
                result.text = fallback
        return result


def _run_streaming_cli(
    cmd: list[str],
    *,
    cwd: Path,
    initial_session_id: str,
    on_delta: DeltaCallback | None,
    on_tool: ToolCallback | None,
    stop_event: threading.Event,
) -> RunResult:
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as e:
        return RunResult(text="", session_id=initial_session_id, error=f"failed to launch {cmd[0]}: {e}")

    done_event = threading.Event()
    watcher = _watch_stop(proc, stop_event, done_event)

    captured_session = initial_session_id
    streamed_parts: list[str] = []
    final_full_text = ""
    plain_lines: list[str] = []
    stderr_parts: list[str] = []
    tools: list[dict[str, Any]] = []

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                plain_lines.append(raw_line)
                if on_delta:
                    on_delta(raw_line)
                continue
            if not isinstance(obj, dict):
                continue
            ev_name = str(obj.get("event") or obj.get("type") or "").lower()
            # Capture explicit error / cancellation / tool-denial signals in Antigravity stream-json
            if ev_name == "result" and isinstance(obj.get("result"), dict):
                r_obj = obj["result"]
                st = str(r_obj.get("status") or "").upper()
                if st and st != "SUCCESS" and not r_obj.get("response"):
                    err_msg = str(r_obj.get("error") or r_obj.get("message") or f"status={st}")
                    stderr_parts.append(err_msg)
            elif ev_name == "step_update" and isinstance(obj.get("step_update"), dict):
                su = obj["step_update"]
                st = str(su.get("state") or "").upper()
                if st in ("CANCELLED", "CANCELED", "ERROR", "FAILED", "DENIED", "REJECTED"):
                    tname = str(su.get("tool_name") or su.get("step_type") or "step")
                    detail = str(su.get("error") or su.get("reason") or f"{tname} {st.lower()}")
                    if detail not in stderr_parts:
                        stderr_parts.append(detail)
            elif ev_name in ("error", "permission_denied", "cancelled", "canceled"):
                detail = str(obj.get("error") or obj.get("message") or ev_name)
                if detail not in stderr_parts:
                    stderr_parts.append(detail)
            sid = _extract_session_id(obj)
            if sid:
                captured_session = sid
            tool_ev = _extract_tool_event(obj)
            if tool_ev:
                tools.append(tool_ev)
                if on_tool:
                    on_tool(tool_ev)
            chunk, is_full = _extract_text_from_event(obj)
            if chunk:
                if is_full:
                    final_full_text = chunk
                    if not streamed_parts and on_delta:
                        on_delta(chunk)
                else:
                    streamed_parts.append(chunk)
                    if on_delta:
                        on_delta(chunk)
        stderr_text = proc.stderr.read().strip() if proc.stderr else ""
        rc = proc.wait()
    finally:
        done_event.set()
        watcher.join(timeout=1.0)

    if stop_event.is_set():
        return RunResult(
            text=(final_full_text or "".join(streamed_parts) or "".join(plain_lines)).strip(),
            session_id=captured_session,
            tools=tools,
            stopped=True,
        )

    text = (final_full_text or "".join(streamed_parts) or "".join(plain_lines)).strip()
    if (rc != 0 or stderr_parts) and not text:
        err = "; ".join(stderr_parts) or stderr_text or f"{cmd[0]} exited with code {rc}"
        return RunResult(text="", session_id=captured_session, tools=tools, error=err)
    return RunResult(text=text, session_id=captured_session, tools=tools)


def run_member_turn(
    member: TeamMember,
    prompt: str,
    *,
    workspace: Path,
    base_settings: Settings,
    sessions_dir: Path,
    session_id: str,
    system_instructions: str,
    on_delta: DeltaCallback | None,
    on_tool: ToolCallback | None,
    stop_event: threading.Event,
) -> RunResult:
    """Dispatch one turn to the member's configured provider."""
    if member.provider == "antigravity_cli":
        full_prompt = f"{system_instructions}\n\n---\n\n{prompt}" if not session_id else prompt
        return run_antigravity_member(
            member,
            full_prompt,
            workspace=workspace,
            session_id=session_id,
            on_delta=on_delta,
            on_tool=on_tool,
            stop_event=stop_event,
        )
    if member.provider == "codex_cli":
        full_prompt = f"{system_instructions}\n\n---\n\n{prompt}" if not session_id else prompt
        return run_codex_member(
            member,
            full_prompt,
            workspace=workspace,
            session_id=session_id,
            on_delta=on_delta,
            on_tool=on_tool,
            stop_event=stop_event,
        )
    if member.provider in PROVIDERS:
        return run_native_member(
            member,
            prompt,
            workspace=workspace,
            base_settings=base_settings,
            sessions_dir=sessions_dir,
            system_instructions=system_instructions,
            on_delta=on_delta,
            on_tool=on_tool,
            stop_event=stop_event,
        )
    return RunResult(text="", error=f"unsupported provider {member.provider!r}")
