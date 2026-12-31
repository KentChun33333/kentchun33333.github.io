"""Safe workspace folder tree and file preview helpers for BreezeTeam (root & room scopes + pointer artifacts)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from kentc_agent.config import STATE_DIR

BREEZETEAM_STATE_DIR = ".breezeteam"
HIDDEN_DIRS = {".git", "__pycache__", ".DS_Store", ".venv", "node_modules", ".pytest_cache"}
PREVIEW_MAX_BYTES = 512 * 1024
_ALLOWED_STATE_SUBPATHS = ("messages", "tickets", "chat_index.md")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify_room(name: str) -> str:
    s = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return s[:40] or "room"


def inside_workspace(workspace: Path, rel: str, *, allow_breezeteam_artifacts: bool = True) -> Path:
    """Resolve `rel` safely inside `workspace`, blocking hidden dirs, `.kentc-agent`, and non-artifact `.breezeteam` files."""
    ws = workspace.resolve()
    cleaned = (rel or "").strip().lstrip("/")
    target = (ws / cleaned).resolve() if cleaned else ws
    if not target.is_relative_to(ws):
        raise ValueError(f"path outside workspace: {rel!r}")
    parts = target.relative_to(ws).parts
    if any(p in HIDDEN_DIRS or p == STATE_DIR for p in parts):
        raise ValueError(f"path not available: {rel!r}")
    if BREEZETEAM_STATE_DIR in parts:
        idx = parts.index(BREEZETEAM_STATE_DIR)
        rest = parts[idx + 1:]
        if not allow_breezeteam_artifacts or not rest:
            raise ValueError(f"path not available: {rel!r}")
        # Only allow .breezeteam/{messages/*, tickets/*, chat_index.md}
        # or .breezeteam/rooms/<room_id>/{messages/*, chat_index.md}
        if rest[0] == "rooms":
            if len(rest) < 3 or rest[2] not in ("messages", "chat_index.md"):
                raise ValueError(f"path not available: {rel!r}")
        elif rest[0] not in _ALLOWED_STATE_SUBPATHS:
            raise ValueError(f"path not available: {rel!r}")
    return target


def file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".html", ".htm"):
        return "html"
    if ext in (".md", ".markdown", ".mdx"):
        return "markdown"
    if ext in (
        ".txt", ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".css", ".json", ".jsonl",
        ".yaml", ".yml", ".toml", ".sh", ".sql", ".csv", ".xml", ".svg", ".ini", ".cfg", ".log",
    ):
        return "text"
    return "text"


def list_tree_dir(
    workspace: Path,
    base_root: Path,
    rel: str = "",
    *,
    dirs_only: bool = False,
) -> list[dict[str, Any]]:
    """List direct children of `base_root / rel`, strictly confined inside both `base_root` and `workspace`."""
    ws = workspace.resolve()
    root = base_root.resolve()
    if not root.is_relative_to(ws):
        raise ValueError("room folder outside workspace")
    cleaned = (rel or "").strip().lstrip("/")
    folder = (root / cleaned).resolve() if cleaned else root
    if not folder.is_relative_to(root) or not folder.is_relative_to(ws):
        raise ValueError(f"path outside folder scope: {rel!r}")
    if not folder.is_dir():
        return []

    entries: list[dict[str, Any]] = []
    for child in folder.iterdir():
        if child.name in HIDDEN_DIRS or child.name in (STATE_DIR, BREEZETEAM_STATE_DIR):
            continue
        try:
            real = child.resolve()
            if not real.is_relative_to(root) or not real.is_relative_to(ws):
                continue
            is_dir = child.is_dir()
            if dirs_only and not is_dir:
                continue
            st = child.stat()
        except OSError:
            continue
        entries.append({
            "name": child.name,
            "path": child.relative_to(root).as_posix(),
            "ws_path": child.relative_to(ws).as_posix(),
            "dir": is_dir,
            "size": None if is_dir else st.st_size,
            "mtime": st.st_mtime,
            "kind": "dir" if is_dir else file_kind(child),
        })
    entries.sort(key=lambda e: (not e["dir"], e["name"].casefold()))
    return entries


def read_file_preview(workspace: Path, rel: str, *, base_root: Path | None = None) -> dict[str, Any]:
    """Read a workspace text/markdown/html file safely for the Right Panel Render/Raw viewer."""
    ws = workspace.resolve()
    cleaned = (rel or "").strip().lstrip("/")
    if not cleaned:
        raise ValueError("file path is required")

    if base_root is not None and not cleaned.startswith(f"{BREEZETEAM_STATE_DIR}/"):
        root = base_root.resolve()
        candidate = (root / cleaned).resolve()
        if candidate.is_relative_to(ws) and candidate.is_file():
            rel_from_ws = candidate.relative_to(ws).as_posix()
        elif (ws / cleaned).resolve().is_relative_to(ws):
            rel_from_ws = cleaned
        else:
            raise ValueError(f"path outside workspace: {rel!r}")
    else:
        rel_from_ws = cleaned

    path = inside_workspace(ws, rel_from_ws, allow_breezeteam_artifacts=True)
    if not path.is_file():
        raise FileNotFoundError(f"file not found: {rel}")

    size = path.stat().st_size
    raw = path.read_bytes()[:PREVIEW_MAX_BYTES]
    truncated = size > PREVIEW_MAX_BYTES

    # Reject binary blobs gracefully
    if b"\x00" in raw[:4096]:
        return {
            "path": path.relative_to(ws).as_posix(),
            "name": path.name,
            "kind": "binary",
            "size": size,
            "truncated": truncated,
            "text": "",
        }

    text = raw.decode("utf-8", errors="replace")
    return {
        "path": path.relative_to(ws).as_posix(),
        "name": path.name,
        "kind": file_kind(path),
        "size": size,
        "truncated": truncated,
        "text": text,
    }
