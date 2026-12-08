from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]


def test_optional_import_warning_includes_target_module(caplog) -> None:
    from jiuwen_memory.common._import_support import import_optional

    with caplog.at_level("WARNING"):
        import_optional("simulated_missing_module")
    assert "simulated_missing_module" in caplog.text


def test_relative_optional_import_warning_names_resolved_target(caplog) -> None:
    """相对导入的 warning 要指得出具体实现，否则排障时看不出少了哪个后端。"""
    from jiuwen_memory.common._import_support import import_optional

    with caplog.at_level("WARNING"):
        import_optional(".simulated_missing_impl", package="jiuwen_memory.retrieval.fuser_impl")
    assert "jiuwen_memory.retrieval.fuser_impl.simulated_missing_impl" in caplog.text


def test_entry_side_helper_does_not_reach_into_kernel_internals() -> None:
    """接入侧支撑件不得 import 内核内部包，否则破坏 Access 边界。"""
    path = _REPO / "jiuwen_memory_entry" / "core" / "import_support.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("jiuwen_memory."), node.module
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("jiuwen_memory."), alias.name


def test_fuser_impl_registration_is_import_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    module = importlib.import_module("jiuwen_memory.retrieval.fuser_impl")
    real_import_module = importlib.import_module
    imported_modules: list[str] = []

    def fake_import_module(name: str, package: str | None = None):
        imported_modules.append(name)
        if name == ".rrf_fuser":
            raise ModuleNotFoundError("No module named 'simulated_missing_dependency'")
        return real_import_module(name, package=package)

    monkeypatch.setattr(importlib, "import_module", fake_import_module)
    importlib.reload(module)

    assert imported_modules == [
        ".rrf_fuser",
        ".weighted_rrf_fuser",
        ".score_max_fuser",
        ".bm25_scored_fuser",
    ]
    assert {"weighted_rrf", "score_max", "BM25_scored_fuser"} <= set(module.FuserProducer.known())
