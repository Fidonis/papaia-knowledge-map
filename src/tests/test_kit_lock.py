"""The vendored kit wheel, kit.lock and uv.lock name the same file."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_vendored_wheel_matches_both_locks() -> None:
    lock = tomllib.loads((ROOT / "kit.lock").read_text(encoding="utf-8"))
    (entry,) = lock["files"]
    wheel = ROOT / entry["path"]
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert digest == entry["sha256"]
    assert f"papaia_kit-{lock['version']}-" in wheel.name

    uv_lock = tomllib.loads((ROOT / "src" / "uv.lock").read_text(encoding="utf-8"))
    (package,) = [p for p in uv_lock["package"] if p["name"] == "papaia-kit"]
    assert package["version"] == lock["version"]
    assert [w["hash"] for w in package["wheels"]] == [f"sha256:{digest}"]

    project = tomllib.loads((ROOT / "src" / "pyproject.toml").read_text(encoding="utf-8"))
    assert f"papaia-kit=={lock['version']}" in project["project"]["dependencies"]
    source = project["tool"]["uv"]["sources"]["papaia-kit"]["path"]
    assert (ROOT / "src" / source).resolve() == wheel.resolve()
