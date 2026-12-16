"""Build inputs of the server image.

Both stages start from one base image pinned by tag and digest. The runtime
stage upgrades exactly the Debian packages whose HIGH findings have a fix
that the pinned base does not carry yet, to the exact fixed versions, with
apt's signature checks on. docker/check-image-packages.sh asserts the same
versions in a built image; its list and the Dockerfile pins stay in step.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
CHECK_SCRIPT = ROOT / "docker" / "check-image-packages.sh"

BASE_RE = re.compile(r"\Apython:3\.12-slim@sha256:[0-9a-f]{64}\Z")

# Debian 13 packages with a HIGH finding fixed in the Debian archive; the
# value is the exact fixed version from trixie-security.
FIXED = {
    "libzstd1": ("1.5.7+dfsg-1+deb13u1", "CVE-2026-124851"),
    "zlib1g": ("1:1.3.dfsg+really1.3.1-1+deb13u1", "CVE-2026-85091"),
    "libc6": ("2.41-12+deb13u6", "CVE-2026-136270"),
    "libc-bin": ("2.41-12+deb13u6", "CVE-2026-136270"),
    "libssl3t64": ("3.5.10-1~deb13u1", "CVE-2026-107494"),
    "openssl": ("3.5.10-1~deb13u1", "CVE-2026-124709"),
    "openssl-provider-legacy": ("3.5.10-1~deb13u1", "CVE-2026-107494"),
    "passwd": ("1:4.17.5-0+deb13u1", "CVE-2026-150246"),
    "login.defs": ("1:4.17.5-0+deb13u1", "CVE-2026-150246"),
}

INSECURE_APT = (
    "--allow-unauthenticated",
    "--allow-insecure-repositories",
    "--allow-releaseinfo-change",
    "--force-yes",
    "trusted=yes",
    "AllowUnauthenticated",
    "AllowInsecureRepositories",
)


def _logical_lines(text: str) -> list[str]:
    """Dockerfile instructions with continuations joined; comments kept as lines."""
    lines: list[str] = []
    current = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not current and stripped.startswith("#"):
            lines.append(stripped)
            continue
        if current and stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
            continue
        current += stripped
        if current:
            lines.append(current)
        current = ""
    if current:
        lines.append(current)
    return lines


def _stages() -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    name = None
    for line in _logical_lines(DOCKERFILE.read_text(encoding="utf-8")):
        match = re.match(r"FROM\s+(\S+)\s+AS\s+(\S+)\Z", line, re.IGNORECASE)
        if match:
            name = match.group(2)
            stages[name] = [line]
        elif name is not None:
            stages[name].append(line)
    return stages


def _from_refs() -> list[str]:
    return [
        re.match(r"FROM\s+(\S+)", stage[0], re.IGNORECASE).group(1)
        for stage in _stages().values()
    ]


def _apt_runs(stage: list[str]) -> list[str]:
    return [line for line in stage if line.startswith("RUN") and "apt-get" in line]


def _pins(text: str) -> dict[str, str]:
    return dict(re.findall(r"\b(libzstd1|zlib1g|[a-z0-9][a-z0-9.+-]*)=(\S+)", text))


def test_both_stages_use_one_base_pinned_by_tag_and_digest():
    refs = _from_refs()
    assert set(_stages()) == {"builder", "runtime"}
    for ref in refs:
        assert BASE_RE.match(ref), f"base image not pinned by tag and digest: {ref}"
    assert len(set(refs)) == 1, f"stages use different bases: {refs}"


def test_runtime_upgrades_exactly_the_fixed_packages():
    runtime = _stages()["runtime"]
    runs = _apt_runs(runtime)
    assert len(runs) == 1, f"expected one apt step in the runtime stage, got {runs}"
    run = runs[0]
    assert "apt-get update" in run
    assert re.search(r"apt-get install\s+[^&]*--only-upgrade", run)
    assert "--no-install-recommends" in run
    install = re.search(r"apt-get install\s+([^&]*)", run).group(1)
    pins = _pins(install)
    assert pins == {pkg: version for pkg, (version, _) in FIXED.items()}
    # No other package is named, only the pinned ones.
    names = [word for word in install.split() if not word.startswith("-")]
    assert sorted(names) == sorted(f"{pkg}={version}" for pkg, (version, _) in FIXED.items())
    assert "rm -rf /var/lib/apt/lists/*" in run


def test_runtime_upgrade_names_the_cve_ids():
    text = DOCKERFILE.read_text(encoding="utf-8")
    for _, cve in FIXED.values():
        assert cve in text, f"{cve} not named next to the upgrade"


def test_builder_installs_no_debian_packages():
    assert _apt_runs(_stages()["builder"]) == []


def test_apt_signature_checks_stay_on():
    text = DOCKERFILE.read_text(encoding="utf-8")
    for flag in INSECURE_APT:
        assert flag not in text


def test_user_ports_and_entrypoint_unchanged():
    runtime = _stages()["runtime"]
    users = [line for line in runtime if line.startswith("USER")]
    assert users == ["USER 999:999"]
    assert [line for line in runtime if line.startswith("EXPOSE")] == ["EXPOSE 8200"]
    assert runtime[-1] == 'CMD ["python", "main.py"]'
    # The apt step runs before the switch to the unprivileged user.
    run_index = runtime.index(_apt_runs(runtime)[0])
    assert run_index < runtime.index("USER 999:999")


def test_image_check_script_asserts_the_dockerfile_pins():
    script = CHECK_SCRIPT.read_text(encoding="utf-8")
    block = re.search(r'PINS="([^"]*)"', script)
    assert block, "PINS list missing in check-image-packages.sh"
    assert _pins(block.group(1)) == {pkg: version for pkg, (version, _) in FIXED.items()}


# Test vectors of the vendored kit that carry token-shaped example values
# (inputs a receiver must refuse). Nothing in the server or the kit reads them
# at runtime; the builder stage removes exactly these two from the installed
# package so the secret scan of the image stays on without an exception.
KIT_VECTOR_FILES = ("audit.v1.json", "correlation-id.json")
KIT_VECTORS_DIR = "papaia_kit/_data/vectors"


def _vector_removal_runs(stage: list[str]) -> list[str]:
    return [
        line
        for line in stage
        if line.startswith("RUN") and any(name in line for name in KIT_VECTOR_FILES)
    ]


def test_builder_removes_exactly_the_kit_vector_files_after_the_sync():
    builder = _stages()["builder"]
    runs = _vector_removal_runs(builder)
    assert len(runs) == 1, f"expected one step removing the kit vectors, got {runs}"
    run = runs[0]
    sync = builder.index("RUN uv sync --frozen --no-dev")
    assert builder.index(run) > sync, "vectors must be removed after the sync"
    assert KIT_VECTORS_DIR in run
    for name in KIT_VECTOR_FILES:
        assert name in run
    # The site-packages path is derived from the venv's interpreter, never
    # hard-coded to the Python minor.
    assert "sysconfig" in run and "purelib" in run
    assert not re.search(r"python3\.\d+", run)
    # A missing file fails the build: no forced or recursive removal, no
    # wildcard over the directory.
    assert not re.search(r"\brm\s+-[a-zA-Z]*[rf]", run)
    assert "*" not in run
    assert re.search(r"test -f|\[ -f", run)
    # Nothing else of the kit is removed anywhere in the Dockerfile.
    removals = [line for line in _logical_lines(DOCKERFILE.read_text("utf-8")) if "rm " in line]
    assert [line for line in removals if "papaia_kit" in line] == [run]


def test_builder_names_why_the_vectors_are_removed():
    text = DOCKERFILE.read_text(encoding="utf-8")
    comment = text[: text.index(KIT_VECTOR_FILES[0])]
    assert "test vectors" in comment.lower()
    assert "secret" in comment.lower()


def test_image_check_script_asserts_the_vectors_are_absent_and_the_kit_present():
    script = CHECK_SCRIPT.read_text(encoding="utf-8")
    block = re.search(r'KIT_VECTORS="([^"]*)"', script)
    assert block, "KIT_VECTORS list missing in check-image-packages.sh"
    assert tuple(block.group(1).split()) == KIT_VECTOR_FILES
    assert KIT_VECTORS_DIR.removeprefix("papaia_kit/") in script
    assert re.search(r'find_spec\(\\?"papaia_kit\\?"\)', script)
