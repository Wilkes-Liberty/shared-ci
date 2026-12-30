"""Post-deploy Jira reconciliation after a verified production deploy. DEV-2632."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "post-deploy-jira.py"
WORKFLOW = ROOT / ".github" / "workflows" / "post-deploy-jira.yml"

sys.path.insert(0, str(SCRIPT.parent))
import importlib.util

spec = importlib.util.spec_from_file_location("post_deploy_jira", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

SHA_OLD = "a" * 40
SHA_NEW = "b" * 40
REPO = "Wilkes-Liberty/webcms"
RUN_URL = "https://github.com/Wilkes-Liberty/webcms/actions/runs/99"


def issue(key, status="Ready for release", labels=None, description="", comments=None):
    return {
        "key": key,
        "fields": {
            "summary": "Unrelated summary text",
            "status": {"name": status},
            "labels": labels or [],
            "description": description,
            "issuelinks": [],
        },
        "comments": comments if comments is not None else [],
    }


class MatchingTest(unittest.TestCase):
    def test_direct_key_in_subject_title_and_branch(self):
        self.assertEqual(mod.direct_keys("DEV-123: ship it"), ["DEV-123"])
        self.assertEqual(mod.direct_keys("dev-9 title"), ["DEV-9"])
        self.assertEqual(mod.direct_keys("feature/DEV-44-cache"), ["DEV-44"])

    def test_title_similarity_is_not_a_key(self):
        self.assertEqual(mod.direct_keys("Release 1.140.2"), [])
        self.assertEqual(mod.keys_in("Update MCP Sentinel to 3.12.0"), [])

    def test_closing_keyword_counts_and_relate_does_not(self):
        self.assertEqual(mod.closing_keys_in_body("Fixes DEV-10"), ["DEV-10"])
        self.assertEqual(mod.closing_keys_in_body("Relates to DEV-10"), [])
        self.assertEqual(mod.mentioned_keys_in_body("Relates to DEV-10"), ["DEV-10"])
        self.assertEqual(mod.mentioned_keys_in_body("See DEV-11 for context"), ["DEV-11"])

    def test_malicious_title_does_not_create_a_key_from_shell(self):
        title = "DEV-1: $(touch /tmp/pwned-post-deploy) `reboot`"
        self.assertEqual(mod.direct_keys(title), ["DEV-1"])


class PostDeployJiraScriptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="post-deploy-jira-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = self.root / "fixture.json"
        self.writes = self.root / "writes.json"
        self.summary = self.root / "summary.md"
        self.pwned = Path("/tmp/pwned-post-deploy")
        if self.pwned.exists():
            self.pwned.unlink()

    def base_github(self, subject, title, body="", branch="feature/work", extra_pull=None):
        pull = {
            "number": 7,
            "title": title,
            "body": body,
            "head": {"ref": branch},
        }
        if extra_pull:
            pull.update(extra_pull)
        return {
            f"repos/{REPO}/commits/v1.0.0": {"sha": SHA_OLD},
            f"repos/{REPO}/commits/v1.1.0": {"sha": SHA_NEW},
            f"repos/{REPO}/compare/v1.0.0...v1.1.0": {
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
        }

    def jira_bundle(self, tickets, stale=None):
        data = {
            "/rest/api/3/search/jql": {"issues": stale or []},
        }
        for ticket in tickets:
            key = ticket["key"]
            data[f"/rest/api/3/issue/{key}?fields=summary,status,labels,description,comment,issuelinks"] = {
                "key": key,
                "fields": ticket["fields"],
            }
            data[f"/rest/api/3/issue/{key}/comment"] = {"comments": ticket.get("comments") or []}
            data[f"/rest/api/3/issue/{key}/transitions"] = {
                "transitions": [{"id": "31", "to": {"name": "Done"}}]
            }
        return data

    def run_script(self, github, jira, extra_env=None):
        self.fixture.write_text(json.dumps({"github": github, "jira": jira, "graphql": {}}))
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
                "POST_DEPLOY_FIXTURE": str(self.fixture),
                "POST_DEPLOY_WRITES": str(self.writes),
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

    def test_direct_key_closes(self):
        github = self.base_github("DEV-100: ship the fix", "DEV-100: ship the fix")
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
            "Release 1.140.2",
            "Release 1.140.2",
            branch="release-1-140-2",
        )
        ticket = issue("DEV-200")
        ticket["fields"]["summary"] = "Release 1.140.2"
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
        self.assertIn("DEV-300: mentioned without a direct key or closing link", result.stdout)

    def test_wrong_status_untouched(self):
        github = self.base_github("DEV-400: ship", "DEV-400: ship")
        jira = self.jira_bundle([issue("DEV-400", status="In Progress")])
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-400: status is In Progress", result.stdout)

    def test_failed_deploy_does_nothing(self):
        github = self.base_github("DEV-500: ship", "DEV-500: ship")
        jira = self.jira_bundle([issue("DEV-500")])
        result = self.run_script(
            github, jira, extra_env={"DEPLOY_SUCCEEDED": "false", "HEALTH_CHECK_PASSED": "true"}
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("Jira was not changed", result.stdout)

    def test_failed_health_check_does_nothing(self):
        github = self.base_github("DEV-501: ship", "DEV-501: ship")
        jira = self.jira_bundle([issue("DEV-501")])
        result = self.run_script(
            github, jira, extra_env={"HEALTH_CHECK_PASSED": "false"}
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("Jira was not changed", result.stdout)

    def test_dry_run_writes_nothing(self):
        github = self.base_github("DEV-600: ship", "DEV-600: ship")
        jira = self.jira_bundle([issue("DEV-600")])
        result = self.run_script(github, jira, extra_env={"DRY_RUN": "true"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-600: dry-run: would move to Done", result.stdout)

    def test_repeat_run_is_idempotent(self):
        marker = mod.marker_for(REPO, "v1.1.0", SHA_NEW)
        github = self.base_github("DEV-700: ship", "DEV-700: ship")
        first = self.jira_bundle([issue("DEV-700")])
        result = self.run_script(github, first)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(len(self.recorded_writes()), 2)

        done = issue(
            "DEV-700",
            status="Done",
            comments=[{"body": f"Production deploy verified.\n{marker}"}],
        )
        second = self.jira_bundle([done])
        self.writes.unlink()
        result = self.run_script(github, second)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("already Done", result.stdout)

    def test_malicious_pr_title_is_harmless(self):
        title = "DEV-800: $(touch /tmp/pwned-post-deploy) `id`"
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
        self.assertNotIn("fixture-token", result.stdout)
        self.assertNotIn("fixture-token", result.stderr)

    def test_stale_ready_tickets_are_reported(self):
        github = self.base_github("DEV-100: ship the fix", "DEV-100: ship the fix")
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
        github = self.base_github("DEV-900: ship", "DEV-900: ship")
        jira = self.jira_bundle(
            [issue("DEV-900", description="Done once the operator confirms the live check.")]
        )
        result = self.run_script(github, jira)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.recorded_writes(), [])
        self.assertIn("DEV-900:", result.stdout)
        self.assertIn("Left open for review", result.stdout)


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
