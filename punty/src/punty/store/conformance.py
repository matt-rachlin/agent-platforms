"""Schema conformance — the canonical column set versus the live database.

``schema.sql`` is the canonical declaration of every table the harness owns. The
PostgreSQL adapter reaches the same shape through Alembic revisions instead. The
two can silently diverge in one specific way that no unit test can see: editing a
``CREATE TABLE`` inside an *already applied* migration changes what a freshly
created database gets and never reaches a database created before the edit. The
result is a live database that is stamped at head yet is missing columns, and
because the store reads with ``SELECT *`` and indexes columns unconditionally,
every dependent endpoint fails with a scattered ``KeyError`` or ``UndefinedColumn``
instead of one legible error.

This module turns that class of defect into a single loud failure at startup.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

CANONICAL_SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_CREATE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(",
    re.IGNORECASE,
)

#: Table-level clauses that open a line inside a ``CREATE TABLE`` body but do not
#: declare a column.
_NOT_A_COLUMN = frozenset({"primary", "unique", "foreign", "check", "constraint", "exclude"})

#: ``(table, column)`` pairs one adapter is allowed not to have. Empty today: the
#: two adapters agree column for column, and this suite keeps them that way.
_ADAPTER_EXEMPT: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True, slots=True)
class SchemaDrift:
    """The difference between the canonical schema and a live database."""

    missing_tables: tuple[str, ...] = ()
    missing_columns: tuple[tuple[str, str], ...] = ()
    unexpected_columns: tuple[tuple[str, str], ...] = ()

    @property
    def fatal(self) -> bool:
        """Missing structure breaks reads; extra structure does not."""
        return bool(self.missing_tables or self.missing_columns)

    @property
    def clean(self) -> bool:
        return not (self.missing_tables or self.missing_columns or self.unexpected_columns)

    def describe(self) -> str:
        parts: list[str] = []
        if self.missing_tables:
            parts.append("missing tables: " + ", ".join(self.missing_tables))
        if self.missing_columns:
            parts.append(
                "missing columns: "
                + ", ".join(f"{table}.{column}" for table, column in self.missing_columns)
            )
        if self.unexpected_columns:
            parts.append(
                "columns absent from schema.sql: "
                + ", ".join(f"{table}.{column}" for table, column in self.unexpected_columns)
            )
        return "; ".join(parts) if parts else "schema matches schema.sql"


def canonical_columns(schema_path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Parse ``schema.sql`` into ``{table: (column, ...)}``.

    The canonical schema is written one column per line, which keeps this parser
    a line scanner rather than a SQL dialect implementation.
    """
    text = (schema_path or CANONICAL_SCHEMA_PATH).read_text(encoding="utf-8")
    tables: dict[str, tuple[str, ...]] = {}
    for match in _CREATE_TABLE.finditer(text):
        table = match.group(1)
        body = _table_body(text, match.end())
        tables[table] = tuple(_columns_in(body))
    return tables


def _table_body(text: str, start: int) -> str:
    """Return the text between the opening paren at ``start`` and its match."""
    depth = 1
    index = start
    while index < len(text) and depth:
        character = text[index]
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        index += 1
    return text[start : index - 1]


def _columns_in(body: str) -> list[str]:
    columns: list[str] = []
    depth = 0
    current: list[str] = []
    for character in body:
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        if character == "," and depth == 0:
            columns.append("".join(current))
            current = []
            continue
        current.append(character)
    columns.append("".join(current))

    names: list[str] = []
    for fragment in columns:
        cleaned = fragment.strip()
        if not cleaned:
            continue
        # ``UNIQUE(a, b)`` has no space before its paren, so split on both.
        name = re.split(r"[\s(]", cleaned, maxsplit=1)[0].strip('"')
        if name.lower() in _NOT_A_COLUMN:
            continue
        names.append(name)
    return names


def compare(live: dict[str, tuple[str, ...]], schema_path: Path | None = None) -> SchemaDrift:
    """Compare a live ``{table: (column, ...)}`` map against the canonical schema."""
    expected = canonical_columns(schema_path)
    missing_tables: list[str] = []
    missing_columns: list[tuple[str, str]] = []
    unexpected_columns: list[tuple[str, str]] = []
    for table, columns in sorted(expected.items()):
        actual = live.get(table)
        if actual is None:
            missing_tables.append(table)
            continue
        actual_set = {column.lower() for column in actual}
        expected_set = {column.lower() for column in columns}
        for column in sorted(expected_set - actual_set):
            if (table, column) in _ADAPTER_EXEMPT:
                continue
            missing_columns.append((table, column))
        for column in sorted(actual_set - expected_set):
            unexpected_columns.append((table, column))
    return SchemaDrift(
        missing_tables=tuple(missing_tables),
        missing_columns=tuple(missing_columns),
        unexpected_columns=tuple(unexpected_columns),
    )


class SchemaDriftError(RuntimeError):
    """Raised when a live database is missing canonical structure."""

    def __init__(self, drift: SchemaDrift, target: str = "database") -> None:
        self.drift = drift
        super().__init__(
            f"{target} does not match schema.sql — {drift.describe()}. "
            "The database is stamped at a migration revision that does not contain "
            "these columns; add a forward repair migration (see revision 0013) "
            "or set PUNTY_ALLOW_SCHEMA_DRIFT=true to start anyway."
        )


__all__ = [
    "CANONICAL_SCHEMA_PATH",
    "SchemaDrift",
    "SchemaDriftError",
    "canonical_columns",
    "compare",
]
