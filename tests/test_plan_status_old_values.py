import json

from migration import (
    ApprovalRecord, GateDecision, GateViolation, PlanStatus, SchemaDiff,
    approve_plan, create_plan, load_plan,
)


def test_legacy_plan_statuses_read_as_members_and_write_lowercase(tmp_path):
    diff = SchemaDiff(
        entries=[], affected_tables=[], source_path="change.sql", source_hash="a" * 64,
    )
    review = GateViolation(
        rule_id="review", severity=GateDecision.HUMAN_GATE,
        table_name="items", column_name="id", message="Review required",
    )
    plan = create_plan(diff, [review], None, str(tmp_path))
    path = tmp_path / f"{plan.plan_id}.json"
    data = json.loads(path.read_text())
    assert data["status"] == "pending"

    def load_legacy_status(old_value):
        data["status"] = old_value
        path.write_text(json.dumps(data))
        return load_plan(plan.plan_id, str(tmp_path)).status

    assert load_legacy_status("APPROVED") is PlanStatus.approved
    assert load_legacy_status("REJECTED") is PlanStatus.rejected
    assert load_legacy_status("PENDING") is PlanStatus.pending
    approve_plan(plan.plan_id, "reviewer", "review-1", "Checked", str(tmp_path))
    assert json.loads(path.read_text())["status"] == "approved"
    record = json.loads((tmp_path / "changelog.jsonl").read_text())
    assert record["new_status"] == "approved"
    record["new_status"] = "APPROVED"
    assert ApprovalRecord.model_validate(record).new_status is PlanStatus.approved
