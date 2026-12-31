from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Heading:
    path: str
    line: int
    level: int
    text: str
    anchor: str


@dataclass
class Clause:
    code: str
    text: str
    path: str
    line: int
    column: int
    title: str
    section: str
    end_line: int

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "text": self.text,
            "path": self.path,
            "line": self.line,
            "column": self.column,
            "title": self.title,
            "section": self.section,
            "end_line": self.end_line,
        }


@dataclass
class Case:
    case_id: str
    clause: str
    text: str
    path: str
    line: int
    section: str

    def to_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "clause": self.clause,
            "text": self.text,
            "path": self.path,
            "line": self.line,
            "section": self.section,
        }


@dataclass
class Fence:
    path: str
    line: int
    end_line: int
    language: str
    info: str
    content: str

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "line": self.line,
            "end_line": self.end_line,
            "language": self.language,
            "info": self.info,
        }


@dataclass
class Link:
    path: str
    line: int
    column: int
    label: str
    target: str


@dataclass
class Document:
    path: str
    title: str
    headings: list[Heading] = field(default_factory=list)
    clauses: list[Clause] = field(default_factory=list)
    cases: list[Case] = field(default_factory=list)
    fences: list[Fence] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)
    line_count: int = 0


@dataclass
class SpecIndex:
    root: Path
    documents: list[Document]
    protocol_version: str | None
    version_evidence: dict[str, str]

    @property
    def clauses(self) -> list[Clause]:
        return [clause for document in self.documents for clause in document.clauses]

    @property
    def cases(self) -> list[Case]:
        return [case for document in self.documents for case in document.cases]

    @property
    def fences(self) -> list[Fence]:
        return [fence for document in self.documents for fence in document.fences]

    @property
    def headings(self) -> list[Heading]:
        return [heading for document in self.documents for heading in document.headings]

    @property
    def links(self) -> list[Link]:
        return [link for document in self.documents for link in document.links]

    @property
    def json_fences(self) -> list[Fence]:
        return [fence for fence in self.fences if fence.language == "json"]

    def anchors_by_path(self) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for heading in self.headings:
            result.setdefault(heading.path, set()).add(heading.anchor)
        return result

    def document_for(self, path: str) -> Document | None:
        return next((document for document in self.documents if document.path == path), None)

