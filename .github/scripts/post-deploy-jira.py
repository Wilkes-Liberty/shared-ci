#!/usr/bin/env python3
"""Move Ready for release DEV tickets to Done after a verified production deploy.

A ticket is a close candidate only when a newly deployed commit, pull request
or explicitly closed issue uses closing wording that names the ticket
(Fixes DEV-123, Closes DEV-123, Resolves DEV-123). A bare key in a commit
subject, pull request title or branch name is a mention, not a close. Partial
wording such as "Part of" or "Left for", negations, reverts and release titles
that list tickets do not close. If any associated pull request says the work
is partial, the ticket is held.

A ticket moves to Done only when it is currently Ready for release and the
script finds positive evidence that it is eligible: no hold topic, no open
native task, Markdown checkbox or subtask, no unfinished Done-when or
acceptance section, associated pull requests merged, a Done transition
available, and complete history that never left Done or returned to Ready
for release. Doubt leaves the ticket open and lists it for review. Dry-run
is the default. Writes run only when DRY_RUN is explicitly false, and only
from a private caller whose repository input matches that caller.

Untrusted commit, pull request and ticket text is never interpolated into a
shell. GitHub and Jira calls use argument lists or urllib with a fixed method.

Environment:
  REPOSITORY, PREVIOUS_VERSION, NEW_VERSION, DEPLOY_RUN_URL
  DEPLOY_SUCCEEDED, HEALTH_CHECK_PASSED, DRY_RUN, PROXY_DEPLOYED
  DEPLOYED_VERSION (optional; defaults to NEW_VERSION)
  CALLER_REPOSITORY, CALLER_PRIVATE
  GH_TOKEN or GITHUB_TOKEN
  JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
  GITHUB_STEP_SUMMARY (optional)
  POST_DEPLOY_FIXTURE, POST_DEPLOY_WRITES, POST_DEPLOY_STATE (tests only)
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KEY_RE = re.compile(r"\bDEV-(\d+)\b", re.IGNORECASE)
CLOSE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]+"
    r"(?:\[DEV-(\d+)\]\([^)]+\)|DEV-(\d+)\b)",
    re.IGNORECASE,
)
CLOSE_ISSUE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]+"
    r"(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<num>\d+)\b",
    re.IGNORECASE,
)
NEGATION_RE = re.compile(
    r"\b(?:not|never|no|cannot|can't|won't|doesn't|does\s+not|do\s+not|"
    r"did\s+not|isn't|is\s+not)\b",
    re.IGNORECASE,
)
PARTIAL_RE = re.compile(
    r"(?:\b(?:part of|left for|partial(?:ly)?(?:\s+fix(?:es|ed)?)?|"
    r"remaining(?:\s+work)?|still open)\b.{0,60}\bDEV-(\d+)\b)"
    r"|(?:\bDEV-(\d+)\b.{0,60}\b(?:partial|remaining|left for|still open)\b)",
    re.IGNORECASE,
)
REVERT_RE = re.compile(r"^\s*revert\b|\bthis reverts commit\b", re.IGNORECASE)
REVERT_COMMIT_RE = re.compile(r"\bthis reverts commit ([0-9a-f]{7,40})\b", re.IGNORECASE)
REVERT_PR_RE = re.compile(
    r"\breverts\s+(?:(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<num>\d+)\b",
    re.IGNORECASE,
)
PR_URL_RE = re.compile(
    r"https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(?P<num>\d+)\b",
    re.IGNORECASE,
)
QUOTED_REVERT_RE = re.compile(r'^\s*revert\s+"([^"]+)"', re.IGNORECASE)
RELEASE_TITLE_RE = re.compile(
    r"^\s*(?:DEV-\d+\s*:\s*)?release\b|\brelease\s+v?\d",
    re.IGNORECASE,
)
RELATE_RE = re.compile(
    r"\b(?:relate[sd]?\s+to|related\s+to|refs?|references?|see|mention(?:s|ed)?)\b"
    r".{0,40}\bDEV-(\d+)\b",
    re.IGNORECASE,
)
CLOSING_ISSUES_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      closingIssuesReferences(first: 50, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { number title body repository { nameWithOwner } }
      }
    }
  }
}
"""
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._+/-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_URL_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+/?$"
)
READY_STATUS = "Ready for release"
DONE_STATUS = "Done"
ISSUE_FIELDS = (
    "summary,status,labels,description,issuelinks,issuetype,components,subtasks"
)
HOLD_TOPICS = (
    "alert",
    "backup",
    "certificate",
    "drift",
    "runner",
    "access",
    "security",
)
PROXY_TOPICS = (
    "proxy",
    "vps",
    "caddy",
    "public edge",
    "public-edge",
)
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
SECTION_RE = re.compile(
    r"(?im)^(?:#{1,6}\s*)?(done when|acceptance criteria|acceptance)\s*:?\s*$"
)
UNCHECKED_TASK = re.compile(r"^\s*[-*]\s+\[\s\]\s+", re.MULTILINE)
CHECKED_TASK = re.compile(r"^\s*[-*]\s+\[[xX]\]\s+", re.MULTILINE)
COMPLETION_RE = re.compile(
    r"\b(?:acceptance criteria (?:met|completed|verified)|"
    r"done when (?:items )?(?:completed|verified|met)|"
    r"recorded completion)\b",
    re.IGNORECASE,
)
MARKER_PREFIX = "post-deploy-jira:"
JIRA_ENV_NAMES = ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")
RETRY_STATUSES = {429, 500, 502, 503, 504}
WRITE_UNCERTAIN_STATUSES = {500, 502, 503, 504}
MAX_ATTEMPTS = 4
MAX_RETRY_AFTER = 60.0
PAGE_SIZE = 100
OVERLAY_REPOS = {
    "wilkes-liberty/wilkesliberty-overlay",
    "wilkes-liberty/infra-overlay",
}


def truthy(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def writes_enabled(value: str | None) -> bool:
    return (value or "").strip().lower() == "false"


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


def _negated_before(text: str, start: int) -> bool:
    line_start = text.rfind("\n", 0, start) + 1
    sentence_start = max(text.rfind(".", line_start, start), text.rfind("!", line_start, start), text.rfind("?", line_start, start))
    window_start = line_start if sentence_start < line_start else sentence_start + 1
    window = text[window_start:start]
    return bool(NEGATION_RE.search(window))


def closing_keys_in(text: str) -> list[str]:
    found = []
    seen = set()
    blob = text or ""
    if REVERT_RE.search(blob.splitlines()[0] if blob else ""):
        return []
    for match in CLOSE_RE.finditer(blob):
        if _negated_before(blob, match.start()):
            continue
        number = match.group(1) or match.group(2)
        if not number:
            continue
        key = normalize_key(number)
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


def closing_keys_in_body(body: str) -> list[str]:
    return closing_keys_in(body)


def partial_keys_in(text: str) -> list[str]:
    found = []
    seen = set()
    for match in PARTIAL_RE.finditer(text or ""):
        number = match.group(1) or match.group(2)
        if not number:
            continue
        key = normalize_key(number)
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


def mentioned_keys_in_body(body: str) -> list[str]:
    closing = set(closing_keys_in(body))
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
    node_type = node.get("type")
    if node_type == "text":
        parts.append(str(node.get("text") or ""))
    if node_type == "taskItem":
        state = str((node.get("attrs") or {}).get("state") or "TODO").upper()
        mark = "[x]" if state == "DONE" else "[ ]"
        inner = " ".join(adf_text(child) for child in (node.get("content") or []))
        parts.append(f"- {mark} {inner}".strip())
    if node_type in {"heading", "paragraph"}:
        inner = "".join(
            str(child.get("text") or "")
            for child in (node.get("content") or [])
            if isinstance(child, dict) and child.get("type") == "text"
        )
        if inner:
            parts.append(inner)
    for child in node.get("content") or []:
        if node_type == "taskItem":
            continue
        parts.append(adf_text(child))
    return "\n".join(part for part in parts if part)


def adf_open_native_task(node: Any) -> bool:
    if isinstance(node, list):
        return any(adf_open_native_task(item) for item in node)
    if not isinstance(node, dict):
        return False
    if node.get("type") == "taskItem":
        state = str((node.get("attrs") or {}).get("state") or "TODO").upper()
        if state != "DONE":
            return True
    return any(adf_open_native_task(child) for child in (node.get("content") or []))


def comment_body_text(comment: dict) -> str:
    body = comment.get("body")
    if isinstance(body, str):
        return body
    return adf_text(body)


def field_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return adf_text(value)


def issue_fields(issue: dict) -> dict:
    fields = issue.get("fields")
    return fields if isinstance(fields, dict) else issue


def normalize_topic_text(text: str) -> str:
    return re.sub(r"[-_]+", " ", (text or "").lower())


def topic_forms(topic: str) -> set[str]:
    forms = {topic, topic + "s"}
    if topic == "proxy":
        forms.add("proxies")
    if topic == "access":
        forms.add("accesses")
    if topic.endswith("y") and topic not in {"proxy"}:
        forms.add(topic[:-1] + "ies")
    return forms


def topic_matches(normalized: str, topic: str) -> bool:
    for form in topic_forms(topic):
        if re.search(rf"\b{re.escape(form)}\b", normalized):
            return True
    return False


def topic_hold_reason(issue: dict) -> str | None:
    fields = issue_fields(issue)
    blobs = [str(fields.get("summary") or "")]
    issue_type = fields.get("issuetype")
    if isinstance(issue_type, dict):
        blobs.append(str(issue_type.get("name") or ""))
    elif issue_type:
        blobs.append(str(issue_type))
    labels = fields.get("labels") or []
    if isinstance(labels, list):
        blobs.extend(str(label) for label in labels)
    components = fields.get("components") or []
    if isinstance(components, list):
        for component in components:
            if isinstance(component, dict):
                blobs.append(str(component.get("name") or ""))
            else:
                blobs.append(str(component))
    combined = normalize_topic_text(" ".join(blobs))
    for topic in HOLD_TOPICS:
        if topic_matches(combined, topic):
            return f"{topic} topic requires a recorded check before Done"
    return None


def proxy_hold_reason(issue: dict, proxy_deployed: bool) -> str | None:
    if proxy_deployed:
        return None
    fields = issue_fields(issue)
    blobs = [str(fields.get("summary") or ""), field_text(fields.get("description"))]
    labels = fields.get("labels") or []
    if isinstance(labels, list):
        blobs.extend(str(label) for label in labels)
    components = fields.get("components") or []
    if isinstance(components, list):
        for component in components:
            if isinstance(component, dict):
                blobs.append(str(component.get("name") or ""))
            else:
                blobs.append(str(component))
    combined = normalize_topic_text(" ".join(blobs))
    for topic in PROXY_TOPICS:
        if topic_matches(combined, topic) or (
            " " in topic and topic.replace("-", " ") in combined
        ):
            return "overlay deploy skipped the VPS proxy; proxy ticket held"
    return None


def section_without_completion(text: str, comments_text: str) -> str | None:
    if not SECTION_RE.search(text or ""):
        return None
    if COMPLETION_RE.search(comments_text or "") or COMPLETION_RE.search(text or ""):
        if UNCHECKED_TASK.search(text or ""):
            return "Done when or acceptance criteria still has an unchecked item"
        return None
    if CHECKED_TASK.search(text or "") and not UNCHECKED_TASK.search(text or ""):
        return None
    return "Done when or acceptance criteria has no recorded completion"


def overlay_repository(repository: str) -> bool:
    return (repository or "").strip().lower() in OVERLAY_REPOS


def outstanding_check(
    issue: dict, proxy_deployed: bool = False, repository: str = ""
) -> str | None:
    """Return a reason to leave the ticket open, or None if none is detected."""
    fields = issue_fields(issue)
    labels = fields.get("labels") or []
    if not isinstance(labels, list):
        return "labels could not be read"
    topic = topic_hold_reason(issue)
    if topic:
        return topic
    if overlay_repository(repository):
        proxy = proxy_hold_reason(issue, proxy_deployed)
        if proxy:
            return proxy
    for label in labels:
        name = str(label).strip().lower()
        if name in LIVE_LABELS:
            return f"label {label} indicates a live or acceptance check"
    description = fields.get("description")
    text = field_text(description)
    if adf_open_native_task(description):
        return "an open native task remains"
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
            if adf_open_native_task(comment.get("body")):
                return "an open native task remains"
        elif isinstance(comment, str):
            blobs.append(comment)
    combined = "\n".join(blobs)
    comments_text = "\n".join(blobs[1:])
    if UNCHECKED_TASK.search(combined):
        return "an unchecked task remains"
    section = section_without_completion(text, comments_text)
    if section:
        return section
    lowered = combined.lower()
    for phrase in LIVE_PHRASES:
        if phrase in lowered:
            return f"text indicates an outstanding check ({phrase})"
    subtasks = fields.get("subtasks")
    if subtasks is None:
        return "subtasks could not be read"
    if not isinstance(subtasks, list):
        return "subtasks could not be read"
    for subtask in subtasks:
        if not isinstance(subtask, dict):
            return "a subtask could not be classified"
        status_obj = ((subtask.get("fields") or {}).get("status") or {})
        status = str(status_obj.get("name") or "") if isinstance(status_obj, dict) else ""
        if status != DONE_STATUS:
            key = str(subtask.get("key") or "subtask")
            return f"open subtask {key} remains"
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


def issue_comments(issue: dict) -> list:
    comments = issue.get("comments")
    fields = issue_fields(issue)
    if comments is None and isinstance(fields.get("comment"), dict):
        comments = fields["comment"].get("comments")
    return comments if isinstance(comments, list) else []


def already_commented(issue: dict, marker: str) -> bool:
    for comment in issue_comments(issue):
        text = comment_body_text(comment) if isinstance(comment, dict) else str(comment)
        if marker in text:
            return True
    return False


def history_sort_key(history: dict) -> str:
    return str(history.get("created") or "")


def reopened_or_left_done(issue: dict) -> str | None:
    changelog = issue.get("changelog")
    if changelog is None:
        return "Jira history could not be read"
    if not isinstance(changelog, list):
        return "Jira history could not be read"
    if issue.get("changelog_incomplete"):
        return "Jira history is incomplete"
    ordered = sorted(
        [item for item in changelog if isinstance(item, dict)],
        key=history_sort_key,
    )
    saw_ready = False
    left_ready = False
    for history in ordered:
        for item in history.get("items") or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("field") or "") != "status":
                continue
            to_status = str(item.get("toString") or "")
            from_status = str(item.get("fromString") or "")
            if from_status == DONE_STATUS and to_status != DONE_STATUS:
                return "ticket left Done and needs manual review"
            if to_status == READY_STATUS:
                if saw_ready or left_ready:
                    return "ticket was reopened into Ready for release"
                saw_ready = True
            elif saw_ready and to_status and to_status != READY_STATUS:
                left_ready = True
    return None


def issue_status(issue: dict) -> str:
    fields = issue_fields(issue)
    status = fields.get("status")
    if isinstance(status, dict):
        return str(status.get("name") or "")
    return str(status or "")


def jira_url_is_https(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and bool(parsed.netloc) and parsed.username is None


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
        self.state_path = os.environ.get("POST_DEPLOY_STATE")
        self.issues: dict[str, dict] = {}
        self._seed_issues()
        self.faults = self.data.get("faults") or {}
        self.fault_counts: dict[str, int] = {}
        if self.state_path and Path(self.state_path).exists():
            saved = json.loads(Path(self.state_path).read_text())
            if isinstance(saved, dict) and isinstance(saved.get("issues"), dict):
                for key, value in saved["issues"].items():
                    if isinstance(value, dict):
                        self.issues[key] = value
                counts = saved.get("fault_counts")
                if isinstance(counts, dict):
                    self.fault_counts = {
                        str(key): int(value)
                        for key, value in counts.items()
                        if isinstance(value, int)
                    }
            elif isinstance(saved, dict):
                for key, value in saved.items():
                    if isinstance(value, dict):
                        self.issues[key] = value

    def _seed_issues(self) -> None:
        jira = self.data.get("jira") or {}
        comment_pages: dict[str, list[tuple[int, list]]] = {}
        changelog_pages: dict[str, list[tuple[int, list, bool]]] = {}
        for path, payload in jira.items():
            if not isinstance(payload, dict):
                continue
            if path.startswith("/rest/api/3/issue/") and "?fields=" in path:
                key = path.split("/rest/api/3/issue/", 1)[1].split("?", 1)[0]
                self.issues.setdefault(
                    key, {"key": key, "fields": {}, "comments": [], "changelog": []}
                )
                self.issues[key]["fields"] = payload.get("fields") or self.issues[key]["fields"]
                self.issues[key]["key"] = payload.get("key") or key
            elif path.startswith("/rest/api/3/issue/") and path.split("?", 1)[0].endswith("/comment"):
                key = path.split("/rest/api/3/issue/", 1)[1].split("/", 1)[0]
                self.issues.setdefault(
                    key, {"key": key, "fields": {}, "comments": [], "changelog": []}
                )
                query = urllib.parse.parse_qs(urllib.parse.urlparse("https://x" + path).query)
                start = int((query.get("startAt") or ["0"])[0])
                comment_pages.setdefault(key, []).append(
                    (start, list(payload.get("comments") or []))
                )
            elif path.startswith("/rest/api/3/issue/") and path.split("?", 1)[0].endswith("/changelog"):
                key = path.split("/rest/api/3/issue/", 1)[1].split("/", 1)[0]
                self.issues.setdefault(
                    key, {"key": key, "fields": {}, "comments": [], "changelog": []}
                )
                values = payload.get("values")
                if values is None:
                    values = payload.get("histories")
                query = urllib.parse.parse_qs(urllib.parse.urlparse("https://x" + path).query)
                start = int((query.get("startAt") or ["0"])[0])
                changelog_pages.setdefault(key, []).append(
                    (start, list(values or []), bool(payload.get("incomplete")))
                )
        for key, pages in comment_pages.items():
            pages.sort(key=lambda item: item[0])
            comments: list = []
            for _start, batch in pages:
                comments.extend(batch)
            self.issues[key]["comments"] = comments
        for key, pages in changelog_pages.items():
            pages.sort(key=lambda item: item[0])
            values: list = []
            incomplete = False
            for _start, batch, flag in pages:
                values.extend(batch)
                incomplete = incomplete or flag
            self.issues[key]["changelog"] = values
            if incomplete:
                self.issues[key]["changelog_incomplete"] = True

    def _persist(self) -> None:
        if self.state_path:
            Path(self.state_path).write_text(
                json.dumps({"issues": self.issues, "fault_counts": self.fault_counts})
            )

    def _record(self, kind: str, method: str, path: str, body: Any) -> None:
        entry = {"kind": kind, "method": method, "path": path, "body": body}
        self.writes.append(entry)
        if self.writes_path:
            with open(self.writes_path, "w", encoding="utf-8") as handle:
                json.dump(self.writes, handle)

    def _lookup(self, store: dict, path: str) -> Any:
        if path in store:
            return store[path]
        bare = path.split("?", 1)[0]
        if bare in store:
            return store[bare]
        key = f"GET {path}"
        if key in store:
            return store[key]
        raise RuntimeError(f"missing fixture for {path}")

    def github(self, method: str, path: str, body: Any = None) -> Any:
        if method != "GET":
            self._record("github", method, path, body)
            raise RuntimeError("unexpected GitHub write")
        github = self.data.get("github") or {}
        try:
            return self._lookup(github, path)
        except RuntimeError as error:
            raise RuntimeError(f"missing github fixture for {path}") from error

    def github_graphql(
        self, owner: str, name: str, number: int, cursor: str | None = None
    ) -> dict:
        graphql = self.data.get("graphql") or {}
        payload = graphql.get(str(number), [])
        if isinstance(payload, dict):
            nodes = payload.get("nodes") or []
            return {
                "nodes": [item for item in nodes if isinstance(item, dict)],
                "pageInfo": payload.get("pageInfo") or {"hasNextPage": False},
            }
        nodes = payload if isinstance(payload, list) else []
        return {
            "nodes": [item for item in nodes if isinstance(item, dict)],
            "pageInfo": {"hasNextPage": False},
        }

    def _issue_key_from_path(self, path: str) -> str | None:
        bare = path.split("?", 1)[0]
        prefix = "/rest/api/3/issue/"
        if not bare.startswith(prefix):
            return None
        return bare[len(prefix) :].split("/", 1)[0]

    def _maybe_fault(self, method: str, path: str) -> dict | None:
        bare = path.split("?", 1)[0]
        key = f"{method} {bare}"
        fault = self.faults.get(key) or self.faults.get(f"{method} {path}")
        if not isinstance(fault, dict):
            return None
        count = self.fault_counts.get(key, 0)
        limit = int(fault.get("times") or 1)
        if count >= limit:
            return None
        self.fault_counts[key] = count + 1
        self._persist()
        return fault

    def jira(self, method: str, path: str, body: Any = None) -> Any:
        if method != "GET":
            self._record("jira", method, path, body)
            issue_key = self._issue_key_from_path(path)
            fault = self._maybe_fault(method, path)
            bare = path.split("?", 1)[0]
            if issue_key and issue_key in self.issues:
                issue = self.issues[issue_key]
                if bare.endswith("/comment"):
                    save = True if fault is None else bool(fault.get("save", True))
                    if save:
                        comment_body = ""
                        if isinstance(body, dict):
                            comment_body = adf_text(body.get("body"))
                        issue.setdefault("comments", []).append({"body": comment_body})
                        self._persist()
                elif bare.endswith("/transitions"):
                    save = True if fault is None else bool(fault.get("save", True))
                    if save:
                        fields = issue.setdefault("fields", {})
                        previous = ""
                        status = fields.get("status")
                        if isinstance(status, dict):
                            previous = str(status.get("name") or "")
                        fields["status"] = {"name": DONE_STATUS}
                        issue.setdefault("changelog", []).append(
                            {
                                "created": datetime.now(timezone.utc).isoformat(),
                                "items": [
                                    {
                                        "field": "status",
                                        "fromString": previous or READY_STATUS,
                                        "toString": DONE_STATUS,
                                    }
                                ],
                            }
                        )
                        self._persist()
            if fault:
                code = fault.get("code")
                if code == "timeout":
                    raise UncertainWrite("request failed")
                if isinstance(code, int) and code in WRITE_UNCERTAIN_STATUSES:
                    raise UncertainWrite(f"HTTP {code}")
                if isinstance(code, int):
                    raise RuntimeError(f"HTTP {code}")
            jira = self.data.get("jira") or {}
            key = f"{method} {path}"
            if key in jira:
                return jira[key]
            return {}
        issue_key = self._issue_key_from_path(path)
        bare = path.split("?", 1)[0]
        if issue_key and issue_key in self.issues:
            issue = self.issues[issue_key]
            if "?fields=" in path:
                return {"key": issue_key, "fields": issue.get("fields") or {}}
            if bare.endswith("/comment"):
                comments = list(issue.get("comments") or [])
                query = urllib.parse.parse_qs(urllib.parse.urlparse("https://x" + path).query)
                start = int((query.get("startAt") or ["0"])[0])
                max_results = int((query.get("maxResults") or [str(PAGE_SIZE)])[0])
                page = comments[start : start + max_results]
                return {
                    "comments": page,
                    "total": len(comments),
                    "startAt": start,
                    "maxResults": max_results,
                }
            if bare.endswith("/changelog"):
                values = list(issue.get("changelog") or [])
                query = urllib.parse.parse_qs(urllib.parse.urlparse("https://x" + path).query)
                start = int((query.get("startAt") or ["0"])[0])
                max_results = int((query.get("maxResults") or [str(PAGE_SIZE)])[0])
                page = values[start : start + max_results]
                payload = {
                    "values": page,
                    "total": len(values),
                    "startAt": start,
                    "maxResults": max_results,
                    "isLast": start + len(page) >= len(values),
                }
                if issue.get("changelog_incomplete"):
                    payload["incomplete"] = True
                return payload
        jira = self.data.get("jira") or {}
        if "nextPageToken=" in path and "jira-search-next" in jira:
            return jira["jira-search-next"]
        try:
            return self._lookup(jira, path)
        except RuntimeError as error:
            raise RuntimeError(f"missing jira fixture for {path}") from error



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


class RetryTooLong(RuntimeError):
    pass


class UncertainWrite(RuntimeError):
    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


def retry_delay(headers: Any, attempt: int) -> float:
    raw = None
    if headers is not None:
        raw = headers.get("Retry-After")
    if raw:
        try:
            delay = max(float(raw), 0.0)
        except (TypeError, ValueError):
            delay = min(float(2**attempt), 8.0)
        else:
            if delay > MAX_RETRY_AFTER:
                raise RetryTooLong("Retry-After delay is too long for this run")
            return delay
    return min(float(2**attempt), 8.0)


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

    def github_graphql(
        self, owner: str, name: str, number: int, cursor: str | None = None
    ) -> dict:
        payload = {
            "query": CLOSING_ISSUES_QUERY,
            "variables": {
                "owner": owner,
                "name": name,
                "number": number,
                "cursor": cursor,
            },
        }
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            "https://api.github.com/graphql", data=data, method="POST"
        )
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("Content-Type", "application/json")
        if self.github_bearer:
            request.add_header("Authorization", f"Bearer {self.github_bearer}")
        body = self._read(request)
        if isinstance(body, dict) and body.get("errors"):
            raise RuntimeError("graphql request failed")
        block = (
            (((body or {}).get("data") or {}).get("repository") or {}).get("pullRequest")
            or {}
        ).get("closingIssuesReferences") or {}
        items = block.get("nodes") if isinstance(block, dict) else None
        page = block.get("pageInfo") if isinstance(block, dict) else None
        return {
            "nodes": [item for item in items if isinstance(item, dict)]
            if isinstance(items, list)
            else [],
            "pageInfo": page if isinstance(page, dict) else {"hasNextPage": False},
        }

    def jira(self, method: str, path: str, body: Any = None) -> Any:
        url = self.jira_base + path
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", f"Basic {self.jira_basic}")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        return self._read(request, write=method != "GET")

    def _read(self, request: urllib.request.Request, write: bool = False) -> Any:
        last_error: Exception | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                with self._opener.open(request, timeout=30) as response:
                    payload = response.read().decode("utf-8")
                if not payload.strip():
                    return {}
                return json.loads(payload)
            except urllib.error.HTTPError as error:
                last_error = error
                if error.code == 429 and attempt < MAX_ATTEMPTS - 1:
                    time.sleep(retry_delay(error.headers, attempt))
                    continue
                if (
                    not write
                    and error.code in WRITE_UNCERTAIN_STATUSES
                    and attempt < MAX_ATTEMPTS - 1
                ):
                    time.sleep(retry_delay(error.headers, attempt))
                    continue
                if write and error.code in WRITE_UNCERTAIN_STATUSES:
                    raise UncertainWrite(f"HTTP {error.code}") from error
                raise RuntimeError(f"HTTP {error.code}") from error
            except urllib.error.URLError as error:
                last_error = error
                if write:
                    raise UncertainWrite("request failed") from error
                if attempt < MAX_ATTEMPTS - 1:
                    time.sleep(retry_delay(None, attempt))
                    continue
                raise RuntimeError("request failed") from error
            except TimeoutError as error:
                last_error = error
                if write:
                    raise UncertainWrite("request failed") from error
                if attempt < MAX_ATTEMPTS - 1:
                    time.sleep(retry_delay(None, attempt))
                    continue
                raise RuntimeError("request failed") from error
        raise RuntimeError("request failed") from last_error


def transport_from_env() -> Any:
    fixture = os.environ.get("POST_DEPLOY_FIXTURE")
    if fixture:
        return FixtureTransport(fixture, os.environ.get("POST_DEPLOY_WRITES"))
    return LiveTransport()


def github_list(client: Any, path: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        payload = client.github("GET", f"{path}{sep}per_page={PAGE_SIZE}&page={page}")
        if isinstance(payload, list):
            batch = [item for item in payload if isinstance(item, dict)]
        elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
            batch = [item for item in payload["items"] if isinstance(item, dict)]
        else:
            break
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        page += 1
        if page > 20:
            break
    return items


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
    if not isinstance(payload, dict):
        raise RuntimeError("compare did not return an object")
    status = str(payload.get("status") or "")
    if status not in {"ahead", "identical"}:
        raise RuntimeError("compare status is not ahead or identical")
    commits = payload.get("commits")
    if not isinstance(commits, list):
        raise RuntimeError("compare did not return commits")
    total = payload.get("total_commits")
    truncated = isinstance(total, int) and total > len(commits)
    return commits, truncated


def pulls_for_commit(client: Any, repository: str, sha: str) -> list[dict]:
    return github_list(client, f"repos/{repository}/commits/{sha}/pulls")


def closed_issue(client: Any, repository: str, number: int) -> dict:
    payload = client.github("GET", f"repos/{repository}/issues/{number}")
    return payload if isinstance(payload, dict) else {}


def full_pull(client: Any, repository: str, pull: dict) -> dict:
    number = pull.get("number")
    if not isinstance(number, int):
        return pull
    payload = client.github("GET", f"repos/{repository}/pulls/{number}")
    if isinstance(payload, dict):
        merged = dict(pull)
        merged.update(payload)
        return merged
    return pull


def pull_is_merged(pull: dict) -> bool:
    if pull.get("merged") is True:
        return True
    if pull.get("merged_at"):
        return True
    return False


def closing_issue_refs(client: Any, repository: str, pull: dict) -> list[tuple[str, int]]:
    refs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def add(repo: str, value: Any) -> None:
        if isinstance(value, int) and (repo, value) not in seen:
            seen.add((repo, value))
            refs.append((repo, value))

    closing = pull.get("closingIssuesReferences") or pull.get("closing_issues") or []
    if isinstance(closing, dict):
        closing = closing.get("nodes") or []
    if isinstance(closing, list):
        for item in closing:
            if isinstance(item, dict):
                repo_info = item.get("repository") if isinstance(item.get("repository"), dict) else {}
                repo = str(repo_info.get("nameWithOwner") or repository)
                add(repo, item.get("number"))
            else:
                add(repository, item)
    body = str(pull.get("body") or "")
    for match in CLOSE_ISSUE_RE.finditer(body):
        repo = match.group("repo") or repository
        add(repo, int(match.group("num")))
    owner, name = repository.split("/", 1)
    pull_number = pull.get("number")
    graphql = getattr(client, "github_graphql", None)
    if callable(graphql) and isinstance(pull_number, int):
        cursor = None
        for _ in range(10):
            payload = graphql(owner, name, pull_number, cursor)
            if isinstance(payload, list):
                nodes = payload
                page = {"hasNextPage": False}
            elif isinstance(payload, dict):
                nodes = payload.get("nodes") or []
                page = payload.get("pageInfo") or {}
            else:
                break
            for item in nodes:
                if not isinstance(item, dict):
                    continue
                repo_info = item.get("repository") if isinstance(item.get("repository"), dict) else {}
                repo = str(repo_info.get("nameWithOwner") or repository)
                add(repo, item.get("number"))
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
            if not cursor:
                break
    return refs


def first_line(text: str) -> str:
    blob = text or ""
    return blob.splitlines()[0] if blob else ""


def is_revert_text(text: str) -> bool:
    blob = text or ""
    first = first_line(blob)
    return bool(
        REVERT_RE.search(first)
        or REVERT_COMMIT_RE.search(blob)
        or REVERT_PR_RE.search(blob)
        or QUOTED_REVERT_RE.search(first)
    )


def is_release_text(text: str) -> bool:
    return bool(RELEASE_TITLE_RE.search(first_line(text)))


def revert_targets(text: str, repository: str) -> dict[str, list]:
    blob = text or ""
    first = first_line(blob)
    commits: list[str] = []
    pulls: list[tuple[str, int]] = []
    titles: list[str] = []
    seen_commits: set[str] = set()
    seen_pulls: set[tuple[str, int]] = set()
    for match in REVERT_COMMIT_RE.finditer(blob):
        sha = match.group(1).lower()
        if sha not in seen_commits:
            seen_commits.add(sha)
            commits.append(sha)
    for match in REVERT_PR_RE.finditer(blob):
        repo = match.group("repo") or repository
        number = int(match.group("num"))
        item = (repo, number)
        if item not in seen_pulls:
            seen_pulls.add(item)
            pulls.append(item)
    if is_revert_text(blob):
        for match in PR_URL_RE.finditer(blob):
            item = (match.group("repo"), int(match.group("num")))
            if item not in seen_pulls:
                seen_pulls.add(item)
                pulls.append(item)
    quoted = QUOTED_REVERT_RE.search(first)
    if quoted:
        titles.append(quoted.group(1))
    return {"commits": commits, "pulls": pulls, "titles": titles}


def keys_closed_by_text(text: str) -> list[str]:
    if is_revert_text(text) or is_release_text(text):
        return []
    return closing_keys_in(text)


def keys_closed_by_pull(client: Any, repository: str, pull: dict) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add_keys(keys: list[str]) -> None:
        for key in keys:
            if key not in seen:
                seen.add(key)
                found.append(key)

    title = str(pull.get("title") or "")
    body = str(pull.get("body") or "")
    add_keys(keys_closed_by_text(title))
    add_keys(keys_closed_by_text(body))
    number = pull.get("number")
    if isinstance(number, int):
        for commit in github_list(client, f"repos/{repository}/pulls/{number}/commits"):
            message = str(
                ((commit.get("commit") or {}).get("message") or commit.get("message") or "")
            )
            add_keys(keys_closed_by_text(message))
    for issue_repo, issue_number in closing_issue_refs(client, repository, pull):
        issue = closed_issue(client, issue_repo, issue_number)
        add_keys(keys_closed_by_text(str(issue.get("title") or "")))
        add_keys(keys_closed_by_text(str(issue.get("body") or "")))
    return found


def resolve_short_sha(client: Any, repository: str, sha: str) -> str:
    payload = client.github(
        "GET", f"repos/{repository}/commits/{urllib.parse.quote(sha, safe='')}"
    )
    full = str((payload or {}).get("sha") or "")
    if not SHA_RE.fullmatch(full):
        raise RuntimeError("could not resolve reverted commit")
    return full


def keys_for_reverted_commit(client: Any, repository: str, sha: str) -> list[str]:
    full = resolve_short_sha(client, repository, sha)
    payload = client.github("GET", f"repos/{repository}/commits/{full}")
    message = str(((payload or {}).get("commit") or {}).get("message") or "")
    found = keys_closed_by_text(message)
    seen = set(found)
    for pull in pulls_for_commit(client, repository, full):
        pull = full_pull(client, repository, pull)
        for key in keys_closed_by_pull(client, repository, pull):
            if key not in seen:
                seen.add(key)
                found.append(key)
    return found


def keys_for_reverted_pull(client: Any, repository: str, number: int) -> list[str]:
    pull = full_pull(client, repository, {"number": number})
    return keys_closed_by_pull(client, repository, pull)


def collect_candidates(
    client: Any,
    repository: str,
    commits: list[dict],
    later_commits: list[dict] | None = None,
) -> tuple[dict[str, dict], dict[str, dict], dict[str, str], dict[str, str], bool]:
    close: dict[str, dict] = {}
    mention: dict[str, dict] = {}
    partial: dict[str, str] = {}
    revert_holds: dict[str, str] = {}
    reverts: list[dict] = []
    seen_reverts: set[str] = set()
    pulls_by_title: dict[str, list[dict]] = {}
    ambiguous = False

    def add_close(key: str, evidence: dict) -> None:
        close.setdefault(key, evidence)

    def add_mention(key: str, evidence: dict) -> None:
        if key not in close:
            mention.setdefault(key, evidence)

    def add_partial(key: str, reason: str) -> None:
        partial.setdefault(key, reason)

    def consider_text(text: str, evidence: dict, *, title: bool = False) -> None:
        blob = text or ""
        first = first_line(blob)
        if is_revert_text(blob):
            for key in keys_in(blob):
                add_mention(key, {**evidence, "source": "revert"})
            return
        if (title or evidence.get("source") == "commit") and is_release_text(first):
            for key in keys_in(blob):
                add_mention(key, {**evidence, "source": "release-title"})
            for key in partial_keys_in(blob):
                add_partial(key, "a pull request says the work is partial")
            return
        for key in closing_keys_in(blob):
            add_close(key, evidence)
        for key in partial_keys_in(blob):
            add_partial(key, "a pull request says the work is partial")
        for key in keys_in(blob):
            if key not in close:
                add_mention(key, evidence)

    def remember_revert(text: str, evidence: dict, later: bool) -> None:
        if not is_revert_text(text):
            return
        ident = f"commit:{evidence.get('sha')}"
        if ident in seen_reverts:
            existing = next(
                item
                for item in reverts
                if f"commit:{item['evidence'].get('sha')}" == ident
            )
            existing["text"] = f"{existing['text']}\n{text}"
            return
        seen_reverts.add(ident)
        reverts.append({"text": text, "evidence": evidence, "later": later})

    def walk(commit_list: list[dict], later: bool) -> None:
        seen_prs: set[int] = set()
        for commit in commit_list:
            sha = str(commit.get("sha") or "")
            message = str(
                ((commit.get("commit") or {}).get("message") or commit.get("message") or "")
            )
            evidence = {
                "source": "commit",
                "sha": sha,
                "subject": first_line(message),
            }
            remember_revert(message, evidence, later)
            if not later:
                consider_text(message, evidence)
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
                branch = str(
                    ((pull.get("head") or {}).get("ref") or pull.get("head_ref") or "")
                )
                pull_evidence = {"source": "pull", "number": number, "sha": sha}
                pulls_by_title.setdefault(title, []).append(pull)
                remember_revert(title, pull_evidence, later)
                remember_revert(body, {**pull_evidence, "source": "closing-keyword"}, later)
                if later:
                    continue
                if not pull_is_merged(pull):
                    for key in keys_in(title) + keys_in(body) + keys_in(branch):
                        add_mention(key, {**pull_evidence, "source": "unmerged-pull"})
                    continue
                consider_text(title, pull_evidence, title=True)
                consider_text(body, {**pull_evidence, "source": "closing-keyword"})
                for key in keys_in(branch):
                    add_mention(key, {**pull_evidence, "source": "branch"})
                for issue_repo, issue_number in closing_issue_refs(
                    client, repository, pull
                ):
                    issue = closed_issue(client, issue_repo, issue_number)
                    issue_title = str(issue.get("title") or "")
                    issue_body = str(issue.get("body") or "")
                    issue_evidence = {
                        "source": "closed-issue",
                        "number": issue_number,
                        "repository": issue_repo,
                        "sha": sha,
                    }
                    consider_text(issue_title, issue_evidence, title=True)
                    consider_text(issue_body, issue_evidence)

    walk(commits, later=False)
    if later_commits:
        walk(later_commits, later=True)

    target_counts: dict[str, int] = {}
    for item in reverts:
        text = item["text"]
        targets = revert_targets(text, repository)
        mapped: list[str] = []
        mapped_ok = False
        try:
            for sha in targets["commits"]:
                found = keys_for_reverted_commit(client, repository, sha)
                target_counts[f"commit:{sha}"] = target_counts.get(f"commit:{sha}", 0) + 1
                if found:
                    mapped.extend(found)
                    mapped_ok = True
                else:
                    ambiguous = True
            for repo, number in targets["pulls"]:
                found = keys_for_reverted_pull(client, repo, number)
                ident = f"pull:{repo}#{number}"
                target_counts[ident] = target_counts.get(ident, 0) + 1
                if found:
                    mapped.extend(found)
                    mapped_ok = True
                else:
                    ambiguous = True
            for title in targets["titles"]:
                matches = pulls_by_title.get(title) or []
                found: list[str] = []
                if len(matches) == 1:
                    found = keys_closed_by_pull(client, repository, matches[0])
                elif keys_closed_by_text(title) or keys_in(title):
                    found = keys_closed_by_text(title) or keys_in(title)
                ident = f"title:{title}"
                target_counts[ident] = target_counts.get(ident, 0) + 1
                if found:
                    mapped.extend(found)
                    mapped_ok = True
                else:
                    ambiguous = True
            named = keys_in(text)
            if named:
                mapped.extend(named)
                mapped_ok = True
            if is_revert_text(text) and QUOTED_REVERT_RE.search(first_line(text)):
                quoted = QUOTED_REVERT_RE.search(first_line(text))
                if quoted and is_revert_text(quoted.group(1)):
                    for key in mapped or list(close):
                        revert_holds.setdefault(key, "repeated revert needs review")
            if not mapped_ok:
                ambiguous = True
        except Exception:
            ambiguous = True
            continue
        reason = (
            "later revert after the selected range"
            if item["later"]
            else "reverted in this release"
        )
        for key in mapped:
            revert_holds.setdefault(key, reason)

    if any(count > 1 for count in target_counts.values()):
        for key in list(close) + list(revert_holds):
            revert_holds[key] = "repeated revert needs review"

    if ambiguous:
        for key in list(close):
            revert_holds[key] = "ambiguous revert"
        return close, mention, partial, revert_holds, True

    for key in list(close):
        if key in revert_holds:
            close.pop(key, None)
            mention.setdefault(key, {"source": "revert"})
    return close, mention, partial, revert_holds, False



def jira_paginate_comments(client: Any, key: str) -> list[dict]:
    comments: list[dict] = []
    start = 0
    quoted = urllib.parse.quote(key)
    while True:
        payload = client.jira(
            "GET",
            f"/rest/api/3/issue/{quoted}/comment?startAt={start}&maxResults={PAGE_SIZE}",
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("comments"), list):
            raise RuntimeError("comments could not be read")
        batch = [item for item in payload["comments"] if isinstance(item, dict)]
        comments.extend(batch)
        total = payload.get("total")
        start += len(batch)
        if not batch:
            break
        if isinstance(total, int) and start >= total:
            break
        if len(batch) < PAGE_SIZE and not isinstance(total, int):
            break
        if start > 2000:
            break
    return comments


def jira_paginate_changelog(client: Any, key: str) -> tuple[list[dict], bool]:
    histories: list[dict] = []
    start = 0
    incomplete = False
    quoted = urllib.parse.quote(key)
    while True:
        payload = client.jira(
            "GET",
            f"/rest/api/3/issue/{quoted}/changelog?startAt={start}&maxResults={PAGE_SIZE}",
        )
        if not isinstance(payload, dict):
            raise RuntimeError("changelog could not be read")
        values = payload.get("values")
        if values is None:
            values = payload.get("histories")
        if not isinstance(values, list):
            raise RuntimeError("changelog could not be read")
        batch = [item for item in values if isinstance(item, dict)]
        histories.extend(batch)
        total = payload.get("total")
        start += len(batch)
        if payload.get("incomplete"):
            incomplete = True
            break
        if not batch:
            break
        if isinstance(total, int) and start >= total:
            break
        if payload.get("isLast") is True:
            break
        if len(batch) < PAGE_SIZE and not isinstance(total, int):
            break
        if start > 2000:
            incomplete = True
            break
    return histories, incomplete


def jira_get_issue(client: Any, key: str) -> dict:
    quoted = urllib.parse.quote(key)
    payload = client.jira("GET", f"/rest/api/3/issue/{quoted}?fields={ISSUE_FIELDS}")
    if not isinstance(payload, dict):
        raise RuntimeError("issue payload was not an object")
    payload = dict(payload)
    payload["comments"] = jira_paginate_comments(client, key)
    histories, incomplete = jira_paginate_changelog(client, key)
    payload["changelog"] = histories
    if incomplete:
        payload["changelog_incomplete"] = True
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
    stale = []
    cutoff = now - timedelta(days=3)
    token = None
    for _ in range(20):
        params = {"jql": jql, "fields": "summary,status,updated", "maxResults": "100"}
        if token:
            params["nextPageToken"] = token
        query = urllib.parse.urlencode(params)
        payload = client.jira("GET", f"/rest/api/3/search/jql?{query}")
        issues = payload.get("issues") if isinstance(payload, dict) else None
        if not isinstance(issues, list):
            issues = []
        for issue in issues:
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
        if not isinstance(payload, dict) or payload.get("isLast") is True:
            break
        token = payload.get("nextPageToken")
        if not token:
            break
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


def warn(message: str) -> None:
    print(f"::warning::{message}")


def error(message: str) -> None:
    print(f"::error::{message}")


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


def render_report(
    repository: str,
    previous: str,
    new: str,
    run_url: str,
    dry_run: bool,
    report: dict,
    incomplete: str | None = None,
) -> None:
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
    if incomplete:
        lines.extend(["", f"The update stopped before finishing. {incomplete}"])
        if report["closed"]:
            lines.append("Tickets already closed in this run:")
            for item in report["closed"]:
                lines.append(f"- {item['key']}")
        else:
            lines.append("No ticket was closed before the stop.")
        partial_items = report.get("partial") or []
        if partial_items:
            lines.append("Tickets with a comment or an unfinished transition:")
            for item in partial_items:
                lines.append(f"- {item['key']}: {item['reason']}")
    write_summary(lines)


def hold_reason_for(
    issue: dict,
    proxy_deployed: bool,
    partial_reason: str | None,
    repository: str = "",
    revert_reason: str | None = None,
) -> str | None:
    if revert_reason:
        return revert_reason
    if partial_reason:
        return partial_reason
    reopen = reopened_or_left_done(issue)
    if reopen:
        return reopen
    return outstanding_check(
        issue, proxy_deployed=proxy_deployed, repository=repository
    )


def caller_refusal() -> str | None:
    caller = (os.environ.get("CALLER_REPOSITORY") or "").strip()
    private = (os.environ.get("CALLER_PRIVATE") or "").strip().lower()
    repository = (os.environ.get("REPOSITORY") or "").strip()
    if caller.lower() == "wilkes-liberty/shared-ci" or private not in {
        "true",
        "1",
        "yes",
    }:
        return "Post-deploy Jira runs only from a private caller repository."
    if not caller or caller != repository:
        return "Repository input must equal the caller repository."
    return None


def refuse_public(message: str) -> int:
    error(message)
    write_summary(["## Post-deploy Jira", "", message])
    return 1


def marker_present(client: Any, key: str, marker: str) -> bool:
    comments = jira_paginate_comments(client, key)
    issue = {"comments": comments}
    return already_commented(issue, marker)


def post_comment_reconciled(client: Any, key: str, text: str, marker: str) -> str | None:
    try:
        jira_comment(client, key, text)
        return None
    except UncertainWrite:
        pass
    except RetryTooLong:
        raise
    try:
        if marker_present(client, key, marker):
            return None
    except Exception:
        return "comment write was uncertain and comments could not be re-read"
    try:
        jira_comment(client, key, text)
        return None
    except UncertainWrite:
        try:
            if marker_present(client, key, marker):
                return None
        except Exception:
            return "comment write was uncertain and comments could not be re-read"
        return "comment was not stored; ticket left retryable"
    except RetryTooLong:
        raise
    return None


def transition_reconciled(
    client: Any, key: str, transition_id: str, marker: str
) -> str | None:
    try:
        jira_transition(client, key, transition_id)
        return None
    except UncertainWrite:
        pass
    except RetryTooLong:
        raise
    try:
        fresh = jira_get_issue(client, key)
    except Exception:
        return "transition write was uncertain and status could not be re-read"
    if issue_status(fresh) == DONE_STATUS:
        return None
    if issue_status(fresh) != READY_STATUS:
        return "status changed before transition"
    if reopened_or_left_done(fresh):
        return reopened_or_left_done(fresh)
    try:
        jira_transition(client, key, transition_id)
        return None
    except UncertainWrite:
        try:
            fresh = jira_get_issue(client, key)
        except Exception:
            return "transition write was uncertain and status could not be re-read"
        if issue_status(fresh) == DONE_STATUS:
            return None
        return "transition did not complete; ticket left retryable"
    except RetryTooLong:
        raise
    return None


def run(client: Any | None = None) -> int:
    refusal = caller_refusal()
    if refusal:
        return refuse_public(refusal)

    repository = os.environ.get("REPOSITORY", "")
    previous = os.environ.get("PREVIOUS_VERSION", "")
    new = os.environ.get("NEW_VERSION", "")
    deployed = os.environ.get("DEPLOYED_VERSION") or new
    run_url = os.environ.get("DEPLOY_RUN_URL", "")
    deploy_ok = truthy(os.environ.get("DEPLOY_SUCCEEDED"), default=False)
    health_ok = truthy(os.environ.get("HEALTH_CHECK_PASSED"), default=False)
    dry_run = not writes_enabled(os.environ.get("DRY_RUN"))
    proxy_deployed = truthy(os.environ.get("PROXY_DEPLOYED"), default=False)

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
        warn(
            "Jira credentials are not set ("
            + ", ".join(missing)
            + "). Post-deploy Jira update skipped."
        )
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

    jira_url = (os.environ.get("JIRA_BASE_URL") or "").strip()
    if jira_url and not jira_url_is_https(jira_url):
        error("Jira URL must use HTTPS. Jira was not changed.")
        write_summary(
            [
                "## Post-deploy Jira",
                "",
                "Jira URL must use HTTPS. Jira was not changed.",
            ]
        )
        return 1

    if not previous:
        error(
            "Previously deployed version is empty. Re-run with an explicit "
            "previous-version and new-version range."
        )
        write_summary(
            [
                "## Post-deploy Jira",
                "",
                "Previously deployed version is empty. Jira was not changed.",
                "Recover from the private caller repository with the explicit "
                "version range that the failed or skipped run should have processed.",
            ]
        )
        return 1

    try:
        validate_inputs(repository, previous, new, run_url)
        if deployed and not VERSION_RE.fullmatch(deployed):
            raise Skip("deployed version is not a safe ref; skipped")
    except Skip as skip:
        warn(skip.message)
        write_summary(["## Post-deploy Jira", "", skip.message])
        return 1

    client = client or transport_from_env()
    report = {
        "closed": [],
        "review": [],
        "untouched": [],
        "mentions": [],
        "stale": [],
        "partial": [],
        "dry_run": dry_run,
    }
    lookup_failed = False
    commented_keys: set[str] = set()

    try:
        new_sha = resolve_commit(client, repository, new)
        commits, truncated = list_new_commits(client, repository, previous, new)
        later_commits: list[dict] = []
        later_truncated = False
        if deployed and deployed != new:
            later_commits, later_truncated = list_new_commits(
                client, repository, new, deployed
            )
        close, mention, partial, revert_holds, ambiguous = collect_candidates(
            client, repository, commits, later_commits
        )
        if truncated or later_truncated:
            for key in list(close):
                report["review"].append(
                    {"key": key, "reason": "commit list was truncated; left open"}
                )
                close.pop(key, None)
        if ambiguous:
            for key in sorted(set(list(close) + list(revert_holds) + list(mention))):
                if key in close or key in revert_holds:
                    report["review"].append({"key": key, "reason": "ambiguous revert"})
                    close.pop(key, None)
        comment = factual_comment(repository, previous, new, new_sha, run_url)
        marker = marker_for(repository, new, new_sha)

        held_keys = set(revert_holds)
        for key, evidence in sorted(close.items()):
            try:
                issue = jira_get_issue(client, key)
            except Exception:
                lookup_failed = True
                report["review"].append({"key": key, "reason": "ticket could not be read"})
                continue
            status = issue_status(issue)
            if status == DONE_STATUS:
                if already_commented(issue, marker):
                    report["untouched"].append(
                        {"key": key, "reason": "already Done with this deploy comment"}
                    )
                else:
                    report["untouched"].append({"key": key, "reason": "already Done"})
                continue
            if status != READY_STATUS:
                report["untouched"].append(
                    {"key": key, "reason": f"status is {status or 'unknown'}"}
                )
                continue
            reason = hold_reason_for(
                issue,
                proxy_deployed,
                partial.get(key),
                repository=repository,
                revert_reason=revert_holds.get(key),
            )
            if reason:
                report["review"].append({"key": key, "reason": reason})
                continue
            try:
                transition_id = jira_done_transition_id(client, key)
            except Exception:
                lookup_failed = True
                report["review"].append(
                    {"key": key, "reason": "Done transition could not be read"}
                )
                continue
            if not transition_id:
                report["review"].append(
                    {"key": key, "reason": "no Done transition is available"}
                )
                continue
            if dry_run:
                report["closed"].append(
                    {"key": key, "reason": "dry-run: would move to Done", "evidence": evidence}
                )
                continue
            commented = already_commented(issue, marker)
            if not commented:
                comment_error = post_comment_reconciled(client, key, comment, marker)
                if comment_error:
                    lookup_failed = True
                    report["partial"].append({"key": key, "reason": comment_error})
                    report["review"].append({"key": key, "reason": comment_error})
                    continue
                commented = True
            if commented:
                commented_keys.add(key)
            try:
                fresh = jira_get_issue(client, key)
            except Exception:
                lookup_failed = True
                report["partial"].append(
                    {"key": key, "reason": "comment stored; ticket could not be re-read"}
                )
                report["review"].append(
                    {"key": key, "reason": "comment stored; ticket could not be re-read"}
                )
                continue
            if issue_status(fresh) != READY_STATUS:
                report["untouched"].append(
                    {"key": key, "reason": "status changed before transition"}
                )
                if commented:
                    report["partial"].append(
                        {
                            "key": key,
                            "reason": "comment stored; status changed before transition",
                        }
                    )
                continue
            fresh_reason = hold_reason_for(
                fresh,
                proxy_deployed,
                partial.get(key),
                repository=repository,
                revert_reason=revert_holds.get(key),
            )
            if fresh_reason:
                report["review"].append({"key": key, "reason": fresh_reason})
                if commented:
                    report["partial"].append(
                        {
                            "key": key,
                            "reason": f"comment stored; held before transition ({fresh_reason})",
                        }
                    )
                continue
            transition_error = transition_reconciled(
                client, key, transition_id, marker
            )
            if transition_error:
                lookup_failed = True
                report["partial"].append(
                    {
                        "key": key,
                        "reason": f"comment stored; {transition_error}",
                    }
                )
                report["review"].append(
                    {"key": key, "reason": f"comment stored; {transition_error}"}
                )
                continue
            report["closed"].append(
                {"key": key, "reason": "moved to Done", "evidence": evidence}
            )

        for key, reason in sorted(revert_holds.items()):
            if any(item["key"] == key for item in report["review"]):
                continue
            if any(item["key"] == key for item in report["closed"]):
                continue
            report["review"].append({"key": key, "reason": reason})

        for key, evidence in sorted(mention.items()):
            if key in close or key in held_keys:
                continue
            reason = "mentioned without explicit closing wording"
            if key in partial:
                reason = partial[key]
            if key in revert_holds:
                reason = revert_holds[key]
            report["mentions"].append({"key": key, "reason": reason, "evidence": evidence})

        for key, reason in sorted(partial.items()):
            if key in close or any(item["key"] == key for item in report["mentions"]):
                if key in close:
                    continue
            if key not in close and not any(item["key"] == key for item in report["review"]):
                if not any(item["key"] == key for item in report["mentions"]):
                    report["review"].append({"key": key, "reason": reason})

        report["stale"] = stale_ready_tickets(client, datetime.now(timezone.utc))
    except RetryTooLong:
        for key in sorted(commented_keys):
            if not any(item["key"] == key for item in report["closed"]):
                report["partial"].append(
                    {"key": key, "reason": "comment stored; retry delay too long"}
                )
        render_report(
            repository,
            previous,
            new,
            run_url,
            dry_run,
            report,
            incomplete="Retry-After delay is too long for this run.",
        )
        error("Retry-After delay is too long for this run.")
        return 1
    except Exception:
        for key in sorted(commented_keys):
            if not any(item["key"] == key for item in report["closed"]):
                if not any(item["key"] == key for item in report["partial"]):
                    report["partial"].append(
                        {"key": key, "reason": "comment stored; update did not finish"}
                    )
        render_report(
            repository,
            previous,
            new,
            run_url,
            dry_run,
            report,
            incomplete="A lookup or write failed.",
        )
        error("Post-deploy Jira update failed. See the report for tickets already closed.")
        return 1

    if lookup_failed:
        render_report(
            repository,
            previous,
            new,
            run_url,
            dry_run,
            report,
            incomplete="One or more ticket lookups or writes failed. Re-run with the same version range.",
        )
        error("One or more ticket lookups or writes failed. Re-run with the same version range.")
        return 1
    render_report(repository, previous, new, run_url, dry_run, report)
    return 0



def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
