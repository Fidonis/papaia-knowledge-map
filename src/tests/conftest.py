"""Shared fixtures: a rendered map on disk, built per test from plain dicts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from mapstore.loader import MapStore

NOW = datetime(2026, 11, 13, 12, 0, 0, tzinfo=UTC)


def source_dict(source_id: str, **overrides) -> dict:
    base = {
        "id": source_id,
        "system": source_id.replace(".", " ").title(),
        "coverage": f"Everything about {source_id}",
        "topics": [],
        "not_covered": [],
        "example_queries": [],
        "required_roles": [],
        "generated_at": NOW.isoformat(),
        "valid_until": (NOW + timedelta(days=7)).isoformat(),
        "content_hash": f"sha256:{source_id}",
        "access": {"mcp_server": source_id.split(".")[0], "key_tools": ["search"]},
    }
    base.update(overrides)
    return base


@pytest.fixture
def make_map(tmp_path: Path):
    """Write manifests to a temp map dir and return a MapStore over it."""

    def _make(sources: list[dict]) -> MapStore:
        manifest_dir = tmp_path / "manifests"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        index = {"generated_at": NOW.isoformat(), "sources": []}
        for data in sources:
            (manifest_dir / f"{data['id']}.yaml").write_text(
                yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )
            index["sources"].append({"id": data["id"], "system": data.get("system", "")})
        (tmp_path / "index.yaml").write_text(
            yaml.safe_dump(index, sort_keys=False), encoding="utf-8"
        )
        return MapStore(tmp_path)

    return _make
