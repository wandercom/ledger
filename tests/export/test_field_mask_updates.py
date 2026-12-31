"""Replay column edits and check each export against the submitted snapshot."""

import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import NamedTuple

import pytest
import yaml

from export import (
    BatonExport,
    ExportResultBaton,
    ExportViolationSeverity,
    PropagationEntry,
    export_baton,
    yaml_dump,
)


SEEDS = (0, 1, 2, 3, 4, 5, 6, 7, 72, 87)
FIELDS = ("rows.code", "rows.tag", "rows.detail.code", "sums.amount", "sums.code")
ODDS = {
    "protect": 18, "publish": 11, "rename": 7, "drop": 7,
    "retype": 7, "canary": 6, "custom": 6, "reverse": 5,
    "clear": 3, "duplicate": 6, "no_owner": 4, "no_generator": 4,
    "no_metadata": 4, "bad_canary": 4, "interrupt": 4, "parallel": 4,
}


class Column(NamedTuple):
    sensitive: bool
    field_type: str = "string"
    canary: bool = False
    custom: bool = False

    @property
    def generator(self):
        if not self.sensitive:
            return "stdlib.random"
        return "faker.pystr" if self.field_type == "string" else "faker.pyint"

    def expected_node(self, field):
        masks = (field,) if self.sensitive else ()
        eligible = (field,) if self.canary and self.field_type == "string" else ()
        return field.split(".")[0], self.generator, masks, eligible


class Action(NamedTuple):
    kind: str
    field: str = ""


def _alternate(field):
    return field.removesuffix("_new") if field.endswith("_new") else field + "_new"


def _draw(rng, table):
    kind = rng.choices(list(ODDS), weights=list(ODDS.values()))[0]
    if kind in ("protect", "publish"):
        return Action(kind, rng.choice(FIELDS))
    if kind in ("reverse", "clear", "no_owner", "no_generator", "interrupt"):
        return Action(kind)
    fields = list(table)
    if kind in ("duplicate", "no_metadata", "bad_canary", "canary", "custom"):
        fields = [f for f in fields if table[f].sensitive]
    if kind == "canary":
        fields = [f for f in fields if table[f].field_type == "string"]
    if kind == "rename":
        fields = [f for f in fields if _alternate(f) not in table]
    return Action(kind, rng.choice(fields) if fields else "")


def _edit(table, action):
    kind, field = action
    if kind == "clear":
        table.clear()
    elif kind in ("protect", "publish") or (kind == "parallel" and field):
        old = table.get(field, Column(False))
        sensitive = not old.sensitive if kind == "parallel" else kind == "protect"
        if sensitive:
            table[field] = old._replace(sensitive=True)
        else:
            table[field] = Column(False, old.field_type)
    elif field:
        col = table[field]
        if kind == "drop":
            del table[field]
        elif kind == "rename":
            table[_alternate(field)] = table.pop(field)
        elif kind == "retype":
            new_type = "integer" if col.field_type == "string" else "string"
            table[field] = col._replace(field_type=new_type, canary=False)
        elif kind == "canary":
            table[field] = col._replace(canary=not col.canary)
        elif kind == "custom":
            table[field] = col._replace(custom=not col.custom)


def _entries(table, action):
    rows = []
    for field, col in table.items():
        owner = field.split(".")[0]
        if not col.sensitive:
            tier, primary = "PUBLIC", "open_field"
        elif owner == "rows":
            tier, primary = "PII", "pii_field"
        else:
            tier, primary = "FINANCIAL", "amount_rule"
        for key in ([primary, "extra_rule"] if col.custom else [primary]):
            target = field == action.field and key == primary
            invalid = field == action.field and action.kind == "bad_canary"
            incomplete = target and action.kind == "no_metadata"
            rule = {"tier": tier, "requires_masking": col.sensitive}
            if not incomplete and action.kind != "no_owner":
                rule["owner"] = owner
            if not incomplete and action.kind != "no_generator":
                rule["mock_generator"] = "faker.pyint" if invalid else col.generator
            if col.sensitive:
                rule["canary_eligible"] = invalid or col.canary
            entry = PropagationEntry(
                field_ref=field, annotation_key=key, rule=rule,
                field_type="integer" if invalid else col.field_type, component_id=owner,
            )
            rows.append(entry)
            if target and action.kind == "duplicate":
                rows.append(entry.model_copy(deep=True))
    return rows


class InterruptedRead(KeyboardInterrupt):
    pass


class InterruptedTable(list[PropagationEntry]):
    def __iter__(self):
        yield self[0]
        raise InterruptedRead


class ConcurrentTable(list[PropagationEntry]):
    def __init__(self, rows, gate):
        super().__init__(rows)
        self.gate = gate
        self.read = False

    def _wait_once(self):
        # Retries and later assertions read the same list without a partner.
        if not self.read:
            self.gate.wait()
            self.read = True

    def __len__(self):
        size = super().__len__()
        if size == 0:  # Empty tables are rejected before iteration.
            self._wait_once()
        return size

    def __iter__(self):
        yield from super().__iter__()
        self._wait_once()

    def export(self, *, expect_output=False):
        try:
            result = export_baton(self)
            assert self.read, "export returned without reading the table"
            if expect_output:
                assert result.output is not None, result.violations
            return result
        except BaseException:
            # An early error in one caller must release the other caller.
            self.gate.abort()
            raise


class Submission(NamedTuple):
    label: str
    table: dict[str, Column]
    action: Action
    rows: list[PropagationEntry]
    result: ExportResultBaton
    snapshot: ExportResultBaton
    retry: ExportResultBaton


def _submit(label, table, action, gate=None):
    rows = _entries(table, action)
    if action.kind == "interrupt" and rows:
        with pytest.raises(InterruptedRead):
            export_baton(InterruptedTable(rows))
    if gate is not None:
        rows = ConcurrentTable(rows, gate)
        result = rows.export()
    else:
        result = export_baton(rows)
    snapshot = result.model_copy(deep=True)
    retry = export_baton(rows[::-1] if action.kind == "reverse" else rows)
    return Submission(label, table, action, rows, result, snapshot, retry)


@pytest.fixture(scope="module")
def submissions():
    # Finish every edit even when an earlier submission violates a contract.
    history = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for seed in SEEDS:
            rng = random.Random(seed)
            table = {}
            for step in range(1, 51):
                action = _draw(rng, table)
                label = f"seed {seed}, step {step}, {action.kind}"
                before = table.copy()
                _edit(table, action)
                if action.kind == "parallel":
                    gate = Barrier(2)
                    left = pool.submit(_submit, label + " before", before, action, gate)
                    right = pool.submit(_submit, label + " after", table.copy(), action, gate)
                    history.extend((left.result(), right.result()))
                else:
                    history.append(_submit(label, table.copy(), action))
    return history


def test_retries_preserve_each_snapshot(submissions):
    for case in submissions:
        assert case.rows == _entries(case.table, case.action), case.label
        assert case.result == case.snapshot == case.retry, case.label


@pytest.mark.parametrize("overlap", [False, True], ids=["serial", "overlapping"])
def test_custom_rules_stay_with_their_export(overlap, monkeypatch):
    owners = ("a", "b")
    gate = Barrier(2)

    def entry(owner):
        return PropagationEntry(
            field_ref=f"{owner}.tag", annotation_key="custom", component_id=owner,
            field_type="string", rule={
                "owner": owner, "mock_generator": "faker.pystr", "tier": "PII",
                "requires_masking": True, "canary_eligible": True,
            },
        )

    snapshots = [export_baton([entry(owner)]).model_copy(deep=True) for owner in owners]

    # Also overlap the calls after traversal, when both node lists are populated.
    def build_output(**kwargs):
        gate.wait()
        return BatonExport(**kwargs)

    if overlap:
        monkeypatch.setattr("export.export.BatonExport", build_output)

    def export(row):
        if overlap:
            return ConcurrentTable([row], gate).export(expect_output=True)
        return export_baton([row])

    with ThreadPoolExecutor(max_workers=2 if overlap else 1) as pool:
        results = list(pool.map(export, [entry(owner) for owner in owners]))
    for owner, result in zip(owners, results, strict=True):
        assert result.output is not None
        assert len(result.output.egress_nodes) == 1
        node = result.output.egress_nodes[0]
        assert node.owner == owner
        assert node.mock_generator == "faker.pystr"
        assert node.masked_fields == [f"{owner}.tag"]
        assert node.canary_eligible_fields == [f"{owner}.tag"]
    assert results == snapshots


def test_masks_and_canaries_follow_column_edits(submissions):
    for case in submissions:
        output = case.snapshot.output
        if output is None:
            continue
        expected = Counter(
            col.expected_node(field)
            for field, col in case.table.items() for _ in range(1 + col.custom)
        )
        # A repeated rule can be coalesced or given a distinct node.
        allowed = [expected]
        if case.action.kind == "duplicate" and case.action.field:
            field = case.action.field
            repeated = case.table[field].expected_node(field)
            allowed.append(expected + Counter([repeated]))
        actual = Counter(
            (node.owner, node.mock_generator, tuple(node.masked_fields),
             tuple(node.canary_eligible_fields))
            for node in output.egress_nodes
        )
        assert actual in allowed, case.label


def test_sorted_unique_node_ids_even_for_repeated_rules(submissions):
    failures = []
    for case in submissions:
        if case.snapshot.output is not None:
            ids = [node.id for node in case.snapshot.output.egress_nodes]
            if ids != sorted(set(ids)):
                failures.append(f"{case.label} returned {ids}")
    assert not failures, f"{len(failures)} ID violations\n" + "\n".join(failures)


def test_all_rule_problems_reported_before_output(submissions):
    missing = []
    for case in submissions:
        result = case.snapshot
        errors = [v for v in result.violations if v.severity == ExportViolationSeverity.ERROR]
        assert (result.output is None) == bool(errors), case.label
        # TestExportBaton requires errors for empty input, missing generators
        # and non-string canaries, despite the milder severities in the interface.
        invalid = not case.rows
        for row in case.rows:
            problems = [key for key in ("owner", "mock_generator") if key not in row.rule]
            if row.field_type != "string" and row.rule.get("canary_eligible"):
                problems.append("canary")
            if not problems:
                continue
            invalid = True
            messages = [
                v.message.lower() for v in result.violations
                if v.field_path == row.field_ref and v.annotation_key == row.annotation_key
            ]
            for problem in problems:
                if not any(problem in message for message in messages):
                    missing.append(
                        f"{case.label} {row.field_ref}:{row.annotation_key} "
                        f"missing {problem}, got {messages}"
                    )
        if invalid:
            assert result.output is None, case.label
        elif not (case.action.kind == "duplicate" and case.action.field):
            assert result.output is not None, case.label
    assert not missing, f"{len(missing)} missing diagnostics\n" + "\n".join(missing)


def test_yaml_matches_each_snapshot_in_model_order(submissions):
    for case in submissions:
        output = case.result.output
        if output is None:
            continue
        text = yaml_dump(output)
        assert yaml_dump(output) == text, case.label
        assert case.retry.output is not None, case.label
        assert yaml_dump(case.retry.output) == text, case.label
        parsed = yaml.safe_load(text)
        assert parsed == output.model_dump(exclude_none=True), case.label
        for item, node in zip(parsed["egress_nodes"], output.egress_nodes, strict=True):
            assert list(item) == list(node.model_dump()), case.label
