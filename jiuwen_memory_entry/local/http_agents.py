# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install local Agent clients against an already-running HTTP Portal instance."""

from dataclasses import dataclass, replace
from pathlib import Path

from jiuwen_memory.api import (
    AuthenticationError,
    ConflictError,
    LocalTokenStore,
    PermissionDeniedError,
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
    complete_connect_result,
    covered_instances,
    finish_disconnect,
    host_directory_matches,
    rollback_incomplete_host_write,
    step_hosts,
    step_install_id,
)
from jiuwen_memory_entry.local.locks import acquire_file_lock, private_directory, release_file_lock
from jiuwen_memory_entry.local.mcp_check import VERIFIED, BridgeCheckError
from jiuwen_memory_entry.local.scan import (
    ScanIgnoreSnapshot,
    _installs,
    scan_ignore_snapshot,
)

MCP_ROUTE = "/portal/agent-mcp/"


class AgentImportBusyError(ConflictError):
    """An active Agent import conflicts with the requested operation."""


class AgentImportStorageError(PermissionDeniedError):
    """Local import storage does not satisfy the private-storage policy."""


@dataclass(frozen=True)
class HttpAgentTarget:
    """The socket and personal identity selected by the HTTP composition root."""

    port: int
    owner: Scope
    host: str = "127.0.0.1"
    write_scope: Scope | None = None
    target_install_id: str = ""

    @property
    def memory_scope(self) -> Scope:
        return self.write_scope if self.write_scope is not None else self.owner

    @property
    def requires_private_import_storage(self) -> bool:
        return False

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

    def installation_active(self, home: MemoryHome, install_id: str) -> bool:
        token_path = _install_dir(home, install_id) / "token"
        if not (token_path.is_file() and self._db(home).is_file()):
            return False
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return False
        if not token:
            return False
        tokens = LocalTokenStore(str(self._db(home)))
        try:
            auth = tokens.resolve(token)
            return auth is not None and auth.actor == self.owner and (
                tokens.install_for_digest(auth.credential_id) == install_id
            )
        finally:
            tokens.close()

    @staticmethod
    def source_roots(home: MemoryHome, source_key: str):
        from jiuwen_memory_entry.local.portal_catalog import import_sources
        from jiuwen_memory_entry.local.scan import load_scan_grant, probe_all

        grant = replace(load_scan_grant(home), allowed=True)
        return import_sources(source_key, probe_all(grant), max_entries=grant.max_entries)

    @staticmethod
    def prepare_home(home: MemoryHome) -> None:
        """Create the private install directory before any scan or install writes there."""
        home.root.parent.mkdir(parents=True, exist_ok=True)
        private_directory(home.root)

    def connect(
        self,
        home: MemoryHome,
        result,
        *,
        preserve_modified_skill: bool = False,
        restore_scan: bool = False,
        ignored_before: ScanIgnoreSnapshot | None = None,
    ) -> ConnectResult:
        """Connect to this HTTP runtime while the scanner holds the instance lock."""
        ref = InstanceRef(result.host, **result.instance)
        if not host_directory_matches(ref):
            return ConnectResult("", "unavailable", issue="target_changed")
        return self._connect_locked(
            home,
            ref,
            preserve_modified_skill=preserve_modified_skill,
            restore_scan=restore_scan,
            ignored_before=ignored_before,
        )

    def _connect_locked(
        self,
        home,
        ref,
        *,
        preserve_modified_skill: bool = False,
        restore_scan: bool = False,
        ignored_before: ScanIgnoreSnapshot | None = None,
    ):
        ignored_snapshot = ignored_before if restore_scan else None
        if restore_scan and ignored_snapshot is None:
            ignored_snapshot = scan_ignore_snapshot(home)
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
            return complete_connect_result(
                home,
                install,
                ignored_before=ignored_snapshot,
            )
        if install.hooks:
            install = _update_record(home, install, hooks=False)
        token = issue_token()
        _write_private(_install_dir(home, install.install_id) / "token", token + "\n")
        tokens = LocalTokenStore(str(self._db(home)))
        connected = False
        try:
            tokens.register(install.install_id, token_digest(token), self.owner, Role.USER)
            host_written = (
                step_hosts(
                    home,
                    install,
                    http_url=self.url,
                    preserve_modified_skill=True,
                )
                if preserve_modified_skill
                else step_hosts(home, install, http_url=self.url)
            )
            entries = host_written.entries
            preserved_skill = host_written.preserved_modified_skill
            install = _update_record(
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
                issue = exc.code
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
        return complete_connect_result(
            home,
            install,
            ignored_before=ignored_snapshot,
            preserved_modified_skill=preserved_skill,
        )

    def disconnect(self, home, install_id):
        """Revoke this HTTP install and remove its recorded host configuration."""
        install = _load_install(home, install_id)
        if install is None:
            raise ValidationError("unknown HTTP Agent installation")
        # The import holds this lock across the whole scan, including the write boundary.
        try:
            lock = acquire_file_lock(
                _install_dir(home, install_id) / "sync.lock", timeout=0,
                conflict_message="an import is running for this Agent",
            )
        except ConflictError as exc:
            raise AgentImportBusyError() from exc
        try:
            tokens = LocalTokenStore(str(self._db(home)))
            try:
                tokens.revoke(install.install_id)
            finally:
                tokens.close()
            return finish_disconnect(home, install, http_url=self.url)
        finally:
            release_file_lock(lock)
