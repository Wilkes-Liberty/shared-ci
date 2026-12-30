"""Post-deploy Jira reconciliation after a verified production deploy. DEV-2632."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "post-deploy-jira.py"
WORKFLOW = ROOT / ".github" / "workflows" / "post-deploy-jira.yml"
README = ROOT / "README.md"

sys.path.insert(0, str(SCRIPT.parent))
import importlib.util

spec = importlib.util.spec_from_file_location("post_deploy_jira", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

SHA_OLD = "a" * 40
SHA_NEW = "b" * 40
SHA_REVERT = "c" * 40
SHA_LATER = "d" * 40
REPO = "Wilkes-Liberty/webcms"
OVERLAY_REPO = "Wilkes-Liberty/wilkesliberty-overlay"
RUN_URL = "https://github.com/Wilkes-Liberty/webcms/actions/runs/99"
OVERLAY_RUN_URL = "https://github.com/Wilkes-Liberty/wilkesliberty-overlay/actions/runs/99"
ISSUE_FIELDS = mod.ISSUE_FIELDS
NORMAL_HISTORY = [
    {
        "created": "2026-12-01T00:00:00.000+0000",
        "items": [
            {
                "field": "status",
                "fromString": "To Do",
                "toString": "Ready for release",
            }
        ],
    }
]

BACKUP_ACCESS_DESCRIPTION = (
    "Direct access to the backup store is still unverified. A restore from "
    "the latest backup also remains unconfirmed."
)
RUNNER_DONE_WHEN_DESCRIPTION = """## What happens

A runner job cannot reach its service container by name.

## Done when

* A runner job resolves its service alias by name.
* The host check covers a service reached by name.
"""
PART_OF_BODY = (
    "Follow-up noted on the tracker. Part of DEV-100.\n\n"
    "## What\n\n"
    "- The package manifest now requires the missing library.\n"
)
LEFT_FOR_BODY = (
    "Merge this to install the remaining packages.\n\n"
    "## Left for DEV-200\n\n"
    "Editor checks and the later rollout are still open.\n"
)


def issue(
    key,
    status="Ready for release",
    labels=None,
    description="",
    comments=None,
    summary="Ship the catalog cache",
    issuetype="Task",
    components=None,
    subtasks=None,
):
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "status": {"name": status},
            "labels": labels or [],
            "description": description,
            "issuelinks": [],
            "issuetype": {"name": issuetype},
            "components": components or [],
            "subtasks": subtasks if subtasks is not None else [],
        },
        "comments": comments if comments is not None else [],
        "changelog": list(NORMAL_HISTORY),
    }


class MatchingTest(unittest.TestCase):
    def test_direct_key_in_subject_title_and_branch(self):
        self.assertEqual(mod.direct_keys("DEV-123: ship it"), ["DEV-123"])
        self.assertEqual(mod.direct_keys("dev-9 title"), ["DEV-9"])
        self.assertEqual(mod.direct_keys("feature/DEV-44-cache"), ["DEV-44"])

    def test_title_similarity_is_not_a_key(self):
        self.assertEqual(mod.direct_keys("Release 9.9.9"), [])
        self.assertEqual(mod.keys_in("Update MCP Sentinel to 3.12.0"), [])

    def test_closing_keyword_counts_and_relate_does_not(self):
        self.assertEqual(mod.closing_keys_in_body("Fixes DEV-10"), ["DEV-10"])
        self.assertEqual(
            mod.closing_keys_in_body(
                "Fixes [DEV-123](https://example.atlassian.net/browse/DEV-123)"
            ),
            ["DEV-123"],
        )
        self.assertEqual(mod.closing_keys_in_body("Relates to DEV-10"), [])
        self.assertEqual(mod.mentioned_keys_in_body("Relates to DEV-10"), ["DEV-10"])
        self.assertEqual(mod.mentioned_keys_in_body("See DEV-11 for context"), ["DEV-11"])

    def test_negation_and_partial_wording_do_not_close(self):
        self.assertEqual(mod.closing_keys_in("This does not fix DEV-100"), [])
        self.assertEqual(mod.partial_keys_in("Part of DEV-100."), ["DEV-100"])
        self.assertEqual(mod.partial_keys_in("## Left for DEV-200"), ["DEV-200"])
        self.assertEqual(mod.closing_keys_in("Revert \"Fixes DEV-12\""), [])

    def test_malicious_title_does_not_create_a_key_from_shell(self):
        title = "DEV-1: $(touch /tmp/pwned-post-deploy) `reboot`"
        self.assertEqual(mod.direct_keys(title), ["DEV-1"])

    def test_adf_native_task_state_is_preserved(self):
        description = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "taskList",
                    "content": [
                        {
                            "type": "taskItem",
                            "attrs": {"localId": "1", "state": "TODO"},
                            "content": [{"type": "text", "text": "Confirm backup restore"}],
                        }
                    ],
                }
            ],
        }
        self.assertTrue(mod.adf_open_native_task(description))
        self.assertIn("[ ]", mod.adf_text(description))


class PostDeployJiraScriptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="post-deploy-jira-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = self.root / "fixture.json"
        self.writes = self.root / "writes.json"
        self.summary = self.root / "summary.md"
        self.state = self.root / "state.json"
        self.pwned = Path("/tmp/pwned-post-deploy")
        if self.pwned.exists():
            self.pwned.unlink()

    def base_github(
        self,
        subject,
        title,
        body="",
        branch="feature/work",
        extra_pull=None,
        merged=True,
    ):
        pull = {
            "number": 7,
            "title": title,
            "body": body,
            "head": {"ref": branch},
            "merged": merged,
            "merged_at": "2026-12-30T05:13:43Z" if merged else None,
        }
        if extra_pull:
            pull.update(extra_pull)
        return {
            f"repos/{REPO}/commits/v1.0.0": {"sha": SHA_OLD},
            f"repos/{REPO}/commits/v1.1.0": {"sha": SHA_NEW},
            f"repos/{REPO}/compare/v1.0.0...v1.1.0": {
                "status": "ahead",
                "total_commits": 1,
                "commits": [
                    {
                        "sha": SHA_NEW,
                        "commit": {"message": subject},
                    }
                ],
            },
            f"repos/{REPO}/commits/{SHA_NEW}/pulls": [pull],
            f"repos/{REPO}/pulls/7": pull,
            f"repos/{REPO}/pulls/7/commits": [],
        }

    def jira_bundle(self, tickets, stale=None, extra=None):
        data = {
            "/rest/api/3/search/jql": {"issues": stale or [], "isLast": True},
        }
        for ticket in tickets:
            key = ticket["key"]
            data[f"/rest/api/3/issue/{key}?fields={ISSUE_FIELDS}"] = {
                "key": key,
                "fields": ticket["fields"],
            }
            data[f"/rest/api/3/issue/{key}/comment"] = {
                "comments": ticket.get("comments") or [],
                "total": len(ticket.get("comments") or []),
                "maxResults": 100,
                "startAt": 0,
            }
            data[f"/rest/api/3/issue/{key}/changelog"] = {
                "values": ticket.get("changelog") or [],
                "total": len(ticket.get("changelog") or []),
                "isLast": True,
            }
            data[f"/rest/api/3/issue/{key}/transitions"] = {
                "transitions": [{"id": "31", "to": {"name": "Done"}}]
            }
        if extra:
            data.update(extra)
        return data

    def run_script(self, github, jira, extra_env=None, graphql=None, faults=None):
        payload = {"github": github, "jira": jira, "graphql": graphql or {}}
        if faults:
            payload["faults"] = faults
        self.fixture.write_text(json.dumps(payload))
        env = os.environ.copy()
        env.update(
            {
                "REPOSITORY": REPO,
                "PREVIOUS_VERSION": "v1.0.0",
                "NEW_VERSION": "v1.1.0",
                "DEPLOY_RUN_URL": RUN_URL,
                "DEPLOY_SUCCEEDED": "true",
                "HEALTH_CHECK_PASSED": "true",
                "PROXY_DEPLOYED": "true",
                "DRY_RUN": "false",
                "CALLER_REPOSITORY": REPO,
                "CALLER_PRIVATE": "true",
                "POST_DEPLOY_FIXTURE": str(self.fixture),
                "POST_DEPLOY_WRITES": str(self.writes),
                "POST_DEPLOY_STATE": str(self.state),
                "GITHUB_STEP_SUMMARY": str(self.summary),
                "JIRA_BASE_URL": "https://example.invalid",
                "JIRA_EMAIL": "bot@example.invalid",
                "JIRA_API_TOKEN": "fixture-token",
            }
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            env=env,
            text=True,
            capture_output=True,
        )

    def recorded_writes(self):
        if not self.writes.exists():
            return []
        return json.loads(self.writes.read_text())

    def stored_issue(self, key):
        if not self.state.exists():
            return {}
        payload = json.loads(self.state.read_text())
        issues = payload.get("issues") if isinstance(payload, dict) else payload
        if not isinstance(issues, dict):
            return {}
        return issues.get(key) or {}

    def test_direct_key_closes(self):
        github = self.base_github("Fixes DEV-100", "Fixes DEV-100")
        jira = self.jira_bundle([issue("DEV-100")])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        writes = self.recorded_writes()
        paths = [item["path"] for item in writes]
        self.assertTrue(any(path.endswith("/comment") for path in paths))
        self.assertTrue(any(path.endswith("/transitions") for path in paths))
        self.assertIn("DEV-100: moved to Done", result.stdout)
        self.assertNotIn("fixture-token", result.stdout)
        self.assertNotIn("bot@example.invalid", result.stdout)

    def test_title_only_match_does_not_close(self):
        github = self.base_github(
            "Release 9.9.9",
            "Release 9.9.9",
            branch="release-9-9-9",
        )
        ticket = issue("DEV-200")
        ticket["fields"]["summary"] = "Release 9.9.9"
        jira = self.jira_bundle([ticket])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("DEV-200: moved to Done", result.stdout)
        self.assertIn("Closed or would close\n- none", result.stdout)

    def test_mere_mention_does_not_close(self):
        github = self.base_github(
            "Adjust logging",
            "Adjust logging",
            body="Relates to DEV-300. See DEV-300 for context.",
            branch="adjust-logging",
        )
        jira = self.jira_bundle([issue("DEV-300")])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-300: mentioned without explicit closing wording", result.stdout)

    def test_wrong_status_untouched(self):
        github = self.base_github("Fixes DEV-400", "Fixes DEV-400")
        jira = self.jira_bundle([issue("DEV-400", status="In Progress")])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-400: status is In Progress", result.stdout)

    def test_failed_deploy_does_nothing(self):
        github = self.base_github("Fixes DEV-500", "Fixes DEV-500")
        jira = self.jira_bundle([issue("DEV-500")])
        result = self.run_script(
            github, jira, extra_env={"DEPLOY_SUCCEEDED": "false", "HEALTH_CHECK_PASSED": "true"}
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("Jira was not changed", result.stdout)

    def test_failed_health_check_does_nothing(self):
        github = self.base_github("Fixes DEV-501", "Fixes DEV-501")
        jira = self.jira_bundle([issue("DEV-501")])
        result = self.run_script(
            github, jira, extra_env={"HEALTH_CHECK_PASSED": "false"}
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("Jira was not changed", result.stdout)

    def test_dry_run_writes_nothing(self):
        github = self.base_github("Fixes DEV-600", "Fixes DEV-600")
        jira = self.jira_bundle([issue("DEV-600")])
        result = self.run_script(github, jira, extra_env={"DRY_RUN": "true"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-600: dry-run: would move to Done", result.stdout)

    def test_repeat_run_is_idempotent(self):
        marker = mod.marker_for(REPO, "v1.1.0", SHA_NEW)
        github = self.base_github("Fixes DEV-700", "Fixes DEV-700")
        first = self.jira_bundle([issue("DEV-700")])
        result = self.run_script(github, first)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(len(self.recorded_writes()), 2)

        stored = self.stored_issue("DEV-700")
        self.assertEqual(stored.get("fields", {}).get("status", {}).get("name"), "Done")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.writes.unlink()
        result = self.run_script(github, first)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("already Done", result.stdout)
        stored = self.stored_issue("DEV-700")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertIn(marker, json.dumps(stored.get("comments")))

    def test_malicious_pr_title_is_harmless(self):
        title = "Fixes DEV-800: $(touch /tmp/pwned-post-deploy) `id`"
        github = self.base_github(title, title)
        jira = self.jira_bundle([issue("DEV-800")])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertFalse(self.pwned.exists())
        self.assertIn("DEV-800: moved to Done", result.stdout)

    def test_missing_secret_skips_cleanly(self):
        env = os.environ.copy()
        env.update(
            {
                "REPOSITORY": REPO,
                "PREVIOUS_VERSION": "v1.0.0",
                "NEW_VERSION": "v1.1.0",
                "DEPLOY_RUN_URL": RUN_URL,
                "DEPLOY_SUCCEEDED": "true",
                "HEALTH_CHECK_PASSED": "true",
                "DRY_RUN": "false",
                "CALLER_REPOSITORY": REPO,
                "CALLER_PRIVATE": "true",
                "GITHUB_STEP_SUMMARY": str(self.summary),
            }
        )
        for name in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "POST_DEPLOY_FIXTURE"):
            env.pop(name, None)
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            env=env,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("skipped", result.stdout.lower())
        self.assertIn("::warning::", result.stdout)
        self.assertNotIn("fixture-token", result.stdout)
        self.assertNotIn("fixture-token", result.stderr)

    def test_stale_ready_tickets_are_reported(self):
        github = self.base_github("Fixes DEV-100", "Fixes DEV-100")
        stale = [
            {
                "key": "DEV-10",
                "fields": {"summary": "old", "status": {"name": "Ready for release"}},
                "ready_since": "2026-01-01T00:00:00+00:00",
            }
        ]
        jira = self.jira_bundle([issue("DEV-100")], stale=stale)
        result = self.run_script(github, jira, extra_env={"DRY_RUN": "true"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-10", result.stdout)
        self.assertIn("Ready for release more than 3 days", result.stdout)

    def test_live_check_leaves_ticket_open(self):
        github = self.base_github("Fixes DEV-900", "Fixes DEV-900")
        jira = self.jira_bundle(
            [issue("DEV-900", description="Done once the operator confirms the live check.")]
        )
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-900:", result.stdout)
        self.assertIn("Left open for review", result.stdout)


class ReviewRegressionTest(PostDeployJiraScriptTest):
    def test_hold_backup_and_access_topics(self):
        github = self.base_github("Fixes DEV-100", "Fixes DEV-100")
        ticket = issue(
            "DEV-100",
            labels=["Task", "infra"],
            description=BACKUP_ACCESS_DESCRIPTION,
            summary="Verify direct access and backup operation",
        )
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-100:", result.stdout)
        self.assertRegex(result.stdout, r"DEV-100: .*(access|backup) topic")

    def test_hold_runner_and_done_when(self):
        github = self.base_github("Fixes DEV-200", "Fixes DEV-200")
        ticket = issue(
            "DEV-200",
            labels=["repo-runner"],
            description=RUNNER_DONE_WHEN_DESCRIPTION,
            summary="Runner jobs cannot reach their service containers by name",
            issuetype="Bug",
        )
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-200:", result.stdout)
        self.assertTrue(
            "runner topic" in result.stdout
            or "Done when or acceptance criteria has no recorded completion" in result.stdout
        )

    def test_open_native_task_holds_ticket(self):
        github = self.base_github("Fixes DEV-111", "Fixes DEV-111")
        description = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "taskList",
                    "attrs": {"localId": "list-1"},
                    "content": [
                        {
                            "type": "taskItem",
                            "attrs": {"localId": "item-1", "state": "TODO"},
                            "content": [
                                {"type": "text", "text": "Confirm the restore drill"}
                            ],
                        }
                    ],
                }
            ],
        }
        result = self.run_script(
            github, self.jira_bundle([issue("DEV-111", description=description)])
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-111: an open native task remains", result.stdout)

    def test_open_subtask_holds_ticket(self):
        github = self.base_github("Fixes DEV-112", "Fixes DEV-112")
        ticket = issue(
            "DEV-112",
            subtasks=[
                {
                    "key": "DEV-113",
                    "fields": {"status": {"name": "In Progress"}},
                }
            ],
        )
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-112: open subtask DEV-113 remains", result.stdout)

    def test_acceptance_criteria_without_completion_holds(self):
        github = self.base_github("Fixes DEV-114", "Fixes DEV-114")
        ticket = issue(
            "DEV-114",
            description="## Acceptance criteria\n\n* The catalog page returns 200.\n",
        )
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn(
            "DEV-114: Done when or acceptance criteria has no recorded completion",
            result.stdout,
        )

    def test_bare_key_in_subject_title_and_branch_does_not_close(self):
        github = self.base_github(
            "DEV-100: ship the fix",
            "DEV-100: ship the fix",
            branch="feature/DEV-100-cache",
        )
        result = self.run_script(github, self.jira_bundle([issue("DEV-100")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-100: mentioned without explicit closing wording", result.stdout)

    def test_part_of_another_ticket_does_not_close(self):
        github = self.base_github(
            "DEV-100: require the missing library in the package manifest",
            "DEV-100: require the missing library in the package manifest",
            body=PART_OF_BODY,
            branch="chore/DEV-100-package-library",
            extra_pull={"number": 17},
        )
        github[f"repos/{REPO}/pulls/17"] = github[f"repos/{REPO}/pulls/7"]
        github[f"repos/{REPO}/commits/{SHA_NEW}/pulls"] = [
            github[f"repos/{REPO}/pulls/17"]
        ]
        ticket = issue("DEV-100", status="Ready for release", summary="Require the missing library")
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("DEV-100: moved to Done", result.stdout)
        self.assertIn("DEV-100:", result.stdout)

    def test_left_for_another_ticket_holds(self):
        github = self.base_github(
            "DEV-200: install the remaining packages",
            "DEV-200: install the remaining packages",
            body=LEFT_FOR_BODY,
            branch="feature/DEV-200-remaining-packages",
            extra_pull={"number": 18},
        )
        github[f"repos/{REPO}/pulls/18"] = github[f"repos/{REPO}/pulls/7"]
        github[f"repos/{REPO}/commits/{SHA_NEW}/pulls"] = [
            github[f"repos/{REPO}/pulls/18"]
        ]
        ticket = issue(
            "DEV-200",
            summary="Install the remaining packages",
        )
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-200:", result.stdout)
        self.assertIn("partial", result.stdout.lower())

    def test_negation_does_not_close(self):
        github = self.base_github(
            "Adjust logging",
            "Adjust logging",
            body="This does not fix DEV-100.",
            branch="adjust-logging",
        )
        result = self.run_script(github, self.jira_bundle([issue("DEV-100")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("DEV-100: moved to Done", result.stdout)

    def test_revert_and_release_title_do_not_close(self):
        github = self.base_github(
            'Revert "Fixes DEV-120"',
            "Release 9.9.9: DEV-120, DEV-121",
            branch="release-9-9-9",
        )
        result = self.run_script(
            github, self.jira_bundle([issue("DEV-120"), issue("DEV-121")])
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("moved to Done", result.stdout)

    def test_partial_pr_holds_even_when_another_pr_fixes(self):
        first = {
            "number": 8,
            "title": "Fixes DEV-130",
            "body": "Fixes DEV-130",
            "head": {"ref": "fix-130"},
            "merged": True,
            "merged_at": "2026-12-30T05:13:43Z",
        }
        second = {
            "number": 9,
            "title": "DEV-130 follow-up",
            "body": "Part of DEV-130. Remaining work is the staging check.",
            "head": {"ref": "part-130"},
            "merged": True,
            "merged_at": "2026-12-30T06:00:00Z",
        }
        github = self.base_github("Fixes DEV-130", "Fixes DEV-130")
        github[f"repos/{REPO}/commits/{SHA_NEW}/pulls"] = [first, second]
        github[f"repos/{REPO}/pulls/8"] = first
        github[f"repos/{REPO}/pulls/9"] = second
        result = self.run_script(github, self.jira_bundle([issue("DEV-130")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-130: a pull request says the work is partial", result.stdout)

    def test_overlay_readme_uses_overlay_shas_not_core_pins(self):
        text = README.read_text()
        self.assertIn("PREVIOUS_OVERLAY_SHA", text)
        self.assertIn("OVERLAY_SHA", text)
        self.assertIn("core pins and must not be used", text)
        self.assertIn("proxy-deployed", text)
        self.assertNotIn("previous-version: ${{ steps.binding.outputs.previous_ref }}", text)
        self.assertNotIn("new-version: ${{ steps.binding.outputs.ref }}", text)

    def test_overlay_skip_vps_holds_proxy_ticket(self):
        github = {}
        for key, value in self.base_github("Fixes DEV-140", "Fixes DEV-140").items():
            github[key.replace(REPO, OVERLAY_REPO)] = value
        ticket = issue(
            "DEV-140",
            summary="Reload the VPS proxy after the config change",
            labels=["proxy"],
        )
        result = self.run_script(
            github,
            self.jira_bundle([ticket]),
            extra_env={
                "PROXY_DEPLOYED": "false",
                "REPOSITORY": OVERLAY_REPO,
                "CALLER_REPOSITORY": OVERLAY_REPO,
                "DEPLOY_RUN_URL": OVERLAY_RUN_URL,
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn(
            "DEV-140: overlay deploy skipped the VPS proxy; proxy ticket held",
            result.stdout,
        )

    def test_empty_previous_version_fails_visibly(self):
        github = self.base_github("Fixes DEV-100", "Fixes DEV-100")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-100")]),
            extra_env={"PREVIOUS_VERSION": ""},
        )
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("Previously deployed version is empty", result.stdout)
        self.assertIn("explicit", result.stdout.lower())
        self.assertEqual(self.recorded_writes(), [])

    def test_lookup_failure_is_not_silent_success(self):
        github = self.base_github("Fixes DEV-100", "Fixes DEV-100")
        github.pop(f"repos/{REPO}/compare/v1.0.0...v1.1.0")
        result = self.run_script(github, self.jira_bundle([issue("DEV-100")]))
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("::error::", result.stdout)
        self.assertIn("The update stopped before finishing", result.stdout)

    def test_http_retries_honor_retry_after(self):
        sleeps = []

        class Headers(dict):
            def get(self, key, default=None):
                return super().get(key, default)

        attempts = {"n": 0}

        class FakeResponse:
            def read(self):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_open(request, timeout=30):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.HTTPError(
                    request.full_url,
                    429,
                    "Too Many",
                    Headers({"Retry-After": "0"}),
                    io.BytesIO(b""),
                )
            if attempts["n"] == 2:
                raise urllib.error.HTTPError(
                    request.full_url,
                    503,
                    "Unavailable",
                    Headers({"Retry-After": "0"}),
                    io.BytesIO(b""),
                )
            return FakeResponse()

        transport = mod.LiveTransport.__new__(mod.LiveTransport)
        transport._opener = mock.Mock()
        transport._opener.open.side_effect = fake_open
        request = mock.Mock()
        request.full_url = "https://example.invalid/rest"
        with mock.patch.object(mod.time, "sleep", side_effect=lambda value: sleeps.append(value)):
            payload = transport._read(request)
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [0.0, 0.0])

    def test_reopened_after_automatic_close_is_held(self):
        github = self.base_github("Fixes DEV-150", "Fixes DEV-150")
        marker = "post-deploy-jira:Wilkes-Liberty/webcms:v1.0.0:" + SHA_OLD
        ticket = issue(
            "DEV-150",
            comments=[{"body": f"Production deploy verified.\n{marker}"}],
        )
        ticket["changelog"] = [
            {
                "items": [
                    {
                        "field": "status",
                        "fromString": "Ready for release",
                        "toString": "Done",
                    }
                ]
            },
            {
                "items": [
                    {
                        "field": "status",
                        "fromString": "Done",
                        "toString": "Ready for release",
                    }
                ]
            },
        ]
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-150: ticket left Done and needs manual review", result.stdout)

    def test_done_transition_checked_before_comment(self):
        github = self.base_github("Fixes DEV-160", "Fixes DEV-160")
        jira = self.jira_bundle([issue("DEV-160")])
        jira["/rest/api/3/issue/DEV-160/transitions"] = {
            "transitions": [{"id": "11", "to": {"name": "In Progress"}}]
        }
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-160: no Done transition is available", result.stdout)

    def test_unset_success_flags_change_nothing(self):
        github = self.base_github("Fixes DEV-170", "Fixes DEV-170")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-170")]),
            extra_env={"DEPLOY_SUCCEEDED": "", "HEALTH_CHECK_PASSED": ""},
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("Jira was not changed", result.stdout)

    def test_http_jira_url_is_rejected(self):
        github = self.base_github("Fixes DEV-180", "Fixes DEV-180")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-180")]),
            extra_env={"JIRA_BASE_URL": "http://example.invalid"},
        )
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("HTTPS", result.stdout)
        self.assertEqual(self.recorded_writes(), [])

    def test_cross_repository_issue_lookup_uses_named_repo(self):
        github = self.base_github(
            "Close linked infra issue",
            "Close linked infra issue",
            body="Fixes Wilkes-Liberty/infra#12",
            branch="close-infra-issue",
        )
        github["repos/Wilkes-Liberty/infra/issues/12"] = {
            "number": 12,
            "title": "Fixes DEV-190",
            "body": "Fixes DEV-190",
        }
        result = self.run_script(github, self.jira_bundle([issue("DEV-190")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-190: moved to Done", result.stdout)

    def test_unmerged_pull_does_not_close(self):
        github = self.base_github(
            "Merge pull request #7 from Wilkes-Liberty/feature/work",
            "Fixes DEV-210",
            merged=False,
        )
        result = self.run_script(github, self.jira_bundle([issue("DEV-210")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("DEV-210: moved to Done", result.stdout)

    def test_comment_pagination_reads_later_pages(self):
        github = self.base_github("Fixes DEV-220", "Fixes DEV-220")
        ticket = issue("DEV-220")
        jira = self.jira_bundle([ticket])
        jira["/rest/api/3/issue/DEV-220/comment?startAt=0&maxResults=100"] = {
            "comments": [{"body": "first page note"}],
            "total": 2,
            "maxResults": 100,
            "startAt": 0,
        }
        jira["/rest/api/3/issue/DEV-220/comment?startAt=1&maxResults=100"] = {
            "comments": [{"body": "Done once the operator confirms the live check."}],
            "total": 2,
            "maxResults": 100,
            "startAt": 1,
        }
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-220:", result.stdout)
        self.assertIn("Left open for review", result.stdout)

    def test_search_pagination_reports_later_stale_tickets(self):
        github = self.base_github("Fixes DEV-100", "Fixes DEV-100")
        jira = self.jira_bundle([issue("DEV-100")])
        jira["/rest/api/3/search/jql"] = {
            "issues": [
                {
                    "key": "DEV-10",
                    "fields": {"summary": "old", "status": {"name": "Ready for release"}},
                    "ready_since": "2026-01-01T00:00:00+00:00",
                }
            ],
            "nextPageToken": "page-2",
            "isLast": False,
        }
        jira["jira-search-next"] = {
            "issues": [
                {
                    "key": "DEV-11",
                    "fields": {"summary": "older", "status": {"name": "Ready for release"}},
                    "ready_since": "2026-01-02T00:00:00+00:00",
                }
            ],
            "isLast": True,
        }
        result = self.run_script(github, jira, extra_env={"DRY_RUN": "true"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-10", result.stdout)
        self.assertIn("DEV-11", result.stdout)

    def test_partial_failure_lists_already_closed_tickets(self):
        first = {
            "number": 8,
            "title": "Fixes DEV-230",
            "body": "Fixes DEV-230",
            "head": {"ref": "fix-230"},
            "merged": True,
            "merged_at": "2026-12-30T05:13:43Z",
        }
        second = {
            "number": 9,
            "title": "Fixes DEV-231",
            "body": "Fixes DEV-231",
            "head": {"ref": "fix-231"},
            "merged": True,
            "merged_at": "2026-12-30T06:00:00Z",
        }
        github = self.base_github("Fixes DEV-230", "Fixes DEV-230")
        github[f"repos/{REPO}/commits/{SHA_NEW}/pulls"] = [first, second]
        github[f"repos/{REPO}/pulls/8"] = first
        github[f"repos/{REPO}/pulls/9"] = second
        jira = self.jira_bundle([issue("DEV-230")])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("DEV-230: moved to Done", result.stdout)
        self.assertIn("Tickets already closed in this run", result.stdout)
        self.assertIn("DEV-231: ticket could not be read", result.stdout)


class CurrentReviewTest(PostDeployJiraScriptTest):
    def test_plural_and_singular_topics_hold(self):
        for summary in (
            "Daily backups fail",
            "Configure alerts",
            "Rotate certificates",
            "Watch certificate-rotation",
            "Review security_policy",
        ):
            with self.subTest(summary=summary):
                github = self.base_github("Fixes DEV-310", "Fixes DEV-310")
                result = self.run_script(
                    github, self.jira_bundle([issue("DEV-310", summary=summary)])
                )
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(self.recorded_writes(), [])
                self.assertIn("topic requires a recorded check", result.stdout)

    def test_unrelated_topic_substring_does_not_hold(self):
        github = self.base_github("Fixes DEV-311", "Fixes DEV-311")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-311", summary="Ship the catalog cache")]),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-311: moved to Done", result.stdout)

    def test_acceptance_heading_without_completion_holds(self):
        github = self.base_github("Fixes DEV-312", "Fixes DEV-312")
        ticket = issue("DEV-312", description="## Acceptance\n\n* The page returns 200.\n")
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn(
            "DEV-312: Done when or acceptance criteria has no recorded completion",
            result.stdout,
        )

    def test_negation_on_previous_line_does_not_suppress_close(self):
        self.assertEqual(
            mod.closing_keys_in("No remaining notes.\nFixes DEV-313"),
            ["DEV-313"],
        )
        github = self.base_github(
            "Ship the cache",
            "Ship the cache",
            body="No remaining notes.\nFixes DEV-313",
        )
        result = self.run_script(github, self.jira_bundle([issue("DEV-313")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-313: moved to Done", result.stdout)

    def test_release_title_starting_with_key_does_not_close_listed_tickets(self):
        github = self.base_github(
            "DEV-1: Release 1.2 (closes DEV-100)",
            "DEV-1: Release 1.2 (closes DEV-100)",
            branch="release-1-2",
        )
        result = self.run_script(
            github, self.jira_bundle([issue("DEV-1"), issue("DEV-100")])
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("moved to Done", result.stdout)

    def test_dry_run_requires_explicit_false(self):
        github = self.base_github("Fixes DEV-314", "Fixes DEV-314")
        for value in ("", "0", "true", "no"):
            with self.subTest(value=value):
                if self.writes.exists():
                    self.writes.unlink()
                if self.state.exists():
                    self.state.unlink()
                result = self.run_script(
                    github,
                    self.jira_bundle([issue("DEV-314")]),
                    extra_env={"DRY_RUN": value},
                )
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(self.recorded_writes(), [])
                self.assertIn("dry-run: would move to Done", result.stdout)

    def test_compare_status_other_than_ahead_fails_closed(self):
        github = self.base_github("Fixes DEV-315", "Fixes DEV-315")
        github[f"repos/{REPO}/compare/v1.0.0...v1.1.0"]["status"] = "diverged"
        result = self.run_script(github, self.jira_bundle([issue("DEV-315")]))
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("The update stopped before finishing", result.stdout)

    def test_truncated_compare_holds_candidates(self):
        github = self.base_github("Fixes DEV-316", "Fixes DEV-316")
        github[f"repos/{REPO}/compare/v1.0.0...v1.1.0"]["total_commits"] = 4
        result = self.run_script(github, self.jira_bundle([issue("DEV-316")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("commit list was truncated", result.stdout)

    def test_proxy_hold_does_not_apply_outside_overlay(self):
        github = self.base_github("Fixes DEV-317", "Fixes DEV-317")
        ticket = issue(
            "DEV-317",
            summary="Reload the VPS proxy after the config change",
            labels=["proxies"],
        )
        result = self.run_script(
            github,
            self.jira_bundle([ticket]),
            extra_env={"PROXY_DEPLOYED": "false"},
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-317: moved to Done", result.stdout)

    def _feature_and_revert_github(self, revert_subject, revert_body=""):
        feature = {
            "number": 7,
            "title": "Fixes DEV-320",
            "body": "Fixes DEV-320",
            "head": {"ref": "fix-320"},
            "merged": True,
            "merged_at": "2026-12-30T05:13:43Z",
        }
        revert = {
            "number": 8,
            "title": revert_subject,
            "body": revert_body,
            "head": {"ref": "revert-320"},
            "merged": True,
            "merged_at": "2026-12-30T06:00:00Z",
        }
        return {
            f"repos/{REPO}/commits/v1.0.0": {"sha": SHA_OLD},
            f"repos/{REPO}/commits/v1.1.0": {"sha": SHA_REVERT},
            f"repos/{REPO}/commits/{SHA_NEW}": {
                "sha": SHA_NEW,
                "commit": {"message": "Fixes DEV-320"},
            },
            f"repos/{REPO}/compare/v1.0.0...v1.1.0": {
                "status": "ahead",
                "total_commits": 2,
                "commits": [
                    {"sha": SHA_NEW, "commit": {"message": "Fixes DEV-320"}},
                    {"sha": SHA_REVERT, "commit": {"message": revert_subject}},
                ],
            },
            f"repos/{REPO}/commits/{SHA_NEW}/pulls": [feature],
            f"repos/{REPO}/commits/{SHA_REVERT}/pulls": [revert],
            f"repos/{REPO}/pulls/7": feature,
            f"repos/{REPO}/pulls/8": revert,
            f"repos/{REPO}/pulls/7/commits": [],
            f"repos/{REPO}/pulls/8/commits": [],
        }

    def test_feature_and_revert_in_same_release_holds(self):
        github = self._feature_and_revert_github('Revert "Fixes DEV-320"')
        result = self.run_script(github, self.jira_bundle([issue("DEV-320")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-320:", result.stdout)
        self.assertNotIn("moved to Done", result.stdout)

    def test_revert_that_names_only_the_commit_sha_holds(self):
        github = self._feature_and_revert_github(
            f"Revert the catalog change\n\nThis reverts commit {SHA_NEW}."
        )
        result = self.run_script(github, self.jira_bundle([issue("DEV-320")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-320: reverted in this release", result.stdout)

    def test_later_revert_after_recovery_range_holds(self):
        github = self.base_github("Fixes DEV-321", "Fixes DEV-321")
        github[f"repos/{REPO}/commits/v1.2.0"] = {"sha": SHA_LATER}
        github[f"repos/{REPO}/compare/v1.1.0...v1.2.0"] = {
            "status": "ahead",
            "total_commits": 1,
            "commits": [
                {
                    "sha": SHA_LATER,
                    "commit": {
                        "message": f"Revert the catalog change\n\nThis reverts commit {SHA_NEW}."
                    },
                }
            ],
        }
        github[f"repos/{REPO}/commits/{SHA_NEW}"] = {
            "sha": SHA_NEW,
            "commit": {"message": "Fixes DEV-321"},
        }
        github[f"repos/{REPO}/commits/{SHA_LATER}/pulls"] = []
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-321")]),
            extra_env={"DEPLOYED_VERSION": "v1.2.0"},
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-321: later revert after the selected range", result.stdout)

    def test_ambiguous_revert_holds_every_candidate(self):
        github = self.base_github("Fixes DEV-322", "Fixes DEV-322")
        github[f"repos/{REPO}/compare/v1.0.0...v1.1.0"] = {
            "status": "ahead",
            "total_commits": 2,
            "commits": [
                {"sha": SHA_NEW, "commit": {"message": "Fixes DEV-322"}},
                {"sha": SHA_REVERT, "commit": {"message": "Revert an unnamed change"}},
            ],
        }
        github[f"repos/{REPO}/commits/{SHA_REVERT}/pulls"] = []
        result = self.run_script(
            github, self.jira_bundle([issue("DEV-322"), issue("DEV-323")])
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("ambiguous revert", result.stdout)

    def _reopen_history(self):
        return [
            {
                "created": "2026-12-01T00:00:00.000+0000",
                "items": [
                    {
                        "field": "status",
                        "fromString": "To Do",
                        "toString": "Ready for release",
                    }
                ],
            },
            {
                "created": "2026-12-02T00:00:00.000+0000",
                "items": [
                    {
                        "field": "status",
                        "fromString": "Ready for release",
                        "toString": "Done",
                    }
                ],
            },
            {
                "created": "2026-12-03T00:00:00.000+0000",
                "items": [
                    {
                        "field": "status",
                        "fromString": "Done",
                        "toString": "Ready for release",
                    }
                ],
            },
        ]

    def test_reopen_after_manual_close_holds_without_writes(self):
        github = self.base_github("Fixes DEV-330", "Fixes DEV-330")
        ticket = issue("DEV-330")
        ticket["changelog"] = self._reopen_history()
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-330: ticket left Done and needs manual review", result.stdout)

    def test_reopen_after_automatic_close_holds_without_writes(self):
        github = self.base_github("Fixes DEV-331", "Fixes DEV-331")
        marker = "post-deploy-jira:Wilkes-Liberty/webcms:v1.0.0:" + SHA_OLD
        ticket = issue(
            "DEV-331",
            comments=[{"body": f"Production deploy verified.\n{marker}"}],
        )
        ticket["changelog"] = self._reopen_history()
        result = self.run_script(github, self.jira_bundle([ticket]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-331: ticket left Done and needs manual review", result.stdout)

    def test_comment_then_failed_transition_retries_without_duplicate(self):
        github = self.base_github("Fixes DEV-340", "Fixes DEV-340")
        jira = self.jira_bundle([issue("DEV-340")])
        faults = {
            "POST /rest/api/3/issue/DEV-340/transitions": {
                "code": 503,
                "save": False,
                "times": 2,
            }
        }
        first = self.run_script(github, jira, faults=faults)
        self.assertEqual(first.returncode, 1, first.stderr + first.stdout)
        stored = self.stored_issue("DEV-340")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertEqual(
            stored.get("fields", {}).get("status", {}).get("name"),
            "Ready for release",
        )
        self.assertIn("DEV-340", first.stdout)
        second = self.run_script(github, jira, faults=faults)
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        stored = self.stored_issue("DEV-340")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertEqual(stored.get("fields", {}).get("status", {}).get("name"), "Done")
        self.assertIn("DEV-340: moved to Done", second.stdout)

    def test_comment_post_503_after_save_does_not_duplicate(self):
        github = self.base_github("Fixes DEV-341", "Fixes DEV-341")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-341")]),
            faults={
                "POST /rest/api/3/issue/DEV-341/comment": {
                    "code": 503,
                    "save": True,
                    "times": 1,
                }
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        stored = self.stored_issue("DEV-341")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertEqual(stored.get("fields", {}).get("status", {}).get("name"), "Done")

    def test_comment_post_503_without_save_retries_once(self):
        github = self.base_github("Fixes DEV-342", "Fixes DEV-342")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-342")]),
            faults={
                "POST /rest/api/3/issue/DEV-342/comment": {
                    "code": 503,
                    "save": False,
                    "times": 1,
                }
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        stored = self.stored_issue("DEV-342")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertEqual(stored.get("fields", {}).get("status", {}).get("name"), "Done")

    def test_comment_post_timeout_never_stores_two_comments(self):
        github = self.base_github("Fixes DEV-343", "Fixes DEV-343")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-343")]),
            faults={
                "POST /rest/api/3/issue/DEV-343/comment": {
                    "code": "timeout",
                    "save": True,
                    "times": 1,
                }
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        stored = self.stored_issue("DEV-343")
        self.assertEqual(len(stored.get("comments") or []), 1)

    def test_public_and_mismatched_recovery_are_refused_without_private_details(self):
        cases = (
            {
                "CALLER_REPOSITORY": "Wilkes-Liberty/shared-ci",
                "CALLER_PRIVATE": "false",
                "REPOSITORY": "Wilkes-Liberty/shared-ci",
            },
            {
                "CALLER_REPOSITORY": REPO,
                "CALLER_PRIVATE": "false",
                "REPOSITORY": REPO,
            },
            {
                "CALLER_REPOSITORY": REPO,
                "CALLER_PRIVATE": "true",
                "REPOSITORY": "Wilkes-Liberty/ui",
            },
        )
        for extra in cases:
            with self.subTest(extra=extra):
                if self.writes.exists():
                    self.writes.unlink()
                env = os.environ.copy()
                env.update(
                    {
                        "PREVIOUS_VERSION": "v1.0.0",
                        "NEW_VERSION": "v1.1.0",
                        "DEPLOY_RUN_URL": RUN_URL,
                        "DEPLOY_SUCCEEDED": "true",
                        "HEALTH_CHECK_PASSED": "true",
                        "DRY_RUN": "false",
                        "GITHUB_STEP_SUMMARY": str(self.summary),
                        "JIRA_BASE_URL": "https://example.invalid",
                        "JIRA_EMAIL": "bot@example.invalid",
                        "JIRA_API_TOKEN": "fixture-token",
                    }
                )
                env.update(extra)
                env.pop("POST_DEPLOY_FIXTURE", None)
                result = subprocess.run(
                    [sys.executable, "-I", str(SCRIPT)],
                    env=env,
                    text=True,
                    capture_output=True,
                )
                combined = result.stdout + result.stderr + self.summary.read_text()
                self.assertEqual(result.returncode, 1, combined)
                self.assertEqual(self.recorded_writes(), [])
                self.assertNotIn("DEV-", combined)
                self.assertNotIn("v1.0.0", combined)
                self.assertNotIn("v1.1.0", combined)
                self.assertNotIn(RUN_URL, combined)
                self.assertNotIn("github.com/Wilkes-Liberty/webcms/pull", combined)

    def test_partial_failure_names_commented_and_unfinished_tickets(self):
        first = {
            "number": 8,
            "title": "Fixes DEV-350",
            "body": "Fixes DEV-350",
            "head": {"ref": "fix-350"},
            "merged": True,
            "merged_at": "2026-12-30T05:13:43Z",
        }
        second = {
            "number": 9,
            "title": "Fixes DEV-351",
            "body": "Fixes DEV-351",
            "head": {"ref": "fix-351"},
            "merged": True,
            "merged_at": "2026-12-30T06:00:00Z",
        }
        github = self.base_github("Fixes DEV-350", "Fixes DEV-350")
        github[f"repos/{REPO}/commits/{SHA_NEW}/pulls"] = [first, second]
        github[f"repos/{REPO}/pulls/8"] = first
        github[f"repos/{REPO}/pulls/9"] = second
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-350"), issue("DEV-351")]),
            faults={
                "POST /rest/api/3/issue/DEV-351/transitions": {
                    "code": 503,
                    "save": False,
                    "times": 2,
                }
            },
        )
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("DEV-350: moved to Done", result.stdout)
        self.assertIn("DEV-351", result.stdout)
        self.assertIn("Tickets with a comment or an unfinished transition", result.stdout)
        self.assertIn("comment stored", result.stdout)

    def test_direct_and_linked_tickets_obey_shared_holds(self):
        github = self.base_github(
            "Fixes DEV-360",
            "Fixes DEV-360",
            body="Fixes DEV-360\nFixes #12",
        )
        github[f"repos/{REPO}/issues/12"] = {
            "number": 12,
            "title": "Fixes DEV-361",
            "body": "Fixes DEV-361",
        }
        tickets = [
            issue("DEV-360", summary="Rotate certificates"),
            issue("DEV-361", summary="Ship the catalog cache"),
        ]
        failed = self.run_script(
            github,
            self.jira_bundle(tickets),
            extra_env={"DEPLOY_SUCCEEDED": "false"},
        )
        self.assertEqual(failed.returncode, 0, failed.stderr + failed.stdout)
        self.assertEqual(self.recorded_writes(), [])

        health = self.run_script(
            github,
            self.jira_bundle(tickets),
            extra_env={"HEALTH_CHECK_PASSED": "false"},
        )
        self.assertEqual(health.returncode, 0, health.stderr + health.stdout)
        self.assertEqual(self.recorded_writes(), [])

        held = self.run_script(github, self.jira_bundle(tickets))
        self.assertEqual(held.returncode, 0, held.stderr + held.stdout)
        self.assertIn("DEV-360:", held.stdout)
        self.assertIn("topic requires a recorded check", held.stdout)
        self.assertIn("DEV-361: moved to Done", held.stdout)
        if self.state.exists():
            self.state.unlink()
        if self.writes.exists():
            self.writes.unlink()

        overlay_github = {}
        for key, value in github.items():
            overlay_github[key.replace(REPO, OVERLAY_REPO)] = value
        overlay_github[f"repos/{OVERLAY_REPO}/issues/12"] = github[f"repos/{REPO}/issues/12"]
        proxy_tickets = [
            issue("DEV-360", summary="Reload the VPS proxies"),
            issue("DEV-361", summary="Reload the edge proxies"),
        ]
        proxy = self.run_script(
            overlay_github,
            self.jira_bundle(proxy_tickets),
            extra_env={
                "PROXY_DEPLOYED": "false",
                "REPOSITORY": OVERLAY_REPO,
                "CALLER_REPOSITORY": OVERLAY_REPO,
                "DEPLOY_RUN_URL": OVERLAY_RUN_URL,
            },
        )
        self.assertEqual(proxy.returncode, 0, proxy.stderr + proxy.stdout)
        self.assertIn("proxy ticket held", proxy.stdout)
        self.assertNotIn("moved to Done", proxy.stdout)

    def test_ordinary_direct_and_linked_write_and_rerun(self):
        github = self.base_github("Fixes DEV-370", "Fixes DEV-370")
        dry = self.run_script(
            github,
            self.jira_bundle([issue("DEV-370")]),
            extra_env={"DRY_RUN": "true"},
        )
        self.assertEqual(dry.returncode, 0, dry.stderr + dry.stdout)
        self.assertEqual(self.recorded_writes(), [])

        write = self.run_script(github, self.jira_bundle([issue("DEV-370")]))
        self.assertEqual(write.returncode, 0, write.stderr + write.stdout)
        stored = self.stored_issue("DEV-370")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertEqual(stored.get("fields", {}).get("status", {}).get("name"), "Done")
        rerun = self.run_script(github, self.jira_bundle([issue("DEV-370")]))
        self.assertEqual(rerun.returncode, 0, rerun.stderr + rerun.stdout)
        stored = self.stored_issue("DEV-370")
        self.assertEqual(len(stored.get("comments") or []), 1)

        if self.state.exists():
            self.state.unlink()
        if self.writes.exists():
            self.writes.unlink()
        linked = self.base_github(
            "Close linked issue",
            "Close linked issue",
            body="Fixes #12",
            branch="close-linked",
        )
        linked[f"repos/{REPO}/issues/12"] = {
            "number": 12,
            "title": "Fixes DEV-371",
            "body": "Fixes DEV-371",
        }
        dry_linked = self.run_script(
            linked,
            self.jira_bundle([issue("DEV-371")]),
            extra_env={"DRY_RUN": "true"},
        )
        self.assertEqual(dry_linked.returncode, 0, dry_linked.stderr + dry_linked.stdout)
        self.assertEqual(self.recorded_writes(), [])
        write_linked = self.run_script(linked, self.jira_bundle([issue("DEV-371")]))
        self.assertEqual(write_linked.returncode, 0, write_linked.stderr + write_linked.stdout)
        stored = self.stored_issue("DEV-371")
        self.assertEqual(len(stored.get("comments") or []), 1)
        self.assertEqual(stored.get("fields", {}).get("status", {}).get("name"), "Done")
        rerun_linked = self.run_script(linked, self.jira_bundle([issue("DEV-371")]))
        self.assertEqual(rerun_linked.returncode, 0, rerun_linked.stderr + rerun_linked.stdout)
        stored = self.stored_issue("DEV-371")
        self.assertEqual(len(stored.get("comments") or []), 1)

    def test_missing_history_holds(self):
        github = self.base_github("Fixes DEV-380", "Fixes DEV-380")
        ticket = issue("DEV-380")
        ticket["changelog"] = []
        jira = self.jira_bundle([ticket])
        jira["/rest/api/3/issue/DEV-380/changelog"]["incomplete"] = True
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("Jira history is incomplete", result.stdout)

    def test_retry_after_too_long_stops(self):
        with self.assertRaises(mod.RetryTooLong):
            mod.retry_delay({"Retry-After": "120"}, 0)
        self.assertEqual(mod.retry_delay({"Retry-After": "7"}, 0), 7.0)

    def test_workflow_documents_optional_environment(self):
        text = WORKFLOW.read_text()
        self.assertIn("jira-environment:", text)
        self.assertIn("environment: ${{ inputs.jira-environment }}", text)
        self.assertIn("CALLER_PRIVATE", text)
        readme = README.read_text()
        self.assertIn("jira-environment: production", readme)

    def _original_without_key_in_pr_text(self, revert_subject):
        feature = {
            "number": 7,
            "title": "Ship the catalog cache",
            "body": "Ready for review.",
            "head": {"ref": "catalog-cache"},
            "merged": True,
            "merged_at": "2026-12-30T05:13:43Z",
        }
        revert = {
            "number": 8,
            "title": revert_subject,
            "body": "",
            "head": {"ref": "revert-cache"},
            "merged": True,
            "merged_at": "2026-12-30T06:00:00Z",
        }
        feature_commit = {
            "sha": SHA_OLD,
            "commit": {"message": "Fixes DEV-100"},
        }
        return {
            f"repos/{REPO}/commits/v1.0.0": {"sha": SHA_OLD},
            f"repos/{REPO}/commits/v1.1.0": {"sha": SHA_REVERT},
            f"repos/{REPO}/commits/{SHA_NEW}": {
                "sha": SHA_NEW,
                "commit": {"message": "Merge pull request #7"},
            },
            f"repos/{REPO}/compare/v1.0.0...v1.1.0": {
                "status": "ahead",
                "total_commits": 3,
                "commits": [
                    {"sha": SHA_OLD, "commit": {"message": "Fixes DEV-100"}},
                    {"sha": SHA_NEW, "commit": {"message": "Merge pull request #7"}},
                    {"sha": SHA_REVERT, "commit": {"message": revert_subject}},
                ],
            },
            f"repos/{REPO}/commits/{SHA_NEW}/pulls": [feature],
            f"repos/{REPO}/commits/{SHA_REVERT}/pulls": [revert],
            f"repos/{REPO}/commits/{SHA_OLD}/pulls": [feature],
            f"repos/{REPO}/pulls/7": feature,
            f"repos/{REPO}/pulls/8": revert,
            f"repos/{REPO}/pulls/7/commits": [feature_commit],
            f"repos/{REPO}/pulls/8/commits": [],
        }

    def test_revert_reverts_pr_maps_original_commit_key(self):
        github = self._original_without_key_in_pr_text("Reverts #7")
        result = self.run_script(github, self.jira_bundle([issue("DEV-100")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-100: reverted in this release", result.stdout)
        self.assertNotIn("moved to Done", result.stdout)

    def test_revert_of_merge_commit_maps_original_pr_commits(self):
        github = self._original_without_key_in_pr_text(
            f"Revert the catalog change\n\nThis reverts commit {SHA_NEW}."
        )
        result = self.run_script(github, self.jira_bundle([issue("DEV-100")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-100: reverted in this release", result.stdout)
        self.assertNotIn("moved to Done", result.stdout)

    def test_markdown_closing_link_closes_ticket(self):
        link = "Fixes [DEV-123](https://example.atlassian.net/browse/DEV-123)"
        github = self.base_github(link, link)
        result = self.run_script(github, self.jira_bundle([issue("DEV-123")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("DEV-123: moved to Done", result.stdout)

    def test_bare_key_in_title_still_does_not_close(self):
        github = self.base_github("DEV-123: ship it", "DEV-123: ship it")
        result = self.run_script(github, self.jira_bundle([issue("DEV-123")]))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertNotIn("DEV-123: moved to Done", result.stdout)

    def test_live_transport_write_timeout_is_uncertain(self):
        transport = mod.LiveTransport.__new__(mod.LiveTransport)
        transport._opener = mock.Mock()
        transport._opener.open.side_effect = TimeoutError("timed out")
        request = mock.Mock()
        request.full_url = "https://example.invalid/rest"
        with self.assertRaises(mod.UncertainWrite):
            transport._read(request, write=True)

    def test_live_transport_graphql_errors_fail(self):
        transport = mod.LiveTransport.__new__(mod.LiveTransport)
        transport.github_bearer = "token"
        transport._opener = mock.Mock()

        class FakeResponse:
            def read(self):
                return b'{"errors":[{"message":"denied"}],"data":null}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        transport._opener.open.return_value = FakeResponse()
        with self.assertRaises(RuntimeError):
            transport.github_graphql("Wilkes-Liberty", "webcms", 7)

    def test_forbidden_after_comment_names_the_ticket(self):
        github = self.base_github("Fixes DEV-390", "Fixes DEV-390")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-390")]),
            faults={
                "POST /rest/api/3/issue/DEV-390/transitions": {
                    "code": 403,
                    "save": False,
                    "times": 1,
                }
            },
        )
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("DEV-390", result.stdout)
        self.assertIn("Tickets with a comment or an unfinished transition", result.stdout)
        stored = self.stored_issue("DEV-390")
        self.assertEqual(len(stored.get("comments") or []), 1)

    def test_repeated_429_after_comment_names_the_ticket(self):
        github = self.base_github("Fixes DEV-391", "Fixes DEV-391")
        result = self.run_script(
            github,
            self.jira_bundle([issue("DEV-391")]),
            faults={
                "POST /rest/api/3/issue/DEV-391/transitions": {
                    "code": 429,
                    "save": False,
                    "times": 8,
                }
            },
        )
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("DEV-391", result.stdout)
        self.assertIn("Tickets with a comment or an unfinished transition", result.stdout)


class WorkflowContractTest(unittest.TestCase):
    def test_dry_run_defaults_true_and_secrets_are_named(self):
        text = WORKFLOW.read_text()
        self.assertIn("dry-run:", text)
        self.assertIn("default: true", text)
        self.assertIn("JIRA_BASE_URL", text)
        self.assertIn("JIRA_EMAIL", text)
        self.assertIn("JIRA_API_TOKEN", text)
        self.assertIn("contents: read", text)
        self.assertIn("python3 -I", text)
        run_bodies = [
            chunk.split("\n      - name:", 1)[0]
            for chunk in text.split("\n        run:")[1:]
        ]
        joined = "\n".join(run_bodies)
        self.assertNotIn("${{ inputs.", joined)
        self.assertNotIn("${{ secrets.", joined)

    def test_workflow_skip_step_does_not_print_secrets(self):
        text = WORKFLOW.read_text()
        self.assertNotIn("echo \"$JIRA_API_TOKEN\"", text)
        self.assertNotIn("echo $JIRA_API_TOKEN", text)
        self.assertIn("Post-deploy Jira update skipped", text)
        self.assertIn("::warning::", text)

    def test_success_flags_default_false_and_concurrency_is_set(self):
        text = WORKFLOW.read_text()
        self.assertIn("deploy-succeeded:", text)
        self.assertIn("health-check-passed:", text)
        self.assertIn("concurrency:", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("group: post-deploy-jira", text)
        self.assertNotIn("workflow_dispatch:", text)
        self.assertRegex(
            text,
            r"deploy-succeeded:[\s\S]*?default: false",
        )
        self.assertRegex(
            text,
            r"health-check-passed:[\s\S]*?default: false",
        )

    def test_recovery_range_is_documented(self):
        readme = README.read_text()
        workflow = WORKFLOW.read_text()
        self.assertIn("explicit", readme.lower())
        self.assertIn("previous-version", workflow)
        self.assertNotIn("workflow_dispatch:", workflow)
        self.assertIn("Recover post-deploy Jira", readme)
        self.assertIn("wilkesliberty-overlay", readme)
        self.assertIn("Tickets created automatically by Linear are out of scope.", readme)
        self.assertIn("Fixes DEV-123", readme)
        self.assertIn("Part of DEV-123", readme)
        self.assertRegex(
            readme,
            r"deployed-version:[\s\S]*?required: true",
        )
