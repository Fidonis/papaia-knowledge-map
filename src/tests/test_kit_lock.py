"""Kit drift check: the vendored papaia-kit is the kit release v0.5.0.

kit.lock, the files under vendor/papaia-kit/, src/pyproject.toml and
src/uv.lock name the same release build, and no file outside CHANGELOG.md
names a superseded kit build.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Release build record of the kit release v0.5.0 (kit.lock and SHA256SUMS of
# the GitHub release, built from the tagged commit below). The repository
# vendors the wheel and the kit's LICENSE.
FINAL_KIT = {
    "version": "0.5.0",
    "commit": "6ca6c8a91867895c4e6a6b13b1eb94abf8d2682a",
    "source_date_epoch": 1797984482,
    "files": {
        "papaia_kit-0.5.0-py3-none-any.whl": (
            "8b812f9b704752923124ad444800136f05f9de0a88ea20ed743c5a3552ce09ef"
        ),
    },
}
WHEEL = "papaia_kit-0.5.0-py3-none-any.whl"

# Kit builds superseded by the release v0.5.0: the release vendored before it,
# the two local cuts and the two earlier builds of that release. The guard
# must not name them itself, so the versions are composed and the commits are
# kept as SHA-256 of their 7-character prefixes.
SUPERSEDED_VERSIONS = tuple(f"0.1.{patch}" for patch in (0, 1, 2))
SUPERSEDED_COMMIT_PREFIXES = {
    "a354052eb8900a0f8a6788abd69e46df04e1199c8338466625de567d46daa15e",  # internal cut
    "12b25f133ecfb899fd923c3fb46db17a6a6f408704581d6ac35c879b0f190589",  # earlier 0.1.0 build
    "2703f095a87c30eb676b0817d5d5cad088de08963b6c6e9ae6732c8301e42ed0",  # later 0.1.0 build
    "9c213f58a88f181029378c04c6cb68e0c15e6f3330b13d5a54be66dc5bb3bed9",  # release 0.1.0
}
SUPERSEDED_KIT_VERSION = re.compile(
    r"(?:papaia[-_]kit|platform-kit)\W{0,4}(?:==|/|-|\s|\||=\")*\s*v?(?:"
    + "|".join(re.escape(version) for version in SUPERSEDED_VERSIONS)
    + r")\b"
)
HEX_WORD = re.compile(r"\b[0-9a-f]{7,40}\b")


def _toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _names_superseded_commit(line: str) -> bool:
    return any(
        hashlib.sha256(word[:7].encode()).hexdigest() in SUPERSEDED_COMMIT_PREFIXES
        for word in HEX_WORD.findall(line)
    )


def test_kit_lock_pins_the_kit_release_0_5_0() -> None:
    """kit.lock equals the release build record of the kit release v0.5.0."""
    lock = _toml(ROOT / "kit.lock")
    assert lock["version"] == FINAL_KIT["version"]
    assert lock["commit"] == FINAL_KIT["commit"]
    assert lock["source_date_epoch"] == FINAL_KIT["source_date_epoch"]
    assert {entry["name"]: entry["sha256"] for entry in lock["files"]} == FINAL_KIT["files"]
    for entry in lock["files"]:
        assert entry["path"] == f"vendor/papaia-kit/{lock['version']}/{entry['name']}"


def test_vendored_files_match_the_final_record() -> None:
    """Every file under vendor/papaia-kit/ belongs to the kit release v0.5.0."""
    vendor = ROOT / "vendor" / "papaia-kit"
    assert sorted(p.name for p in vendor.iterdir()) == [FINAL_KIT["version"]]
    folder = vendor / FINAL_KIT["version"]
    assert sorted(p.name for p in folder.iterdir()) == sorted([*FINAL_KIT["files"], "LICENSE"])
    for name, digest in FINAL_KIT["files"].items():
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest, name


def test_vendored_wheel_matches_pyproject_and_uv_lock() -> None:
    """src/pyproject.toml and src/uv.lock bind the vendored wheel of kit.lock."""
    lock = _toml(ROOT / "kit.lock")
    wheel = ROOT / "vendor" / "papaia-kit" / lock["version"] / WHEEL
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()

    uv_lock = _toml(ROOT / "src" / "uv.lock")
    (package,) = [p for p in uv_lock["package"] if p["name"] == "papaia-kit"]
    assert package["version"] == lock["version"]
    assert package["source"] == {"path": f"../vendor/papaia-kit/{lock['version']}/{WHEEL}"}
    assert [w["hash"] for w in package["wheels"]] == [f"sha256:{digest}"]

    project = _toml(ROOT / "src" / "pyproject.toml")
    assert f"papaia-kit=={lock['version']}" in project["project"]["dependencies"]
    source = project["tool"]["uv"]["sources"]["papaia-kit"]["path"]
    assert (ROOT / "src" / source).resolve() == wheel.resolve()


def test_kit_license_ships_next_to_the_wheel() -> None:
    """The kit is MIT licensed: its LICENSE lies next to the wheel, it has no NOTICE."""
    folder = ROOT / "vendor" / "papaia-kit" / FINAL_KIT["version"]
    info = f"papaia_kit-{FINAL_KIT['version']}.dist-info"
    with zipfile.ZipFile(folder / WHEEL) as archive:
        names = archive.namelist()
        assert (folder / "LICENSE").read_bytes() == archive.read(f"{info}/licenses/LICENSE")
        metadata = archive.read(f"{info}/METADATA").decode("utf-8")
    assert "License-Expression: MIT" in metadata.splitlines()
    assert not any(name.endswith("/NOTICE") for name in names)


def test_third_party_licenses_name_the_kit_under_mit() -> None:
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in (ROOT / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("| papaia-kit ")
    ]
    assert [row[:3] for row in rows] == [["papaia-kit", FINAL_KIT["version"], "MIT"]]


def _text_files():
    skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or skip_dirs.intersection(rel.parts):
            continue
        if rel.parts[:2] == ("vendor", "papaia-kit") or rel.as_posix() == "CHANGELOG.md":
            continue
        try:
            yield rel, path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue


def test_no_file_names_a_superseded_kit() -> None:
    """Outside CHANGELOG.md no file names a superseded kit version or commit."""
    found = []
    for rel, text in _text_files():
        for number, line in enumerate(text.splitlines(), 1):
            if _names_superseded_commit(line) or SUPERSEDED_KIT_VERSION.search(line):
                found.append(f"{rel}:{number}: {line.strip()}")
    assert found == []


@pytest.mark.parametrize("version", SUPERSEDED_VERSIONS)
def test_superseded_kit_pattern_finds_the_old_spellings(version: str) -> None:
    for line in (
        f'"papaia-kit=={version}",',
        f"vendor/papaia-kit/{version}/papaia_kit-{version}-py3-none-any.whl",
        f"| papaia-kit | {version} | MIT |",
        f"(`papaia-kit` {version}, vendored)",
        f"papaia-kit v{version}",
    ):
        assert SUPERSEDED_KIT_VERSION.search(line), line
    for line in (
        f'"papaia-kit=={FINAL_KIT["version"]}",',
        f"| mdurl | {version} | MIT |",
    ):
        assert not SUPERSEDED_KIT_VERSION.search(line), line


def test_superseded_commit_check_keeps_the_final_commit() -> None:
    assert len(SUPERSEDED_COMMIT_PREFIXES) == 4
    assert not _names_superseded_commit(f'commit = "{FINAL_KIT["commit"]}"')
    assert not _names_superseded_commit(FINAL_KIT["files"][WHEEL])
