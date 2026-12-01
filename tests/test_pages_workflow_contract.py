"""The Pages workflow must keep the guarantees that fixed the stale-deployment race (#99).

The failures this file guards against are not style: between 2026-11-17 and 2026-12-01 five Pages
runs failed with ``No artifacts named "github-pages" were found`` — the deploy step asking for an
artifact that had been uploaded but not yet registered. The fix is structural (separate jobs, a
bounded readiness wait, a published-revision check), and structure is exactly what a well-meaning
simplification erases. These tests pin it.

The checks read the workflow as text on purpose: the repository does not depend on a YAML parser in
its test environment, and a missing optional dependency must not silently skip a guard that exists to
prevent a live deployment failure.
"""

from __future__ import annotations

import pathlib
import re

WORKFLOW = pathlib.Path(".github/workflows/pages.yml")
RUNBOOK = pathlib.Path("docs/runbooks/PAGES_DEPLOY_RECOVERY.md")


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def job_block(name: str) -> str:
    """The text of one job, from its line to the next top-level job."""
    text = workflow_text()
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z-]+:\n|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, f"job {name!r} not found"
    return match.group(1)


def step_block(job: str, fragment: str) -> str:
    """The text of one step, from its name line to the next step or the end of the job."""
    block = job_block(job)
    match = re.search(
        rf"^      - name: [^\n]*{re.escape(fragment)}[^\n]*\n(.*?)(?=^      - name: |\Z)",
        block,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"no step containing {fragment!r} in job {job!r}"
    return match.group(1)


def test_build_and_deploy_are_separate_jobs():
    """A single job gives deploy no ordering barrier; that was the original defect."""
    text = workflow_text()

    assert re.search(r"^  build:\n", text, re.MULTILINE)
    assert re.search(r"^  deploy:\n", text, re.MULTILINE)
    assert re.search(r"^\s+needs: build$", job_block("deploy"), re.MULTILINE)


def test_the_artifact_is_uploaded_in_the_build_job():
    upload = step_block("build", "Upload site")

    assert "actions/upload-pages-artifact" in upload


def test_a_rerun_removes_a_stale_artifact_before_uploading():
    """upload-artifact@v4 refuses to create an artifact whose name already exists in the run."""
    cleanup = step_block("build", "stale artifact")

    assert "actions/artifacts" in cleanup and "-X DELETE" in cleanup
    job = job_block("build")
    assert job.index("stale artifact") < job.index("Upload site")


def test_the_deploy_job_waits_for_the_artifact_with_a_bound():
    wait = step_block("deploy", "registered")

    assert "for attempt in $(seq 1 " in wait, "the wait must be bounded, not an unbounded poll"
    assert "sleep" in wait
    assert "::error::" in wait, "a failure must be visible as an annotation"


def test_the_deploy_job_verifies_the_published_revision():
    """A deploy that reports success while serving an older commit is the failure being fixed."""
    verify = step_block("deploy", "published site")
    stamp = step_block("build", "Stamp the revision")

    assert "build-info.json" in verify and "build-info.json" in stamp
    assert "GITHUB_SHA" in verify and "GITHUB_SHA" in stamp
    assert "seq 1 " in verify, "the published site is checked repeatedly, then fails"
    assert "::error::" in verify


def test_a_started_deploy_is_not_cancelled():
    """cancel-in-progress: true killed deploys mid-flight and left the site on an older revision."""
    assert re.search(r"cancel-in-progress:\s*false", workflow_text())


def test_the_generated_stamp_is_not_committed():
    ignore = pathlib.Path(".gitignore").read_text(encoding="utf-8")

    assert "docs/build-info.json" in ignore
    assert not pathlib.Path("docs/build-info.json").exists(), "the stamp is generated, never committed"


def test_the_recovery_runbook_exists_and_names_the_real_commands():
    text = RUNBOOK.read_text(encoding="utf-8")

    for fragment in ("gh workflow run pages.yml", "build-info.json", "No artifacts named"):
        assert fragment in text
