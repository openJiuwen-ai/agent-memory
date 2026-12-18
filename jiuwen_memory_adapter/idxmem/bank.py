# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scope-local IdxMem records on a Jiuwen KV port. No independent database."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, replace
from hashlib import sha256
from itertools import combinations
from typing import Protocol

import numpy as np
from idxmem import (
    Edge,
    EmbeddingModel,
    IndexConfig,
    LanguageModel,
    Node,
    RefreshResult,
    SearchConfig,
    SearchResult,
    TokenCounter,
    Turn,
)
from idxmem.graph import LocalGraph
from idxmem.hierarchy import facet_layer, hierarchical_search
from idxmem.index import (
    SessionLinker,
    build_tree,
    parse_description,
    parse_tagged,
    tag_request,
    unit_vectors,
)
from idxmem.retrieval import dense_search
from idxmem.storage import load_node, wire

from jiuwen_memory.api import ConflictError, NotFoundError, Scope, ValidationError

_PREFIX = "/idxmem/v1/"
_HEAD = _PREFIX + "head"


class KVPort(Protocol):
    supports_atomic_batch: bool

    def get(self, scope: Scope, key: str) -> bytes:
        ...

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        ...

    def compare_and_swap_many(
        self,
        writes: list[tuple[Scope, str, bytes | None, bytes]],
    ) -> bool:
        ...


def _key(kind: str, *ids: str) -> str:
    return _PREFIX + kind + "/" + sha256(wire(ids).encode()).hexdigest()


def _encode(value: object) -> bytes:
    return wire(value).encode()


def _node(value: dict) -> Node:
    return load_node({k: wire(v) if isinstance(v, (dict, list)) else v for k, v in value.items()})


def _directions(pairs: dict, limit: int) -> list[Edge]:
    groups = defaultdict(list)
    for edges in pairs.values():
        for edge in edges:
            groups[edge.source, edge.relation].append(edge)
            groups[edge.target, edge.relation].append(
                replace(edge, source=edge.target, target=edge.source)
            )
    selected = []
    for key in sorted(groups):
        ranked = sorted(groups[key], key=lambda edge: (-edge.weight, edge.target))
        selected.extend(ranked[:limit])
    return selected


class Bank:
    """A head CAS serializes writers. Readers retry if the head changed during loading."""

    def __init__(
        self,
        kv: KVPort,
        scope: Scope,
        *,
        embedder: EmbeddingModel,
        writer: LanguageModel,
        counter: TokenCounter,
        index: IndexConfig,
        reader: LanguageModel,
    ) -> None:
        if not getattr(kv, "supports_atomic_batch", False):
            raise ValidationError("IdxMem requires atomic KV batches")
        self.kv, self.scope = kv, replace(scope)
        self.embedder, self.writer, self.counter, self.reader = embedder, writer, counter, reader
        self.index = index
        settings = asdict(index)
        del settings["workers"]
        self.signature = sha256(
            _encode(
                [
                    settings,
                    embedder.identity,
                    writer.identity,
                    counter.identity,
                ]
            )
        ).hexdigest()
        self.version: bytes | None = None
        self.entries: dict[str, dict] = {}
        self.trees: dict[str, dict] = {}
        self.pairs: dict[tuple[str, str], list[Edge]] = {}
        self.facets: dict[str, tuple] = {}
        self.head = self._empty_head()
        self.sync()

    def _empty_head(self) -> dict:
        return {
            "signature": self.signature,
            "revision": 0,
            "ids": [],
            "sessions": {},
            "roots": {},
            "dimension": 0,
        }

    def _get(self, key: str) -> bytes | None:
        try:
            return self.kv.get(self.scope, key)
        except NotFoundError:
            return None

    def sync(self) -> None:
        for _ in range(4):
            raw = self._get(_HEAD)
            if raw == self.version:
                return
            if raw is None:
                # The host removed this scope's index. Discard every cached projection.
                self.entries.clear()
                self.trees.clear()
                self.pairs.clear()
                self.facets.clear()
                self.version = None
                self.head = self._empty_head()
                return
            head = json.loads(raw)
            if head["signature"] != self.signature:
                raise ValidationError("IdxMem settings changed; rebuild the index")
            entries, trees, pairs = {}, {}, {}
            ids = head["ids"]
            for pos in range(0, len(ids), 64):
                end = pos + 64
                keys = [_key("turn", uid) for uid in ids[pos:end]]
                for row in self.kv.mget(self.scope, keys):
                    entry = json.loads(row)
                    entries[entry["turn"]["id"]] = entry
            for sid in head["roots"]:
                values = json.loads(self.kv.get(self.scope, _key("tree", sid)))
                trees[sid] = {item["id"]: _node(item) for item in values}
            for pair in combinations(sorted(trees), 2):
                row = self.kv.get(self.scope, _key("pair", *pair))
                pairs[pair] = [Edge(**e) for e in json.loads(row)]
            if self._get(_HEAD) == raw:
                self.entries, self.trees, self.pairs = entries, trees, pairs
                self.head, self.version = head, raw
                return
        raise ConflictError("IdxMem changed repeatedly during read")

    def _publish(self, head: dict, changes: dict[str, bytes]) -> None:
        head["revision"] += 1
        raw = _encode(head)
        writes = [(self.scope, _HEAD, self.version, raw)]
        for key, value in changes.items():
            writes.append((self.scope, key, self._get(key), value))
        if not self.kv.compare_and_swap_many(writes):
            raise ConflictError("IdxMem changed during publication; retry")
        self.version, self.head = raw, head

    def append(self, turn: Turn, digest: str, refs: dict[str, str], reference: str) -> None:
        (vector,) = unit_vectors(self.embedder, [turn.render()])
        head = json.loads(wire(self.head))
        if head["dimension"] not in (0, len(vector)):
            raise ValidationError("IdxMem embedding dimension changed")
        head["dimension"] = len(vector)
        head["ids"].append(turn.id)
        sid = turn.session_id
        head["sessions"][sid] = head["sessions"].get(sid, 0) + 1
        entry = dict(
            turn=asdict(turn), refs=refs, digest=digest, reference=reference, vector=vector
        )
        if reference:
            entry["turn"]["text"] = None
        self._publish(head, {_key("turn", turn.id): _encode(entry)})
        self.entries[turn.id] = entry

    def _generate(self, operation, prompt, material, sources=None):
        response = self.writer.complete(
            [{"role": "system", "content": prompt}, {"role": "user", "content": material}],
            max_tokens=self.index.summary_tokens + self.index.statement_tokens * len(sources or ()),
            json_mode=True,
        )
        return parse_description(response.text, sources)

    def _tag(self, statements):
        facts = []
        step = self.index.fact_batch
        for start in range(0, len(statements), step):
            end = start + step
            batch = statements[start:end]
            reply = self.writer.complete(
                tag_request(batch), max_tokens=self.index.fact_tokens, json_mode=True
            )
            facts.extend(parse_tagged(reply.text, start, len(batch)))
        return tuple(facts)

    def _vectors(self, texts):
        missing = [s for s in dict.fromkeys(texts) if s not in self.facets]
        if missing:
            self.facets.update(zip(missing, unit_vectors(self.embedder, missing), strict=True))
        return np.asarray([self.facets[s] for s in texts], dtype=float)

    def nodes(self) -> dict[str, Node]:
        return {uid: n for tree in self.trees.values() for uid, n in tree.items()}

    def graph(self) -> tuple[tuple[Node, ...], tuple[Edge, ...]]:
        return tuple(sorted(self.nodes().values(), key=lambda n: n.id)), tuple(
            _directions(self.pairs, self.index.links_per_type)
        )

    def pending(self) -> list[str]:
        roots = self.head["roots"]
        changed = []
        for sid, revision in self.head["sessions"].items():
            if sid not in roots or roots[sid][1] != revision:
                changed.append(sid)
        return sorted(changed)

    def refresh(self, turns: list[Turn]) -> list[RefreshResult]:
        results = []
        for sid in self.pending():
            old = self.trees.get(sid, {})
            root, nodes = build_tree(
                sid,
                [t for t in turns if t.session_id == sid],
                old,
                self.index,
                self.counter,
                self.embedder,
                self._generate,
                self._tag if self.index.facts else None,
            )
            head = json.loads(wire(self.head))
            revision = head["sessions"][sid]
            changes = {_key("tree", sid): _encode([asdict(n) for n in nodes.values()])}
            active = self.nodes()
            active.update(nodes)
            linker = SessionLinker(active, self.index)
            pairs = {}
            for peer, (uid, _) in sorted(head["roots"].items()):
                if peer == sid:
                    continue
                pair = tuple(sorted((sid, peer)))
                pairs[pair] = linker.link(root, active[uid])
                changes[_key("pair", *pair)] = _encode([asdict(e) for e in pairs[pair]])
            head["roots"][sid] = [root.id, revision]
            self._publish(head, changes)
            self.trees[sid] = nodes
            self.pairs.update(pairs)
            results.append(
                RefreshResult(
                    sid,
                    revision,
                    True,
                    len(nodes.keys() - old.keys()),
                    len(nodes.keys() & old.keys()),
                )
            )
        if self.index.facts:
            leaves = [n for n in self.nodes().values() if not n.children]
            position = {uid: i for i, uid in enumerate(sorted(self.entries))}
            facet_layer(leaves, position, SearchConfig().facet_theta, self._vectors)
        return results

    def search(self, question: str, config: SearchConfig, turns: list[Turn]) -> SearchResult:
        if not question.strip():
            raise ValidationError("Empty question")
        if not config.budget or not turns:
            return SearchResult((), "", 0, 0, 0)
        (vector,) = unit_vectors(self.embedder, [question])
        records = [(t, tuple(self.entries[t.id]["vector"])) for t in turns]
        if config.strategy == "dense":
            return dense_search(vector, records, config, self.counter)
        nodes = self.nodes()
        graph = None
        if config.strategy == "graph" and config.graph_weight > 0:
            graph = LocalGraph(nodes, _directions(self.pairs, self.index.links_per_type))
        return hierarchical_search(
            question, vector, records, nodes, config, self.counter, self._vectors, graph
        )
