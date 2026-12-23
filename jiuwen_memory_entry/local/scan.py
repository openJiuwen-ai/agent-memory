# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host scan and auto-connect bookkeeping (F17 D16).

The scan grant bounds user-directory traversal through :class:`PathView`, which
only inspects paths. Supported Windows desktop clients can also be identified
from their installation registrations and product manifests before first launch.
Reading user memory stays behind the sync grant (D15).

The orchestration below turns a scan report into connections: it reuses
``connect`` (D5) per instance, never overrides a user's ``disconnect`` and keeps
the runtime state of unattended runs in the same grant file.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from jiuwen_memory.api import ConflictError
from jiuwen_memory_entry.local.home import MemoryHome, _write_private
from jiuwen_memory_entry.local.hosts import NATIVE_HOST_HOMES as NATIVE_HOST_HOMES
from jiuwen_memory_entry.local.hosts import configured_host_home
from jiuwen_memory_entry.local.locks import file_lock

if TYPE_CHECKING:
    from jiuwen_memory_entry.local.http_agents import HttpAgentTarget
    from jiuwen_memory_entry.local.install import Installation, ReplacementCheck

GRANT_FILE = "scan.json"
SCAN_SCHEMA_VERSION = 2
SCAN_LAST_FILE = "scan.last"
SCAN_FIRST_DELAY = 5.0
SCAN_CHECK_EVERY = 60.0
SCAN_INTERVAL = 86400.0
GRANT_LOCK_TIMEOUT = 10.0
MANUAL_AFTER_FAILURES = 3
HOST_HOME_VARIABLES = (
    "JIUWEN_CODEX_HOME",
    "JIUWEN_DSH_HOME",
    "JIUWEN_HERMES_HOME",
    "JIUWEN_WORKBUDDY_HOME",
    "JIUWEN_CODEBUDDY_HOME",
)
FAILED_OUTCOMES = frozenset({"incomplete", "aborted"})
SCAN_STATE_FAILED = "scan_state_failed"
SCAN_IGNORE_RESTORE_FAILED = "scan_ignore_restore_failed"
SCAN_RUNTIME_SAVE_FAILED = "scan_runtime_save_failed"
EXCLUDED_DIRS = frozenset(
    {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target"}
)
INSTANCE_FIELDS = ("config_root", "profile", "edition", "scope", "project_root")


class ScanGrantReauthorizationRequired(ConflictError):
    """An incompatible scan grant may only be replaced by explicit reauthorization."""

    code = "scan_grant_reauthorization_required"


def _anchor(path: Path | str) -> Path:
    """Real path (symlinks resolved); falls back to the absolute path when it cannot."""
    candidate = Path(path).expanduser()
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(candidate))
    return resolved


@dataclass(frozen=True)
class ScanGrant:
    """Scan authorization plus the runtime state of auto-connect (``scan.json``)."""

    version: int = 1
    allowed: bool = False
    extra_dirs: tuple[str, ...] = ()      # 用户追加的项目目录，存 resolve() 后的真实路径
    # 前台确认过的宿主目录：变量名 -> resolve 后的绝对路径，后台扫描复用
    host_homes: dict[str, str] = field(default_factory=dict)
    launcher_overrides: dict[str, str] = field(default_factory=dict)
    depth: int = 4
    max_entries: int = 20000
    auto_connect: bool = True
    dismissed: tuple[str, ...] = ()       # 实例键，见 instance_key()
    pending_sync: tuple[str, ...] = ()    # 已自动接入、待授权同步的 install_id
    failures: dict[str, int] = field(default_factory=dict)  # 实例键 -> 连续自动接入失败次数
    manual: tuple[str, ...] = ()          # 连续失败 3 次后转为"需手动处理"的实例键
    included: tuple[str, ...] = ()        # scan include 恢复过的实例键，见 include_instance()

    def __post_init__(self) -> None:
        object.__setattr__(self, "extra_dirs", _anchor_dirs(self.extra_dirs))
        object.__setattr__(self, "host_homes", _host_homes(self.host_homes))
        object.__setattr__(
            self, "launcher_overrides", _launcher_overrides(self.launcher_overrides)
        )
        for name in ("dismissed", "manual", "included"):
            object.__setattr__(self, name, _decision_keys(getattr(self, name)))
        object.__setattr__(
            self,
            "failures",
            {_canonical_decision_key(str(key)): value for key, value in self.failures.items()},
        )

    def as_dict(self) -> dict:
        return {
            "version": self.version,
            "allowed": self.allowed,
            "extra_dirs": list(self.extra_dirs),
            "host_homes": dict(self.host_homes),
            "schema_version": SCAN_SCHEMA_VERSION,
            "launcher_overrides": dict(self.launcher_overrides),
            "depth": self.depth,
            "max_entries": self.max_entries,
            "auto_connect": self.auto_connect,
            "dismissed": list(self.dismissed),
            "pending_sync": list(self.pending_sync),
            "failures": dict(self.failures),
            "manual": list(self.manual),
            "included": list(self.included),
        }


@dataclass(frozen=True)
class ScanIgnoreSnapshot:
    """Ignored scan entries captured before one explicit connect starts."""

    dismissed: frozenset[str] = frozenset()
    manual: frozenset[str] = frozenset()

    @classmethod
    def from_grant(cls, grant: ScanGrant) -> ScanIgnoreSnapshot:
        return cls(frozenset(grant.dismissed), frozenset(grant.manual))


def _anchor_dirs(dirs: Iterable[str]) -> tuple[str, ...]:
    resolved: dict[str, None] = {}
    for item in dirs:
        text = str(item).strip()
        if text:
            resolved.setdefault(str(_anchor(text)), None)
    return tuple(resolved)


def _host_homes(value: object) -> dict[str, str]:
    """Normalise persisted host homes to known variables with anchored paths.

    Only entries whose key is one of :data:`HOST_HOME_VARIABLES` and whose value
    is a non-empty string are kept. The old tuple/list form is treated as empty.
    """
    if not isinstance(value, Mapping):
        return {}
    homes: dict[str, str] = {}
    for name, path in value.items():
        if name not in HOST_HOME_VARIABLES or path is None:
            continue
        text = str(path).strip()
        if text:
            homes[str(name)] = str(_anchor(text))
    return homes


def _launcher_overrides(value: object) -> dict[str, str]:
    """Normalize operator-selected absolute launchers keyed by canonical instance."""
    if not isinstance(value, Mapping):
        return {}
    overrides: dict[str, str] = {}
    for raw_key, raw_path in value.items():
        key = str(raw_key).strip()
        text = str(raw_path).strip() if isinstance(raw_path, (str, os.PathLike)) else ""
        if not key or "|" not in key or not text:
            continue
        path = Path(text).expanduser()
        if not path.is_absolute():
            continue
        overrides[_canonical_decision_key(key)] = os.path.abspath(path)
    return overrides


def capture_host_homes(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Host home variables set in this environment, as their anchored paths."""
    return _host_homes({name: configured_host_home(name, env) for name in HOST_HOME_VARIABLES})


def apply_host_homes(grant: ScanGrant) -> None:
    """Fill unset host home variables from ``grant``; an explicit value always wins."""
    for name, value in grant.host_homes.items():
        if value and not configured_host_home(name):
            os.environ[name] = value


def persist_host_homes(
    home: MemoryHome, env: Mapping[str, str] | None = None,
) -> bool:
    """Merge effective host directories into the latest scan grant."""
    homes = capture_host_homes(env)
    if not homes:
        return False

    def merge(current: ScanGrant) -> ScanGrant:
        merged = {**current.host_homes, **homes}
        if merged == current.host_homes:
            return current
        return replace(current, host_homes=merged)

    try:
        updated = update_scan_grant(home, merge)
    except ConflictError as exc:
        if getattr(exc, "code", "") != "scan_grant_reauthorization_required":
            raise
        return False
    return all(updated.host_homes.get(name) == value for name, value in homes.items())


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        return ()
    return tuple(str(item) for item in value)


def _count(value: object, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _flag(value: object, default: bool) -> bool:
    """A persisted JSON boolean, or ``default`` when the value is anything else."""
    return value if isinstance(value, bool) else default


def _grant_from_dict(data: object) -> ScanGrant:
    if not isinstance(data, dict):
        return ScanGrant()
    if data.get("schema_version") != SCAN_SCHEMA_VERSION:
        # A legacy directory hint is not scan authorization; startup refresh may
        # still use it without making the incompatible grant writable or trusted.
        return ScanGrant(host_homes=_host_homes(data.get("host_homes")))
    defaults = ScanGrant()
    failures = data.get("failures")
    counts = failures if isinstance(failures, dict) else {}
    return ScanGrant(
        version=_count(data.get("version"), defaults.version),
        allowed=_flag(data.get("allowed"), defaults.allowed),
        extra_dirs=_strings(data.get("extra_dirs")),
        host_homes=_host_homes(data.get("host_homes")),
        launcher_overrides=_launcher_overrides(data.get("launcher_overrides")),
        depth=_count(data.get("depth"), defaults.depth),
        max_entries=_count(data.get("max_entries"), defaults.max_entries),
        auto_connect=_flag(data.get("auto_connect"), defaults.auto_connect),
        dismissed=_strings(data.get("dismissed")),
        pending_sync=_strings(data.get("pending_sync")),
        failures={str(key): _count(value, 0) for key, value in counts.items()},
        manual=_strings(data.get("manual")),
        included=_strings(data.get("included")),
    )


def instance_key(host: str, instance: dict) -> str:
    """Stable key of one host instance: host plus the instance fields in fixed order."""
    from jiuwen_memory_entry.local.install import canonical_instance

    normalized = canonical_instance(host, instance)
    return "|".join((host, *(getattr(normalized, name) for name in INSTANCE_FIELDS)))


def parse_instance_key(key: str) -> tuple[str, dict[str, str]] | None:
    """Parse a canonical key without splitting separators inside its configuration root."""
    host, separator, remainder = key.partition("|")
    if not separator or not host:
        return None
    fields = remainder.rsplit("|", len(INSTANCE_FIELDS) - 1)
    if len(fields) != len(INSTANCE_FIELDS):
        return None
    return host, dict(zip(INSTANCE_FIELDS, fields, strict=True))


def _canonical_decision_key(key: str) -> str:
    """Normalize historical DSH instance keys without changing other bookkeeping."""
    if not key.startswith("dsh|"):
        return key
    parsed = parse_instance_key(key)
    if parsed is None or parsed[0] != "dsh":
        return key
    return instance_key("dsh", parsed[1])


def _decision_keys(keys: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_canonical_decision_key(key) for key in keys))


def _grant_path(home: MemoryHome) -> Path:
    return home.root / GRANT_FILE


_held_locks = threading.local()


@contextmanager
def scan_grant_lock(home: MemoryHome) -> Iterator[None]:
    """Exclusive ``scan.json`` lock; one thread may nest it for a read-modify-write."""
    path = _grant_path(home).with_name(GRANT_FILE + ".lock")
    key = os.path.normcase(str(path))
    depths = getattr(_held_locks, "depths", None)
    if depths is None:
        depths = _held_locks.depths = {}
    depth = depths.get(key, 0)
    depths[key] = depth + 1
    try:
        if depth:
            yield
        else:
            with file_lock(
                path,
                timeout=GRANT_LOCK_TIMEOUT,
                conflict_message="another process is updating the scan grant",
            ):
                yield
    finally:
        if depth:
            depths[key] = depth
        else:
            del depths[key]


def _read_grant_file(path: Path) -> tuple[ScanGrant, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ScanGrant(), False
    compatible = (
        isinstance(data, dict)
        and data.get("schema_version") == SCAN_SCHEMA_VERSION
    )
    return _grant_from_dict(data), compatible


def _read_grant(path: Path) -> ScanGrant:
    return _read_grant_file(path)[0]


def load_scan_grant(home: MemoryHome) -> ScanGrant:
    """The saved grant, or the default (not allowed) when there is none."""
    path = _grant_path(home)
    try:
        present = path.is_file()
    except OSError:
        present = False
    if not present:
        return ScanGrant()
    with scan_grant_lock(home):
        return _read_grant(path)


def scan_grant_incompatible(home: MemoryHome) -> bool:
    """Whether an existing scan file exists but uses an unsupported schema."""
    path = _grant_path(home)
    try:
        present = path.is_file()
    except OSError:
        return False
    if not present:
        return False
    with scan_grant_lock(home):
        if not path.is_file():
            return False
        return not _read_grant_file(path)[1]


def save_scan_grant(
    home: MemoryHome,
    grant: ScanGrant,
    *,
    replace_incompatible: bool = False,
) -> None:
    """Atomically write the grant, preserving incompatible files by default."""
    path = _grant_path(home)
    home.root.mkdir(parents=True, exist_ok=True)
    text = json.dumps(grant.as_dict(), indent=2) + "\n"
    with scan_grant_lock(home):
        if path.is_file() and not replace_incompatible:
            if not _read_grant_file(path)[1]:
                raise ScanGrantReauthorizationRequired(
                    "the existing scan settings use an incompatible format; "
                    "run a complete scan authorization to replace them"
                )
        _write_private(path, text)


def update_scan_grant(
    home: MemoryHome,
    update: Callable[[ScanGrant], ScanGrant],
    *,
    replace_incompatible: bool = False,
) -> ScanGrant:
    """Apply one complete command update to the latest scan grant."""
    with scan_grant_lock(home):
        current = load_scan_grant(home)
        updated = update(current)
        if updated != current:
            save_scan_grant(
                home,
                updated,
                replace_incompatible=replace_incompatible,
            )
        return updated


def scan_due(last: float | None, now: float, interval: float = SCAN_INTERVAL) -> bool:
    """Check the interval since the last authorized scan."""
    return last is None or now - last >= interval


def last_scan_start(home: MemoryHome) -> float | None:
    """Read the persisted scan timestamp, if available."""
    try:
        return float((home.data_dir / SCAN_LAST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def record_scan_start(home: MemoryHome, now: float | None = None) -> None:
    """Both immediate auto-connect and scheduled scans restart the same daily interval."""
    home.data_dir.mkdir(parents=True, exist_ok=True)
    with scan_grant_lock(home):
        _write_private(home.data_dir / SCAN_LAST_FILE, f"{time.time() if now is None else now!r}\n")


def change_scan_grant(grant: ScanGrant, **changes) -> ScanGrant:
    """Apply an authorization change and advance the version.

    Runtime state (``pending_sync``/``failures``/``manual``) is updated with
    :func:`dataclasses.replace` instead, which leaves the version alone.
    """
    updated = replace(grant, **changes)
    object.__setattr__(updated, "version", grant.version + 1)
    return updated


class PathView:
    """Restricted traversal for host probes: only ``stat`` and directory listing.

    Every path is resolved first; anything that lands outside the roots —
    including through a symlink — is refused and reported in :attr:`skipped`.
    """

    def __init__(
        self,
        roots: Sequence[Path | str],
        *,
        depth: int,
        max_entries: int,
        extra_roots: Sequence[Path | str] = (),
        metadata_roots: Sequence[Path | str] = (),
        launcher_overrides: Mapping[str, str] | None = None,
    ) -> None:
        """``roots`` are everywhere the view may look; ``extra_roots`` are added to them.

        ``extra_roots`` are the user-added project directories, the ones walked
        for project-level markers.
        """
        self._depth = _count(depth, 0)
        self._max_entries = _count(max_entries, 0)
        self._seen = 0
        self._exhausted = False
        self._notes: set[str] = set()
        self.truncated: list[str] = []
        self.skipped: list[str] = []
        self.read_failed = False
        self._extra_roots = tuple(_anchor(path) for path in extra_roots)
        self._roots = _unique((*map(_anchor, roots), *self._extra_roots))
        self._metadata_roots = _unique(map(_anchor, metadata_roots))
        self._launcher_overrides = dict(launcher_overrides or {})

    @property
    def extra_roots(self) -> tuple[Path, ...]:
        """User-added project directories, always part of the roots."""
        return self._extra_roots

    @property
    def metadata_roots(self) -> tuple[Path, ...]:
        """Authorized platform metadata directories, never host content roots."""
        return self._metadata_roots

    def launcher_override(self, host: str, instance: Mapping[str, str]) -> Path | None:
        """Operator-selected launcher for this exact canonical instance, if any."""
        from jiuwen_memory_entry.local.hosts.discovery import validated_launcher

        raw = self._launcher_overrides.get(instance_key(host, dict(instance)))
        if not raw:
            return None
        return validated_launcher(host, raw)

    def within_roots(self, path: Path | str) -> bool:
        """Check the roots without adding a skip note. Resolution errors still count."""
        return self._admit(path, report=False) is not None

    def is_dir(self, path: Path | str) -> bool:
        real = self._admit(path)
        return real is not None and self._directory(real, path)

    def is_file(self, path: Path | str) -> bool:
        real = self._admit(path)
        if real is None:
            return False
        try:
            return real.is_file()
        except (OSError, RuntimeError) as exc:
            self._read_error(path, exc)
            return False

    def list_dir(self, path: Path | str) -> list[Path]:
        """Sorted children of a directory inside the roots; empty when refused.

        At most the view's remaining entry budget is consumed from the directory
        iterator, so an oversized directory is never read — or sorted — whole. The
        budget belongs to the view, so a host probe calling this directly is bounded
        just like :meth:`walk_for`, and the truncation is reported the same way.
        """
        real = self._admit(path)
        if real is None:
            return []
        return self._list_children(real, path)

    def list_metadata_dir(self, path: Path | str) -> list[Path]:
        """Sorted top-level children of an authorized metadata root.

        Metadata roots expose directory entries only. They are deliberately not
        added to the regular roots, so host probes cannot read arbitrary content
        beneath them through this view.
        """
        if not self._metadata_roots:
            return []
        candidate = Path(path).expanduser()
        try:
            real = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            self._read_error(path, exc)
            return []
        if candidate.absolute() != real or real not in self._metadata_roots:
            self._record(self.skipped, f"{path}: outside metadata roots")
            return []
        return self._list_children(real, path)

    def _list_children(self, real: Path, display: Path | str) -> list[Path]:
        left = self._max_entries - self._seen
        if left <= 0:
            self._exhausted = True
            self._truncated(f"{display}: entry limit reached")
            return []
        children: list[Path] = []
        truncated = False
        try:
            for child in real.iterdir():
                if len(children) == left:
                    # 多读一条只为判断"还有没有"，不把它计入已消费条目。
                    truncated = True
                    break
                children.append(child)
        except (OSError, RuntimeError) as exc:
            self._read_error(display, exc)
            return []
        self._seen += len(children)
        if truncated:
            self._exhausted = True
            self._truncated(f"{display}: entry limit reached")
        return sorted(children)

    def record_skip(self, message: str) -> None:
        """Record a bounded metadata-read failure reported by a host helper."""
        self._record(self.skipped, message)

    def walk_for(self, root: Path | str, marker: str) -> list[Path]:
        """Directories from ``root`` down to the depth limit holding ``marker``.

        Excluded directory names are never entered. Hitting the entry or depth
        limit stops the walk and appends one note per root to :attr:`truncated`.
        """
        start = self._admit(root)
        if start is None:
            return []
        matches: list[Path] = []
        seen: set[Path] = {start}
        level: list[Path] = [start]
        for depth in range(self._depth + 1):
            deeper: list[Path] = []
            for directory in level:
                if self._exhausted:
                    self._truncated(f"{start}: entry limit reached")
                    return matches
                children = self.list_dir(directory)
                if self._exhausted:
                    self._truncated(f"{start}: entry limit reached")
                    return matches
                subdirectories: list[Path] = []
                for child in children:
                    if child.name in EXCLUDED_DIRS:
                        continue
                    real = self._admit(child)
                    if real is None or real in seen or not self._directory(real, child):
                        continue
                    if child.name == marker:
                        matches.append(directory)
                    subdirectories.append(real)
                if depth == self._depth:
                    if subdirectories:
                        self._truncated(f"{start}: depth limit reached")
                else:
                    deeper.extend(subdirectories)
                    seen.update(subdirectories)
            level = deeper
            if not level:
                break
        return matches

    def _admit(self, path: Path | str, *, report: bool = True) -> Path | None:
        try:
            real = Path(path).expanduser().resolve()
            if any(real.is_relative_to(root) for root in self._roots):
                return real
        except (OSError, RuntimeError) as exc:
            self._read_error(path, exc, report=report)
        else:
            if report:
                self._record(self.skipped, f"{path}: outside scan roots")
        return None

    def _directory(self, real: Path, display: Path | str) -> bool:
        try:
            return real.is_dir()
        except (OSError, RuntimeError) as exc:
            self._read_error(display, exc)
            return False

    def _truncated(self, message: str) -> None:
        self._record(self.truncated, message)

    def _read_error(self, path: Path | str, exc: Exception, *, report: bool = True) -> None:
        self.read_failed = True
        if report:
            self._record(self.skipped, f"{path}: {exc}")

    def _record(self, notes: list[str], message: str) -> None:
        if message not in self._notes:
            self._notes.add(message)
            notes.append(message)


def _unique(paths: Iterable[Path]) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(paths))


@dataclass(frozen=True)
class ProbeResult:
    """One host instance recognized by its feature paths."""

    host: str
    instance: dict[str, str]
    evidence: tuple[str, ...]
    memory_roots: tuple[str, ...]
    importable: tuple[str, ...]
    state: Literal["found", "suspected", "unavailable"]
    reason: str = ""
    blocker: str = ""
    auto_connect_eligible: bool = True


@dataclass
class ScanReport:
    results: list[ProbeResult]
    truncated: list[str]
    skipped: list[str]
    read_failed: bool = False

    @property
    def incomplete(self) -> bool:
        return self.read_failed or bool(self.truncated)


def default_locations() -> list[Path]:
    """Default host locations as configured, whether or not they exist.

    The consent prompt lists these locations without running host probes.
    """
    from jiuwen_memory_entry.local.hosts.codex import codex_home
    from jiuwen_memory_entry.local.hosts.dsh import dsh_home
    from jiuwen_memory_entry.local.hosts.hermes import hermes_home
    from jiuwen_memory_entry.local.hosts.registry import workbuddy_homes

    roots = [codex_home(), dsh_home(), hermes_home()]
    roots.extend(home for _edition, home in workbuddy_homes())
    return list(dict.fromkeys(path.expanduser() for path in roots))


def probe_all(grant: ScanGrant) -> ScanReport:
    """Run every registered host probe inside one bounded view of the granted locations."""
    from jiuwen_memory_entry.local.hosts.registry import HOSTS

    if not grant.allowed:
        return ScanReport([], [], [])
    from jiuwen_memory_entry.local.hosts.macos_apps import application_roots

    extra = [Path(item) for item in grant.extra_dirs]
    view = PathView(
        default_locations(),
        extra_roots=extra,
        depth=grant.depth,
        max_entries=grant.max_entries,
        metadata_roots=application_roots(),
        launcher_overrides=grant.launcher_overrides,
    )
    results: list[ProbeResult] = []
    for spec in HOSTS.values():
        if spec.probe is not None:
            results.extend(spec.probe(view))
    return ScanReport(results, list(view.truncated), list(view.skipped), view.read_failed)


@dataclass
class ConnectOutcome:
    """What became of one scanned instance in a batch connect.

    ``state`` is ``complete`` / ``partial`` / ``incomplete`` / ``aborted`` as
    reported by ``install.connect``. ``partial`` means the host connection is
    complete but restoring or recording its scan state failed; ``issue`` names the
    specific failure (``scan_ignore_restore_failed`` or ``scan_runtime_save_failed``).
    ``skipped`` (already connected), ``dismissed`` (the user ignored it) and
    ``unavailable`` (found, but it cannot be connected) mean nothing was attempted
    and ``install_id`` is empty.
    """

    key: str
    host: str
    install_id: str
    state: str
    message: str = ""
    issue: str = ""
    confirmation: dict | None = None


@contextmanager
def _writable_grant_lock(home: MemoryHome) -> Iterator[None]:
    """The grant lock, with the data directory made sure to exist first."""
    home.root.mkdir(parents=True, exist_ok=True)
    with scan_grant_lock(home):
        yield


def _installs(home: MemoryHome) -> list[Installation]:
    """Every install record, connected or not.

    They tell which instances the user already ruled on, e.g. by disconnecting.
    """
    from jiuwen_memory_entry.local.install import _load_install

    if not home.installs_dir.is_dir():
        return []
    found: list[Installation] = []
    for record in sorted(home.installs_dir.glob("*/install.json")):
        install = _load_install(home, record.parent.name)
        if install is not None:
            found.append(install)
    return found


def _matches_instance(
    install: Installation, host: str, instance: Mapping[str, str]
) -> bool:
    """Whether an install record covers this host/instance probe."""
    from jiuwen_memory_entry.local.install import canonical_instance, covered_instances

    if install.host != host:
        return False
    found = canonical_instance(
        host, {name: str(instance.get(name, "")) for name in INSTANCE_FIELDS}
    )
    return any(ref.matches(found) for ref in covered_instances(install))


def _matching_installs(
    installs: Sequence[Installation], host: str, instance: Mapping[str, str]
) -> list[Installation]:
    return [install for install in installs if _matches_instance(install, host, instance)]


def _disconnected_match(
    installs: Sequence[Installation], host: str, instance: Mapping[str, str]
) -> bool:
    """Whether exactly one install record matches and that record is disconnected.

    Multiple matching records are ambiguous — an old record with missing fields
    can match several instances — so include must not guess.
    """
    from jiuwen_memory_entry.local.install import STATE_DISCONNECTED

    matching = _matching_installs(installs, host, instance)
    return len(matching) == 1 and matching[0].state == STATE_DISCONNECTED


def _ambiguous_disconnect(
    installs: Sequence[Installation], host: str, instance: Mapping[str, str]
) -> bool:
    """Whether disconnected records exist but cannot be resolved to one install."""
    from jiuwen_memory_entry.local.install import STATE_DISCONNECTED

    matching = _matching_installs(installs, host, instance)
    return len(matching) != 1 and any(
        install.state == STATE_DISCONNECTED for install in matching
    )


def _covered_instance_keys(install: Installation) -> frozenset[str]:
    """Keys of the install's covered instances, built from structured records."""
    from jiuwen_memory_entry.local.install import covered_instances

    return frozenset(
        instance_key(
            ref.kind, {name: getattr(ref, name) for name in INSTANCE_FIELDS}
        )
        for ref in covered_instances(install)
    )


def _key_disconnect_state(
    installs: Sequence[Installation], key: str
) -> tuple[bool, bool]:
    """``(ambiguous, disconnected_ok)`` for an opaque persisted instance key.

    Keys are compared as whole strings against keys derived from structured
    install records; fields must not be recovered by splitting on ``|`` because
    POSIX paths may contain it.
    """
    from jiuwen_memory_entry.local.install import STATE_DISCONNECTED

    matching = [install for install in installs if key in _covered_instance_keys(install)]
    ambiguous = len(matching) != 1 and any(
        install.state == STATE_DISCONNECTED for install in matching
    )
    disconnected_ok = len(matching) == 1 and matching[0].state == STATE_DISCONNECTED
    return ambiguous, disconnected_ok


def _same_instance(install: Installation, result: ProbeResult) -> bool:
    """Whether the install covers this particular probed instance."""
    return _matches_instance(install, result.host, result.instance)


def _blocking_reason(
    installs: Sequence[Installation],
    result: ProbeResult,
    grant: ScanGrant,
    *,
    allow_dsh_reconnect: bool = False,
    allow_suspended: bool = False,
) -> tuple[str, str, str]:
    """Why ``result`` must not be connected: ``(reason, install id, message)``.

    The reason is empty when it may be connected; otherwise ``ignored``,
    ``manual``, ``connected``, ``conflict`` or ``disconnected``. A connected
    record wins over an ignored or disconnected one for the same instance, and a
    disconnected one only counts for an instance the user has not included again
    since. Explicit DSH reconnect keeps ownership checks but bypasses the old
    scan decision until success.
    """
    from jiuwen_memory_entry.local.install import (
        STATE_CONNECTED,
        STATE_DISCONNECTED,
        SWARM_CLEANUP_REQUIRED,
        canonical_instance,
        dsh_profile_ownership,
    )

    key = instance_key(result.host, result.instance)
    matching = [install for install in installs if _same_instance(install, result)]
    for install in matching:
        if install.swarm_pending == "cleanup":
            return "conflict", install.install_id, SWARM_CLEANUP_REQUIRED
    if result.host == "dsh" and result.instance.get("profile") in {"desktop", "web"}:
        status = dsh_profile_ownership(
            installs, canonical_instance(result.host, result.instance)
        )
        if status.state == "conflict":
            return "conflict", "", "conflicting installations: " + ", ".join(status.install_ids)
        if status.state == "connected":
            return "connected", status.install_id, "already connected"
        if allow_dsh_reconnect:
            return "", "", ""
    for install in matching:
        if install.state == STATE_CONNECTED:
            return "connected", install.install_id, "already connected"
    if not allow_suspended and any(install.swarm_pending for install in matching):
        return "suspended", "", "suspended by Swarm"
    if key in grant.dismissed:
        return "ignored", "", "ignored by the user"
    if key in grant.manual:
        return "manual", "", "needs manual action after repeated failures"
    if key not in grant.included:
        for install in matching:
            if install.state == STATE_DISCONNECTED:
                return "disconnected", "", "disconnected by the user earlier"
    return "", "", ""


def _install_health(installs: Sequence[Installation]) -> tuple[str, str, str]:
    """Return ``(status, issue, install_id)`` for a live or failed attempt."""
    from jiuwen_memory_entry.local.install import STATE_CONNECTED, STATE_INSTALLING
    from jiuwen_memory_entry.local.mcp_check import VERIFIED

    for install in installs:
        if install.swarm_pending == "cleanup":
            return "failed", "cleanup_incomplete", install.install_id
    for install in installs:
        if install.state == STATE_CONNECTED:
            if install.mcp_check and install.mcp_check != VERIFIED:
                return "failed", install.mcp_check, install.install_id
            status = "connected" if install.mcp_check == VERIFIED else "unverified"
            return status, "", install.install_id
    for install in installs:
        if install.state == STATE_INSTALLING and install.mcp_check not in {"", VERIFIED}:
            return "failed", install.mcp_check, install.install_id
    return "", "", ""


@dataclass(frozen=True)
class InstanceConnection:
    """Read-only state of one probed instance in the saved connection state.

    ``state`` is ``eligible`` when a scan may connect it, otherwise
    ``connected`` / ``ignored`` / ``manual`` / ``disconnected`` / ``suspended`` / ``conflict``.
    Instances the probe did not confirm as ``found`` are ``unavailable``.
    """

    key: str
    state: Literal[
        "eligible", "connected", "ignored", "manual", "disconnected", "conflict",
        "unavailable", "suspended",
    ]
    install_id: str = ""
    reason: str = ""
    can_include: bool = False
    install_status: str = ""
    install_issue: str = ""


def _classify_result(
    installs: Sequence[Installation], result: ProbeResult, grant: ScanGrant
) -> InstanceConnection:
    key = instance_key(result.host, result.instance)
    if result.state != "found":
        return InstanceConnection(key, "unavailable", reason=result.reason)
    reason, install_id, message = _blocking_reason(installs, result, grant)
    state = {
        "connected": "connected",
        "ignored": "ignored",
        "manual": "manual",
        "disconnected": "disconnected",
        "suspended": "suspended",
        "conflict": "conflict",
    }.get(reason, "eligible")
    ambiguous = _ambiguous_disconnect(installs, result.host, result.instance)
    can_include = (
        state in {"ignored", "manual"} and not ambiguous
    ) or (
        state == "disconnected"
        and _disconnected_match(installs, result.host, result.instance)
    )
    matching = _matching_installs(installs, result.host, result.instance)
    install_status, install_issue, health_id = _install_health(matching)
    return InstanceConnection(
        key,
        state,
        install_id or health_id,
        message,
        can_include,
        install_status,
        install_issue,
    )


def _classify_report(
    installs: Sequence[Installation], report: ScanReport, grant: ScanGrant
) -> list[InstanceConnection]:
    return [_classify_result(installs, result, grant) for result in report.results]


def classify_results(
    home: MemoryHome, report: ScanReport, grant: ScanGrant
) -> list[InstanceConnection]:
    """Connection state of every probe result, in report order.

    This is read-only, and the same classification decides what
    :func:`candidates` may connect; listing never widens what is connected.
    """
    return _classify_report(_installs(home), report, grant)


@dataclass(frozen=True)
class ScanClassification:
    """One classification snapshot shared by scan display and candidate selection."""

    connections: list[InstanceConnection]
    candidates: list[ProbeResult]


def classify_and_select(
    home: MemoryHome,
    report: ScanReport,
    grant: ScanGrant,
    *,
    persist: bool = True,
    background: bool = False,
) -> ScanClassification:
    """Classify every result and choose candidates from the same snapshot.

    Display and counts read the returned classification once; execution-time
    checks still re-read the grant and installs per instance in
    :func:`connect_results`. ``background=True`` excludes results that require
    explicit foreground confirmation.
    """
    installs = _installs(home)
    connections = _classify_report(installs, report, grant)
    chosen: list[ProbeResult] = []
    lapsed: list[str] = []
    for result, connection in zip(report.results, connections, strict=True):
        if connection.state == "disconnected":
            if connection.can_include:
                lapsed.append(connection.key)
        elif connection.state == "eligible" and (
            not background or result.auto_connect_eligible
        ):
            chosen.append(result)
    if persist:
        _dismiss(home, lapsed)
    return ScanClassification(connections, chosen)


def candidates(
    home: MemoryHome,
    report: ScanReport,
    grant: ScanGrant,
    *,
    persist: bool = True,
    background: bool = False,
) -> list[ProbeResult]:
    """Found instances that may be connected now, in report order.

    Left out: everything not ``found``; instances in ``dismissed`` or ``manual``;
    instances already connected; and instances whose install the user has
    disconnected — those are remembered as dismissed too, so a later scan never
    overrides that decision. With ``persist=False`` the result is the same but
    nothing is written: a dry run must not record dismissals.
    ``background=True`` excludes results that require explicit foreground
    confirmation.
    """
    return classify_and_select(
        home, report, grant, persist=persist, background=background,
    ).candidates


def replacement_needs_confirmation(
    checked: ReplacementCheck | None,
    *,
    allow_known_residual_reuse: bool,
    replace_confirmed: bool = False,
    replacement_token: str = "",
) -> bool:
    """Apply one confirmation rule to real execution and status preflight."""
    if checked is None:
        return False
    if checked.known_residual and allow_known_residual_reuse:
        return False
    return not replace_confirmed or replacement_token != checked.token


def replacement_confirmation(
    host: str, instance: dict, checked: ReplacementCheck
) -> dict:
    """Build the public confirmation shared by execution and status queries."""
    from jiuwen_memory_entry.local.portal_catalog import probe_target

    return {
        "host": host,
        "target": probe_target(host, instance),
        "items": [item.public() for item in checked.items],
        "replacement_token": checked.token,
    }


def _connect_one(
    home: MemoryHome,
    result: ProbeResult,
    installs: Sequence[Installation],
    grant: ScanGrant,
    confirm: Callable[[str], bool] | None,
    *,
    selected: bool = False,
    allow_excluded: bool = False,
    http: HttpAgentTarget | None = None,
    background: bool = False,
    allow_known_residual_reuse: bool = False,
    check_replacements: bool = False,
    replace_confirmed: bool = False,
    replacement_token: str = "",
) -> ConnectOutcome:
    """Connect one instance unless the probe or the user's earlier decisions rule it out.

    A disconnect that lands while the connection is being made still wins: the
    fresh connection is undone again.
    """
    from jiuwen_memory_entry.local.hosts.registry import HOSTS
    from jiuwen_memory_entry.local.install import (
        DEFAULT_CAPTURE,
        STATE_DISCONNECTED,
        HostConfigConflict,
        InstanceRef,
        canonical_instance,
        connect,
        covered_instances,
        replacement_check,
    )

    key = instance_key(result.host, result.instance)
    if result.state != "found":
        state = "unavailable" if result.state == "unavailable" else "skipped"
        return ConnectOutcome(key, result.host, "", state, result.reason)
    explicit = selected or allow_excluded
    reason, install_id, message = _blocking_reason(
        installs,
        result,
        grant,
        allow_dsh_reconnect=explicit and result.host == "dsh",
    )
    ignored_before_connect = ScanIgnoreSnapshot.from_grant(grant)
    stale_ignore = key in grant.dismissed or key in grant.manual
    restore_connected = explicit and reason == "connected" and stale_ignore
    if explicit and reason in {"ignored", "manual", "disconnected", "suspended"}:
        trial_grant = replace(
            grant,
            **_cleared_ignore_fields(
                grant,
                dismissed_keys=(key,),
                manual_keys=(key,),
                include_keys=(key,),
            ),
        )
        reason, install_id, message = _blocking_reason(
            installs, result, trial_grant, allow_suspended=True
        )
        if reason == "connected":
            restore_connected = True
    check_connected_replacement = (
        selected and check_replacements and not background
    )
    if check_connected_replacement and reason == "connected":
        reason = ""
    elif restore_connected:
        try:
            _restore_ignored_state(home, (key,), ignored_before_connect)
        except Exception as exc:  # noqa: BLE001 - the host is already connected
            failure = (
                "the instance is already connected, but its scan state could not be "
                f"restored: {type(exc).__name__}: {exc}"
            )
            return ConnectOutcome(
                key, result.host, install_id, "partial", failure,
                SCAN_IGNORE_RESTORE_FAILED,
            )
        return ConnectOutcome(
            key, result.host, install_id, "skipped", message
        )
    if reason:
        state = {
            "connected": "skipped",
            "conflict": "conflict",
        }.get(reason, "dismissed")
        return ConnectOutcome(
            key, result.host, install_id,
            state, message,
        )
    replacements = ()
    checked_token = ""
    if check_replacements:
        try:
            ref = InstanceRef(result.host, **result.instance)
            checked = replacement_check(
                home,
                result.host,
                ref,
                http_url=getattr(http, "url", ""),
            )
        except HostConfigConflict as exc:
            return ConnectOutcome(
                key, result.host, "", "incomplete", str(exc), exc.code
            )
        except (OSError, ValueError) as exc:
            return ConnectOutcome(
                key, result.host, "", "incomplete", f"{type(exc).__name__}: {exc}",
                "connect_failed",
            )
        if checked is not None:
            if replacement_needs_confirmation(
                checked,
                allow_known_residual_reuse=allow_known_residual_reuse,
                replace_confirmed=replace_confirmed,
                replacement_token=replacement_token,
            ):
                return ConnectOutcome(
                    key,
                    result.host,
                    "",
                    "needs_confirmation",
                    "existing memory access configuration requires confirmation",
                    "replacement_required",
                    confirmation=replacement_confirmation(
                        result.host, result.instance, checked
                    ),
                )
            replacements = checked.items
            checked_token = checked.token
    if http is not None:
        connected = http.connect(
            home,
            result,
            restore_scan=explicit,
            ignored_before=ignored_before_connect if explicit else None,
            replacements=replacements,
            replacement_token=checked_token,
            reapply=explicit,
        )
    else:
        options = {}
        if replacements:
            options["replacements"] = replacements
            options["replacement_token"] = checked_token
        if explicit and result.instance.get("config_root"):
            ref = canonical_instance(result.host, result.instance)
            options["expected_root"] = ref.config_root
            previous = max(
                (i for i in installs
                 if i.state == STATE_DISCONNECTED and covered_instances(i) == (ref,)),
                key=lambda i: i.created_at, default=None,
            )
            if previous:
                options["reconnect_id"] = previous.install_id
        resumable = any(_same_instance(install, result) for install in installs)
        connected = connect(
            home,
            result.host,
            profile=result.instance.get("profile", ""),
            edition=result.instance.get("edition", ""),
            scope=result.instance.get("scope", ""),
            project_root=result.instance.get("project_root", ""),
            hooks=None,
            # New installs use the host default; resumed installs keep their policy.
            capture=(
                DEFAULT_CAPTURE
                if background and not resumable and HOSTS[result.host].fixed_capture is None
                else None
            ),
            confirm=confirm,
            restore_scan=explicit,
            ignored_before=ignored_before_connect if explicit else None,
            **options,
        )
    outcome = ConnectOutcome(
        key,
        result.host,
        connected.install_id,
        "skipped" if background and connected.issue == "worker_stopped" else connected.state,
        connected.message,
        connected.issue,
    )
    dismissed_now = key in _dismissed_keys(home)
    dismissed_during_connect = (
        dismissed_now and key not in ignored_before_connect.dismissed
    )
    if dismissed_now and connected.state == "complete":
        return _disconnect_again(home, outcome, http=http)
    if dismissed_during_connect and connected.state == "partial":
        return _disconnect_again(home, outcome, http=http)
    return outcome


def _dismissed_keys(home: MemoryHome) -> frozenset[str]:
    with _writable_grant_lock(home):
        return frozenset(load_scan_grant(home).dismissed)


def _disconnect_again(
    home: MemoryHome, outcome: ConnectOutcome, *, http: HttpAgentTarget | None = None
) -> ConnectOutcome:
    """Undo a connection the user dismissed while it was being made."""
    from jiuwen_memory_entry.local.install import disconnect

    undone = "the user disconnected this instance while it was being connected"
    failure = ""
    try:
        if http is None:
            disconnect(home, outcome.install_id)
        else:
            http.disconnect(home, outcome.install_id)
    except Exception as exc:  # noqa: BLE001 - reported in the outcome
        failure = f"{type(exc).__name__}: {exc}"
    if failure:
        return replace(
            outcome,
            state="incomplete",
            message=(
                f"{outcome.message}; {undone}, but disconnecting it again failed: "
                + failure
            ),
        )
    return ConnectOutcome(outcome.key, outcome.host, outcome.install_id, "dismissed", undone)


def _waits_for_sync(result: ProbeResult | None) -> bool:
    """Whether a connect result has memory that a later sync will import."""
    if result is None:
        return False
    return bool(result.memory_roots and result.importable)


def _record_outcomes(
    home: MemoryHome,
    results: Sequence[ProbeResult],
    outcomes: Sequence[ConnectOutcome],
    *,
    background: bool,
    offer_sync: bool = True,
) -> list[ConnectOutcome]:
    """Fold the outcomes into the grant's runtime state; the version does not move.

    A connected instance that has memory to import waits for sync authorization.
    In an unattended run every failure counts; three in a row move the instance
    to ``manual`` and reset its count, a success resets it as well.
    """
    outcomes = list(outcomes)
    if background:
        from jiuwen_memory_entry.local._swarm import _check_connection, _WorkerStopped

        try:
            _check_connection(home)
        except _WorkerStopped:
            # Losing the Worker says nothing about the host's health.
            return [
                replace(item, state="skipped") if item.state in FAILED_OUTCOMES else item
                for item in outcomes
            ]
    offered = {instance_key(result.host, result.instance): result for result in results}
    dsh_keys = sorted({
        outcome.key
        for outcome in outcomes
        if outcome.host == "dsh" and outcome.key in offered
    })
    if dsh_keys:
        from jiuwen_memory_entry.local.install import (
            canonical_instance,
            dsh_profile_status,
        )

    with ExitStack() as locks:
        locked_dsh = set()
        unlocked_dsh = set()
        for key in dsh_keys:
            try:
                locks.enter_context(instance_lock(home, key))
            except ConflictError:
                unlocked_dsh.add(key)
                continue
            locked_dsh.add(key)
        with _writable_grant_lock(home):
            grant = load_scan_grant(home)
            pending = list(grant.pending_sync)
            failures = dict(grant.failures)
            manual = list(grant.manual)
            for outcome in outcomes:
                offered_result = offered.get(outcome.key)
                if outcome.host == "dsh":
                    if offered_result is None or outcome.key not in locked_dsh:
                        continue
                    current_dsh = dsh_profile_status(
                        home,
                        canonical_instance("dsh", offered_result.instance),
                        installs=_installs(home),
                    )
                    if outcome.state in {"complete", "partial"}:
                        if (
                            current_dsh.state != "connected"
                            or current_dsh.install_id != outcome.install_id
                        ):
                            continue
                    elif background and outcome.state in FAILED_OUTCOMES:
                        if current_dsh.state in {"connected", "conflict", "cleanup"}:
                            continue
                        if current_dsh.state == "installing":
                            if (
                                not outcome.install_id
                                or current_dsh.install_id != outcome.install_id
                            ):
                                continue
                    else:
                        continue
                if outcome.state in {"complete", "partial"}:
                    failures.pop(outcome.key, None)
                    if offer_sync and outcome.install_id and outcome.install_id not in pending:
                        if _waits_for_sync(offered.get(outcome.key)):
                            pending.append(outcome.install_id)
                # Waiting for the user to confirm a replacement is not a failed attempt.
                elif background and outcome.state in FAILED_OUTCOMES:
                    count = failures.get(outcome.key, 0) + 1
                    if count >= MANUAL_AFTER_FAILURES:
                        failures.pop(outcome.key, None)
                        if outcome.key not in manual:
                            manual.append(outcome.key)
                    else:
                        failures[outcome.key] = count
            updated = replace(
                grant,
                pending_sync=tuple(pending),
                failures=failures,
                manual=tuple(manual),
            )
            if updated != grant:
                save_scan_grant(home, updated)
    if unlocked_dsh:
        note = "scan state could not be saved: another operation is updating this client"
        for index, outcome in enumerate(outcomes):
            if outcome.host != "dsh" or outcome.key not in unlocked_dsh:
                continue
            if outcome.state not in {"complete", "partial", "incomplete", "aborted"}:
                continue
            message = f"{outcome.message}; {note}" if outcome.message else note
            if outcome.state in {"complete", "partial"}:
                outcomes[index] = replace(
                    outcome,
                    state="partial",
                    issue=outcome.issue or SCAN_RUNTIME_SAVE_FAILED,
                    message=message,
                )
            else:
                outcomes[index] = replace(outcome, message=message)
    return outcomes


def connect_results(
    home: MemoryHome,
    results: Sequence[ProbeResult],
    *,
    confirm: Callable[[str], bool] | None = None,
    background: bool = False,
    allow_known_residual_reuse: bool = False,
    selected: bool = False,
    allow_excluded: bool = False,
    http: HttpAgentTarget | None = None,
    check_replacements: bool = False,
    replace_confirmed: bool = False,
    replacement_token: str = "",
    replace_confirm: Callable[[object], bool] | None = None,
) -> list[ConnectOutcome]:
    """Connect scanned instances one by one; one failure never stops the rest.

    Hooks follow each host's defaults (``hooks=None``). The grant, the
    ignored list and the install records are re-read before every instance, so a
    decision the user made while the scan was running wins: without the scan
    grant nothing more is connected, and an unattended run also stops once
    auto-connect is turned off.

    ``allow_excluded`` implements a foreground CLI user's explicit choice to
    retry one of those excluded instances. It still requires the scan grant,
    keeps the exclusion during the attempt, and lifts it only after success.
    """
    if selected and (background or len(results) != 1):
        raise ValueError("one-time connection requires a single explicitly selected instance")
    if allow_excluded and (background or selected):
        raise ValueError("excluded instances may only be chosen explicitly in a foreground scan")
    outcomes: list[ConnectOutcome] = []
    for result in results:
        key = instance_key(result.host, result.instance)
        confirmed = replace_confirmed
        confirmed_token = replacement_token if replace_confirmed else ""
        manual_check = not background and check_replacements
        unconfirmed = manual_check and not confirmed
        if replace_confirm is None:
            unconfirmed = False
        if result.state == "found" and unconfirmed:
            from jiuwen_memory_entry.local.install import (
                HostConfigConflict,
                InstanceRef,
                replacement_check,
            )

            try:
                checked = replacement_check(
                    home,
                    result.host,
                    InstanceRef(result.host, **result.instance),
                    http_url=getattr(http, "url", ""),
                )
            except HostConfigConflict as exc:
                outcomes.append(
                    ConnectOutcome(key, result.host, "", "incomplete", str(exc), exc.code)
                )
                continue
            except (OSError, ValueError) as exc:
                outcomes.append(
                    ConnectOutcome(
                        key, result.host, "", "incomplete",
                        f"{type(exc).__name__}: {exc}", "connect_failed",
                    )
                )
                continue
            if checked is not None:
                confirmed_token = checked.token
                if replacement_needs_confirmation(
                    checked,
                    allow_known_residual_reuse=allow_known_residual_reuse,
                    replace_confirmed=confirmed,
                    replacement_token=confirmed_token,
                ):
                    if not replace_confirm(checked):
                        outcomes.append(
                            ConnectOutcome(key, result.host, "", "skipped",
                                           "replacement was not confirmed")
                        )
                        continue
                    confirmed = True
        try:
            with ExitStack() as locks:
                try:
                    locks.enter_context(instance_lock(home, key))
                except ConflictError as exc:
                    state = "skipped" if background else "incomplete"
                    outcomes.append(ConnectOutcome(key, result.host, "", state, str(exc)))
                    continue
                grant = load_scan_grant(home)
                if not (grant.allowed or selected) or (background and not grant.auto_connect):
                    reason = "scan is not allowed" if not grant.allowed else "auto-connect is off"
                    outcomes.append(ConnectOutcome(key, result.host, "", "skipped", reason))
                    continue
                if background and not result.auto_connect_eligible:
                    outcomes.append(
                        ConnectOutcome(
                            key,
                            result.host,
                            "",
                            "skipped",
                            "installation requires explicit confirmation",
                        )
                    )
                    continue
                installs = _installs(home)
                if allow_excluded and result.state == "found":
                    previous = _blocking_reason(installs, result, grant)[0]
                    if previous == "disconnected" and key not in grant.dismissed:
                        dismiss_instance(home, result.host, result.instance)
                        grant = load_scan_grant(home)
                outcomes.append(
                    _connect_one(
                        home, result, installs, grant, confirm,
                        selected=selected, allow_excluded=allow_excluded,
                        http=http, background=background,
                        allow_known_residual_reuse=allow_known_residual_reuse,
                        check_replacements=check_replacements,
                        replace_confirmed=confirmed,
                        replacement_token=confirmed_token,
                    )
                )
        except Exception as exc:
            outcomes.append(
                ConnectOutcome(key, result.host, "", "incomplete", f"{type(exc).__name__}: {exc}")
            )
    try:
        outcomes = _record_outcomes(
            home, results, outcomes, background=background, offer_sync=http is None
        )
    except Exception as exc:  # noqa: BLE001 - the host connections already succeeded
        note = f"scan state could not be saved: {type(exc).__name__}: {exc}"
        for index, outcome in enumerate(outcomes):
            if outcome.state not in {"complete", "partial", "incomplete", "aborted"}:
                continue
            message = f"{outcome.message}; {note}" if outcome.message else note
            if outcome.state in {"complete", "partial"}:
                outcomes[index] = replace(
                    outcome,
                    state="partial",
                    issue=outcome.issue or SCAN_RUNTIME_SAVE_FAILED,
                    message=message,
                )
            else:
                outcomes[index] = replace(outcome, message=message)
    return outcomes


@contextmanager
def instance_lock(home: MemoryHome, key: str, *, timeout: float = 30):
    """Serialize a Portal operation with CLI and periodic scans of the same instance."""
    home.run_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(key.encode()).hexdigest()
    path = home.run_dir / f"agent-{digest}.lock"
    held = getattr(_held_locks, "instances", None)
    if held is None:
        held = _held_locks.instances = set()
    if path in held:
        yield
        return
    with file_lock(
        path, timeout=timeout, conflict_message="another operation is updating this client"
    ):
        held.add(path)
        try:
            yield
        finally:
            held.remove(path)


def _dismiss(home: MemoryHome, keys: Iterable[str]) -> None:
    """Remember instance keys as ignored; keys already ignored change nothing."""
    normalized = tuple(dict.fromkeys(_canonical_decision_key(key) for key in keys))
    with _writable_grant_lock(home):
        grant = load_scan_grant(home)
        added = tuple(key for key in normalized if key not in grant.dismissed)
        if added:
            save_scan_grant(
                home,
                change_scan_grant(
                    grant,
                    dismissed=(*grant.dismissed, *added),
                    included=tuple(item for item in grant.included if item not in added),
                ),
            )


def dismiss_instance(home: MemoryHome, host: str, instance: dict) -> None:
    """Ignore one instance from now on; only ``scan include`` brings it back."""
    _dismiss(home, (instance_key(host, instance),))


def _cleared_ignore_fields(
    grant: ScanGrant,
    *,
    dismissed_keys: Iterable[str] = (),
    manual_keys: Iterable[str] = (),
    include_keys: Iterable[str] = (),
) -> dict[str, tuple[str, ...]]:
    """State fields after clearing named ignored entries and remembering an include."""
    dismissed = set(dismissed_keys)
    manual = set(manual_keys)
    included = list(grant.included)
    for key in include_keys:
        if key not in included:
            included.append(key)
    return {
        "dismissed": tuple(item for item in grant.dismissed if item not in dismissed),
        "manual": tuple(item for item in grant.manual if item not in manual),
        "included": tuple(included),
    }


def scan_ignore_snapshot(home: MemoryHome) -> ScanIgnoreSnapshot:
    """Dismissed and manual keys before a connect, used to restore only those entries."""
    return ScanIgnoreSnapshot.from_grant(load_scan_grant(home))


def _restore_ignored_state(
    home: MemoryHome,
    keys: Sequence[str],
    ignored_before: ScanIgnoreSnapshot,
) -> None:
    """Clear only ignored entries that existed before the explicit connect.

    One grant lock, one read-modify-write and one save cover every named key.
    """
    ordered = tuple(dict.fromkeys(keys))
    if not ordered:
        return
    with _writable_grant_lock(home):
        grant = load_scan_grant(home)
        clear_dismissed = tuple(
            key for key in ordered if key in ignored_before.dismissed and key in grant.dismissed
        )
        clear_manual = tuple(
            key for key in ordered if key in ignored_before.manual and key in grant.manual
        )
        if not clear_dismissed and not clear_manual:
            return
        cleared = set(clear_dismissed) | set(clear_manual)
        remaining = (set(grant.dismissed) - set(clear_dismissed)) | (
            set(grant.manual) - set(clear_manual)
        )
        include_keys = tuple(
            key for key in ordered if key in cleared and key not in remaining
        )
        save_scan_grant(
            home,
            change_scan_grant(
                grant,
                **_cleared_ignore_fields(
                    grant,
                    dismissed_keys=clear_dismissed,
                    manual_keys=clear_manual,
                    include_keys=include_keys,
                ),
            ),
        )


def include_instance(
    home: MemoryHome, key: str, *, disconnected: bool = False
) -> bool:
    """Make an ignored or disconnected instance eligible again.

    The key is remembered as included, so an install the user disconnected
    earlier does not count as ignoring the instance on the next scan. Besides
    ``dismissed``/``manual`` keys, a key matching exactly one real disconnected
    install record — under the same covered-instance matching scan uses — is
    accepted even before a scan has recorded the dismissal. Ambiguous matches
    are refused even when the key is already ignored or the caller passes
    ``disconnected`` from the explicit reconnect path, so an auto-written
    dismissal cannot bypass manual confirmation. Unknown keys change nothing
    and return ``False``.
    """
    key = _canonical_decision_key(key)
    with instance_lock(home, key):
        with _writable_grant_lock(home):
            grant = load_scan_grant(home)
            ignored = key in grant.dismissed or key in grant.manual
            installs = _installs(home)
            for install in installs:
                if install.swarm_pending and key in _covered_instance_keys(install):
                    return False
            ambiguous, disconnected_ok = _key_disconnect_state(installs, key)
            if ambiguous or (not ignored and not disconnected_ok):
                return False
            included = grant.included if key in grant.included else (*grant.included, key)
            if not ignored and included == grant.included:
                return True
            save_scan_grant(
                home,
                change_scan_grant(
                    grant,
                    **_cleared_ignore_fields(
                        grant,
                        dismissed_keys=(key,),
                        manual_keys=(key,),
                        include_keys=(key,),
                    ),
                ),
            )
            return True


def restore_after_connect(
    home: MemoryHome,
    install: Installation,
    *,
    ignored_before: ScanIgnoreSnapshot,
) -> None:
    """Clear stale ignores for the exact instances an explicit connect covered.

    Only ignored entries present before the connect started are cleared, so an
    ignore added while the connection is being made stays in force. Background
    auto-connect never calls this, and one grant update covers every covered key.
    """
    from jiuwen_memory_entry.local.install import STATE_CONNECTED, covered_instances

    if install.state != STATE_CONNECTED:
        return
    keys = [
        instance_key(ref.kind, asdict(ref))
        for ref in covered_instances(install)
        if ref.config_root
    ]
    _restore_ignored_state(home, keys, ignored_before)


def resolve_pending_sync(home: MemoryHome, install_id: str) -> None:
    """Stop reminding about an install once its sync has been granted."""
    with _writable_grant_lock(home):
        grant = load_scan_grant(home)
        if install_id in grant.pending_sync:
            save_scan_grant(
                home,
                replace(
                    grant,
                    pending_sync=tuple(item for item in grant.pending_sync if item != install_id),
                ),
            )
