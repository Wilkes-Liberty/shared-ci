# Changelog

All notable changes to shared-ci. One entry per merged PR.

## [Unreleased]

## [1.11.0] - 2026-12-14

### Added
- Reject a changelog fragment whose body contains a second YAML front-matter
  block. A markdown thematic break or a fenced sample that quotes `---` is
  not that shape. (shared-ci#57)

## [1.10.0] - 2026-12-10

### Added
- Add a trusted helper that fetches a missing virtual pull-request head from
  the same repository only when that object matches fresh head metadata and
  the event SHA. A fork head is not fetched.
- Add an opt-in coordinator that cancels queued attribution and
  agent-perspective runs for heads a pull request has left. Same-head
  duplicates, in-progress runs, comment scans and the required current-head
  check stay. Those scans keep their configured runners.
- Add a default-off pending-fragment correction. One new hash manifest may
  change exactly one existing changelog fragment. Released history, unrelated
  fragments, ordinary fragment rules and lossless compilation stay in place.

### Fixed
- Attribution fetches a missing virtual pull-request head with the trusted
  helper. The helper is read from the trusted scripts ref, and the workflow
  token is passed to the metadata request. A fork head is not fetched, and
  the scan is not skipped.
- Name the committed base and head SHAs used by changelog entry and lossless
  checks. Structure and deleted-heading checks still read the worktree. An
  uncommitted archive edit is not part of the entry comparison, and a dirty
  worktree is not itself a failure.
- Allow integration pull requests to retain unchanged fragments from a verified default-branch ancestor while requiring one new entry and preserving existing changelog checks.

## [1.9.0] - 2026-11-12

### Added
- Add a default-off archive-correction transaction with an immutable hash-only
  manifest and one ordinary fragment. Require exact unlisted history, pending
  content and heading retention without weakening normal compilation. Keep raw
  archive line endings during later compilation, and avoid echoing removed
  content in correction diagnostics. Corrections remain explicit review decisions;
  they do not purge existing tags or published artifacts.

### Fixed
- **Changelog comparison follows the regenerated merge commit's first parent when the pull_request event still carries an older base SHA.** Concurrent merges into the target no longer make a one-fragment pull request look like two. The one-fragment rule and trusted-script fetch are unchanged. (shared-ci#40)
- **PR readiness diagnostics now inspect check-suite conclusions as well as
  check runs.** A Copilot review or review-comment event can leave a
  completed `action_required` suite with no check-run entry, so a
  check-run-only view looked successful or expected-skip while GitHub still
  reported an unstable merge state. The diagnostic names the
  review-triggered run that needs operator attention, and the reference
  caller re-checks when that workflow completes `action_required`. A
  suite that is still running or has failed is reported even when its
  check runs look successful. A `pending` or `requested` state stays
  pending. An operator rerun keeps existing invocation guards; the job
  does not approve waiting workflow runs. (shared-ci#41)

## [1.8.0] - 2026-10-30

### Changed
- Allow private caller repositories to route attribution, changelog and agent-perspective checks to dedicated build runners through the JSON `CI_RUNS_ON` variable. Public and unconfigured callers retain hosted defaults; enforcement and trusted script resolution are unchanged.

## [1.7.0] - 2026-10-29

### Changed
- **Agent-perspective lint (warn-only).** `operator-terms.yml` and
  `check-operator-terms.py` now flag bot-perspective language in pull request
  titles, bodies, and PR, issue and review comments. `operator` and `agent`
  stay allowed. File scanning of Markdown, prompts and `.github/**` remains.
  The displayed job name is "Agent perspective (warn-only)"; the workflow
  path and job id stay the same so existing callers keep working. (DEV-1217)

### Fixed
- **Attribution strip now removes emphasis-wrapped credit footers and the
  orphaned `---` above them.** Hosted agents wrap the credit line in
  `_…_`; strip's `^\s*` anchor missed that while the check still flagged
  it, so vault PRs stayed red after a cleanup that could have worked
  (shared-ci#31). The ruleset-required run still does not receive
  `pull_request: edited`; that GitHub platform limit is documented in the
  workflow header. (shared-ci#31)

## [1.6.0] - 2026-10-27

### Added
- **Warn-only operator-terminology lint.** Reusable workflow
  `operator-terms.yml` and `check-operator-terms.py` annotate "human(s)" in
  Markdown, prompts and `.github/**` files, with `terminology.yml` as this
  repository's reference caller. The job never fails: hits, a failed script
  fetch and a crashed script are warnings. Source code, `*.po`/`*.pot` files,
  `CHANGELOG.md` and vendored trees are skipped. Keep cases such as "human-readable",
  "Human Resources", the `needs-human` label, `HUMAN-CHECKPOINTS` and
  "human editor" are allowed, and any line can opt out with an
  `operator-terminology: allow` comment. `--strict` exists for a later
  switch to failing. (DEV-954)

## [1.5.0] - 2026-10-25

### Added
- Support fragment adoption with explicit entry policies, calendar and rolling archives, preserved release history, read-only compilation previews, and lossless release verification.

### Fixed
- Preserve human identities and PR prose during attribution cleanup, verify saved metadata, and isolate trusted helper execution. Validate release tags and substantive notes, preview pending fragments for release candidates, and require compiled fragments for final releases.
- **Attribution no longer strips `CURSOR_AGENT_PR_BODY_*` section markers
  from pull request descriptions.** Those comments are structural: the
  Cursor agent uses them to replace its section in place. Removing them
  made the next description update append a full second copy
  (Wilkes-Liberty/agency#28 held three copies on 2026-10-17). Strip still
  drops attribution trailers, "Generated with" / robot-emoji lines, the
  `cursor.com/agents` footer, and Bugbot `CURSOR_SUMMARY` blocks. The
  body scan ignores the exact marker comments so they cannot trip the
  check; real credit in the rest of the body still fails. Callers stay
  on `@v1`; the operator retags `v1` after this merges. (DEV-1009)

## [1.4.0] - 2026-10-08

- **Test fixtures no longer inherit operator Git hooks.** Disposable
  repositories in the attribution suites pass `-c core.hooksPath` at an
  empty directory, which outranks a machine-level `commit-msg` hook and
  any inherited `GIT_CONFIG_*`. A negative test that plants a trailer
  keeps that trailer until the scanner runs. Operator hooks and this
  repository's configuration are unchanged, and the scanner is not
  bypassed. Not a change to the scripts that gate pull requests.
  (shared-ci#19)

### Added
- **Changelog entries are fragment files, so concurrent pull requests no
  longer conflict on `CHANGELOG.md`.** A pull request labelled `changelog`
  adds `changelog.d/<key>-<slug>.md` instead of a bullet under
  `[Unreleased]`. `changelog-fragments.py compile` folds those fragments
  into a `## [X.Y.Z] - YYYY-MM-DD` section at release finalize and deletes
  them. The shared release workflow still reads that versioned heading.
  (shared-ci#20)

## [1.3.1] - 2026-09-09

- **Strip Bugbot `CURSOR_SUMMARY` blocks from PR bodies before the
  attribution scan.** Cursor Bugbot appends a review block in place; its
  prose can contain the same authorship-marker hits the body scanner
  flags, even when the human-written body does not (shared-ci#16 /
  webcms#828). `clean_cursor_pr_body` now removes that block (greedy
  match, so a quoted marker pair inside Bugbot's own overview cannot
  orphan a tail) alongside the existing Cursor cloud wrappers and
  `cursor.com/agents` footer, and the workflow PATCHes the cleaned body
  the same way.

## [1.3.0] - 2026-08-25

- **Strip rewrites through merge commits.** A merge of `master` into a
  feature branch no longer makes `strip-attribution.py` return clean
  without touching the dirty commits underneath (the connector #166
  miss: Bugbot as `Cursor Agent`, then a conflict-resolution merge,
  then a red attribution check). The first-parent chain is replayed,
  including merges; second parents are remapped when they sit on that
  walk. The check then sees the rewritten tip.

- **Strip rewrites AI author/committer identities before the check.** Hosted
  Cursor Cloud Agents always commit as `Cursor Agent <cursoragent@cursor.com>`
  with the session initiator as `Co-authored-by`, and there is no dashboard
  setting to change the primary author. `strip-attribution.py` previously
  only removed AI *trailers* and preserved that author, so Cursor cloud PRs
  stayed permanently red (vault#183). When author and/or committer would
  fail `check-attribution.py`'s identity scan (same patterns), strip now
  restamps that slot to a human (operator lock 2026-08-22 / DEV-414):
  prefer a human `Co-authored-by` already on the commit, else
  `STRIP_AUTHOR_*` from the PR opener in `@users.noreply.github.com`
  shape, else `Jeremy Michael Cerda <jmcerda@users.noreply.github.com>`.
  `@wilkesliberty.com` is not the strip rewrite default — company mail
  is only for identities we stamp at commit time. Trees and
  author/committer dates are preserved; an AI committer is restamped
  to the same human. AI credit trailers are then removed as before, so
  `Co-authored-by: Cursor Agent` is not left behind. The workflow also
  PATCHes the PR body to drop Cursor cloud wrapper comments and the
  trailing `cursor.com/agents` footer when those markers are present,
  leaving the human-written summary intact. The strip suite pins a
  Copilot Autofix / `copilot-swe-agent[bot]` tip rewrite (authored and
  committed as that identity with a human Co-authored-by → restamp to
  that human, check exits 0). The same Autofix author with no human
  trailer and no safe `STRIP_AUTHOR_*` stays dirty and fails closed —
  the Cursor Jeremy-noreply default is not applied to unambiguous
  Autofix/copilot. A committer-only Autofix stamp on a human author
  is restamped to that human.
  Callers stay on `@v1`; the operator retags `v1` / cuts `v1.3.0` after
  this merges.

- **Same-group deliveries queue at depth, not in a single slot.** With the
  default `queue: single`, a third delivery for the same group evicts the
  pending run as cancelled — the same required-class red X that #2 removed
  for in-progress runs. The reusable workflow and the README caller template
  now set `queue: max` alongside `cancel-in-progress: false` (the two are
  mutually exclusive with cancellation by GitHub's own validation). Surfaced
  by automated review on the caller-sync sweep; verified against the
  workflow-syntax documentation. (#2 follow-up)

## v1.2.0 — 2026-08-14

- **The alias move peels to a commit, and an annotated alias now alarms.**
  The documented `git tag -f v1 vX.Y.Z` pointed the alias at the release's
  annotated tag object, which the org required-workflow rule cannot resolve —
  every open PR org-wide then stalls on the attribution stage with its real
  checks green. Both incidents (2026-08-11 after v1.1.0, 2026-08-14 after
  v1.1.1) were by-the-book releases. The README now peels
  (`vX.Y.Z^{commit}`) and verifies with `cat-file`, and the new
  `alias-guard.yml` fails loudly whenever a pushed `vN` alias tag is
  annotated. (#4, PR #8)
- **Duplicate attribution runs queue instead of cancelling.** Two event
  deliveries for the same PR + SHA + mode landed in one concurrency group and
  `cancel-in-progress` killed one at 0–1 s — a cancelled run of a
  required-class control wears a red X until a human re-runs it. Duplicates
  now queue and both finish green, in the reusable workflow and the README
  caller template alike; the 14 thin callers sync as a follow-up. (#2, PR #9)

## v1.1.1 — 2026-08-14

- **RC Release notes fall back to the versioned heading.** `-rc.*` tags
  still prefer `[Unreleased]`. If that heading is missing or empty (the
  changelog was relabelled before the candidate), the job now reads
  `## [X.Y.Z]` for the series instead of failing. webcms `v1.49.1-rc.1`
  hit the empty-Unreleased path on 2026-08-14 (DEV-343).

## v1.1.0 — 2026-08-11

- **Adds a reusable `release.yml`.** Publishes a GitHub Release for a `v*` tag
  with notes extracted from the caller's `CHANGELOG.md`, marking `-rc.*` tags
  as prereleases so `releases/latest` keeps resolving to the newest final.
  `infra` had proved this workflow and was the only repository carrying it: on
  2026-08-11 `webcms` had 6 Releases against 82 final tags and `ui` had 3
  against 58, leaving `releases/latest` for both pointing months into the past
  and the NIST 800-171 3.4.3 change-evidence control resting on `git log`
  alone. The CHANGELOG extraction is inlined rather than shelling out to
  `scripts/changelog-section.sh`, which only `infra` has — a reusable workflow
  runs against the caller's checkout, so a script dependency would put three
  copies of it in the organization. Behaviour is byte-identical to that script,
  verified across every documented version in all three repositories.
  Refuses any ref that is not a `vMAJOR.MINOR.PATCH[-suffix]` tag — a reusable
  workflow can be invoked from any trigger, so a branch push would otherwise
  have reached `gh release create` with the branch name as the tag.

## v1.0.1 — 2026-08-02

- **The required run no longer cancels itself against the caller run.** The
  workflow-level `concurrency` group carried a static `-direct` suffix on the
  assumption that a called workflow's own concurrency is ignored. It is not:
  the block registers for `workflow_call` runs too, so the caller-invoked run
  and the ruleset-required run of the same PR and head SHA shared one group,
  and `cancel-in-progress` killed the required run — a cancelled required
  check reports neither pass nor fail, which left every clean pull request
  unmergeable. The suffix is now derived per run mode (`-called`,
  `-required`, `-self`), so the three legitimate flavors of the same PR + SHA
  never share a group. Caught by the ruleset verification probes before any
  real pull request hit it.

## v1.0.0 — 2026-08-02

- Initial release: the attribution workflow (`attribution.yml`), its two
  scripts and their test suite, converted from thirteen per-repository
  vendored copies to a single reusable implementation. The workflow now runs
  three ways from one file — as a `workflow_call` callee behind a thin
  tag-pinned caller, as the organization ruleset's required workflow, and on
  this repository's own pull requests — with the run mode established
  fail-closed by the first step, and the trusted scripts fetched from this
  repository at a ref the pull request under review cannot influence.
