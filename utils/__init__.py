"""Shared I/O contracts, configuration loaders, media utilities, OCR server, and run persistence."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"
DEFAULT_LOCAL_CONFIG_PATH = PROJECT_ROOT / "config.local.yaml"
DEFAULT_SCHEMA_PATH = PROJECT_ROOT / "extraction_schema.yaml"


class ConfigNode(dict):
    """Minimal dot-accessible wrapper around plain YAML dicts (no redundant config.py needed)."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = _wrap(value)


def _wrap(obj: Any) -> Any:
    if isinstance(obj, dict):
        return ConfigNode({k: _wrap(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return [_wrap(v) for v in obj]
    return obj


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _parse_bool_env(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def _apply_coordinator_aliases(raw: dict[str, Any]) -> None:
    """
    Support drop-in prod7 YAML layouts in config.local.yaml:
      - top-level `coordinator:` / `coordinator_ocr:`
      - nested `backends.coordinator` / `backends.coordinator_ocr`
    merges cleanly into `llm.coordinator` and `paddle_ocr.coordinator`.
    """
    llm = raw.setdefault("llm", {})
    ocr = raw.setdefault("paddle_ocr", {})
    llm_coord = llm.setdefault("coordinator", {})
    ocr_coord = ocr.setdefault("coordinator", {})

    backends = raw.get("backends") if isinstance(raw.get("backends"), dict) else {}
    for src in (backends.get("coordinator"), raw.get("coordinator")):
        if isinstance(src, dict):
            llm_coord.update({k: v for k, v in src.items() if v is not None})
    for src in (backends.get("coordinator_ocr"), raw.get("coordinator_ocr")):
        if isinstance(src, dict):
            ocr_coord.update({k: v for k, v in src.items() if v is not None})

    # Share host/token/cookie from llm.coordinator into paddle_ocr.coordinator when omitted
    for shared_key in ("base_url", "api_key", "cookie", "verify_ssl"):
        if not ocr_coord.get(shared_key) and llm_coord.get(shared_key) not in (None, ""):
            ocr_coord[shared_key] = llm_coord[shared_key]


def active_llm_model(cfg: ConfigNode) -> str:
    """Return the active LLM model name according to `llm.provider`."""
    provider = str(cfg.llm.get("provider", "local")).strip().lower()
    if provider == "coordinator":
        coord = cfg.llm.get("coordinator") or {}
        if coord.get("model"):
            return str(coord["model"])
    return str(cfg.llm.model)


def load_config(
    config_path: str | Path | None = None,
    local_override_path: str | Path | None = None,
) -> ConfigNode:
    """Load config.yaml (+ optional gitignored config.local.yaml) with env overrides and guardrails."""
    path = Path(config_path) if config_path else Path(
        os.environ.get("FIN_PLAN_CONFIG", DEFAULT_CONFIG_PATH)
    )
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    # Optional gitignored local override (keeps prod7 tokens/URLs out of tracked config.yaml)
    if local_override_path is not None:
        local_path = Path(local_override_path)
    elif env_local := os.environ.get("FIN_PLAN_LOCAL_CONFIG"):
        local_path = Path(env_local)
    elif config_path is None:
        local_path = DEFAULT_LOCAL_CONFIG_PATH
    else:
        local_path = path.with_name("config.local.yaml")

    if local_path.is_file() and local_path.resolve() != path.resolve():
        with local_path.open("r", encoding="utf-8") as lf:
            local_raw = yaml.safe_load(lf) or {}
            if isinstance(local_raw, dict):
                raw = _deep_merge(raw, local_raw)

    _apply_coordinator_aliases(raw)
    cfg = _wrap(raw)

    # Local provider env overrides
    if env_llm_provider := os.environ.get("LLM_PROVIDER"):
        cfg.llm.provider = env_llm_provider.strip().lower()
    if env_llm_url := os.environ.get("QWEN_BASE_URL"):
        cfg.llm.base_url = env_llm_url
    if env_llm_model := os.environ.get("QWEN_MODEL"):
        cfg.llm.model = env_llm_model
    if env_ocr_provider := os.environ.get("OCR_PROVIDER"):
        cfg.paddle_ocr.provider = env_ocr_provider.strip().lower()
    if env_ocr_url := os.environ.get("PADDLE_OCR_URL"):
        cfg.paddle_ocr.base_url = env_ocr_url
    if env_ocr_engine := os.environ.get("PADDLE_OCR_ENGINE"):
        cfg.paddle_ocr.engine = env_ocr_engine
    if env_triage_mode := os.environ.get("FIN_PLAN_TRIAGE_MODE"):
        cfg.pdf.triage_mode = env_triage_mode.strip().lower()

    # Coordinator LLM env overrides
    llm_coord = cfg.llm.coordinator
    if v := os.environ.get("COORDINATOR_BASE_URL"):
        llm_coord.base_url = v
    if v := os.environ.get("COORDINATOR_API_KEY"):
        llm_coord.api_key = v
    if v := os.environ.get("COORDINATOR_MODEL"):
        llm_coord.model = v
    if v := os.environ.get("COORDINATOR_COOKIE"):
        llm_coord.cookie = v
    if v := os.environ.get("COORDINATOR_VERIFY_SSL"):
        llm_coord.verify_ssl = _parse_bool_env(v)

    # Coordinator OCR env overrides (falling back to COORDINATOR_* when omitted)
    ocr_coord = cfg.paddle_ocr.coordinator
    if v := os.environ.get("COORDINATOR_OCR_BASE_URL"):
        ocr_coord.base_url = v
    elif not ocr_coord.get("base_url") and llm_coord.get("base_url"):
        ocr_coord.base_url = llm_coord.base_url
    if v := os.environ.get("COORDINATOR_OCR_API_KEY"):
        ocr_coord.api_key = v
    elif not ocr_coord.get("api_key") and llm_coord.get("api_key"):
        ocr_coord.api_key = llm_coord.api_key
    if v := os.environ.get("COORDINATOR_OCR_MODEL"):
        ocr_coord.model = v
    if v := os.environ.get("COORDINATOR_OCR_PATH"):
        ocr_coord.model_back = v
    if v := os.environ.get("COORDINATOR_OCR_COOKIE"):
        ocr_coord.cookie = v
    elif not ocr_coord.get("cookie") and llm_coord.get("cookie"):
        ocr_coord.cookie = llm_coord.cookie
    if v := os.environ.get("COORDINATOR_OCR_VERIFY_SSL"):
        ocr_coord.verify_ssl = _parse_bool_env(v)
    elif os.environ.get("COORDINATOR_VERIFY_SSL"):
        ocr_coord.verify_ssl = llm_coord.verify_ssl

    if not (1 <= int(cfg.llm.pages_per_call) <= 5):
        raise ValueError(f"llm.pages_per_call must be in 1..5, got {cfg.llm.pages_per_call}")
    return cfg


def active_schema_version(cfg: ConfigNode | None = None, schema_version: str | None = None) -> str:
    """Return the active extraction schema version key (e.g. 'v1_standard' or 'v2_ylp_target')."""
    if schema_version and schema_version.strip():
        return schema_version.strip()
    if env_ver := os.environ.get("FIN_PLAN_SCHEMA_VERSION"):
        if env_ver.strip():
            return env_ver.strip()
    if cfg and "extraction" in cfg and cfg["extraction"].get("schema_version"):
        return str(cfg["extraction"]["schema_version"]).strip()
    return "v1_standard"


def list_schema_versions(cfg: ConfigNode | None = None) -> dict[str, str]:
    """Return mapping of configured schema version names to their YAML filenames."""
    if cfg and "extraction" in cfg and isinstance(cfg["extraction"].get("schema_versions"), dict):
        return {str(k): str(v) for k, v in cfg["extraction"]["schema_versions"].items()}
    return {"v1_standard": DEFAULT_SCHEMA_PATH.name}


def resolve_schema_path(cfg: ConfigNode | None = None, schema_version: str | None = None) -> Path:
    """Resolve the active extraction schema YAML path using env override, version map, or schema_file."""
    if not schema_version:
        if env_override := os.environ.get("FIN_PLAN_SCHEMA"):
            return Path(env_override)

    versions = list_schema_versions(cfg)
    ver_key = active_schema_version(cfg, schema_version=schema_version)
    schema_rel: str | None = None

    if schema_version or os.environ.get("FIN_PLAN_SCHEMA_VERSION"):
        if ver_key in versions:
            schema_rel = versions[ver_key]
        else:
            raise ValueError(
                f"Unknown schema_version '{ver_key}'. Available: {sorted(versions.keys())}"
            )
    elif ver_key in versions:
        schema_rel = versions[ver_key]
    elif cfg and "extraction" in cfg and cfg["extraction"].get("schema_file"):
        schema_rel = str(cfg["extraction"]["schema_file"])

    if schema_rel:
        p = Path(schema_rel)
        return p if p.is_absolute() else PROJECT_ROOT / p
    return DEFAULT_SCHEMA_PATH


def load_extraction_schema(
    cfg: ConfigNode | None = None,
    schema_version: str | None = None,
) -> dict[str, Any]:
    """Load configurable document_type key definitions & prompt templates from YAML."""
    path = resolve_schema_path(cfg, schema_version=schema_version)
    if not path.exists():
        raise FileNotFoundError(f"Extraction schema YAML not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
