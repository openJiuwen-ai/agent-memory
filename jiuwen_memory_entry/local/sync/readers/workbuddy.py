"""WorkBuddy local facts, user profiles and project memory logs."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from functools import partial
from pathlib import Path

from jiuwen_memory_entry.local.hosts.workbuddy import PERSONAL_DIR, detect_workbuddy
from jiuwen_memory_entry.local.sync.access import (
    MAX_READ_BYTES,
    MAX_SESSION_BYTES,
    AccessDenied,
    SourceAccess,
)
from jiuwen_memory_entry.local.sync.model import (
    ImportItem,
    ImportKind,
    ItemId,
    RangeKey,
    ScanResult,
    SourceFile,
)
from jiuwen_memory_entry.local.sync.readers import (
    _source,
    finish_scan,
    markdown_items,
    older_than,
    scan_markdown,
)
from jiuwen_memory_entry.local.sync.readers.sessions import session_items

_EXCLUDED = {"soul.md", "identity.md", "agents.md", "bootstrap.md"}
_CACHE_SUFFIXES = ("_memory.md", "_memery.md")
_TEMPLATE = {
    "# USER.md - About Your Human",
    "_Learn about the person you're helping. Update this as you go._",
    "_(What do they care about? What projects are they working on? What annoys them? "
    "What makes them laugh? Build this over time.)_",
    "The more you know, the better you can help. But remember - you're learning about "
    "a person, not building a dossier. Respect the difference.",
    "---",
}
_FIELD = re.compile(
    r"^- \*\*(Name|Occupation|What to call them|Pronouns|City|Notes):\*\*\s*(.*)$"
)
_LIST_INTRO = re.compile(
    r"\A(?:[ \t]*\n|#{1,6}[ \t][^\n]*\n)*"
    r"(?:用户(?:明确)?要求记住的|以下是|以下为)?(?:用户)?(?:长期记忆|偏好|个人偏好)"
    r"(?:[（(][^\n）)]*[）)])?[：:][ \t]*\n(?=\s*- )"
)


def _user_profile(text: str) -> str:
    """Keep filled fields and free text in both generations of the USER.md template."""
    text = re.sub(r"\A---[ \t]*\n.*?\n---[ \t]*(?:\n|$)", "", text.lstrip(), flags=re.S)
    lines = []
    for line in text.splitlines():
        if line.strip() in _TEMPLATE:
            continue
        field = _FIELD.fullmatch(line.strip())
        if field:
            value = field[2].replace("_(optional)_", "").strip()
            if not value:
                continue
            line = f"- {field[1]}: {value}"
        lines.append(line)
    return "\n".join(lines)


class _InvalidProfileArchive(ValueError):
    """The visible profile block cannot be safely separated from the archive."""


def _prepare(
    path: Path, kind: str, text: str, *, personal_scan: ScanResult | None = None,
) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # The archive repeats its content with account identifiers in an HTML comment.
    # Never fall back to importing the raw archive, even if the comment is truncated.
    if (
        path.name.lower().endswith(_CACHE_SUFFIXES)
        or text.lstrip().startswith("# User Memory Profile")
        or "<!-- RAW_JSON_START" in text
    ):
        if kind != "profile":
            return ""
        visible = re.split(r"<!--\s*RAW_JSON_START", text, maxsplit=1)[0]
        heading = re.search(r"^## Memory Block[ \t]*$", visible, re.M)
        if not heading or "RAW_JSON_START" in visible:
            raise _InvalidProfileArchive("unrecognized WorkBuddy profile archive")
        block = visible[heading.end():].rstrip()
        return block.removesuffix("\n---").strip()
    if path.name.lower() == "user.md":
        if personal_scan is not None:
            # Compare the original whole file, including template fields, before splitting.
            root = path.parent.parent
            collection = path.relative_to(root).as_posix()
            digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
            personal_scan.legacy_profile_digests[str(root), collection] = digest
        return _user_profile(text)
    if path.name.lower() == "memory.md":
        # A label introducing a list is not a standalone memory. Keep ordinary prose.
        return _LIST_INTRO.sub("", text, count=1)
    return text


def _personal_accounts(root: Path, access: SourceAccess | None) -> dict[str, Path]:
    # Inspect immediate personal directories only, never arbitrary account data.
    children = access.iterdir(root) if access else root.glob("user-*-personal")
    accounts: dict[str, Path] = {}
    for child in children:
        match = PERSONAL_DIR.fullmatch(child.name)
        if match and child.is_dir() and child.resolve() == child.absolute():
            accounts[match[1]] = child
    return accounts


def _project_memory(path: Path) -> bool:
    return path.name == "memory" and path.parent.name in {".workbuddy", ".codebuddy"}


def _personal_user_file(root: Path, path: Path) -> bool:
    if path.name != "USER.md" or _project_memory(root):
        return False
    return path.parent.parent == root and PERSONAL_DIR.fullmatch(path.parent.name) is not None


def _nested_project(path: Path, directory: Path) -> bool:
    """Project files require a separate grant even below a user log directory."""
    for parent in path.parents:
        if parent == directory:
            break
        if _project_memory(parent):
            return True
    return False


def _files(
    root: Path, *, access: SourceAccess | None = None, result: ScanResult | None = None,
) -> Iterator[tuple[Path, ImportKind]]:
    """Classify files before opening them, so log-only grants cannot read profiles."""
    uid = None
    ambiguous = False
    if _project_memory(root):
        directories = (root,)
    else:
        try:
            accounts = _personal_accounts(root, access)
        except OSError:
            if result is None or access is None:
                raise
            # Unknown account ownership makes fallback to the device cache unsafe.
            result.skipped.append((str(root), "WorkBuddy account directory unreadable"))
            for kind in access.grant.types:
                result.complete[RangeKey(str(root), kind)] = False
            return
        ambiguous = len(accounts) > 1
        if ambiguous:
            if result is not None and access and access.grant.types & {"fact", "profile"}:
                result.skipped.append((str(root), "multiple WorkBuddy accounts; select one root"))
                for kind in access.grant.types & {"fact", "profile"}:
                    result.complete[RangeKey(str(root), kind)] = False
        else:
            uid, user_dir = next(iter(accounts.items()), (None, root))
            for filename, kind in (("MEMORY.md", "fact"), ("USER.md", "profile")):
                path = user_dir / filename
                yield path if path.is_file() else root / filename, kind
        directories = (root / ".workbuddy" / "memory", root / "memory", root / "memories")
    for directory in directories:
        if not directory.is_dir():
            continue
        if directory != root and access and directory in access.roots:
            continue
        for path in sorted(directory.rglob("*.md")):
            name = path.name.lower()
            if name in _EXCLUDED or _nested_project(path, directory):
                continue
            if name == "memory.md":
                yield path, "fact"
            elif name.endswith(_CACHE_SUFFIXES):
                if ambiguous or (uid and name.rsplit("_", 1)[0] != uid.lower()):
                    continue
                yield path, "profile"
            elif name == "user.md":
                yield path, "profile"
            else:
                yield path, "daily_log"


def _log_date(path: Path, kind: str) -> datetime | None:
    match = re.search(r"\d{4}-\d{2}-\d{2}", path.stem)
    if kind != "daily_log" or not match:
        return None
    try:
        return datetime.fromisoformat(match[0])
    except ValueError:
        # Keep the log text without assigning a date for invalid calendar days.
        return None


def _session_lines(stream, access: SourceAccess, path: Path) -> Iterator[str]:
    size = 0
    for line in iter(partial(stream.readline, MAX_READ_BYTES + 1), b""):
        size += len(line)
        if len(line) > MAX_READ_BYTES or size > MAX_SESSION_BYTES:
            access.truncated.append(str(path))
            raise AccessDenied("conversation exceeds its read budget")
        yield line.decode("utf-8", errors="replace").lstrip("\ufeff")


def _scan_sessions(access, root, *, result, types, since, limit):
    """Read WorkBuddy project conversations under the authorized root."""
    kind = "session_turn" if "session_turn" in types else "trajectory"
    key = RangeKey(str(root), kind)
    for path in sorted((root / "projects").rglob("*.jsonl")):
        result.complete.setdefault(key, True)
        if limit is not None and len(result.items) >= limit:
            result.complete[key] = False
            break
        try:
            if older_than(path.stat().st_mtime, since):
                result.complete[key] = False
                continue
            with access.open_binary(path, kind=kind) as stream:
                items = list(session_items(
                    _session_lines(stream, access, path), "workbuddy",
                    path.relative_to(root).as_posix(), str(root), types,
                ))
        except AccessDenied:
            result.complete[key] = False
            continue
        except OSError:
            result.complete[key] = False
            result.skipped.append((str(path), "session file unreadable"))
            continue
        if limit is not None and len(items) > limit - len(result.items):
            result.complete[key] = False
            items = items[:limit - len(result.items)]
        result.items.extend(items)


class WorkBuddyReader:
    """Read WorkBuddy files by authorized source type and relative path."""

    host = "workbuddy"

    @staticmethod
    def default_root() -> Path | None:
        layout = detect_workbuddy()
        return layout.home if layout else None

    @staticmethod
    def discover(root: Path, *, sessions: bool) -> list[SourceFile]:
        return [
            _source(path, kind)
            for path, kind in _files(root)
            if path.is_file() and path.stat().st_size
        ]

    def read(
        self, source: SourceFile, *, since: datetime | None = None
    ) -> Iterable[ImportItem]:
        path, kind = source.path, source.kind_hint
        try:
            return markdown_items(
                path, path.parent, host=self.host, kind=kind,
                occurred_at=_log_date(path, kind), prepare=partial(_prepare, path, kind),
            )
        except _InvalidProfileArchive:
            return []

    def scan(
        self, access: SourceAccess, *, types: set[str] | frozenset[str],
        since: datetime | None, limit: int | None,
    ) -> ScanResult:
        result = ScanResult()
        for root in access.roots:
            if types & {"session_turn", "trajectory"}:
                _scan_sessions(
                    access, root, result=result, types=types, since=since, limit=limit,
                )
            for path, kind in _files(root, access=access, result=result):
                if kind not in types or not path.is_file():
                    continue
                key = RangeKey(str(root), kind)
                result.complete.setdefault(key, True)
                try:
                    if older_than(path.stat().st_mtime, since):
                        result.complete[key] = False
                        continue
                    if limit is not None and len(result.items) >= limit:
                        result.complete[key] = False
                        continue
                    prepare = partial(_prepare, path, kind)
                    if _personal_user_file(root, path):
                        # An unverified move must not be mistaken for a mirror deletion.
                        result.retained_items.add((str(root), ItemId("profile", "USER.md", "file")))
                        prepare = partial(_prepare, path, kind, personal_scan=result)
                    items = scan_markdown(
                        access, path, result=result, host=self.host, kind=kind,
                        source_root=root, collection=path.relative_to(root).as_posix(),
                        occurred_at=_log_date(path, kind), prepare=prepare,
                    )
                except _InvalidProfileArchive as exc:
                    result.complete[key] = False
                    result.skipped.append((str(path), str(exc)))
                    continue
                except AccessDenied:
                    result.complete[key] = False
                    continue
                except OSError:
                    result.complete[key] = False
                    result.skipped.append((str(path), f"{kind} file unreadable"))
                    continue
                for item in items:
                    if limit is not None and len(result.items) >= limit:
                        result.complete[key] = False
                        break
                    result.items.append(item)
        return finish_scan(access, result)
