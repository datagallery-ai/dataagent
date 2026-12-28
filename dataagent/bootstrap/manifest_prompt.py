"""Read-only manifest prompt checks shared by preflight and graph assembly."""

import json
import re
from pathlib import Path

from dataagent.bootstrap.runtime import PluginEntry, PreparedRuntime
from dataagent.config.plugins import contained_path
from dataagent.diagnostics.render import is_secret_name, redact_log_text


class ManifestResourceError(ValueError):
    """A manifest resource failed to load. The message is safe for API clients."""


_MANIFEST_PROMPT_PARAM = re.compile(r"\$\{params\.([A-Za-z_][A-Za-z0-9_-]*)\}")


def _render_manifest_prompt(
    prompt: str, runtime: PreparedRuntime, plugin_id: str
) -> tuple[str, Path | None]:
    """Resolve scalar parameters and return a referenced absolute delivery directory."""
    if _MANIFEST_PROMPT_PARAM.search(prompt) is None:
        return prompt, None

    params = runtime.plugin_params().get(plugin_id, {})
    secrets = runtime.redaction_secrets
    delivery_dir = None

    def substitute(match: re.Match[str]) -> str:
        nonlocal delivery_dir
        key = match[1]
        if is_secret_name(key):
            raise ManifestResourceError(f"Plugin prompt parameter {key!r} is sensitive")
        if key not in params:
            raise ManifestResourceError(f"Missing plugin prompt parameter {key!r}")
        value = params[key]
        if not isinstance(value, (str, int, float, bool)):
            raise ManifestResourceError(
                f"Plugin prompt parameter {key!r} must be a string, number or boolean"
            )
        text = value if isinstance(value, str) else json.dumps(value)
        if text in secrets or redact_log_text(text, secrets) != text:
            raise ManifestResourceError(
                f"Plugin prompt parameter {key!r} contains a credential or unsupported text"
            )
        if key == "delivery_dir" and Path(text).is_absolute():
            delivery_dir = Path(text)
        return text

    rendered = _MANIFEST_PROMPT_PARAM.sub(substitute, prompt)
    return rendered, delivery_dir


def load_manifest_prompt(runtime: PreparedRuntime, entry: PluginEntry) -> tuple[str, Path | None]:
    """Read and validate the entry prompt without importing plugin code."""
    root, spec = entry.root, entry.manifest
    try:
        prompt = (
            contained_path(root, spec.system_prompt_file).read_text(encoding="utf-8")
            if spec.system_prompt_file is not None
            else ""
        ).strip()
        if not prompt:
            raise ValueError("Empty prompt")
    except (OSError, ValueError):
        raise ManifestResourceError("Cannot read a nonempty plugin system_prompt_file") from None
    return _render_manifest_prompt(prompt, runtime, spec.id)
