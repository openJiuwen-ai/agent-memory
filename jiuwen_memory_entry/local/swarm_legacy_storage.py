# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Migrate the personal Swarm 0.2.2 HTTP library before the first Local request."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

from jiuwen_memory_entry.local._swarm_inventory import (
    EXPERIENCE_META,
    PORTAL_DB,
    check_revocations,
    inspect_legacy,
    read_db,
    swarm_settings,
)
from jiuwen_memory_entry.local._swarm_merge import (
    DATABASES,
    SHADOW,
    checkpoint,
    digest,
    merge_auxiliary,
    snapshot,
    verify_rows,
)
from jiuwen_memory_entry.local.discovery import (
    _SWARM_OWNER,
    ServiceUnavailable,
    is_dedicated_swarm_home,
)
from jiuwen_memory_entry.local.home import MemoryHome, _write_private
from jiuwen_memory_entry.local.locks import file_lock

logger = logging.getLogger(__name__)
_PORTAL_ARCHIVE = {
    PORTAL_DB: "data/swarm-legacy-portal/portal-config.db",
    "memory/.shadow/portal-config.model-key": "data/swarm-legacy-portal/portal-config.model-key",
}
_LAYOUT = {
    ("markdown_store", "default"): "",
    ("kv_store", "default"): "content.sqlite3",
    ("audit", "default"): "audit.sqlite3",
    ("shadow_index", "default"): SHADOW,
}


def _directory(path: Path) -> bool:
    try:
        info = path.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise ServiceUnavailable(f"Expected a Swarm directory at {path}")
    return True


def resolve_legacy_swarm_root(home: MemoryHome) -> Path | None:
    """Only derive the two known personal paths, never follow a custom library link."""
    root = home.root.resolve()
    if root.parts[-2:] != ("memory", "agent-memory"):
        return None
    workspace = root.parent.parent
    if workspace == workspace.parent:
        return None
    profile = workspace / "profile" / "agent" / "memory" / "managed-http"
    flat = workspace / "agent" / "memory" / "managed-http"
    candidates = set()
    for path in (profile, flat):
        resolved = path.resolve()
        # Swarm creates an agent junction pointing to profile/agent on Windows.
        if resolved != path and not (path == flat and resolved == profile):
            if _directory(path) or path.is_symlink():
                raise ServiceUnavailable("Swarm legacy storage cannot redirect outside its layout")
            continue
        if _directory(path):
            candidates.add(resolved)
    if len(candidates) > 1:
        raise ServiceUnavailable("Multiple Swarm HTTP libraries found; select the original library")
    return next(iter(candidates), None)


def _check_tree(root: Path) -> None:
    """Reject symlinks, junctions, special files and hard links before opening SQLite."""
    directories = [root]
    while directories:
        with os.scandir(directories.pop()) as entries:
            for entry in entries:
                # DirEntry.stat reports st_nlink=0 for ordinary files on Windows.
                info = os.stat(entry.path, follow_symlinks=False)
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ServiceUnavailable("Unsafe reparse point in Swarm memory storage")
                if stat.S_ISDIR(info.st_mode):
                    directories.append(Path(entry.path))
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ServiceUnavailable("Unsafe file in Swarm memory storage")


def _storage_paths(home: MemoryHome, binding: dict) -> dict[tuple[str, str], Path]:
    root = Path(binding["root"])
    paths = {key: root / relative for key, relative in _LAYOUT.items()}
    if binding.get("keep_local_kv"):
        kv = home.data_dir / "kv.db"
        if kv.resolve() != kv or not kv.is_file():
            raise ServiceUnavailable("Bound Local space database is missing or redirected")
        paths["kv_store", "default"] = kv
    return paths


def _binding_file(home: MemoryHome) -> Path:
    return home.root / "swarm-legacy.json"


def _read_metadata(path: Path, home: MemoryHome, label: str) -> dict:
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise ServiceUnavailable(f"Missing or unsafe Swarm {label}")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ServiceUnavailable(f"Cannot read Swarm {label}") from exc
    if not isinstance(data, dict) or data.get("home") != home.canonical:
        raise ServiceUnavailable(f"Invalid Swarm {label} or mismatched home")
    return data


def _valid_snapshot(name) -> bool:
    return isinstance(name, str) and re.fullmatch(r"before-[A-Za-z0-9_-]+", name) is not None


def _valid_identity(identity, *, session=False) -> bool:
    fields = ("org", "space", "user", "agent") + (("session",) if session else ())
    return isinstance(identity, dict) and all(isinstance(identity.get(k), str) for k in fields)


def _valid_manifest(files, *, allow_missing=False) -> bool:
    if not isinstance(files, dict):
        return False
    for name, value in files.items():
        if not name or "\x00" in name or ".." in Path(name).parts:
            return False
        if Path(name).anchor or Path(name).as_posix() != name:
            return False
        if allow_missing and value is None:
            continue
        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
            return False
    return True


def _read_receipt(home: MemoryHome) -> dict:
    receipt = _read_metadata(_binding_file(home), home, "storage receipt")
    binding = receipt.get("binding")
    required = receipt.get("required")
    if not isinstance(binding, dict) or not isinstance(binding.get("root"), str):
        raise ServiceUnavailable("Invalid binding in Swarm storage receipt")
    if (
        binding.get("type") != "swarm_managed_http"
        or binding.get("layout_version") != 1
        or not _valid_identity(binding.get("owner"))
    ):
        raise ServiceUnavailable("Invalid owner or layout in Swarm storage receipt")
    if not isinstance(required, list) or not all(isinstance(key, str) for key in required):
        raise ServiceUnavailable("Invalid required databases in Swarm storage receipt")
    if not _valid_manifest(receipt.get("documents")) or not _valid_snapshot(
        receipt.get("snapshot")
    ):
        raise ServiceUnavailable("Invalid backup in Swarm storage receipt")
    return receipt


def bound_paths(home: MemoryHome, settings: dict) -> dict[tuple[str, str], Path]:
    """Validate persisted paths against a separately recorded, verified source."""
    binding = settings.get("local", {}).get("legacy_storage")
    if binding is None:
        return {}
    root = resolve_legacy_swarm_root(home)
    if root is None:
        raise ServiceUnavailable("Bound Swarm HTTP library is missing")
    receipt = _read_receipt(home)
    if (
        not isinstance(binding, dict)
        or receipt["binding"] != binding
        or binding.get("root") != str(root)
    ):
        raise ServiceUnavailable("Swarm HTTP library binding changed")
    paths = _storage_paths(home, binding)
    for (kind, name), path in paths.items():
        key = "root" if kind == "markdown_store" else "db_path"
        spec = settings["memory_api"].get(kind, {}).get(name, {})
        target = "local" if kind == "markdown_store" else "sqlite"
        if spec.get("target") != target or spec.get("params", {}).get(key) != str(path):
            raise ServiceUnavailable(f"Swarm HTTP storage mismatch: {kind}.{name}")
        if kind == "kv_store" and spec["params"].get("fixed_path") is not True:
            raise ServiceUnavailable("Swarm HTTP content database must be fixed")
    for relative in receipt["required"]:
        if (
            relative not in (*DATABASES, PORTAL_DB)
            or not (root / relative).is_file()
            or (root / relative).resolve() != root / relative
        ):
            raise ServiceUnavailable("A bound Swarm HTTP database is missing")
    return paths


def _standard_layout(home: MemoryHome, settings: dict) -> bool:
    api = settings["memory_api"]
    for kind, filename in (
        ("shadow_index", "shadow.db"),
        ("kv_store", "kv.db"),
        ("audit", "audit.db"),
    ):
        spec = api.get(kind, {}).get("default", {})
        if not isinstance(spec, dict) or spec.get("target") != "sqlite":
            return False
        path = Path(spec.get("params", {}).get("db_path", ""))
        if path.resolve() != home.data_dir / filename:
            return False
    watchdog = (api.get("watchdog") or {}).get("default")
    return (
        api["markdown_store"]["default"].get("target") == "local"
        and api.get("globals", {}).get("write_document") is True
        and api.get("globals", {}).get("watch_document") is True
        and isinstance(watchdog, dict)
        and watchdog.get("target") == "watchdog"
    )


def _local_layout(home, settings):
    """Drop the previous in-place binding without restoring old model or token settings."""
    api = settings["memory_api"]
    settings["local"].pop("legacy_storage", None)
    api["markdown_store"]["default"]["params"]["root"] = str(home.root / "documents")
    for kind, filename in (
        ("shadow_index", "shadow.db"),
        ("audit", "audit.db"),
        ("kv_store", "kv.db"),
    ):
        api[kind]["default"]["params"]["db_path"] = str(home.data_dir / filename)
    api["kv_store"]["default"]["params"]["fixed_path"] = True


def _destination(home, owner, settings):
    from jiuwen_memory_entry.local.hosts.registry import HOSTS
    from jiuwen_memory_entry.local.install import (
        canonical_instance,
        select_install,
        step_install_id,
    )

    config = swarm_settings(home.root.parent.parent)
    org = settings["local"].get("org", "local")
    if org != owner["org"]:
        raise ServiceUnavailable("Different Swarm organizations cannot share a library")
    install = select_install(home, "jiuwenswarm")
    if install is None:
        # The first Worker starts before connect(). Reserve its stable ID using the
        # ordinary installation step. connect() will issue credentials for this ID.
        if config.get("managed") is not True:
            raise ServiceUnavailable("Swarm migration requires a managed installation")
        install = step_install_id(
            home,
            "jiuwenswarm",
            org=org,
            project=config.get("project"),
            capture=None,
            instance=canonical_instance("jiuwenswarm", HOSTS["jiuwenswarm"].instance()),
        )
    if (
        install.actor.org != org
        or not install.actor.user
        or install.actor != HOSTS["jiuwenswarm"].install_actor(install.install_id, org)
    ):
        raise ServiceUnavailable("Invalid destination Swarm identity")
    if (
        not install.project
        or install.state not in ("connected", "installing")
        or install.swarm_pending
    ):
        raise ServiceUnavailable("Invalid destination Swarm installation")
    return replace(install.actor, space=install.project)


def _files(root):
    _check_tree(root)
    return {
        path.relative_to(root).as_posix(): digest(path)
        for path in root.rglob("*")
        if path.is_file() and path != root / ".memory-writer.lock"
    }


def _allowed_source(name, documents):
    return (
        name in DATABASES
        or name in _PORTAL_ARCHIVE
        or name in documents
        or name == "pending-revocations.sqlite3"
        or re.fullmatch(r"memory/[.]shadow/memory-dreaming[.]db[.][a-f0-9]{16}[.]writer", name)
    )


def _validate_files(root, documents):
    files = _files(root)
    if PORTAL_DB not in files and files.keys() & _PORTAL_ARCHIVE.keys():
        raise ServiceUnavailable("Missing Swarm Portal configuration database")
    if any(not _allowed_source(name, documents) for name in files):
        raise ServiceUnavailable("Unrecognized file in Swarm library; keeping source intact")
    return files


def _previous_snapshot(home, root):
    """Only retire an earlier automatic snapshot when its contents are still in the source."""
    if not _binding_file(home).exists():
        return None
    receipt = _read_receipt(home)
    name = receipt["snapshot"]
    if receipt["binding"]["root"] != str(root):
        raise ServiceUnavailable("Invalid historical Swarm backup receipt")
    backup = home.data_dir / "swarm-backups" / name / "managed-http"
    if not backup.is_dir():
        return None
    if backup.resolve() != backup:
        raise ServiceUnavailable("Redirected Swarm backup")
    files = _files(backup)
    for path, expected in files.items():
        if path in receipt["documents"]:
            if (
                expected != receipt["documents"][path]
                or not (root / path).is_file()
                or (backup / path).read_bytes() not in (root / path).read_bytes()
            ):
                return None
        elif path in _PORTAL_ARCHIVE or path == EXPERIENCE_META:
            if digest(root / path) != expected:
                return None
        elif path in DATABASES and (root / path).is_file():
            table, fields = (
                ("memory_unit", "unit_id,unit_json")
                if path == SHADOW
                else (("audit_events", "*") if path == "audit.sqlite3" else ("kv", "*"))
            )
            with read_db(root / path) as db:
                db.execute("ATTACH DATABASE ? AS backup", ((backup / path).as_uri() + "?mode=ro",))
                if db.execute(
                    f"SELECT {fields} FROM backup.{table} EXCEPT "
                    f"SELECT {fields} FROM main.{table} LIMIT 1"
                ).fetchone():
                    return None
        else:
            return None
    return {"name": name, "files": files}


def _archive_portal(root, build, home, source, before):
    # Local uses its own service.yaml overlay. The old credentials are bound to
    # the original database path, so retain a private, inactive copy for recovery.
    for relative, name in _PORTAL_ARCHIVE.items():
        if relative not in source:
            continue
        before[name] = digest(home.root / name)
        if before[name] not in (None, source[relative]):
            raise ServiceUnavailable("Conflicting Swarm Portal archive")
        path = build / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(root / relative, path)
        path.chmod(0o600)
        if digest(path) != source[relative]:
            raise ServiceUnavailable("Incomplete Swarm Portal archive")


def _new_stage(home, root, inventory, target):
    from jiuwen_memory.api import merge_swarm_documents

    stage = home.data_dir / "swarm-upgrade"
    if stage.resolve() != stage:
        raise ServiceUnavailable("Redirected Swarm staging directory")
    if stage.exists():
        raise ServiceUnavailable("Unexpected Swarm migration staging directory")
    for relative in (*DATABASES, PORTAL_DB, "pending-revocations.sqlite3"):
        checkpoint(root / relative)
    previous = _previous_snapshot(home, root)
    source_files = _validate_files(root, inventory.documents)
    destinations = [*DATABASES.values(), *("documents/" + name for name in inventory.documents)]
    for name in DATABASES.values():
        checkpoint(home.root / name)
    before = {name: digest(home.root / name) for name in destinations}
    with tempfile.TemporaryDirectory(dir=home.data_dir, prefix=".swarm-build-") as temporary:
        build = Path(temporary)
        (build / "data").mkdir()
        (build / "documents").mkdir()
        for name in destinations:
            if before[name] is None:
                continue
            if name in DATABASES.values():
                snapshot(home.root / name, build / name)
            else:
                (build / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(home.root / name, build / name)
        count = merge_swarm_documents(
            root, build / "data/shadow.db", inventory.documents, inventory.owner, target
        )
        if inventory.indexed and count != inventory.indexed:
            raise ServiceUnavailable("Swarm migration unit count changed")
        merge_auxiliary(root, build, inventory.owner, target)
        _archive_portal(root, build, home, source_files, before)
        for name in DATABASES.values():
            checkpoint(build / name)
        after = {name: digest(build / name) for name in before if (build / name).is_file()}
        if _files(root) != source_files:
            raise ServiceUnavailable("Historical library changed during migration")
        record = {
            "home": home.canonical,
            "root": str(root),
            "source": source_files,
            "owner": inventory.owner,
            "target": asdict(target),
            "count": count,
            "previous": previous,
            "before": before,
            "after": after,
            "config": digest(home.service_config),
            "state": "prepared",
        }
        _write_private(build / "plan.json", json.dumps(record))
        build.rename(stage)
    return record


def _valid_destination(name, source):
    if name in DATABASES.values():
        return True
    if name in _PORTAL_ARCHIVE.values():
        return any(key in source and value == name for key, value in _PORTAL_ARCHIVE.items())
    return (
        name.startswith("documents/")
        and (name.endswith(".md") or name == "documents/" + EXPERIENCE_META)
        and name.removeprefix("documents/") in source
    )


def _read_plan(home, stage):
    if not _directory(stage):
        return None
    _check_tree(stage)
    # Cleanup removes plan.json last. A crash before rmdir can leave only the directory.
    if not any(stage.iterdir()):
        try:
            stage.rmdir()
        except OSError as exc:
            raise ServiceUnavailable("Cannot remove empty Swarm upgrade directory") from exc
        return None
    record = _read_metadata(stage / "plan.json", home, "upgrade plan")
    if record.get("state") not in ("prepared", "published", "verified"):
        raise ServiceUnavailable("Invalid Swarm upgrade plan state")
    root = record.get("root")
    if not isinstance(root, str) or not root or "\x00" in root:
        raise ServiceUnavailable("Invalid Swarm upgrade plan root")
    if not _valid_identity(record.get("owner")) or not _valid_identity(
        record.get("target"), session=True
    ):
        raise ServiceUnavailable("Invalid Swarm upgrade plan identity")
    if (
        type(record.get("count")) is not int
        or record["count"] < 0
        or not isinstance(record.get("config"), str)
    ):
        raise ServiceUnavailable("Invalid Swarm upgrade plan metadata")
    if (
        not _valid_manifest(record.get("source"))
        or not _valid_manifest(record.get("before"), allow_missing=True)
        or not _valid_manifest(record.get("after"))
    ):
        raise ServiceUnavailable("Invalid Swarm upgrade plan files")
    required = {DATABASES[SHADOW]}
    for name in record["source"]:
        if name in DATABASES:
            required.add(DATABASES[name])
        elif name in _PORTAL_ARCHIVE:
            required.add(_PORTAL_ARCHIVE[name])
        elif name.endswith(".md") or name == EXPERIENCE_META:
            required.add("documents/" + name)
    if not required <= record["after"].keys() <= record["before"].keys():
        raise ServiceUnavailable("Incomplete Swarm upgrade plan")
    for name in record["after"]:
        if (
            not _valid_destination(name, record["source"])
            or (stage / name).resolve() != stage / name
        ):
            raise ServiceUnavailable("Unexpected Swarm upgrade plan destination")
    previous = record.get("previous")
    if previous is not None:
        if (
            not isinstance(previous, dict)
            or not _valid_snapshot(previous.get("name"))
            or not _valid_manifest(previous.get("files"))
        ):
            raise ServiceUnavailable("Invalid backup in Swarm upgrade plan")
    return record


def _publish(home, stage, record):
    from jiuwen_memory_entry.local._swarm import _validate_storage
    from jiuwen_memory_entry.local.install import _settings_lock, _write_settings

    with _settings_lock(home):
        settings = yaml.safe_load(home.service_config.read_bytes())
        normalized = not settings["local"].get("legacy_storage") and _standard_layout(
            home, settings
        )
        if not normalized and digest(home.service_config) != record["config"]:
            raise ServiceUnavailable("Swarm configuration changed during migration")
        fixed = settings["memory_api"]["kv_store"]["default"]["params"].get("fixed_path")
        _local_layout(home, settings)
        _validate_storage(home, settings)
        for name, expected in record["after"].items():
            path = home.root / name
            if not _valid_destination(name, record["source"]):
                raise ServiceUnavailable("Unexpected Swarm migration destination")
            if path.resolve() != path or not path.is_relative_to(home.root) or ".." in path.parts:
                raise ServiceUnavailable("Unsafe Swarm migration destination")
            if digest(stage / name) != expected:
                raise ServiceUnavailable("Invalid Swarm migration manifest")
            if name in DATABASES.values():
                checkpoint(path)
            current = digest(path)
            if current == expected:
                continue
            if current != record["before"][name]:
                raise ServiceUnavailable("Local memory changed during migration")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                tmp = Path(temp.name)
            try:
                shutil.copyfile(stage / name, tmp)
                if digest(tmp) != expected:
                    raise ServiceUnavailable("Incomplete Swarm database copy")
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        if not normalized or fixed is not True:
            _write_settings(home, settings)
        record["state"] = "published"
        _write_private(stage / "plan.json", json.dumps(record))


def _remove_checked(root, expected):
    # Never recursively remove a path from configuration or a receipt. On retry a
    # subset is normal, but a new file or any changed bytes must stop deletion.
    if not root.exists():
        return
    if root.resolve() != root:
        raise ServiceUnavailable("Redirected Swarm cleanup directory")
    actual = _files(root)
    if any(expected.get(key) != value for key, value in actual.items()):
        raise ServiceUnavailable("Swarm cleanup found changed files")
    for key in actual:
        if digest(root / key) != expected[key]:
            raise ServiceUnavailable("Swarm file changed during cleanup")
        (root / key).unlink()
    (root / ".memory-writer.lock").unlink(missing_ok=True)
    for folder in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        folder.rmdir()
    root.rmdir()


def _verify_destination(home, stage, record):
    if "data/shadow.db" not in record["after"]:
        raise ServiceUnavailable("Missing expected Local index")
    for name, expected in record["after"].items():
        if digest(stage / name) != expected or (
            name not in DATABASES.values() and digest(home.root / name) != expected
        ):
            raise ServiceUnavailable("Swarm migration changed before cleanup")
    verify_rows(stage, home.root)


def _cleanup(home, root, stage, record):
    retired = root.with_name(".managed-http-migrated")
    if root.exists():
        if (
            resolve_legacy_swarm_root(home) != root
            or _files(root) != record["source"]
            or retired.exists()
        ):
            raise ServiceUnavailable("The original Swarm library changed before retirement")
        root.rename(retired)
    _remove_checked(retired, record["source"])
    previous = record.get("previous")
    if previous:
        if not _valid_snapshot(previous["name"]):
            raise ServiceUnavailable("Invalid snapshot cleanup path")
        _remove_checked(
            home.data_dir / "swarm-backups" / previous["name"] / "managed-http", previous["files"]
        )
    _binding_file(home).unlink(missing_ok=True)
    (home.run_dir / "swarm-merge-required.json").unlink(missing_ok=True)
    _write_private(
        home.root / "swarm-migration.json",
        json.dumps(
            {
                "state": "complete",
                "source_version": "0.2.2",
                "units": record["count"],
                "target": record["target"],
                "home": home.canonical,
            }
        ),
    )
    # Remove only this transaction's staging files. Keep the plan until last.
    for key in record["after"]:
        path = stage / key
        if path.resolve() != path or not path.is_relative_to(stage) or ".." in path.parts:
            raise ServiceUnavailable("Invalid staging file")
        path.unlink(missing_ok=True)
    for folder in sorted((p for p in stage.rglob("*") if p.is_dir()), reverse=True):
        folder.rmdir()
    (stage / "plan.json").unlink()
    stage.rmdir()
    logger.info("Swarm migration complete: %d historical document units", record["count"])


@dataclass
class _Migration:
    home: MemoryHome
    root: Path
    stage: Path
    record: dict
    target: object
    locks: ExitStack
    done: bool = False

    def commit(self, service):
        if self.done:
            return
        from jiuwen_memory_entry.local._swarm import _validate_storage
        from jiuwen_memory_entry.local.install import _settings

        settings = _settings(self.home)
        _validate_storage(self.home, settings)
        if (
            not _standard_layout(self.home, settings)
            or settings["local"].get("legacy_storage")
            or _destination(self.home, self.record["owner"], settings) != self.target
        ):
            raise ServiceUnavailable("Swarm migration destination changed")
        result = service.ensure_space_membership(self.target.org, self.target.space, self.target)
        if result.get("state") != "complete" or result.get("space") != self.target.space:
            raise ServiceUnavailable("Failed to provision Swarm space")
        _verify_destination(self.home, self.stage, self.record)
        check_revocations(self.root)
        if _files(self.root) != self.record["source"]:
            raise ServiceUnavailable("Swarm library changed before verification")
        self.record["state"] = "verified"
        _write_private(self.stage / "plan.json", json.dumps(self.record))
        self.locks.close()  # Windows cannot remove an open writer lock.
        _cleanup(self.home, self.root, self.stage, self.record)
        self.done = True


@contextmanager
def storage_session(home: MemoryHome, generation: str):
    """Run only under the dedicated Worker's server lock, before opening Local stores."""
    from jiuwen_memory_entry.local._swarm import _read, _validate_storage
    from jiuwen_memory_entry.local.install import _settings, _settings_lock

    if not generation or not is_dedicated_swarm_home(home):
        yield None
        return
    if _read(home, _SWARM_OWNER).get("home") != home.canonical:
        raise ServiceUnavailable("Invalid Swarm storage owner")
    with _settings_lock(home):
        settings = _settings(home)
        _validate_storage(home, settings)
    stage = home.data_dir / "swarm-upgrade"
    if stage.resolve() != stage:
        raise ServiceUnavailable("Redirected Swarm staging directory")
    record = _read_plan(home, stage)
    root = resolve_legacy_swarm_root(home)
    if record and record["state"] == "verified":
        workspace = home.root.parent.parent
        old = Path(record["root"])
        if (
            old
            not in (
                workspace / "profile/agent/memory/managed-http",
                workspace / "agent/memory/managed-http",
            )
            or old.resolve() != old
        ):
            raise ServiceUnavailable("Invalid Swarm cleanup location")
        if root is not None and root != old:
            raise ServiceUnavailable("Swarm library changed before cleanup")
        if old.exists() or old.with_name(".managed-http-migrated").exists():
            if settings["local"].get("legacy_storage") or not _standard_layout(home, settings):
                raise ServiceUnavailable("Unexpected destination after migration")
            _verify_destination(home, stage, record)
        _cleanup(home, old, stage, record)
        yield None
        return
    if root is None:
        if record or _binding_file(home).exists():
            raise ServiceUnavailable("Previously detected Swarm memory is unavailable")
        yield None
        return
    binding = settings["local"].get("legacy_storage")
    if not binding and not _standard_layout(home, settings):
        if record or _binding_file(home).exists():
            raise ServiceUnavailable("Cannot redirect storage during a Swarm upgrade")
        yield None
        return
    _check_tree(root)
    if _directory(home.root / "documents"):
        _check_tree(home.root / "documents")
    with ExitStack() as locks:
        locks.enter_context(
            file_lock(root / ".memory-writer.lock", conflict_message="Swarm HTTP library in use")
        )
        inventory = inspect_legacy(root, home.root.parent.parent)
        if inventory is None:
            if record or binding or _binding_file(home).exists():
                raise ServiceUnavailable("Historical Swarm library is empty")
            yield None
            return
        if binding and binding["owner"] != inventory.owner:
            raise ServiceUnavailable("Swarm HTTP owner changed since the upgrade")
        target = _destination(home, inventory.owner, settings)
        if record is None:
            record = _new_stage(home, root, inventory, target)
        if (
            record["root"] != str(root)
            or record["target"] != asdict(target)
            or record["owner"] != inventory.owner
        ):
            raise ServiceUnavailable("Swarm migration location or identity changed")
        if record["source"] != _files(root):
            raise ServiceUnavailable("Swarm migration inputs changed")
        if record["state"] == "prepared":
            _publish(home, stage, record)
        yield _Migration(home, root, stage, record, target, locks)
