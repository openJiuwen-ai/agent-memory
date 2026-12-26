# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Refresh managed host integrations when a Local or HTTP service restarts."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from time import monotonic

from jiuwen_memory_entry.local.hosts import skill as skill_module
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    BridgeCheckError,
    _entry_from_record,
    _entry_record,
    _host_install,
    _load_install,
    _settings_lock,
    _write_record,
    covered_instances,
    host_directory_matches,
    install_instance_ref,
    lock_instances,
    recorded_bridge,
)
from jiuwen_memory_entry.local.mcp_check import (
    VERIFIED,
    check_bridge,
    expected_contract_digest,
)
from jiuwen_memory_entry.local.scan import _installs

logger = logging.getLogger(__name__)
REFRESH_BUDGET_SECONDS = 120


@dataclass(frozen=True)
class HostRefreshResult:
    install_id: str
    host: str
    status: str
    reason: str = ""


def _mcp_contracts(install) -> list[str]:
    return [
        str(entry["value"].get("contract_digest") or "")
        for entry in install.entries
        if entry.get("layer") == "mcp" and isinstance(entry.get("value"), dict)
    ]


def _probe_required(install, expected_digest: str, desired_skill: str) -> bool:
    contracts = _mcp_contracts(install)
    skills = [
        str(entry.get("raw") or "")
        for entry in install.entries
        if entry.get("layer") == "skill"
    ]
    return (
        install.mcp_check != VERIFIED
        or not contracts
        or any(digest != expected_digest for digest in contracts)
        or not skills
        or any(digest != desired_skill for digest in skills)
    )


def _save_record(
    home,
    install,
    *,
    skill_digest: str,
    contract_digest: str,
) -> bool:
    entries = []
    for record in install.entries:
        updated = record
        layer = record.get("layer")
        if layer == "skill" and skill_digest:
            entry = _entry_from_record(record)
            value = entry.value
            if isinstance(value, dict):
                value = {**value, "digest": skill_digest}
            updated = _entry_record(replace(entry, raw=skill_digest, value=value))
        elif layer == "mcp" and contract_digest and isinstance(record.get("value"), dict):
            updated = {
                **record,
                "value": {**record["value"], "contract_digest": contract_digest},
            }
        entries.append(updated)
    changed = entries != install.entries or install.mcp_check != VERIFIED
    if changed:
        with _settings_lock(home):
            _write_record(home, replace(install, entries=entries, mcp_check=VERIFIED))
    return changed


def _mark_bridge_failure(home, install, code: str) -> None:
    if install.mcp_check == code:
        return
    with _settings_lock(home):
        _write_record(home, replace(install, mcp_check=code))


def _refresh_hook(home, install, known_ids: frozenset[str]) -> tuple[str, str]:
    spec = HOSTS.get(install.host)
    if not install.hooks or spec is None or spec.hook_refresher is None:
        return "unchanged", ""
    return spec.hook_refresher(install, _host_install(home, install), known_ids)


def _refresh_one(
    home, initial, known_ids: frozenset[str], http_url: str,
) -> HostRefreshResult:
    spec = HOSTS.get(initial.host)
    if spec is None or spec.skill_writer is None:
        return HostRefreshResult(initial.install_id, initial.host, "skipped")
    if not any(record.get("layer") == "skill" for record in initial.entries):
        return HostRefreshResult(initial.install_id, initial.host, "skipped")
    if not host_directory_matches(install_instance_ref(initial)):
        return HostRefreshResult(
            initial.install_id, initial.host, "skipped", "host directory changed",
        )

    desired_skill = skill_module.current_source_digest()
    contract_digest = ""
    failure = ""
    try:
        managed = recorded_bridge(home, initial, http_url=http_url)
        expected = expected_contract_digest(managed)
        probe = _probe_required(initial, expected, desired_skill)
        if probe:
            contract_digest = check_bridge(managed, home.run_dir)
    except BridgeCheckError as exc:
        failure = exc.code

    updated = False
    problems: list[str] = []
    with lock_instances(home, covered_instances(initial)):
        install = _load_install(home, initial.install_id)
        if (
            install is None
            or install.state != STATE_CONNECTED
            or install.instance != initial.instance
        ):
            return HostRefreshResult(initial.install_id, initial.host, "skipped")
        if not host_directory_matches(install_instance_ref(install)):
            return HostRefreshResult(
                install.install_id, install.host, "skipped", "host directory changed",
            )
        if not failure and contract_digest:
            try:
                recorded_bridge(home, install, http_url=http_url)
            except BridgeCheckError as exc:
                failure = exc.code

        if failure:
            _mark_bridge_failure(home, install, failure)
        else:
            result = spec.skill_writer().refresh(
                _host_install(home, install, http_url=http_url), known_install_ids=known_ids,
            )
            if result.status == "updated":
                updated = True
            elif result.status == "blocked":
                problems.append(result.reason)
            if (result.digest or contract_digest) and _save_record(
                home, install, skill_digest=result.digest, contract_digest=contract_digest,
            ):
                updated = True

        hook_status, hook_reason = _refresh_hook(home, install, known_ids)
        if hook_status == "updated":
            updated = True
        elif hook_status == "blocked":
            problems.append(hook_reason)

    if failure:
        return HostRefreshResult(
            install.install_id, install.host, "failed", ", ".join((failure, *problems)),
        )
    if problems:
        return HostRefreshResult(
            install.install_id, install.host, "blocked", ", ".join(dict.fromkeys(problems)),
        )
    return HostRefreshResult(
        install.install_id, install.host, "updated" if updated else "unchanged",
    )


def refresh_installed_hosts(home, *, http_url: str = "") -> list[HostRefreshResult]:
    """Refresh connected installations owned by this service without changing config."""
    records = _installs(home)
    known_ids = frozenset(install.install_id for install in records)
    deadline = monotonic() + REFRESH_BUDGET_SECONDS
    results = []
    for install in records:
        if install.state != STATE_CONNECTED:
            continue
        if monotonic() >= deadline:
            results.append(HostRefreshResult(
                install.install_id, install.host, "unchecked", "refresh budget exhausted",
            ))
            continue
        try:
            result = _refresh_one(home, install, known_ids, http_url)
        except Exception as exc:  # noqa: BLE001 - one host must not block the others
            logger.warning(
                "Could not refresh managed host for %s (%s)",
                install.host, type(exc).__name__,
            )
            result = HostRefreshResult(install.install_id, install.host, "failed")
        if result.status in {"blocked", "failed", "unchecked"} or (
            result.status == "skipped" and result.reason
        ):
            logger.warning(
                "Managed host was not refreshed for %s: %s",
                result.host, result.reason or result.status,
            )
        elif result.status == "updated":
            logger.info("Refreshed managed host for %s", result.host)
        results.append(result)
    return results
