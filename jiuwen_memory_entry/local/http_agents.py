# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install local Agent clients against an already-running HTTP Portal instance."""

from dataclasses import dataclass
from pathlib import Path

from jiuwen_memory.api import (
    AuthenticationError,
    LocalTokenStore,
    Role,
    Scope,
    ValidationError,
    issue_token,
    token_digest,
)
from jiuwen_memory_entry.local.home import MemoryHome, _write_private
from jiuwen_memory_entry.local.hosts import HostConfigConflict, SkillConfigConflict
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_INSTALLING,
    ConnectResult,
    InstanceRef,
    _entry_record,
    _install_dir,
    _load_install,
    _update_record,
    covered_instances,
    finish_disconnect,
    host_directory_matches,
    rollback_incomplete_host_write,
    step_hosts,
    step_install_id,
)
from jiuwen_memory_entry.local.locks import private_directory
from jiuwen_memory_entry.local.mcp_check import VERIFIED, BridgeCheckError
from jiuwen_memory_entry.local.scan import _installs

MCP_ROUTE = "/portal/agent-mcp/"


@dataclass(frozen=True)
class HttpAgentTarget:
    """The socket and personal identity selected by the HTTP composition root."""

    port: int
    owner: Scope
    host: str = "127.0.0.1"

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def url(self) -> str:
        return self.origin + MCP_ROUTE.rstrip("/")

    @staticmethod
    def _db(home: MemoryHome) -> Path:
        return home.root / "agent-tokens.db"

    def authenticate_installation(self, home: MemoryHome, credentials, *, check_only=False):
        """Return the authenticated identity and the host recorded for its installation."""
        db = self._db(home)
        if db.is_file():
            tokens = LocalTokenStore(str(db))
            try:
                auth = tokens.resolve(credentials.api_key)
                if auth is not None and auth.actor == self.owner:
                    install_id = tokens.install_for_digest(auth.credential_id)
                    if install_id is not None:
                        install = _load_install(home, install_id)
                        if install and (check_only or install.state == STATE_CONNECTED):
                            return auth, install.host
            finally:
                tokens.close()
        raise AuthenticationError("Agent installation credential is invalid")

    @staticmethod
    def prepare_home(home: MemoryHome) -> None:
        """Create the private install directory before any scan or install writes there."""
        home.root.parent.mkdir(parents=True, exist_ok=True)
        private_directory(home.root)

    def connect(self, home: MemoryHome, result) -> ConnectResult:
        """Connect to this HTTP runtime while the scanner holds the instance lock."""
        ref = InstanceRef(result.host, **result.instance)
        if not host_directory_matches(ref):
            return ConnectResult("", "unavailable", issue="target_changed")
        return self._connect_locked(home, ref)

    def _connect_locked(self, home, ref):
        previous = max(
            (record for record in _installs(home)
             if record.state == STATE_DISCONNECTED and covered_instances(record) == (ref,)),
            key=lambda record: record.created_at,
            default=None,
        )
        install = step_install_id(
            home, ref.kind, org=self.owner.org, project="default", capture="off", hooks=False,
            instance=ref, profile=ref.profile, edition=ref.edition,
            reconnect_id=previous.install_id if previous else "",
        )
        if install.state == STATE_CONNECTED:
            return ConnectResult(install.install_id, "complete")
        if install.hooks:
            install = _update_record(home, install, hooks=False)
        token = issue_token()
        _write_private(_install_dir(home, install.install_id) / "token", token + "\n")
        tokens = LocalTokenStore(str(self._db(home)))
        connected = False
        try:
            tokens.register(install.install_id, token_digest(token), self.owner, Role.USER)
            entries = step_hosts(home, install, http_url=self.url)
            _update_record(
                home, install, state=STATE_CONNECTED, mcp_check=VERIFIED,
                entries=[_entry_record(entry) for entry in entries],
            )
            connected = True
        except Exception as exc:
            if isinstance(exc, BridgeCheckError):
                issue = exc.code
            elif isinstance(exc, SkillConfigConflict):
                issue = "skill_config_conflict"
            elif isinstance(exc, HostConfigConflict):
                issue = "host_config_conflict"
            else:
                issue = "connect_failed"
            try:
                current = (
                    rollback_incomplete_host_write(home, install, http_url=self.url)
                    if previous is None
                    else (_load_install(home, install.install_id) or install)
                )
                _update_record(
                    home,
                    current,
                    state=STATE_INSTALLING,
                    mcp_check=issue,
                )
            except Exception as cleanup_error:
                exc.add_note(f"incomplete host write cleanup failed: {cleanup_error!r}")
            return ConnectResult(
                install.install_id, "incomplete", issue=issue, message=str(exc)
            )
        finally:
            try:
                if not connected:
                    tokens.revoke(install.install_id)
            finally:
                tokens.close()
        return ConnectResult(install.install_id, "complete")

    def disconnect(self, home, install_id):
        """Revoke this HTTP install and remove its recorded host configuration."""
        install = _load_install(home, install_id)
        if install is None:
            raise ValidationError("unknown HTTP Agent installation")
        tokens = LocalTokenStore(str(self._db(home)))
        try:
            tokens.revoke(install.install_id)
        finally:
            tokens.close()
        return finish_disconnect(home, install, http_url=self.url)
