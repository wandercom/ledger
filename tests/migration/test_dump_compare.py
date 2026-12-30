"""Normative CLI checks for the Factory ledger-polyglot compare contract."""

import json
import os
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from cli.cli import cli_main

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
    return run_cli(directory, "--format", "json", "migrate", "compare", str(before), str(after), *options)


def run_cli(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    assert (SOURCE / "cli").is_dir(), "Run with the candidate checkout's src/cli package"
    return subprocess.run(
        [sys.executable, "-c",
         "import sys; from cli.cli import cli_main; sys.argv[0] = 'ledger'; sys.exit(cli_main())",
         *args],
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
    assert report["gate"] == "HUMAN_GATE"
    assert report["violations"] == []


def test_same_supported_dump_has_no_structural_changes(tmp_path: Path) -> None:
    """A clean identical pair must not inherit changes from a canned report."""
    report = complete_report(compare(tmp_path, BEFORE, BEFORE))
    assert report["changes"] == []
    assert report["gate"] is None
    assert report["violations"] == []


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
        rule = "audit_field_drop" if protected_column == "audit_note" else f"{annotation}_modify"
        assert [
            (v["rule_id"], v["table_name"], v["column_name"], v["severity"])
            for v in report["violations"]
        ] == [(rule, "samples", protected_column, "BLOCKED")]
    else:
        assert report["violations"] == []
        assert report["gate"] == "HUMAN_GATE"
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


def test_unsupported_index_reports_its_location(tmp_path: Path) -> None:
    dump = BEFORE.read_text(encoding="utf-8")
    footer = dump.index("--\n-- PostgreSQL database dump complete")
    index = "CREATE INDEX samples_reading_idx ON public.samples USING btree (reading);"
    after = tmp_path / "after.sql"
    after.write_text(dump, encoding="utf-8")
    assert complete_report(compare(tmp_path, BEFORE, after))["changes"] == []

    after.write_text(dump[:footer] + index + "\n\n" + dump[footer:], encoding="utf-8")
    result = compare(tmp_path, BEFORE, after)
    assert_partial_report(result)
    line = dump[:footer].count("\n") + 1
    diagnostics = json.loads(result.stdout)["diagnostics"]
    assert any(f"{after.name}: line {line}:" in message for message in diagnostics), diagnostics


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


@pytest.mark.parametrize("typo", ["annotatons", "audit_filed", "versoin", "parmas"])
def test_unknown_policy_keys_and_annotations_are_partial(tmp_path: Path, typo: str) -> None:
    schema = samples_policy("audit_note", "audit_field")
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump(schema), encoding="utf-8")
    assert complete_report(compare(tmp_path, BEFORE, AFTER, "--schema", str(policy)))["gate"] == "BLOCKED"
    field = schema["fields"][1]
    if typo == "annotatons":
        field[typo] = field.pop("annotations")
    elif typo == "audit_filed":
        field["annotations"][0]["name"] = typo
    elif typo == "versoin":
        schema[typo] = 1
    else:
        field["annotations"][0][typo] = {}
    policy.write_text(yaml.safe_dump(schema), encoding="utf-8")
    assert_partial_report(compare(tmp_path, BEFORE, AFTER, "--schema", str(policy)))


def test_first_and_last_column(tmp_path: Path) -> None:
    dump = BEFORE.read_text(encoding="utf-8")
    start = dump.index("(", dump.index("CREATE TABLE public.samples"))
    end = dump.index(");", start)

    def table(name: str, body: str) -> Path:
        path = tmp_path / name
        path.write_text(dump[:start] + f"(\n    {body}\n" + dump[end:], encoding="utf-8")
        return path

    empty = table("empty.sql", "")
    single = table("single.sql", "id integer")
    invalid = table("invalid.sql", "id integer,")
    assert_partial_report(compare(tmp_path, single, invalid))
    assert column_changes(complete_report(compare(tmp_path, empty, single))) == Counter([
        ("ADD_COLUMN", "samples", "id", None, "integer"),
    ])
    assert column_changes(complete_report(compare(tmp_path, single, empty))) == Counter([
        ("DROP_COLUMN", "samples", "id", "integer", None),
    ])


@pytest.mark.parametrize("kind", ["timestamp(3) without time zone", "time(2) with time zone"])
def test_temporal_precision(tmp_path: Path, kind: str) -> None:
    dump = BEFORE.read_text(encoding="utf-8")
    changed = tmp_path / "changed.sql"
    changed.write_text(dump.replace("reading integer", f"reading {kind}"), encoding="utf-8")
    assert column_changes(complete_report(compare(tmp_path, BEFORE, changed))) == Counter([
        ("ALTER_COLUMN", "samples", "reading", "integer", kind),
    ])
    changed.write_text(dump.replace("reading integer", "reading time(7) with time zone"), encoding="utf-8")
    assert_partial_report(compare(tmp_path, BEFORE, changed))


def test_default_compare_output(tmp_path: Path) -> None:
    manifest = tomllib.loads((SOURCE.parent / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["project"]["scripts"]["ledger"] == "cli.cli:cli_main"
    args = ["migrate", "compare", str(BEFORE), str(AFTER)]
    result = run_cli(tmp_path, *args)
    assert result.returncode == 0, result.stderr
    invocation = CliRunner().invoke(cli_main, args)
    assert invocation.exit_code == 0
    for output in (result.stdout, invocation.output):
        assert "HUMAN_GATE" in output
        assert "audit_note" in output
        assert "reading" in output
        assert "label" in output


def test_compare_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: object) -> None:
        raise KeyboardInterrupt

    args = ["migrate", "compare", str(BEFORE), str(AFTER)]
    runner = CliRunner()
    assert runner.invoke(cli_main, args).exit_code == 0
    monkeypatch.setattr("cli.cli.compare_dumps", interrupt)
    assert runner.invoke(cli_main, args).exit_code == 130
