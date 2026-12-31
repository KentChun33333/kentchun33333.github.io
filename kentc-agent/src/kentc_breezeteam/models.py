"""Domain models and validation for BreezeTeam (members, Jira-like tickets, and group chat)."""

from __future__ import annotations

import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from kentc_agent.adapters.llm import OPENROUTER_MODEL, OPENROUTER_URL
from kentc_agent.config import Settings

PROVIDERS = ("openai", "openrouter", "qwen38", "chatgpt", "antigravity_cli", "codex_cli")
PERMISSION_MODES = ("read_only", "workspace_write", "full_auto")
TICKET_STATUSES = ("backlog", "in_progress", "review", "done")
TICKET_PRIORITIES = ("P0", "P1", "P2", "P3")

MEMBER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
RESERVED_HANDLES = frozenset({"all", "everyone", "here", "user", "system", "team"})

DEFAULT_COLORS = (
    "#1d8a68",  # mint green
    "#3b6fd8",  # cobalt blue
    "#d97757",  # terracotta
    "#6d4aff",  # lavender purple
    "#b8860b",  # warm amber
    "#b84238",  # brick red
)


def validate_member_id(raw: str) -> str:
    mid = (raw or "").strip().lower()
    if not MEMBER_ID_RE.fullmatch(mid):
        raise ValueError("member id must start with a letter and use 1-32 lowercase letters, digits, '-' or '_'")
    if mid in RESERVED_HANDLES:
        raise ValueError(f"member id {mid!r} is reserved")
    return mid


@dataclass
class TeamMember:
    id: str
    name: str
    role: str = ""
    provider: str = "openai"
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    api_key_env: str = ""
    qwen_backend: str = "coordinator"
    qwen_context_window: int = 60_000
    reasoning_effort: str = ""
    permission: str = "read_only"
    cli_bin: str = ""
    system_prompt: str = ""
    color: str = "#1d8a68"
    enabled: bool = True

    def __post_init__(self) -> None:
        self.id = validate_member_id(self.id)
        self.name = (self.name or self.id).strip()
        self.role = (self.role or "").strip()
        self.provider = (self.provider or "openai").strip().lower()
        if self.provider not in PROVIDERS:
            raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}")
        self.permission = (self.permission or "read_only").strip().lower()
        if self.permission not in PERMISSION_MODES:
            raise ValueError(f"permission must be one of {', '.join(PERMISSION_MODES)}")
        self.model = (self.model or "").strip()
        self.base_url = (self.base_url or "").strip()
        self.api_key = (self.api_key or "").strip()
        self.api_key_env = (self.api_key_env or "").strip()
        self.qwen_backend = (self.qwen_backend or "coordinator").strip().lower() or "coordinator"
        self.qwen_context_window = int(self.qwen_context_window or 60_000)
        self.reasoning_effort = (self.reasoning_effort or "").strip().lower()
        self.cli_bin = (self.cli_bin or "").strip()
        self.system_prompt = (self.system_prompt or "").strip()
        self.color = (self.color or DEFAULT_COLORS[0]).strip()
        self.enabled = bool(self.enabled)

    def resolved_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.getenv(self.api_key_env, "").strip()
        if self.provider == "openrouter":
            return os.getenv("OPENROUTER_API_KEY", "").strip()
        return ""

    def to_settings(self, base: Settings) -> Settings:
        """Build isolated kentc_agent Settings for native LLM providers."""
        same = self.provider == base.provider
        base_url = self.base_url or (base.base_url if same else Settings.base_url)
        if self.provider == "openrouter" and not self.base_url:
            base_url = OPENROUTER_URL
        model = self.model or (base.model if same else "")
        if self.provider == "openrouter" and not model:
            model = OPENROUTER_MODEL
        api_key = self.resolved_api_key() or (base.api_key if same else "")
        return base.with_overrides(
            provider=self.provider,
            base_url=base_url,
            api_key=api_key,
            model=model,
            qwen_backend=self.qwen_backend,
            qwen_context_window=self.qwen_context_window,
            reasoning_effort=self.reasoning_effort or base.reasoning_effort,
        )

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serializable dict for team.yaml (omits empty defaults, never writes env-sourced secrets)."""
        data: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "provider": self.provider,
            "permission": self.permission,
            "color": self.color,
            "enabled": self.enabled,
        }
        if self.model:
            data["model"] = self.model
        if self.base_url:
            data["base_url"] = self.base_url
        if self.api_key_env:
            data["api_key_env"] = self.api_key_env
        if self.provider == "qwen38":
            data["qwen_backend"] = self.qwen_backend
            data["qwen_context_window"] = self.qwen_context_window
        if self.reasoning_effort:
            data["reasoning_effort"] = self.reasoning_effort
        if self.cli_bin:
            data["cli_bin"] = self.cli_bin
        if self.system_prompt:
            data["system_prompt"] = self.system_prompt
        return data

    def public_dict(self, *, busy: bool = False, session_id: str = "") -> dict[str, Any]:
        """Browser-safe representation (raw API keys are never exposed)."""
        display_url = self.base_url
        display_model = self.model
        if self.provider == "openrouter":
            display_url = display_url or OPENROUTER_URL
            display_model = display_model or OPENROUTER_MODEL
        elif self.provider == "chatgpt":
            display_url = "chatgpt://oauth"
            display_model = display_model or "codex-default"
        elif self.provider == "antigravity_cli":
            display_url = self.cli_bin or "agy"
            display_model = display_model or "agy-default"
        elif self.provider == "codex_cli":
            display_url = self.cli_bin or "codex"
            display_model = display_model or "codex-default"
        elif self.provider == "openai":
            display_url = display_url or Settings.base_url

        has_key = bool(self.resolved_api_key()) or self.provider in (
            "qwen38", "chatgpt", "antigravity_cli", "codex_cli",
        )
        return {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "provider": self.provider,
            "model": display_model,
            "base_url": display_url,
            "api_key_env": self.api_key_env,
            "has_api_key": has_key,
            "qwen_backend": self.qwen_backend if self.provider == "qwen38" else "",
            "qwen_context_window": self.qwen_context_window if self.provider == "qwen38" else 0,
            "reasoning_effort": self.reasoning_effort,
            "permission": self.permission,
            "cli_bin": self.cli_bin,
            "system_prompt": self.system_prompt,
            "color": self.color,
            "enabled": self.enabled,
            "busy": busy,
            "has_session": bool(session_id),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], index: int = 0) -> TeamMember:
        if not isinstance(raw, dict):
            raise ValueError("member spec must be a mapping")
        return cls(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or raw.get("id") or ""),
            role=str(raw.get("role") or ""),
            provider=str(raw.get("provider") or "openai"),
            model=str(raw.get("model") or ""),
            base_url=str(raw.get("base_url") or ""),
            api_key=str(raw.get("api_key") or ""),
            api_key_env=str(raw.get("api_key_env") or ""),
            qwen_backend=str(raw.get("qwen_backend") or "coordinator"),
            qwen_context_window=int(raw.get("qwen_context_window") or 60_000),
            reasoning_effort=str(raw.get("reasoning_effort") or ""),
            permission=str(raw.get("permission") or "read_only"),
            cli_bin=str(raw.get("cli_bin") or ""),
            system_prompt=str(raw.get("system_prompt") or ""),
            color=str(raw.get("color") or DEFAULT_COLORS[index % len(DEFAULT_COLORS)]),
            enabled=bool(raw.get("enabled", True)),
        )


@dataclass
class TeamConfig:
    name: str = "BreezeTeam"
    max_relay_depth: int = 3
    members: list[TeamMember] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.name = (self.name or "BreezeTeam").strip()
        self.max_relay_depth = max(0, min(8, int(self.max_relay_depth)))


@dataclass
class TicketComment:
    id: str
    author: str
    author_type: str  # user | agent | system
    text: str
    ts: float = field(default_factory=time.time)
    provider: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TicketComment:
        return cls(
            id=str(raw.get("id") or ""),
            author=str(raw.get("author") or "unknown"),
            author_type=str(raw.get("author_type") or "user"),
            text=str(raw.get("text") or ""),
            ts=float(raw.get("ts") or time.time()),
            provider=str(raw.get("provider") or ""),
        )


@dataclass
class Ticket:
    id: str
    title: str
    description: str = ""
    status: str = "backlog"
    priority: str = "P1"
    assignee: str = ""
    labels: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    comments: list[TicketComment] = field(default_factory=list)
    run_status: str = "idle"  # idle | running | done | error

    def __post_init__(self) -> None:
        self.title = (self.title or "").strip()
        if not self.title:
            raise ValueError("ticket title cannot be empty")
        self.description = (self.description or "").strip()
        if self.status not in TICKET_STATUSES:
            raise ValueError(f"ticket status must be one of {', '.join(TICKET_STATUSES)}")
        if self.priority not in TICKET_PRIORITIES:
            raise ValueError(f"ticket priority must be one of {', '.join(TICKET_PRIORITIES)}")
        self.assignee = (self.assignee or "").strip().lower()
        self.labels = [str(x).strip() for x in (self.labels or []) if str(x).strip()][:12]
        if self.run_status not in ("idle", "running", "done", "error"):
            self.run_status = "idle"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "priority": self.priority,
            "assignee": self.assignee,
            "labels": list(self.labels),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "comments": [c.to_dict() for c in self.comments],
            "run_status": self.run_status,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Ticket:
        return cls(
            id=str(raw.get("id") or ""),
            title=str(raw.get("title") or "Untitled"),
            description=str(raw.get("description") or ""),
            status=str(raw.get("status") or "backlog"),
            priority=str(raw.get("priority") or "P1"),
            assignee=str(raw.get("assignee") or ""),
            labels=list(raw.get("labels") or []),
            created_at=float(raw.get("created_at") or time.time()),
            updated_at=float(raw.get("updated_at") or time.time()),
            comments=[TicketComment.from_dict(c) for c in (raw.get("comments") or []) if isinstance(c, dict)],
            run_status=str(raw.get("run_status") or "idle"),
        )


@dataclass
class ChatMessage:
    id: str
    sender_id: str
    sender_name: str
    sender_type: str  # user | agent | system
    text: str
    ts: float = field(default_factory=time.time)
    provider: str = ""
    permission: str = ""
    color: str = ""
    ticket_id: str = ""
    mentions: list[str] = field(default_factory=list)
    relay_depth: int = 0
    reply_to: str = ""
    status: str = "done"  # streaming | done | error | stopped
    tools: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ChatMessage:
        return cls(
            id=str(raw.get("id") or ""),
            sender_id=str(raw.get("sender_id") or ""),
            sender_name=str(raw.get("sender_name") or ""),
            sender_type=str(raw.get("sender_type") or "user"),
            text=str(raw.get("text") or ""),
            ts=float(raw.get("ts") or time.time()),
            provider=str(raw.get("provider") or ""),
            permission=str(raw.get("permission") or ""),
            color=str(raw.get("color") or ""),
            ticket_id=str(raw.get("ticket_id") or ""),
            mentions=list(raw.get("mentions") or []),
            relay_depth=int(raw.get("relay_depth") or 0),
            reply_to=str(raw.get("reply_to") or ""),
            status=str(raw.get("status") or "done"),
            tools=list(raw.get("tools") or []),
        )
