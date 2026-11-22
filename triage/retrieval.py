"""Small, dependency-free retriever over the policy docs.

Chunks follow the documents' own structure (one chunk per '## ' section) and keep
a header with the document and section title, so each chunk is self-describing.
In production you would swap this for a managed vector or hybrid index; the
interface (retrieve -> list[Chunk]) stays the same.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

TOKEN = re.compile(r"[a-z0-9]+")
STOP = {"the", "a", "an", "of", "to", "and", "or", "is", "are", "be", "for", "in", "on", "with", "any", "this", "that", "may"}


def _tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP]


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    doc_title: str
    section: str
    text: str

    @property
    def header(self) -> str:
        return f"{self.doc_title} > {self.section}"


class PolicyRetriever:
    def __init__(self, policy_dir: str | Path):
        self.chunks: list[Chunk] = []
        for path in sorted(Path(policy_dir).glob("*.md")):
            self.chunks.extend(self._split(path))
        if not self.chunks:
            raise RuntimeError(f"no policy chunks found in {policy_dir}")
        self._tf = [Counter(_tokens(c.header + " " + c.text)) for c in self.chunks]
        df = Counter(t for tf in self._tf for t in tf)
        n = len(self.chunks)
        self._idf = {t: math.log(1 + n / f) for t, f in df.items()}

    @staticmethod
    def _split(path: Path) -> list[Chunk]:
        title, section, buf, out = path.stem, "Overview", [], []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
            elif line.startswith("## "):
                if buf:
                    out.append((section, " ".join(buf)))
                section, buf = line[3:].strip(), []
            elif line.strip() and not line.startswith(">"):
                buf.append(line.strip())
        if buf:
            out.append((section, " ".join(buf)))
        slug = path.stem
        return [
            Chunk(f"{slug}#{re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')}", title, s, t)
            for s, t in out
        ]

    @property
    def chunk_ids(self) -> set[str]:
        return {c.chunk_id for c in self.chunks}

    def retrieve(self, query: str, k: int = 3) -> list[Chunk]:
        q = _tokens(query)
        scored = []
        for chunk, tf in zip(self.chunks, self._tf):
            score = sum(self._idf.get(t, 0.0) * (1 + math.log(tf[t])) for t in q if tf[t])
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda x: (-x[0], x[1].chunk_id))
        return [c for _, c in scored[:k]]
