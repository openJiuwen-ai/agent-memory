"""Resolve a selected JiuwenSwarm endpoint on its own Python, over private stdio."""

from __future__ import annotations

import contextlib
import json
import sys

_MEDIA_MODELS = {"video", "audio", "vision"}


def select_model_defaults(entries: list[dict], selection: str = "") -> dict[str, str]:
    """Keep JiuwenSwarm's global model indexes; fall back to its configured default."""
    candidates = []
    for index, entry in enumerate(entries):
        client = entry.get("model_client_config") if isinstance(entry, dict) else None
        if not isinstance(client, dict):
            continue
        name = client.get("model_name")
        alias = entry.get("alias")
        if not isinstance(name, str) or not name.strip() or name.lower() in _MEDIA_MODELS:
            continue
        if isinstance(alias, str) and alias.lower() in _MEDIA_MODELS:
            continue
        candidates.append((index, entry, client))
    default = next((item for item in candidates if item[1].get("is_default")), None)
    default = default or next(iter(candidates), None)
    selected = next((item for item in candidates
                     if selection == f"{item[2]['model_name']}#{item[0]}"), None)
    if selected is None and selection:
        named = [item for item in candidates if item[2]["model_name"] == selection]
        aliases = [item for item in candidates if item[1].get("alias") == selection]
        selected = next((item for item in named if item[1].get("is_default")), None)
        selected = (
            selected or next(iter(named), None) or (aliases[0] if len(aliases) == 1 else None)
        )
    for item in (selected, default):
        if item is None:
            continue
        client = item[2]
        url, key = client.get("api_base"), client.get("api_key")
        provider = str(client.get("client_provider") or "OpenAI").lower()
        if provider not in {"openai", "dashscope"} or not all(
            isinstance(value, str) and value.strip() for value in (url, key)
        ):
            continue
        return {
            "llm.default.target": (
                "dashscope" if "dashscope" in (url + provider).lower() else "openai"
            ),
            "llm.default.params.llm_model": client["model_name"],
            "llm.default.params.llm_base_url": url,
            "llm.default.params.llm_api_key": key,
        }
    return {}


def main() -> None:
    request = json.load(sys.stdin)
    try:
        # Native configuration can print diagnostics; stdout is only the private JSON reply.
        with contextlib.redirect_stdout(sys.stderr):
            from jiuwenswarm.common.config import get_default_models

            changes = select_model_defaults(get_default_models(), request.get("selection") or "")
        reply = {"changes": changes}
    except Exception as exc:  # noqa: BLE001 - Never expose native credentials in error text.
        reply = {"error": type(exc).__name__}
    json.dump(reply, sys.stdout)


if __name__ == "__main__":
    main()
