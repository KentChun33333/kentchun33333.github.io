"""Chats of kentc-breezeman: each chat is one kentc_agent main agent with its own session journal.

A run executes on a worker thread (the agent is synchronous). Agent events go through `WebEvents` to every
WebSocket subscriber of the chat, on the server's event loop. Stop is cooperative: the next streamed token or tool
start of the run raises `Aborted`, which the agent loop already settles consistently (as for Ctrl-C in the CLI).
A bash command that is already running finishes or times out first.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kentc_agent.adapters.documents import attach_document
from kentc_agent.adapters.llm import LLMError
from kentc_agent.adapters.session import MAX_REQUIREMENT_CHARS, Session
from kentc_agent.adapters.tools import CORE_TOOLS, ToolContext, ToolError
from kentc_agent.adapters.web_research import web_search_tool
from kentc_agent.agent import Aborted, Agent, Events, build_tools
from kentc_agent.config import STATE_DIR, Settings
from kentc_agent.context.compaction import CompactionError
from kentc_agent.ports import LLM
from kentc_agent.fsm_workflow import (
    NeedsAnswer,
    TERMINAL_STATES,
    Runner as WorkflowRunner,
    WorkflowError,
    find_workflow,
    load as load_workflow,
    resolve_inputs as resolve_workflow_inputs,
    workflow_dirs,
)
from kentc_agent.skills import FRONT_RE, NAME_RE, load_skills

from .dream import DREAM_MAX_CONSECUTIVE_ERRORS, DREAM_RETRY_SEC, apply_dream_error, run_dream
from .memory_store import MemoryStore, memory_hint
from .workspace import inside

logger = logging.getLogger(__name__)

CHAT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
ATTACHMENT = re.compile(r'<attachment path="([^"\n]*)">\n.*?\n</attachment>(?:\n\n)?', re.DOTALL)   # attach_document
ACTIVITY_LIMIT = 4000           # buffered live events per chat (consecutive deltas are merged into one)
TOOL_RESULT_PREVIEW = 4000      # characters of a tool result sent to the live panel
TITLE_CHARS = 80
# A chat's skill is its saved runtime instructions (`session.core`), one `## Skill: <name>` section from
# kentc_agent.skills.load_skills; restoring the session restores the skill text that was in effect.
SKILL_SECTION = re.compile(r"## Skill: ([a-z0-9]+(?:-[a-z0-9]+)*)\n")
TASK_STATUSES = ("open", "active", "done")
SCHEDULE_MAX_CONSECUTIVE_ERRORS = 5
SCHEDULE_MAX_BACKOFF_SEC = 3600.0


def _workflow_run_dir(workspace: Path, run_id: str) -> Path:
    if not run_id or run_id in (".", "..", "latest") or Path(run_id).name != run_id or "\\" in run_id:
        raise ValueError("invalid workflow run ID")
    run_dir = workspace.resolve() / STATE_DIR / "runs" / run_id
    if run_dir.resolve() != run_dir:
        raise ValueError("workflow run directory must not be a symlink")
    return run_dir


def _format_fsm_summary(wf_name: str, state: dict[str, Any], rel_run: str, max_cycles: int = 0) -> str:
    """Compact, high-signal Markdown summary card posted to chat when an FSM workflow settles."""
    status = str(state.get("status") or "DONE")
    cycles = int(state.get("cycles") or 0)
    cap = f"/{max_cycles}" if max_cycles else ""
    tokens = int(state.get("total_tokens") or 0)
    lines = [
        f"[FSM Workflow · {wf_name}] status={status} cycles={cycles}{cap} tokens={tokens:,} run_dir=`{rel_run}`",
    ]
    history = state.get("history") or []
    if isinstance(history, list) and history:
        hops = [f"{h.get('from')}({h.get('event')})" for h in history[-12:] if isinstance(h, dict)]
        final_to = history[-1].get("to") if isinstance(history[-1], dict) else status
        prefix = "… → " if len(history) > 12 else ""
        lines.append(f"- **Path**: `{prefix}{' → '.join(hops)} → {final_to}`")

    steps = state.get("steps") or {}
    if isinstance(steps, dict):
        triage_data = (steps.get("triage") or {}).get("data")
        if isinstance(triage_data, dict) and triage_data.get("task_id"):
            lines.append(f"- **Task**: `{triage_data.get('track', '')}` / `{triage_data.get('task_id')}`")
        critique_data = (steps.get("critique") or {}).get("data")
        if isinstance(critique_data, dict) and critique_data.get("verdict"):
            delta = str(critique_data.get("metric_delta") or "").strip().replace("\n", " ")[:220]
            lines.append(f"- **Critique**: `{critique_data.get('verdict')}`" + (f" — {delta}" if delta else ""))

    last_failure = state.get("last_failure")
    if isinstance(last_failure, dict):
        ev_list = last_failure.get("evidence") or []
        failed = [e for e in ev_list if isinstance(e, dict) and not e.get("passed")]
        names = ", ".join(str(e.get("name") or "validator") for e in failed) or "unknown"
        snippet = ""
        if failed:
            raw = str(failed[0].get("error") or failed[0].get("stdout") or failed[0].get("stderr") or "").strip()
            snippet = raw.splitlines()[-1][:180] if raw else ""
        lines.append(
            f"- **Last Failure**: `{last_failure.get('state')}` (attempt {last_failure.get('attempt')}) "
            f"failed `{names}`" + (f" — `{snippet}`" if snippet else "")
        )

    trace = state.get("trace") or []
    if status in ("PAUSE", "ESCALATE") and isinstance(trace, list) and trace:
        last_sys = next((t for t in reversed(trace) if isinstance(t, dict) and t.get("actor") == "SYS"), None)
        if last_sys and last_sys.get("event"):
            lines.append(f"- **Stop Reason**: `{last_sys['event']}`")

    return "\n".join(lines)


def _checkpoint_status(state: dict[str, Any]) -> str | None:
    status, current, in_flight = state.get("status"), state.get("current_state"), state.get("in_flight")
    if not isinstance(current, str) or not current:
        return None
    if in_flight is not None and (
        not isinstance(in_flight, dict) or in_flight.get("state") != current
    ):
        return None
    if in_flight is None:
        if status in TERMINAL_STATES:
            return status
        if status == "running" and current in TERMINAL_STATES:  # old two-write terminal transition
            return current
        waiting = state.get("waiting")
        if status == "waiting" and isinstance(waiting, dict) and waiting.get("step") == current:
            return status
    return "running" if status == "running" and current not in TERMINAL_STATES else None


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48] or "task"


def _normalize_requirements(raw: Any) -> list[str]:
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ValueError("requirements must be a list of strings")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = item.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    if sum(map(len, cleaned)) > MAX_REQUIREMENT_CHARS:
        raise ValueError(f"active requirements are limited to {MAX_REQUIREMENT_CHARS} characters in total")
    return cleaned


def list_skills(library: Path) -> list[dict[str, str]]:
    """The skill library's `<name>.md` files with their front-matter description (asset folders are skipped)."""
    out = []
    for path in sorted(library.glob("*.md")) if library.is_dir() else []:
        if not NAME_RE.match(path.stem):
            continue
        front = FRONT_RE.match(path.read_text(encoding="utf-8"))
        description = next((line.split(":", 1)[1].strip() for line in (front.group(0) if front else "").splitlines()
                            if line.startswith("description:")), "")
        out.append({"name": path.stem, "description": description})
    return out


class ChatBusy(RuntimeError):
    """A chat runs one prompt (or compaction) at a time."""


def text_of(content: Any) -> str:
    """Message content as text; image parts as a marker."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") if p.get("type") == "text" else f"[{p.get('type', 'part')}]"
                         for p in content if isinstance(p, dict))
    return ""


def split_attachments(text: str) -> tuple[str, list[str]]:
    """A journaled user prompt -> (what the user typed, attached paths); the attached text stays in the context view."""
    paths = ATTACHMENT.findall(text)
    return (ATTACHMENT.sub("", text).strip(), paths) if paths else (text, [])


def display_message(msg: dict[str, Any], mid: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"role": msg.get("role", ""), "content": text_of(msg.get("content"))}
    if mid is not None:
        out["id"] = mid
    if msg.get("reasoning_content"):
        out["reasoning"] = msg["reasoning_content"]
    if msg.get("tool_calls"):
        out["tool_calls"] = [{"id": c.get("id", ""), "name": c.get("function", {}).get("name", ""),
                              "arguments": c.get("function", {}).get("arguments", "")} for c in msg["tool_calls"]]
    if msg.get("tool_call_id"):
        out["tool_call_id"] = msg["tool_call_id"]
    return out


def read_journal(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


class WebEvents(Events):
    def __init__(self, chat: Chat) -> None:
        self.chat = chat

    def _check_stop(self) -> None:
        if self.chat.stop_requested.is_set():
            raise Aborted()

    def delta(self, agent: str, kind: str, text: str) -> None:
        self._check_stop()
        self.chat.publish({"type": "delta", "agent": agent, "kind": kind, "text": text})

    def tool_start(self, agent: str, name: str, args: dict[str, Any]) -> None:
        self._check_stop()
        self.chat.publish({"type": "tool_start", "agent": agent, "name": name, "args": args})

    def tool_end(self, agent: str, name: str, result: str, error: bool) -> None:
        self.chat.publish({"type": "tool_end", "agent": agent, "name": name, "error": error,
                           "result": result[:TOOL_RESULT_PREVIEW], "chars": len(result)})

    def compaction(self, agent: str, before: int, after: int) -> None:
        self.chat.publish({"type": "compaction", "agent": agent, "before": before, "after": after})

    def big_result(self, agent: str, tool: str, args: Any, routed: dict[str, Any], shown: int) -> None:
        self.chat.publish({"type": "big_result", "agent": agent, "tool": tool, "args": args, "routed": routed,
                           "shown": shown})

    def status(self, agent: str, text: str) -> None:
        self.chat.publish({"type": "status", "agent": agent, "text": text})

    def turn_end(self, agent: str, tokens: int, window: int) -> None:
        if agent == "main":
            self.chat.tokens, self.chat.window = tokens, window
        self.chat.publish({"type": "turn_end", "agent": agent, "tokens": tokens, "window": window})


class Chat:
    def __init__(self, runtime: Runtime, key: str, session: Session, workspace: Path | None = None) -> None:
        self.runtime = runtime
        self.key = key
        self.session = session
        self.workspace = (workspace or runtime.workspace).resolve()
        self.ctx = ToolContext(self.workspace, runtime.settings, runtime.llm, WebEvents(self))
        hint = memory_hint(runtime.workspace)
        initial_instructions = None if session.core.get("instructions") else hint
        self.agent = Agent(self.ctx, tools=build_tools(None, {**CORE_TOOLS, "web_search": web_search_tool()}),
                           session=session, instructions=initial_instructions)
        self.stop_requested = threading.Event()
        self.busy: str | None = None             # "chat" | "compact" while a worker runs
        self.tokens = 0
        self.window = 0
        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        self._activity: deque[dict[str, Any]] = deque(maxlen=ACTIVITY_LIMIT)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    # ------------------------------------------------------------------ events
    def publish(self, event: dict[str, Any]) -> None:
        """Buffer an event for late subscribers and fan it out on the server loop (callable from any thread)."""
        with self._lock:
            event = {**event, "seq": next(self._seq), "t": time.time()}
            last = self._activity[-1] if self._activity else None
            if (event["type"] == "delta" and last is not None and last["type"] == "delta"
                    and last["agent"] == event["agent"] and last["kind"] == event["kind"]):
                self._activity[-1] = {**last, "text": last["text"] + event["text"], "seq": event["seq"]}
            else:
                self._activity.append(dict(event))
        loop = self.runtime.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._fan_out, event)

    def _fan_out(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            queue.put_nowait(event)

    def subscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> dict[str, Any]:
        """Register on the loop thread; the snapshot's `seq` tells the client which queued events it already has."""
        with self._lock:
            self._subscribers.add(queue)
            activity = list(self._activity)
            seq = activity[-1]["seq"] if activity else 0
        return {"key": self.key, "session_id": self.session.id, "busy": self.busy, "tokens": self.tokens,
                "window": self.window, "activity": activity, "seq": seq, "skill": self.skill,
                "requirements": list(self.session.requirements)}

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    # ------------------------------------------------------------------ skill
    @property
    def skill(self) -> str | None:
        """The loaded skill's name; None without one (or when the saved instructions are not a single skill)."""
        m = SKILL_SECTION.match(self.session.core.get("instructions", ""))
        return m.group(1) if m else None

    def set_skill(self, name: str | None) -> None:
        """Load one skill (replacing any other) or none; takes effect from the next model call, history stays."""
        text = load_skills(self.runtime.skills, [name]) if name else ""
        hint = memory_hint(self.runtime.workspace)
        combined = f"{text.rstrip()}\n\n{hint}" if text else hint
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is running a {self.busy}; change the skill when it is idle")
            self.agent.system = self.agent._system_prompt(combined)   # journals the new instructions (session core)
            self.agent.set_tools(list(self.agent.tools.values()))  # recount the fixed prompt size
        self.publish({"type": "skill", "skill": name})

    # ------------------------------------------------------------------ requirements
    def set_requirement(self, text: str, *, active: bool = True) -> list[str]:
        """Pin or unpin one verbatim requirement on this chat's session (persists across compaction)."""
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is running a {self.busy}; change requirements when it is idle")
            self.session.set_requirement(text.strip(), active=active)
            self.tokens = self.agent.context_tokens()
            reqs = list(self.session.requirements)
        self.publish({"type": "requirements", "requirements": reqs})
        return reqs

    def sync_requirements(self, items: list[str]) -> list[str]:
        """Replace active session requirements with `items` (validated before mutating the journal)."""
        cleaned = _normalize_requirements(items)
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is running a {self.busy}; change requirements when it is idle")
            if self.session.requirements == cleaned:
                return list(self.session.requirements)
            for old in list(self.session.requirements):
                if old not in cleaned:
                    self.session.set_requirement(old, active=False)
            for req in cleaned:
                if req not in self.session.requirements:
                    self.session.set_requirement(req, active=True)
            self.tokens = self.agent.context_tokens()
            reqs = list(self.session.requirements)
        self.publish({"type": "requirements", "requirements": reqs})
        return reqs

    # ------------------------------------------------------------------ runs
    def send(
        self,
        text: str,
        attachments: list[str],
        *,
        pre_compact_ratio: float | None = None,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        for a in attachments:
            if not inside(self.workspace, a).is_file():
                raise ValueError(f"not a file: {a}")
        self._spawn(
            "chat",
            lambda: self._chat(text, attachments, pre_compact_ratio=pre_compact_ratio),
            on_complete=on_complete,
        )

    def compact(self, focus: str | None) -> None:
        self._spawn("compact", lambda: self._compact(focus))

    def run_workflow(
        self,
        workflow: str | Path | None = None,
        inputs: dict[str, Any] | None = None,
        *,
        prompt: str = "",
        answers: dict[str, str] | None = None,
        run_dir: Path | None = None,
        checkpoint: dict[str, Any] | None = None,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Run or resume a PromptLoop FSM workflow on the chat's worker thread."""
        if not workflow and checkpoint is None:
            raise ValueError("workflow or resume is required")
        if run_dir is None:
            run_dir = _workflow_run_dir(self.workspace, uuid.uuid4().hex)
        self._spawn(
            "workflow",
            lambda: self._run_workflow(
                workflow, inputs or {}, prompt=prompt.strip(), answers=answers or {},
                run_dir=run_dir, checkpoint=checkpoint,
            ),
            on_complete=on_complete,
        )

    def clear_context(self, scope: str = "all") -> dict[str, Any]:
        """Clear live messages, checkpoint, or both from the active context while keeping the journal."""
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is running a {self.busy}; wait until it is idle")
            self.session.clear_context(scope)
            self.tokens = self.agent.context_tokens()
        return self.context()

    def stop(self) -> None:
        if self.busy:
            self.stop_requested.set()
            self.publish({"type": "stopping"})

    def _spawn(
        self,
        kind: str,
        work: Callable[[], dict[str, Any]],
        *,
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is already running a {self.busy}")
            self.busy = kind
            self.stop_requested.clear()
        try:
            threading.Thread(
                target=self._worker,
                args=(kind, work, on_complete),
                name=f"breezeman-{self.key}",
                daemon=True,
            ).start()
        except RuntimeError:
            with self._lock:
                self.busy = None
            raise

    def _worker(
        self,
        kind: str,
        work: Callable[[], dict[str, Any]],
        on_complete: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        try:
            outcome = work()
        except Aborted:
            outcome = {"type": "aborted"}
        except (LLMError, ToolError, CompactionError, OSError, ValueError, RuntimeError) as e:
            outcome = {"type": "error", "message": str(e)}
        except Exception as e:  # noqa: BLE001 - any run failure must reach the browser, not end the thread silently
            outcome = {"type": "error", "message": f"{type(e).__name__}: {e}"}
        if on_complete is not None:
            try:
                on_complete(outcome)
            except Exception:  # noqa: BLE001 - callback errors must not suppress UI notifications
                logger.exception("worker completion callback failed for chat %s", self.key)
        with self._lock:
            self.busy = None
        self.publish({**outcome, "run": kind, "tokens": self.agent.context_tokens(), "window": self.window})

    def _chat(self, text: str, attachments: list[str], *, pre_compact_ratio: float | None = None) -> dict[str, Any]:
        self.publish({"type": "run_start", "run": "chat", "text": text, "attachments": attachments})
        if pre_compact_ratio is not None:
            try:
                window = self.agent.window
            except LLMError:
                window = 0
            if window > 0:
                fixed = self.agent.fixed_tokens
                dynamic_window = max(1, window - fixed)
                dynamic_tokens = max(0, self.agent.context_tokens() - fixed)
                if dynamic_tokens > int(dynamic_window * pre_compact_ratio):
                    self.agent._try_compact(force=True)
        parts = [attach_document(self.ctx, inside(self.workspace, a), None, label=a) for a in attachments]
        answer = self.agent.run("\n\n".join([*parts, text]))
        return {"type": "done", "answer": answer, "stopped": self.agent.stopped}

    def _compact(self, focus: str | None) -> dict[str, Any]:
        self.publish({"type": "run_start", "run": "compact", "text": "/compact" + (f" {focus}" if focus else ""),
                      "attachments": []})
        compacted = self.agent.compact(focus or None, force=True)
        return {"type": "compacted", "compacted": compacted}

    def _run_workflow(
        self,
        workflow: str | Path | None,
        inputs: dict[str, Any],
        *,
        prompt: str = "",
        answers: dict[str, str],
        run_dir: Path,
        checkpoint: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if checkpoint is not None:
            wf = load_workflow(Path(checkpoint["workflow"]))
            if checkpoint["current_state"] not in wf.states:
                raise WorkflowError("workflow no longer contains the checkpoint's current state")
            resolved_inputs = {**checkpoint["inputs"], **{k: str(v) for k, v in inputs.items()}}
            prompt = prompt or str(checkpoint.get("prompt") or "")
        else:
            assert workflow is not None
            path = workflow if isinstance(workflow, Path) else find_workflow(
                self.workspace, workflow, extra_dirs=self.runtime._workflow_extra_dirs(self.workspace),
            )
            wf = load_workflow(path)
            resolved_inputs = resolve_workflow_inputs(wf, {k: str(v) for k, v in inputs.items()})

        # Inject optional task prompt into instructions only when the workflow does not already template {{ prompt }}
        uses_prompt_var = "prompt" in wf.instructions and "{{ prompt" in wf.instructions
        if not uses_prompt_var:
            uses_prompt_var = any("{{ prompt" in str(st.spec.get("prompt") or "") for st in wf.steps)
        if prompt and not uses_prompt_var:
            extra = f"## Task Prompt\n{prompt}"
            if extra not in wf.instructions:
                wf.instructions = f"{wf.instructions.rstrip()}\n\n{extra}" if wf.instructions else extra
        hint = memory_hint(self.runtime.workspace)
        if hint not in wf.instructions:
            wf.instructions = f"{wf.instructions.rstrip()}\n\n{hint}" if wf.instructions else hint

        label = f"/workflow {wf.name}" + (f" --resume {run_dir.name}" if checkpoint is not None else "")
        self.publish({"type": "run_start", "run": "workflow", "text": label, "attachments": []})

        runner = WorkflowRunner(
            wf,
            self.ctx,
            resolved_inputs,
            run_dir,
            prompt=prompt,
            requirements=list(self.session.requirements),
            answers=answers,
        )
        try:
            state = runner.run()
        except NeedsAnswer as exc:
            summary = (
                f"[FSM Workflow · {wf.name}] status=waiting_human step={exc.gate['step']} "
                f"run_dir={run_dir.relative_to(self.workspace).as_posix()}"
            )
            self.session.append({"role": "assistant", "content": summary})
            return {"type": "paused", "status": "waiting_human", "waiting": exc.gate, "answer": summary,
                    "run_dir": str(run_dir)}
        finally:
            runner.close()

        rel_run = run_dir.relative_to(self.workspace).as_posix()
        status = str(state.get("status") or "DONE")
        cycles = int(state.get("cycles") or 0)
        summary = _format_fsm_summary(wf.name, state, rel_run, wf.runtime.max_cycles)
        self.session.append({"role": "assistant", "content": summary})
        if status == "DONE":
            return {"type": "done", "status": status, "answer": summary, "cycles": cycles, "run_dir": str(run_dir)}
        if status == "PAUSE":
            return {"type": "paused", "status": "paused", "answer": summary, "cycles": cycles, "run_dir": str(run_dir)}
        return {
            "type": "error",
            "message": f"workflow {wf.name} ended with status {status}",
            "answer": summary,
            "cycles": cycles,
            "run_dir": str(run_dir),
        }

    # ------------------------------------------------------------------ views
    def transcript(self) -> list[dict[str, Any]]:
        """The whole conversation from the journal (compaction drops history from the context, not the journal)."""
        path = self.session.path
        if path is None or not path.is_file():
            return []
        out = []
        for row in read_journal(path):
            if row.get("type") == "message" and isinstance(row.get("message"), dict):
                item = display_message(row["message"], row.get("id"))
                if item["role"] == "user":
                    item["content"], item["attachments"] = split_attachments(item["content"])
                out.append(item)
            elif row.get("type") == "compaction":
                out.append({"role": "compaction", "content": row.get("summary", "")})
        return out

    def context(self) -> dict[str, Any]:
        """What the main agent's next model call sees, for the searchable context panel."""
        s = self.session
        topics_error = ""
        try:
            topics = s.read_topics()
        except (OSError, ValueError) as e:
            topics, topics_error = {}, str(e)
        window = self.window
        if not window:
            try:
                window = self.agent.window
            except LLMError:
                window = 0
        return {
            "key": self.key, "session_id": s.id, "busy": self.busy,
            "tokens": self.agent.context_tokens(), "window": window,
            "system": self.agent.system,
            "persona": s.core.get("persona", ""), "instructions": s.core.get("instructions", ""),
            "skill": self.skill,
            "requirements": list(s.requirements),
            "checkpoint": s.summary or "",
            "topics": [{"slug": k, "text": v} for k, v in sorted(topics.items())], "topics_error": topics_error,
            "messages": [display_message(m) for m in s.context()],
            "tools": [{"name": t.name, "description": t.description, "parameters": t.parameters}
                      for t in self.agent.tools.values()],
        }

    def close(self) -> None:
        self.stop_requested.set()
        self.agent.close()


class Runtime:
    def __init__(self, workspace: Path, settings: Settings, llm: LLM, skills: Path | None = None) -> None:
        self.workspace = workspace
        self.settings = settings
        self.llm = llm
        self.skills = skills or Path(__file__).resolve().parents[2] / "skills"   # the project's skill library
        self.sessions_dir = workspace / STATE_DIR / "sessions"
        self.tasks_path = workspace / STATE_DIR / "tasks.json"
        self.memory_store = MemoryStore(workspace / "memory")
        self.loop: asyncio.AbstractEventLoop | None = None
        self._chats: dict[str, Chat] = {}
        self._lock = threading.Lock()
        self._tasks_lock = threading.Lock()
        self._dream_lock = threading.Lock()
        self._dream_busy = False
        self._recover_interrupted_tasks()

    def _recover_interrupted_tasks(self) -> None:
        """Settle durable workflow checkpoints; never replay uncertain occurrences on startup."""
        with self._tasks_lock:
            tasks = self._read_tasks()
            changed = False
            for task in tasks:
                sched = task.get("schedule")
                if not isinstance(sched, dict):
                    continue
                if sched.get("last_status") == "waiting_human" and "resumable_run_id" not in sched:
                    # Older versions recorded the exact directory but used an unrelated settlement token.
                    last_dir = sched.get("last_run_dir")
                    if isinstance(last_dir, str):
                        legacy_id = Path(last_dir).name
                        try:
                            _, checkpoint = self._workflow_checkpoint(task, sched, legacy_id, legacy=True)
                            if _checkpoint_status(checkpoint) == "waiting":
                                sched.update(workflow=checkpoint["workflow"], active_run_id=None,
                                             settled_run_id=legacy_id, resumable_run_id=legacy_id,
                                             enabled=False, next_run=None)
                                changed = True
                        except ValueError:
                            pass  # No exact valid legacy checkpoint; never fall back to scanning for a run.
                if sched.get("last_status") != "running":
                    continue
                run_id = sched.get("active_run_id")
                checkpoint_status = None
                if isinstance(run_id, str):
                    try:
                        _, checkpoint = self._workflow_checkpoint(task, sched, run_id)
                        checkpoint_status = _checkpoint_status(checkpoint)
                    except ValueError:
                        pass  # Missing, foreign, or invalid state is not evidence of a completed run.
                if checkpoint_status == "DONE":
                    outcome = {"type": "done"}
                elif checkpoint_status in ("waiting", "PAUSE"):
                    outcome = {"type": "paused", "status": "waiting_human" if checkpoint_status == "waiting" else "paused"}
                elif checkpoint_status == "ESCALATE":
                    outcome = {"type": "error", "message": "workflow ended with status ESCALATE"}
                else:
                    outcome = {"type": "interrupted", "resumable_run_id": run_id if checkpoint_status == "running" else None}
                self._settle_schedule(task, sched, outcome, time.time(), 60.0, SCHEDULE_MAX_CONSECUTIVE_ERRORS)
                changed = True
            if changed:
                self._write_tasks(tasks)

    def new_chat(self, workspace: Path | None = None) -> Chat:
        session = Session()
        session.path = self.sessions_dir / f"{session.id}.jsonl"
        chat = Chat(self, session.id, session, workspace=workspace)
        with self._lock:
            self._chats[chat.key] = chat
        return chat

    def chat(self, key: str) -> Chat:
        """An open chat, or a saved session resumed with a fresh main agent. KeyError when there is none."""
        if not CHAT_KEY.fullmatch(key):
            raise KeyError(key)
        with self._lock:
            if key in self._chats:
                return self._chats[key]
        path = self.sessions_dir / f"{key}.jsonl"
        if not path.is_file():
            raise KeyError(key)
        ws = self._workspace_for_chat(key)
        with self._lock:
            if key not in self._chats:
                self._chats[key] = Chat(self, key, Session.load(path), workspace=ws)
            return self._chats[key]

    def _workspace_for_chat(self, key: str) -> Path | None:
        with self._tasks_lock:
            tasks = self._read_tasks()
        task = next((t for t in tasks if t.get("chat_key") == key), None)
        if not task:
            return None
        try:
            ws = inside(self.workspace, task["folder"])
        except ValueError:
            return None
        return ws if ws.is_dir() else None

    def task_workspace(self, task_id: str) -> Path:
        with self._tasks_lock:
            tasks = self._read_tasks()
        task = next((t for t in tasks if t["id"] == task_id), None)
        if task is None:
            raise KeyError(task_id)
        return inside(self.workspace, task["folder"])

    def _workflow_checkpoint(
        self, task: dict[str, Any], sched: dict[str, Any], run_id: str, *, legacy: bool = False,
    ) -> tuple[Path, dict[str, Any]]:
        """Read only the exact checkpoint recorded for this task."""
        try:
            workspace = inside(self.workspace, task["folder"])
            run_dir = _workflow_run_dir(workspace, run_id)
            state_path = run_dir / "state.json"
            if sched.get("last_run_dir") != str(run_dir) or state_path.resolve() != state_path:
                raise ValueError("checkpoint is not owned by this task")
            if not state_path.is_file():
                raise ValueError("checkpoint does not exist")
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise ValueError(f"cannot read workflow checkpoint: {exc}") from None
        if (
            not isinstance(state, dict) or not isinstance(state.get("workflow"), str)
            or not Path(state["workflow"]).is_absolute() or not sched.get("workflow")
            or (not legacy and state["workflow"] != sched["workflow"])
            or not isinstance(state.get("inputs"), dict) or not isinstance(state.get("steps"), dict)
        ):
            raise ValueError("invalid workflow checkpoint for this task")
        return run_dir, state

    def list_chats(self) -> list[dict[str, Any]]:
        """Saved sessions with at least one message, plus open chats; newest first."""
        found: dict[str, dict[str, Any]] = {}
        if self.sessions_dir.is_dir():
            for path in self.sessions_dir.glob("*.jsonl"):
                if not CHAT_KEY.fullmatch(path.stem):
                    continue
                title, count = "", 0
                for row in read_journal(path):
                    if row.get("type") == "message":
                        count += 1
                        msg = row.get("message") or {}
                        if not title and msg.get("role") == "user":
                            title = " ".join(split_attachments(text_of(msg.get("content")))[0].split())[:TITLE_CHARS]
                if count:
                    found[path.stem] = {"key": path.stem, "title": title, "messages": count,
                                        "updated": path.stat().st_mtime}
        with self._lock:
            open_chats = list(self._chats.values())
        for chat in open_chats:
            entry = found.setdefault(chat.key, {"key": chat.key, "title": "", "messages": 0, "updated": time.time()})
            entry["open"] = True
            entry["busy"] = chat.busy
        return sorted(found.values(), key=lambda e: e["updated"], reverse=True)

    def close(self) -> None:
        with self._lock:
            chats = list(self._chats.values())
            self._chats.clear()
        for chat in chats:
            chat.close()

    def _read_tasks(self) -> list[dict[str, Any]]:
        if not self.tasks_path.is_file():
            return []
        try:
            data = json.loads(self.tasks_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        return [t for t in data if isinstance(t, dict) and isinstance(t.get("id"), str)] if isinstance(data, list) else []

    def _write_tasks(self, tasks: list[dict[str, Any]]) -> None:
        self.tasks_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.tasks_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.tasks_path)

    def _enrich_tasks(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        chats_by_key = {c["key"]: c for c in self.list_chats()}
        out = []
        for t in tasks:
            c = chats_by_key.get(t.get("chat_key", ""), {})
            out.append({**t, "busy": bool(c.get("busy")), "messages": int(c.get("messages") or 0)})
        return sorted(out, key=lambda t: t.get("updated", 0), reverse=True)

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._tasks_lock:
            tasks = self._read_tasks()
        return self._enrich_tasks(tasks)

    def create_task(self, name: str, folder: str = "") -> dict[str, Any]:
        clean = " ".join(name.split())
        if not clean:
            raise ValueError("task name is required")
        ws_real = self.workspace.resolve()
        with self._tasks_lock:
            tasks = self._read_tasks()
            used_folders = {t.get("folder") for t in tasks}
            if folder.strip():
                target = inside(self.workspace, folder.strip())
                if target.exists() and not target.is_dir():
                    raise ValueError(f"not a folder: {folder}")
                target.mkdir(parents=True, exist_ok=True)
                rel_folder = target.relative_to(ws_real).as_posix()
            else:
                slug = _slugify(clean)
                n = 1
                while True:
                    candidate = f"tasks/{slug}" if n == 1 else f"tasks/{slug}-{n}"
                    target = inside(self.workspace, candidate)
                    if candidate not in used_folders and not target.exists():
                        break
                    n += 1
                target.mkdir(parents=True, exist_ok=True)
                rel_folder = target.relative_to(ws_real).as_posix()
            chat = self.new_chat(workspace=target)
            now = time.time()
            task = {
                "id": uuid.uuid4().hex[:10],
                "name": clean[:120],
                "folder": rel_folder,
                "chat_key": chat.key,
                "status": "open",
                "created": now,
                "updated": now,
            }
            tasks.append(task)
            self._write_tasks(tasks)
        return self._enrich_tasks([task])[0]

    def _normalize_schedule(
        self, raw: Any, prev: dict[str, Any] | None, now: float, *, task_workspace: Path | None = None
    ) -> dict[str, Any] | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("schedule must be an object or null")
        enabled = bool(raw.get("enabled", False))
        try:
            interval_min = float(raw.get("interval_min", 60))
        except (TypeError, ValueError):
            raise ValueError("interval_min must be a number") from None
        if interval_min < 1:
            raise ValueError("interval_min must be at least 1 minute")
        prompt = str(raw.get("prompt") or "").strip()
        workflow = raw.get("workflow")
        if workflow is not None:
            if not isinstance(workflow, str):
                raise ValueError("schedule workflow must be a string or null")
            workflow = workflow.strip() or None
        wf_inputs = raw.get("inputs")
        if wf_inputs is None:
            wf_inputs = {}
        elif not isinstance(wf_inputs, dict):
            raise ValueError("schedule inputs must be an object")
        if workflow:
            try:
                ws = task_workspace or self.workspace
                path = find_workflow(ws, workflow, extra_dirs=self._workflow_extra_dirs(ws))
                wf_obj = load_workflow(path)
                resolve_workflow_inputs(wf_obj, {k: str(v) for k, v in wf_inputs.items()})
                workflow = str(path)
            except (OSError, WorkflowError) as exc:
                raise ValueError(f"invalid schedule workflow: {exc}") from None
        if enabled and not prompt and not workflow:
            raise ValueError("schedule prompt or workflow is required when enabled")
        skill = raw.get("skill")
        if skill is not None:
            if not isinstance(skill, str):
                raise ValueError("schedule skill must be a string or null")
            skill = skill.strip() or None
            if skill:
                load_skills(self.skills, [skill])
        last_run = prev.get("last_run") if isinstance(prev, dict) else None
        next_run = None
        if enabled:
            same_cfg = isinstance(prev, dict) and prev.get("enabled") and prev.get("interval_min") == interval_min
            next_run = prev.get("next_run") if same_cfg and isinstance(prev.get("next_run"), (int, float)) else now + interval_min * 60
        return {
            "enabled": enabled,
            "interval_min": interval_min,
            "prompt": prompt,
            "workflow": workflow,
            "inputs": dict(wf_inputs),
            "skill": skill,
            "last_run": last_run,
            "next_run": next_run,
            "consecutive_errors": 0,
            "last_status": None,
            "last_error": None,
            "last_run_dir": None,
            "active_run_id": None,
            "scheduled_for": None,
            "settled_run_id": None,
            "resumable_run_id": None,
        }

    def update_task(self, task_id: str, *, name: str | None = None, status: str | None = None,
                    schedule: Any = ..., requirements: Any = ...) -> dict[str, Any]:
        now = time.time()
        sync_target: tuple[str, list[str]] | None = None
        with self._tasks_lock:
            tasks = self._read_tasks()
            task = next((t for t in tasks if t["id"] == task_id), None)
            if task is None:
                raise KeyError(task_id)
            if name is not None:
                clean = " ".join(name.split())
                if not clean:
                    raise ValueError("task name cannot be empty")
                task["name"] = clean[:120]
            if status is not None:
                if status not in TASK_STATUSES:
                    raise ValueError(f"status must be one of {', '.join(TASK_STATUSES)}")
                task["status"] = status
            if schedule is not ...:
                try:
                    task_ws = inside(self.workspace, task["folder"])
                except ValueError:
                    task_ws = self.workspace
                task["schedule"] = self._normalize_schedule(schedule, task.get("schedule"), now, task_workspace=task_ws)
                if status is None:
                    if task["schedule"] and task["schedule"].get("enabled"):
                        task["status"] = "active"
                    elif task.get("status") == "active":
                        task["status"] = "open"
            if requirements is not ...:
                reqs = [] if requirements is None else _normalize_requirements(requirements)
                task["requirements"] = reqs
                sync_target = (task["chat_key"], reqs)
            task["updated"] = now
            self._write_tasks(tasks)
        if sync_target is not None:
            chat_key, reqs = sync_target
            try:
                self.chat(chat_key).sync_requirements(reqs)
            except (KeyError, ValueError, ChatBusy):
                pass
        return self._enrich_tasks([task])[0]

    @staticmethod
    def _apply_schedule_error(
        target: dict[str, Any],
        tsched: dict[str, Any],
        now: float,
        error_msg: str | None,
        retry_sec: float,
        max_consecutive_errors: int,
    ) -> None:
        errs = int(tsched.get("consecutive_errors") or 0) + 1
        tsched["consecutive_errors"] = errs
        tsched["last_error"] = error_msg
        if errs >= max_consecutive_errors:
            tsched["enabled"] = False
            tsched["next_run"] = None
            tsched["last_status"] = "paused_error"
            if target.get("status") == "active":
                target["status"] = "open"
        else:
            backoff = min(SCHEDULE_MAX_BACKOFF_SEC, retry_sec * (2 ** (errs - 1)))
            tsched["next_run"] = now + backoff if tsched.get("enabled") else None
            tsched["last_status"] = "error"

    def _settle_schedule(
        self, target: dict[str, Any], sched: dict[str, Any], outcome: dict[str, Any],
        now: float, retry_sec: float, max_consecutive_errors: int,
    ) -> None:
        kind = outcome.get("type")
        run_id = sched.get("active_run_id")
        sched.update(active_run_id=None, settled_run_id=run_id, resumable_run_id=None)
        if kind == "done":
            sched.update(consecutive_errors=0, last_error=None,
                         last_status="max_turns" if outcome.get("stopped") else "ok")
        elif kind == "paused":
            status = outcome.get("status") or "paused"
            sched.update(last_status=status, last_error=None, enabled=False, next_run=None)
            if status == "waiting_human":
                sched["resumable_run_id"] = run_id
            if target.get("status") == "active":
                target["status"] = "open"
        elif kind == "aborted":
            sched["last_status"] = "aborted"
        elif kind == "interrupted":
            sched.update(last_status="interrupted", resumable_run_id=outcome.get("resumable_run_id"))
        else:
            self._apply_schedule_error(
                target, sched, now, str(outcome.get("message") or "scheduled run failed"),
                retry_sec, max_consecutive_errors,
            )
        target["updated"] = max(float(target.get("updated") or 0), now)

    @staticmethod
    def _claimed_task(tasks: list[dict[str, Any]], task_id: str, run_id: str) -> dict[str, Any] | None:
        return next((
            task for task in tasks if task["id"] == task_id and isinstance(task.get("schedule"), dict)
            and task["schedule"].get("active_run_id") == run_id
        ), None)

    def _on_schedule_complete(
        self,
        task_id: str,
        outcome: dict[str, Any],
        *,
        run_id: str,
        now: float | None = None,
        retry_sec: float = 60.0,
        max_consecutive_errors: int = SCHEDULE_MAX_CONSECUTIVE_ERRORS,
        before_dispatch: dict[str, Any] | None = None,
    ) -> None:
        """Settle only the occurrence that still owns the persisted schedule claim."""
        ts = time.time() if now is None else now
        kind = outcome.get("type")
        with self._tasks_lock:
            tasks = self._read_tasks()
            target = self._claimed_task(tasks, task_id, run_id)
            if target is None:
                return
            sched = target["schedule"]
            if before_dispatch is not None and kind in ("deferred_busy", "resume_not_started"):
                target["schedule"] = before_dispatch
                if kind == "deferred_busy":
                    before_dispatch.update(next_run=ts + retry_sec, last_status=kind, last_error=None)
                    target["updated"] = max(float(target.get("updated") or 0), ts)
            else:
                if before_dispatch is not None:
                    sched["last_run"] = before_dispatch.get("last_run")
                self._settle_schedule(target, sched, outcome, ts, retry_sec, max_consecutive_errors)
            self._write_tasks(tasks)

    def tick_schedules(self, now: float | None = None, stagger_sec: float = 300.0,
                       retry_sec: float = 60.0,
                       max_consecutive_errors: int = SCHEDULE_MAX_CONSECUTIVE_ERRORS) -> list[str]:
        """Trigger at most one due task now and stagger remaining overdue tasks by `stagger_sec`."""
        explicit_now = now is not None
        now = time.time() if now is None else now
        with self._tasks_lock:
            tasks = self._read_tasks()
            due: list[dict[str, Any]] = []
            for t in tasks:
                sched = t.get("schedule")
                if not isinstance(sched, dict) or not sched.get("enabled") or sched.get("active_run_id"):
                    continue
                prompt = str(sched.get("prompt") or "").strip()
                workflow = str(sched.get("workflow") or "").strip()
                next_run = sched.get("next_run")
                if (prompt or workflow) and isinstance(next_run, (int, float)) and next_run <= now:
                    due.append(t)
            if not due:
                return []
            due.sort(key=lambda t: float(t["schedule"]["next_run"]))
            first = due[0]
            sched0 = first["schedule"]
            task_id = first["id"]
            run_id = uuid.uuid4().hex
            previous = dict(sched0)
            sched0.update(
                active_run_id=run_id, scheduled_for=sched0["next_run"], last_status="running",
                next_run=now + float(sched0.get("interval_min") or 60) * 60, last_run=now,
                last_run_dir=None, settled_run_id=None, resumable_run_id=None,
            )
            first["updated"] = max(float(first.get("updated") or 0), now)
            self._write_tasks(tasks)

        def on_done(outcome: dict[str, Any]) -> None:
            self._on_schedule_complete(
                task_id, outcome, run_id=run_id, now=now if explicit_now else None,
                retry_sec=retry_sec, max_consecutive_errors=max_consecutive_errors,
            )

        outcome: dict[str, Any]
        try:
            chat = self.chat(first["chat_key"])
            if chat.busy:
                raise ChatBusy
            skill = sched0.get("skill")
            if skill and chat.skill != skill:
                chat.set_skill(skill)
            reqs = first.get("requirements")
            if isinstance(reqs, list) and chat.session.requirements != reqs:
                chat.sync_requirements(reqs)
            prompt = str(sched0.get("prompt") or "").strip()
            workflow = str(sched0.get("workflow") or "").strip()
            raw_inputs = sched0.get("inputs")
            inputs = raw_inputs if isinstance(raw_inputs, dict) else {}
            workflow_path = None
            if workflow:
                workflow_path = Path(workflow)
                if not workflow_path.is_absolute():
                    # Bind old name-based schedules only after resolution and input validation succeed.
                    workflow_path = find_workflow(
                        chat.workspace, workflow, extra_dirs=self._workflow_extra_dirs(chat.workspace),
                    )
                    resolve_workflow_inputs(load_workflow(workflow_path), {k: str(v) for k, v in inputs.items()})
            with self._tasks_lock:
                tasks = self._read_tasks()
                claimed = self._claimed_task(tasks, task_id, run_id)
                if claimed is None:
                    return []
                if workflow_path is not None:
                    run_dir = _workflow_run_dir(chat.workspace, run_id)
                    run_dir.mkdir(parents=True)
                    claimed["schedule"].update(workflow=str(workflow_path), last_run_dir=str(run_dir))
                    self._write_tasks(tasks)
            if workflow_path is not None:
                chat.run_workflow(workflow_path, inputs, prompt=prompt, run_dir=run_dir, on_complete=on_done)
            else:
                chat.send(prompt, [], pre_compact_ratio=0.5, on_complete=on_done)
        except ChatBusy:
            outcome = {"type": "deferred_busy"}
        except Exception as exc:  # noqa: BLE001 - settle any dispatch failure for this claim
            outcome = {"type": "error", "message": str(exc)}
        else:
            if len(due) > 1:
                with self._tasks_lock:
                    tasks = self._read_tasks()
                    by_id = {task["id"]: task for task in tasks}
                    changed = False
                    for idx, extra in enumerate(due[1:], start=1):
                        target = by_id.get(extra["id"])
                        if (
                            target is not None and target.get("schedule") == extra["schedule"]
                            and target.get("updated") == extra.get("updated")
                        ):
                            target["schedule"]["next_run"] = now + idx * stagger_sec
                            target["updated"] = max(float(target.get("updated") or 0), now)
                            changed = True
                    if changed:
                        self._write_tasks(tasks)
            return [task_id]

        self._on_schedule_complete(
            task_id, outcome, run_id=run_id, now=now, retry_sec=retry_sec,
            max_consecutive_errors=max_consecutive_errors, before_dispatch=previous,
        )
        return []

    def delete_task(self, task_id: str) -> None:
        with self._tasks_lock:
            tasks = self._read_tasks()
            kept = [t for t in tasks if t["id"] != task_id]
            if len(kept) == len(tasks):
                raise KeyError(task_id)
            self._write_tasks(kept)

    def _workflow_extra_dirs(self, workspace: Path) -> tuple[Path, ...]:
        """Allow task-subfolder workspaces to resolve workflows saved in the root workspace."""
        ws_root = self.workspace.resolve()
        if workspace.resolve() == ws_root:
            return ()
        return (ws_root / STATE_DIR / "workflows", ws_root / "workflows")

    def list_workflows(self, workspace: Path | None = None) -> list[dict[str, Any]]:
        """List available PromptLoop YAML workflows visible to Breezeman."""
        ws = (workspace or self.workspace).resolve()
        ws_root = self.workspace.resolve()
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for d in workflow_dirs(ws, extra_dirs=self._workflow_extra_dirs(ws)):
            if not d.is_dir():
                continue
            for f in sorted([*d.glob("*.yaml"), *d.glob("*.yml")]):
                resolved = f.resolve()
                try:
                    wf = load_workflow(resolved)
                except WorkflowError:
                    continue
                if wf.name in seen:
                    continue
                seen.add(wf.name)
                in_ws = resolved.is_relative_to(ws_root)
                out.append({
                    "name": wf.name,
                    "description": wf.description.strip(),
                    "entry": wf.entry,
                    "states": list(wf.states.keys()),
                    "source": "workspace" if in_ws else "bundled",
                    "path": resolved.relative_to(ws_root).as_posix() if in_ws else str(resolved),
                    "resolved_path": str(resolved),
                    "inputs": {k: {"required": "default" not in v, "default": v.get("default"),
                                   "description": v.get("description", "")} for k, v in wf.inputs.items()},
                })
        return out

    def get_workflow(self, name: str, workspace: Path | None = None) -> dict[str, Any]:
        """Read a PromptLoop YAML workflow's raw content and parsed metadata."""
        ws = (workspace or self.workspace).resolve()
        ws_root = self.workspace.resolve()
        try:
            path = find_workflow(ws, name, extra_dirs=self._workflow_extra_dirs(ws)).resolve()
            wf = load_workflow(path)
        except WorkflowError as exc:
            raise KeyError(str(exc)) from None
        in_ws = path.is_relative_to(ws_root)
        return {
            "name": wf.name,
            "description": wf.description.strip(),
            "entry": wf.entry,
            "states": list(wf.states.keys()),
            "source": "workspace" if in_ws else "bundled",
            "path": path.relative_to(ws_root).as_posix() if in_ws else str(path),
            "content": path.read_text(encoding="utf-8"),
            "inputs": {k: {"required": "default" not in v, "default": v.get("default"),
                           "description": v.get("description", "")} for k, v in wf.inputs.items()},
        }

    def save_workflow(self, name: str, content: str) -> dict[str, Any]:
        """Validate and atomically save a PromptLoop YAML into `<workspace>/workflows/<name>.yaml`."""
        clean = name.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", clean):
            raise ValueError("workflow name must use letters, digits, hyphens or underscores (1-64 chars)")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("workflow YAML content cannot be empty")
        wf_dir = (self.workspace / "workflows").resolve()
        wf_dir.mkdir(parents=True, exist_ok=True)
        target = wf_dir / f"{clean}.yaml"
        tmp = wf_dir / f".{clean}.yaml.tmp"
        tmp.write_text(content.rstrip() + "\n", encoding="utf-8")
        try:
            load_workflow(tmp)
        except WorkflowError as exc:
            tmp.unlink(missing_ok=True)
            raise ValueError(str(exc)) from None
        tmp.replace(target)
        return self.get_workflow(clean)

    def delete_workflow(self, name: str) -> None:
        """Delete a workspace-level PromptLoop YAML (bundled defaults cannot be deleted)."""
        clean = name.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", clean):
            raise ValueError("invalid workflow name")
        target = (self.workspace / "workflows" / f"{clean}.yaml").resolve()
        if not target.is_file():
            raise KeyError(f"no workspace workflow {clean!r} (bundled defaults are read-only)")
        target.unlink()

    def run_task_workflow(
        self,
        task_id: str,
        *,
        workflow: str | None = None,
        inputs: dict[str, Any] | None = None,
        prompt: str = "",
        resume: str | None = None,
        answers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Start a new workflow, or resume the exact recorded scheduled occurrence."""
        with self._tasks_lock:
            task = next((t for t in self._read_tasks() if t["id"] == task_id), None)
        if task is None:
            raise KeyError(task_id)
        chat = self.chat(task["chat_key"])
        reqs = task.get("requirements")
        if isinstance(reqs, list) and not chat.busy and chat.session.requirements != reqs:
            chat.sync_requirements(reqs)
        if resume is None:
            chat.run_workflow(workflow, inputs, prompt=prompt, answers=answers)
        else:
            if workflow:
                raise ValueError("choose either a new workflow or a run ID to resume")
            with self._tasks_lock:
                tasks = self._read_tasks()
                task = next((t for t in tasks if t["id"] == task_id), None)
                if task is None:
                    raise KeyError(task_id)
                sched = task.get("schedule")
                if (
                    not isinstance(sched, dict) or sched.get("resumable_run_id") != resume
                    or sched.get("settled_run_id") != resume or sched.get("active_run_id")
                ):
                    raise ValueError("resume requires the task's recorded resumable run ID")
                if chat.busy:
                    raise ChatBusy(f"this chat is already running a {chat.busy}")
                run_dir, checkpoint = self._workflow_checkpoint(task, sched, resume)
                if _checkpoint_status(checkpoint) not in ("waiting", "running"):
                    raise ValueError("workflow checkpoint is not resumable")
                previous = dict(sched)
                sched.update(active_run_id=resume, last_status="running", settled_run_id=None, resumable_run_id=None)
                self._write_tasks(tasks)
            try:
                chat.run_workflow(
                    inputs=inputs, prompt=prompt, answers=answers, run_dir=run_dir, checkpoint=checkpoint,
                    on_complete=lambda outcome: self._on_schedule_complete(task_id, outcome, run_id=resume),
                )
            except Exception:  # the worker did not start; leave its checkpoint available to the operator
                self._on_schedule_complete(
                    task_id, {"type": "resume_not_started"}, run_id=resume, before_dispatch=previous,
                )
                raise
        return {"ok": True, "task_id": task_id, "chat_key": chat.key, "busy": chat.busy}

    def dream_status(self) -> dict[str, Any]:
        """Return current Dreaming scheduler config, status, active node counts, and byte volumes."""
        state = self.memory_store.read_dream_state()
        sched = dict(state["schedule"])
        active_nodes = self.memory_store.list_nodes(statuses={"active", "provisional"})
        archived_nodes = self.memory_store.list_nodes(statuses={"archived"}, tracks=("archive",))
        counts = {"fact": 0, "pattern": 0, "sim": 0, "archived": len(archived_nodes)}
        volumes = {"fact": 0, "pattern": 0, "sim": 0, "archived": 0}
        for n in active_nodes:
            if n.type in counts:
                counts[n.type] += 1
                path = self.memory_store.root / n.rel_path
                if path.is_file():
                    volumes[n.type] += path.stat().st_size
        for n in archived_nodes:
            path = self.memory_store.root / n.rel_path
            if path.is_file():
                volumes["archived"] += path.stat().st_size
        return {
            **sched,
            "busy": self._dream_busy,
            "counts": counts,
            "volumes": volumes,
            "index_exists": self.memory_store.index_path.is_file(),
        }

    def dream_nodes(self, q: str = "", track: str = "", include_archived: bool = False) -> list[dict[str, Any]]:
        """List and search user-level memory nodes for the Dreaming UI."""
        tracks: tuple[str, ...] = ("facts", "patterns", "sim", "archive") if include_archived else ("facts", "patterns", "sim")
        nodes = self.memory_store.list_nodes(tracks=tracks)
        needle = " ".join(q.split()).lower()
        clean_track = track.strip().lower()
        out: list[dict[str, Any]] = []
        for n in nodes:
            if clean_track == "archived":
                if n.status != "archived":
                    continue
            elif clean_track in ("fact", "pattern", "sim"):
                if n.type != clean_track or n.status == "archived":
                    continue
            elif not include_archived and n.status == "archived":
                continue
            if needle:
                hay = f"{n.id} {n.summary} {' '.join(n.tags)} {n.body}".lower()
                if needle not in hay:
                    continue
            path = self.memory_store.root / n.rel_path
            size = path.stat().st_size if path.is_file() else 0
            out.append({
                "id": n.id,
                "type": n.type,
                "summary": n.summary,
                "rel_path": n.rel_path,
                "tags": n.tags,
                "status": n.status,
                "confidence": n.confidence,
                "verified_count": n.verified_count,
                "updated_at": n.updated_at,
                "size": size,
            })
        return sorted(out, key=lambda item: (item["status"] == "archived", item["updated_at"]), reverse=False)

    def update_dream_schedule(self, *, enabled: bool | None = None,
                              interval_min: float | None = None) -> dict[str, Any]:
        """Update Dreaming schedule settings in `.dream_state.json`."""
        now = time.time()
        with self._dream_lock:
            state = self.memory_store.read_dream_state()
            sched = state["schedule"]
            if interval_min is not None:
                if interval_min < 1:
                    raise ValueError("interval_min must be at least 1 minute")
                sched["interval_min"] = float(interval_min)
            if enabled is not None:
                sched["enabled"] = bool(enabled)
            if sched.get("enabled"):
                sched["consecutive_errors"] = 0
                sched["last_error"] = None
                if not isinstance(sched.get("next_run"), (int, float)) or interval_min is not None:
                    sched["next_run"] = now + float(sched.get("interval_min") or 60) * 60
            else:
                sched["next_run"] = None
            self.memory_store.write_dream_state(state)
        return self.dream_status()

    def run_dream_now(
        self,
        *,
        now: float | None = None,
        retry_sec: float = DREAM_RETRY_SEC,
        max_consecutive_errors: int = DREAM_MAX_CONSECUTIVE_ERRORS,
    ) -> dict[str, Any]:
        """Run one Dreaming cycle synchronously; raises `ChatBusy` if already running."""
        if not self._dream_lock.acquire(blocking=False):
            raise ChatBusy("dreaming task is already running")
        self._dream_busy = True
        try:
            try:
                report = run_dream(
                    self.workspace,
                    self.llm,
                    now=now,
                    retry_sec=retry_sec,
                    max_consecutive_errors=max_consecutive_errors,
                )
            except Exception as exc:
                ts = time.time() if now is None else now
                state = self.memory_store.read_dream_state()
                apply_dream_error(
                    state["schedule"],
                    f"{type(exc).__name__}: {exc}",
                    ts,
                    retry_sec=retry_sec,
                    max_consecutive_errors=max_consecutive_errors,
                )
                self.memory_store.write_dream_state(state)
                raise
            return {"report": report.to_dict(), "status": self.dream_status()}
        finally:
            self._dream_busy = False
            self._dream_lock.release()

    def tick_dream(
        self,
        now: float | None = None,
        *,
        retry_sec: float = DREAM_RETRY_SEC,
        max_consecutive_errors: int = DREAM_MAX_CONSECUTIVE_ERRORS,
    ) -> bool:
        """Trigger the Dreaming Task if enabled and due."""
        now = time.time() if now is None else now
        if self._dream_busy:
            return False
        sched = self.memory_store.read_dream_state()["schedule"]
        next_run = sched.get("next_run")
        if not sched.get("enabled") or not isinstance(next_run, (int, float)) or next_run > now:
            return False
        try:
            self.run_dream_now(now=now, retry_sec=retry_sec, max_consecutive_errors=max_consecutive_errors)
            return True
        except ChatBusy:
            return False
        except Exception:  # noqa: BLE001 - error and backoff already recorded in .dream_state.json
            logger.exception("scheduled dreaming run failed")
            return False
