"""Server-side lookups over the rfc-atlas export Prism vendors for its RFC map.

The browser reads the same file through atlas-embed.js (rfc-atlas's
web/src/atlas-data.js). This module answers the same questions in Python for
Prism's MCP tools, so `rfc_status` and the status warnings on quoted
passages use exactly the relationships the map shows. Keep the sets here in
step with atlas-data.js's focus(); tests/unit_tests/services/test_rfc_atlas_data.py
pins known answers.

The data is a snapshot: its build date travels with every answer.
"""

from __future__ import annotations

import gzip
import json
import re
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path

FORMAT_VERSION = 1
DATA_PATH = Path(__file__).resolve().parent.parent / "scripts" / "agentic_rag" / "rfc_atlas" / "atlas-data.json.gz"

_RFC_RE = re.compile(r"^(?:rfc)?\s*0*(\d+)$", re.IGNORECASE)


def norm(text: str | int) -> str | None:
    """'rfc 0791', '791', 791 -> 'RFC791'; anything else -> None."""
    m = _RFC_RE.match(str(text).strip())
    return f"RFC{m.group(1)}" if m else None


@dataclass(frozen=True)
class RfcDoc:
    id: str
    num: int
    title: str
    year: int | None
    status: str
    wg: str | None
    has_errata: bool
    obsolete: bool

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "num": self.num,
            "title": self.title,
            "year": self.year,
            "status": self.status,
            "wg": self.wg,
            "has_errata": self.has_errata,
            "obsolete": self.obsolete,
        }


def _adjacency(n: int, pairs: list, *, reverse: bool = False) -> list[list[int]]:
    out: list[list[int]] = [[] for _ in range(n)]
    for p in pairs:
        a, b = (p[1], p[0]) if reverse else (p[0], p[1])
        out[a].append(b)
    return out


class AtlasData:
    def __init__(self, raw: dict):
        if raw.get("format") != FORMAT_VERSION:
            raise ValueError(f"Unsupported atlas data format {raw.get('format')!r}")
        self.built: str = raw.get("built", "")
        self.source: dict = raw.get("source", {})
        fields: list[str] = raw["fields"]
        col = {name: fields.index(name) for name in fields}
        rows = raw["rfcs"]
        n = len(rows)
        self.ids: list[str] = [r[col["id"]] for r in rows]
        self.index: dict[str, int] = {rid: i for i, rid in enumerate(self.ids)}

        self.obsoleted_by = _adjacency(n, raw["obsoletes"], reverse=True)
        self.obsoletes_out = _adjacency(n, raw["obsoletes"])
        self.updated_by = _adjacency(n, raw["updates"], reverse=True)
        self.updates_out = _adjacency(n, raw["updates"])
        self.depends_on = _adjacency(n, raw["depends_on"])
        self.depended_on_by = _adjacency(n, raw["depends_on"], reverse=True)
        self.read_with = _adjacency(n, raw["read_with"])
        self.replaced_by: list[list[tuple[int, list[int]]]] = [[] for _ in range(n)]
        for a, b, via in raw["replaced_by"]:
            self.replaced_by[a].append((b, via))

        def opt(row: list, name: str):
            return row[col[name]] if name in col else None

        self.docs: list[RfcDoc] = [
            RfcDoc(
                id=r[col["id"]],
                num=r[col["num"]],
                title=r[col["title"]],
                year=opt(r, "year"),
                status=opt(r, "status") or "UNKNOWN",
                wg=opt(r, "wg"),
                has_errata=bool(opt(r, "has_errata")),
                obsolete=bool(self.obsoleted_by[i]),
            )
            for i, r in enumerate(rows)
        ]

    def doc(self, rfc: str | int) -> RfcDoc | None:
        rid = norm(rfc)
        i = self.index.get(rid) if rid else None
        return None if i is None else self.docs[i]

    def _ids(self, idx: list[int]) -> list[str]:
        return [self.ids[j] for j in idx]

    def obsoletes_family(self, i: int) -> list[int]:
        """Every RFC connected to i through obsoletes links in either direction."""
        seen = {i}
        queue = deque([i])
        while queue:
            j = queue.popleft()
            for k in (*self.obsoletes_out[j], *self.obsoleted_by[j]):
                if k not in seen:
                    seen.add(k)
                    queue.append(k)
        return sorted(seen)

    def status(self, rfc: str | int) -> dict | None:
        """Whether an RFC is current, what replaced it and what changes it.

        Same sets as atlas-data.js focus(): replaced_by holds the current
        RFCs at the end of each obsoletes chain; updated_by lists every RFC
        that updates it, current ones first.
        """
        rid = norm(rfc)
        i = self.index.get(rid) if rid else None
        if i is None:
            return None
        doc = self.docs[i]
        replaced = sorted(self.replaced_by[i], key=lambda r: self.docs[r[0]].num)
        updated_by = sorted(self.updated_by[i], key=lambda j: (self.docs[j].obsolete, self.docs[j].num))
        return {
            "rfc": doc.id,
            "title": doc.title,
            "year": doc.year,
            "status": doc.status,
            "current": not doc.obsolete,
            "obsoleted_by": self._ids(sorted(self.obsoleted_by[i], key=lambda j: self.docs[j].num)),
            "replaced_by": [self.ids[b] for b, _ in replaced],
            "replacement_chains": [self._ids(via) for _, via in replaced],
            "obsoletes": self._ids(sorted(self.obsoletes_out[i], key=lambda j: self.docs[j].num)),
            "updated_by": [
                {"rfc": self.ids[j], "title": self.docs[j].title, "current": not self.docs[j].obsolete}
                for j in updated_by
            ],
            "updates": self._ids(sorted(self.updates_out[i], key=lambda j: self.docs[j].num)),
            "read_with": self._ids(self.read_with[i]),
            "has_errata": doc.has_errata,
            "errata_url": f"https://www.rfc-editor.org/errata/rfc{doc.num}" if doc.has_errata else None,
            "url": f"https://www.rfc-editor.org/rfc/rfc{doc.num}",
            "data_as_of": self.built,
        }

    def warning(self, rfc: str | int) -> str | None:
        """One line for a quoted passage: why its text may not be the last
        word. None when the RFC is current, unchanged and has no errata."""
        st = self.status(rfc)
        if st is None:
            return None
        parts = []
        if not st["current"]:
            replaced = ", ".join(r.replace("RFC", "RFC ") for r in st["replaced_by"]) or "a later RFC"
            parts.append(f"obsolete: replaced by {replaced}")
        current_updates = [u["rfc"].replace("RFC", "RFC ") for u in st["updated_by"] if u["current"]]
        if current_updates:
            parts.append(f"updated by {', '.join(current_updates)}")
        if st["has_errata"]:
            parts.append("has errata")
        return "; ".join(parts) or None


_lock = threading.Lock()
_atlas: AtlasData | None = None


def get_atlas(path: Path = DATA_PATH) -> AtlasData:
    """The vendored atlas data, loaded once per process."""
    global _atlas
    if _atlas is None or path != DATA_PATH:
        with _lock:
            if path != DATA_PATH:
                return AtlasData(json.loads(gzip.decompress(path.read_bytes())))
            if _atlas is None:
                _atlas = AtlasData(json.loads(gzip.decompress(path.read_bytes())))
    return _atlas
