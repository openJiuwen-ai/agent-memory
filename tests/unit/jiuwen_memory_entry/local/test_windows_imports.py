"""Windows import smoke tests for modules that load the shared Portal IPC layer."""

import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.skipif(os.name != "nt", reason="Windows pywin32 modules")
def test_cli_and_shared_portal_modules_import():
    script = "\n".join(
        (
            "import jiuwen_memory_entry.local.cli",
            "import jiuwen_memory_entry.local.http_agents",
            "import jiuwen_memory_entry.portal.shared",
        )
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
