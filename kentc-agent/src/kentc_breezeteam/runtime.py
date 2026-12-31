"""TeamRuntime: orchestrates multi-agent group chat (@mention + bounded relay), Jira dispatch, and live events."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kentc_agent.adapters.session import Session
from kentc_agent.config import Settings

from .catalog import (
    DEFAULT_PERSONAS_DIR,
    DEFAULT_SKILLS_DIR,
    list_native_personas,
    list_native_skills,
    read_native_persona,
    read_native_skill,
)
from .files import BREEZETEAM_STATE_DIR, list_tree_dir, read_file_preview
from .models import ChatMessage, TeamMember, Ticket
from .runners import RunResult, probe_providers, run_member_turn
from .store import TeamStore

_CODE_FENCE_RE = re.compile(r"```.*?```|`[^`\n]+`", re.DOTALL)
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([a-zA-Z][a-zA-Z0-9_-]{0,31})\b")
_VERDICT_RE = re.compile(r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?VERDICT(?:\*\*)?\s*:\s*(?:\*\*)?(APPROVE|REVISE)(?:\*\*)?\b")

PROVIDER_MENTION_ALIASES: dict[str, tuple[str, ...]] = {
    "antigravity_cli": ("agy", "antigravity"),
    "codex_cli": ("codex",),
    "openai": ("local", "local_agent", "openai"),
    "qwen38": ("local", "qwen", "qwen38"),
    "openrouter": ("openrouter",),
    "chatgpt": ("chatgpt", "gpt"),
}

RunnerFn = Callable[..., RunResult]


def parse_verdict(text: str) -> str:
    """Return the final explicit `VERDICT: APPROVE` or `VERDICT: REVISE` line outside code fences, else ''."""
    cleaned = _CODE_FENCE_RE.sub(" ", text or "")
    matches = _VERDICT_RE.findall(cleaned)
    return matches[-1].upper() if matches else ""


def build_mention_aliases(members: list[TeamMember]) -> dict[str, list[str]]:
    """Map provider/engine handles (e.g. `agy`, `codex`, `local`) to matching enabled member IDs."""
    aliases: dict[str, list[str]] = {}
    for m in members:
        if not m.enabled:
            continue
        for handle in PROVIDER_MENTION_ALIASES.get(m.provider, ()):
            bucket = aliases.setdefault(handle, [])
            if m.id not in bucket:
                bucket.append(m.id)
    return aliases


def parse_mentions(
    text: str,
    valid_ids: list[str],
    *,
    allow_all: bool = True,
    aliases: dict[str, list[str]] | None = None,
) -> list[str]:
    """Extract ordered, deduplicated valid member IDs mentioned with `@handle` (ID or provider alias) outside code blocks."""
    cleaned = _CODE_FENCE_RE.sub(" ", text or "")
    valid_set = set(valid_ids)
    alias_map = {k.lower(): [mid for mid in v if mid in valid_set] for k, v in (aliases or {}).items()}
    out: list[str] = []
    seen: set[str] = set()
    for match in _MENTION_RE.finditer(cleaned):
        handle = match.group(1).lower()
        if allow_all and handle == "all":
            for mid in valid_ids:
                if mid not in seen:
                    seen.add(mid)
                    out.append(mid)
            continue
        if handle in valid_set:
            if handle not in seen:
                seen.add(handle)
                out.append(handle)
            continue
        for mid in alias_map.get(handle, ()):
            if mid not in seen:
                seen.add(mid)
                out.append(mid)
    return out


class MemberBusy(RuntimeError):
    """Raised when attempting to dispatch a turn to an already-running member."""


class TeamRuntime:
    """In-process multi-agent coordinator: Jira board + group chat + pluggable provider runners."""

    def __init__(
        self,
        workspace: Path,
        base_settings: Settings,
        *,
        config_path: Path | None = None,
        runner: RunnerFn | None = None,
        skills_dir: Path | None = None,
        personas_dir: Path | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.base_settings = base_settings
        self.skills_dir = (skills_dir or DEFAULT_SKILLS_DIR).expanduser().resolve()
        self.personas_dir = (personas_dir or DEFAULT_PERSONAS_DIR).expanduser().resolve()
        self.store = TeamStore(self.workspace, config_path=config_path)
        self._runner: RunnerFn = runner or run_member_turn

        self._lock = threading.RLock()
        self._busy_members: set[str] = set()
        self._stop_events: dict[str, threading.Event] = {}
        self._crosscheck_stops: set[threading.Event] = set()
        self._threads: set[threading.Thread] = set()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    # ------------------------------------------------------------------ pub/sub
    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> tuple[dict[str, Any], asyncio.Queue[dict[str, Any]]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add(q)
        return self.snapshot(), q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        loop = self._loop
        with self._lock:
            subs = list(self._subscribers)
        if not subs or loop is None or loop.is_closed():
            return

        def _deliver() -> None:
            for q in subs:
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    try:
                        q.get_nowait()
                        q.put_nowait(event)
                    except (asyncio.QueueEmpty, asyncio.QueueFull):
                        pass

        try:
            loop.call_soon_threadsafe(_deliver)
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ state & roster
    def snapshot(self) -> dict[str, Any]:
        cfg = self.store.config()
        with self._lock:
            busy = set(self._busy_members)
        return {
            "workspace": str(self.workspace),
            "workspace_name": self.workspace.name,
            "config_path": str(self.store.config_path),
            "team": {
                "name": cfg.name,
                "max_relay_depth": cfg.max_relay_depth,
            },
            "members": [
                m.public_dict(busy=(m.id in busy), session_id=self.store.get_member_session(m.id))
                for m in cfg.members
            ],
            "rooms": self.store.list_rooms(),
            "active_room": self.store.active_room(),
            "tickets": [t.to_dict() for t in self.store.list_tickets()],
            "messages": [m.to_dict() for m in self.store.list_messages()],
        }

    # ------------------------------------------------------------------ rooms, files & context inspector
    def active_room_root(self, room_id: str = "") -> Path:
        room = self.store.get_room(room_id) if room_id else self.store.active_room()
        folder = str(room.get("folder") or ".")
        if folder in (".", "./", ""):
            return self.workspace
        p = (self.workspace / folder).resolve()
        if not p.is_relative_to(self.workspace):
            return self.workspace
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _room_switch_payload(self) -> dict[str, Any]:
        room = self.store.active_room()
        rid = room["id"]
        with self._lock:
            busy = set(self._busy_members)
        return {
            "type": "rooms_updated",
            "rooms": self.store.list_rooms(),
            "active_room": room,
            "messages": [m.to_dict() for m in self.store.list_messages(room_id=rid)],
            "members": [
                m.public_dict(busy=(m.id in busy), session_id=self.store.get_member_session(m.id, room_id=rid))
                for m in self.store.list_members()
            ],
        }

    def create_room(self, *, name: str, folder: str = "") -> dict[str, Any]:
        room = self.store.create_room(name=name, folder=folder)
        self.publish(self._room_switch_payload())
        return room

    def select_room(self, room_id: str) -> dict[str, Any]:
        room = self.store.select_room(room_id)
        self.publish(self._room_switch_payload())
        return room

    def delete_room(self, room_id: str) -> None:
        self.store.delete_room(room_id)
        self.publish(self._room_switch_payload())

    def list_tree(self, *, scope: str = "room", room_id: str = "", rel: str = "") -> dict[str, Any]:
        use_root = scope == "root"
        base = self.workspace if use_root else self.active_room_root(room_id)
        entries = list_tree_dir(self.workspace, base, rel=rel)
        return {
            "scope": "root" if use_root else "room",
            "base": "." if base == self.workspace else base.relative_to(self.workspace).as_posix(),
            "path": (rel or "").strip().strip("/"),
            "entries": entries,
        }

    def read_file(self, rel: str, *, scope: str = "root", room_id: str = "") -> dict[str, Any]:
        base = self.workspace if scope == "root" else self.active_room_root(room_id)
        return read_file_preview(self.workspace, rel, base_root=base)

    # ------------------------------------------------------------------ native skills & personas (per-room team config)
    def team_config_snapshot(self, room_id: str = "") -> dict[str, Any]:
        """Return native kentc-agent skills/personas catalog + each member's assignments in `room_id`."""
        room = self.store.get_room(room_id) if room_id.strip() else self.store.active_room()
        rid = room["id"]
        skills = list_native_skills(self.skills_dir)
        personas = list_native_personas(self.personas_dir)
        room_cfg = self.store.get_room_team_config(room_id=rid)
        members_out: list[dict[str, Any]] = []
        for m in self.store.list_members():
            mc = room_cfg.get(m.id) or {"persona": "", "skills": []}
            members_out.append({
                "id": m.id,
                "name": m.name,
                "role": m.role,
                "provider": m.provider,
                "color": m.color,
                "enabled": m.enabled,
                "persona": mc["persona"],
                "skills": list(mc["skills"]),
            })
        return {
            "room": room,
            "skills_dir": str(self.skills_dir),
            "personas_dir": str(self.personas_dir),
            "catalog": {
                "skills": skills,
                "personas": personas,
            },
            "members": members_out,
        }

    def update_member_room_config(
        self,
        member_id: str,
        *,
        persona: str | None = None,
        skills: list[str] | None = None,
        room_id: str = "",
    ) -> dict[str, Any]:
        """Assign native persona and/or native skills to `member_id` for a specific room."""
        member = self.store.member(member_id)
        room = self.store.get_room(room_id) if room_id.strip() else self.store.active_room()
        rid = room["id"]

        clean_persona: str | None = None
        if persona is not None:
            cand = str(persona).strip()
            if cand:
                valid_personas = {p["id"] for p in list_native_personas(self.personas_dir)}
                if cand not in valid_personas:
                    raise ValueError(f"unknown native persona {cand!r}")
            clean_persona = cand

        clean_skills: list[str] | None = None
        if skills is not None:
            if not isinstance(skills, list) or any(not isinstance(x, str) for x in skills):
                raise ValueError("skills must be a list of skill names")
            valid_skills = {s["name"] for s in list_native_skills(self.skills_dir)}
            deduped: list[str] = []
            for raw_name in skills:
                name = raw_name.strip()
                if not name:
                    continue
                if name not in valid_skills:
                    raise ValueError(f"unknown native skill {name!r}")
                if name not in deduped:
                    deduped.append(name)
            clean_skills = deduped

        self.store.set_member_room_config(
            member.id,
            persona=clean_persona,
            skills=clean_skills,
            room_id=rid,
        )
        snap = self.team_config_snapshot(room_id=rid)
        self.publish({
            "type": "team_config_updated",
            "room_id": rid,
            "member_id": member.id,
            "team_config": snap,
        })
        self.publish({"type": "context_updated", "room_id": rid, "member_id": member.id})
        return snap

    def _member_room_config_sig(self, member_id: str, room_id: str) -> str:
        cfg = self.store.get_member_room_config(member_id, room_id=room_id)
        return json.dumps(cfg, sort_keys=True, ensure_ascii=False)

    def _build_persona_and_skills_sections(self, member_id: str, room_id: str) -> list[str]:
        cfg = self.store.get_member_room_config(member_id, room_id=room_id)
        sections: list[str] = []
        persona_id = str(cfg.get("persona") or "").strip()
        if persona_id:
            try:
                entry, body = read_native_persona(persona_id, self.personas_dir)
                sections.append(
                    f"## Assigned Persona (`{entry['id']}`)\n"
                    f"Follow this persona's identity, tone, boundaries, and domain rules:\n\n{body}"
                )
            except ValueError:
                pass
        skill_names = list(cfg.get("skills") or [])
        if skill_names:
            loaded_blocks: list[str] = []
            for sname in skill_names:
                try:
                    entry, body = read_native_skill(sname, self.skills_dir)
                    loaded_blocks.append(f"### Native Skill: `{entry['name']}`\n\n{body}")
                except ValueError:
                    continue
            if loaded_blocks:
                sections.append(
                    "## Assigned Native Skills (kentc-agent)\n"
                    "Apply these enabled native skills when relevant to the task:\n\n"
                    + "\n\n---\n\n".join(loaded_blocks)
                )
        return sections

    def _apply_cli_config_delta(
        self,
        member: TeamMember,
        prompt: str,
        *,
        room_id: str,
        session_id: str,
    ) -> tuple[str, str]:
        """For resumed CLI sessions, prepend updated room persona/skills once when config changed."""
        sig = self._member_room_config_sig(member.id, room_id)
        if member.provider not in ("antigravity_cli", "codex_cli") or not session_id:
            return prompt, sig
        prev_sig = str(self.store.get_member_context(member.id, room_id=room_id).get("config_sig") or "")
        if prev_sig == sig:
            return prompt, sig
        sections = self._build_persona_and_skills_sections(member.id, room_id)
        if sections:
            notice = (
                "## Room Team Config Updated\n"
                "The user updated your assigned native persona/skills for this room. "
                "Apply the following configuration starting from this turn:\n\n"
                + "\n\n".join(sections)
            )
        else:
            notice = (
                "## Room Team Config Updated\n"
                "The user cleared your assigned native persona and skills for this room. "
                "Revert to your default team role instructions starting from this turn."
            )
        return f"{notice}\n\n---\n\n{prompt}", sig

    def context_snapshot(self, room_id: str = "") -> dict[str, Any]:
        """Inspect shared group-chat context + each member's (AGY / Codex / Local kentc-agent) live context for a room."""
        room = self.store.get_room(room_id) if room_id else self.store.active_room()
        rid = room["id"]
        msgs = self.store.list_messages(limit=200, room_id=rid)
        message_files: list[dict[str, Any]] = []
        for m in reversed(msgs[-30:]):
            rel = self.store.message_rel_path(m.id, room_id=rid)
            if not rel:
                continue
            message_files.append({
                "id": m.id,
                "sender_id": m.sender_id,
                "sender_name": m.sender_name,
                "provider": m.provider,
                "chars": len(m.text),
                "path": rel,
                "ts": m.ts,
                "preview": " ".join(m.text.split())[:110],
            })
        index_text = ""
        idx_path = self.store.chat_index_path_for(rid)
        if idx_path.is_file():
            try:
                index_text = idx_path.read_text(encoding="utf-8")
            except OSError:
                index_text = ""

        with self._lock:
            busy = set(self._busy_members)

        member_contexts: list[dict[str, Any]] = []
        native_dir = self.store.native_sessions_dir_for(rid)
        for m in self.store.list_members():
            rec = self.store.get_member_context(m.id, room_id=rid)
            sid = self.store.get_member_session(m.id, room_id=rid)
            mcfg = self.store.get_member_room_config(m.id, room_id=rid)
            cur_sig = self._member_room_config_sig(m.id, rid)
            sys_prompt = (
                rec.get("system_instructions")
                if rec.get("system_instructions") and rec.get("config_sig") == cur_sig
                else self._build_system_instructions(m, room_id=rid)
            )
            native_info: dict[str, Any] | None = None
            if m.provider not in ("antigravity_cli", "codex_cli"):
                sf = native_dir / f"{m.id}.jsonl"
                if sf.is_file():
                    try:
                        sess = Session.load(sf)
                        recent_turns = []
                        for turn in sess.messages[-8:]:
                            content = turn.get("content")
                            txt = content if isinstance(content, str) else str(content or "")
                            recent_turns.append({
                                "role": str(turn.get("role") or "unknown"),
                                "chars": len(txt),
                                "preview": " ".join(txt.split())[:220],
                            })
                        native_info = {
                            "session_file": sf.relative_to(self.workspace).as_posix(),
                            "messages_count": len(sess.messages),
                            "checkpoint": sess.summary or "",
                            "requirements": list(sess.requirements),
                            "recent_turns": recent_turns,
                        }
                    except Exception:
                        native_info = {"session_file": sf.relative_to(self.workspace).as_posix(), "error": "unreadable"}

            member_contexts.append({
                "id": m.id,
                "name": m.name,
                "provider": m.provider,
                "model": m.public_dict()["model"],
                "permission": m.permission,
                "color": m.color,
                "busy": m.id in busy,
                "session_id": sid,
                "room_folder": rec.get("room_folder") or room.get("folder") or ".",
                "persona": mcfg["persona"],
                "skills": list(mcfg["skills"]),
                "system_instructions": sys_prompt,
                "last_prompt": rec.get("last_prompt") or "",
                "last_prompt_ts": rec.get("updated_at") or 0,
                "native_session": native_info,
            })

        return {
            "workspace": str(self.workspace),
            "room": room,
            "group_context": {
                "chat_index_path": self.store.chat_index_rel_path(rid),
                "chat_index_text": index_text,
                "total_messages": len(msgs),
                "shared_budget_chars": 10_000,
                "message_files": message_files,
            },
            "members": member_contexts,
        }

    def providers(self) -> list[dict[str, Any]]:
        return probe_providers(self.base_settings)

    def is_member_busy(self, member_id: str) -> bool:
        with self._lock:
            return member_id in self._busy_members

    def update_settings(self, *, name: str | None = None, max_relay_depth: int | None = None) -> dict[str, Any]:
        cfg = self.store.update_settings(name=name, max_relay_depth=max_relay_depth)
        payload = {"name": cfg.name, "max_relay_depth": cfg.max_relay_depth}
        self.publish({"type": "settings_updated", "team": payload})
        return payload

    def reload_roster(self) -> list[dict[str, Any]]:
        self.store.reload_config()
        members = self.snapshot()["members"]
        self.publish({"type": "roster_updated", "members": members})
        return members

    def upsert_member(self, raw: dict[str, Any], *, member_id: str | None = None) -> dict[str, Any]:
        m = self.store.upsert_member(raw, member_id=member_id)
        snap = self.snapshot()["members"]
        self.publish({"type": "roster_updated", "members": snap})
        return m.public_dict(busy=self.is_member_busy(m.id), session_id=self.store.get_member_session(m.id))

    def delete_member(self, member_id: str) -> None:
        if self.is_member_busy(member_id):
            raise MemberBusy(f"member {member_id!r} is currently running; stop it first")
        self.store.delete_member(member_id)
        self.publish({"type": "roster_updated", "members": self.snapshot()["members"]})

    def reset_member_session(self, member_id: str) -> dict[str, Any]:
        m = self.store.member(member_id)
        if self.is_member_busy(m.id):
            raise MemberBusy(f"member {m.id!r} is currently running; stop it first")
        self.store.clear_member_session(m.id)
        snap = self.snapshot()["members"]
        self.publish({"type": "roster_updated", "members": snap})
        return m.public_dict(busy=False, session_id="")

    def stop_member(self, member_id: str) -> bool:
        with self._lock:
            ev = self._stop_events.get(member_id)
            if ev is not None:
                ev.set()
                return True
        return False

    def stop_all(self) -> int:
        with self._lock:
            events = list(self._stop_events.values()) + list(self._crosscheck_stops)
        for ev in events:
            ev.set()
        return len(events)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Wait for all background agent threads to finish (used in tests and graceful shutdown)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                alive = [t for t in self._threads if t.is_alive()]
            if not alive:
                return True
            for t in alive:
                t.join(timeout=max(0.05, deadline - time.monotonic()))
        with self._lock:
            return not any(t.is_alive() for t in self._threads)

    # ------------------------------------------------------------------ Jira board
    def create_ticket(self, body: dict[str, Any]) -> dict[str, Any]:
        assignee = str(body.get("assignee") or "").strip().lower()
        if assignee:
            self.store.member(assignee)  # validate exists
        ticket = self.store.create_ticket(
            title=str(body.get("title") or ""),
            description=str(body.get("description") or ""),
            status=str(body.get("status") or "backlog"),
            priority=str(body.get("priority") or "P1"),
            assignee=assignee,
            labels=list(body.get("labels") or []),
        )
        data = ticket.to_dict()
        self.publish({"type": "ticket_updated", "ticket": data})
        return data

    def update_ticket(self, ticket_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        if "assignee" in patch and patch["assignee"]:
            self.store.member(str(patch["assignee"]))
        ticket = self.store.update_ticket(ticket_id, patch)
        data = ticket.to_dict()
        self.publish({"type": "ticket_updated", "ticket": data})
        return data

    def add_ticket_comment(self, ticket_id: str, *, text: str, author: str = "User") -> dict[str, Any]:
        ticket = self.store.add_ticket_comment(ticket_id, author=author, author_type="user", text=text)
        data = ticket.to_dict()
        self.publish({"type": "ticket_updated", "ticket": data})
        return data

    def delete_ticket(self, ticket_id: str) -> None:
        self.store.delete_ticket(ticket_id)
        self.publish({"type": "ticket_deleted", "ticket_id": ticket_id.strip().upper()})

    def dispatch_ticket(self, ticket_id: str, *, instruction: str = "") -> dict[str, Any]:
        """Assign-and-run: move ticket to `in_progress`, announce in group chat, and invoke its assigned agent."""
        ticket = self.store.get_ticket(ticket_id)
        if not ticket.assignee:
            raise ValueError(f"ticket {ticket.id} has no assignee; assign a team member first")
        member = self.store.member(ticket.assignee)
        if not member.enabled:
            raise ValueError(f"member {member.id!r} is disabled")
        if self.is_member_busy(member.id):
            raise MemberBusy(f"member {member.id!r} is already running another turn")

        ticket = self.store.update_ticket(ticket.id, {"status": "in_progress", "run_status": "running"})
        self.publish({"type": "ticket_updated", "ticket": ticket.to_dict()})

        extra = f"\nAdditional instruction: {instruction.strip()}" if instruction.strip() else ""
        notice = ChatMessage(
            id=uuid.uuid4().hex[:12],
            sender_id="system",
            sender_name="Board",
            sender_type="system",
            text=f"Dispatched **{ticket.id}** ({ticket.title}) to @{member.id}.{extra}",
            ticket_id=ticket.id,
            mentions=[member.id],
            status="done",
        )
        rid = self.store.active_room()["id"]
        self.store.save_message(notice, room_id=rid)
        self.publish({"type": "message", "room_id": rid, "message": notice.to_dict()})

        self._spawn_member_turn(
            member,
            trigger_text=instruction.strip() or f"Work on Jira ticket {ticket.id}: {ticket.title}",
            trigger_sender="Board",
            ticket_id=ticket.id,
            relay_depth=0,
            reply_to=notice.id,
            from_board_dispatch=True,
            room_id=rid,
        )
        return {"ticket": ticket.to_dict(), "dispatched_to": member.id}

    # ------------------------------------------------------------------ Group chat & relay
    def post_user_message(
        self,
        text: str,
        *,
        sender_name: str = "User",
        ticket_id: str = "",
        room_id: str = "",
    ) -> dict[str, Any]:
        body = (text or "").strip()
        if not body:
            raise ValueError("message text cannot be empty")
        linked_ticket = ""
        if ticket_id.strip():
            linked_ticket = self.store.get_ticket(ticket_id.strip()).id

        rid = self.store.get_room(room_id)["id"] if room_id.strip() else self.store.active_room()["id"]
        enabled_members = [m for m in self.store.list_members() if m.enabled]
        valid_ids = [m.id for m in enabled_members]
        targets = parse_mentions(
            body,
            valid_ids,
            allow_all=True,
            aliases=build_mention_aliases(enabled_members),
        )

        msg = ChatMessage(
            id=uuid.uuid4().hex[:12],
            sender_id="user",
            sender_name=sender_name.strip() or "User",
            sender_type="user",
            text=body,
            ticket_id=linked_ticket,
            mentions=targets,
            relay_depth=0,
            status="done",
        )
        self.store.save_message(msg, room_id=rid)
        self.publish({"type": "message", "room_id": rid, "message": msg.to_dict()})

        dispatched: list[str] = []
        skipped_busy: list[str] = []
        for mid in targets:
            member = self.store.member(mid)
            if self.is_member_busy(mid):
                skipped_busy.append(mid)
                continue
            self._spawn_member_turn(
                member,
                trigger_text=body,
                trigger_sender=msg.sender_name,
                ticket_id=linked_ticket,
                relay_depth=0,
                reply_to=msg.id,
                from_board_dispatch=False,
                room_id=rid,
            )
            dispatched.append(mid)

        if skipped_busy:
            warn = ChatMessage(
                id=uuid.uuid4().hex[:12],
                sender_id="system",
                sender_name="Team",
                sender_type="system",
                text=f"Skipped busy member(s): {', '.join(f'@{m}' for m in skipped_busy)}.",
                ticket_id=linked_ticket,
                status="done",
            )
            self.store.save_message(warn, room_id=rid)
            self.publish({"type": "message", "room_id": rid, "message": warn.to_dict()})

        return {"room_id": rid, "message": msg.to_dict(), "dispatched": dispatched, "skipped_busy": skipped_busy}

    def clear_chat(self, room_id: str = "") -> None:
        rid = self.store.get_room(room_id)["id"] if room_id.strip() else self.store.active_room()["id"]
        self.store.clear_chat(room_id=rid)
        self.publish({"type": "chat_cleared", "room_id": rid})

    # ------------------------------------------------------------------ prompt construction & execution
    def _build_system_instructions(self, member: TeamMember, *, room_id: str = "") -> str:
        cfg = self.store.config()
        roster_lines = [
            f"- @{m.id} ({m.name}, provider={m.provider}, permission={m.permission}): {m.role or 'team member'}"
            for m in cfg.members
            if m.enabled
        ]
        room = self.store.get_room(room_id) if room_id else self.store.active_room()
        rid = room["id"]
        room_folder = str(room.get("folder") or ".")
        parts = [
            f"You are @{member.id} ({member.name}) in the multi-agent workspace '{cfg.name}'.",
            f"Workspace root: {self.workspace}",
            f"Active group-chat room: {room['name']} (id={rid}, folder={room_folder}; prefer saving new reports/artifacts here)",
            f"Your permission mode: {member.permission}",
        ]
        if member.permission == "read_only":
            parts.append(
                "Read-only constraint: Do NOT invoke shell/Bash commands or file-editing tools — "
                "non-interactive read-only mode denies shell confirmation and cancels the turn. "
                "Use only read-only file/search tools (list_dir, view_file, read, find_by_name, grep_search)."
            )
        if member.role:
            parts.append(f"Your role: {member.role}")
        if member.system_prompt:
            parts.append(member.system_prompt)
        parts.extend(self._build_persona_and_skills_sections(member.id, rid))
        parts.append("Team roster:\n" + "\n".join(roster_lines))
        parts.append(
            f"Shared team context (pointer-first): Full verbatim outputs of teammates in this room are saved under "
            f"`{BREEZETEAM_STATE_DIR}/rooms/{rid}/messages/<msg_id>.md` (index: `{self.store.chat_index_rel_path(rid)}`), "
            f"and full Jira ticket specs/comments under `{BREEZETEAM_STATE_DIR}/tickets/<ticket_id>.md`. "
            f"Whenever a message or ticket snippet is marked truncated, read its pointer file directly "
            f"before reviewing or acting on it. "
            f"For visual reports, dashboards, or rich summaries, save self-contained `.html` or `.md` files "
            f"under the active room folder (`{room_folder}`) and cite the relative path so the user can "
            f"render it directly in the right-hand Preview tab."
        )
        parts.append(
            f"Collaboration protocol: Keep replies concise, actionable, and grounded in workspace files. "
            f"To hand off follow-up work to a teammate, mention them with @handle (max relay depth: {cfg.max_relay_depth}). "
            f"Only @mention a teammate when you explicitly want them to respond next."
        )
        return "\n\n".join(parts)

    @staticmethod
    def _clip_with_pointer(text: str, limit: int, pointer: str) -> str:
        if len(text) <= limit:
            return text
        omitted = len(text) - limit
        hint = f" — read full verbatim output: {pointer}" if pointer else ""
        return f"{text[:limit].rstrip()}\n...[truncated {omitted} chars{hint}]"

    def _build_turn_prompt(
        self,
        *,
        trigger_text: str,
        trigger_sender: str,
        ticket_id: str,
        relay_depth: int,
        reply_to: str = "",
        room_id: str = "",
    ) -> str:
        rid = room_id or self.store.active_room()["id"]
        sections: list[str] = []
        if ticket_id:
            try:
                t = self.store.get_ticket(ticket_id)
                ticket_file = self.store.ticket_rel_path(t.id)
                desc = self._clip_with_pointer(t.description or "(none)", 2000, ticket_file)
                comment_lines: list[str] = []
                if len(t.comments) > 5:
                    comment_lines.append(
                        f"  - ({len(t.comments) - 5} earlier comment(s) omitted — read `{ticket_file}`)"
                    )
                for c in t.comments[-5:]:
                    c_text = self._clip_with_pointer(c.text, 1200, ticket_file)
                    comment_lines.append(f"  - [{c.author}] {c_text}")
                ticket_block = (
                    f"## Linked Ticket: {t.id}\n"
                    f"- Full ticket file: `{ticket_file}`\n"
                    f"- Title: {t.title}\n"
                    f"- Status: {t.status} | Priority: {t.priority} | Assignee: {t.assignee or 'unassigned'}\n"
                    f"- Labels: {', '.join(t.labels) if t.labels else 'none'}\n"
                    f"- Description:\n{desc}"
                )
                if comment_lines:
                    ticket_block += "\n- Recent comments:\n" + "\n".join(comment_lines)
                sections.append(ticket_block)
            except KeyError:
                pass

        # Budgeted recent group chat with explicit message-id & file pointers (never silently truncated).
        recent_all = [
            m for m in self.store.list_messages(limit=20, room_id=rid)
            if m.text.strip() and m.id != reply_to
        ]
        recent = recent_all[-10:]
        if recent:
            total_budget = 10_000
            used = 0
            rendered_rev: list[str] = []
            for rank_from_newest, m in enumerate(reversed(recent)):
                if used >= total_budget:
                    break
                per_msg_cap = 2400 if rank_from_newest < 3 else 600
                allow = min(per_msg_cap, max(200, total_budget - used))
                rel = self.store.message_rel_path(m.id, room_id=rid)
                body = self._clip_with_pointer(m.text, allow, rel)
                sender = f"{m.sender_name} (@{m.sender_id})" if m.sender_type == "agent" else m.sender_name
                meta_parts = [f"id={m.id}", sender]
                if m.ticket_id:
                    meta_parts.append(f"ticket={m.ticket_id}")
                if rel:
                    meta_parts.append(f"file={rel}")
                entry = f"[{' | '.join(meta_parts)}]\n{body}"
                rendered_rev.append(entry)
                used += len(entry)
            rendered = list(reversed(rendered_rev))
            chat_header = f"## Recent Group Chat (room: `{rid}`, index: `{self.store.chat_index_rel_path(rid)}`)"
            sections.append(chat_header + "\n\n" + "\n\n".join(rendered))

        reply_pointer = self.store.message_rel_path(reply_to, room_id=rid)
        request_body = self._clip_with_pointer(trigger_text, 4000, reply_pointer)
        header = f"## Current Request (from {trigger_sender}" + (
            f", relay hop {relay_depth}" if relay_depth > 0 else ""
        ) + (f", id={reply_to}" if reply_to else "") + ")"
        if reply_pointer:
            header += f"\nFull message file: `{reply_pointer}`"
        sections.append(f"{header}\n{request_body}")
        return "\n\n".join(sections)

    def _spawn_member_turn(
        self,
        member: TeamMember,
        *,
        trigger_text: str,
        trigger_sender: str,
        ticket_id: str,
        relay_depth: int,
        reply_to: str,
        from_board_dispatch: bool,
        room_id: str = "",
    ) -> None:
        target_room = self.store.get_room(room_id) if room_id else self.store.active_room()
        rid = target_room["id"]
        stop_event = threading.Event()
        with self._lock:
            if member.id in self._busy_members:
                return
            self._busy_members.add(member.id)
            self._stop_events[member.id] = stop_event
        self.publish({"type": "member_state", "member_id": member.id, "busy": True})

        msg = ChatMessage(
            id=uuid.uuid4().hex[:12],
            sender_id=member.id,
            sender_name=member.name,
            sender_type="agent",
            text="",
            provider=member.provider,
            permission=member.permission,
            color=member.color,
            ticket_id=ticket_id,
            relay_depth=relay_depth,
            reply_to=reply_to,
            status="streaming",
        )
        self.publish({"type": "message", "room_id": rid, "message": msg.to_dict()})

        def _worker() -> None:
            chunks: list[str] = []
            tools: list[dict[str, Any]] = []

            def on_delta(chunk: str) -> None:
                chunks.append(chunk)
                self.publish({"type": "delta", "room_id": rid, "message_id": msg.id, "member_id": member.id, "text": chunk})

            def on_tool(tool_ev: dict[str, Any]) -> None:
                tools.append(tool_ev)
                self.publish({"type": "tool", "room_id": rid, "message_id": msg.id, "member_id": member.id, "tool": tool_ev})

            try:
                prompt = self._build_turn_prompt(
                    trigger_text=trigger_text,
                    trigger_sender=trigger_sender,
                    ticket_id=ticket_id,
                    relay_depth=relay_depth,
                    reply_to=reply_to,
                    room_id=rid,
                )
                sys_instructions = self._build_system_instructions(member, room_id=rid)
                session_id = self.store.get_member_session(member.id, room_id=rid)
                effective_prompt, cfg_sig = self._apply_cli_config_delta(
                    member, prompt, room_id=rid, session_id=session_id
                )
                self.store.record_member_context(
                    member.id,
                    system_instructions=sys_instructions,
                    last_prompt=effective_prompt,
                    room_folder=str(target_room.get("folder") or "."),
                    ticket_id=ticket_id,
                    config_sig=cfg_sig,
                    room_id=rid,
                )
                self.publish({"type": "context_updated", "room_id": rid, "member_id": member.id})
                result = self._runner(
                    member,
                    effective_prompt,
                    workspace=self.workspace,
                    base_settings=self.base_settings,
                    sessions_dir=self.store.native_sessions_dir_for(rid),
                    session_id=session_id,
                    system_instructions=sys_instructions,
                    on_delta=on_delta,
                    on_tool=on_tool,
                    stop_event=stop_event,
                )
                if result.session_id:
                    self.store.set_member_session(member.id, result.session_id, room_id=rid)

                final_text = (result.text or "".join(chunks)).strip()
                if result.tools:
                    tools = result.tools
                msg.tools = tools

                if result.stopped:
                    msg.text = final_text or "(stopped)"
                    msg.status = "stopped"
                elif result.error:
                    msg.text = f"Error ({member.provider}): {result.error}"
                    msg.status = "error"
                elif not final_text:
                    msg.text = (
                        f"Error ({member.provider}): empty reply (no assistant response received; "
                        "turn may have been cancelled or blocked by tool permissions)."
                    )
                    msg.status = "error"
                else:
                    msg.text = final_text
                    msg.status = "done"

                # Parse mentions from successful reply for bounded relay
                cfg = self.store.config()
                peer_members = [m for m in cfg.members if m.enabled and m.id != member.id]
                enabled_ids = [m.id for m in peer_members]
                next_targets = (
                    parse_mentions(
                        msg.text,
                        enabled_ids,
                        allow_all=False,
                        aliases=build_mention_aliases(peer_members),
                    )
                    if msg.status == "done"
                    else []
                )
                msg.mentions = next_targets
                self.store.save_message(msg, room_id=rid)
                self.publish({"type": "message", "room_id": rid, "message": msg.to_dict()})

                # Update linked Jira ticket if this run came from board dispatch
                if from_board_dispatch and ticket_id:
                    try:
                        if msg.status == "done":
                            updated = self.store.add_ticket_comment(
                                ticket_id,
                                author=member.name,
                                author_type="agent",
                                text=msg.text,
                                provider=member.provider,
                            )
                            updated = self.store.update_ticket(
                                ticket_id,
                                {"status": "review", "run_status": "done"},
                            )
                        else:
                            updated = self.store.update_ticket(
                                ticket_id,
                                {"run_status": "error" if msg.status == "error" else "idle"},
                            )
                        self.publish({"type": "ticket_updated", "ticket": updated.to_dict()})
                    except KeyError:
                        pass

                # Bounded relay handoff
                if next_targets and not stop_event.is_set():
                    if relay_depth < cfg.max_relay_depth:
                        for nxt_id in next_targets:
                            try:
                                nxt = self.store.member(nxt_id)
                            except KeyError:
                                continue
                            if not nxt.enabled or self.is_member_busy(nxt.id):
                                continue
                            self._spawn_member_turn(
                                nxt,
                                trigger_text=msg.text,
                                trigger_sender=f"@{member.id}",
                                ticket_id=ticket_id,
                                relay_depth=relay_depth + 1,
                                reply_to=msg.id,
                                from_board_dispatch=False,
                                room_id=rid,
                            )
                    else:
                        cap_notice = ChatMessage(
                            id=uuid.uuid4().hex[:12],
                            sender_id="system",
                            sender_name="Team",
                            sender_type="system",
                            text=(
                                f"Relay depth limit ({cfg.max_relay_depth}) reached; "
                                f"paused handoff to {', '.join(f'@{x}' for x in next_targets)}."
                            ),
                            ticket_id=ticket_id,
                            relay_depth=relay_depth,
                            status="done",
                        )
                        self.store.save_message(cap_notice, room_id=rid)
                        self.publish({"type": "message", "room_id": rid, "message": cap_notice.to_dict()})
            except Exception as e:  # pragma: no cover - defensive guard
                msg.text = f"Internal error: {e}"
                msg.status = "error"
                self.store.save_message(msg, room_id=rid)
                self.publish({"type": "message", "room_id": rid, "message": msg.to_dict()})
                if from_board_dispatch and ticket_id:
                    try:
                        updated = self.store.update_ticket(ticket_id, {"run_status": "error"})
                        self.publish({"type": "ticket_updated", "ticket": updated.to_dict()})
                    except KeyError:
                        pass
            finally:
                with self._lock:
                    self._busy_members.discard(member.id)
                    self._stop_events.pop(member.id, None)
                    self._threads.discard(threading.current_thread())
                self.publish({"type": "member_state", "member_id": member.id, "busy": False})

        t = threading.Thread(target=_worker, name=f"breezeteam-{member.id}", daemon=True)
        with self._lock:
            self._threads.add(t)
        t.start()

    # ------------------------------------------------------------------ Cross-Check mode (A do -> B review&do -> A review&do)
    def start_cross_check(
        self,
        *,
        prompt: str,
        member_a_id: str,
        member_b_id: str,
        max_turns: int = 4,
        ticket_id: str = "",
        sender_name: str = "User",
        room_id: str = "",
    ) -> dict[str, Any]:
        """Run a deterministic alternating Cross-Check loop (`A do -> B review&do -> A review&do ...`)
        sharing full verbatim outputs via `.breezeteam/rooms/<room_id>/messages/<id>.md`
        until `VERDICT: APPROVE` or `max_turns` is reached.
        """
        member_a = self.store.member(member_a_id)
        member_b = self.store.member(member_b_id)
        if member_a.id == member_b.id:
            raise ValueError("cross-check requires two distinct team members")
        if not member_a.enabled or not member_b.enabled:
            raise ValueError("both cross-check members must be enabled")
        if self.is_member_busy(member_a.id):
            raise MemberBusy(f"member {member_a.id!r} is already running another turn")
        if self.is_member_busy(member_b.id):
            raise MemberBusy(f"member {member_b.id!r} is already running another turn")

        target_room = self.store.get_room(room_id) if room_id.strip() else self.store.active_room()
        rid = target_room["id"]
        turns_cap = max(2, min(8, int(max_turns or 4)))
        linked_ticket = ""
        ticket_obj: Ticket | None = None
        if ticket_id.strip():
            ticket_obj = self.store.get_ticket(ticket_id.strip())
            linked_ticket = ticket_obj.id

        task_text = (prompt or "").strip()
        if not task_text and ticket_obj is not None:
            task_text = f"Complete and cross-check ticket {ticket_obj.id}: {ticket_obj.title}"
        if not task_text:
            raise ValueError("cross-check prompt cannot be empty")

        if ticket_obj is not None:
            ticket_obj = self.store.update_ticket(linked_ticket, {"status": "in_progress", "run_status": "running"})
            self.publish({"type": "ticket_updated", "ticket": ticket_obj.to_dict()})

        user_msg = ChatMessage(
            id=uuid.uuid4().hex[:12],
            sender_id="user",
            sender_name=sender_name.strip() or "User",
            sender_type="user",
            text=task_text,
            ticket_id=linked_ticket,
            mentions=[member_a.id, member_b.id],
            relay_depth=0,
            status="done",
        )
        self.store.save_message(user_msg, room_id=rid)
        self.publish({"type": "message", "room_id": rid, "message": user_msg.to_dict()})

        kickoff = ChatMessage(
            id=uuid.uuid4().hex[:12],
            sender_id="system",
            sender_name="Cross-Check",
            sender_type="system",
            text=(
                f"Started **Cross-Check** (max {turns_cap} turns): "
                f"**@{member_a.id}** ({member_a.provider}) ⇄ **@{member_b.id}** ({member_b.provider})"
                + (f" on **{linked_ticket}**" if linked_ticket else "")
                + ". Loop stops early on `VERDICT: APPROVE`."
            ),
            ticket_id=linked_ticket,
            mentions=[member_a.id, member_b.id],
            status="done",
        )
        self.store.save_message(kickoff, room_id=rid)
        self.publish({"type": "message", "room_id": rid, "message": kickoff.to_dict()})

        loop_stop = threading.Event()
        with self._lock:
            self._crosscheck_stops.add(loop_stop)

        def _crosscheck_worker() -> None:
            pair = (member_a, member_b)
            prev_msg: ChatMessage | None = None
            transcript_refs: list[str] = []
            outcome = "max_turns"
            final_verdict = ""
            final_author = ""

            try:
                for turn_idx in range(1, turns_cap + 1):
                    if loop_stop.is_set():
                        outcome = "stopped"
                        break

                    current = pair[(turn_idx - 1) % 2]
                    peer = pair[turn_idx % 2]

                    with self._lock:
                        self._busy_members.add(current.id)
                        self._stop_events[current.id] = loop_stop
                    self.publish({"type": "member_state", "member_id": current.id, "busy": True})

                    msg = ChatMessage(
                        id=uuid.uuid4().hex[:12],
                        sender_id=current.id,
                        sender_name=current.name,
                        sender_type="agent",
                        text="",
                        provider=current.provider,
                        permission=current.permission,
                        color=current.color,
                        ticket_id=linked_ticket,
                        relay_depth=turn_idx - 1,
                        reply_to=prev_msg.id if prev_msg else user_msg.id,
                        status="streaming",
                    )
                    self.publish({"type": "message", "room_id": rid, "message": msg.to_dict()})

                    chunks: list[str] = []
                    tools: list[dict[str, Any]] = []

                    def on_delta(chunk: str, _mid: str = msg.id, _cid: str = current.id) -> None:
                        chunks.append(chunk)
                        self.publish({"type": "delta", "room_id": rid, "message_id": _mid, "member_id": _cid, "text": chunk})

                    def on_tool(tool_ev: dict[str, Any], _mid: str = msg.id, _cid: str = current.id) -> None:
                        tools.append(tool_ev)
                        self.publish({"type": "tool", "room_id": rid, "message_id": _mid, "member_id": _cid, "tool": tool_ev})

                    try:
                        if turn_idx == 1:
                            turn_instruction = (
                                f"[Cross-Check Turn 1/{turns_cap} · INITIAL DO]\n"
                                f"Complete the request below thoroughly and concretely. "
                                f"Your full verbatim output will be saved and cross-checked by @{peer.id}.\n\n"
                                f"Original task:\n{task_text}"
                            )
                            trigger_sender = user_msg.sender_name
                            reply_ref = user_msg.id
                        else:
                            assert prev_msg is not None
                            prev_rel = self.store.message_rel_path(prev_msg.id, room_id=rid)
                            prev_ptr = f"`{prev_rel}`" if prev_rel else f"message `{prev_msg.id}`"
                            turn_instruction = (
                                f"[Cross-Check Turn {turn_idx}/{turns_cap} · REVIEW & DO]\n"
                                f"1. Review @{peer.id}'s previous output in full (pointer file: {prev_ptr}) "
                                f"and verify claims or edits directly against workspace files.\n"
                                f"2. Fix, improve, or refine any gaps, bugs, or missing edge cases within your permission mode ({current.permission}).\n"
                                f"3. End your reply with a standalone final line:\n"
                                f"   - `VERDICT: APPROVE` if the work is solid with no material issues remaining\n"
                                f"   - `VERDICT: REVISE` if @{peer.id} needs another pass (list exact remaining items)\n\n"
                                f"Original task:\n{task_text}"
                            )
                            trigger_sender = f"@{peer.id} (Cross-Check)"
                            reply_ref = prev_msg.id

                        built_prompt = self._build_turn_prompt(
                            trigger_text=turn_instruction,
                            trigger_sender=trigger_sender,
                            ticket_id=linked_ticket,
                            relay_depth=turn_idx - 1,
                            reply_to=reply_ref,
                            room_id=rid,
                        )
                        sys_instructions = self._build_system_instructions(current, room_id=rid)
                        session_id = self.store.get_member_session(current.id, room_id=rid)
                        effective_prompt, cfg_sig = self._apply_cli_config_delta(
                            current, built_prompt, room_id=rid, session_id=session_id
                        )
                        self.store.record_member_context(
                            current.id,
                            system_instructions=sys_instructions,
                            last_prompt=effective_prompt,
                            room_folder=str(target_room.get("folder") or "."),
                            ticket_id=linked_ticket,
                            config_sig=cfg_sig,
                            room_id=rid,
                        )
                        self.publish({"type": "context_updated", "room_id": rid, "member_id": current.id})
                        result = self._runner(
                            current,
                            effective_prompt,
                            workspace=self.workspace,
                            base_settings=self.base_settings,
                            sessions_dir=self.store.native_sessions_dir_for(rid),
                            session_id=session_id,
                            system_instructions=sys_instructions,
                            on_delta=on_delta,
                            on_tool=on_tool,
                            stop_event=loop_stop,
                        )
                        if result.session_id:
                            self.store.set_member_session(current.id, result.session_id, room_id=rid)

                        final_text = (result.text or "".join(chunks)).strip()
                        if result.tools:
                            tools = result.tools
                        msg.tools = tools

                        if result.stopped or loop_stop.is_set():
                            msg.text = final_text or "(stopped)"
                            msg.status = "stopped"
                            outcome = "stopped"
                        elif result.error:
                            msg.text = f"Error ({current.provider}): {result.error}"
                            msg.status = "error"
                            outcome = "error"
                        elif not final_text:
                            msg.text = (
                                f"Error ({current.provider}): empty reply (no assistant response received; "
                                "turn may have been cancelled or blocked by tool permissions)."
                            )
                            msg.status = "error"
                            outcome = "error"
                        else:
                            msg.text = final_text
                            msg.status = "done"

                        self.store.save_message(msg, room_id=rid)
                        self.publish({"type": "message", "room_id": rid, "message": msg.to_dict()})

                        saved_rel = self.store.message_rel_path(msg.id, room_id=rid)
                        transcript_refs.append(
                            f"- Turn {turn_idx} (@{current.id}, {current.provider}): "
                            + (f"`{saved_rel}`" if saved_rel else f"`{msg.id}`")
                        )
                        prev_msg = msg
                    finally:
                        with self._lock:
                            self._busy_members.discard(current.id)
                            self._stop_events.pop(current.id, None)
                        self.publish({"type": "member_state", "member_id": current.id, "busy": False})

                    if msg.status != "done":
                        break

                    if turn_idx >= 2:
                        verdict = parse_verdict(msg.text)
                        if verdict == "APPROVE":
                            outcome = "approved"
                            final_verdict = "APPROVE"
                            final_author = current.id
                            break
                        final_verdict = verdict or "REVISE"
                        final_author = current.id

                if outcome == "approved":
                    summary_text = (
                        f"Cross-Check converged: **VERDICT: APPROVE** by **@{final_author}** "
                        f"({len(transcript_refs)}/{turns_cap} turns)."
                    )
                elif outcome == "stopped":
                    summary_text = f"Cross-Check stopped after {len(transcript_refs)} turn(s)."
                elif outcome == "error":
                    summary_text = f"Cross-Check halted on error at turn {len(transcript_refs)}."
                else:
                    summary_text = (
                        f"Cross-Check finished all {turns_cap} turns "
                        f"(latest verdict: **{final_verdict or 'REVISE'}** by @{final_author or member_b.id}) — ready for your review."
                    )

                end_card = ChatMessage(
                    id=uuid.uuid4().hex[:12],
                    sender_id="system",
                    sender_name="Cross-Check",
                    sender_type="system",
                    text=summary_text,
                    ticket_id=linked_ticket,
                    status="done",
                )
                self.store.save_message(end_card, room_id=rid)
                self.publish({"type": "message", "room_id": rid, "message": end_card.to_dict()})

                if linked_ticket:
                    try:
                        if outcome in ("approved", "max_turns"):
                            comment_body = summary_text + "\n\n" + "\n".join(transcript_refs)
                            updated = self.store.add_ticket_comment(
                                linked_ticket,
                                author=f"Cross-Check (@{member_a.id} ⇄ @{member_b.id})",
                                author_type="agent",
                                text=comment_body,
                                provider=member_a.provider,
                            )
                            updated = self.store.update_ticket(
                                linked_ticket,
                                {"status": "review", "run_status": "done"},
                            )
                        else:
                            updated = self.store.update_ticket(
                                linked_ticket,
                                {"run_status": "error" if outcome == "error" else "idle"},
                            )
                        self.publish({"type": "ticket_updated", "ticket": updated.to_dict()})
                    except KeyError:
                        pass
            finally:
                with self._lock:
                    self._crosscheck_stops.discard(loop_stop)
                    self._threads.discard(threading.current_thread())

        t = threading.Thread(
            target=_crosscheck_worker,
            name=f"breezeteam-cc-{member_a.id}-{member_b.id}",
            daemon=True,
        )
        with self._lock:
            self._threads.add(t)
        t.start()

        return {
            "room_id": rid,
            "member_a": member_a.id,
            "member_b": member_b.id,
            "max_turns": turns_cap,
            "ticket_id": linked_ticket,
            "message": user_msg.to_dict(),
        }
