"""Native kentc-agent skills and personas catalog for BreezeTeam.

Always reads strictly from the kentc-agent repository's own `skills/` and `personas/` directories
regardless of which `--workspace` directory BreezeTeam is running against. Workspace-level skills
are intentionally left to each agent's own discovery mechanisms.
"""

from __future__ import annotations

from pathlib import Path

from kentc_agent.skills import FRONT_RE, NAME_RE

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = REPO_ROOT / "skills"
DEFAULT_PERSONAS_DIR = REPO_ROOT / "personas"


def _skill_description(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    front = FRONT_RE.match(raw)
    if front:
        for line in front.group(0).splitlines():
            if line.startswith("description:"):
                desc = line.split(":", 1)[1].strip().strip("\"'")
                if desc:
                    return desc
    body = FRONT_RE.sub("", raw, count=1)
    for line in body.splitlines():
        s = line.strip().lstrip("#>-* ").strip()
        if s:
            return s[:140]
    return ""


def _persona_summary(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    body = FRONT_RE.sub("", raw, count=1)
    heading = ""
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if not heading:
                heading = s.lstrip("# ").strip()
            continue
        cleaned = s.lstrip(">*- ").replace("**", "").strip()
        if cleaned:
            return cleaned[:140]
    return heading[:140]


def list_native_skills(skills_dir: Path | None = None) -> list[dict[str, str]]:
    """List native skills from `kentc-agent/skills` only."""
    root = (skills_dir or DEFAULT_SKILLS_DIR).expanduser()
    if not root.is_dir():
        return []
    resolved_root = root.resolve()
    found: dict[str, dict[str, str]] = {}
    for child in sorted(resolved_root.iterdir(), key=lambda p: p.name.casefold()):
        if child.name.startswith("."):
            continue
        name = ""
        path: Path | None = None
        if child.is_file():
            if child.name.endswith(".skill.md"):
                cand = child.name[:-len(".skill.md")]
                if NAME_RE.match(cand):
                    name, path = cand, child.resolve()
            elif child.suffix == ".md":
                cand = child.stem
                if NAME_RE.match(cand):
                    name, path = cand, child.resolve()
        elif child.is_dir() and NAME_RE.match(child.name):
            for fname in ("SKILL.md", f"{child.name}.skill.md"):
                nested = child / fname
                if nested.is_file():
                    name, path = child.name, nested.resolve()
                    break
        if name and path is not None and name not in found:
            found[name] = {
                "name": name,
                "description": _skill_description(path),
                "path": str(path),
                "filename": path.name,
            }
    return sorted(found.values(), key=lambda item: item["name"])


def read_native_skill(name: str, skills_dir: Path | None = None) -> tuple[dict[str, str], str]:
    """Read a native skill's metadata and stripped Markdown body."""
    key = (name or "").strip()
    by_name = {s["name"]: s for s in list_native_skills(skills_dir)}
    entry = by_name.get(key)
    if entry is None:
        raise ValueError(f"unknown native skill {name!r}")
    raw = Path(entry["path"]).read_text(encoding="utf-8", errors="replace")
    body = FRONT_RE.sub("", raw, count=1).strip()
    if not body:
        raise ValueError(f"native skill {name!r} is empty")
    return entry, body


def list_native_personas(personas_dir: Path | None = None) -> list[dict[str, str]]:
    """List native persona Markdown files from `kentc-agent/personas` only."""
    root = (personas_dir or DEFAULT_PERSONAS_DIR).expanduser()
    if not root.is_dir():
        return []
    resolved_root = root.resolve()
    items: list[dict[str, str]] = []
    for path in sorted(resolved_root.rglob("*.md"), key=lambda p: p.as_posix().casefold()):
        if not path.is_file():
            continue
        rel = path.relative_to(resolved_root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        pid = rel.with_suffix("").as_posix()
        label = " / ".join(pid.split("/"))
        items.append({
            "id": pid,
            "label": label,
            "summary": _persona_summary(path),
            "path": str(path.resolve()),
            "filename": path.name,
        })
    return sorted(items, key=lambda item: item["id"])


def read_native_persona(persona_id: str, personas_dir: Path | None = None) -> tuple[dict[str, str], str]:
    """Read a native persona's metadata and Markdown body."""
    key = (persona_id or "").strip()
    by_id = {p["id"]: p for p in list_native_personas(personas_dir)}
    entry = by_id.get(key)
    if entry is None:
        raise ValueError(f"unknown native persona {persona_id!r}")
    body = Path(entry["path"]).read_text(encoding="utf-8", errors="replace").strip()
    if not body:
        raise ValueError(f"native persona {persona_id!r} is empty")
    return entry, body
