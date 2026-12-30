"""Compare two explicitly supplied schema artifacts without consulting a live registry."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from config import Annotation, Field, SchemaFile, get_builtin_propagation_table, validate_annotation_set
from migration.migration import (
    ColumnOperation, FieldAnnotation, GateDecision, GateViolation, OperationType,
    structural_violations,
)
from migration.pg_dump import Tables, parse_dump


class ColumnChange(BaseModel):
    model_config = ConfigDict(frozen=True)
    operation: OperationType
    table: str
    column: str
    old_type: str | None
    new_type: str | None


class ComparisonReport(BaseModel):
    model_config = ConfigDict(frozen=True)
    scope: str = "Public table column names and declared types in the supplied dumps"
    coverage: Literal["complete", "partial"]
    changes: list[ColumnChange]
    gate: Literal["BLOCKED", "HUMAN_GATE"] | None
    violations: list[GateViolation]
    diagnostics: list[str]


class _SchemaLoader(yaml.SafeLoader):
    """Reject ambiguous YAML keys before PyYAML can silently overwrite policy."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in seen:
                raise ValueError(f"duplicate or non-string YAML key at line {key_node.start_mark.line + 1}")
            seen.add(key)
        return super().construct_mapping(node, deep)


def _read(path: Path) -> str:
    if not path.is_file():
        raise ValueError(f"{path}: expected a regular file")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: expected UTF-8 text") from exc


def _dump(path: Path) -> Tables:
    content = _read(path)
    try:
        return parse_dump(content)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _check_keys(data: dict, allowed: set[str]) -> None:
    unknown = data.keys() - allowed
    if unknown:
        raise ValueError(f"unknown policy keys: {', '.join(sorted(unknown))}")


def _schema(path: Path) -> SchemaFile:
    raw = _read(path)
    try:
        data: Any = yaml.load(raw, Loader=_SchemaLoader)
        if not isinstance(data, dict):
            raise ValueError("expected a Ledger schema mapping")
        _check_keys(data, {"name", "version", "fields"})
        schema = SchemaFile.model_validate({**data, "raw_yaml": raw, "source_path": str(path)})
        if schema.version < 1 or not schema.fields:
            raise ValueError("expected a positive version and a non-empty fields list")
        for field in data["fields"]:
            _check_keys(field, set(Field.model_fields))
            for annotation in field.get("annotations", []):
                _check_keys(annotation, set(Annotation.model_fields))
        return schema
    except ValidationError as exc:
        errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        raise ValueError(f"{path}: {'; '.join(errors)}") from exc
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: invalid Ledger YAML: {exc}") from exc


def _policies(
    paths: Sequence[Path], before: Tables, after: Tables,
) -> dict[tuple[str, str], FieldAnnotation]:
    fields: dict[tuple[str, str], FieldAnnotation] = {}
    tables: set[str] = set()
    for path in paths:
        schema = _schema(path)
        if schema.name in tables or schema.name not in before:
            raise ValueError(f"{path}: duplicate or unmatched schema for table '{schema.name}'")
        tables.add(schema.name)
        columns = before[schema.name].keys() | after[schema.name].keys()
        for field in schema.fields:
            key = (schema.name, field.name)
            if key in fields or field.name not in columns:
                raise ValueError(f"{path}: duplicate or unmatched Ledger field {schema.name}.{field.name}")
            names = [annotation.name for annotation in field.annotations]
            if not field.field_type.strip() or any(not name.strip() for name in names):
                raise ValueError(f"{path}: empty field type or annotation on {schema.name}.{field.name}")
            unknown = set(names) - get_builtin_propagation_table().keys()
            if unknown:
                raise ValueError(f"{path}, {schema.name}.{field.name}: unknown annotations: {', '.join(sorted(unknown))}")
            errors = validate_annotation_set(names)
            if errors:
                raise ValueError(f"{path}, {schema.name}.{field.name}: " + "; ".join(e.message for e in errors))
            fields[key] = FieldAnnotation(
                classification_tier=field.classification.value, is_audit_field="audit_field" in names,
                is_immutable="immutable" in names, is_encrypted="encrypted_at_rest" in names,
            )
    return fields


def _changes(before: Tables, after: Tables) -> list[ColumnChange]:
    changes = []
    for table in sorted(before):
        for column in sorted(before[table].keys() | after[table].keys()):
            old = before[table].get(column)
            new = after[table].get(column)
            if old == new:
                continue
            if old is None:
                operation = OperationType.ADD_COLUMN
            elif new is None:
                operation = OperationType.DROP_COLUMN
            elif old.nullable != new.nullable:
                raise ValueError(f"{table}.{column}: changes to NOT NULL are outside the comparison scope")
            else:
                operation = OperationType.ALTER_COLUMN
            changes.append(ColumnChange(
                operation=operation, table=table, column=column,
                old_type=old.field_type if old else None, new_type=new.field_type if new else None,
            ))
    return changes


def _violations(
    changes: list[ColumnChange], policies: dict[tuple[str, str], FieldAnnotation],
) -> list[GateViolation]:
    violations = []
    for change in changes:
        annotation = policies.get((change.table, change.column))
        if annotation is None:
            continue
        op = ColumnOperation(
            op_type=change.operation, table_name=change.table, column_name=change.column,
            old_type=change.old_type, new_type=change.new_type,
        )
        violations.extend(structural_violations(op, annotation))
        if annotation.is_audit_field and change.operation == OperationType.ALTER_COLUMN:
            # constraints.yaml C004 also protects an audit column from alterations.
            violations.append(GateViolation(
                rule_id="audit_field_modify", severity=GateDecision.BLOCKED,
                table_name=change.table, column_name=change.column,
                message=f"Cannot alter audit field {change.column} on {change.table}",
                context={"is_audit_field": True},
            ))
    return violations


def compare_dumps(
    before_path: Path, after_path: Path, schema_paths: Sequence[Path] = (),
) -> ComparisonReport:
    """Return a read-only structural comparison and advisory annotation findings."""
    try:
        before, after = _dump(before_path), _dump(after_path)
        if before.keys() != after.keys():
            raise ValueError("table selection differs between dumps; table additions, drops and renames are unsupported")
        changes = _changes(before, after)
        policies = _policies(schema_paths, before, after)
    except (ValueError, OSError) as exc:
        return ComparisonReport(coverage="partial", changes=[], gate=None, violations=[], diagnostics=[str(exc)])

    violations = _violations(changes, policies)
    diagnostics = [v.message for v in violations]
    if changes:
        gate = "BLOCKED" if violations else "HUMAN_GATE"
        if not policies:
            diagnostics.append("No Ledger field policy supplied.")
        diagnostics.append("Deployment requires review of policy, data and operational context outside these artifacts.")
    else:
        gate = None
        diagnostics.append("No column name or declared type changes in the compared public tables.")
    return ComparisonReport(
        coverage="complete", changes=changes, gate=gate, violations=violations, diagnostics=diagnostics,
    )
