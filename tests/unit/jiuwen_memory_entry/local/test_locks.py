"""Cross-platform file locks and private directories (F17 D2 / D5)."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from unittest.mock import Mock

import pytest

if os.name == "nt":
    import winerror

    _TRANSIENT_FILE_OPEN_ERRORS = (
        winerror.ERROR_ACCESS_DENIED,
        winerror.ERROR_SHARING_VIOLATION,
        winerror.ERROR_LOCK_VIOLATION,
        winerror.ERROR_DELETE_PENDING,
    )
else:
    _TRANSIENT_FILE_OPEN_ERRORS = ()

from jiuwen_memory.common.errors import ConflictError, PermissionDeniedError
from jiuwen_memory_entry.local import locks
from jiuwen_memory_entry.local.locks import (
    acquire_file_lock,
    file_lock,
    initialize_private_directory,
    private_directory,
    release_file_lock,
    verify_private_directory,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("function_name", [
    "initialize_private_directory",
    "verify_private_directory",
    "verify_private_file",
])
def test_windows_private_storage_helpers_reject_posix_explicitly(
    tmp_path, monkeypatch, function_name,
):
    monkeypatch.setattr(locks.sys, "platform", "darwin")

    with pytest.raises(
        NotImplementedError,
        match="Windows Local import storage helpers are only supported on Windows",
    ):
        getattr(locks, function_name)(tmp_path / "private")


def _windows_process_sid():
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32con.TOKEN_QUERY,
    )
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def _fake_windows_descriptor(owner, *aces):
    import win32security

    def get_ace(index):
        return aces[index]

    acl = Mock()
    acl.GetAceCount.return_value = len(aces)
    acl.GetAce.side_effect = get_ace
    descriptor = Mock()
    descriptor.GetSecurityDescriptorOwner.return_value = owner
    descriptor.GetSecurityDescriptorControl.return_value = (
        win32security.SE_DACL_PROTECTED, 0,
    )
    descriptor.GetSecurityDescriptorDacl.return_value = acl
    return descriptor


def _run_windows_private_directory(tmp_path, monkeypatch, *descriptors):
    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "private"
    directory.mkdir()
    reads = iter(descriptors)
    writes = 0

    def read_security(*_):
        return next(reads)

    def write_security(*_):
        nonlocal writes
        writes += 1

    monkeypatch.setattr(_windows_ipc.win32security, "GetSecurityInfo", read_security)
    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)

    result = _windows_ipc.private_directory(directory)
    return result, writes


def test_lock_is_exclusive_and_reusable(tmp_path) -> None:
    path = tmp_path / "start.lock"
    descriptor = acquire_file_lock(path, timeout=0.5, conflict_message="busy")
    try:
        assert os.fstat(descriptor).st_size >= 0
    finally:
        release_file_lock(descriptor)
    with file_lock(path, timeout=0.5) as held:
        assert isinstance(held, int)
    # Released after the context manager: a second acquisition succeeds again.
    with file_lock(path, timeout=0.5):
        pass




@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction verification")
def test_windows_private_directory_rejects_directory_junction(tmp_path):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    junction = tmp_path / "locks"
    try:
        _winapi.CreateJunction(str(outside), str(junction))
    except OSError as exc:
        pytest.skip(f"cannot create Windows directory junction: {exc}")
    try:
        with pytest.raises(PermissionDeniedError):
            verify_private_directory(junction)
    finally:
        os.rmdir(junction)


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock holder used by the fixture")
def test_lock_conflict_with_holding_process(tmp_path) -> None:
    path = tmp_path / "start.lock"
    script = (
        "import fcntl, os, sys, time\n"
        f"fd = os.open({str(path)!r}, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('ready', flush=True)\n"
        "sys.stdin.read()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(ConflictError) as caught:
            acquire_file_lock(path, timeout=0.2, conflict_message="service start is busy")
        assert "service start is busy" in str(caught.value)
    finally:
        holder.kill()
        holder.wait(timeout=5)
    descriptor = acquire_file_lock(path, timeout=2.0, conflict_message="busy")
    release_file_lock(descriptor)




@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are the assertion")
def test_private_directory_rejects_other_users_bits(tmp_path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o755)
    os.chmod(loose, 0o755)
    with pytest.raises(PermissionDeniedError):
        private_directory(loose)
    private = private_directory(tmp_path / "private")
    mode = stat.S_IMODE(private.lstat().st_mode)
    assert mode & 0o077 == 0, f"private directory is not private: {oct(mode)}"


@pytest.mark.skipif(os.name != "nt", reason="NTFS DACL repair")
def test_private_directory_hardens_existing_windows_directory(tmp_path) -> None:
    import ntsecuritycon
    import win32security

    directory = tmp_path / "inherited"
    private_directory(directory)
    insecure = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:(A;;GA;;;WD)", 1,
    )
    win32security.SetNamedSecurityInfo(
        str(directory),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION
        | win32security.UNPROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        insecure.GetSecurityDescriptorDacl(),
        None,
    )

    assert private_directory(directory) == directory

    descriptor = win32security.GetNamedSecurityInfo(
        str(directory),
        win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
    )
    owner = descriptor.GetSecurityDescriptorOwner()
    acl = descriptor.GetSecurityDescriptorDacl()
    control, _ = descriptor.GetSecurityDescriptorControl()
    assert control & win32security.SE_DACL_PROTECTED
    assert acl is not None and acl.GetAceCount() > 0
    allowed_flags = (
        win32security.OBJECT_INHERIT_ACE
        | win32security.CONTAINER_INHERIT_ACE
        | win32security.INHERIT_ONLY_ACE
    )
    directory_rights = 0
    object_inherit_rights = 0
    container_inherit_rights = 0
    for index in range(acl.GetAceCount()):
        (ace_type, ace_flags), access_mask, trustee = acl.GetAce(index)
        assert ace_type == win32security.ACCESS_ALLOWED_ACE_TYPE
        assert trustee == owner
        assert not ace_flags & ~allowed_flags
        mapped = win32security.MapGenericMask(
            access_mask,
            (
                ntsecuritycon.FILE_GENERIC_READ,
                ntsecuritycon.FILE_GENERIC_WRITE,
                ntsecuritycon.FILE_GENERIC_EXECUTE,
                ntsecuritycon.FILE_ALL_ACCESS,
            ),
        )
        if not ace_flags & win32security.INHERIT_ONLY_ACE:
            directory_rights |= mapped
        if ace_flags & win32security.OBJECT_INHERIT_ACE:
            object_inherit_rights |= mapped
        if ace_flags & win32security.CONTAINER_INHERIT_ACE:
            container_inherit_rights |= mapped
    required = ntsecuritycon.FILE_ALL_ACCESS
    assert directory_rights & required == required
    assert object_inherit_rights & required == required
    assert container_inherit_rights & required == required


@pytest.mark.skipif(os.name != "nt", reason="Windows owner check")
def test_private_directory_rejects_other_owner_before_dacl_write(tmp_path, monkeypatch):
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "other-owner"
    directory.mkdir()
    current = win32security.ConvertSidToStringSid(_windows_process_sid())
    other = win32security.ConvertStringSidToSid(
        "S-1-1-0" if current != "S-1-1-0" else "S-1-5-18"
    )
    reads = 0
    writes = 0
    descriptor = Mock()
    descriptor.GetSecurityDescriptorOwner.return_value = other

    def read_security(*_):
        nonlocal reads
        reads += 1
        return descriptor

    def write_security(*_):
        nonlocal writes
        writes += 1

    monkeypatch.setattr(_windows_ipc.win32security, "GetSecurityInfo", read_security)
    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)

    with pytest.raises(PermissionDeniedError):
        _windows_ipc.private_directory(directory)

    assert reads == 1
    assert writes == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import permissions")
def test_initialize_private_directory_creates_owner_only_inheritable_acl(tmp_path):
    import win32security

    directory = initialize_private_directory(tmp_path / "data")
    descriptor = win32security.GetNamedSecurityInfo(
        str(directory),
        win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
    )
    owner = _windows_process_sid()
    assert descriptor.GetSecurityDescriptorOwner() == owner
    assert verify_private_directory(directory) == directory


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import permissions")
def test_import_storage_creation_does_not_repair_existing_directory(tmp_path, monkeypatch):
    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "data"
    directory.mkdir()
    write_security = Mock()
    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)
    assert initialize_private_directory(directory) == directory
    with pytest.raises(PermissionDeniedError):
        verify_private_directory(directory)
    write_security.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import directory permissions")
def test_import_storage_check_does_not_repair_existing_directory(tmp_path, monkeypatch):
    import win32con
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "data"
    directory.mkdir()
    foreign_ace = (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, win32security.INHERITED_ACE),
        win32con.GENERIC_ALL,
        win32security.ConvertStringSidToSid("S-1-5-32-545"),
    )
    descriptor = _fake_windows_descriptor(_windows_process_sid(), foreign_ace)
    write_security = Mock()
    monkeypatch.setattr(_windows_ipc.win32security, "GetSecurityInfo", lambda *_: descriptor)
    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)

    with pytest.raises(PermissionDeniedError):
        _windows_ipc.verify_private_directory(directory)
    write_security.assert_not_called()


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import file permissions")
def test_private_database_accepts_sqlite_owner_and_inherited_acl(tmp_path):
    import sqlite3

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = initialize_private_directory(tmp_path / "data")
    database = directory / "local_sync.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE sample (id INTEGER)")
        connection.commit()
        assert _windows_ipc.verify_private_file(database) == database
        assert _windows_ipc.verify_private_file(f"{database}-wal") == f"{database}-wal"
        assert _windows_ipc.verify_private_file(f"{database}-shm") == f"{database}-shm"
    finally:
        connection.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import file permissions")
@pytest.mark.parametrize("administrator_owner", [False, True])
def test_private_database_accepts_only_allowed_owner_with_current_user_acl(
    tmp_path, monkeypatch, administrator_owner,
):
    import ntsecuritycon
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    path = tmp_path / "local_sync.db"
    path.write_bytes(b"ledger")
    owner = _windows_process_sid()
    file_owner = (
        win32security.ConvertStringSidToSid("S-1-5-32-544")
        if administrator_owner else owner
    )
    inherited_ace = (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, win32security.INHERITED_ACE),
        ntsecuritycon.FILE_ALL_ACCESS,
        owner,
    )
    monkeypatch.setattr(
        _windows_ipc.win32security,
        "GetSecurityInfo",
        lambda *_: _fake_windows_descriptor(file_owner, inherited_ace),
    )

    assert _windows_ipc.verify_private_file(path) == path


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import file permissions")
def test_private_database_rejects_other_owner_and_foreign_ace(tmp_path, monkeypatch):
    import ntsecuritycon
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    path = tmp_path / "local_sync.db"
    path.write_bytes(b"ledger")
    owner = _windows_process_sid()
    other = win32security.ConvertStringSidToSid("S-1-1-0")
    foreign_ace = (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, win32security.INHERITED_ACE),
        ntsecuritycon.FILE_ALL_ACCESS,
        other,
    )
    inherit_only_ace = (
        (
            win32security.ACCESS_ALLOWED_ACE_TYPE,
            win32security.INHERITED_ACE | win32security.INHERIT_ONLY_ACE,
        ),
        ntsecuritycon.FILE_ALL_ACCESS,
        owner,
    )
    for descriptor in (
        _fake_windows_descriptor(other, foreign_ace),
        _fake_windows_descriptor(owner, foreign_ace),
        _fake_windows_descriptor(owner, inherit_only_ace),
    ):
        monkeypatch.setattr(
            _windows_ipc.win32security, "GetSecurityInfo", lambda *_, item=descriptor: item,
        )
        with pytest.raises(PermissionDeniedError):
            _windows_ipc.verify_private_file(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import file permissions")
def test_private_file_accepts_normal_disappearance_only_when_optional(tmp_path):
    from jiuwen_memory_entry.portal import _windows_ipc

    missing = tmp_path / "local_sync.db-journal"
    assert _windows_ipc.verify_private_file(missing, optional=True) is None
    with pytest.raises(PermissionDeniedError):
        _windows_ipc.verify_private_file(missing)


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import file permissions")
@pytest.mark.parametrize("error_code", _TRANSIENT_FILE_OPEN_ERRORS)
def test_private_file_retries_transient_open_errors_only_when_optional(
    tmp_path, monkeypatch, error_code,
):
    import pywintypes

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = initialize_private_directory(tmp_path / "data")
    path = directory / "local_sync.db-journal"
    path.write_bytes(b"journal")
    original = _windows_ipc.win32file.CreateFile
    attempts = []
    permanent = False

    def flaky_create(*args, **kwargs):
        attempts.append(1)
        if permanent or len(attempts) <= 2:
            raise pywintypes.error(error_code, "CreateFile", "transient open error")
        return original(*args, **kwargs)

    monkeypatch.setattr(_windows_ipc.win32file, "CreateFile", flaky_create)
    monkeypatch.setattr(_windows_ipc.time, "sleep", lambda _: None)
    assert _windows_ipc.verify_private_file(path, optional=True) == path
    assert len(attempts) == 3

    attempts.clear()
    permanent = True
    with pytest.raises(PermissionDeniedError):
        _windows_ipc.verify_private_file(path, optional=True)
    assert len(attempts) == 5

    attempts.clear()
    with pytest.raises(PermissionDeniedError):
        _windows_ipc.verify_private_file(path)
    assert len(attempts) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows Local import file permissions")
def test_private_file_rejects_dangling_link_even_when_optional(tmp_path):
    from jiuwen_memory_entry.portal import _windows_ipc

    link = tmp_path / "local_sync.db-journal"
    try:
        link.symlink_to(tmp_path / "missing-target")
    except OSError as exc:
        pytest.skip(f"cannot create Windows symlink: {exc}")
    with pytest.raises(PermissionDeniedError):
        _windows_ipc.verify_private_file(link, optional=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows private ACE validation")
@pytest.mark.parametrize("ace_kind", ["read_only", "inherit_only", "object"])
def test_private_directory_repairs_unsupported_private_ace(
    tmp_path, monkeypatch, ace_kind,
):
    import ntsecuritycon
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "unsupported-ace"
    directory.mkdir()
    owner = _windows_process_sid()
    inherit = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    if ace_kind == "read_only":
        insecure_ace = (
            (win32security.ACCESS_ALLOWED_ACE_TYPE, inherit),
            ntsecuritycon.FILE_GENERIC_READ,
            owner,
        )
    elif ace_kind == "inherit_only":
        insecure_ace = (
            (
                win32security.ACCESS_ALLOWED_ACE_TYPE,
                inherit | win32security.INHERIT_ONLY_ACE,
            ),
            ntsecuritycon.FILE_ALL_ACCESS,
            owner,
        )
    else:
        insecure_ace = (
            win32security.ACCESS_ALLOWED_OBJECT_ACE_TYPE,
            inherit,
            0,
            ntsecuritycon.FILE_ALL_ACCESS,
            owner,
        )
    repaired_ace = (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, inherit),
        ntsecuritycon.FILE_ALL_ACCESS,
        owner,
    )
    descriptors = iter((
        _fake_windows_descriptor(owner, insecure_ace),
        _fake_windows_descriptor(owner, repaired_ace),
    ))
    writes = 0

    def read_security(*_):
        return next(descriptors)

    def write_security(*_):
        nonlocal writes
        writes += 1

    monkeypatch.setattr(_windows_ipc.win32security, "GetSecurityInfo", read_security)
    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)

    assert _windows_ipc.private_directory(directory) == directory
    assert writes == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows private ACE validation")
def test_private_directory_accepts_canonicalized_windows_aces(tmp_path, monkeypatch):
    import ntsecuritycon
    import win32con
    import win32security

    owner = _windows_process_sid()
    inherit = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    full_access = ntsecuritycon.FILE_ALL_ACCESS
    canonicalized = _fake_windows_descriptor(
        owner,
        ((win32security.ACCESS_ALLOWED_ACE_TYPE, 0), full_access, owner),
        (
            (
                win32security.ACCESS_ALLOWED_ACE_TYPE,
                inherit | win32security.INHERIT_ONLY_ACE,
            ),
            win32con.GENERIC_ALL,
            owner,
        ),
    )

    result, writes = _run_windows_private_directory(tmp_path, monkeypatch, canonicalized)

    assert result == tmp_path / "private"
    assert writes == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows private ACE validation")
def test_private_directory_merges_complementary_windows_aces(tmp_path, monkeypatch):
    import ntsecuritycon
    import win32security

    owner = _windows_process_sid()
    inherit = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    full_access = ntsecuritycon.FILE_ALL_ACCESS
    read_access = ntsecuritycon.FILE_GENERIC_READ
    remaining_access = full_access & ~read_access
    merged = _fake_windows_descriptor(
        owner,
        ((win32security.ACCESS_ALLOWED_ACE_TYPE, inherit), read_access, owner),
        (
            (win32security.ACCESS_ALLOWED_ACE_TYPE, inherit),
            remaining_access,
            owner,
        ),
    )

    result, writes = _run_windows_private_directory(tmp_path, monkeypatch, merged)

    assert read_access | remaining_access == full_access
    assert result == tmp_path / "private"
    assert writes == 0


@pytest.mark.skipif(os.name != "nt", reason="NTFS DACL canonicalization")
def test_private_directory_accepts_real_multi_ace_windows_dacl(tmp_path, monkeypatch):
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "canonicalized"
    private_directory(directory)
    owner = _windows_process_sid()
    owner_sid = win32security.ConvertSidToStringSid(owner)
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{owner_sid}D:P(A;;FA;;;{owner_sid})(A;OICIIO;GA;;;{owner_sid})",
        1,
    )
    win32security.SetNamedSecurityInfo(
        str(directory),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION
        | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        descriptor.GetSecurityDescriptorDacl(),
        None,
    )
    acl = win32security.GetNamedSecurityInfo(
        str(directory),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION,
    ).GetSecurityDescriptorDacl()
    assert acl is not None and acl.GetAceCount() > 1
    writes = 0

    def write_security(*_):
        nonlocal writes
        writes += 1

    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)

    assert _windows_ipc.private_directory(directory) == directory
    assert writes == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows private ACE validation")
@pytest.mark.parametrize(
    "ace_kind",
    [
        "foreign_trustee",
        "deny",
        "incomplete_child_rights",
        "object_only",
        "container_only",
        "unsupported_flag",
    ],
)
def test_private_directory_repairs_nonprivate_windows_descriptor(
    tmp_path, monkeypatch, ace_kind,
):
    import ntsecuritycon
    import win32security

    owner = _windows_process_sid()
    inherit = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    full_access = ntsecuritycon.FILE_ALL_ACCESS
    owner_access = (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, inherit),
        full_access,
        owner,
    )
    if ace_kind == "foreign_trustee":
        current = win32security.ConvertSidToStringSid(owner)
        foreign = win32security.ConvertStringSidToSid(
            "S-1-1-0" if current != "S-1-1-0" else "S-1-5-18"
        )
        insecure_aces = (
            owner_access,
            ((win32security.ACCESS_ALLOWED_ACE_TYPE, inherit), full_access, foreign),
        )
    elif ace_kind == "deny":
        insecure_aces = (
            owner_access,
            ((win32security.ACCESS_DENIED_ACE_TYPE, inherit), full_access, owner),
        )
    elif ace_kind == "incomplete_child_rights":
        insecure_aces = (
            ((win32security.ACCESS_ALLOWED_ACE_TYPE, 0), full_access, owner),
            (
                (win32security.ACCESS_ALLOWED_ACE_TYPE, inherit),
                ntsecuritycon.FILE_GENERIC_READ,
                owner,
            ),
        )
    elif ace_kind == "object_only":
        insecure_aces = (
            (
                (win32security.ACCESS_ALLOWED_ACE_TYPE, win32security.OBJECT_INHERIT_ACE),
                full_access,
                owner,
            ),
        )
    elif ace_kind == "container_only":
        insecure_aces = (
            (
                (
                    win32security.ACCESS_ALLOWED_ACE_TYPE,
                    win32security.CONTAINER_INHERIT_ACE,
                ),
                full_access,
                owner,
            ),
        )
    else:
        insecure_aces = (
            (
                (
                    win32security.ACCESS_ALLOWED_ACE_TYPE,
                    inherit | win32security.NO_PROPAGATE_INHERIT_ACE,
                ),
                full_access,
                owner,
            ),
        )
    insecure = _fake_windows_descriptor(owner, *insecure_aces)
    repaired = _fake_windows_descriptor(
        owner,
        ((win32security.ACCESS_ALLOWED_ACE_TYPE, inherit), full_access, owner),
    )

    result, writes = _run_windows_private_directory(
        tmp_path, monkeypatch, insecure, repaired,
    )

    assert result == tmp_path / "private"
    assert writes == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows private ACE validation")
def test_private_directory_rechecks_repaired_descriptor(tmp_path, monkeypatch):
    import ntsecuritycon
    import win32security

    from jiuwen_memory_entry.portal import _windows_ipc

    directory = tmp_path / "private"
    directory.mkdir()
    owner = _windows_process_sid()
    inherit = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
    insecure_ace = (
        (win32security.ACCESS_ALLOWED_ACE_TYPE, inherit),
        ntsecuritycon.FILE_GENERIC_READ,
        owner,
    )
    descriptors = iter((
        _fake_windows_descriptor(owner, insecure_ace),
        _fake_windows_descriptor(owner, insecure_ace),
    ))
    writes = 0

    def read_security(*_):
        return next(descriptors)

    def write_security(*_):
        nonlocal writes
        writes += 1

    monkeypatch.setattr(_windows_ipc.win32security, "GetSecurityInfo", read_security)
    monkeypatch.setattr(_windows_ipc.win32security, "SetSecurityInfo", write_security)

    with pytest.raises(PermissionDeniedError):
        _windows_ipc.private_directory(directory)

    assert writes == 1
