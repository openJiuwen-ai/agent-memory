from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from .models import Case, Clause, Document, Fence, Heading, Link, SpecIndex

_FENCE_OPEN = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_CLAUSE = re.compile(r"^[-*]\s+`(?P<code>[A-Z]{2}-\d{2})`\s+(?P<text>.*)$")
_CASE = re.compile(
    r"^\|\s*`(?P<case>T-[A-Z]{2}-\d{2}-\d+)`\s*\|\s*(?P<text>.*?)\s*\|\s*$"
)
_LINK = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_META = re.compile(r"^\|\s*([^|]+?)\s*\|\s*(.+?)\s*\|\s*$")


def github_anchor(text: str) -> str:
    """Approximate GitHub heading ids used by the standard's local links."""
    value = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    value = value.strip().lower()
    value = re.sub(r"[`*_~]", "", value)
    value = "".join(
        character
        for character in unicodedata.normalize("NFC", value)
        if character.isalnum() or character in {" ", "-", "_"}
    )
    return re.sub(r"\s", "-", value)


def _parse_fence_open(line: str) -> tuple[str, str] | None:
    match = _FENCE_OPEN.match(line)
    if not match:
        return None
    marker = match.group(2)
    info = match.group(3).strip()
    if marker.startswith("`") and "`" in info:
        return None
    return marker, info


def _finish_clause(
    document: Document,
    active: Clause | None,
    continuation: list[str],
) -> Clause | None:
    if active is not None and continuation:
        active.text = (active.text + "\n" + "\n".join(continuation)).strip()
    return active


def parse_document(path: Path, root: Path) -> Document:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    rel = path.relative_to(root).as_posix()
    document = Document(path=rel, title=path.stem, line_count=len(lines))
    anchors: dict[str, int] = {}

    active_fence: Fence | None = None
    fence_marker = ""
    fence_content: list[str] = []
    section = ""
    title_seen = False
    active_clause: Clause | None = None
    clause_continuation: list[str] = []

    def close_clause() -> None:
        nonlocal active_clause, clause_continuation
        if active_clause is not None:
            _finish_clause(document, active_clause, clause_continuation)
        active_clause = None
        clause_continuation = []

    for number, line in enumerate(lines, start=1):
        if active_fence is not None:
            marker = line.lstrip(" ")
            stripped = marker.rstrip()
            if (
                stripped
                and set(stripped) == {fence_marker[0]}
                and len(stripped) >= len(fence_marker)
            ):
                active_fence.end_line = number
                active_fence.content = "\n".join(fence_content)
                active_fence = None
                fence_content = []
            else:
                fence_content.append(line)
            continue

        fence_open = _parse_fence_open(line)
        if fence_open is not None:
            close_clause()
            fence_marker, info = fence_open
            active_fence = Fence(
                path=rel,
                line=number,
                end_line=0,
                language=info.split(maxsplit=1)[0].lower() if info else "",
                info=info,
                content="",
            )
            document.fences.append(active_fence)
            fence_content = []
            continue

        heading = _HEADING.match(line)
        if heading:
            close_clause()
            level = len(heading.group(1))
            heading_text = heading.group(2).strip()
            anchor = github_anchor(heading_text)
            base = anchor
            count = anchors.get(base, 0)
            if count:
                anchor = f"{base}-{count}"
            anchors[base] = count + 1
            document.headings.append(
                Heading(
                    path=rel,
                    line=number,
                    level=level,
                    text=heading_text,
                    anchor=anchor,
                )
            )
            if level == 1 and not title_seen:
                document.title = heading_text
                title_seen = True
            if level >= 2:
                section = heading_text
            continue

        # Links may live in clause paragraphs, table rows, or ordinary prose.
        for match in _LINK.finditer(line):
            document.links.append(
                Link(
                    path=rel,
                    line=number,
                    column=match.start() + 1,
                    label=match.group(1),
                    target=match.group(2),
                )
            )

        if not line.strip():
            close_clause()
            continue

        clause_match = _CLAUSE.match(line)
        if clause_match:
            close_clause()
            active_clause = Clause(
                code=clause_match.group("code"),
                text=clause_match.group("text").strip(),
                path=rel,
                line=number,
                column=line.index("`") + 1,
                title=document.title,
                section=section,
                end_line=number,
            )
            document.clauses.append(active_clause)
            clause_continuation = []
            continue

        case_match = _CASE.match(line)
        if case_match:
            close_clause()
            case_id = case_match.group("case")
            clause_code = "-".join(case_id.split("-")[1:3])
            document.cases.append(
                Case(
                    case_id=case_id,
                    clause=clause_code,
                    text=case_match.group("text").strip(),
                    path=rel,
                    line=number,
                    section=section,
                )
            )
            continue

        if active_clause is not None and not line.startswith("|"):
            active_clause.end_line = number
            clause_continuation.append(line.strip())

        meta = _META.match(line)
        if meta and meta.group(1).strip() not in {"字段", "项"}:
            key = meta.group(1).strip()
            value = meta.group(2).strip().strip("`")
            document.meta.setdefault(key, value)

    if active_fence is not None:
        # An unclosed fence is reported by validation; keep the content already seen.
        active_fence.content = "\n".join(fence_content)

    return document


def parse_standard(source: Path) -> SpecIndex:
    root = source.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"标准目录不存在: {source}")
    paths = sorted(root.glob("*.md"))
    if not paths:
        raise ValueError(f"标准目录中没有 Markdown 文档: {source}")
    documents = [parse_document(path, root) for path in paths]
    readme = next((document for document in documents if document.path == "README.md"), None)
    protocol_version = readme.meta.get("协议版本") if readme else None
    evidence = {}
    if readme:
        evidence["protocol_version"] = f"{readme.path}: meta.协议版本"
    return SpecIndex(
        root=root,
        documents=documents,
        protocol_version=protocol_version,
        version_evidence=evidence,
    )
