#!/usr/bin/env python3
"""Fetch a pull request head for the attribution scan.

The primary source is the base repository's ``refs/pull/<n>/head``. When
that virtual ref is missing, a same-repository branch fetch is accepted
only if the fetched object matches fresh pull-request metadata and the
event SHA. A fork head is never fetched. Failure exits 1 so the hosted
scan does not run against an unverified commit.

Environment:
  PR, BRANCH, EVENT_HEAD, GITHUB_REPOSITORY, GH_TOKEN
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

SHA = re.compile(r"[0-9a-f]{40}")


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True)


def gh_json(path: str) -> dict:
    result = subprocess.run(
        ["gh", "api", path, "-H", "Accept: application/vnd.github+json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("pull request metadata request failed")
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise RuntimeError("pull request metadata was not an object")
    return data


def require_sha(value: str, label: str) -> str:
    if SHA.fullmatch(value or "") is None:
        raise RuntimeError(f"{label} is not a commit SHA")
    return value


def require_ref(value: str) -> str:
    """Accept a Git branch name, including ``_fix`` and ``feature+fix``.

    The primary fetch writes ``refs/heads/<branch>``. That destination has
    to be a legal ref before the refspec is built, and an ASCII subset
    rejected names the previous fetch accepted (shared-ci#33).
    """
    if not value or any(ord(char) < 32 or char == "\x7f" for char in value):
        raise RuntimeError("pull request branch name is not a safe git ref")
    qualified = f"refs/heads/{value}"
    result = git("check-ref-format", "--normalize", qualified)
    if result.returncode != 0 or result.stdout.strip() != qualified:
        raise RuntimeError("pull request branch name is not a safe git ref")
    return value


def remote_tips(pr: str) -> dict[str, str]:
    """Map the virtual pull refs this origin actually advertises."""
    result = git("ls-remote", "--refs", "origin", f"refs/pull/{pr}/head", f"refs/pull/{pr}/merge")
    found = {}
    if result.returncode != 0:
        return found
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and SHA.fullmatch(parts[0]):
            found[parts[1]] = parts[0]
    return found


def fail(message: str) -> int:
    print(f"::error::{message}", file=sys.stderr)
    return 1


def fetch_ref(source: str, branch: str) -> subprocess.CompletedProcess[str]:
    return git(
        "fetch", "--no-tags", "--force", "origin",
        f"+{source}:refs/heads/{branch}",
    )


def main() -> int:
    pr = os.environ.get("PR", "")
    branch = os.environ.get("BRANCH", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not pr.isdecimal() or len(repository.split("/")) != 2:
        return fail("invalid pull request coordinates")
    try:
        branch = require_ref(branch)
        event_head = require_sha(os.environ.get("EVENT_HEAD", ""), "event head")
    except RuntimeError as exc:
        return fail(str(exc))

    primary = fetch_ref(f"refs/pull/{pr}/head", branch)
    if primary.returncode == 0:
        print(f"fetched refs/pull/{pr}/head")
        return 0

    tips = remote_tips(pr)
    head_ref = f"refs/pull/{pr}/head"
    merge_ref = f"refs/pull/{pr}/merge"
    print(
        f"::error::refs/pull/{pr}/head is missing from the base repository "
        f"(git fetch exit {primary.returncode}).",
        file=sys.stderr,
    )
    print(
        f"{head_ref}: {tips.get(head_ref, 'absent')}",
        file=sys.stderr,
    )
    print(
        f"{merge_ref}: {tips.get(merge_ref, 'absent')}",
        file=sys.stderr,
    )
    try:
        pull = gh_json(f"repos/{repository}/pulls/{pr}")
        head = pull["head"]
        api_sha = require_sha(str(head["sha"]), "pull request head")
        api_ref = require_ref(str(head["ref"]))
        api_repo = str(head["repo"]["full_name"])
        state = str(pull.get("state", ""))
        mergeable = pull.get("mergeable")
    except (KeyError, TypeError, RuntimeError, json.JSONDecodeError):
        return fail(
            "could not read fresh pull request head metadata; "
            "attribution was not scanned"
        )
    print(
        f"pull request state={state} mergeable={mergeable} "
        f"head={api_sha} ref={api_ref} repo={api_repo}",
        file=sys.stderr,
    )
    if api_repo != repository:
        return fail(
            "same-repository branch fallback refused: the pull request head "
            "is in another repository, and that remote is not fetched"
        )
    if state != "open":
        return fail("same-repository branch fallback refused: the pull request is not open")
    if api_sha != event_head:
        return fail(
            "same-repository branch fallback refused: fresh head metadata "
            "does not match the event SHA, so this run would not be scanning "
            "the commit the check is bound to"
        )
    if api_ref != branch:
        return fail(
            "same-repository branch fallback refused: fresh head ref does "
            "not match the event branch"
        )
    fallback = fetch_ref(f"refs/heads/{api_ref}", branch)
    if fallback.returncode != 0:
        return fail(
            f"same-repository branch fetch of refs/heads/{api_ref} failed "
            f"(exit {fallback.returncode}); attribution was not scanned"
        )
    resolved = git("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    got = resolved.stdout.strip()
    if resolved.returncode != 0 or got != api_sha:
        return fail(
            "fetched branch object does not match fresh pull request head "
            "metadata; attribution was not scanned"
        )
    print(
        f"fetched refs/heads/{api_ref} at {got} after refs/pull/{pr}/head "
        "was missing; the object matches the pull request head"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
