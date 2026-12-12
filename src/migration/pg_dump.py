"""Read the column declarations of selected, plain public tables from pg_dump 17."""

from __future__ import annotations

import re
from collections.abc import Iterator

from pydantic import BaseModel, ConfigDict


class DumpColumn(BaseModel):
    model_config = ConfigDict(frozen=True)
    field_type: str
    nullable: bool


type Tables = dict[str, dict[str, DumpColumn]]


# pg_dump's unquoted identifiers exclude PostgreSQL's non-unreserved keywords.
_QUOTED_KEYWORDS = frozenset("""
all analyse analyze and any array as asc asymmetric authorization between bigint binary bit
boolean both case cast char character check coalesce collate collation column concurrently
constraint create cross current_catalog current_date current_role current_schema current_time
current_timestamp current_user dec decimal default deferrable desc distinct do else end except
exists extract false fetch float for foreign freeze from full grant greatest group grouping having
ilike in initially inner inout int integer intersect interval into is isnull join json json_array
json_arrayagg json_exists json_object json_objectagg json_query json_scalar json_serialize
json_table json_value lateral leading least left like limit localtime localtimestamp merge_action
national natural nchar none normalize not notnull null nullif numeric offset on only or order out
outer overlaps overlay placing position precision primary real references returning right row
select session_user setof similar smallint some substring symmetric system_user table tablesample
then time timestamp to trailing treat trim true union unique user using values varchar variadic
verbose when where window with xmlattributes xmlconcat xmlelement xmlexists xmlforest
xmlnamespaces xmlparse xmlpi xmlroot xmlserialize xmltable
""".split())
_IDENT = r"[a-z_][a-z0-9_]{0,62}"
_CREATE = re.compile(rf"(?i:CREATE TABLE) public\.({_IDENT})\s*\((.*)\)", re.ASCII)
_COLUMN = re.compile(rf"({_IDENT}) (.+?)( (?i:NOT NULL))?", re.ASCII)
_SYSTEM_COLUMNS = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}
_TYPES = {
    "smallint", "integer", "bigint", "boolean", "bytea", "text", "date", "uuid",
    "json", "jsonb", "real", "double precision", "numeric", "character varying",
    "time without time zone", "time with time zone", "timestamp without time zone",
    "timestamp with time zone",
}
# Only settings and values emitted for a plain heap table dump.
_SETUP = {
    "SET statement_timeout = 0", "SET lock_timeout = 0",
    "SET idle_in_transaction_session_timeout = 0", "SET transaction_timeout = 0",
    "SET client_encoding = 'UTF8'", "SET client_encoding = 'SQL_ASCII'",
    "SET standard_conforming_strings = on",
    "SELECT pg_catalog.set_config('search_path', '', false)",
    "SET check_function_bodies = false", "SET xmloption = content",
    "SET client_min_messages = warning", "SET row_security = off",
    "SET default_tablespace = ''", "SET default_table_access_method = heap",
}


def _statements(sql: str) -> Iterator[tuple[int, str]]:
    pending: list[str] = []
    start = 0
    restrict_key = None
    header = footer = closed = False
    if "\x00" in sql or "\ufffd" in sql:
        raise ValueError("expected UTF-8 plain SQL")
    for line_number, raw_line in enumerate(sql.split("\n"), 1):
        line = raw_line.strip(" \t\r")
        if not line:
            continue
        if line.startswith("--"):
            if line == "-- PostgreSQL database dump":
                if header or footer:
                    raise ValueError(f"line {line_number}: unexpected dump header")
                header = True
            elif line == "-- PostgreSQL database dump complete":
                if pending or footer:
                    raise ValueError(f"line {line_number}: unexpected dump footer")
                footer = True
            elif line.startswith("-- Dumped by pg_dump version "):
                if not re.match(r"-- Dumped by pg_dump version 17(?:\.| |$)", line):
                    raise ValueError(f"line {line_number}: expected pg_dump version 17")
            continue
        if not line.isascii():
            raise ValueError(f"line {line_number}: expected ASCII SQL with unquoted identifiers")
        if line.startswith("\\"):
            meta = re.fullmatch(r"\\(restrict|unrestrict) ([A-Za-z0-9]+)", line)
            if pending or not meta or closed:
                raise ValueError(f"line {line_number}: unsupported psql command")
            command, key = meta.groups()
            if command == "restrict" and restrict_key is None and not footer:
                restrict_key = key
            elif command == "unrestrict" and key == restrict_key:
                restrict_key, closed = None, True
            else:
                raise ValueError(f"line {line_number}: unmatched psql {command}")
            continue
        if footer or closed:
            raise ValueError(f"line {line_number}: SQL after end of dump")
        # Accepted literals occur only in exact setup statements and contain no
        # semicolons. Splitting elsewhere cannot admit SQL with a quoted delimiter.
        fragments = line.split(";")
        for index, fragment in enumerate(fragments):
            if fragment.strip():
                if not pending:
                    start = line_number
                pending.append(fragment)
            if index < len(fragments) - 1:
                if not pending:
                    raise ValueError(f"line {line_number}: empty SQL statement")
                yield start, " ".join(pending).strip()
                pending.clear()
    if pending:
        raise ValueError(f"line {start}: unterminated SQL statement")
    if restrict_key is not None:
        raise ValueError("missing matching psql unrestrict command")
    if header and not footer:
        raise ValueError("missing pg_dump completion footer")


def _field_type(raw: str) -> str:
    if raw in _TYPES:
        return raw
    length = re.fullmatch(r"(character varying|character)\(([1-9][0-9]{0,7})\)", raw)
    if length and int(length[2]) <= 10_485_760:
        return raw
    numeric = re.fullmatch(r"numeric\(([1-9][0-9]{0,3}), *(-?[0-9]{1,4})\)", raw)
    if numeric and int(numeric[1]) <= 1000 and abs(int(numeric[2])) <= 1000:
        return f"numeric({numeric[1]},{int(numeric[2])})"
    raise ValueError("unsupported column type, constraint or default")


def _columns(body: str) -> dict[str, DumpColumn]:
    columns = {}
    # A comma inside a numeric typmod belongs to the type. Other nested
    # expressions are outside this grammar and will fail the column match.
    for declaration in re.split(r",(?! *-?[0-9]+\))", body):
        match = _COLUMN.fullmatch(declaration.strip())
        if not match:
            raise ValueError("expected an unquoted column name and built-in type")
        name, raw_type, not_null = match.groups()
        if name in _QUOTED_KEYWORDS or name in _SYSTEM_COLUMNS:
            raise ValueError(f"unsupported column name '{name}' or table constraint")
        if name in columns:
            raise ValueError(f"duplicate column '{name}'")
        columns[name] = DumpColumn(field_type=_field_type(raw_type), nullable=not not_null)
    return columns


def parse_dump(sql: str) -> Tables:
    """Consume the entire dump or raise ValueError with a structural diagnostic."""
    tables: Tables = {}
    for line, statement in _statements(sql):
        if statement in _SETUP:
            continue
        # Normalize whitespace only for DDL, whose grammar admits no literals.
        normalized = re.sub(r"[ \t\r]+", " ", statement)
        table = _CREATE.fullmatch(normalized)
        if not table:
            raise ValueError(f"line {line}: expected CREATE TABLE public.<name> or pg_dump setup")
        name, body = table.groups()
        if name in tables or name in _QUOTED_KEYWORDS:
            raise ValueError(f"line {line}: duplicate or unsupported public table name '{name}'")
        try:
            tables[name] = _columns(body)
        except ValueError as exc:
            raise ValueError(f"line {line}, public.{name}: {exc}") from exc
    if not tables:
        raise ValueError("no supported CREATE TABLE public.<name> declarations")
    return tables
