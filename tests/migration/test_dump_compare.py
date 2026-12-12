"""Normative CLI checks for the Factory ledger-polyglot compare contract."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

DUMPS = Path(__file__).with_name("compare_dumps")
BEFORE = DUMPS / "before.sql"
AFTER = DUMPS / "after.sql"
SOURCE = Path(__file__).resolve().parents[2] / "src"


def compare(
    directory: Path, before: Path, after: Path, *options: str,
) -> subprocess.CompletedProcess[str]:
    # Invoke the manifest's entry point in a fresh working directory and home.
    # File errors from test setup must never count as expected CLI refusals.
    assert before.is_file() and after.is_file(), "Run generate_compare_dumps.py first"
    for artifact in (before, after):
        if artifact.parent == DUMPS:
            (directory / artifact.name).write_bytes(artifact.read_bytes())
    before = directory / before.name
    after = directory / after.name
    assert (SOURCE / "cli").is_dir(), "Run with the candidate checkout's src/cli package"
    return subprocess.run(
        [sys.executable, "-c",
         "import sys; from cli.cli import cli_main; sys.argv[0] = 'ledger'; sys.exit(cli_main())",
         "--format", "json", "migrate", "compare", str(before), str(after), *options],
        cwd=directory,
        env={"HOME": str(directory), "PATH": os.defpath, "PYTHONPATH": str(SOURCE),
             "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"},
        capture_output=True, text=True, timeout=20,
    )


def complete_report(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["coverage"] == "complete"
    assert report["gate"] in (None, "HUMAN_GATE", "BLOCKED")
    assert isinstance(report["diagnostics"], list)
    assert isinstance(report["changes"], list)
    return report


def assert_partial_report(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode != 0, result.stdout
    assert result.stdout.strip(), result.stderr
    report = json.loads(result.stdout)
    assert report["coverage"] == "partial"
    assert isinstance(report["changes"], list)
    assert report["gate"] in (None, "HUMAN_GATE", "BLOCKED")
    diagnostics = report["diagnostics"]
    assert isinstance(diagnostics, list)
    assert any(
        isinstance(item, str) and item.strip() or isinstance(item, dict) and item
        for item in diagnostics
    ), diagnostics


def column_changes(report: dict) -> Counter:
    # The contract specifies the meaning of a PG type, not its alias spelling.
    def pg_type(value: str | None) -> str | None:
        if value is None:
            return None
        name = value.lower()
        return {"int": "integer", "int4": "integer", "int8": "bigint"}.get(name, name)

    return Counter(
        (row["operation"], row["table"].removeprefix("public."), row["column"],
         pg_type(row.get("old_type")), pg_type(row.get("new_type")))
        for row in report["changes"]
    )


# Applying the three ALTER TABLE statements in the producer to its CREATE
# TABLE gives precisely this multiset. id remains an integer throughout.
EXPECTED = Counter([
    ("DROP_COLUMN", "samples", "audit_note", "text", None),
    ("ALTER_COLUMN", "samples", "reading", "integer", "bigint"),
    ("ADD_COLUMN", "samples", "label", None, "text"),
])


def test_reports_each_changed_column_and_both_type_endpoints(tmp_path: Path) -> None:
    """Catches dropped, duplicated or reversed edits, including spurious edits to id."""
    report = complete_report(compare(tmp_path, BEFORE, AFTER))
    assert column_changes(report) == EXPECTED


def test_same_supported_dump_has_no_structural_changes(tmp_path: Path) -> None:
    """A clean identical pair must not inherit changes from a canned report."""
    report = complete_report(compare(tmp_path, BEFORE, BEFORE))
    assert report["changes"] == []


def samples_policy(protected_column: str, annotation: str) -> dict:
    fields = [
        {
            "name": name,
            "field_type": field_type,
            "classification": "PUBLIC",
            "nullable": True,
            "annotations": [{"name": annotation}] if name == protected_column else [],
        }
        for name, field_type in (("id", "integer"), ("audit_note", "text"), ("reading", "integer"))
    ]
    return {"name": "samples", "version": 1, "fields": fields}


@pytest.mark.parametrize(
    ("protected_column", "annotation", "blocked"),
    [
        pytest.param("id", "immutable", False, id="protected-column-unchanged"),
        pytest.param("audit_note", "audit_field", True, id="C004-audit-drop"),
        pytest.param("reading", "audit_field", True, id="C004-audit-type-change"),
        pytest.param("reading", "immutable", True, id="C005-immutable-type-change"),
    ],
)
def test_gate_applies_to_the_annotated_column_and_operation(
    tmp_path: Path, protected_column: str, annotation: str, blocked: bool,
) -> None:
    """Each blocked case has just one violation. Marking id must leave the edits unblocked."""
    policy = tmp_path / "samples.yaml"
    policy.write_text(yaml.safe_dump(samples_policy(protected_column, annotation)), encoding="utf-8")
    expected_files = {path.name: path.read_bytes() for path in (BEFORE, AFTER, policy)}
    report = complete_report(compare(tmp_path, BEFORE, AFTER, "--schema", str(policy)))
    assert column_changes(report) == EXPECTED
    if blocked:
        assert report["gate"] == "BLOCKED"
    else:
        assert report["gate"] in (None, "HUMAN_GATE")
    # Compare is advisory. A persisted plan, approval, or state directory would
    # add a workspace entry. Rewriting a dump in place would change its bytes.
    assert {entry.name for entry in tmp_path.iterdir()} == set(expected_files)
    for name, original in expected_files.items():
        assert (tmp_path / name).read_bytes() == original, name


@pytest.mark.parametrize("binding", ["missing-table", "missing-field", "conflicting-field"])
def test_supplied_policy_requires_a_unique_binding(tmp_path: Path, binding: str) -> None:
    """Guessing the target or selecting one of two conflicting field definitions is unsafe."""
    schema = samples_policy("reading", "immutable")
    reading = next(field for field in schema["fields"] if field["name"] == "reading")
    if binding == "missing-table":
        schema["name"] = "archived_samples"
    elif binding == "missing-field":
        reading["name"] = "archived_reading"
    else:
        schema["fields"].append({**reading, "field_type": "text", "annotations": []})
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump(schema), encoding="utf-8")
    assert_partial_report(compare(tmp_path, BEFORE, AFTER, "--schema", str(policy)))


@pytest.mark.parametrize(
    ("bad_side", "extra_sql"),
    [
        pytest.param("after", "CREATE TABLE public.cut_off (id integer,",
                     id="incomplete-after-a-valid-table"),
        pytest.param("before", "CREATE TABLE public.samples (id text);",
                     id="conflicting-before-table-definitions"),
        pytest.param("after", "INSERT INTO public.samples (id) VALUES (17);",
                     id="contains-data-outside-schema-only-scope"),
    ],
)
def test_unusable_structure_cannot_report_clean_equality(
    tmp_path: Path, bad_side: str, extra_sql: str,
) -> None:
    """Ignoring the extra SQL would yield a falsely complete comparison of identical tables."""
    bad = tmp_path / "bad.sql"
    dump = BEFORE.read_text(encoding="utf-8")
    footer = dump.index("--\n-- PostgreSQL database dump complete")
    bad.write_text(dump[:footer] + extra_sql + "\n\n" + dump[footer:], encoding="utf-8")
    before, after = (bad, BEFORE) if bad_side == "before" else (BEFORE, bad)
    assert_partial_report(compare(tmp_path, before, after))


@pytest.mark.parametrize("variant", ["bare-table", "missing-footer", "missing-version", "wrong-major"])
def test_valid_table_sql_needs_a_complete_pg17_dump_envelope(tmp_path: Path, variant: str) -> None:
    """Parsing the same complete CREATE TABLE on both sides cannot establish dump coverage."""
    dump = BEFORE.read_text(encoding="utf-8")
    table = dump.index("CREATE TABLE public.samples")
    footer = dump.index("--\n-- PostgreSQL database dump complete")
    variants = {
        "bare-table": dump[table:footer],
        "missing-footer": dump[:footer],
        "missing-version": "".join(line for line in dump.splitlines(keepends=True)
                                   if not line.startswith("-- Dumped ")),
        "wrong-major": dump.replace("version 17.", "version 16."),
    }
    fragment = tmp_path / "fragment.sql"
    fragment.write_text(variants[variant], encoding="utf-8")
    assert_partial_report(compare(tmp_path, BEFORE, fragment))
