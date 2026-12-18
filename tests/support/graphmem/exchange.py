"""Versioned read/write access to the desensitized GraphMem exchange packet.

The packet format is JSONL with one object per line. This module validates referential
integrity, duplicate IDs, unknown versions, weights and query alignment. It intentionally
has no dependency on the production kernel and never reads labels for retrieval.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1
SCOPE_DIMS = ("org", "space", "user", "agent", "session")
PACKET_FILES = {
    "nodes": "nodes.jsonl",
    "edges": "edges.jsonl",
    "queries": "queries.jsonl",
    "seeds": "seeds.jsonl",
    "candidates": "candidates.jsonl",
    "labels": "labels.jsonl",
}
CONFIG_FILES = ("full.json", "rules.json", "baseline.json")
KNOWN_FILES = set(PACKET_FILES.values()) | set(CONFIG_FILES) | {"manifest.json"}


class ExchangeError(ValueError):
    """Base error for exchange packet validation."""


class ExchangeVersionError(ExchangeError):
    """Unknown manifest version."""


class ExchangeValidationError(ExchangeError):
    """Invalid row, duplicate id, dangling reference, or invalid value."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ExchangeValidationError(reason)


def _finite(value: Any, name: str) -> float:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool), f"{name} must be a number"
    )
    number = float(value)
    _require(math.isfinite(number), f"{name} must be finite")
    return number


def _check_scope(scope: Any, name: str) -> None:
    _require(isinstance(scope, Mapping), f"{name} must be a mapping")
    _require(set(scope) == set(SCOPE_DIMS), f"{name} must contain five scope dimensions")
    for dimension in SCOPE_DIMS:
        _require(isinstance(scope[dimension], str), f"{name}.{dimension} must be a string")


def _unique(rows: Sequence[Mapping[str, Any]], key: str, name: str) -> set[str]:
    values = [row.get(key) for row in rows]
    _require(all(isinstance(value, str) and value for value in values), f"{name}.{key} missing")
    _require(len(set(values)) == len(values), f"duplicate {name} {key}")
    return set(values)


@dataclass
class CandidateItem:
    node: str
    rank: int
    score: float
    strategy: str = ""
    sources: list[str] = field(default_factory=list)
    path: list[str] = field(default_factory=list)

    def to_row(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "rank": self.rank,
            "score": float(self.score),
            "strategy": self.strategy,
            "sources": list(self.sources),
            "path": list(self.path),
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> CandidateItem:
        return cls(
            node=str(row["node"]),
            rank=int(row["rank"]),
            score=float(row["score"]),
            strategy=str(row.get("strategy", "")),
            sources=list(row.get("sources", [])),
            path=list(row.get("path", [])),
        )


@dataclass
class CandidateRow:
    query_id: str
    items: list[CandidateItem] = field(default_factory=list)
    mode: str = ""
    elapsed_ms: float = 0.0
    truncated: bool = False
    fallback: str | None = None

    def to_row(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "mode": self.mode,
            "elapsed_ms": float(self.elapsed_ms),
            "truncated": self.truncated,
            "fallback": self.fallback,
            "items": [item.to_row() for item in self.items],
        }

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> CandidateRow:
        return cls(
            query_id=str(row["query_id"]),
            items=[CandidateItem.from_row(item) for item in row.get("items", [])],
            mode=str(row.get("mode", "")),
            elapsed_ms=float(row.get("elapsed_ms", 0.0)),
            truncated=bool(row.get("truncated", False)),
            fallback=row.get("fallback"),
        )


@dataclass
class ExchangePacket:
    manifest: dict[str, Any] = field(default_factory=dict)
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    queries: list[dict[str, Any]] = field(default_factory=list)
    seeds: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    labels: list[dict[str, Any]] = field(default_factory=list)
    configs: dict[str, dict[str, Any]] = field(default_factory=dict)

    # -- conversion ---------------------------------------------------------
    def candidate_rows(self) -> list[CandidateRow]:
        return [CandidateRow.from_row(row) for row in self.candidates]

    def candidate_items(self, query_id: str) -> list[CandidateItem]:
        rows = {row.query_id: row for row in self.candidate_rows()}
        _require(query_id in rows, f"candidate row missing for query {query_id}")
        return rows[query_id].items

    # -- validation ---------------------------------------------------------
    def validate(self, *, include_labels: bool = True) -> None:
        manifest = self.manifest
        _require(isinstance(manifest, Mapping), "manifest must be a mapping")
        if manifest.get("version") != FORMAT_VERSION:
            raise ExchangeVersionError("unknown manifest version")
        _require(
            isinstance(manifest.get("sha256"), Mapping), "manifest.sha256 must be a mapping"
        )

        keys = _unique(self.nodes, "key", "nodes")
        for node in self.nodes:
            _require(node.get("kind") in {"source", "memory", "entity", "event", "summary"},
                     "unknown node kind")
            _check_scope(node.get("scope"), "node.scope")
            for ref in node.get("sources", []):
                _require(ref in keys, f"node {node.get('key')} unknown source {ref}")
            for ref in node.get("entities", []):
                _require(ref in keys, f"node {node.get('key')} unknown entity {ref}")
            _require(
                isinstance(node.get("revision"), int) and node["revision"] >= 1,
                "node revision must be a positive integer",
            )
            _require(isinstance(node.get("text", ""), str), "node text must be a string")

        _unique(self.edges, "id", "edges")
        for edge in self.edges:
            for ref in (edge.get("src"), edge.get("dst"), *edge.get("evidence", [])):
                _require(ref in keys, f"edge {edge.get('id')} dangling endpoint {ref}")
            _require(_finite(edge.get("weight"), "edge weight") > 0, "edge weight must be positive")
            confidence = _finite(edge.get("confidence", 1.0), "edge confidence")
            _require(0.0 <= confidence <= 1.0, "edge confidence must be in [0, 1]")
            _require(edge.get("status") in {"active", "deleted", "tombstone", "superseded"},
                     "unknown edge status")
            _require(edge.get("direction") in {"forward", "backward", "bidirectional"},
                     "unknown edge direction")

        queries = _unique(self.queries, "query_id", "queries")
        for query in self.queries:
            _require(isinstance(query.get("text"), str), "query text must be a string")
        for seed in self.seeds:
            _require(seed.get("query_id") in queries, "seed references unknown query")
            _require(seed.get("node") in keys, "seed references unknown node")
            _finite(seed.get("score", 0.0), "seed score")
            _require(isinstance(seed.get("rank"), int), "seed rank must be an integer")

        rows = self.candidate_rows()
        _require(
            _unique([row.to_row() for row in rows], "query_id", "candidates") == queries,
            "missing or unknown candidate query",
        )
        for row in rows:
            seen: set[str] = set()
            for rank, item in enumerate(row.items, 1):
                _require(item.rank == rank, "candidate ranks must be sequential")
                _require(item.node not in seen, f"duplicate candidate node {item.node}")
                seen.add(item.node)
                _require(item.node in keys, f"unknown candidate node {item.node}")
                for ref in (*item.sources, *item.path):
                    _require(ref in keys, f"unknown candidate reference {ref}")
                _finite(item.score, "candidate score")
        if include_labels:
            labels = _unique(self.labels, "query_id", "labels")
            _require(labels <= queries, "label references unknown query")
            for label in self.labels:
                _require(
                    set(label.get("must_include", [])) <= keys,
                    "label must_include references unknown node",
                )
                _require(
                    set(label.get("exclude", [])) <= keys, "label exclude references unknown node"
                )


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ExchangeValidationError(f"{path.name}:{line_number} invalid JSON") from exc
        _require(isinstance(row, dict), f"{path.name}:{line_number} must be a JSON object")
        rows.append(row)
    return rows


def write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n"
                for row in rows)
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_packet(
    directory: str | Path,
    *,
    verify_manifest: bool = True,
    include_labels: bool = False,
) -> ExchangePacket:
    """Load and validate a packet. Labels are only read when explicitly requested."""

    root = Path(directory)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if verify_manifest and manifest:
        if manifest.get("version") != FORMAT_VERSION:
            raise ExchangeVersionError("unknown manifest version")
        for name, expected in manifest.get("sha256", {}).items():
            _require(Path(name).name == name, "manifest file name must not contain a path")
            target = root / name
            _require(target.exists(), f"manifest file missing: {name}")
            _require(_digest(target) == expected, f"manifest digest mismatch: {name}")
    packet = ExchangePacket(
        manifest=manifest,
        nodes=read_jsonl(root / PACKET_FILES["nodes"]),
        edges=read_jsonl(root / PACKET_FILES["edges"]),
        queries=read_jsonl(root / PACKET_FILES["queries"]),
        seeds=read_jsonl(root / PACKET_FILES["seeds"]),
        candidates=read_jsonl(root / PACKET_FILES["candidates"]),
        labels=read_jsonl(root / PACKET_FILES["labels"]) if include_labels else [],
        configs={
            name: json.loads((root / name).read_text())
            for name in CONFIG_FILES if (root / name).exists()
        },
    )
    packet.validate(include_labels=include_labels)
    return packet


def write_packet(
    directory: str | Path,
    packet: ExchangePacket,
    *,
    include_labels: bool = True,
    update_manifest: bool = True,
) -> dict[str, Any]:
    """Write a packet deterministically and refresh manifest digests when requested."""

    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    packet.validate(include_labels=include_labels)
    for name, key in PACKET_FILES.items():
        if key == PACKET_FILES["labels"] and not include_labels:
            continue
        rows = getattr(packet, key.removesuffix(".jsonl"))
        if key == PACKET_FILES["candidates"]:
            rows = [CandidateRow.from_row(row).to_row() for row in rows]
        write_jsonl(root / key, rows)
    for name, payload in packet.configs.items():
        _require(name in CONFIG_FILES, f"unknown config file {name}")
        (root / name).write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    manifest = deepcopy(packet.manifest)
    if not manifest:
        manifest = {"version": FORMAT_VERSION}
    manifest["version"] = FORMAT_VERSION
    if update_manifest:
        hashes = dict(manifest.get("sha256", {}))
        for name in (*PACKET_FILES.values(), *CONFIG_FILES):
            target = root / name
            if target.exists():
                hashes[name] = _digest(target)
        manifest["sha256"] = hashes
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n"
    )
    return manifest


def align_candidates(
    query_ids: Sequence[str], candidates: Sequence[CandidateRow]
) -> dict[str, CandidateRow]:
    """Align by query_id; missing/unknown questions are errors, never silently dropped."""

    wanted = list(dict.fromkeys(query_ids))
    rows: dict[str, CandidateRow] = {}
    for row in candidates:
        _require(row.query_id not in rows, f"duplicate candidate query {row.query_id}")
        rows[row.query_id] = row
    missing = [query_id for query_id in wanted if query_id not in rows]
    extra = [query_id for query_id in rows if query_id not in set(wanted)]
    _require(not missing, "missing candidate rows: " + ", ".join(missing))
    _require(not extra, "unknown candidate queries: " + ", ".join(extra))
    return {query_id: rows[query_id] for query_id in wanted}


def scoring_by_query(packet: ExchangePacket) -> dict[str, dict[str, Any]]:
    """Return labels only for the judge; retrieval code must not call this."""

    _require(bool(packet.labels), "packet has no labels")
    return {row["query_id"]: row for row in packet.labels}


__all__ = [
    "CandidateItem", "CandidateRow", "ExchangeError", "ExchangePacket",
    "ExchangeValidationError", "ExchangeVersionError", "FORMAT_VERSION", "align_candidates",
    "load_packet", "read_jsonl", "scoring_by_query", "write_jsonl", "write_packet",
]
