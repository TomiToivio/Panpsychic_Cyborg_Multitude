"""The Pages workflow must keep the guarantees that fixed the stale-deployment race (#99).

The failures this file guards against are not style: between 2026-11-17 and 2026-12-01 five Pages
runs failed with ``No artifacts named "github-pages" were found`` — the deploy step asking for an
artifact that had been uploaded but not yet registered. The fix is structural (separate jobs, a
bounded readiness wait, a published-revision check), and structure is exactly what a well-meaning
simplification erases. These tests pin it.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

yaml = pytest.importorskip("yaml")

WORKFLOW = pathlib.Path(".github/workflows/pages.yml")
RUNBOOK = pathlib.Path("docs/runbooks/PAGES_DEPLOY_RECOVERY.md")


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def steps_of(job: dict) -> list[dict]:
    return job.get("steps", [])


def step_by_name(job: dict, fragment: str) -> dict:
    for step in steps_of(job):
        if fragment.lower() in str(step.get("name", "")).lower():
            return step
    raise AssertionError(f"no step whose name contains {fragment!r} in {list(job)}")


def test_build_and_deploy_are_separate_jobs(workflow):
    """A single job gives deploy no ordering barrier; that was the original defect."""
    jobs = workflow["jobs"]

    assert "build" in jobs and "deploy" in jobs
    assert jobs["deploy"]["needs"] == "build"


def test_the_artifact_is_uploaded_in_the_build_job(workflow):
    build = workflow["jobs"]["build"]
    uploads = [s for s in steps_of(build) if "upload-pages-artifact" in str(s.get("uses", ""))]

    assert uploads, "the build job must upload the Pages artifact"


def test_a_rerun_removes_a_stale_artifact_before_uploading(workflow):
    """upload-artifact@v4 refuses to create an artifact whose name already exists in the run."""
    build = workflow["jobs"]["build"]
    cleanup = step_by_name(build, "stale artifact")

    assert "actions/artifacts" in cleanup["run"] and "-X DELETE" in cleanup["run"]
    names = [str(s.get("name", "")) for s in steps_of(build)]
    assert names.index(cleanup["name"]) < names.index(step_by_name(build, "upload site")["name"])


def test_the_deploy_job_waits_for_the_artifact_with_a_bound(workflow):
    deploy = workflow["jobs"]["deploy"]
    wait = step_by_name(deploy, "registered")

    script = wait["run"]
    assert "for attempt in $(seq 1 " in script, "the wait must be bounded, not an unbounded poll"
    assert "sleep" in script
    assert "::error::" in script, "a failure must be visible as an annotation"


def test_the_deploy_job_verifies_the_published_revision(workflow):
    """A deploy that reports success while serving an older commit is the failure being fixed."""
    deploy = workflow["jobs"]["deploy"]
    verify = step_by_name(deploy, "published site")

    script = verify["run"]
    assert "build-info.json" in script
    assert "GITHUB_SHA" in script
    assert "seq 1 " in script, "the published site is checked repeatedly, then fails"
    assert "::error::" in script

    stamp = step_by_name(workflow["jobs"]["build"], "Stamp the revision")
    assert "GITHUB_SHA" in stamp["run"], "the stamp and the check must agree on the same value"


def test_a_started_deploy_is_not_cancelled(workflow):
    """cancel-in-progress: true killed deploys mid-flight and left the site on an older revision."""
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_the_generated_stamp_is_not_committed():
    ignore = pathlib.Path(".gitignore").read_text(encoding="utf-8")

    assert "docs/build-info.json" in ignore


def test_the_recovery_runbook_exists_and_names_the_real_commands():
    text = RUNBOOK.read_text(encoding="utf-8")

    for fragment in ("gh workflow run pages.yml", "build-info.json", "No artifacts named"):
        assert fragment in text
