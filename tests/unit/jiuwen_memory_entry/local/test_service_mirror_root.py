"""Mirror profile root: a memories directory is already the source root."""

from __future__ import annotations

import pytest

from jiuwen_memory_entry.local.service import _mirror_profile_root

pytestmark = pytest.mark.unit


def test_profile_root_accepts_memories_root(tmp_path):
    memories = tmp_path / "hermes" / "memories"
    memories.mkdir(parents=True)

    root = _mirror_profile_root([str(memories)], "default")

    assert root == str(memories), "a memories root must not be nested under another memories/"


def test_profile_root_matches_named_profile_without_defaulting_to_first(tmp_path):
    home = tmp_path / "hermes"
    default_memories = home / "memories"
    dev_memories = home / "profiles" / "dev" / "memories"
    default_memories.mkdir(parents=True)
    dev_memories.mkdir(parents=True)

    roots = [str(default_memories), str(dev_memories)]
    assert _mirror_profile_root(roots, "dev") == str(dev_memories), (
        "the root matching the profile must win, not the first root"
    )
    assert _mirror_profile_root(roots, "default") == str(default_memories)
