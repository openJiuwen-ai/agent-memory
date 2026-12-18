"""Generate full and single-feature profiles for regression tests."""

import json
from collections.abc import Iterator
from copy import deepcopy

from tests.support.graphmem import ROOT

GROUPS = ("build", "seeds", "edges", "expand", "evidence")


def profiles() -> Iterator[tuple[str, dict]]:
    full = json.loads((ROOT / "full.json").read_text())
    yield "baseline", json.loads((ROOT / "baseline.json").read_text())
    yield "full", full
    yield "rules", json.loads((ROOT / "rules.json").read_text())
    for group in GROUPS:
        for key in full[group]:
            variant = deepcopy(full)
            variant[group][key] = False
            yield f"without.{group}.{key}", variant
    for name, active in {
        "direct": (),
        "source": ("source",),
        "rules": ("rules", "time_bonus"),
        "bfs": ("bfs",),
        "ppr": ("ppr",),
        "tree": ("rollup", "down"),
    }.items():
        variant = deepcopy(full)
        variant["seed_policy"] = "fixed"
        variant["expand"] = {k: k in active for k in full["expand"]}
        yield f"fixed.{name}", variant
    for order in ("tree_first", "graph_first"):
        variant = deepcopy(full)
        variant["tree_order"] = order
        yield order, variant
    additive = deepcopy(full)
    additive["rules"] = {"score_mode": "additive"}
    yield "rules.additive", additive
