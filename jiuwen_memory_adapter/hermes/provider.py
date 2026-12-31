"""Hermes MemoryProvider: recall before a turn and capture the visible exchange."""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path

CONTEXT_OPEN = "<agent-memory-context>"
CONTEXT_CLOSE = "</agent-memory-context>"
NEUTRAL_OPEN = "‹agent-memory-context›"
NEUTRAL_CLOSE = "‹/agent-memory-context›"


class HermesBridge:
    """Run the installed adapter with its own dependencies, outside Hermes Python."""

    def __init__(self):
        self._turns = {}
        self._primary = False
        self._session = ""

    @staticmethod
    def _binding():
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
        memory = config.get("memory") or {}
        servers = config.get("mcp_servers") or config.get("mcpServers") or {}
        launch = servers.get("jiuwen-memory") or {}
        env = launch.get("env") or {}
        install = memory.get("install_id", "")
        home = Path(env.get("JIUWEN_MEMORY_HOME", ""))
        python = Path(launch.get("command", ""))
        if memory.get("provider") != "jiuwen_memory":
            return None
        if not re.fullmatch(r"hermes-[0-9a-f]{16}", install):
            return None
        if env.get("JIUWEN_MEMORY_INSTALL") != install:
            return None
        if launch.get("args") != ["-m", "jiuwen_memory_adapter.continuity.mcp"]:
            return None
        if not home.is_absolute() or not python.is_absolute() or not python.is_file():
            return None
        record = _install_record(home / "installs" / install) or {}
        if record.get("state") != "connected" or not record.get("hooks"):
            return None
        if record.get("host") != "hermes" or record.get("install_id") != install:
            return None
        return python, dict(
            home=str(home), install_id=install, project=record["project"],
            profile=record.get("profile", ""),
        )

    def is_available(self):
        try:
            return self._binding() is not None
        except Exception:
            return False

    def initialize(self, session_id, **kwargs):
        self._session = session_id
        self._primary = kwargs.get("agent_context", "primary") == "primary"

    @staticmethod
    def get_tool_schemas():
        return []

    def _call(self, action, **payload):
        try:
            binding = self._binding()
            if not binding:
                return ""
            python, settings = binding
            result = subprocess.run(
                [str(python), "-I", "-m", "jiuwen_memory_adapter.hermes"],
                input=json.dumps([settings, action, payload]).encode(),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15,
            )
            return json.loads(result.stdout)
        except Exception:
            return ""

    def prefetch(self, query, *, session_id=""):
        session = session_id or self._session
        turn = self._turns[session] = uuid.uuid4().hex
        return self._call("prefetch", query=query, session_id=session, turn_id=turn)

    def on_memory_write(self, action, target, content, metadata=None):
        # Hermes supplies the complete new entry for both writes. Only a full
        # authorized scan can decide whether to remove the previous entry.
        if action in ("add", "replace") and content:
            self._call("on_memory_write", target=target, content=content)

    def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None, **kwargs):
        if not self._primary:
            return
        session = session_id or self._session
        turn = self._turns.pop(session, None)
        if not turn:
            return
        self._call("sync_turn", user=user_content, assistant=assistant_content,
                   session_id=session, turn_id=turn, messages=messages)


def _neutralize_markers(text: str) -> str:
    """Keep recalled text from closing the wrapper or forging a new block."""
    return text.replace(CONTEXT_OPEN, NEUTRAL_OPEN).replace(
        CONTEXT_CLOSE, NEUTRAL_CLOSE
    )


def _install_record(directory: Path) -> dict | None:
    """The install record of ``directory``, or ``None`` when it is missing or unreadable."""
    record: object = None
    try:
        record = json.loads((directory / "install.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    return record if isinstance(record, dict) else None


def _select_install(home, profile: str) -> str | None:
    """The only connected ``hermes-*`` install matching ``profile``, else ``None``.

    ``default`` (or no profile at all) means the install that is not bound to a named
    profile; any other value means exactly that profile. Other profiles and
    disconnected installs never match, and zero or several matches are ambiguous and
    therefore select nothing.
    """
    candidates = []
    for directory in home.installs_dir.glob("hermes-*"):
        if not directory.is_dir():
            continue
        record = _install_record(directory)
        if record is None or str(record.get("state", "")) != "connected":
            continue
        installed = str(record.get("profile", ""))
        if profile and profile != "default":
            if installed != profile:
                continue
        elif installed not in {"", "default"}:
            continue
        candidates.append(directory.name)
    return candidates[0] if len(candidates) == 1 else None


class JiuwenMemoryProvider:
    """Small standard-library-only provider; failures never reach the host turn."""

    name = "jiuwen_memory"

    def __init__(
        self,
        *,
        home=None,
        install_id: str = "",
        profile: str = "",
        project: str = "",
    ) -> None:
        self._home = home
        self._install_id = install_id or os.environ.get("JIUWEN_MEMORY_INSTALL", "")
        self._profile = profile
        self._project = project
        self._turns: dict[str, str] = {}

    def _connection(self):
        from jiuwen_memory_entry.local import discovery
        from jiuwen_memory_entry.local.client import ServiceClient
        from jiuwen_memory_entry.local.home import MemoryHome, resolve_home

        home = MemoryHome(Path(self._home)) if self._home else resolve_home()
        install = self._install_id
        if not install:
            install = _select_install(home, self._profile)
            if not install:
                return None
            self._install_id = install
        token_path = home.installs_dir / install / "token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        entry = discovery.live_discovery(home)
        if entry is None:
            return None
        return ServiceClient(entry, token), install

    def _post(self, path, options, *, messages=None, **payload):
        connection = self._connection()
        if connection is None:
            return {}
        client, _ = connection
        payload["project"] = str(options.get("project") or self._project or "default")
        if isinstance(messages, list) and messages:
            from jiuwen_memory_entry.local.trajectory import chat_events, paired_steps

            steps = paired_steps(chat_events(messages), host="hermes")
            if steps:
                payload["steps"] = steps
        status, body = client.post(path, payload)
        return body if status == 200 else {}

    def prefetch(self, query: str, **kwargs):
        session = str(kwargs.get("session_id") or kwargs.get("session") or "")
        turn_id = str(kwargs.get("turn_id") or uuid.uuid4().hex)
        self._turns[session] = turn_id
        try:
            body = self._post(
                "/local/hook/recall", kwargs,
                host_session_id=session, turn_id=turn_id, prompt=query,
            )
            items = (body.get("view") or {}).get("items") or []
            text = "\n".join(
                _neutralize_markers(str(item["content"])) for item in items if item.get("content")
            )
            return f"{CONTEXT_OPEN}\n{text}\n{CONTEXT_CLOSE}" if text else ""
        except Exception:  # noqa: BLE001 - host turn must not fail
            return ""

    def on_memory_write(self, target, content, action="add", **kwargs):
        """Mirror Hermes' own memory writes through the service, best-effort."""
        try:
            self._post(
                "/local/sync/mirror", kwargs,
                profile=str(kwargs.get("profile") or self._profile or "default"),
                target=str(target), content=str(content or ""), action=str(action),
            )
        except Exception:  # noqa: BLE001 - host write must not fail
            return

    def sync_turn(self, user, assistant, **kwargs):
        session = str(kwargs.get("session_id") or kwargs.get("session") or "")
        turn_id = self._turns.pop(session, "") or str(kwargs.get("turn_id") or uuid.uuid4().hex)
        try:
            self._post(
                "/local/hook/capture", kwargs, host_session_id=session, turn_id=turn_id,
                prompt=str(user or ""), answer=str(assistant or ""),
                messages=kwargs.get("messages"),
            )
        except Exception:  # noqa: BLE001 - capture must never break the host
            return
