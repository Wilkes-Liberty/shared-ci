# shared-ci

Reusable GitHub Actions workflows for Wilkes & Liberty repositories.

This repository is public because several consumers are public repositories,
and a public repository cannot call a reusable workflow hosted in a private
one. It deliberately contains nothing but CI logic: no organization profile,
no deployment configuration, no infrastructure detail. If a change would add
anything beyond a workflow, its scripts, or their tests, it belongs somewhere
else.

## Private build runners

Private caller repositories may set `CI_RUNS_ON` to a JSON runner-label array,
for example `["self-hosted", "Linux", "X64", "ci-linux"]`. Attribution,
changelog, agent-perspective and PR-readiness checks use that selection. The registered build
runners must be available to the caller repository and provide Bash, Git,
Python 3, GitHub CLI and the actions' Node.js runtime dependencies. Use a fresh
job environment for every job. Public repositories and private repositories
without the variable retain `ubuntu-latest`.

This changes job placement only. Check names, required-workflow enforcement,
script provenance, permissions and failure behavior remain unchanged. Consumers
pinned to `@v1` gain the selection after a release updates that alias.

## Workflows

### attribution.yml — check `No AI attribution`

Wilkes & Liberty work is authored by its operators, and this workflow
keeps authorship credit that way on every pull request:

1. **Strips** removable AI credit lines from commit messages on the PR branch
   (credit trailers naming an AI author, "Generated with …" footers, the
   robot-emoji marker line) **and rewrites AI author/committer identities
   to a human** (prefer a human Co-authored-by trailer already on the <!-- operator-terminology: allow -->
   commit — hosted Cursor Cloud Agents stamp the session initiator this
   way — else the PR opener as `login@users.noreply.github.com`, else
   Jeremy Michael Cerda `<jmcerda@users.noreply.github.com>`). Trees and
   dates are preserved. `@wilkesliberty.com` is not the strip rewrite
   default (operator lock 2026-08-22 / DEV-414). Same-repo PRs only;
   then force-with-lease pushes the cleaned tip. A merge of the base
   branch into the feature branch does not disable the rewrite — the
   first-parent chain, including that merge, is replayed. Removable AI
   credit in the PR body (trailers, "Generated with" / robot-emoji lines
   including `_` / `*` / `**` wrapping the credit line and an orphaned
   `---` immediately above it, the `cursor.com/agents` footer, Bugbot
   `CURSOR_SUMMARY` blocks) is removed when present.
   `CURSOR_AGENT_PR_BODY_*` HTML comments stay so a later Cursor agent
   description update can replace its section instead of appending a
   second copy.
2. **Fails** the check if any attribution credit remains: commit messages,
   commit author/committer identities, PR title, or PR body.

It runs three ways from this one file: as a reusable workflow called by each
repository, as the organization ruleset's required workflow (the enforcement
layer a pull request cannot delete), and on this repository's own pull
requests. The header comments in
[`.github/workflows/attribution.yml`](.github/workflows/attribution.yml)
document the run modes and the trust model. If `refs/pull/<n>/head` is
missing, a same-repository branch is fetched only when that object matches
fresh pull-request metadata and the event SHA. A head in another repository
is not fetched, and the check fails instead of skipping the scan.

Adopt it with this caller:

```yaml
# .github/workflows/attribution.yml
name: Attribution
on:
  pull_request:
    # `edited` is load-bearing: the check scans the PR title and body, and
    # both are editable after the check has gone green.
    types: [opened, synchronize, reopened, edited]
permissions:
  contents: write        # strip force-pushes the cleaned PR branch
  pull-requests: write   # courtesy comment when trailers were stripped
concurrency:
  # LOAD-BEARING here, not decoration: a called workflow's own concurrency
  # does not apply to this run, so this block is the only thing keeping a
  # superseded duplicate run from cancelling a live one. The head SHA keeps
  # the post-strip re-run out of this group. Do not simplify.
  group: attribution-${{ github.repository }}-${{ github.event.pull_request.number }}-${{ github.event.pull_request.head.sha }}-caller
  # FALSE on purpose (issue #2): a cancelled duplicate of the required-class
  # attribution check wears a red X until someone re-runs it. Duplicate
  # deliveries queue and both finish green instead.
  cancel-in-progress: false
  # max, not the single-slot default: with `queue: single` a third delivery in
  # the same group evicts the pending run as cancelled — the same red X by
  # another door. `queue: max` is only valid alongside cancel-in-progress: false.
  queue: max
jobs:
  attribution:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/attribution.yml@v1
```

Do not put cancellation inside this caller. Its concurrency group would
queue that job with the runs it is meant to drain. Add the separate
workflow below, in its own file. The block above stays as it is: the head
SHA stays, `cancel-in-progress` stays false, and `queue: max` stays.
Same-head duplicates still both finish. In-progress runs, including the
run that just stripped a commit, are not cancelled. Attribution stays on
its configured runner. Adopt the separate workflow after `v1` contains
`cancel-superseded-runs.yml`.

```yaml
# .github/workflows/policy-freshness.yml
name: Policy run freshness
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
permissions:
  actions: write
  contents: read
  pull-requests: read
jobs:
  cancel-superseded:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/cancel-superseded-runs.yml@v1
    with:
      pr: ${{ github.event.pull_request.number }}
```

That job is not a required check. It runs on a hosted runner so it can
start while the private pool is full of queued superseded runs, then
cancels queued attribution runs for older heads of this pull request.

### changelog-fragments.yml — one fragment per pull request

Concurrent pull requests used to insert bullets under the same
`## [Unreleased]` list in `CHANGELOG.md`. Adjacent lines conflict, the
conflict fix is another push, and the push reruns CI. A pull request
labelled `changelog` adds one file instead:

```markdown
<!-- changelog.d/20-changelog-fragments.md -->
---
section: Added
---
**What changed, in the same voice as today's release notes.** The Keep a
Changelog section (`Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`,
`Security`) is the front matter. The body is the bullet.
```

By default, unlabelled pull requests pass. That is the org's opt-in rule: an entry is required only when the pull request carries the `changelog` label. Dependabot is exempt. The structure check is not opt-in. It rejects a fragment the compiler cannot read, a duplicate or out-of-order `###` heading, and a release heading that disappeared. It runs on push to the default branch as well as on pull requests, because the bad merge only exists after the second pull request lands.

The release-finalize commit compiles the fragments into the versioned heading `release.yml` already extracts, then deletes them. Notes already under `[Unreleased]` are carried into that version section ahead of the fragment groups, and `[Unreleased]` is left empty. An `-rc.*` tag whose unreleased section is empty already falls back to `## [X.Y.Z]`.

In this repository:

```sh
python3 .github/scripts/changelog-fragments.py compile \
  --version 1.4.0 --date 2026-10-07
```

In a caller, fetch the script from the same tag the workflow is pinned to so the checker and the compiler cannot drift:

```sh
gh api "repos/Wilkes-Liberty/shared-ci/contents/.github/scripts/changelog-fragments.py?ref=v1" \
  -H "Accept: application/vnd.github.raw" > /tmp/changelog-fragments.py
python3 /tmp/changelog-fragments.py compile --version 1.4.0 --date 2026-10-07
```

This repository is the reference caller (`.github/workflows/changelog.yml`), and it calls the workflow by relative path so a change here is what CI runs. Every other repository pins the tag:

```yaml
# .github/workflows/changelog.yml
name: Changelog
on:
  pull_request:
    types: [opened, synchronize, reopened, labeled, unlabeled]
  push:
    branches: [master]
permissions:
  contents: read
  pull-requests: read
jobs:
  changelog:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/changelog-fragments.yml@v1
```

A caller that already allows headings beyond the Keep a Changelog six passes them in order, after `Security`:

```yaml
jobs:
  changelog:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/changelog-fragments.yml@v1
    with:
      extra-sections: Docs,Documentation,Dependencies,Tests
```

Do not adopt new inputs in a consuming repository until `v1` points at a release that contains them. The connector's existing require-by-default policy is supported with `entry-policy: required` and `exemption-label: no-changelog`; it remains a deliberate exception to the default opt-in policy.

Set `enforce-fragments: true` after adoption to reject direct edits to the shared changelog even on an unlabelled pull request. An optional entry remains optional; this setting governs where notes go. Compilation is accepted only when the resulting changelog exactly matches the compiler output from the base changelog and every consumed fragment. An inherited handwritten-only backlog can also be compiled; an empty release is rejected. Dropping a note, changing an archive, or leaving fragments behind fails the gate.

| Input | Default | Purpose |
| --- | --- | --- |
| `entry-policy` | `opt-in` | `required` preserves a repository's existing require-by-default policy. |
| `exemption-label` | `no-changelog` | Entry exemption when policy is `required`. Dependabot stays exempt. |
| `allow-inherited-fragments` | `false` | For integration PRs, exclude byte-identical default-branch ancestor fragments from the new-entry count. |
| `enforce-fragments` | `false` | After adoption, disallow ordinary edits to the shared changelog. |
| `changelog-format` | `versioned` | `calendar` uses dated archives; `rolling` also accepts bare `## Unreleased`. |
| `allow-initial-release` | `false` | Permit a versioned project with no published release yet. |
| `preserve-history` | `false` | Validate pending sections without requiring old release bodies to follow current heading rules. |
| `allow-history-corrections` | `false` | Accept one explicitly manifested archive correction plus one ordinary fragment. |
| `allow-pending-corrections` | `false` | Accept one manifested edit of an existing pending fragment. |

`preserve-history` never permits a release compile to rewrite an archive. Existing handwritten unreleased notes are retained during adoption and included in the next compile. Correct malformed pending sections once, preserving their prose; do not reformat old releases.

Preview the exact compile without modifying either input:

```sh
python3 -I /tmp/changelog-fragments.py render --version 1.5.0 --date 2026-10-25
```

Use the same `--format`, `--extra-sections`, `--allow-initial-release`, and `--preserve-history` options for check, render, and compile. Calendar and rolling formats omit `--version` and archive by `--date`. One compile owns each archive heading; two release-finalize PRs for the same version or day are not independent.

#### Committed snapshots

`check --base` names the committed revisions used by the entry check and the
lossless archive check. `--head` defaults to `HEAD`. After rebinding a lagged
merge commit, the output names those two SHAs. The lossless archive check
reads `git show <head>:CHANGELOG.md`. Structure checks, and the comparison
that looks for a deleted release heading, still read the changelog in the
worktree.

An uncommitted wording edit is not part of the entry or lossless comparison.
That part of the command can pass against the previous commit, and the same
edit fails after it is committed. The checker does not reject a dirty
worktree.

Qualify the committed head before publication. `git status` should be clean
and `git rev-parse HEAD` should be the commit you intend to publish. A local
pass of the entry check is evidence about that commit, not about uncommitted
edits.

#### Audited archive corrections

An archive correction is a separate, explicitly reviewed transaction. It is not
a release compile, semantic justification for changing a historical claim, or a
purge of old Git objects, tags, release notes or published artifacts.

After a shared-ci release containing this feature is available at `v1`, a caller
may enable `allow-history-corrections: true`. It defaults to false. Keep
`enforce-fragments: true` and `preserve-history: true`; neither flag is an escape
hatch for archive edits. The CLI equivalent is `check --allow-history-corrections
--enforce-fragments --preserve-history --base <comparison-commit>`.

A correction pull request adds exactly one ordinary fragment and one manifest,
for example `changelog.corrections/123-public-reference-correction.json`:

```json
{
  "schema": 1,
  "reason": "internal-reference-removal",
  "fragment": "changelog.d/123-public-reference-correction.md",
  "releases": [
    {
      "heading": "## [1.2.0] - 2026-01-01",
      "before_sha256": "<64 lowercase hex characters from the base archive>",
      "after_sha256": "<64 lowercase hex characters from the corrected archive>"
    }
  ]
}
```

Replace the hash placeholders with real SHA-256 digests. An archive span begins
at the first byte of its `## ` heading and ends immediately before the next
`## ` heading, or at EOF. Include all line endings, blank lines and trailing
whitespace. Hash raw UTF-8 bytes, without newline normalization. Ordinary
compilation also preserves the existing archive bytes, including CRLF endings.

The only supported reason code is `internal-reference-removal`. Manifest names
and fragment basenames use a public numeric issue identifier. Do not put removed
text, private tracker identifiers or private URLs in the manifest, fragment or
pull request. The manifest records hashes and safe selectors, not old excerpts;
correction diagnostics do not echo rejected metadata or archive content.

Each selected archive must exist exactly once, retain every heading, and match
both hashes. The checker reconstructs the candidate from the base plus exactly
those archive replacements. Preamble, pending content, every other archive and
all existing fragment files must remain unchanged. No-op or unused entries,
multiple manifests, ambiguous selectors, unsafe paths, symlinks and corrections
mixed with compilation fail. Both workflow jobs honor the opt-in; push validation
also checks correction transactions without depending on a changelog label.

Manifests are immutable and retained permanently. A subsequent correction adds
a new manifest whose before-hash matches the latest corrected archive. A later
ordinary compile consumes the correction fragment normally and retains its
manifest. The historical fragment path stays recorded even after consumption or
a deliberate change to the configured fragment directory.

Use the normal maintainer review and release process for this exception. Release
the shared implementation and verify `v1` before changing a consuming caller.
The reusable workflow still fetches the checker from its own exact workflow
commit; no caller-supplied script or additional write permission is introduced.

#### Audited pending-fragment corrections

Editing an existing file under `changelog.d/` is still rejected. A pending
note can be corrected before release only as its own transaction. It does
not use the archive-correction manifest, and it does not weaken compilation.

After a shared-ci release containing this feature is available at `v1`, a
caller may enable `allow-pending-corrections: true`. It defaults to false.
Keep `enforce-fragments: true`. The CLI equivalent is
`check --allow-pending-corrections --enforce-fragments --base <comparison-commit>`.

The pull request adds one manifest and changes exactly one existing fragment.
`CHANGELOG.md`, released history, every other fragment and every archive
manifest stay byte-for-byte identical. Example
`changelog.pending-corrections/49-pending-note.json`:

```json
{
  "schema": 1,
  "reason": "pending-note-correction",
  "fragment": "changelog.d/49-pending-note.md",
  "before_sha256": "<64 lowercase hex characters of the base fragment>",
  "after_sha256": "<64 lowercase hex characters of the corrected fragment>"
}
```

Hash the fragment file's raw UTF-8 bytes, front matter included, with no
newline normalization. The only reason code is `pending-note-correction`.
The corrected fragment must still parse. A no-op hash, a stale base hash, a
new fragment, a deleted fragment, a second fragment edit, a changelog edit,
a malformed fragment, an unknown field, a symlink or a second manifest
fails. Diagnostics do not echo the note. Existing manifests are immutable.
The transaction cannot be combined with a release compile or an archive
correction. An ordinary one-fragment pull request stays valid without the
flag.

#### Adoption and release protocol

1. Release the shared implementation and verify the published `v1` contains the required inputs and script.
2. Replace each local gate with the reusable caller, retaining its label policy and exact required status names. If branch protection requires an old job name, keep a small aggregation job with that name which fails unless the reusable workflow succeeded. Preserve label automation and add push validation on the actual default branch.
3. Add `changelog.d/.gitkeep`, contributor guidance, and `enforce-fragments: true`. Update automated note writers to create unique files. Migrate open PR notes to separate issue-keyed filenames against the adoption base.
4. Verify independent PRs merge in either order and compile all notes exactly once. Run the repository's existing checks and resolve review findings before declaring readiness.
5. At release, preview, then compile once from an up-to-date release branch. Review the generated diff and consumed files together. Existing release approval and publication gates still apply.

Fragment filenames must be unique across concurrent PRs, for example `1234-cache-expiry.md`; use distinct slugs when one issue has several PRs. Do not reuse an existing fragment filename. This removes ordinary changelog append collisions; changes to the same source file or competing release compilations can still conflict.

For callers with automatic labeling, run the reusable workflow after that job and propagate labeling failures. The shared gate reads current labels: a label written with `GITHUB_TOKEN` does not create a new `labeled` workflow run. On push or deliberately skipped labeling, allow the shared structure job to run with an explicit dependency condition.

The reusable workflow uses read-only repository and pull-request permissions and fetches its checker from the exact commit of the called workflow. Python runs in isolated mode. Consumers keep configuration and stable status aliases; parsing and compilation remain centralized.

### operator-terms.yml — warn-only agent-perspective lint

Standing rule (DEV-1217): pull request titles, bodies and comments are written
for a developer. People are operator(s). AI bots are agent(s). Both words are
correct and are never flagged.

The workflow annotates bot-perspective language: a bot writing about itself or
other bots as if they were the reader, narration written for other agents
instead of the operator,
product names used as actors (`Cursor did`, `Copilot will`, `Bugbot here`),
self-identity (`as an AI`, `I am Claude`), ALL-CAPS directives in the prose
(`DO NOT MERGE`, `AGENTS: …`), and calling people `human(s)` or `the user` in
agent-to-agent tone where `operator` is meant. It never fails a build: hits, a
failed script fetch and a crashed script are all `::warning` annotations on a
green check, plus a job summary.

The same cheap file scan as before still runs: Markdown, prompt files, files
under `prompts/`, `agents/`, `skills/` and `rules/`, and everything under
`.github/`. It skips source code (`*.py`, `*.sh` and similar, where the word is
usually an identifier), translation files (`*.po`, `*.pot`), `CHANGELOG.md`,
and vendored trees (`node_modules/`, `vendor/`, Drupal core and contrib). It
allows "human-readable", "Human Resources", humanize\*, identifiers such as
the `needs-human` label, `human_*` and `HUMAN-CHECKPOINTS`, product copy
"human editor", the rule statement "human(s)", inline code, fenced code, file
paths, URLs, and the reserved `<!-- agent-state … -->` metadata block
(DEV-1217 R2). A technical mention of a product name (a pull request that
changes Copilot config) is not an actor. Mark any other keep case with an
inline comment on the same line:

```markdown
"Written by a human, for humans." <!-- operator-terminology: allow -->
```

`# agent-perspective: allow` is accepted too. In YAML, use a `#` comment.
Run it locally from a repository root with
`python3 -I check-operator-terms.py`; `--strict` turns hits into errors and a
non-zero exit, for a later switch to enforcement. `--github` reads the current
issue or pull request title, body, comments and reviews through `gh api`.

The displayed job name is **Agent perspective (warn-only)**. The workflow
path and the job id `operator-terms` stay the same so existing callers keep
working. This repository's reference caller is
`.github/workflows/terminology.yml`. Other repositories pin the tag and, for
comment coverage, trigger on comment events:

```yaml
# .github/workflows/agent-perspective.yml
name: Agent perspective
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
  issue_comment:
    types: [created, edited]
  pull_request_review_comment:
    types: [created, edited]
  pull_request_review:
    types: [submitted, edited]
permissions:
  contents: read
  pull-requests: read
  issues: read
jobs:
  operator-terms:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/operator-terms.yml@v1
```

Keep this caller free of the cancellation job for the same reason as
attribution: a shared concurrency group cannot drain itself. Extend the
separate freshness workflow's triggers with the comment and review events
above so a new comment is not what gets cancelled. Comment and review
deliveries stay queued and scan, including one that still names an older
head. Queued `pull_request` runs for a head the pull request has left are
cancelled. `operator-terms.yml` stays on its configured runner. This
repository's reference caller is `.github/workflows/policy-freshness.yml`.

A caller pinned at `@v1` runs today's check until the alias is moved. Do not
adopt new behaviour in a consuming repository until `v1` points at a release
that contains it. Comment-event triggers are needed for comment coverage;
`pull_request` alone still scans the title, body and files.

### pr-readiness.yml — inspect check suites, not only check runs

Review and review-comment events from Copilot can create a completed
`action_required` check suite before any jobs start. That suite has no
check-run entry, so a check-run-only view looks successful or expected-skip
while GitHub still reports an unstable merge state. GitHub does not run
`check_suite` workflows for suites created by GitHub Actions, so the
diagnostic re-runs from a `workflow_run` completion of the workflows a
review can start. That re-check runs on the default branch, which is
where `workflow_run` executes, and inspects the triggering head SHA. It
does not post a new check onto the pull request.

`check-pr-readiness.py` reads check runs, check suites and workflow runs for
the pull request head. A pre-job `action_required` suite is a failure of this
diagnostic, and the output names the review-triggered run that needs operator
attention. Success and an expected skipped assistant job stay green; an
actual failed job stays red. The diagnostic ignores its own check, including
the `caller / PR readiness` name GitHub records for a reusable workflow.

This is diagnostics, not an approval gate. The job does not rerun or approve
workflows. An operator rerun of the named run keeps existing invocation
guards: lint jobs run, and an explicitly invoked assistant job stays skipped
when no invocation is present. Untrusted-event permissions stay read-only;
do not grant this workflow permission to authorize arbitrary workflow code.
`workflow_run` can receive a privileged token. This caller does not use it
to check out pull-request code.

Run it locally with `python3 -I check-pr-readiness.py --pr 41`. A manual
run needs a pull request number or a head SHA. This repository's reference
caller is `.github/workflows/readiness.yml`. Other repositories pin the tag
and list their own review-triggered workflows, excluding this readiness
workflow:

```yaml
# .github/workflows/readiness.yml
name: PR readiness
on:
  pull_request:
    types: [opened, synchronize, reopened]
  workflow_run:
    workflows: [Agent perspective]
    types: [completed]
  workflow_dispatch:
    inputs:
      pr:
        description: Pull request number to inspect
        required: false
        type: string
      sha:
        description: Head SHA to inspect when no pull request number is given
        required: false
        type: string
permissions:
  contents: read
  checks: read
  actions: read
  pull-requests: read
jobs:
  readiness:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/pr-readiness.yml@v1
    with:
      pr: ${{ github.event_name == 'workflow_dispatch' && inputs.pr || '' }}
      sha: ${{ github.event_name == 'workflow_dispatch' && inputs.sha || '' }}
```

The reusable workflow runs that `workflow_run` job only when the completion
is `action_required` and the triggering workflow is not this readiness
workflow, so the diagnostic does not loop on its own result. Callers
pinned at `@v1` pick the diagnostic up after that alias moves.

### post-deploy-jira.yml — close Ready for release tickets after production

A merge can move a DEV ticket to Ready for release. Done requires a verified
production deploy. Call this workflow from `webcms`, `ui` and
`wilkesliberty-overlay` after the production health check passes. One short
hosted job lists commits newly contained in the deployed version. Only
explicit closing wording that names the ticket (`Fixes DEV-123`,
`Closes DEV-123`, `Resolves DEV-123`) may close it. A bare key in a commit
subject, pull request title or branch name is a mention. `Part of`,
`Left for`, negations such as `This does not fix DEV-100`, reverts, and
release titles that list tickets do not close. If any associated pull
request says the work is partial, the ticket is held.

Authors must write one line per ticket: `Fixes DEV-123` when the ticket is
finished, or `Part of DEV-123` otherwise. A Markdown link after the closing
word, such as `Fixes [DEV-123](https://example.atlassian.net/browse/DEV-123)`,
also counts. A bare key in a title still closes nothing.

A ticket moves to Done only when it is currently Ready for release and the
script finds positive evidence that it is eligible. Hold by default for
alert, backup, certificate, drift, runner, access and security topics,
including plural, hyphenated and underscored forms (summary, type,
components and labels); any open native task, Markdown checkbox or subtask;
and any `Done when`, `Acceptance criteria` or `## Acceptance` section
without recorded completion. A held ticket gets no transition and is listed
with its reason. Associated pull requests must be merged. A Done transition
must exist before a comment is posted. Complete Jira history is required.
A ticket that ever left Done, or that was reopened into Ready for release,
is held for manual review, whether the earlier close was automatic or
manual. The normal move from To Do to Ready for release still allows
closure. Doubt leaves the ticket open and lists it for review.

Reverts are collected before any ticket is closed. A revert vetoes the
original change even when the revert text does not repeat the ticket key.
The original is resolved through `This reverts commit <sha>`, a quoted
original pull request title, `Reverts owner/repo#123`, or the original
pull request URL. If a revert cannot be mapped, every candidate in that
run is held. A recovery range also checks reverts between the selected
range and the currently deployed version. Repeated reverts are held for
review. A release pull request does not close the other tickets it lists,
including a title that starts with a key.

The same report lists DEV tickets that have been in Ready for release for
more than 3 days. There is no separate schedule. Dry-run is the default;
writes need `dry-run: false`. `deploy-succeeded` and `health-check-passed`
default to false and must be passed as true after those checks succeed.
A failed deploy or failed health check changes nothing. Running the job
again does not duplicate comments or transitions.

If a Jira update fails or is skipped, the next deploy only reads changes
since the last recorded version. Recover from a private caller repository
with the explicit `previous-version` and `new-version` range that the
failed run should have processed, and pass `deployed-version` when
production has already moved past that range. This public repository does
not offer a manual dispatch. An empty previous version, a lookup failure,
or a non-HTTPS Jira URL is a visible failure. Missing Jira credentials emit
a warning and skip without failing the deploy. HTTP 429 may be retried
because the request was rejected. A comment or transition write that
returns 500, 502, 503, 504 or a timeout is re-read before any further
attempt. `Retry-After` is honored in full; if the requested delay is too
long for the run, the job stops and reports.

The workflow runs only when called from a private repository, and the
`repository` input must equal that caller. Execution from this public
repository, from a public caller, or with a mismatched repository is
refused before any Jira request. Logs and summaries from a refused public
run do not include ticket keys, titles, descriptions, pull request links,
versions or deployment details. Tracker credentials stay in the private
caller. Concurrent closure runs share one `post-deploy-jira` group and do
not cancel a job that is already running.

Tickets created automatically by Linear are out of scope.

Jira credentials are read only from these GitHub secrets:

| Secret | Purpose |
| --- | --- |
| `JIRA_BASE_URL` | `https://<site>.atlassian.net` |
| `JIRA_EMAIL` | Atlassian account email for the API token |
| `JIRA_API_TOKEN` | API token |

Least Jira permissions: browse DEV issues, add comments, and transition
issues from Ready for release to Done. Do not grant Jira admin or user
management. With no secret set, the job reports that it was skipped and
does not fail the deploy. The workflow token needs `contents: read`,
`pull-requests: read` and `issues: read`.

Adopt it only after `v1` contains this workflow:

```yaml
  update-jira:
    needs: deploy-production
    if: success()
    permissions:
      contents: read
      pull-requests: read
      issues: read
    uses: Wilkes-Liberty/shared-ci/.github/workflows/post-deploy-jira.yml@v1
    with:
      repository: ${{ github.repository }}
      previous-version: ${{ needs.deploy-production.outputs.previous-version }}
      new-version: ${{ needs.deploy-production.outputs.new-version }}
      deploy-run-url: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
      deploy-succeeded: true
      health-check-passed: true
      proxy-deployed: false
      dry-run: true
    secrets:
      JIRA_BASE_URL: ${{ secrets.JIRA_BASE_URL }}
      JIRA_EMAIL: ${{ secrets.JIRA_EMAIL }}
      JIRA_API_TOKEN: ${{ secrets.JIRA_API_TOKEN }}
```

If the caller stores those secrets only in its production environment, pass
`jira-environment: production` (or the environment name the caller already
uses). Do not move or create environments as part of adopting this workflow.

`wilkesliberty-overlay` must pass the overlay commits, not the core pins.
`scripts/prepare-deploy.sh` writes `OVERLAY_SHA` and `PREVIOUS_OVERLAY_SHA`
to the job environment. `steps.binding.outputs.ref` and
`steps.binding.outputs.previous_ref` are core pins and must not be used as
the Jira version range. Capture the overlay SHAs as job outputs, and pass
`proxy-deployed: ${{ inputs.deploy_vps }}`. An overlay deploy that skips
the VPS proxy (`deploy_vps` defaults to false) must not close proxy tickets.

```yaml
    outputs:
      previous-version: ${{ steps.overlay-versions.outputs.previous }}
      new-version: ${{ steps.overlay-versions.outputs.new }}
```

```yaml
      - name: Capture overlay versions for Jira
        id: overlay-versions
        run: |
          echo "previous=${PREVIOUS_OVERLAY_SHA}" >> "$GITHUB_OUTPUT"
          echo "new=${OVERLAY_SHA}" >> "$GITHUB_OUTPUT"
```

Install this recovery workflow in each private caller (`webcms`, `ui` and
`wilkesliberty-overlay`). It accepts an explicit previous and new version,
calls the reusable workflow, uses that repository's secrets, and keeps logs
and summaries in the private repository:

```yaml
name: Recover post-deploy Jira
on:
  workflow_dispatch:
    inputs:
      previous-version:
        description: Start of the explicit recovery range.
        required: true
        type: string
      new-version:
        description: End of the explicit recovery range.
        required: true
        type: string
      deployed-version:
        description: Currently deployed version. Required for recovery.
        required: true
        type: string
      deploy-run-url:
        description: URL of the production deploy workflow run.
        required: true
        type: string
      proxy-deployed:
        description: True only when the recovered deploy also converged the VPS proxy.
        required: false
        type: boolean
        default: false
      dry-run:
        description: When true, report only. Writes need an explicit false.
        required: false
        type: boolean
        default: true
permissions:
  contents: read
  pull-requests: read
  issues: read
jobs:
  recover:
    uses: Wilkes-Liberty/shared-ci/.github/workflows/post-deploy-jira.yml@v1
    with:
      repository: ${{ github.repository }}
      previous-version: ${{ inputs.previous-version }}
      new-version: ${{ inputs.new-version }}
      deployed-version: ${{ inputs.deployed-version }}
      deploy-run-url: ${{ inputs.deploy-run-url }}
      deploy-succeeded: true
      health-check-passed: true
      proxy-deployed: ${{ inputs.proxy-deployed }}
      dry-run: ${{ inputs.dry-run }}
    secrets:
      JIRA_BASE_URL: ${{ secrets.JIRA_BASE_URL }}
      JIRA_EMAIL: ${{ secrets.JIRA_EMAIL }}
      JIRA_API_TOKEN: ${{ secrets.JIRA_API_TOKEN }}
```

Do not adopt this caller until a shared-ci release containing the workflow
is available at `v1`. Leave `dry-run: true` until an operator turns writes on.

Later activation, after this pull request is reviewed and left unmerged
until then:

1. Merge only after review.
2. Tag a release and advance `v1` in a separate maintainer action.
3. Store `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN` in each private
   caller, or in that caller's existing production environment.
4. Add the caller job and the private recovery workflow, still with
   `dry-run: true`.
5. After dry-run reports look right, set `dry-run: false`.

This pull request does not perform those steps.

## Versioning

Consumers pin the floating major tag (`@v1`). Exact releases are tagged
`vX.Y.Z` and never move. Advancing `v1` to a new release is a deliberate
maintainer action:

```sh
git tag -f v1 vX.Y.Z^{commit}
git push --force origin refs/tags/v1
git cat-file -t v1   # MUST print "commit"
```

The `^{commit}` peel is load-bearing. `vX.Y.Z` is an annotated tag, and
`git tag -f v1 vX.Y.Z` without the peel points `v1` at the annotated **tag
object**, not the commit. The organization ruleset's required-workflow rule
resolves `attribution.yml@refs/tags/v1`, and with that annotated indirection
GitHub never auto-triggers the required evaluation run — every open pull
request in the organization sits "stuck on the attribution stage" with all of
its real checks green (issue #4; hit by the v1.1.0 release on 2026-08-11 and
again by the v1.1.1 release on 2026-08-14). The `alias-guard` workflow fails
loudly if a pushed alias is ever annotated, but do not rely on the alarm:
verify the `cat-file` output before walking away.

One atomic force push, never delete-then-push — a required workflow resolving
the tag in the gap between the two fails to start, and a run that never starts
blocks its pull request with nothing visible to explain why. A breaking change
gets `v2`; note that the organization ruleset pins its own ref and must be
repointed by hand when that happens.

## Constraints

- **No merge queues** on repositories targeted by the required-workflow
  ruleset. The workflow does not handle `merge_group` events; a queued merge
  would wait on a check that never runs.
- Changes land by pull request. The test suite
  (`python3 -m unittest discover -s tests`) must pass, and this repository's
  own pull requests are subject to the attribution check like everyone else's.


### Integration branches and inherited fragments

An older integration branch may import pending fragments already on the default
branch. Opt in with `allow-inherited-fragments: true` to retain those files while
requiring one new fragment for the integration. The workflow independently reads
the base repository's default-branch SHA through the GitHub API and fetches that
commit. The checker requires it to be an ancestor of the actual PR head, not just
the synthetic merge commit. If the default branch advances beyond the imported
commit, merge it into the PR branch before retrying.

Only added files with identical contents at the same path are excluded from the
new-entry count. Every fragment imported from that ancestor must remain intact.
Changed imports, deleted notes, archive edits and malformed
fragments retain their existing checks. The local equivalent is
`check --require-entry --base <base> --pr-head <tip> --inherited-from <trusted-sha>`;
local callers are responsible for obtaining that SHA from a trusted source.
