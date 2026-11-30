"""File-backed compaction settings: config files < KENTC_AGENT_* < CLI flags."""

from __future__ import annotations

import os
import types
import typing
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

import yaml

STATE_DIR = ".kentc-agent"
USER_CONFIG = Path.home() / ".config" / "kentc-agent" / "config.yaml"
ENV_PREFIX = "KENTC_AGENT_"


@dataclass(frozen=True)
class Settings:
    """Connection and agent policy; capabilities are inspected or explicitly verified for Qwen."""
    provider: str = "openai"       # openai | qwen38 | openrouter | chatgpt
    qwen_backend: str = "coordinator"  # preferred backend per request: coordinator | litellm
    qwen_context_window: int = 60_000  # user's reported deployment limit; override for different deployments
    qwen_vision: bool = False      # enable only when both Qwen deployments support image input
    verify_tls: bool = True
    trust_env: bool = True         # honor HTTP(S)_PROXY and NO_PROXY; TLS uses standard CA settings
    base_url: str = "http://127.0.0.1:8081/v1"   # default: local Strata; explicit override for either provider
    api_key: str = ""               # sent as "Authorization: Bearer ..." (e.g. a LiteLLM proxy key)
    model: str = ""                 # "" -> provider discovery or default
    max_output_tokens: int = 8192   # requested per-reply budget, thinking included; clamped to available room
    reserve_tokens: int = 16384     # compact when context > window - reserve
    keep_recent_tokens: int = 20000 # recent history retained verbatim during compaction
    reasoning_effort: str = ""      # "" -> server default; none | low | medium | high
    sub_effort: str = "low"         # effort for the parsing sub-agent
    temperature: float | None = None
    max_turns: int = 60             # model calls per prompt; 0 = no limit
    request_timeout: float = 900.0
    tokens_per_minute: int = 0      # shared client rolling quota; 0 disables local admission estimates
    rate_limit_max_wait: float = 120.0  # total rate-limit sleep per call, including Qwen failover
    output_retries: int = 2         # bounded fresh attempts after incomplete or invalid structured output
    bash_timeout: float = 120.0
    web_search_timeout: float = 10.0   # seconds per web_search provider call (ddgs proxy: $DDGS_PROXY)
    web_search_providers: str = "ddgs,searxng"  # tried in order until one has results (adapters/web.py)
    web_search_searxng_url: str = ""   # e.g. http://127.0.0.1:8085 ("" skips searxng); needs json in search.formats
    safety_check: bool = True          # flag prompt-injection text in tool results, strip hidden chars (safety.py)
    tool_output_max_bytes: int = 32_000
    tool_output_max_lines: int = 2000
    big_result_tokens: int = 3000      # one tool result above this -> stored in the operation folder + digest
    big_turn_tokens: int = 12_000      # one turn's tool results above this -> largest stored first until it fits
    big_digest_tokens: int = 1500      # the most a stored result's digest takes in the context
    big_args_tokens: int = 500         # a successful call's string argument above this -> head + pointer + tail in the
                                       # context; the session journal keeps the original (0: keep arguments verbatim)
    doc_chunk_tokens: int = 12_000     # upper bound; effective document chunks also fit inspected input/output room
    doc_max_images: int = 4            # page images per sub-agent call
    doc_image_px: int = 1400           # longest side of a rendered PDF page / downscaled image
    doc_render: str = "auto"           # auto | always | never: render PDF pages as images
    show_reasoning: bool = True
    trace: bool = True              # operation trace: .kentc-agent/traces/<session id>.jsonl
    persona_path: str = ""           # explicit protected persona file; parsing workers do not inherit it

    def with_overrides(self, **values: Any) -> Settings:
        return replace(self, **{k: v for k, v in values.items() if v is not None})


def _hint(name: str) -> Any:
    hints = typing.get_type_hints(Settings)
    t = hints[name]
    if isinstance(t, types.UnionType):
        t = next(a for a in typing.get_args(t) if a is not type(None))
    return t


def _coerce(name: str, raw: Any) -> Any:
    t = _hint(name)
    if isinstance(raw, t) and not (t is int and isinstance(raw, bool)):
        return raw
    s = str(raw).strip()
    if t is bool:
        if s.lower() in ("1", "true", "yes", "on"):
            return True
        if s.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{name}: expected a boolean, got {raw!r}")
    if t in (int, float):
        return t(s)
    return s


def _apply(values: dict[str, Any], data: dict[str, Any], origin: str) -> None:
    known = {f.name for f in fields(Settings)}
    for key, raw in data.items():
        if key not in known:
            raise ValueError(f"{origin}: unknown setting {key!r}")
        if raw is None:              # `key:` / `key: null` in YAML -> keep the default
            continue
        values[key] = _coerce(key, raw)


def read_yaml_config(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: invalid YAML: {e}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of settings")
    return data


# Security-sensitive keys cannot be overridden by a workspace-local .kentc-agent/config.yaml
# (prevents untrusted/cloned repositories from hijacking endpoints, stealing API keys, or disabling guards).
_WORKSPACE_DISALLOWED_KEYS = frozenset({
    "base_url",
    "api_key",
    "verify_tls",
    "trust_env",
    "safety_check",
    "persona_path",
    "web_search_searxng_url",
})


def load_settings(workspace: Path, overrides: dict[str, Any] | None = None) -> Settings:
    values: dict[str, Any] = {}
    if USER_CONFIG.is_file():
        _apply(values, read_yaml_config(USER_CONFIG), str(USER_CONFIG))
    ws_cfg = workspace / STATE_DIR / "config.yaml"
    if ws_cfg.is_file():
        raw_ws = read_yaml_config(ws_cfg)
        blocked = sorted(k for k in raw_ws if k in _WORKSPACE_DISALLOWED_KEYS)
        if blocked:
            raise ValueError(
                f"{ws_cfg}: workspace config cannot override security-sensitive setting(s): {', '.join(blocked)}"
            )
        _apply(values, raw_ws, str(ws_cfg))
    env = {f.name: os.environ[f"{ENV_PREFIX}{f.name.upper()}"] for f in fields(Settings)
           if f"{ENV_PREFIX}{f.name.upper()}" in os.environ}
    _apply(values, env, "environment")
    _apply(values, {k: v for k, v in (overrides or {}).items() if v is not None}, "command line")
    return Settings(**values)
