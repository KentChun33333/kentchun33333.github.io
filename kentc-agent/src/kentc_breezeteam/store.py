"""Thread-safe atomic persistence for BreezeTeam (team.yaml, board.json, chat.jsonl, member_sessions.json)."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

from kentc_agent.config import STATE_DIR

from .files import BREEZETEAM_STATE_DIR, inside_workspace, slugify_room
from .models import (
    DEFAULT_COLORS,
    TICKET_PRIORITIES,
    TICKET_STATUSES,
    ChatMessage,
    TeamConfig,
    TeamMember,
    Ticket,
    TicketComment,
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(text)
            fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def default_team_config() -> TeamConfig:
    """Sensible starter roster covering Antigravity CLI, Codex CLI, and local kentc-agent (full edit/write/bash)."""
    return TeamConfig(
        name="BreezeTeam",
        max_relay_depth=3,
        members=[
            TeamMember(
                id="architect",
                name="Architect (AGY)",
                role="System design, architecture review, and task breakdown",
                provider="antigravity_cli",
                model="gemini-4-neon-high",
                reasoning_effort="high",
                permission="full_auto",
                color=DEFAULT_COLORS[0],
                system_prompt=(
                    "You are the team Architect. Break complex requests into concrete engineering tasks, "
                    "review trade-offs, and @mention teammates when handing off implementation or verification."
                ),
            ),
            TeamMember(
                id="coder",
                name="Coder (Codex)",
                role="Implementation, refactoring, and targeted test writing",
                provider="codex_cli",
                model="gpt-6.2-sol",
                reasoning_effort="medium",
                permission="full_auto",
                color=DEFAULT_COLORS[1],
                system_prompt=(
                    "You are the team Coder. Focus on concrete code changes, edge cases, and reproducible tests. "
                    "Keep responses crisp with file paths and verification commands."
                ),
            ),
            TeamMember(
                id="analyst",
                name="Analyst (Local)",
                role="Fast local research, document review, and HTML/Markdown report writing",
                provider="openai",
                permission="full_auto",
                color=DEFAULT_COLORS[2],
                system_prompt=(
                    "You are the team Analyst running on the configured OpenAI-compatible/local LLM. "
                    "Synthesize requirements, check documents, and write HTML/Markdown deliverables into the workspace."
                ),
            ),
        ],
    )


class TeamStore:
    """Manages team config, Jira-like tickets, group-chat log, and per-member CLI session IDs."""

    def __init__(self, workspace: Path, config_path: Path | None = None) -> None:
        self.workspace = workspace.resolve()
        self.state_dir = self.workspace / BREEZETEAM_STATE_DIR
        self._migrate_legacy_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = (config_path.expanduser().resolve() if config_path else self.state_dir / "team.yaml")
        self.board_path = self.state_dir / "board.json"
        self.tickets_dir = self.state_dir / "tickets"
        self.rooms_path = self.state_dir / "rooms.json"
        self.rooms_root = self.state_dir / "rooms"
        self._lock = threading.RLock()

        self._config: TeamConfig = self._load_or_init_config()
        self._next_ticket_seq: int = 1
        self._tickets: list[Ticket] = []
        self._load_board()

        self._rooms: list[dict[str, Any]] = []
        self._active_room_id: str = "main"
        self._load_rooms()

        self._room_messages: dict[str, list[ChatMessage]] = {}
        self._room_sessions: dict[str, dict[str, str]] = {}
        self._room_context: dict[str, dict[str, dict[str, Any]]] = {}
        self._room_team_config: dict[str, dict[str, dict[str, Any]]] = {}

        self._migrate_legacy_main_room()
        self._materialize_missing_artifacts(self._active_room_id)

    # ------------------------------------------------------------------ per-room state paths
    def _rid(self, room_id: str | None = None) -> str:
        return (room_id or self._active_room_id or "main").strip() or "main"

    def room_state_dir(self, room_id: str | None = None) -> Path:
        return self.rooms_root / self._rid(room_id)

    def chat_path_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "chat.jsonl"

    def chat_index_path_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "chat_index.md"

    def messages_dir_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "messages"

    def sessions_path_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "member_sessions.json"

    def native_sessions_dir_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "sessions"

    def member_context_path_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "member_context.json"

    def team_config_path_for(self, room_id: str | None = None) -> Path:
        return self.room_state_dir(room_id) / "team_config.json"

    @property
    def chat_path(self) -> Path:
        return self.chat_path_for()

    @property
    def chat_index_path(self) -> Path:
        return self.chat_index_path_for()

    @property
    def messages_dir(self) -> Path:
        return self.messages_dir_for()

    @property
    def native_sessions_dir(self) -> Path:
        return self.native_sessions_dir_for()

    def _migrate_legacy_state_dir(self) -> None:
        """One-time migration from legacy `<workspace>/.kentc-agent/breezeteam/` to `<workspace>/.breezeteam/`."""
        legacy_dir = self.workspace / STATE_DIR / "breezeteam"
        if not legacy_dir.is_dir():
            return
        if not self.state_dir.exists():
            try:
                shutil.move(str(legacy_dir), str(self.state_dir))
                return
            except OSError:
                pass
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for child in list(legacy_dir.iterdir()):
            dst = self.state_dir / child.name
            if not dst.exists():
                try:
                    shutil.move(str(child), str(dst))
                except OSError:
                    pass
        try:
            if not any(legacy_dir.iterdir()):
                legacy_dir.rmdir()
        except OSError:
            pass

    def _migrate_legacy_main_room(self) -> None:
        """One-time migration of legacy root chat/session files into `.breezeteam/rooms/main/`."""
        main_dir = self.room_state_dir("main")
        legacy_items = (
            "chat.jsonl",
            "chat_index.md",
            "member_sessions.json",
            "member_context.json",
            "messages",
            "sessions",
        )
        has_legacy = any((self.state_dir / name).exists() for name in legacy_items)
        if not has_legacy:
            return
        main_dir.mkdir(parents=True, exist_ok=True)
        for name in legacy_items:
            src = self.state_dir / name
            dst = main_dir / name
            if src.exists() and not dst.exists():
                try:
                    shutil.move(str(src), str(dst))
                except OSError:
                    pass

    def _materialize_missing_artifacts(self, room_id: str | None = None) -> None:
        """Ensure existing board tickets and room chat history have readable Markdown pointer files on disk."""
        with self._lock:
            for t in self._tickets:
                if not (self.tickets_dir / f"{t.id.upper()}.md").is_file():
                    self._write_ticket_artifact_unlocked(t)
            rid = self._rid(room_id)
            msgs = self._ensure_room_messages_unlocked(rid)
            wrote_any = False
            mdir = self.messages_dir_for(rid)
            for m in msgs:
                if m.id and m.text.strip() and m.sender_type in ("agent", "user"):
                    if not (mdir / f"{m.id}.md").is_file():
                        self._write_message_artifact_unlocked(m, rid)
                        wrote_any = True
            if msgs and (wrote_any or not self.chat_index_path_for(rid).is_file()):
                self._write_chat_index_unlocked(rid)

    # ------------------------------------------------------------------ config & roster
    def _load_or_init_config(self) -> TeamConfig:
        if not self.config_path.is_file():
            cfg = default_team_config()
            self._save_config_unlocked(cfg)
            return cfg
        return self._parse_config_file(self.config_path)

    def _parse_config_file(self, path: Path) -> TeamConfig:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            raise ValueError(f"{path}: invalid YAML: {e}") from None
        if raw is None:
            return default_team_config()
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: expected a YAML mapping")
        raw_members = raw.get("members")
        members: list[TeamMember] = []
        seen: set[str] = set()
        if isinstance(raw_members, list):
            for idx, item in enumerate(raw_members):
                m = TeamMember.from_dict(item, index=idx)
                if m.id in seen:
                    raise ValueError(f"{path}: duplicate member id {m.id!r}")
                seen.add(m.id)
                members.append(m)
        elif raw_members is not None:
            raise ValueError(f"{path}: 'members' must be a list")
        return TeamConfig(
            name=str(raw.get("name") or "BreezeTeam"),
            max_relay_depth=int(raw.get("max_relay_depth", 3)),
            members=members,
        )

    def _save_config_unlocked(self, cfg: TeamConfig) -> None:
        payload = {
            "name": cfg.name,
            "max_relay_depth": cfg.max_relay_depth,
            "members": [m.to_yaml_dict() for m in cfg.members],
        }
        _atomic_write_text(self.config_path, yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))

    def config(self) -> TeamConfig:
        with self._lock:
            return TeamConfig(
                name=self._config.name,
                max_relay_depth=self._config.max_relay_depth,
                members=list(self._config.members),
            )

    def reload_config(self) -> TeamConfig:
        with self._lock:
            self._config = self._load_or_init_config()
            return self.config()

    def update_settings(self, *, name: str | None = None, max_relay_depth: int | None = None) -> TeamConfig:
        with self._lock:
            if name is not None:
                cleaned = name.strip()
                if not cleaned:
                    raise ValueError("team name cannot be empty")
                self._config.name = cleaned
            if max_relay_depth is not None:
                self._config.max_relay_depth = max(0, min(8, int(max_relay_depth)))
            self._save_config_unlocked(self._config)
            return self.config()

    def member(self, member_id: str) -> TeamMember:
        mid = (member_id or "").strip().lower()
        with self._lock:
            for m in self._config.members:
                if m.id == mid:
                    return m
        raise KeyError(f"unknown member {member_id!r}")

    def list_members(self) -> list[TeamMember]:
        with self._lock:
            return list(self._config.members)

    def upsert_member(self, raw: dict[str, Any], *, member_id: str | None = None) -> TeamMember:
        with self._lock:
            spec = dict(raw)
            if member_id is not None:
                spec["id"] = member_id
            existing_idx = next(
                (i for i, m in enumerate(self._config.members) if m.id == str(spec.get("id", "")).strip().lower()),
                None,
            )
            # Preserve existing raw api_key if not explicitly overwritten
            if existing_idx is not None and not spec.get("api_key"):
                spec["api_key"] = self._config.members[existing_idx].api_key
            member = TeamMember.from_dict(spec, index=len(self._config.members))
            permission_changed = False
            if existing_idx is not None:
                permission_changed = (
                    self._config.members[existing_idx].permission != member.permission
                    or self._config.members[existing_idx].provider != member.provider
                )
                self._config.members[existing_idx] = member
            else:
                self._config.members.append(member)
            self._save_config_unlocked(self._config)
            if permission_changed:
                # CLI sessions (e.g. `codex exec resume`) inherit their initial sandbox/permission mode.
                self._clear_member_session_all_rooms_unlocked(member.id)
            return member

    def delete_member(self, member_id: str) -> None:
        mid = (member_id or "").strip().lower()
        with self._lock:
            before = len(self._config.members)
            self._config.members = [m for m in self._config.members if m.id != mid]
            if len(self._config.members) == before:
                raise KeyError(f"unknown member {member_id!r}")
            self._save_config_unlocked(self._config)
            self._clear_member_session_all_rooms_unlocked(mid)

    # ------------------------------------------------------------------ member CLI sessions (per room)
    def _ensure_room_sessions_unlocked(self, room_id: str) -> dict[str, str]:
        if room_id in self._room_sessions:
            return self._room_sessions[room_id]
        path = self.sessions_path_for(room_id)
        loaded: dict[str, str] = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    loaded = {
                        str(k): str(v) for k, v in data.items()
                        if isinstance(k, str) and isinstance(v, str) and v.strip()
                    }
            except (OSError, json.JSONDecodeError):
                loaded = {}
        self._room_sessions[room_id] = loaded
        return loaded

    def _save_room_sessions_unlocked(self, room_id: str) -> None:
        sessions = self._ensure_room_sessions_unlocked(room_id)
        _atomic_write_text(self.sessions_path_for(room_id), json.dumps(sessions, ensure_ascii=False, indent=2))

    def _clear_member_session_all_rooms_unlocked(self, member_id: str) -> None:
        room_ids = {r["id"] for r in self._rooms} | set(self._room_sessions.keys())
        for rid in room_ids:
            sessions = self._ensure_room_sessions_unlocked(rid)
            if member_id in sessions:
                del sessions[member_id]
                self._save_room_sessions_unlocked(rid)

    def get_member_session(self, member_id: str, room_id: str | None = None) -> str:
        with self._lock:
            return self._ensure_room_sessions_unlocked(self._rid(room_id)).get(member_id, "")

    def set_member_session(self, member_id: str, session_id: str, room_id: str | None = None) -> None:
        with self._lock:
            rid = self._rid(room_id)
            sessions = self._ensure_room_sessions_unlocked(rid)
            if session_id:
                sessions[member_id] = session_id
            else:
                sessions.pop(member_id, None)
            self._save_room_sessions_unlocked(rid)

    def clear_member_session(self, member_id: str, room_id: str | None = None) -> None:
        with self._lock:
            rid = self._rid(room_id)
            sessions = self._ensure_room_sessions_unlocked(rid)
            sessions.pop(member_id, None)
            self._save_room_sessions_unlocked(rid)
            native_file = self.native_sessions_dir_for(rid) / f"{member_id}.jsonl"
        if native_file.is_file():
            try:
                native_file.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------ Jira board
    def _load_board(self) -> None:
        if not self.board_path.is_file():
            self._tickets = []
            self._next_ticket_seq = 1
            return
        try:
            data = json.loads(self.board_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        self._next_ticket_seq = max(1, int(data.get("next_seq", 1)))
        loaded: list[Ticket] = []
        for item in data.get("tickets") or []:
            if not isinstance(item, dict):
                continue
            try:
                t = Ticket.from_dict(item)
                # Recover interrupted runs cleanly on startup
                if t.run_status == "running":
                    t.run_status = "idle"
                loaded.append(t)
            except ValueError:
                continue
        self._tickets = loaded

    def _save_board_unlocked(self) -> None:
        payload = {
            "next_seq": self._next_ticket_seq,
            "tickets": [t.to_dict() for t in self._tickets],
        }
        _atomic_write_text(self.board_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def list_tickets(self) -> list[Ticket]:
        with self._lock:
            return [Ticket.from_dict(t.to_dict()) for t in self._tickets]

    def get_ticket(self, ticket_id: str) -> Ticket:
        tid = (ticket_id or "").strip().upper()
        with self._lock:
            for t in self._tickets:
                if t.id.upper() == tid:
                    return Ticket.from_dict(t.to_dict())
        raise KeyError(f"unknown ticket {ticket_id!r}")

    def create_ticket(
        self,
        *,
        title: str,
        description: str = "",
        status: str = "backlog",
        priority: str = "P1",
        assignee: str = "",
        labels: list[str] | None = None,
    ) -> Ticket:
        with self._lock:
            now = time.time()
            tid = f"BT-{self._next_ticket_seq}"
            ticket = Ticket(
                id=tid,
                title=title,
                description=description,
                status=status,
                priority=priority,
                assignee=assignee,
                labels=labels or [],
                created_at=now,
                updated_at=now,
            )
            self._next_ticket_seq += 1
            self._tickets.append(ticket)
            self._save_board_unlocked()
            self._write_ticket_artifact_unlocked(ticket)
            return Ticket.from_dict(ticket.to_dict())

    def update_ticket(self, ticket_id: str, patch: dict[str, Any]) -> Ticket:
        tid = (ticket_id or "").strip().upper()
        with self._lock:
            for idx, cur in enumerate(self._tickets):
                if cur.id.upper() != tid:
                    continue
                data = cur.to_dict()
                if "title" in patch and patch["title"] is not None:
                    data["title"] = str(patch["title"])
                if "description" in patch and patch["description"] is not None:
                    data["description"] = str(patch["description"])
                if "status" in patch and patch["status"] is not None:
                    st = str(patch["status"]).strip().lower()
                    if st not in TICKET_STATUSES:
                        raise ValueError(f"invalid ticket status {st!r}")
                    data["status"] = st
                if "priority" in patch and patch["priority"] is not None:
                    pr = str(patch["priority"]).strip().upper()
                    if pr not in TICKET_PRIORITIES:
                        raise ValueError(f"invalid ticket priority {pr!r}")
                    data["priority"] = pr
                if "assignee" in patch and patch["assignee"] is not None:
                    data["assignee"] = str(patch["assignee"]).strip().lower()
                if "labels" in patch and patch["labels"] is not None:
                    if not isinstance(patch["labels"], list):
                        raise ValueError("labels must be a list of strings")
                    data["labels"] = [str(x).strip() for x in patch["labels"] if str(x).strip()]
                if "run_status" in patch and patch["run_status"] is not None:
                    data["run_status"] = str(patch["run_status"]).strip().lower()
                data["updated_at"] = time.time()
                updated = Ticket.from_dict(data)
                self._tickets[idx] = updated
                self._save_board_unlocked()
                self._write_ticket_artifact_unlocked(updated)
                return Ticket.from_dict(updated.to_dict())
        raise KeyError(f"unknown ticket {ticket_id!r}")

    def add_ticket_comment(
        self,
        ticket_id: str,
        *,
        author: str,
        author_type: str,
        text: str,
        provider: str = "",
    ) -> Ticket:
        body = (text or "").strip()
        if not body:
            raise ValueError("comment text cannot be empty")
        tid = (ticket_id or "").strip().upper()
        with self._lock:
            for t in self._tickets:
                if t.id.upper() != tid:
                    continue
                t.comments.append(
                    TicketComment(
                        id=uuid.uuid4().hex[:10],
                        author=author,
                        author_type=author_type,
                        text=body,
                        ts=time.time(),
                        provider=provider,
                    )
                )
                t.updated_at = time.time()
                self._save_board_unlocked()
                self._write_ticket_artifact_unlocked(t)
                return Ticket.from_dict(t.to_dict())
        raise KeyError(f"unknown ticket {ticket_id!r}")

    def delete_ticket(self, ticket_id: str) -> None:
        tid = (ticket_id or "").strip().upper()
        with self._lock:
            before = len(self._tickets)
            self._tickets = [t for t in self._tickets if t.id.upper() != tid]
            if len(self._tickets) == before:
                raise KeyError(f"unknown ticket {ticket_id!r}")
            self._save_board_unlocked()
            artifact = self.tickets_dir / f"{tid}.md"
            if artifact.is_file():
                try:
                    artifact.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------ shared pointer artifacts
    def _rel_posix(self, path: Path) -> str:
        try:
            return path.relative_to(self.workspace).as_posix()
        except ValueError:
            return path.as_posix()

    def chat_index_rel_path(self, room_id: str | None = None) -> str:
        return self._rel_posix(self.chat_index_path_for(room_id))

    def message_rel_path(self, msg_id: str, room_id: str | None = None) -> str:
        if not msg_id:
            return ""
        path = self.messages_dir_for(room_id) / f"{msg_id}.md"
        return self._rel_posix(path) if path.is_file() else ""

    def ticket_rel_path(self, ticket_id: str) -> str:
        tid = (ticket_id or "").strip().upper()
        if not tid:
            return ""
        return self._rel_posix(self.tickets_dir / f"{tid}.md")

    def _write_ticket_artifact_unlocked(self, ticket: Ticket) -> None:
        lines = [
            f"# {ticket.id}: {ticket.title}",
            "",
            f"- **Status:** {ticket.status}",
            f"- **Priority:** {ticket.priority}",
            f"- **Assignee:** {f'@{ticket.assignee}' if ticket.assignee else 'unassigned'}",
            f"- **Labels:** {', '.join(ticket.labels) if ticket.labels else 'none'}",
            f"- **Run status:** {ticket.run_status}",
            "",
            "## Description",
            "",
            ticket.description or "(none)",
            "",
            "## Comments & Agent Reports",
            "",
        ]
        if not ticket.comments:
            lines.append("(no comments yet)")
        else:
            for c in ticket.comments:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(c.ts))
                prov = f" · {c.provider}" if c.provider else ""
                lines.append(f"### [{c.id}] {c.author}{prov} ({stamp})")
                lines.append("")
                lines.append(c.text)
                lines.append("")
        _atomic_write_text(self.tickets_dir / f"{ticket.id.upper()}.md", "\n".join(lines).rstrip() + "\n")

    def _write_message_artifact_unlocked(self, msg: ChatMessage, room_id: str) -> None:
        if not msg.id or not msg.text.strip():
            return
        if msg.sender_type not in ("agent", "user"):
            return
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(msg.ts))
        sender_tag = f"@{msg.sender_id}" if msg.sender_type == "agent" else msg.sender_id
        lines = [
            f"# Message {msg.id}",
            "",
            f"- **Room:** {room_id}",
            f"- **Sender:** {msg.sender_name} ({sender_tag}, {msg.sender_type})",
            f"- **Provider:** {msg.provider or 'user'}",
            f"- **Ticket:** {msg.ticket_id or 'none'}",
            f"- **Status:** {msg.status}",
            f"- **Timestamp:** {stamp}",
            "",
            msg.text,
            "",
        ]
        _atomic_write_text(self.messages_dir_for(room_id) / f"{msg.id}.md", "\n".join(lines))

    def _write_chat_index_unlocked(self, room_id: str) -> None:
        msgs = self._ensure_room_messages_unlocked(room_id)
        lines = [
            f"# BreezeTeam Group Chat Index (`{room_id}`)",
            "",
            "Read any `messages/<msg_id>.md` file for the full verbatim output of that turn.",
            "",
            "| msg_id | sender | ticket | chars | file | preview |",
            "| --- | --- | --- | ---: | --- | --- |",
        ]
        for m in msgs[-60:]:
            if not m.text.strip():
                continue
            sender = f"{m.sender_name} (@{m.sender_id})" if m.sender_type == "agent" else m.sender_name
            rel = self.message_rel_path(m.id, room_id)
            preview = " ".join(m.text.split())[:90].replace("|", "\\|")
            lines.append(
                f"| `{m.id}` | {sender.replace('|', '/')} | {m.ticket_id or '-'} | {len(m.text)} "
                f"| `{rel or '-'}` | {preview} |"
            )
        _atomic_write_text(self.chat_index_path_for(room_id), "\n".join(lines) + "\n")

    # ------------------------------------------------------------------ group chat (per room)
    def _ensure_room_messages_unlocked(self, room_id: str) -> list[ChatMessage]:
        if room_id in self._room_messages:
            return self._room_messages[room_id]
        path = self.chat_path_for(room_id)
        if not path.is_file():
            self._room_messages[room_id] = []
            return self._room_messages[room_id]
        msgs: dict[str, ChatMessage] = {}
        order: list[str] = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(raw, dict) or not raw.get("id"):
                    continue
                m = ChatMessage.from_dict(raw)
                if m.status == "streaming":
                    m.status = "stopped"
                if m.id not in msgs:
                    order.append(m.id)
                msgs[m.id] = m
        except OSError:
            self._room_messages[room_id] = []
            return self._room_messages[room_id]
        self._room_messages[room_id] = [msgs[mid] for mid in order][-500:]
        return self._room_messages[room_id]

    def list_messages(self, limit: int = 200, room_id: str | None = None) -> list[ChatMessage]:
        with self._lock:
            msgs = self._ensure_room_messages_unlocked(self._rid(room_id))
            return [ChatMessage.from_dict(m.to_dict()) for m in msgs[-limit:]]

    def save_message(self, msg: ChatMessage, room_id: str | None = None) -> ChatMessage:
        with self._lock:
            rid = self._rid(room_id)
            msgs = self._ensure_room_messages_unlocked(rid)
            for idx, existing in enumerate(msgs):
                if existing.id == msg.id:
                    msgs[idx] = msg
                    break
            else:
                msgs.append(msg)
                if len(msgs) > 500:
                    del msgs[:-500]
            cpath = self.chat_path_for(rid)
            cpath.parent.mkdir(parents=True, exist_ok=True)
            with cpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(msg.to_dict(), ensure_ascii=False) + "\n")
            self._write_message_artifact_unlocked(msg, rid)
            self._write_chat_index_unlocked(rid)
            return ChatMessage.from_dict(msg.to_dict())

    def clear_chat(self, room_id: str | None = None) -> None:
        with self._lock:
            rid = self._rid(room_id)
            self._room_messages[rid] = []
            _atomic_write_text(self.chat_path_for(rid), "")
            self._write_chat_index_unlocked(rid)
            mdir = self.messages_dir_for(rid)
            if mdir.is_dir():
                for f in mdir.glob("*.md"):
                    try:
                        f.unlink()
                    except OSError:
                        pass

    # ------------------------------------------------------------------ group-chat rooms (folders)
    def _load_rooms(self) -> None:
        default_room = {
            "id": "main",
            "name": "Main Group Chat",
            "folder": ".",
            "created_at": time.time(),
        }
        if not self.rooms_path.is_file():
            self._rooms = [default_room]
            self._active_room_id = "main"
            self._save_rooms_unlocked()
            return
        try:
            data = json.loads(self.rooms_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._rooms = [default_room]
            self._active_room_id = "main"
            return
        rooms = [r for r in (data.get("rooms") or []) if isinstance(r, dict) and r.get("id")]
        if not rooms:
            rooms = [default_room]
        self._rooms = rooms
        active = str(data.get("active_room_id") or rooms[0]["id"])
        self._active_room_id = active if any(r["id"] == active for r in rooms) else rooms[0]["id"]

    def _save_rooms_unlocked(self) -> None:
        payload = {"active_room_id": self._active_room_id, "rooms": self._rooms}
        _atomic_write_text(self.rooms_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._rooms]

    def active_room(self) -> dict[str, Any]:
        with self._lock:
            for r in self._rooms:
                if r["id"] == self._active_room_id:
                    return dict(r)
            return dict(self._rooms[0])

    def get_room(self, room_id: str) -> dict[str, Any]:
        rid = (room_id or "").strip()
        with self._lock:
            for r in self._rooms:
                if r["id"] == rid:
                    return dict(r)
        raise KeyError(f"unknown room {room_id!r}")

    def create_room(self, *, name: str, folder: str = "") -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("room name cannot be empty")
        with self._lock:
            base_slug = slugify_room(clean_name)
            existing = {r["id"] for r in self._rooms}
            rid = base_slug
            n = 2
            while rid in existing:
                rid = f"{base_slug}-{n}"
                n += 1

            raw_folder = (folder or "").strip()
            if not raw_folder:
                rel_folder = f"rooms/{rid}"
            elif raw_folder in (".", "./"):
                rel_folder = "."
            else:
                rel_folder = raw_folder.strip("/")
            resolved = inside_workspace(self.workspace, "" if rel_folder == "." else rel_folder, allow_breezeteam_artifacts=False)
            resolved.mkdir(parents=True, exist_ok=True)
            norm_folder = "." if resolved == self.workspace else resolved.relative_to(self.workspace).as_posix()

            room = {
                "id": rid,
                "name": clean_name,
                "folder": norm_folder,
                "created_at": time.time(),
            }
            self._rooms.append(room)
            self._active_room_id = rid
            self._save_rooms_unlocked()
            self.room_state_dir(rid).mkdir(parents=True, exist_ok=True)
            return dict(room)

    def select_room(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            room = self.get_room(room_id)
            self._active_room_id = room["id"]
            self._save_rooms_unlocked()
            self._materialize_missing_artifacts(room["id"])
            return room

    def delete_room(self, room_id: str) -> None:
        rid = (room_id or "").strip()
        with self._lock:
            if len(self._rooms) <= 1:
                raise ValueError("cannot delete the last remaining room")
            before = len(self._rooms)
            self._rooms = [r for r in self._rooms if r["id"] != rid]
            if len(self._rooms) == before:
                raise KeyError(f"unknown room {room_id!r}")
            if self._active_room_id == rid:
                self._active_room_id = self._rooms[0]["id"]
            self._save_rooms_unlocked()

    # ------------------------------------------------------------------ per-member context telemetry (per room)
    def _ensure_room_context_unlocked(self, room_id: str) -> dict[str, dict[str, Any]]:
        if room_id in self._room_context:
            return self._room_context[room_id]
        path = self.member_context_path_for(room_id)
        loaded: dict[str, dict[str, Any]] = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    loaded = data
            except (OSError, json.JSONDecodeError):
                loaded = {}
        self._room_context[room_id] = loaded
        return loaded

    def record_member_context(
        self,
        member_id: str,
        *,
        system_instructions: str,
        last_prompt: str,
        room_folder: str = ".",
        ticket_id: str = "",
        config_sig: str = "",
        room_id: str | None = None,
    ) -> None:
        with self._lock:
            rid = self._rid(room_id)
            ctx_map = self._ensure_room_context_unlocked(rid)
            ctx_map[member_id] = {
                "system_instructions": system_instructions,
                "last_prompt": last_prompt,
                "room_folder": room_folder,
                "ticket_id": ticket_id,
                "config_sig": config_sig,
                "updated_at": time.time(),
            }
            _atomic_write_text(
                self.member_context_path_for(rid),
                json.dumps(ctx_map, ensure_ascii=False, indent=2),
            )

    def get_member_context(self, member_id: str, room_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            return dict(self._ensure_room_context_unlocked(self._rid(room_id)).get(member_id) or {})

    # ------------------------------------------------------------------ per-room member skills & persona config
    @staticmethod
    def _normalize_member_room_cfg(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {"persona": "", "skills": []}
        persona = str(raw.get("persona") or "").strip()
        raw_skills = raw.get("skills")
        skills: list[str] = []
        if isinstance(raw_skills, list):
            seen: set[str] = set()
            for item in raw_skills:
                name = str(item or "").strip()
                if name and name not in seen:
                    seen.add(name)
                    skills.append(name)
        return {"persona": persona, "skills": skills}

    def _ensure_room_team_config_unlocked(self, room_id: str) -> dict[str, dict[str, Any]]:
        if room_id in self._room_team_config:
            return self._room_team_config[room_id]
        path = self.team_config_path_for(room_id)
        loaded: dict[str, dict[str, Any]] = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    loaded = {
                        str(k): self._normalize_member_room_cfg(v)
                        for k, v in data.items()
                        if str(k).strip()
                    }
            except (OSError, json.JSONDecodeError):
                loaded = {}
        self._room_team_config[room_id] = loaded
        return loaded

    def get_room_team_config(self, room_id: str | None = None) -> dict[str, dict[str, Any]]:
        with self._lock:
            rid = self._rid(room_id)
            cfg_map = self._ensure_room_team_config_unlocked(rid)
            return {
                mid: {"persona": v["persona"], "skills": list(v["skills"])}
                for mid, v in cfg_map.items()
            }

    def get_member_room_config(self, member_id: str, room_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            rid = self._rid(room_id)
            entry = self._ensure_room_team_config_unlocked(rid).get(member_id)
            if not entry:
                return {"persona": "", "skills": []}
            return {"persona": entry["persona"], "skills": list(entry["skills"])}

    def set_member_room_config(
        self,
        member_id: str,
        *,
        persona: str | None = None,
        skills: list[str] | None = None,
        room_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            rid = self._rid(room_id)
            cfg_map = self._ensure_room_team_config_unlocked(rid)
            cur = self._normalize_member_room_cfg(cfg_map.get(member_id))
            if persona is not None:
                cur["persona"] = str(persona).strip()
            if skills is not None:
                seen: set[str] = set()
                cleaned: list[str] = []
                for item in skills:
                    name = str(item or "").strip()
                    if name and name not in seen:
                        seen.add(name)
                        cleaned.append(name)
                cur["skills"] = cleaned
            cfg_map[member_id] = cur
            _atomic_write_text(
                self.team_config_path_for(rid),
                json.dumps(cfg_map, ensure_ascii=False, indent=2),
            )
            return {"persona": cur["persona"], "skills": list(cur["skills"])}
