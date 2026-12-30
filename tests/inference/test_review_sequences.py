"""Offline reviews of inferred fields before a schema is adopted."""

import random
import sys
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

import registry
from cli import cli_main
from inference import inference


# Quoted identifiers can differ by just one whitespace character.
QUOTED = ("a b", "a\tb", "a\nb", "a  b", "a\x85 b", 'a"b')
CATALOGS = {
    "quoted": [(name, "text", "YES", None) for name in QUOTED],
    "refresh": [
        ("id", "uuid", "NO", None),
        ("email", "character varying", "NO", 255),
    ],
    "empty": [],
}
FIELDS = {
    "quoted": [
        {"name": name, "field_type": "text", "nullable": True, "classification": "PUBLIC"}
        for name in QUOTED
    ],
    "refresh": [
        {"name": "id", "field_type": "uuid", "nullable": False,
         "classification": "PUBLIC", "annotations": ["primary_key", "immutable"]},
        {"name": "email", "field_type": "varchar(255)", "nullable": False,
         "classification": "PII", "annotations": ["pii_field", "gdpr_erasable"]},
    ],
    "empty": [],
}


@pytest.fixture
def review(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    def invoke(*args):
        return runner.invoke(cli_main, ["--config", "ledger.yaml", *args])

    assert invoke("init").exit_code == 0
    for name, kind in [("draft_db", "postgres"), ("archive", "sqlite")]:
        result = invoke("backend", "add", name, "--type", kind, "--owner", "core")
        assert result.exit_code == 0, result.output
    registry.store_schema(tmp_path, "draft_db", "items", b"fields: []\n", "core")
    return invoke


def snapshot(root):
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*") if path.is_file()
    }


class OperationalError(Exception):
    """The driver lost the connection while reading the catalog."""


def infer(columns, *, second=None):
    driver = MagicMock()
    driver.Error = driver.OperationalError = OperationalError
    connection = driver.connect.return_value
    cursor = connection.cursor.return_value
    if second is None:
        cursor.fetchall.side_effect = [[("items",)], columns]
    else:
        cursor.fetchall.side_effect = [[("items",), ("users",)], columns, second]
    with patch.dict(sys.modules, {"psycopg2": driver}):
        try:
            return inference.infer_schema(
                "draft_db", "postgres", {"connection_string": "offline"},
            )
        finally:
            driver.connect.assert_called_once()
            connection.close.assert_called_once()


def check_draft(text, catalog, marked):
    marker = {"_confidence": "draft"} if marked else {}
    fields = [{**field, **marker} for field in FIELDS[catalog]]
    data = yaml.safe_load(text)
    if catalog == "quoted":
        assert tuple(f["name"] for f in data["tables"][0]["fields"]) == QUOTED
    assert data == {
        "backend_id": "draft_db",
        "backend_type": "postgres",
        "tables": [{"name": "items", "fields": fields, **marker}],
        **marker,
    }


def test_quoted_names_before_serialization(review):
    names = ["a b", "a\x85b"]
    draft = infer([(name, "text", "YES", None) for name in names])
    assert [field.name for field in draft.tables[0].fields] == names


@pytest.mark.parametrize("seed", range(10))
def test_review_sequence(seed, review, tmp_path):
    original = snapshot(tmp_path / ".ledger")
    output = tmp_path / "review.yaml"
    saved = None
    catalog = "quoted"
    draft = infer(CATALOGS[catalog])
    actions = ["refresh", "quoted", "empty", "plain", "marked", "repeat", "save", "reread"]
    for action in random.Random(seed).choices(actions, k=50):
        if action in CATALOGS:
            catalog = action
            draft = infer(CATALOGS[catalog])
        elif action == "reread" and saved is not None:
            check_draft(output.read_bytes(), saved, True)
        else:
            marked = action != "plain"
            text = inference.schema_to_yaml(draft, show_confidence=marked)
            check_draft(text, catalog, marked)
            if action == "repeat":
                check_draft(inference.schema_to_yaml(draft), catalog, False)
                assert inference.schema_to_yaml(draft, show_confidence=True) == text
            elif action == "save":
                output.write_text(text)
                saved = catalog
                check_draft(output.read_bytes(), saved, True)

        assert snapshot(tmp_path / ".ledger") == original


def test_registered_backend_diagnostics(review, tmp_path):
    original = snapshot(tmp_path)
    backends = {b.backend_id: b.backend_type.value for b in registry.list_backends(tmp_path)}
    assert backends == {"archive": "sqlite", "draft_db": "postgres"}
    with pytest.raises(inference.MissingDependencyError, match="sqlite3") as error:
        inference.infer_schema("archive", backends["archive"], {})
    assert error.value.backend_type == "sqlite"
    with pytest.raises(inference.InferenceError, match="connection_string"):
        inference.infer_schema("draft_db", backends["draft_db"], {})
    assert snapshot(tmp_path) == original


def test_interrupted_command_preserves_output(review, tmp_path):
    (tmp_path / "review.yaml").write_text("tables: []\n")
    original = snapshot(tmp_path)
    with patch("cli.config.load_config", side_effect=KeyboardInterrupt):
        result = review("schema", "infer", "draft_db", "--output", "review.yaml")
    assert result.exit_code == 130
    assert snapshot(tmp_path) == original


def test_interrupted_query_closes_connection_without_adoption(review, tmp_path):
    original = snapshot(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        infer(KeyboardInterrupt())
    assert snapshot(tmp_path) == original


def test_disconnected_query_reports_loss_without_adoption(review, tmp_path):
    original = snapshot(tmp_path)
    with pytest.raises(Exception, match="connection lost"):
        infer(OperationalError("connection lost during column query"))
    assert snapshot(tmp_path) == original


@pytest.mark.parametrize("marked", [False, True])
def test_two_tables_survive_review(marked, review):
    draft = infer(CATALOGS["quoted"], second=CATALOGS["refresh"])
    data = yaml.safe_load(inference.schema_to_yaml(draft, show_confidence=marked))
    marker = {"_confidence": "draft"} if marked else {}
    assert data["tables"] == [
        {
            "name": name,
            "fields": [{**field, **marker} for field in FIELDS[catalog]],
            **marker,
        }
        for name, catalog in [("items", "quoted"), ("users", "refresh")]
    ]


def test_second_table_disconnect_rejects_partial_draft(review, tmp_path):
    original = snapshot(tmp_path)
    loss = OperationalError("connection lost during column query")
    with pytest.raises(Exception, match="connection lost"):
        infer(CATALOGS["quoted"], second=loss)
    assert snapshot(tmp_path) == original
