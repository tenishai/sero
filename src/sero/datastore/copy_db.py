"""Copy the whole datastore from one database to another.

The one-time move of a running Sero off its SQLite file and onto PostgreSQL:

    SERO_COPY_FROM=sqlite:////data/sero.db \\
    SERO_COPY_TO=postgresql+psycopg://sero:...@host/sero \\
    python -m sero.datastore.copy_db

The target is brought to head first, by the same migrations the backend runs at
boot, and must then be empty unless ``--replace`` is given. The source is only
read; it has to sit on that same migration already, which it does when the Sero
that wrote it is the version doing the copy. Rows travel through the models' own
column types, so a JSON column arrives as JSON and a timestamp as the instant it
recorded. The target is written in one transaction and read back before the
commit: a copy that does not match row for row leaves the target as it was.

``--check`` reads the source alone and reports what PostgreSQL would refuse
that SQLite never did (a NUL byte in text). Values are never printed, only
tables, columns and counts. No secret lives in this datastore to begin with;
the secrets are in OpenBao and this tool does not touch it.

Both URLs come from the environment and never the command line: a database URL
carries a password, and a command line is readable by every process.

Exit status: 0 copied and verified (or the check found nothing), 1 the check
found something or the copy did not verify, 2 it never started.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Table, create_engine, func, insert, inspect, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from sero.datastore.models import Base

FROM_ENV = "SERO_COPY_FROM"
TO_ENV = "SERO_COPY_TO"
_VERSION_TABLE = "alembic_version"
_BATCH = 500

Say = Callable[[str], None]


class CopyRefused(RuntimeError):
    """The copy did not start. The message says why, and never holds a URL."""


def _tables() -> list[Table]:
    return list(Base.metadata.sorted_tables)


def _revision(conn: Connection) -> str | None:
    if not inspect(conn).has_table(_VERSION_TABLE):
        return None
    return conn.execute(text(f"SELECT version_num FROM {_VERSION_TABLE}")).scalar()


def _count(conn: Connection, table: Table) -> int:
    return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _aware(table: Table, row: dict[str, Any]) -> dict[str, Any]:
    """SQLite hands a timestamp back with no zone; every one it holds is UTC.
    Saying so here keeps the instant, whatever zone the target's session is in."""
    for column in table.columns:
        value = row[column.name]
        if (
            isinstance(column.type, DateTime)
            and isinstance(value, datetime)
            and value.tzinfo is None
        ):
            row[column.name] = value.replace(tzinfo=UTC)
    return row


def _plain(value: Any) -> Any:
    """One value as both databases agree on it: the same instant, zone dropped."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _rows(conn: Connection, table: Table) -> list[tuple[Any, ...]]:
    # Ordered here and not by the database: SQLite sorts text by byte and
    # PostgreSQL by its collation, and a table keyed on a string would read as
    # different when only its order is.
    keys = [list(table.columns).index(c) for c in table.primary_key.columns]
    rows = [tuple(_plain(v) for v in row) for row in conn.execute(select(table))]
    return sorted(rows, key=lambda row: repr([row[i] for i in keys]))


def _is_text(column: Any) -> bool:
    try:
        return column.type.python_type is str
    except NotImplementedError:
        return False


def check(source: Engine, say: Say = print) -> int:
    """What the target would refuse, counted. Returns how many findings."""
    findings = 0
    with source.connect() as conn:
        mapped = {t.name for t in _tables()}
        for name in sorted(set(inspect(conn).get_table_names()) - mapped - {_VERSION_TABLE}):
            say(f"note: table {name} is not one Sero maps and is not copied")
        for table in _tables():
            for column in table.columns:
                if not _is_text(column):
                    continue
                nul = conn.execute(
                    select(func.count())
                    .select_from(table)
                    .where(func.instr(column, func.char(0)) > 0)
                ).scalar_one()
                if nul:
                    findings += 1
                    say(f"NUL byte: {table.name}.{column.name} in {nul} value(s)")
    return findings


def _reset_sequences(conn: Connection) -> None:
    """A copied id did not come from the sequence, so the sequence still starts
    at 1 and the next insert would collide with a copied row."""
    for table in _tables():
        keys = list(table.primary_key.columns)
        if len(keys) != 1 or keys[0].type.python_type is not int:
            continue
        name = keys[0].name
        conn.execute(
            text(
                f"SELECT setval(pg_get_serial_sequence('{table.name}', '{name}'), "  # noqa: S608
                f"(SELECT MAX({name}) FROM {table.name})) "
                f"WHERE (SELECT MAX({name}) FROM {table.name}) IS NOT NULL "
                f"AND pg_get_serial_sequence('{table.name}', '{name}') IS NOT NULL"
            )
        )


def copy(source: Engine, target: Engine, *, replace: bool = False, say: Say = print) -> bool:
    """Copy every table, then read both sides back and compare them row for
    row. True when every table matches; False leaves the target as it was."""
    with source.connect() as src, target.connect() as dst:
        here, there = _revision(src), _revision(dst)
        if here is None or here != there:
            raise CopyRefused(
                f"the two databases are not on the same migration (source {here}, "
                f"target {there}); start this version of Sero against the source once, "
                "or run the copy from the version that wrote it"
            )
        full = [t.name for t in _tables() if _count(dst, t)]
        if full and not replace:
            raise CopyRefused(
                "the target already holds rows in: "
                + ", ".join(full)
                + " (--replace empties it first)"
            )
        for table in reversed(_tables()):
            if table.name in full:
                dst.execute(table.delete())
        for table in _tables():
            found = src.execute(select(table)).mappings()
            copied = 0
            while batch := found.fetchmany(_BATCH):
                dst.execute(insert(table), [_aware(table, dict(row)) for row in batch])
                copied += len(batch)
            say(f"copied {table.name}: {copied}")
        if dst.dialect.name == "postgresql":
            _reset_sequences(dst)
        same = True
        for table in _tables():
            if _rows(src, table) != _rows(dst, table):
                same = False
                say(
                    f"MISMATCH {table.name}: source {_count(src, table)} row(s), "
                    f"target {_count(dst, table)}"
                )
        if not same:
            dst.rollback()
            say("nothing was kept: the target is as it was")
            return False
        dst.commit()
    say(f"verified {len(_tables())} tables row for row at migration {here}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sero.datastore.copy_db", description=(__doc__ or "").split("\n\n")[0]
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="read the source only and report what the target would refuse",
    )
    parser.add_argument(
        "--replace", action="store_true", help="empty a target that already holds rows"
    )
    args = parser.parse_args(argv)

    source_url = os.environ.get(FROM_ENV)
    if not source_url:
        print(f"set {FROM_ENV} to the database to read")
        return 2
    source = create_engine(source_url, poolclass=NullPool)
    if args.check:
        findings = check(source)
        print("nothing the target would refuse" if not findings else f"{findings} finding(s)")
        return 1 if findings else 0
    target_url = os.environ.get(TO_ENV)
    if not target_url:
        print(f"set {TO_ENV} to the database to write")
        return 2

    # The same step the backend takes at boot, so the target's schema is the
    # one this version runs on and there is no second command to forget.
    from sero.web.boot import MigrationError, run_migrations

    try:
        run_migrations(target_url)
        copied = copy(source, create_engine(target_url, poolclass=NullPool), replace=args.replace)
    except (MigrationError, CopyRefused) as exc:
        print(str(exc))
        return 2
    return 0 if copied else 1


if __name__ == "__main__":
    sys.exit(main())
