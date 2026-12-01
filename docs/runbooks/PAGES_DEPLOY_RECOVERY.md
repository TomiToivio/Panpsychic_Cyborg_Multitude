# Recovering a stale or failed Pages deployment

The published site is `https://tomitoivio.github.io/Panpsychic_Cyborg_Multitude/`, deployed from the
`Deploy PCM to GitHub Pages` workflow (`pages.yml`). This runbook covers the failure this repository
actually hit: a report pushed to `main` that the site did not serve (#99).

## Symptom 1: "No artifacts named github-pages were found for this workflow run"

Seen five times in thirty-three runs between 2026-11-17 and 2026-12-01.

**What it meant.** The upload step succeeded but the deploy step asked GitHub for the artifact before
artifact registration had completed. Because both steps were in one job, there was no ordering
barrier and no wait.

**What the workflow does now.** Build and deploy are separate jobs (`needs: build`), and the deploy
job polls for the artifact for up to two minutes. If the artifact never appears, the run fails with
the run URL and a pointer to this page — instead of a message that reads like a missing upload.

**Recovery.**

```bash
# 1. Is the artifact there now, for that run?
gh api "repos/TomiToivio/Panpsychic_Cyborg_Multitude/actions/runs/<RUN_ID>/artifacts" \
  --jq '.artifacts[] | "\(.name) \(.expired) \(.size_in_bytes)"'

# 2. Re-run the failed jobs (rerun is safe: the build deletes a stale artifact with the same name first)
gh run rerun <RUN_ID> --repo TomiToivio/Panpsychic_Cyborg_Multitude --failed
```

If the re-run fails the same way, deploy the current `main` directly:

```bash
gh workflow run pages.yml --repo TomiToivio/Panpsychic_Cyborg_Multitude --ref main
gh run watch "$(gh run list --workflow pages.yml --repo TomiToivio/Panpsychic_Cyborg_Multitude --limit 1 --json databaseId --jq '.[0].databaseId')"
```

## Symptom 2: the site serves an older report than `main`

**Diagnose before recovering.** The site carries a stamp: `/build-info.json`.

```bash
curl -fsS "https://tomitoivio.github.io/Panpsychic_Cyborg_Multitude/build-info.json?v=$(date +%s)"
# {"commit": "...", "run_id": "...", "run_attempt": "...", "built_at": "..."}

git rev-parse main            # compare with "commit"
```

- **Same commit** → the site is current and the report itself is the problem, not the deploy.
- **Different commit** → the deployment is stale. Check the newest Pages run: a run can be `cancelled`
  (an earlier `cancel-in-progress: true` killed a deploy mid-flight) or `failure` (see symptom 1).

The deploy job now fetches this same file after deploying and **fails the run** if it does not serve
`GITHUB_SHA`, so a silent stale deployment should no longer be possible.

**Recovery.** Dispatch the workflow; it deploys `main` as it is now:

```bash
gh workflow run pages.yml --repo TomiToivio/Panpsychic_Cyborg_Multitude --ref main
```

A deploy also runs automatically on any push touching `docs/**`.

## Symptom 3: runs queue up or are cancelled

`concurrency: group: pcm-pages` with `cancel-in-progress: false` means one deploy at a time and no
mid-flight cancellation. Several report commits in a row will queue; the last one publishes last,
which is what makes the final state correct.

If a deploy appears stuck, check whether an earlier run is still holding the group:

```bash
gh run list --workflow pages.yml --repo TomiToivio/Panpsychic_Cyborg_Multitude --limit 5 \
  --json databaseId,status,conclusion,createdAt
```

Cancel a genuinely stuck run (`gh run cancel <RUN_ID>`), then dispatch again.

## How to confirm a recovery

All three must hold:

```bash
# 1. the workflow succeeded for that commit
gh run list --workflow pages.yml --repo TomiToivio/Panpsychic_Cyborg_Multitude --limit 5 \
  --json conclusion,headSha --jq '.[] | "\(.conclusion) \(.headSha)"'

# 2. the published stamp names that commit
curl -fsS "https://tomitoivio.github.io/Panpsychic_Cyborg_Multitude/build-info.json?v=$(date +%s)"

# 3. the report the site links to is the one in the repository
git show "main:docs/reports/$(date -u +%Y-%m-%d).md" | head -5
```

Point 3 is the one that matters to a reader: the workflow can only prove what it deployed. If the
published page and `main` still disagree, the cause is upstream of Pages — check that the report commit
actually touched `docs/reports/`.

## What not to do

- **Do not force-push `main` to "restart" Pages.** A new commit is enough, and force-pushing rewrites
  the report history this project keeps deliberately.
- **Do not re-enable `cancel-in-progress: true`.** It was a plausible tidiness setting and it is one of
  the ways a deployment was left on an older revision.
- **Do not commit `docs/build-info.json`.** It is generated inside the artifact; a committed stamp
  would be a second, stale source of truth.
