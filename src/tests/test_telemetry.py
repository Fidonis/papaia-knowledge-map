"""Telemetry: useful lines, no identifiers, never a request-breaking failure."""

from __future__ import annotations

import json

from telemetry import Telemetry


def test_writes_one_jsonl_line(tmp_path):
    telemetry = Telemetry(str(tmp_path))
    telemetry.record(
        need="open invoices",
        domain="finance",
        roles=frozenset({"user", "finance"}),
        shortlist=[("erp.main", 0.8123456)],
        abstention=False,
        ambiguous=[],
    )
    files = list(tmp_path.glob("routing-*.jsonl"))
    assert len(files) == 1
    record = json.loads(files[0].read_text().strip())
    assert record["need"] == "open invoices"
    assert record["shortlist"] == [{"id": "erp.main", "score": 0.8123}]


def test_roles_are_hashed_never_listed(tmp_path):
    telemetry = Telemetry(str(tmp_path))
    telemetry.record(
        need="x",
        domain=None,
        roles=frozenset({"finance"}),
        shortlist=[],
        abstention=True,
        ambiguous=[],
    )
    raw = next(tmp_path.glob("routing-*.jsonl")).read_text()
    assert "finance" not in raw
    record = json.loads(raw.strip())
    assert len(record["roles_hash"]) == 16


def test_role_hash_is_order_independent(tmp_path):
    telemetry = Telemetry(str(tmp_path))
    telemetry.record(need="a", domain=None, roles=frozenset({"b", "a"}),
                     shortlist=[], abstention=False, ambiguous=[])
    telemetry.record(need="b", domain=None, roles=frozenset({"a", "b"}),
                     shortlist=[], abstention=False, ambiguous=[])
    lines = next(tmp_path.glob("routing-*.jsonl")).read_text().strip().splitlines()
    hashes = {json.loads(line)["roles_hash"] for line in lines}
    assert len(hashes) == 1


def test_disabled_telemetry_is_a_noop(tmp_path):
    telemetry = Telemetry(None)
    telemetry.record(need="x", domain=None, roles=frozenset(),
                     shortlist=[], abstention=False, ambiguous=[])
    assert list(tmp_path.iterdir()) == []


def test_unwritable_directory_does_not_raise(tmp_path):
    target = tmp_path / "blocked"
    target.write_text("a file where a directory should be")
    telemetry = Telemetry(str(target))
    telemetry.record(need="x", domain=None, roles=frozenset(),
                     shortlist=[], abstention=False, ambiguous=[])
