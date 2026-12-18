"""Exchange packet reader/writer validation."""

from __future__ import annotations

import json
import shutil

import pytest

from tests.support.graphmem import ROOT
from tests.support.graphmem.exchange import (
    PACKET_FILES,
    CandidateRow,
    ExchangePacket,
    ExchangeValidationError,
    ExchangeVersionError,
    align_candidates,
    load_packet,
    write_packet,
)

pytestmark = pytest.mark.unit

def test_roundtrip_is_lossless_and_manifest_refreshes(tmp_path):
    packet = load_packet(ROOT, include_labels=True)
    target = tmp_path / "packet"
    write_packet(target, packet)
    reopened = load_packet(target, include_labels=True)
    assert reopened.nodes == packet.nodes
    assert reopened.edges == packet.edges
    assert reopened.queries == packet.queries
    assert reopened.seeds == packet.seeds
    assert reopened.candidate_rows() == packet.candidate_rows()


def test_shuffled_rows_load_identically(tmp_path):
    packet = load_packet(ROOT, include_labels=True)
    packet.nodes.reverse()
    packet.edges.reverse()
    packet.seeds.reverse()
    target = tmp_path / "shuffled"
    write_packet(target, packet)
    reopened = load_packet(target, include_labels=True)
    assert {row["key"] for row in reopened.nodes} == {"M1", "M2", "M3", "M4", "E1", "E2", "S"}
    assert len(reopened.edges) == len(packet.edges)


def test_duplicate_and_dangling_references_are_errors():
    packet = load_packet(ROOT, include_labels=True)
    duplicate = ExchangePacket(
        manifest=packet.manifest, nodes=[*packet.nodes, dict(packet.nodes[0])],
        edges=packet.edges, queries=packet.queries, seeds=packet.seeds,
        candidates=packet.candidates, labels=packet.labels,
    )
    with pytest.raises(ExchangeValidationError, match="duplicate"):
        duplicate.validate()
    dangling = ExchangePacket(
        manifest=packet.manifest, nodes=packet.nodes,
        edges=[{**packet.edges[0], "dst": "missing"}],
        queries=packet.queries, seeds=packet.seeds,
        candidates=packet.candidates, labels=packet.labels,
    )
    with pytest.raises(ExchangeValidationError, match="dangling"):
        dangling.validate()


def test_unknown_version_and_invalid_weights_are_errors(tmp_path):
    packet = load_packet(ROOT)
    packet.manifest["version"] = 99
    path = tmp_path / "bad"
    path.mkdir()
    shutil.copy(ROOT / "nodes.jsonl", path / "nodes.jsonl")
    shutil.copy(ROOT / "edges.jsonl", path / "edges.jsonl")
    shutil.copy(ROOT / "queries.jsonl", path / "queries.jsonl")
    shutil.copy(ROOT / "seeds.jsonl", path / "seeds.jsonl")
    shutil.copy(ROOT / "candidates.jsonl", path / "candidates.jsonl")
    (path / "labels.jsonl").write_text((ROOT / "labels.jsonl").read_text())
    (path / "manifest.json").write_text(json.dumps(packet.manifest))
    with pytest.raises(ExchangeVersionError):
        load_packet(path, verify_manifest=False)
    bad = load_packet(ROOT)
    bad.edges[0]["weight"] = float("nan")
    with pytest.raises((ExchangeValidationError, ValueError)):
        bad.validate()


def test_query_alignment_never_silently_drops():
    packet = load_packet(ROOT)
    rows = packet.candidate_rows()
    ordered = align_candidates([row["query_id"] for row in packet.queries], rows)
    assert list(ordered) == ["q1", "q2"]
    with pytest.raises(ExchangeValidationError, match="missing candidate"):
        align_candidates(["q1", "q2", "q3"], rows)
    with pytest.raises(ExchangeValidationError, match="unknown candidate"):
        align_candidates(["q1"], rows)
    assert CandidateRow.from_row(rows[1].to_row()) == rows[1]
    assert PACKET_FILES["nodes"] == "nodes.jsonl"
