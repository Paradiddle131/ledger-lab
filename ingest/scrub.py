"""Helpers for steps that hash people: finding hashed names in free text, and Parquet in memory.

Punctuation cannot hide a name: a cell is compared as its normalised letter-and-digit runs.
"""

import re
import uuid
from collections.abc import Iterable
from typing import Any

import duckdb
import fsspec

from ingest.individuals import normalise

MEMORY = fsspec.filesystem("memory")
WORD = re.compile(r"[^\W_]+")
LETTER = re.compile(r"[^\W\d_]")


def words(text: str) -> list[str]:
    """A cell's letter-and-digit runs, normalised as a name is."""
    return WORD.findall(normalise(text))


class HashedNames:
    def __init__(self, names: Iterable[str]) -> None:
        spelt = [w for w in map(words, names) if any(LETTER.search(word) for word in w)]
        self.unordered = {tuple(sorted(w)) for w in spelt}
        self.lengths = {len(w) for w in spelt}
        self.longest = max(self.lengths, default=0)
        self.cut: dict[tuple[str, ...], set[str]] = {}
        for w in spelt:
            for k in range(1, len(w)):
                self.cut.setdefault(tuple(w[:k]), set()).add(w[k])

    def in_any_order(self, cell: str) -> bool:
        found = words(cell)
        return any(
            tuple(sorted(found[i : i + n])) in self.unordered
            for n in self.lengths
            for i in range(len(found) - n + 1)
        )

    def cut_short(self, cell: str) -> bool:
        found = words(cell)
        for n in range(1, min(self.longest, len(found))):
            head, last = tuple(found[-n - 1 : -1]), found[-1]
            if any(rest.startswith(last) for rest in self.cut.get(head, ())):
                return True
        return False


def in_memory() -> duckdb.DuckDBPyConnection:
    """A DuckDB connection that cannot spill to disk, reading the in-memory filesystem."""
    con = duckdb.connect(config={"temp_directory": ""})
    con.register_filesystem(MEMORY)
    return con


def parquet_from_csv(text: str, **read_csv: Any) -> bytes:
    """CSV text as Parquet bytes, never on disk."""
    work = f"/{uuid.uuid4().hex}"
    try:
        MEMORY.pipe(f"{work}/rows.csv", text.encode())
        con = in_memory()
        con.read_csv(f"memory://{work}/rows.csv", header=True, **read_csv).write_parquet(
            f"memory://{work}/rows.parquet"
        )
        return MEMORY.cat(f"{work}/rows.parquet")
    finally:
        if MEMORY.exists(work):
            MEMORY.rm(work, recursive=True)
