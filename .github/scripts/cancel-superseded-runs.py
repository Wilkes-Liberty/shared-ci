#!/usr/bin/env python3
"""Cancel queued policy runs whose head is no longer the pull request head.

Candidates are listed before the live head is read. If that head changes
before cancellation, nothing is cancelled. Each selected run is read again
immediately before the cancel request, and a run whose status changed or
whose metadata cannot be read is left alone. A run with no pull request
number is left queued: a branch name is shared by forks.

Same-head duplicates stay queued and both finish. In-progress runs stay.
Comment and review deliveries stay, including a late delivery that still
names an older head. Other branches and other workflows stay. The current
head's required run stays.

This does not change concurrency keys, cancel-in-progress, or which runner
executes attribution or agent-perspective. A metadata or permission failure
is a warning and exit 0: cancellation must not turn a policy check red.

Environment: GITHUB_REPOSITORY, PR, OWN_RUN, GH_TOKEN. BRANCH is optional;
the live pull request head ref wins when the API returns one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

CANCEL_STATUSES = ("queued", "pending", "waiting", "requested")
SPARE_EVENTS = {
    "issue_comment",
    "pull_request_review",
    "pull_request_review_comment",
}
POLICY_PATHS = (
    "attribution.yml",
    "operator-terms.yml",
    "terminology.yml",
    "agent-perspective.yml",
    "policy-freshness.yml",
    "cancel-superseded-runs.yml",
)


def is_policy_run(run: dict) -> bool:
    path = str(run.get("path") or "")
    return any(path.endswith("/" + name) or path == name for name in POLICY_PATHS)


def select_runs(
    runs: list[dict],
    *,
    current_head: str,
    pr_number: int,
    branch: str,
    own_run_id: int,
) -> list[int]:
    """Return run ids that are safe to cancel."""
    chosen = []
    for run in runs:
        if not isinstance(run, dict) or run.get("id") == own_run_id:
            continue
        if run.get("status") not in CANCEL_STATUSES:
            continue
        if run.get("event") in SPARE_EVENTS:
            continue
        if not is_policy_run(run):
            continue
        if run.get("head_branch") != branch or not run.get("head_sha"):
            continue
        if run.get("head_sha") == current_head:
            continue
        numbers = []
        for item in run.get("pull_requests") or []:
            if isinstance(item, dict) and isinstance(item.get("number"), int):
                numbers.append(item["number"])
        if pr_number not in numbers:
            continue
        chosen.append(run["id"])
    return chosen


def gh_json(path: str) -> dict:
    result = subprocess.run(
        ["gh", "api", "--paginate", path, "-H", "Accept: application/vnd.github+json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(path)
    decoder = json.JSONDecoder()
    index = 0
    text = result.stdout
    merged_runs = []
    payload = None
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        item, index = decoder.raw_decode(text, index)
        if isinstance(item, dict):
            payload = item
            merged_runs.extend(item.get("workflow_runs") or [])
        elif isinstance(item, list):
            merged_runs.extend(item)
    if payload is None and not merged_runs:
        raise RuntimeError(path)
    if payload is None:
        payload = {}
    if merged_runs:
        payload = dict(payload)
        payload["workflow_runs"] = merged_runs
    return payload


def warn(message: str) -> int:
    print(f"::warning::{message}")
    return 0


def live_head(repository: str, pr_number: int) -> tuple[str, str]:
    pull = gh_json(f"repos/{repository}/pulls/{pr_number}")
    head = pull["head"]
    current_head = str(head["sha"])
    branch = str(head["ref"])
    if not current_head or not branch:
        raise RuntimeError("empty head")
    return current_head, branch


def main() -> int:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    pr_text = os.environ.get("PR", "")
    own_text = os.environ.get("OWN_RUN", "")
    if not pr_text.isdecimal() or not own_text.isdecimal() or len(repository.split("/")) != 2:
        return warn("superseded-run cancellation skipped: invalid coordinates")
    pr_number = int(pr_text)
    own_run_id = int(own_text)
    try:
        runs = []
        for status in CANCEL_STATUSES:
            payload = gh_json(
                f"repos/{repository}/actions/runs?status={status}&per_page=100"
            )
            runs.extend(payload.get("workflow_runs") or [])
    except (RuntimeError, json.JSONDecodeError):
        return warn("could not list workflow runs; superseded-run cancellation skipped")
    try:
        current_head, branch = live_head(repository, pr_number)
        selected = select_runs(
            runs,
            current_head=current_head,
            pr_number=pr_number,
            branch=branch,
            own_run_id=own_run_id,
        )
        again_head, again_branch = live_head(repository, pr_number)
    except (KeyError, TypeError, RuntimeError, json.JSONDecodeError):
        return warn("could not read the live pull request head; superseded-run cancellation skipped")
    if (again_head, again_branch) != (current_head, branch):
        return warn(
            "pull request head changed while listing runs; "
            "superseded-run cancellation skipped"
        )
    cancelled = 0
    for run_id in selected:
        try:
            fresh = gh_json(f"repos/{repository}/actions/runs/{run_id}")
        except (RuntimeError, json.JSONDecodeError):
            print(f"::warning::could not read run {run_id}; left it queued")
            continue
        if not select_runs(
            [fresh],
            current_head=current_head,
            pr_number=pr_number,
            branch=branch,
            own_run_id=own_run_id,
        ):
            print(f"::warning::run {run_id} is no longer a queued policy run for this pull request; left it")
            continue
        result = subprocess.run(
            ["gh", "api", "-X", "POST", f"repos/{repository}/actions/runs/{run_id}/cancel"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            cancelled += 1
        else:
            print(f"::warning::could not cancel run {run_id}")
    print(
        f"cancelled {cancelled} queued policy run(s) for superseded heads "
        f"of pull request {pr_number}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
