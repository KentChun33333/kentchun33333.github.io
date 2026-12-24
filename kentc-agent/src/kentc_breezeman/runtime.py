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
from kentc_agent.skills import FRONT_RE, NAME_RE, SkillError

from .dream import DREAM_MAX_CONSECUTIVE_ERRORS, DREAM_RETRY_SEC, apply_dream_error, run_dream
from .graphs import (
    append_graph_event,
    audit_write_scope,
    detect_run_verdict,
    git_dirty_paths,
    match_event_condition,
    run_post_hook,
    upstream_changed,
)
from .memory_store import MemoryStore, memory_hint
from .models import ModelRegistry
from .workspace import inside

logger = logging.getLogger(__name__)

CHAT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
ATTACHMENT = re.compile(r'<attachment path="([^"\n]*)">\n.*?\n</attachment>(?:\n\n)?', re.DOTALL)   # attach_document
ACTIVITY_LIMIT = 4000           # buffered live events per chat (consecutive deltas are merged into one)
TOOL_RESULT_PREVIEW = 4000      # characters of a tool result sent to the live panel
TITLE_CHARS = 80
# A chat's enabled skills live inside `session.core["instructions"]` as lightweight pointers (read once on demand).
# Legacy `## Skill: <name>` sections are still recognized when resuming older journals.
SKILL_SECTION = re.compile(r"## Skill: ([a-z0-9]+(?:-[a-z0-9]+)*)\n")
SKILL_POINTER_HEADER = "## Enabled Skills (read on demand)"
SKILL_POINTER_LINE = re.compile(r"^- `([a-z0-9]+(?:-[a-z0-9]+)*)`")
USER_SKILLS_DIR = Path.home() / ".config" / "kentc-agent" / "skills"
TASK_STATUSES = ("open", "active", "done")
SCHEDULE_MAX_CONSECUTIVE_ERRORS = 5
SCHEDULE_MAX_BACKOFF_SEC = 3600.0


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


def _skill_description(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    front = FRONT_RE.match(raw)
    return next(
        (line.split(":", 1)[1].strip() for line in (front.group(0) if front else "").splitlines()
         if line.startswith("description:")),
        "",
    )


def discover_skills(roots: list[tuple[str, Path]]) -> list[dict[str, str]]:
    """Discover skills across ordered `(source, dir)` roots (first match wins on duplicate names).

    Supports `<name>.md`, `<name>.skill.md`, `<name>/SKILL.md`, and `<name>/<name>.skill.md`.
    """
    found: dict[str, dict[str, str]] = {}
    seen_dirs: set[Path] = set()
    for source, raw_root in roots:
        root = raw_root.expanduser()
        if not root.is_dir():
            continue
        resolved_root = root.resolve()
        if resolved_root in seen_dirs:
            continue
        seen_dirs.add(resolved_root)
        candidates: list[tuple[str, Path]] = []
        for child in sorted(resolved_root.iterdir(), key=lambda p: p.name.casefold()):
            if child.is_file():
                if child.name.endswith(".skill.md"):
                    name = child.name[:-len(".skill.md")]
                    if NAME_RE.match(name):
                        candidates.append((name, child.resolve()))
                elif child.suffix == ".md":
                    name = child.stem
                    if NAME_RE.match(name):
                        candidates.append((name, child.resolve()))
            elif child.is_dir() and NAME_RE.match(child.name):
                for fname in ("SKILL.md", f"{child.name}.skill.md"):
                    nested = child / fname
                    if nested.is_file():
                        candidates.append((child.name, nested.resolve()))
                        break
        for name, path in candidates:
            if name in found:
                continue
            found[name] = {
                "name": name,
                "description": _skill_description(path),
                "source": source,
                "path": str(path),
                "filename": path.name,
            }
    return sorted(found.values(), key=lambda s: s["name"])


def list_skills(library: Path) -> list[dict[str, str]]:
    """Backwards-compatible single-directory skill listing."""
    return discover_skills([("kentc-agent", library)])


def format_skill_pointers(entries: list[dict[str, str]]) -> str:
    """Compact pointer-only instructions telling the agent to read each enabled skill once on demand."""
    if not entries:
        return ""
    lines = [
        SKILL_POINTER_HEADER,
        "The user enabled the following skill file(s) for this chat. Before answering or taking action "
        "covered by a skill, you MUST read its file with `read` (reading each skill once per conversation "
        "is enough; do not re-read a file you have already read):",
    ]
    for entry in entries:
        desc = f" — {entry['description']}" if entry.get("description") else ""
        lines.append(f"- `{entry['name']}`{desc} (`read`: `{entry['path']}`)")
    return "\n".join(lines)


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
    def __init__(
        self,
        runtime: Runtime,
        key: str,
        session: Session,
        workspace: Path | None = None,
        profile_id: str | None = None,
    ) -> None:
        self.runtime = runtime
        self.key = key
        self.session = session
        self.workspace = (workspace or runtime.workspace).resolve()
        wanted_profile = profile_id or runtime.models.chat_profile_id(key)
        try:
            prof, client = runtime.models.resolve(wanted_profile)
        except (KeyError, LLMError):
            prof, client = runtime.models.resolve(None)
        self.profile_id = prof.id
        self.ctx = ToolContext(
            self.workspace,
            prof.settings,
            client,
            WebEvents(self),
            allowed_read_roots=runtime.skill_read_roots(),
        )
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
    def set_write_scope(self, scopes: list[str] | None) -> tuple[Path, ...]:
        """Confine write/edit tools for this chat to the declared relative paths inside its workspace."""
        roots: list[Path] = []
        ws = self.workspace.resolve()
        for raw in scopes or ():
            clean = str(raw).strip()
            if not clean:
                continue
            target = (ws / clean).resolve()
            if not target.is_relative_to(ws):
                raise ValueError(f"write_scope {clean!r} escapes task workspace")
            roots.append(target)
        self.ctx.allowed_write_roots = tuple(roots)
        return self.ctx.allowed_write_roots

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
                "skills": self.skills, "model_profile": self.profile_id,
                "requirements": list(self.session.requirements)}

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    # ------------------------------------------------------------------ model profile
    def set_model(self, profile_id: str) -> dict[str, Any]:
        """Switch this chat's LLM provider profile while preserving conversation history."""
        prof, client = self.runtime.models.resolve(profile_id)
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is running a {self.busy}; switch models when it is idle")
            self.profile_id = prof.id
            self.ctx.settings = prof.settings
            self.ctx.llm = client
            self.agent.max_turns = prof.settings.max_turns
            health = self.runtime.models.health_for(prof, client)
            self.window = int(health.get("context") or 0) if health.get("online") else 0
            self.tokens = self.agent.context_tokens()
        self.runtime.models.set_chat_profile(self.key, prof.id)
        self.publish({
            "type": "model",
            "profile": prof.id,
            "model": health,
            "window": self.window,
            "tokens": self.tokens,
        })
        return {"profile": prof.id, "model": health}

    def sync_reloaded_model(self) -> bool:
        """Refresh an idle chat's LLM client and settings after `models.yaml` is reloaded."""
        try:
            prof, client = self.runtime.models.resolve(self.profile_id)
        except (KeyError, LLMError):
            try:
                prof, client = self.runtime.models.resolve(None)
            except (KeyError, LLMError):
                return False
        with self._lock:
            if self.busy:
                return False
            self.profile_id = prof.id
            self.ctx.settings = prof.settings
            self.ctx.llm = client
            self.agent.max_turns = prof.settings.max_turns
        return True

    # ------------------------------------------------------------------ skills (multi-select pointers)
    @property
    def skills(self) -> list[str]:
        """Enabled skill names parsed from saved instructions (pointer format or legacy inline format)."""
        text = self.session.core.get("instructions", "")
        if SKILL_POINTER_HEADER in text:
            section = text.split(SKILL_POINTER_HEADER, 1)[1].split("\n## ", 1)[0]
            found = [m.group(1) for line in section.splitlines() if (m := SKILL_POINTER_LINE.match(line.strip()))]
            if found:
                return list(dict.fromkeys(found))
        return list(dict.fromkeys(SKILL_SECTION.findall(text)))

    @property
    def skill(self) -> str | None:
        """First enabled skill name (or None), kept for single-skill callers."""
        names = self.skills
        return names[0] if names else None

    def set_skills(self, names: list[str]) -> list[str]:
        """Enable zero or more skills as read-on-demand pointers; takes effect from the next model call."""
        entries = self.runtime.resolve_skills(names)
        clean_names = [e["name"] for e in entries]
        pointer_text = format_skill_pointers(entries)
        hint = memory_hint(self.runtime.workspace)
        combined = f"{pointer_text}\n\n{hint}" if pointer_text else hint
        with self._lock:
            if self.busy:
                raise ChatBusy(f"this chat is running a {self.busy}; change skills when it is idle")
            self.ctx.allowed_read_roots = self.runtime.skill_read_roots()
            self.agent.system = self.agent._system_prompt(combined)   # journals the new instructions (session core)
            self.agent.set_tools(list(self.agent.tools.values()))  # recount the fixed prompt size
        self.publish({"type": "skill", "skills": clean_names, "skill": clean_names[0] if clean_names else None})
        return clean_names

    def set_skill(self, name: str | None) -> None:
        """Backwards-compatible single-skill setter."""
        self.set_skills([name] if name else [])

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
            "skills": self.skills,
            "model_profile": self.profile_id,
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
    def __init__(
        self,
        workspace: Path,
        settings: Settings,
        llm: LLM,
        skills: Path | None = None,
        *,
        models_config: Path | None = None,
        user_models_config: Path | None = None,
    ) -> None:
        self.workspace = workspace
        self._explicit_skills = skills is not None
        self.skills = skills or Path(__file__).resolve().parents[2] / "skills"   # the project's skill library
        self.models = ModelRegistry(
            workspace,
            settings,
            llm,
            models_config=models_config,
            user_config=user_models_config,
        )
        self.settings = self.models.profile().settings
        self.llm = llm
        try:
            _, default_llm = self.models.resolve()
            self.llm = default_llm
        except LLMError:
            pass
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

    def skill_roots(self) -> list[tuple[str, Path]]:
        """Ordered skill directories: workspace/Breezeman skills first, then kentc-agent library, then user config."""
        roots: list[tuple[str, Path]] = [
            ("workspace", self.workspace / "skills"),
            ("workspace", self.workspace / ".agents" / "skills"),
            ("kentc-agent", self.skills),
        ]
        if not self._explicit_skills:
            roots.append(("user", USER_SKILLS_DIR))
        return roots

    def skill_read_roots(self) -> tuple[Path, ...]:
        seen: list[Path] = []
        for _, root in self.skill_roots():
            p = root.expanduser().resolve()
            if p not in seen:
                seen.append(p)
        return tuple(seen)

    def list_skills(self) -> list[dict[str, str]]:
        return discover_skills(self.skill_roots())

    def resolve_skills(self, names: list[str]) -> list[dict[str, str]]:
        if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            raise SkillError("skill names must be a list of strings")
        by_name = {s["name"]: s for s in self.list_skills()}
        resolved: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw in names:
            name = raw.strip()
            if not name or name in seen:
                continue
            if not NAME_RE.match(name):
                raise SkillError(f"skill {name!r}: use lower-case words joined by -, e.g. document-extraction")
            if name not in by_name:
                raise SkillError(f"skill {name!r}: not found in configured skills folders")
            seen.add(name)
            resolved.append(by_name[name])
        return resolved

    def read_skill(self, name: str) -> dict[str, Any]:
        entries = self.resolve_skills([name])
        if not entries:
            raise SkillError(f"skill {name!r}: not found in configured skills folders")
        entry = entries[0]
        path = Path(entry["path"])
        text = path.read_text(encoding="utf-8")
        return {**entry, "text": text, "size": path.stat().st_size}

    def set_default_model(self, profile_id: str) -> dict[str, Any]:
        prof, client = self.models.resolve(profile_id)
        self.models.set_default(prof.id)
        self.settings = prof.settings
        self.llm = client
        return {"default": prof.id, "model": self.models.health_for(prof, client)}

    def reload_models(self) -> list[dict[str, Any]]:
        """Reload models.yaml and refresh runtime default client plus all idle open chats."""
        profiles = self.models.reload()
        try:
            prof, client = self.models.resolve()
            self.settings = prof.settings
            self.llm = client
        except (KeyError, LLMError):
            pass
        with self._lock:
            open_chats = list(self._chats.values())
        for chat in open_chats:
            chat.sync_reloaded_model()
        return profiles

    def _recover_interrupted_tasks(self) -> None:
        """Mark tasks that were mid-run at process exit as interrupted; never replay uncertain runs."""
        with self._tasks_lock:
            tasks = self._read_tasks()
            changed = False
            for task in tasks:
                sched = task.get("schedule")
                if not isinstance(sched, dict) or sched.get("last_status") != "running":
                    continue
                self._settle_schedule(
                    task, sched, {"type": "interrupted"}, time.time(), 60.0, SCHEDULE_MAX_CONSECUTIVE_ERRORS,
                )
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
        task_scope = self._write_scope_for_chat(key)
        with self._lock:
            if key not in self._chats:
                chat = Chat(self, key, Session.load(path), workspace=ws)
                if task_scope:
                    chat.set_write_scope(task_scope)
                self._chats[key] = chat
            return self._chats[key]

    def _write_scope_for_chat(self, key: str) -> list[str]:
        with self._tasks_lock:
            tasks = self._read_tasks()
        task = next((t for t in tasks if t.get("chat_key") == key), None)
        if not task or not isinstance(task.get("write_scope"), list):
            return []
        return [str(x).strip() for x in task["write_scope"] if str(x).strip()]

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
        if enabled and not prompt:
            raise ValueError("schedule prompt is required when enabled")
        skill = raw.get("skill")
        if skill is not None:
            if not isinstance(skill, str):
                raise ValueError("schedule skill must be a string or null")
            skill = skill.strip() or None
            if skill:
                self.resolve_skills([skill])
        context_mode = str(raw.get("context_mode") or "continuous").strip().lower()
        if context_mode not in ("continuous", "fresh"):
            raise ValueError("schedule context_mode must be 'continuous' or 'fresh'")
        trigger = str(raw.get("trigger") or "interval").strip().lower()
        if trigger not in ("interval", "on_upstream_change", "on_event"):
            raise ValueError("schedule trigger must be 'interval', 'on_upstream_change', or 'on_event'")
        when = str(raw.get("when") or "").strip() or None
        debounce_sec = max(0.0, float(raw.get("debounce_sec", 5.0)))
        fb_raw = raw.get("fallback_interval_min")
        fallback_interval_min = float(fb_raw) if fb_raw is not None else None
        depends_on = [str(x).strip() for x in (raw.get("depends_on") or []) if str(x).strip()]
        post_hook = raw.get("post_hook") if isinstance(raw.get("post_hook"), dict) else None
        watch_globs = [str(x).strip() for x in (raw.get("watch_globs") or []) if str(x).strip()]
        max_daily_runs = raw.get("max_daily_runs")
        if max_daily_runs is not None:
            max_daily_runs = int(max_daily_runs)
            if max_daily_runs < 1:
                raise ValueError("max_daily_runs must be >= 1")
        stale_cooldown_after = raw.get("stale_cooldown_after")
        if stale_cooldown_after is not None:
            stale_cooldown_after = int(stale_cooldown_after)
            if stale_cooldown_after < 1:
                raise ValueError("stale_cooldown_after must be >= 1")
        auto_revert_violations = bool(raw.get("auto_revert_violations", True))
        last_run = prev.get("last_run") if isinstance(prev, dict) else None
        next_run = None
        if enabled:
            if trigger == "on_event":
                if fallback_interval_min is not None and fallback_interval_min >= 1:
                    next_run = now + fallback_interval_min * 60
                else:
                    next_run = prev.get("next_run") if (isinstance(prev, dict) and prev.get("trigger") == "on_event") else None
            else:
                same_cfg = isinstance(prev, dict) and prev.get("enabled") and prev.get("base_interval_min", prev.get("interval_min")) == interval_min
                next_run = prev.get("next_run") if same_cfg and isinstance(prev.get("next_run"), (int, float)) else now + interval_min * 60
        return {
            "enabled": enabled,
            "interval_min": interval_min,
            "base_interval_min": interval_min,
            "prompt": prompt,
            "skill": skill,
            "context_mode": context_mode,
            "trigger": trigger,
            "when": when,
            "debounce_sec": debounce_sec,
            "fallback_interval_min": fallback_interval_min,
            "depends_on": depends_on,
            "post_hook": post_hook,
            "watch_globs": watch_globs,
            "max_daily_runs": max_daily_runs,
            "stale_cooldown_after": stale_cooldown_after,
            "auto_revert_violations": auto_revert_violations,
            "daily_run_date": prev.get("daily_run_date") if isinstance(prev, dict) else None,
            "daily_runs": int(prev.get("daily_runs") or 0) if isinstance(prev, dict) else 0,
            "stale_streak": int(prev.get("stale_streak") or 0) if isinstance(prev, dict) else 0,
            "last_verdict": prev.get("last_verdict") if isinstance(prev, dict) else None,
            "last_post_hook": prev.get("last_post_hook") if isinstance(prev, dict) else None,
            "pending_rerun": bool(prev.get("pending_rerun")) if isinstance(prev, dict) else False,
            "last_run": last_run,
            "next_run": next_run,
            "consecutive_errors": 0,
            "last_status": None,
            "last_error": None,
            "last_audit_violations": [],
            "active_run_id": None,
            "scheduled_for": None,
            "settled_run_id": None,
        }

    def update_task(self, task_id: str, *, name: str | None = None, status: str | None = None,
                    schedule: Any = ..., requirements: Any = ...,
                    graph: Any = ..., graph_role: Any = ..., write_scope: Any = ...) -> dict[str, Any]:
        now = time.time()
        sync_target: tuple[str, list[str]] | None = None
        scope_target: tuple[str, list[str]] | None = None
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
            if graph is not ...:
                task["graph"] = str(graph).strip() or None if graph is not None else None
            if graph_role is not ...:
                task["graph_role"] = str(graph_role).strip() or None if graph_role is not None else None
            if write_scope is not ...:
                cleaned = [str(x).strip() for x in (write_scope or []) if str(x).strip()]
                task["write_scope"] = cleaned
                scope_target = (task["chat_key"], cleaned)
            task["updated"] = now
            self._write_tasks(tasks)
        if sync_target is not None:
            chat_key, reqs = sync_target
            try:
                self.chat(chat_key).sync_requirements(reqs)
            except (KeyError, ValueError, ChatBusy):
                pass
        if scope_target is not None:
            chat_key, scopes = scope_target
            try:
                self.chat(chat_key).set_write_scope(scopes)
            except (KeyError, ValueError):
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
        pre_dirty: set[str] | None = None,
        run_started_at: float | None = None,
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
                write_scope = target.get("write_scope") if isinstance(target.get("write_scope"), list) else []
                try:
                    task_ws = inside(self.workspace, target["folder"])
                except ValueError:
                    task_ws = self.workspace
                if pre_dirty is not None and write_scope:
                    violations = audit_write_scope(
                        task_ws, write_scope, pre_dirty,
                        auto_revert=bool(sched.get("auto_revert_violations", True)),
                    )
                    sched["last_audit_violations"] = violations
                    if violations:
                        sched["last_status"] = "scope_violation"
                        sched["last_error"] = f"write_scope violation: {', '.join(violations[:3])}"
                stale_limit = sched.get("stale_cooldown_after")
                verdict: str | None = None
                hook_res: dict[str, Any] = {}
                if kind == "done" and run_started_at is not None and (write_scope or sched.get("post_hook")):
                    hook_res = run_post_hook(task_ws, write_scope, sched.get("post_hook"), run_started_at)
                    verdict = hook_res.get("verdict")
                    sched["last_verdict"] = verdict
                    if hook_res.get("ran"):
                        sched["last_post_hook"] = hook_res
                    if stale_limit:
                        base_iv = float(sched.get("base_interval_min") or sched.get("interval_min") or 60)
                        if verdict == "KEEP":
                            sched["stale_streak"] = 0
                            sched["interval_min"] = base_iv
                            if sched.get("enabled") and sched.get("trigger") != "on_event":
                                sched["next_run"] = ts + base_iv * 60
                        elif verdict == "REJECT":
                            streak = int(sched.get("stale_streak") or 0) + 1
                            sched["stale_streak"] = streak
                            if streak >= int(stale_limit):
                                cooled = min(base_iv * 4.0, float(sched.get("interval_min") or base_iv) * 2.0)
                                sched["interval_min"] = cooled
                                if sched.get("enabled") and sched.get("trigger") != "on_event":
                                    sched["next_run"] = ts + cooled * 60
                # Coalesced rerun if an upstream event arrived while this node was running
                if sched.get("pending_rerun") and sched.get("enabled"):
                    sched["pending_rerun"] = False
                    sched["next_run"] = ts + float(sched.get("debounce_sec") or 5.0)
                elif sched.get("trigger") == "on_event":
                    fb = sched.get("fallback_interval_min")
                    sched["next_run"] = (ts + float(fb) * 60) if (sched.get("enabled") and fb) else None
                # Emit persistent GraphEvent & wake downstream `on_event` nodes
                gname = target.get("graph")
                if gname and kind == "done":
                    ev = append_graph_event(self.workspace, gname, {
                        "node": target["name"],
                        "kind": "verdict" if verdict else "run_completed",
                        "verdict": verdict,
                        "artifact": hook_res.get("artifact"),
                        "status": sched.get("last_status"),
                    })
                    for ds in tasks:
                        if ds.get("graph") != gname or ds["id"] == target["id"]:
                            continue
                        ds_sched = ds.get("schedule")
                        if not isinstance(ds_sched, dict) or not ds_sched.get("enabled"):
                            continue
                        if ds_sched.get("trigger") != "on_event":
                            continue
                        deps = ds_sched.get("depends_on") or []
                        if target["name"] not in deps:
                            continue
                        if not match_event_condition(ds_sched.get("when"), ev):
                            continue
                        if ds_sched.get("active_run_id"):
                            ds_sched["pending_rerun"] = True
                        else:
                            ds_sched["next_run"] = ts + float(ds_sched.get("debounce_sec") or 5.0)
                            ds_sched["last_status"] = "event_queued"
            self._write_tasks(tasks)

    def tick_schedules(self, now: float | None = None, stagger_sec: float = 300.0,
                       retry_sec: float = 60.0,
                       max_consecutive_errors: int = SCHEDULE_MAX_CONSECUTIVE_ERRORS) -> list[str]:
        """Trigger at most one due task now and stagger remaining overdue tasks by `stagger_sec`."""
        explicit_now = now is not None
        now = time.time() if now is None else now
        today_utc = time.strftime("%Y-%m-%d", time.gmtime(now))
        with self._tasks_lock:
            tasks = self._read_tasks()
            due: list[dict[str, Any]] = []
            skipped_changed = False
            for t in tasks:
                sched = t.get("schedule")
                if not isinstance(sched, dict) or not sched.get("enabled") or sched.get("active_run_id"):
                    continue
                prompt = str(sched.get("prompt") or "").strip()
                next_run = sched.get("next_run")
                if not (prompt and isinstance(next_run, (int, float)) and next_run <= now):
                    continue
                # 1. Daily run budget guard
                max_daily = sched.get("max_daily_runs")
                runs_today = int(sched.get("daily_runs") or 0) if sched.get("daily_run_date") == today_utc else 0
                if isinstance(max_daily, int) and max_daily > 0 and runs_today >= max_daily:
                    sched["last_status"] = "budget_reached"
                    sched["next_run"] = now + float(sched.get("interval_min") or 60) * 60
                    t["updated"] = max(float(t.get("updated") or 0), now)
                    skipped_changed = True
                    continue
                # 2. Event-driven upstream freshness guard (zero-token skip when nothing changed)
                if sched.get("trigger") == "on_upstream_change" and sched.get("watch_globs") and not sched.get("_manual_once"):
                    try:
                        tws = inside(self.workspace, t["folder"])
                    except ValueError:
                        tws = self.workspace
                    if not upstream_changed(tws, sched["watch_globs"], sched.get("last_run")):
                        sched["last_status"] = "skipped_idle"
                        sched["next_run"] = now + float(sched.get("interval_min") or 60) * 60
                        t["updated"] = max(float(t.get("updated") or 0), now)
                        skipped_changed = True
                        continue
                due.append(t)
            if not due:
                if skipped_changed:
                    self._write_tasks(tasks)
                return []
            due.sort(key=lambda t: float(t["schedule"]["next_run"]))
            first = due[0]
            sched0 = first["schedule"]
            task_id = first["id"]
            run_id = uuid.uuid4().hex
            previous = dict(sched0)
            runs_today = int(sched0.get("daily_runs") or 0) if sched0.get("daily_run_date") == today_utc else 0
            if sched0.get("trigger") == "on_event":
                fb = sched0.get("fallback_interval_min")
                post_claim_next = (now + float(fb) * 60) if fb else None
            else:
                post_claim_next = now + float(sched0.get("interval_min") or 60) * 60
            sched0.update(
                active_run_id=run_id, scheduled_for=sched0["next_run"], last_status="running",
                next_run=post_claim_next, last_run=now,
                daily_run_date=today_utc, daily_runs=runs_today + 1,
                last_run_dir=None, settled_run_id=None, resumable_run_id=None,
            )
            first["updated"] = max(float(first.get("updated") or 0), now)
            self._write_tasks(tasks)

        write_scope = first.get("write_scope") if isinstance(first.get("write_scope"), list) else []
        try:
            task_ws = inside(self.workspace, first["folder"])
        except ValueError:
            task_ws = self.workspace
        pre_dirty = git_dirty_paths(task_ws) if write_scope else None
        run_started_at = time.time()

        def on_done(outcome: dict[str, Any]) -> None:
            self._on_schedule_complete(
                task_id, outcome, run_id=run_id, now=now if explicit_now else None,
                retry_sec=retry_sec, max_consecutive_errors=max_consecutive_errors,
                pre_dirty=pre_dirty, run_started_at=run_started_at,
            )

        outcome: dict[str, Any]
        try:
            chat = self.chat(first["chat_key"])
            if chat.busy:
                raise ChatBusy
            skill = sched0.get("skill")
            if skill and skill not in chat.skills:
                chat.set_skills([skill])
            reqs = first.get("requirements")
            if isinstance(reqs, list) and chat.session.requirements != reqs:
                chat.sync_requirements(reqs)
            if write_scope:
                chat.set_write_scope(write_scope)
            if sched0.get("context_mode") == "fresh":
                chat.clear_context("all")
            prompt = str(sched0.get("prompt") or "").strip()
            with self._tasks_lock:
                tasks = self._read_tasks()
                claimed = self._claimed_task(tasks, task_id, run_id)
                if claimed is None:
                    return []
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

    def trigger_graph_node_now(self, graph_name: str, node_id: str) -> dict[str, Any]:
        """Manually queue 1 immediate cycle of a graph node (even if paused or event-driven)."""
        now = time.time()
        with self._tasks_lock:
            tasks = self._read_tasks()
            target = next((t for t in tasks if t.get("graph") == graph_name and t.get("name") == node_id), None)
            if target is None:
                raise KeyError(f"node {node_id!r} not found in graph {graph_name!r}")
            sched = target.get("schedule")
            if not isinstance(sched, dict):
                raise ValueError(f"node {node_id!r} has no schedule")
            if sched.get("active_run_id"):
                sched["pending_rerun"] = True
                self._write_tasks(tasks)
                return {"queued": True, "already_running": True, "task_id": target["id"]}
            was_enabled = bool(sched.get("enabled"))
            sched["enabled"] = True
            sched["next_run"] = now - 1.0
            if sched.get("trigger") == "on_upstream_change":
                sched["_manual_once"] = True
            self._write_tasks(tasks)
        started = self.tick_schedules(now=now)
        if not was_enabled:
            with self._tasks_lock:
                tasks = self._read_tasks()
                t = next((x for x in tasks if x["id"] == target["id"]), None)
                if t and isinstance(t.get("schedule"), dict):
                    t["schedule"]["enabled"] = False
                    t["schedule"].pop("_manual_once", None)
                    self._write_tasks(tasks)
        return {"started": target["id"] in started, "task_id": target["id"]}

    def delete_task(self, task_id: str) -> None:
        with self._tasks_lock:
            tasks = self._read_tasks()
            kept = [t for t in tasks if t["id"] != task_id]
            if len(kept) == len(tasks):
                raise KeyError(task_id)
            self._write_tasks(kept)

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
