"""Schema dump structure and column declarations used by comparison."""

from pathlib import Path

import pytest

from migration.compare import compare_dumps
from migration.pg_dump import parse_dump


def dump(columns: str) -> str:
    return (
        "-- PostgreSQL database dump\n"
        "-- Dumped by pg_dump version 17.12\n"
        f"CREATE TABLE public.samples ({columns});\n"
        "-- PostgreSQL database dump complete\n"
    )


def test_missing_footer_without_restriction_commands() -> None:
    sql = dump("id integer").removesuffix("-- PostgreSQL database dump complete\n")
    with pytest.raises(ValueError):
        parse_dump(sql)


def test_mismatched_restriction_keys() -> None:
    before = Path(__file__).with_name("compare_dumps") / "before.sql"
    sql = before.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        parse_dump(sql.replace("\\unrestrict ", "\\unrestrict x"))


@pytest.mark.parametrize(
    "columns",
    [
        pytest.param("id integer, id text", id="duplicate"),
        pytest.param("id integer,", id="trailing-comma"),
    ],
)
def test_invalid_columns(columns: str) -> None:
    with pytest.raises(ValueError):
        parse_dump(dump(columns))


def test_column_nullability() -> None:
    columns = parse_dump(dump("id integer NOT NULL, reading integer"))["samples"]
    assert columns["id"].nullable is False
    assert columns["reading"].nullable is True


def test_nullability_change_is_partial(tmp_path: Path) -> None:
    before = tmp_path / "before.sql"
    after = tmp_path / "after.sql"
    before.write_text(dump("id integer"), encoding="utf-8")
    after.write_text(dump("id integer NOT NULL"), encoding="utf-8")

    report = compare_dumps(before, after)
    assert report.coverage == "partial"
    assert report.diagnostics


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param("numeric(8,-2)", id="negative-scale"),
        pytest.param("character varying(12)", id="length"),
    ],
)
def test_declared_type(kind: str) -> None:
    columns = parse_dump(dump(f"reading {kind}"))["samples"]
    assert columns["reading"].field_type == kind
