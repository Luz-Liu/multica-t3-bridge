"""Configuration, path resolution, and dynamic T3 provider/model discovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

STATE_ROOT = Path(
    os.environ.get(
        "MULTICA_T3_BRIDGE_STATE_DIR",
        str(Path.home() / ".local" / "state" / "multica-t3-bridge"),
    )
).expanduser()

SHARE_ROOT = Path(
    os.environ.get(
        "MULTICA_T3_BRIDGE_SHARE_DIR",
        str(Path.home() / ".local" / "share" / "multica-t3-bridge"),
    )
).expanduser()

LOCAL_CONFIG_FILE = SHARE_ROOT / "config.json"
HOOKS_DIR = SHARE_ROOT / "hooks.d"
ENV_STATE_DIR = STATE_ROOT / "env"
STEER_STATE_DIR = STATE_ROOT / "steer"
THREAD_MAP_DIR = STATE_ROOT / "threads"
STEER_HOOK_BIN = Path(
    os.environ.get(
        "MULTICA_T3_STEER_HOOK_BIN",
        str(Path.home() / ".local" / "bin" / "multica-t3-steer-hook"),
    )
).expanduser()

DEFAULT_T3_PROJECT_DIR = Path.home() / ".t3" / "projects" / "multica"
DEFAULT_T3_PROJECT_TITLE = "Multica"

DEFAULT_REASONING_OPTION_BY_PROVIDER = {
    "antigravity": "thought_level",
    "claudeAgent": "effort",
    "codex": "reasoningEffort",
}

FALLBACK_ANTIGRAVITY_MODELS: list[tuple[str, str]] = [
    ("gemini-4-neon", "Gemini 4 Neon (High)"),
    ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
    ("gemini-4-carbon", "Gemini 4 Carbon (High)"),
    ("gemini-4-carbon-xhigh", "Gemini 4 Carbon (XHigh)"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
    ("gemini-4-hydrogen", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
]

KNOWN_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low", "-max", "-ultrathink")


def is_path_like(target: str) -> bool:
    return "/" in target or target.startswith("~") or target.startswith(".")


def resolve_target_project() -> str:
    override = os.environ.get("T3_BRIDGE_PROJECT", "").strip()
    if override:
        if is_path_like(override):
            return os.path.realpath(os.path.expanduser(override))
        return override
    return os.path.realpath(str(DEFAULT_T3_PROJECT_DIR))


def load_local_config() -> dict:
    if not LOCAL_CONFIG_FILE.is_file():
        return {}
    try:
        data = json.loads(LOCAL_CONFIG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_t3_home() -> Path:
    base = (
        os.environ.get("T3_BRIDGE_BASE_DIR", "").strip()
        or os.environ.get("T3CODE_HOME", "").strip()
    )
    if base:
        return Path(base).expanduser()
    return Path.home() / ".t3"


def _load_provider_cache(provider: str) -> Optional[dict]:
    cache_path = resolve_t3_home() / "caches" / f"{provider}.json"
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _extract_reasoning_descriptor(model_obj: dict) -> tuple[str, list[tuple[str, str]]]:
    caps = model_obj.get("capabilities")
    if not isinstance(caps, dict):
        return "", []
    descriptors = caps.get("optionDescriptors")
    if not isinstance(descriptors, list):
        return "", []
    for desc in descriptors:
        if not isinstance(desc, dict):
            continue
        if desc.get("role") == "reasoning" or desc.get("id") in (
            "thought_level",
            "effort",
            "reasoningEffort",
        ):
            opt_id = str(desc.get("id") or "").strip()
            opts: list[tuple[str, str]] = []
            for item in desc.get("options") or []:
                if isinstance(item, dict) and item.get("id"):
                    oid = str(item["id"]).strip()
                    olabel = str(item.get("label") or oid).strip()
                    opts.append((oid, olabel))
            return opt_id, opts
    return "", []


def discover_models(provider: str = "antigravity") -> list[tuple[str, str]]:
    """Discover available models dynamically from T3 Code's local provider cache."""
    cache = _load_provider_cache(provider)
    if cache is None:
        return list(FALLBACK_ANTIGRAVITY_MODELS) if provider == "antigravity" else []

    raw_models = cache.get("models")
    if not isinstance(raw_models, list) or not raw_models:
        return list(FALLBACK_ANTIGRAVITY_MODELS) if provider == "antigravity" else []

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        slug = str(m.get("slug") or "").strip()
        if not slug or slug in seen:
            continue
        name = str(m.get("name") or slug).strip()
        _opt_id, reasoning_opts = _extract_reasoning_descriptor(m)

        seen.add(slug)
        if reasoning_opts:
            out.append((slug, f"{name} (High)"))
            for oid, olabel in reasoning_opts:
                if oid == "high":
                    continue
                variant = f"{slug}-{oid}"
                if variant not in seen:
                    seen.add(variant)
                    out.append((variant, f"{name} ({olabel})"))
        else:
            out.append((slug, name))
    return out


def parse_bridge_options(raw: str) -> dict[str, str]:
    """Parse `T3_BRIDGE_OPTIONS` from either JSON object or comma-separated k=v pairs."""
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {
                    str(k).strip(): str(v).strip()
                    for k, v in obj.items()
                    if str(k).strip() and v is not None and str(v).strip() != ""
                }
        except json.JSONDecodeError:
            return {}
    out: dict[str, str] = {}
    for pair in text.split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v:
            out[k] = v
    return out


def resolve_model_and_options(
    provider: str,
    raw_model: str,
    raw_effort: str,
) -> tuple[str, dict[str, str]]:
    """Resolve final `(model_slug, options_dict)` for any T3 provider.

    When neither the Multica agent (`raw_model`) nor `T3_BRIDGE_MODEL` specifies
    a model, returns `("", {})` so `t3 thread start` omits `--provider`/`--model`
    and inherits the target T3 Code project's default provider/model/options.
    """
    default_model = os.environ.get("T3_BRIDGE_MODEL", "").strip()
    model = (raw_model or default_model).strip()
    if not model:
        return "", {}

    default_effort = (
        os.environ.get("T3_BRIDGE_EFFORT", "").strip()
        or os.environ.get("T3_BRIDGE_THOUGHT_LEVEL", "").strip()
        or ("high" if provider == "antigravity" else "")
    )
    effort = (raw_effort or default_effort).strip()

    cache = _load_provider_cache(provider)
    known_base_slugs: set[str] = set()
    reasoning_opt_by_slug: dict[str, str] = {}
    if cache and isinstance(cache.get("models"), list):
        for m in cache["models"]:
            if not isinstance(m, dict):
                continue
            slug = str(m.get("slug") or "").strip()
            if not slug:
                continue
            known_base_slugs.add(slug)
            opt_id, _ = _extract_reasoning_descriptor(m)
            if opt_id:
                reasoning_opt_by_slug[slug] = opt_id

    if not known_base_slugs and provider == "antigravity":
        known_base_slugs = {
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-4-hydrogen",
            "gemini-pro-orchestrator-neon",
            "gemini-pro-orchestrator",
            "gemini-pro-orchestrator-argon",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
        }

    # Support `<base-model>-<effort>` shorthand (e.g. `gemini-4-neon-xhigh`).
    for suffix in KNOWN_EFFORT_SUFFIXES:
        if model.endswith(suffix):
            candidate = model[: -len(suffix)]
            if candidate in known_base_slugs:
                model = candidate
                effort = suffix[1:]
                break

    options: dict[str, str] = {}
    reasoning_opt_id = (
        reasoning_opt_by_slug.get(model)
        or DEFAULT_REASONING_OPTION_BY_PROVIDER.get(provider, "")
    )
    if reasoning_opt_id and effort:
        options[reasoning_opt_id] = effort

    # Explicit `T3_BRIDGE_OPTIONS` overrides defaults.
    options.update(parse_bridge_options(os.environ.get("T3_BRIDGE_OPTIONS", "")))
    return model, options
