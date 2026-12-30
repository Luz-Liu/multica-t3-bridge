"""Configuration, path resolution, and dynamic T3 provider/model discovery."""

from __future__ import annotations

import json
import os
import re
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

KNOWN_EFFORT_SUFFIXES = (
    "-xhigh",
    "-high",
    "-medium",
    "-low",
    "-max",
    "-ultra",
    "-ultrathink",
    "-persistent",
)

# Standalone HTML comment directive in issue description or blockquoted comment:
#   <!-- t3-model: codex/gpt-6.3-astra effort=xhigh -->
#   > <!-- t3-model: antigravity/gemini-4-carbon-high -->
PROMPT_MODEL_DIRECTIVE_RE = re.compile(
    r"^[ \t]*(?:>[ \t]*)?<!--[ \t]*t3-model:[ \t]*([^\n>]+?)[ \t]*-->[ \t]*$",
    re.MULTILINE,
)

FENCED_CODE_BLOCK_RE = re.compile(
    r"^([ \t]*)(`{3,}|~{3,})([^\n]*)\n(.*?)^\1\2[ \t]*$",
    re.MULTILINE | re.DOTALL,
)

INFER_PROVIDER_ORDER = ("codex", "antigravity", "claudeAgent")


def _strip_fenced_code_blocks(text: str) -> str:
    return FENCED_CODE_BLOCK_RE.sub("", text.replace("\r\n", "\n"))


def _extract_json_directive_texts(obj: object) -> list[str]:
    """Extract unescaped markdown fields from Multica JSON issue/comment payloads."""
    texts: list[str] = []
    if isinstance(obj, dict):
        desc = obj.get("description")
        if isinstance(desc, str) and desc.strip():
            texts.append(_strip_fenced_code_blocks(desc))
        comments = obj.get("comments")
        if isinstance(comments, list):
            texts.extend(_extract_json_directive_texts(comments))
        for field in ("content", "body"):
            val = obj.get(field)
            if isinstance(val, str) and val.strip():
                texts.append(_strip_fenced_code_blocks(val))
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                texts.extend(_extract_json_directive_texts(item))
    return texts


def _extract_directive_search_segments(prompt: str) -> list[str]:
    """Collect searchable text segments in document order.

    Multica embeds initial issue records in fenced ```json blocks where Go's
    JSON encoder escapes `<`/`>` as `\\u003c`/`\\u003e`. Decode those JSON
    fields while skipping non-JSON code fences so documentation examples do
    not falsely trigger overrides.
    """
    normalized = prompt.replace("\r\n", "\n")
    segments: list[str] = []
    pos = 0
    for m in FENCED_CODE_BLOCK_RE.finditer(normalized):
        if m.start() > pos:
            segments.append(normalized[pos : m.start()])
        info = (m.group(3) or "").strip().lower()
        body = (m.group(4) or "").strip()
        if (not info or info.startswith("json")) and body and body[0] in "{[":
            try:
                parsed_json = json.loads(body)
            except json.JSONDecodeError:
                parsed_json = None
            if parsed_json is not None:
                segments.extend(_extract_json_directive_texts(parsed_json))
        pos = m.end()
    if pos < len(normalized):
        segments.append(normalized[pos:])
    return segments


def _infer_provider_for_model(raw_model: str) -> str:
    """Infer provider instance ID from local T3 caches when directive omits `<provider>/`."""
    candidates = [raw_model]
    for suffix in KNOWN_EFFORT_SUFFIXES:
        if raw_model.endswith(suffix):
            candidates.append(raw_model[: -len(suffix)])
            break
    for prov in INFER_PROVIDER_ORDER:
        cache = _load_provider_cache(prov)
        if not cache or not isinstance(cache.get("models"), list):
            continue
        slugs = {
            str(m.get("slug") or "").strip()
            for m in cache["models"]
            if isinstance(m, dict)
        }
        if any(c in slugs for c in candidates):
            return prov
    return ""


def parse_prompt_model_override(
    prompt: str,
    default_provider: str = "antigravity",
) -> Optional[tuple[str, str, dict[str, str]]]:
    """Parse an explicit standalone `<!-- t3-model: ... -->` directive from prompt text.

    Returns `(provider, model_slug, options_dict)` if a valid directive is present
    (last directive wins when multiple appear), otherwise `None`.
    """
    if not prompt:
        return None
    matches: list[re.Match[str]] = []
    for seg in _extract_directive_search_segments(prompt):
        matches.extend(PROMPT_MODEL_DIRECTIVE_RE.finditer(seg))
    if not matches:
        return None
    spec = matches[-1].group(1).strip()
    tokens = spec.split()
    if not tokens:
        return None

    target = tokens[0].strip()
    if not target or target.startswith("="):
        return None

    if "/" in target:
        provider, raw_model = target.split("/", 1)
        provider = provider.strip()
        raw_model = raw_model.strip()
        if not provider or not raw_model:
            return None
    else:
        raw_model = target
        provider = _infer_provider_for_model(raw_model) or default_provider.strip()
        if not provider or not raw_model:
            return None

    raw_effort = ""
    extra_opts: dict[str, str] = {}
    for tok in tokens[1:]:
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or not v:
            continue
        if k in ("effort", "thinking", "thinking_level"):
            raw_effort = v
        else:
            extra_opts[k] = v

    model, options = resolve_model_and_options(provider, raw_model, raw_effort)
    if not model:
        return None
    options.update(extra_opts)
    return provider, model, options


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
