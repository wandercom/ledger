"""Compare recent backend history with an independent record of public writes."""

import json
import random
from collections import deque
from datetime import datetime, timezone
from typing import NamedTuple
from unittest.mock import patch

import pytest

from registry import (
    BackendMetadata,
    BackendType,
    DuplicateBackendError,
    SchemaParseError,
    init,
    read_changelog,
    register_backend,
    store_schema,
)


BACKENDS = ("db1", "db10", "db-1", "db_1", "d" + "0" * 63)


class Change(NamedTuple):
    sequence: int
    backend_id: str
    change_type: str
    table: str
    actor: str


def _actions(rng, registered):
    # Leave three matches followed by a newer change for a shared-prefix ID.
    yield "register", "db1"
    yield "store", "db1"
    yield "store", "db1"
    yield "register", "db10"
    yield "interrupt", "db1"

    for kind in rng.choices(
        ("register", "store", "bad_yaml", "read", "repeat", "interrupt"),
        weights=(16, 20, 5, 48, 8, 3),
        k=45,
    ):
        yield kind, rng.choice(BACKENDS if kind == "register" else registered)


def _interrupt_read(root, backend, limit):
    # Let the first row through, then interrupt the next decode.
    decode = json.loads
    calls = 0

    def interrupt(line):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise InterruptedError
        return decode(line)

    with patch.object(json, "loads", interrupt):
        with pytest.raises(InterruptedError):
            read_changelog(root, backend_id=backend, limit=limit)


@pytest.mark.parametrize("seed", range(1, 11))
def test_changelog_backend_model(tmp_path, seed):
    rng = random.Random(seed)
    init(tmp_path)
    path = tmp_path / ".ledger" / "changelog.jsonl"
    history: list[Change] = []
    registered: list[str] = []

    def check(backend_id, limit):
        matches = (
            row for row in history if not backend_id or row.backend_id == backend_id
        )
        expected = list(deque(matches, maxlen=limit or None))
        entries = read_changelog(tmp_path, backend_id=backend_id, limit=limit)
        actual = [
            Change(e.sequence, e.backend_id, e.change_type, e.table or "", e.actor)
            for e in entries
        ]
        assert actual == expected, (backend_id, limit)

    saved = b""
    for step, (kind, backend) in enumerate(_actions(rng, registered), 1):
        actor = f"test-{step}"
        before = len(history)
        if kind == "register":
            metadata = BackendMetadata(
                backend_id=backend,
                backend_type=BackendType.custom,
                owner_component="unit",
                registered_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
            )
            if backend in registered:
                with pytest.raises(DuplicateBackendError):
                    register_backend(tmp_path, metadata, actor)
            else:
                register_backend(tmp_path, metadata, actor)
                registered.append(backend)
                history.append(
                    Change(before + 1, backend, "backend_registered", "", actor)
                )
        elif kind in ("store", "bad_yaml"):
            table = rng.choice(("items", "counts"))
            if kind == "bad_yaml":
                with pytest.raises(SchemaParseError):
                    store_schema(tmp_path, backend, table, b"bad: [", actor)
            else:
                store_schema(tmp_path, backend, table, b"count: int\n", actor)
                history.append(
                    Change(before + 1, backend, "schema_added", table, actor)
                )
        else:
            limit = rng.choice((0, 1, 2, 3, 4, 5, 100))
            if kind == "interrupt":
                _interrupt_read(tmp_path, backend, limit)
                assert path.read_bytes() == saved
            elif kind == "repeat":
                check(backend, limit)
            check(backend, limit)

        current = path.read_bytes()
        assert current.startswith(saved)
        if len(history) == before:
            assert current == saved
        saved = current
        rows = [json.loads(line) for line in saved.splitlines()]
        assert [
            Change(
                r["sequence"],
                r["backend_id"],
                r["change_type"],
                r.get("table") or "",
                r["actor"],
            )
            for r in rows
        ] == history

        check("", 0)
        check(backend, 0)
        check("db100", 1)
        for key in BACKENDS:
            check(key, 2)
        assert path.read_bytes() == saved
