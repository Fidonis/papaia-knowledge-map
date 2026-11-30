"""CI workflow guard: every milestone head gets the full CI, and the image
scan keeps the vulnerability and the secret scanner on without exceptions.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
TRIVY_ACTION = "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25"

# Inputs that would narrow the scan or hide findings.
NARROWING_INPUTS = (
    "skip-dirs",
    "skip-files",
    "trivyignores",
    "secret-config",
    "trivy-config",
    "ignore-policy",
)


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML 1.1 reads the bare key `on` as boolean true.
    return workflow.get("on", workflow.get(True))


def _scan_step() -> dict:
    steps = _workflow()["jobs"]["image-scan"]["steps"]
    scans = [step for step in steps if step.get("uses") == TRIVY_ACTION]
    assert len(scans) == 1, f"expected one pinned trivy step, got {scans}"
    return scans[0]


def test_ci_runs_on_pushes_to_main_and_milestone_branches():
    triggers = _triggers(_workflow())
    assert triggers["push"]["branches"] == ["main", "releases/**"]
    assert "pull_request" in triggers


def test_image_scan_sets_both_scanners_explicitly():
    inputs = _scan_step()["with"]
    assert inputs["scanners"] == "vuln,secret"


def test_image_scan_gate_is_not_weakened():
    inputs = _scan_step()["with"]
    assert inputs["vuln-type"] == "os"
    assert inputs["severity"] == "HIGH,CRITICAL"
    assert inputs["ignore-unfixed"] is True
    assert inputs["exit-code"] == "1"
    for key in NARROWING_INPUTS:
        assert key not in inputs, f"{key} narrows the image scan"
    assert "TRIVY_SKIP_DIRS" not in _scan_step().get("env", {})
    assert not (ROOT / ".trivyignore").exists()
    assert not (ROOT / ".trivyignore.yaml").exists()


def test_image_scan_step_name_says_what_fails_it():
    name = _scan_step()["name"].lower()
    assert "debian" in name and "fixable" in name and "secret" in name


def test_image_check_runs_before_the_scan():
    steps = _workflow()["jobs"]["image-scan"]["steps"]
    runs = [index for index, step in enumerate(steps) if "check-image-packages.sh" in step.get("run", "")]
    assert len(runs) == 1
    assert runs[0] < steps.index(_scan_step())
