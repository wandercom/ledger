"""Coverage, policy binding and violation reporting for dump comparisons."""

import json
from collections import Counter
from pathlib import Path

import pytest
import yaml

from tests.migration.test_dump_compare import (
    AFTER, BEFORE, EXPECTED, assert_partial_report, column_changes, compare,
    complete_report, samples_policy,
)


def with_totals(tmp_path: Path, source: Path, columns: str) -> Path:
    dump = source.read_text(encoding="utf-8")
    footer = dump.index("--\n-- PostgreSQL database dump complete")
    table = f"CREATE TABLE public.totals (\n    {columns}\n);\n\n"
    path = tmp_path / source.name
    path.write_text(dump[:footer] + table + dump[footer:], encoding="utf-8")
    return path


def assert_refused(tmp_path: Path, after: Path, *options: str) -> None:
    result = compare(tmp_path, BEFORE, after, *options)
    assert_partial_report(result)
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["gate"] is None
    assert report["changes"] == []
    assert report["violations"] == []


@pytest.mark.parametrize("variant", ["extra-table", "not-null"])
def test_unsupported_change_refuses_entire_dump(tmp_path: Path, variant: str) -> None:
    if variant == "extra-table":
        after = with_totals(tmp_path, AFTER, "id integer")
    else:
        dump = AFTER.read_text(encoding="utf-8")
        after = tmp_path / "changed.sql"
        after.write_text(dump.replace("id integer", "id integer NOT NULL"), encoding="utf-8")
    assert_refused(tmp_path, after)


def test_both_tables_and_new_column_policy(tmp_path: Path) -> None:
    before = with_totals(tmp_path, BEFORE, "id integer")
    after = with_totals(tmp_path, AFTER, "id integer,\n    unit text")
    policy = tmp_path / "totals.yaml"
    policy.write_text(yaml.safe_dump({
        "name": "totals",
        "version": 1,
        "fields": [{
            "name": "unit", "field_type": "text", "classification": "PUBLIC",
            "nullable": True, "annotations": [{"name": "immutable"}],
        }],
    }), encoding="utf-8")
    report = complete_report(compare(tmp_path, before, after, "--schema", str(policy)))
    assert column_changes(report) == EXPECTED + Counter([
        ("ADD_COLUMN", "totals", "unit", None, "text"),
    ])
    assert report["gate"] == "HUMAN_GATE"
    assert report["violations"] == []


def test_duplicate_yaml_key(tmp_path: Path) -> None:
    policy = tmp_path / "samples.yaml"
    schema = yaml.safe_dump(samples_policy("id", "immutable"))
    policy.write_text("version: 2\n" + schema, encoding="utf-8")
    assert_refused(tmp_path, AFTER, "--schema", str(policy))


def test_disjoint_policies_for_same_table(tmp_path: Path) -> None:
    schema = samples_policy("id", "immutable")
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.write_text(yaml.safe_dump({**schema, "fields": schema["fields"][:1]}), encoding="utf-8")
    second.write_text(yaml.safe_dump({**schema, "fields": schema["fields"][1:]}), encoding="utf-8")
    assert_refused(tmp_path, AFTER, "--schema", str(first), "--schema", str(second))


@pytest.mark.parametrize(
    "annotations",
    [
        pytest.param(["immutable", "gdpr_erasable"], id="conflict"),
        pytest.param(["encrypted_at_rest"], id="missing-not-null"),
    ],
)
def test_invalid_annotations(tmp_path: Path, annotations: list[str]) -> None:
    schema = samples_policy("id", annotations[0])
    field = next(field for field in schema["fields"] if field["name"] == "id")
    field["annotations"] = [{"name": name} for name in annotations]
    policy = tmp_path / "samples.yaml"
    policy.write_text(yaml.safe_dump(schema), encoding="utf-8")
    assert_refused(tmp_path, AFTER, "--schema", str(policy))


def test_all_blocking_violations(tmp_path: Path) -> None:
    schema = samples_policy("audit_note", "audit_field")
    reading = next(field for field in schema["fields"] if field["name"] == "reading")
    reading["annotations"] = [{"name": "immutable"}]
    policy = tmp_path / "samples.yaml"
    policy.write_text(yaml.safe_dump(schema), encoding="utf-8")
    report = complete_report(compare(tmp_path, BEFORE, AFTER, "--schema", str(policy)))
    assert report["gate"] == "BLOCKED"
    assert Counter(
        (v["rule_id"], v["table_name"], v["column_name"], v["severity"])
        for v in report["violations"]
    ) == Counter([
        ("audit_field_drop", "samples", "audit_note", "BLOCKED"),
        ("immutable_modify", "samples", "reading", "BLOCKED"),
    ])
