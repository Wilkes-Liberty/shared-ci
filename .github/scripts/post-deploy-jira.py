#!/usr/bin/env python3
"""Move Ready for release DEV tickets to Done after a verified production deploy.

A ticket is a close candidate only when a newly deployed commit, pull request
title, branch name, or explicitly closed issue carries a direct DEV-<number>
key, or when a pull request body uses a closing keyword with that key.
A title that merely resembles a ticket summary is not a match. A pull request
that only mentions or relates to a key does not close it.

The ticket moves to Done only when it is currently Ready for release and the
script finds no outstanding live or acceptance check. Doubt leaves the ticket
open and lists it for review. Dry-run is the default. Missing Jira credentials
skip the job with exit 0. A failed deploy or health check changes nothing.

Untrusted commit, pull request and ticket text is never interpolated into a
shell. GitHub and Jira calls use argument lists or urllib with a fixed method.

Environment:
  REPOSITORY, PREVIOUS_VERSION, NEW_VERSION, DEPLOY_RUN_URL
  DEPLOY_SUCCEEDED, HEALTH_CHECK_PASSED, DRY_RUN
  GH_TOKEN or GITHUB_TOKEN
  JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
  GITHUB_STEP_SUMMARY (optional)
  POST_DEPLOY_FIXTURE, POST_DEPLOY_WRITES (tests only)
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

KEY_RE = re.compile(r"\bDEV-(\d+)\b", re.IGNORECASE)
CLOSE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]+DEV-(\d+)\b",
    re.IGNORECASE,
)
CLOSE_ISSUE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]+(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#(\d+)\b",
    re.IGNORECASE,
)
CLOSING_ISSUES_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      closingIssuesReferences(first: 50) {
        nodes { number title body }
      }
    }
  }
}
"""
RELATE_RE = re.compile(
    r"\b(?:relate[sd]?\s+to|related\s+to|refs?|references?|see|mention(?:s|ed)?)\b"
    r".{0,40}\bDEV-(\d+)\b",
    re.IGNORECASE,
)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._+/-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_URL_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+/?$"
)
READY_STATUS = "Ready for release"
DONE_STATUS = "Done"
LIVE_LABELS = {
    "live-check",
    "needs-live-check",
    "needs-live",
    "acceptance",
    "needs-acceptance",
    "acceptance-check",
    "needs-acceptance-check",
    "needs-live-verification",
}
LIVE_PHRASES = (
    "live check",
    "acceptance check",
    "needs live",
    "awaiting live",
    "awaiting acceptance",
    "done once",
    "remaining before done",
    "operator confirms",
    "verify in production",
    "production verification",
)
UNCHECKED_TASK = re.compile(r"^\s*[-*]\s+\[\s\]\s+", re.MULTILINE)
MARKER_PREFIX = "post-deploy-jira:"
JIRA_ENV_NAMES = ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")


def truthy(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def normalize_key(number: str) -> str:
    return f"DEV-{int(number)}"


def keys_in(text: str) -> list[str]:
    found = []
    seen = set()
    for match in KEY_RE.finditer(text or ""):
        key = normalize_key(match.group(1))
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


def closing_keys_in_body(body: str) -> list[str]:
    found = []
    seen = set()
    for match in CLOSE_RE.finditer(body or ""):
        key = normalize_key(match.group(1))
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


def mentioned_keys_in_body(body: str) -> list[str]:
    closing = set(closing_keys_in_body(body))
    found = []
    seen = set()
    for key in keys_in(body):
        if key in closing:
            continue
        if key not in seen:
            seen.add(key)
            found.append(key)
    for match in RELATE_RE.finditer(body or ""):
        key = normalize_key(match.group(1))
        if key not in closing and key not in seen:
            seen.add(key)
            found.append(key)
    return found


def direct_keys(*texts: str) -> list[str]:
    found = []
    seen = set()
    for text in texts:
        for key in keys_in(text):
            if key not in seen:
                seen.add(key)
                found.append(key)
    return found


def adf_text(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "\n".join(adf_text(item) for item in node)
    if not isinstance(node, dict):
        return ""
    parts = []
    if node.get("type") == "text":
        parts.append(str(node.get("text") or ""))
    for child in node.get("content") or []:
        parts.append(adf_text(child))
    return "\n".join(part for part in parts if part)


def comment_body_text(comment: dict) -> str:
    body = comment.get("body")
    if isinstance(body, str):
        return body
    return adf_text(body)


def outstanding_check(issue: dict) -> str | None:
    """Return a reason to leave the ticket open, or None if none is detected."""
    fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else issue
    labels = fields.get("labels") or []
    if not isinstance(labels, list):
        return "labels could not be read"
    for label in labels:
        name = str(label).strip().lower()
        if name in LIVE_LABELS:
            return f"label {label} indicates a live or acceptance check"
    description = fields.get("description")
    text = description if isinstance(description, str) else adf_text(description)
    comments = issue.get("comments")
    if comments is None:
        comment_field = fields.get("comment")
        if isinstance(comment_field, dict):
            comments = comment_field.get("comments")
    if comments is None:
        return "comments could not be read"
    if not isinstance(comments, list):
        return "comments could not be read"
    blobs = [text]
    for comment in comments:
        if isinstance(comment, dict):
            blobs.append(comment_body_text(comment))
        elif isinstance(comment, str):
            blobs.append(comment)
    combined = "\n".join(blobs)
    if UNCHECKED_TASK.search(combined):
        return "an unchecked task remains"
    lowered = combined.lower()
    for phrase in LIVE_PHRASES:
        if phrase in lowered:
            return f"text indicates an outstanding check ({phrase})"
    links = fields.get("issuelinks") or []
    if isinstance(links, list):
        for link in links:
            if not isinstance(link, dict):
                continue
            link_type = link.get("type") if isinstance(link.get("type"), dict) else {}
            name = str(link_type.get("name") or "").lower()
            inward = str(link_type.get("inward") or "").lower()
            outward_issue = link.get("outwardIssue") or link.get("inwardIssue") or {}
            status = ""
            if isinstance(outward_issue, dict):
                status_obj = ((outward_issue.get("fields") or {}).get("status") or {})
                if isinstance(status_obj, dict):
                    status = str(status_obj.get("name") or "")
            if name == "blocks" or "block" in inward:
                if status and status != DONE_STATUS:
                    return "an open blocking issue remains"
                if not status:
                    return "a blocking issue link could not be classified"
    return None


def marker_for(repository: str, version: str, commit: str) -> str:
    return f"{MARKER_PREFIX}{repository}:{version}:{commit}"


def already_commented(issue: dict, marker: str) -> bool:
    comments = issue.get("comments")
    fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else {}
    if comments is None and isinstance(fields.get("comment"), dict):
        comments = fields["comment"].get("comments")
    if not isinstance(comments, list):
        return False
    for comment in comments:
        text = comment_body_text(comment) if isinstance(comment, dict) else str(comment)
        if marker in text:
            return True
    return False


def issue_status(issue: dict) -> str:
    fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else issue
    status = fields.get("status")
    if isinstance(status, dict):
        return str(status.get("name") or "")
    return str(status or "")


class Skip(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class FixtureTransport:
    def __init__(self, path: str, writes_path: str | None):
        with open(path, encoding="utf-8") as handle:
            self.data = json.load(handle)
        self.writes_path = writes_path
        self.writes: list[dict] = []

    def _record(self, kind: str, method: str, path: str, body: Any) -> None:
        entry = {"kind": kind, "method": method, "path": path, "body": body}
        self.writes.append(entry)
        if self.writes_path:
            with open(self.writes_path, "w", encoding="utf-8") as handle:
                json.dump(self.writes, handle)

    def github(self, method: str, path: str, body: Any = None) -> Any:
        if method != "GET":
            self._record("github", method, path, body)
            raise RuntimeError("unexpected GitHub write")
        github = self.data.get("github") or {}
        if path in github:
            return github[path]
        bare = path.split("?", 1)[0]
        if bare in github:
            return github[bare]
        raise RuntimeError(f"missing github fixture for {path}")

    def github_graphql(self, owner: str, name: str, number: int) -> list[dict]:
        graphql = self.data.get("graphql") or {}
        nodes = graphql.get(str(number), [])
        return [item for item in nodes if isinstance(item, dict)]

    def jira(self, method: str, path: str, body: Any = None) -> Any:
        if method != "GET":
            self._record("jira", method, path, body)
            jira = self.data.get("jira") or {}
            key = f"{method} {path}"
            if key in jira:
                return jira[key]
            return {}
        jira = self.data.get("jira") or {}
        if path in jira:
            return jira[path]
        bare = path.split("?", 1)[0]
        if bare in jira:
            return jira[bare]
        key = f"GET {path}"
        if key in jira:
            return jira[key]
        raise RuntimeError(f"missing jira fixture for {path}")


class _StripAuthOnHostChange(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        old_host = urllib.parse.urlparse(req.full_url).hostname
        new_host = urllib.parse.urlparse(newurl).hostname
        if old_host != new_host:
            redirected.headers.pop("Authorization", None)
            redirected.unredirected_hdrs.pop("Authorization", None)
        return redirected


class LiveTransport:
    def __init__(self) -> None:
        self.github_bearer = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        self.jira_base = (os.environ.get("JIRA_BASE_URL") or "").rstrip("/")
        email = os.environ.get("JIRA_EMAIL") or ""
        api_value = os.environ.get("JIRA_API_TOKEN") or ""
        raw = f"{email}:{api_value}".encode("utf-8")
        self.jira_basic = base64.b64encode(raw).decode("ascii")
        self._opener = urllib.request.build_opener(_StripAuthOnHostChange)

    def github(self, method: str, path: str, body: Any = None) -> Any:
        if method != "GET":
            raise RuntimeError("GitHub writes are not used")
        url = "https://api.github.com/" + path.lstrip("/")
        request = urllib.request.Request(url, method="GET")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.github_bearer:
            request.add_header("Authorization", f"Bearer {self.github_bearer}")
        return self._read(request)

    def github_graphql(self, owner: str, name: str, number: int) -> list[dict]:
        payload = {
            "query": CLOSING_ISSUES_QUERY,
            "variables": {"owner": owner, "name": name, "number": number},
        }
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            "https://api.github.com/graphql", data=data, method="POST"
        )
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("Content-Type", "application/json")
        if self.github_bearer:
            request.add_header("Authorization", f"Bearer {self.github_bearer}")
        try:
            body = self._read(request)
        except RuntimeError:
            return []
        nodes = (
            (((body or {}).get("data") or {}).get("repository") or {})
            .get("pullRequest") or {}
        ).get("closingIssuesReferences") or {}
        items = nodes.get("nodes") if isinstance(nodes, dict) else None
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]

    def jira(self, method: str, path: str, body: Any = None) -> Any:
        url = self.jira_base + path
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", f"Basic {self.jira_basic}")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        return self._read(request)

    def _read(self, request: urllib.request.Request) -> Any:
        try:
            with self._opener.open(request, timeout=30) as response:
                payload = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"HTTP {error.code}") from error
        if not payload.strip():
            return {}
        return json.loads(payload)


def transport_from_env() -> Any:
    fixture = os.environ.get("POST_DEPLOY_FIXTURE")
    if fixture:
        return FixtureTransport(fixture, os.environ.get("POST_DEPLOY_WRITES"))
    return LiveTransport()


def resolve_commit(client: Any, repository: str, version: str) -> str:
    encoded = urllib.parse.quote(version, safe="")
    payload = client.github("GET", f"repos/{repository}/commits/{encoded}")
    sha = str((payload or {}).get("sha") or "")
    if not SHA_RE.fullmatch(sha):
        raise RuntimeError("could not resolve version to a commit")
    return sha


def list_new_commits(client: Any, repository: str, previous: str, new: str) -> tuple[list[dict], bool]:
    path = (
        f"repos/{repository}/compare/"
        f"{urllib.parse.quote(previous, safe='')}...{urllib.parse.quote(new, safe='')}"
    )
    payload = client.github("GET", path)
    commits = payload.get("commits") if isinstance(payload, dict) else None
    if not isinstance(commits, list):
        raise RuntimeError("compare did not return commits")
    total = payload.get("total_commits")
    truncated = isinstance(total, int) and total > len(commits)
    return commits, truncated


def pulls_for_commit(client: Any, repository: str, sha: str) -> list[dict]:
    payload = client.github("GET", f"repos/{repository}/commits/{sha}/pulls")
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def closed_issue(client: Any, repository: str, number: int) -> dict:
    payload = client.github("GET", f"repos/{repository}/issues/{number}")
    return payload if isinstance(payload, dict) else {}


def full_pull(client: Any, repository: str, pull: dict) -> dict:
    number = pull.get("number")
    if not isinstance(number, int):
        return pull
    try:
        payload = client.github("GET", f"repos/{repository}/pulls/{number}")
    except RuntimeError:
        return pull
    if isinstance(payload, dict):
        merged = dict(pull)
        merged.update(payload)
        return merged
    return pull


def closing_issue_numbers(client: Any, repository: str, pull: dict) -> list[int]:
    numbers: list[int] = []
    seen: set[int] = set()

    def add(value: Any) -> None:
        if isinstance(value, int) and value not in seen:
            seen.add(value)
            numbers.append(value)

    closing = pull.get("closingIssuesReferences") or pull.get("closing_issues") or []
    if isinstance(closing, dict):
        closing = closing.get("nodes") or []
    if isinstance(closing, list):
        for item in closing:
            if isinstance(item, dict):
                add(item.get("number"))
            else:
                add(item)
    body = str(pull.get("body") or "")
    for match in CLOSE_ISSUE_RE.finditer(body):
        add(int(match.group(1)))
    owner, name = repository.split("/", 1)
    pull_number = pull.get("number")
    graphql = getattr(client, "github_graphql", None)
    if callable(graphql) and isinstance(pull_number, int):
        for item in graphql(owner, name, pull_number):
            add(item.get("number"))
    return numbers


def collect_candidates(client: Any, repository: str, commits: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    close: dict[str, dict] = {}
    mention: dict[str, dict] = {}

    def add_close(key: str, evidence: dict) -> None:
        close.setdefault(key, evidence)

    def add_mention(key: str, evidence: dict) -> None:
        if key not in close:
            mention.setdefault(key, evidence)

    seen_prs: set[int] = set()
    for commit in commits:
        sha = str(commit.get("sha") or "")
        message = str(((commit.get("commit") or {}).get("message") or commit.get("message") or ""))
        subject = message.splitlines()[0] if message else ""
        for key in direct_keys(subject):
            add_close(key, {"source": "commit", "sha": sha, "subject": subject})
        if not SHA_RE.fullmatch(sha):
            continue
        for pull in pulls_for_commit(client, repository, sha):
            number = pull.get("number")
            if not isinstance(number, int) or number in seen_prs:
                continue
            seen_prs.add(number)
            pull = full_pull(client, repository, pull)
            title = str(pull.get("title") or "")
            body = str(pull.get("body") or "")
            branch = str(((pull.get("head") or {}).get("ref") or pull.get("head_ref") or ""))
            evidence = {"source": "pull", "number": number, "sha": sha}
            for key in direct_keys(title, branch):
                add_close(key, evidence)
            for key in closing_keys_in_body(body):
                add_close(key, {**evidence, "source": "closing-keyword"})
            for key in mentioned_keys_in_body(body):
                add_mention(key, {**evidence, "source": "mention"})
            for issue_number in closing_issue_numbers(client, repository, pull):
                issue = closed_issue(client, repository, issue_number)
                issue_title = str(issue.get("title") or "")
                issue_body = str(issue.get("body") or "")
                for key in direct_keys(issue_title):
                    add_close(key, {"source": "closed-issue", "number": issue_number, "sha": sha})
                for key in closing_keys_in_body(issue_body):
                    add_close(key, {"source": "closed-issue", "number": issue_number, "sha": sha})
                for key in mentioned_keys_in_body(issue_body):
                    add_mention(key, {"source": "closed-issue-mention", "number": issue_number})
                for key in direct_keys(issue_body):
                    if key not in close:
                        add_mention(key, {"source": "closed-issue-mention", "number": issue_number})
    return close, mention


def jira_get_issue(client: Any, key: str) -> dict:
    payload = client.jira(
        "GET",
        f"/rest/api/3/issue/{urllib.parse.quote(key)}?fields=summary,status,labels,description,comment,issuelinks",
    )
    if not isinstance(payload, dict):
        raise RuntimeError("issue payload was not an object")
    comments = client.jira("GET", f"/rest/api/3/issue/{urllib.parse.quote(key)}/comment")
    if isinstance(comments, dict) and isinstance(comments.get("comments"), list):
        payload = dict(payload)
        payload["comments"] = comments["comments"]
    return payload


def jira_done_transition_id(client: Any, key: str) -> str | None:
    payload = client.jira("GET", f"/rest/api/3/issue/{urllib.parse.quote(key)}/transitions")
    transitions = payload.get("transitions") if isinstance(payload, dict) else None
    if not isinstance(transitions, list):
        return None
    for item in transitions:
        if not isinstance(item, dict):
            continue
        target = item.get("to") if isinstance(item.get("to"), dict) else {}
        if str(target.get("name") or "") == DONE_STATUS:
            return str(item.get("id") or "") or None
    return None


def jira_comment(client: Any, key: str, text: str) -> None:
    paragraphs = []
    for line in text.splitlines() or [""]:
        paragraphs.append(
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": line}] if line else [],
            }
        )
    client.jira(
        "POST",
        f"/rest/api/3/issue/{urllib.parse.quote(key)}/comment",
        {"body": {"type": "doc", "version": 1, "content": paragraphs}},
    )


def jira_transition(client: Any, key: str, transition_id: str) -> None:
    client.jira(
        "POST",
        f"/rest/api/3/issue/{urllib.parse.quote(key)}/transitions",
        {"transition": {"id": transition_id}},
    )


def stale_ready_tickets(client: Any, now: datetime) -> list[dict]:
    jql = (
        'project = DEV AND status = "Ready for release" '
        'AND status CHANGED TO "Ready for release" BEFORE -3d'
    )
    query = urllib.parse.urlencode({"jql": jql, "fields": "summary,status,updated", "maxResults": "100"})
    payload = client.jira("GET", f"/rest/api/3/search/jql?{query}")
    issues = payload.get("issues") if isinstance(payload, dict) else None
    if not isinstance(issues, list):
        issues = []
    stale = []
    cutoff = now - timedelta(days=3)
    for issue in issues or []:
        if not isinstance(issue, dict):
            continue
        key = str(issue.get("key") or "")
        fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else {}
        entered = issue.get("ready_since") or fields.get("statuscategorychangedate")
        if entered:
            try:
                stamp = datetime.fromisoformat(str(entered).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                if stamp > cutoff:
                    continue
            except ValueError:
                pass
        stale.append({"key": key})
    return stale


def factual_comment(repository: str, previous: str, version: str, commit: str, run_url: str) -> str:
    marker = marker_for(repository, version, commit)
    return "\n".join(
        [
            "Production deploy verified.",
            f"Repository: {repository}",
            f"Previous version: {previous}",
            f"Deployed version: {version}",
            f"Commit: {commit}",
            f"Deploy run: {run_url}",
            marker,
        ]
    )


def write_summary(lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    print(text, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)


def unset_jira_env() -> list[str]:
    missing = []
    for name in JIRA_ENV_NAMES:
        if not (os.environ.get(name) or "").strip():
            missing.append(name)
    return missing


def validate_inputs(repository: str, previous: str, new: str, run_url: str) -> None:
    if not REPO_RE.fullmatch(repository):
        raise Skip("repository is not owner/name; post-deploy Jira update skipped")
    if previous and not VERSION_RE.fullmatch(previous):
        raise Skip("previously deployed version is not a safe ref; skipped")
    if not VERSION_RE.fullmatch(new):
        raise Skip("newly deployed version is not a safe ref; skipped")
    if not RUN_URL_RE.fullmatch(run_url):
        raise Skip("deploy run URL is not a GitHub Actions run URL; skipped")


def run(client: Any | None = None) -> int:
    repository = os.environ.get("REPOSITORY", "")
    previous = os.environ.get("PREVIOUS_VERSION", "")
    new = os.environ.get("NEW_VERSION", "")
    run_url = os.environ.get("DEPLOY_RUN_URL", "")
    deploy_ok = truthy(os.environ.get("DEPLOY_SUCCEEDED"), default=True)
    health_ok = truthy(os.environ.get("HEALTH_CHECK_PASSED"), default=True)
    dry_run = truthy(os.environ.get("DRY_RUN"), default=True)

    if not deploy_ok or not health_ok:
        write_summary(
            [
                "## Post-deploy Jira",
                "",
                "Deploy or health check did not pass. Jira was not changed.",
            ]
        )
        return 0

    missing = unset_jira_env()
    if missing and not os.environ.get("POST_DEPLOY_FIXTURE"):
        write_summary(
            [
                "## Post-deploy Jira",
                "",
                "Jira credentials are not set ("
                + ", ".join(missing)
                + "). The job was skipped and the deploy is unchanged.",
            ]
        )
        return 0

    try:
        validate_inputs(repository, previous, new, run_url)
    except Skip as skip:
        write_summary(["## Post-deploy Jira", "", skip.message])
        return 0

    client = client or transport_from_env()
    report = {
        "closed": [],
        "review": [],
        "untouched": [],
        "mentions": [],
        "stale": [],
        "dry_run": dry_run,
    }

    try:
        new_sha = resolve_commit(client, repository, new)
        commits: list[dict] = []
        truncated = False
        if previous:
            commits, truncated = list_new_commits(client, repository, previous, new)
        close, mention = collect_candidates(client, repository, commits)
        if truncated:
            for key in list(close):
                report["review"].append(
                    {"key": key, "reason": "commit list was truncated; left open"}
                )
                close.pop(key, None)
        comment = factual_comment(repository, previous or "(none)", new, new_sha, run_url)
        marker = marker_for(repository, new, new_sha)

        for key, evidence in sorted(close.items()):
            try:
                issue = jira_get_issue(client, key)
            except Exception:
                report["review"].append({"key": key, "reason": "ticket could not be read"})
                continue
            status = issue_status(issue)
            if status == DONE_STATUS:
                if already_commented(issue, marker):
                    report["untouched"].append({"key": key, "reason": "already Done with this deploy comment"})
                else:
                    report["untouched"].append({"key": key, "reason": "already Done"})
                continue
            if status != READY_STATUS:
                report["untouched"].append({"key": key, "reason": f"status is {status or 'unknown'}"})
                continue
            reason = outstanding_check(issue)
            if reason:
                report["review"].append({"key": key, "reason": reason})
                continue
            if dry_run:
                report["closed"].append({"key": key, "reason": "dry-run: would move to Done", "evidence": evidence})
                continue
            if not already_commented(issue, marker):
                jira_comment(client, key, comment)
            transition_id = jira_done_transition_id(client, key)
            if not transition_id:
                report["review"].append({"key": key, "reason": "no Done transition is available"})
                continue
            # Re-read before transitioning so a concurrent change is left alone.
            fresh = jira_get_issue(client, key)
            if issue_status(fresh) != READY_STATUS:
                report["untouched"].append({"key": key, "reason": "status changed before transition"})
                continue
            if outstanding_check(fresh):
                report["review"].append({"key": key, "reason": outstanding_check(fresh)})
                continue
            jira_transition(client, key, transition_id)
            report["closed"].append({"key": key, "reason": "moved to Done", "evidence": evidence})

        for key, evidence in sorted(mention.items()):
            if key in close:
                continue
            report["mentions"].append({"key": key, "reason": "mentioned without a direct key or closing link", "evidence": evidence})

        report["stale"] = stale_ready_tickets(client, datetime.now(timezone.utc))
    except Exception:
        write_summary(
            [
                "## Post-deploy Jira",
                "",
                "The update stopped without completing writes.",
            ]
        )
        return 1

    lines = [
        "## Post-deploy Jira",
        "",
        f"Repository: `{repository}`",
        f"Previous version: `{previous or '(none)'}`",
        f"Deployed version: `{new}`",
        f"Deploy run: {run_url}",
        f"Mode: {'dry-run' if dry_run else 'write'}",
        "",
        "### Closed or would close",
    ]
    if report["closed"]:
        for item in report["closed"]:
            lines.append(f"- {item['key']}: {item['reason']}")
    else:
        lines.append("- none")
    lines.extend(["", "### Left open for review"])
    review_items = report["review"] + [
        {"key": item["key"], "reason": item["reason"]} for item in report["mentions"]
    ]
    if review_items:
        for item in review_items:
            lines.append(f"- {item['key']}: {item['reason']}")
    else:
        lines.append("- none")
    lines.extend(["", "### Untouched"])
    if report["untouched"]:
        for item in report["untouched"]:
            lines.append(f"- {item['key']}: {item['reason']}")
    else:
        lines.append("- none")
    lines.extend(["", "### Ready for release more than 3 days"])
    if report["stale"]:
        for item in report["stale"]:
            lines.append(f"- {item['key']}")
    else:
        lines.append("- none")
    write_summary(lines)
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
