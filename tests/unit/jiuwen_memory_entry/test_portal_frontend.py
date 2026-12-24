from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from jiuwen_memory_entry.http_server.human_view import _PASSKEY_JS

ROOT = Path(__file__).resolve().parents[3]
PAGE = ROOT / "jiuwen_memory_entry" / "portal" / "index.html"
SCRIPT = Path(__file__).with_name("portal_frontend_test.cjs")


@pytest.mark.unit
def test_portal_frontend_keeps_drafts_and_uses_fresh_detail(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Portal frontend regression")

    export = tmp_path / "with-source.md"
    result = subprocess.run(
        [node, str(SCRIPT), str(PAGE), str(export)],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr

    # An unclosed fence in the superseded record must not absorb the next record.
    html = MarkdownIt().render(export.read_text(encoding="utf-8"))
    assert "<pre><code" in html
    before, separator, after = html.partition("<hr")
    assert separator and "</code></pre>" in before
    assert "<strong>有效</strong>" in after and "<p>650" in after


@pytest.mark.unit
def test_video_upload_cancel_stops_preparation() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Portal frontend regression")
    result = subprocess.run(
        [node, str(SCRIPT.with_name("video_frontend_test.cjs")), str(PAGE.with_name("video.js"))],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.unit
def test_video_scrubbing_uses_time_mapping_and_bounded_lazy_cache() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Portal frontend regression")
    result = subprocess.run(
        [
            node,
            str(SCRIPT.with_name("video_preview_test.cjs")),
            str(PAGE.with_name("video-preview.js")),
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.unit
def test_video_tag_save_uses_one_batch_and_retries_only_unfinished_records():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Portal frontend regression")
    result = subprocess.run(
        [node, str(SCRIPT.with_name("video_tags_test.cjs")), str(PAGE.with_name("video.js"))],
        capture_output=True, check=False, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.unit
def test_shared_passkey_script_encodes_enrollment_and_assertion() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Passkey frontend regression")

    result = subprocess.run(
        [node, str(SCRIPT.with_name("human_view_frontend_test.cjs"))],
        input=_PASSKEY_JS,
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
