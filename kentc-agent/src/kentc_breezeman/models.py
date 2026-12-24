"""Named LLM provider profiles for Breezeman: switch between local, OpenRouter, company Qwen38, and ChatGPT.

Profiles load from (lowest to highest priority):
  1. Startup Settings (always available as the base/default profile)
  2. ~/.config/kentc-agent/models.yaml
  3. <workspace>/.kentc-agent/models.yaml
  4. Optional explicit --models-config / $KENTC_BREEZEMAN_MODELS_CONFIG file

Raw API keys are resolved in Python and never returned to the browser.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from kentc_agent.adapters.llm import OPENROUTER_MODEL, OPENROUTER_URL, LLMError, create_llm
from kentc_agent.config import STATE_DIR, Settings
from kentc_agent.ports import LLM

USER_MODELS_CONFIG = Path.home() / ".config" / "kentc-agent" / "models.yaml"
PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PROVIDERS = ("openai", "openrouter", "qwen38", "chatgpt")

_PROFILE_FIELDS = {
    "label", "provider", "base_url", "model", "api_key", "api_key_env",
    "reasoning_effort", "sub_effort", "temperature",
    "qwen_backend", "qwen_context_window", "qwen_vision",
    "verify_tls", "trust_env", "tokens_per_minute", "rate_limit_max_wait",
}


@dataclass(frozen=True)
class ModelProfile:
    id: str
    label: str
    settings: Settings
    source: str
    has_api_key: bool
    api_key_env: str = ""

    def public_dict(self) -> dict[str, Any]:
        s = self.settings
        base_url = s.base_url
        model = s.model
        if s.provider == "openrouter":
            base_url = OPENROUTER_URL if base_url == Settings.base_url else base_url
            model = model or OPENROUTER_MODEL
        elif s.provider == "chatgpt":
            base_url = "chatgpt://oauth"
            model = model or "codex-default"
        return {
            "id": self.id,
            "label": self.label,
            "provider": s.provider,
            "model": model,
            "base_url": base_url,
            "reasoning_effort": s.reasoning_effort,
            "qwen_backend": s.qwen_backend if s.provider == "qwen38" else "",
            "has_api_key": self.has_api_key,
            "api_key_env": self.api_key_env,
            "source": self.source,
        }


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: invalid YAML: {e}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping")
    return data


def _coerce_bool(val: Any, name: str) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name}: expected boolean, got {val!r}")


def _build_profile(pid: str, raw: dict[str, Any], base_settings: Settings, source: str) -> ModelProfile:
    if not PROFILE_ID_RE.fullmatch(pid):
        raise ValueError(f"invalid model profile id {pid!r}")
    if not isinstance(raw, dict):
        raise ValueError(f"model profile {pid!r} must be a mapping")
    unknown = set(raw) - _PROFILE_FIELDS
    if unknown:
        raise ValueError(f"model profile {pid!r}: unknown fields {sorted(unknown)}")

    provider = str(raw.get("provider") or base_settings.provider or "openai").strip().lower()
    if provider not in PROVIDERS:
        raise ValueError(f"model profile {pid!r}: provider must be one of {', '.join(PROVIDERS)}")

    # Isolate connection credentials/endpoints when switching provider away from base_settings.
    same_provider = provider == base_settings.provider
    updates: dict[str, Any] = {
        "provider": provider,
        "base_url": base_settings.base_url if same_provider else Settings.base_url,
        "api_key": base_settings.api_key if same_provider else "",
        "model": base_settings.model if same_provider else "",
    }

    if raw.get("base_url") is not None:
        updates["base_url"] = str(raw["base_url"]).strip()
    if raw.get("model") is not None:
        updates["model"] = str(raw["model"]).strip()

    api_key_env = str(raw.get("api_key_env") or "").strip()
    if raw.get("api_key") is not None:
        updates["api_key"] = str(raw["api_key"]).strip()
    elif api_key_env:
        updates["api_key"] = os.getenv(api_key_env, "").strip()
    elif provider == "openrouter" and not updates["api_key"]:
        updates["api_key"] = os.getenv("OPENROUTER_API_KEY", "").strip()
        api_key_env = "OPENROUTER_API_KEY"

    for str_key in ("reasoning_effort", "sub_effort", "qwen_backend"):
        if raw.get(str_key) is not None:
            updates[str_key] = str(raw[str_key]).strip()
    for int_key in ("qwen_context_window", "tokens_per_minute"):
        if raw.get(int_key) is not None:
            updates[int_key] = int(raw[int_key])
    for float_key in ("temperature", "rate_limit_max_wait"):
        if raw.get(float_key) is not None:
            updates[float_key] = float(raw[float_key])
    for bool_key in ("qwen_vision", "verify_tls", "trust_env"):
        if raw.get(bool_key) is not None:
            updates[bool_key] = _coerce_bool(raw[bool_key], f"{pid}.{bool_key}")

    settings = replace(base_settings, **updates)
    label = str(raw.get("label") or pid).strip() or pid
    has_key = bool(settings.api_key) or (provider == "qwen38") or (provider == "chatgpt")
    return ModelProfile(
        id=pid,
        label=label,
        settings=settings,
        source=source,
        has_api_key=has_key,
        api_key_env=api_key_env,
    )


def _startup_label(settings: Settings) -> str:
    if settings.provider == "openai":
        return f"Local ({settings.model})" if settings.model else "Local / Startup"
    if settings.provider == "openrouter":
        return f"OpenRouter ({settings.model or OPENROUTER_MODEL})"
    if settings.provider == "qwen38":
        return f"Qwen38 ({settings.qwen_backend})"
    if settings.provider == "chatgpt":
        return "ChatGPT (OAuth)"
    return "Default"


class ModelRegistry:
    """Loads named LLM profiles from YAML configs, caches clients, and persists active selections."""

    def __init__(
        self,
        workspace: Path,
        base_settings: Settings,
        startup_llm: LLM,
        *,
        models_config: Path | None = None,
        user_config: Path | None = None,
    ) -> None:
        self.workspace = workspace.resolve()
        self.base_settings = base_settings
        self._startup_llm = startup_llm
        self._explicit_config = models_config
        self._user_config = USER_MODELS_CONFIG if user_config is None else user_config
        self._state_path = self.workspace / STATE_DIR / "breezeman_models.json"
        self._lock = threading.RLock()
        self._profiles: dict[str, ModelProfile] = {}
        self._clients: dict[str, LLM] = {}
        self._config_default: str = "default"
        self._state_default: str | None = None
        self._chat_profiles: dict[str, str] = {}
        self._load_state()
        self.reload()

    def _config_sources(self) -> list[tuple[str, Path]]:
        sources: list[tuple[str, Path]] = []
        if self._user_config and self._user_config.is_file():
            sources.append(("user", self._user_config))
        ws_cfg = self.workspace / STATE_DIR / "models.yaml"
        if ws_cfg.is_file():
            sources.append(("workspace", ws_cfg))
        env_cfg = os.getenv("KENTC_BREEZEMAN_MODELS_CONFIG", "").strip()
        extra = self._explicit_config or (Path(env_cfg).expanduser().resolve() if env_cfg else None)
        if extra and extra.is_file():
            sources.append(("config", extra))
        return sources

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            if isinstance(data.get("default"), str) and data["default"].strip():
                self._state_default = data["default"].strip()
            chats = data.get("chats")
            if isinstance(chats, dict):
                self._chat_profiles = {
                    str(k): str(v) for k, v in chats.items()
                    if isinstance(k, str) and isinstance(v, str) and v.strip()
                }

    def _save_state(self) -> None:
        with self._lock:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "default": self._state_default or self._config_default,
                "chats": dict(self._chat_profiles),
            }
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self._state_path.parent,
                    prefix=".breezeman_models.",
                    suffix=".tmp",
                    delete=False,
                ) as fh:
                    tmp_path = fh.name
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                    fh.flush()
                os.replace(tmp_path, self._state_path)
            except BaseException:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise

    def reload(self) -> list[dict[str, Any]]:
        """Reload models.yaml files from disk without restarting Breezeman."""
        startup_profile = ModelProfile(
            id="default",
            label=_startup_label(self.base_settings),
            settings=self.base_settings,
            source="startup",
            has_api_key=bool(self.base_settings.api_key) or self.base_settings.provider in ("qwen38", "chatgpt"),
        )
        profiles: dict[str, ModelProfile] = {"default": startup_profile}
        config_default = "default"
        has_custom = False

        for source, path in self._config_sources():
            data = _read_yaml_mapping(path)
            raw_profiles = data.get("profiles")
            if raw_profiles is not None:
                if not isinstance(raw_profiles, dict):
                    raise ValueError(f"{path}: 'profiles' must be a mapping")
                for pid, spec in raw_profiles.items():
                    if not isinstance(pid, str):
                        raise ValueError(f"{path}: profile id must be a string")
                    profiles[pid] = _build_profile(pid, spec, self.base_settings, source)
                    has_custom = True
            if isinstance(data.get("default"), str) and data["default"].strip():
                config_default = data["default"].strip()

        if config_default not in profiles:
            config_default = next(iter(profiles))

        # Preserve startup LLM instance for the unmodified startup profile (critical for CLI args & test fakes).
        new_clients: dict[str, LLM] = {}
        if profiles["default"].source == "startup":
            new_clients["default"] = self._startup_llm
        elif not has_custom:
            new_clients["default"] = self._startup_llm

        with self._lock:
            self._profiles = profiles
            self._config_default = config_default
            self._clients = new_clients
            return [p.public_dict() for p in self._profiles.values()]

    @property
    def default_profile_id(self) -> str:
        with self._lock:
            if self._state_default and self._state_default in self._profiles:
                return self._state_default
            return self._config_default

    def profile(self, profile_id: str | None = None) -> ModelProfile:
        with self._lock:
            pid = (profile_id or "").strip() or self.default_profile_id
            if pid not in self._profiles:
                raise KeyError(f"unknown model profile {pid!r}")
            return self._profiles[pid]

    def resolve(self, profile_id: str | None = None) -> tuple[ModelProfile, LLM]:
        with self._lock:
            prof = self.profile(profile_id)
            if prof.id not in self._clients:
                self._clients[prof.id] = create_llm(prof.settings)
            return prof, self._clients[prof.id]

    def set_default(self, profile_id: str) -> ModelProfile:
        with self._lock:
            prof = self.profile(profile_id)
            self._state_default = prof.id
            self._save_state()
            return prof

    def chat_profile_id(self, chat_key: str) -> str:
        with self._lock:
            saved = self._chat_profiles.get(chat_key)
            if saved and saved in self._profiles:
                return saved
            return self.default_profile_id

    def set_chat_profile(self, chat_key: str, profile_id: str) -> ModelProfile:
        with self._lock:
            prof = self.profile(profile_id)
            self._chat_profiles[chat_key] = prof.id
            self._save_state()
            return prof

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            return [p.public_dict() for p in self._profiles.values()]

    def health_for(self, prof: ModelProfile, client: LLM) -> dict[str, Any]:
        """Probe a resolved `(profile, client)` pair once without holding registry locks."""
        try:
            info = client.info(refresh=True)
            return {
                "online": True,
                "id": info.id,
                "context": info.context_window,
                "vision": info.vision,
                "profile": prof.id,
                "label": prof.label,
                "provider": prof.settings.provider,
            }
        except (LLMError, ValueError) as e:
            return {
                "online": False,
                "error": str(e),
                "profile": prof.id,
                "label": prof.label,
                "provider": prof.settings.provider,
                "id": prof.public_dict()["model"],
            }

    def health(self, profile_id: str | None = None) -> dict[str, Any]:
        prof = self.profile(profile_id)
        try:
            prof, client = self.resolve(prof.id)
        except (LLMError, ValueError) as e:
            return {
                "online": False,
                "error": str(e),
                "profile": prof.id,
                "label": prof.label,
                "provider": prof.settings.provider,
                "id": prof.public_dict()["model"],
            }
        return self.health_for(prof, client)
