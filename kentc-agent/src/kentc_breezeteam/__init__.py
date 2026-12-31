"""BreezeTeam: multi-agent Jira board and group-chat dashboard over kentc-agent, Antigravity CLI, and Codex CLI."""

from .models import (
    PERMISSION_MODES,
    PROVIDERS,
    TICKET_PRIORITIES,
    TICKET_STATUSES,
    ChatMessage,
    TeamConfig,
    TeamMember,
    Ticket,
    TicketComment,
)
from .runtime import TeamRuntime

__all__ = [
    "ChatMessage",
    "PERMISSION_MODES",
    "PROVIDERS",
    "TICKET_PRIORITIES",
    "TICKET_STATUSES",
    "TeamConfig",
    "TeamMember",
    "TeamRuntime",
    "Ticket",
    "TicketComment",
]
