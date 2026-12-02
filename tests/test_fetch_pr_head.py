"""Missing virtual pull-request head refs. shared-ci#33."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "fetch-pr-head.py"


class FetchPrHeadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fetch-pr-head-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = self.root / "origin.git"
        self.clone = self.root / "clone"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        subprocess.run(["git", "init", "--bare", "-q", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        (self.clone / "README.md").write_text("base\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "base")
        self.git("branch", "-M", "feature")
        self.git("push", "-q", "origin", "HEAD:refs/heads/feature")
        self.tip = self.git("rev-parse", "HEAD").stdout.strip()
        # The workflow fetches onto a branch while the base commit is checked
        # out. Fetching into the branch that is currently checked out fails.
        self.git("checkout", "-q", "--detach")
        self.calls = self.root / "gh-calls.txt"
        gh = self.bin / "gh"
        gh.write_text("#!" + sys.executable + "\n" + textwrap.dedent("""
            import os, pathlib, sys
            pathlib.Path(os.environ["GH_CALLS"]).write_text("\\n".join(sys.argv[1:]))
            if os.environ.get("GH_FAIL") == "1":
                raise SystemExit(1)
            print(os.environ["PULL_JSON"])
        """))
        gh.chmod(0o755)
        self.env = os.environ.copy()
        self.env.update({
            "PATH": str(self.bin) + os.pathsep + self.env["PATH"],
            "GH_TOKEN": "synthetic-token",
            "GITHUB_REPOSITORY": "example/project",
            "PR": "6",
            "BRANCH": "feature",
            "EVENT_HEAD": self.tip,
            "GH_CALLS": str(self.calls),
            "PULL_JSON": self.pull(self.tip, "example/project"),
        })

    def git(self, *args, check=True):
        result = subprocess.run(
            ["git", "-C", str(self.clone), *args],
            capture_output=True, text=True,
        )
        if check and result.returncode != 0:
            raise AssertionError(result.stderr or result.stdout)
        return result

    def pull(self, sha, repo, state="open", ref="feature"):
        return json.dumps({
            "state": state,
            "mergeable": True,
            "head": {"sha": sha, "ref": ref, "repo": {"full_name": repo}},
        })

    def fetch(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=self.clone, env=self.env, capture_output=True, text=True,
        )

    def publish(self, ref):
        self.git("push", "-q", "origin", f"HEAD:{ref}")

    def test_virtual_head_ref_is_enough(self):
        self.publish("refs/pull/6/head")
        self.env["GH_FAIL"] = "1"
        result = self.fetch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refs/pull/6/head", result.stdout)
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").stdout.strip(), self.tip)

    def test_git_branch_names_still_use_the_virtual_head(self):
        self.publish("refs/pull/6/head")
        self.env["GH_FAIL"] = "1"
        for branch in ("_fix", "feature+fix", "-fix"):
            with self.subTest(branch=branch):
                self.env["BRANCH"] = branch
                result = self.fetch()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("refs/pull/6/head", result.stdout)
                self.assertNotIn("gh", result.stderr.lower())
                self.assertEqual(
                    self.git("rev-parse", f"refs/heads/{branch}").stdout.strip(),
                    self.tip,
                )

    def test_illegal_branch_fails_before_fetch(self):
        self.publish("refs/pull/6/head")
        self.env["BRANCH"] = "feature..fix"
        result = self.fetch()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not a safe git ref", result.stderr)
        self.assertNotIn("fetched", result.stdout)

    def test_missing_virtual_head_uses_matching_same_repository_branch(self):
        self.publish("refs/pull/6/merge")
        result = self.fetch()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("refs/pull/6/head: absent", result.stderr)
        self.assertNotIn("refs/pull/6/merge: absent", result.stderr)
        self.assertIn(self.tip, result.stdout)
        self.assertEqual(self.git("rev-parse", "refs/heads/feature").stdout.strip(), self.tip)

    def test_fork_head_is_not_fetched(self):
        self.env["PULL_JSON"] = self.pull(self.tip, "other/fork")
        result = self.fetch()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("another repository", result.stderr)
        self.assertNotIn("fetched refs/heads", result.stdout)
        remotes = self.git("remote").stdout.split()
        self.assertEqual(remotes, ["origin"])

    def test_event_sha_mismatch_is_not_scanned(self):
        self.git("commit", "-q", "--allow-empty", "-m", "later")
        later = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("push", "-q", "origin", "HEAD:refs/heads/feature")
        self.env["EVENT_HEAD"] = later
        self.env["PULL_JSON"] = self.pull(self.tip, "example/project")
        result = self.fetch()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("event SHA", result.stderr)
        self.assertNotIn("fetched refs/heads", result.stdout)

    def test_fetched_object_must_match_fresh_metadata(self):
        parent = self.tip
        self.git("commit", "-q", "--allow-empty", "-m", "later")
        self.git("push", "-q", "origin", "HEAD:refs/heads/feature")
        self.env["EVENT_HEAD"] = parent
        self.env["PULL_JSON"] = self.pull(parent, "example/project")
        result = self.fetch()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("does not match fresh pull request head", result.stderr)


class FetchWorkflowTest(unittest.TestCase):
    def test_helper_is_required_from_the_trusted_ref(self):
        text = (ROOT / ".github" / "workflows" / "attribution.yml").read_text(encoding="utf-8")
        download = text.split("- name: Fetch the trusted scripts", 1)[1].split("- name:", 1)[0]
        fetch = text.split("- name: Fetch the PR head", 1)[1].split("- name:", 1)[0]
        self.assertIn("steps.mode.outputs.scripts_ref", download)
        self.assertIn("fetch-pr-head.py", download)
        self.assertNotIn("github.event.pull_request.head.sha", download)
        self.assertIn('GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}', fetch)
        self.assertIn('python3 -I "$RUNNER_TEMP/trusted/fetch-pr-head.py"', fetch)
        self.assertNotIn("refs/pull/${PR}/head", fetch)


if __name__ == "__main__":
    unittest.main(verbosity=2)
