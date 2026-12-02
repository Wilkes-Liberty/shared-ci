"""Queued policy runs for superseded heads. shared-ci#47."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "cancel-superseded-runs.py"
sys.path.insert(0, str(SCRIPT.parent))
import importlib.util

spec = importlib.util.spec_from_file_location("cancel_superseded_runs", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def run(run_id, sha, status="queued", event="pull_request", branch="feature",
        path=".github/workflows/attribution.yml", pr=7):
    return {
        "id": run_id,
        "status": status,
        "event": event,
        "head_sha": sha,
        "head_branch": branch,
        "path": path,
        "pull_requests": [{"number": pr}],
    }


class SelectRunsTest(unittest.TestCase):
    current = "a" * 40
    old = "b" * 40

    def select(self, runs):
        return mod.select_runs(
            runs, current_head=self.current, pr_number=7, branch="feature", own_run_id=1,
        )

    def test_queued_older_head_is_cancelled(self):
        self.assertEqual(self.select([run(2, self.old)]), [2])

    def test_same_head_duplicates_stay(self):
        self.assertEqual(self.select([run(2, self.current), run(3, self.current)]), [])

    def test_in_progress_and_own_run_stay(self):
        self.assertEqual(
            self.select([
                run(2, self.old, status="in_progress"),
                run(1, self.old),
                run(4, self.old, status="completed"),
            ]),
            [],
        )

    def test_waiting_pending_and_requested_older_heads_are_cancelled(self):
        self.assertEqual(
            self.select([
                run(2, self.old, status="waiting"),
                run(3, self.old, status="pending"),
                run(4, self.old, status="requested"),
            ]),
            [2, 3, 4],
        )

    def test_late_comment_and_review_deliveries_stay(self):
        self.assertEqual(
            self.select([
                run(2, self.old, event="issue_comment", path=".github/workflows/agent-perspective.yml"),
                run(3, self.old, event="pull_request_review", path=".github/workflows/terminology.yml"),
                run(4, self.old, event="pull_request_review_comment",
                    path=".github/workflows/operator-terms.yml"),
            ]),
            [],
        )

    def test_missing_pull_request_metadata_is_not_cancelled(self):
        bare = run(2, self.old)
        bare["pull_requests"] = []
        missing = run(3, self.old)
        del missing["pull_requests"]
        self.assertEqual(self.select([bare, missing]), [])

    def test_other_branch_other_pull_request_and_other_workflow_stay(self):
        self.assertEqual(
            self.select([
                run(2, self.old, branch="other"),
                run(3, self.old, pr=8),
                run(4, self.old, path=".github/workflows/release.yml"),
            ]),
            [],
        )

    def test_current_head_policy_run_stays(self):
        self.assertEqual(
            self.select([run(9, self.current, path=".github/workflows/cancel-superseded-runs.yml")]),
            [],
        )


class WorkflowContractTest(unittest.TestCase):
    def text(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_attribution_concurrency_contract_is_unchanged(self):
        source = self.text("attribution.yml")
        self.assertIn("cancel-in-progress: false", source)
        self.assertIn("queue: max", source)
        self.assertIn("github.event.pull_request.head.sha", source)
        self.assertNotIn("actions: write", source)

    def test_policy_scans_keep_private_runner_selection(self):
        for name in ("attribution.yml", "operator-terms.yml"):
            source = self.text(name)
            self.assertIn("vars.CI_RUNS_ON", source)
            self.assertNotIn("runs-on: ubuntu-latest", source)

    def test_freshness_caller_is_outside_attribution_concurrency(self):
        source = self.text("policy-freshness.yml")
        self.assertNotIn("concurrency:", source)
        self.assertIn("cancel-superseded-runs.yml", source)

    def test_coordinator_is_hosted_and_does_not_check_out_code(self):
        source = self.text("cancel-superseded-runs.yml")
        self.assertIn("runs-on: ubuntu-latest", source)
        self.assertNotIn("CI_RUNS_ON", source)
        self.assertNotIn("actions/checkout", source)
        self.assertIn("actions: write", source)


class CancelCommandTest(unittest.TestCase):
    def test_command_cancels_only_the_selected_run(self):
        current = "c" * 40
        old = "d" * 40
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = root / "calls.txt"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text("#!" + sys.executable + "\n" + textwrap.dedent(f"""
                import json, os, pathlib, sys
                args = sys.argv[1:]
                pathlib.Path(os.environ["GH_CALLS"]).open("a").write(json.dumps(args) + "\\n")
                if args[:2] == ["api", "--paginate"] and "/pulls/" in args[2]:
                    print(json.dumps({{"head": {{"sha": "{current}", "ref": "feature"}}}}))
                elif args[:2] == ["api", "--paginate"] and "status=queued" in args[2]:
                    print(json.dumps({{"workflow_runs": [
                        {{"id": 2, "status": "queued", "event": "pull_request",
                          "head_sha": "{old}", "head_branch": "feature",
                          "path": ".github/workflows/attribution.yml",
                          "pull_requests": [{{"number": 7}}]}},
                        {{"id": 3, "status": "queued", "event": "pull_request",
                          "head_sha": "{current}", "head_branch": "feature",
                          "path": ".github/workflows/attribution.yml",
                          "pull_requests": [{{"number": 7}}]}}
                    ]}}))
                elif args[:2] == ["api", "--paginate"] and args[2].endswith("/actions/runs/2"):
                    print(json.dumps({{"id": 2, "status": "queued", "event": "pull_request",
                      "head_sha": "{old}", "head_branch": "feature",
                      "path": ".github/workflows/attribution.yml",
                      "pull_requests": [{{"number": 7}}]}}))
                elif args[:2] == ["api", "--paginate"]:
                    print(json.dumps({{"workflow_runs": []}}))
                elif args[:3] == ["api", "-X", "POST"]:
                    print("{{}}")
                else:
                    raise SystemExit(2)
            """))
            gh.chmod(0o755)
            env = os.environ.copy()
            env.update({
                "PATH": str(bin_dir) + os.pathsep + env["PATH"],
                "GH_TOKEN": "synthetic-token",
                "GITHUB_REPOSITORY": "example/project",
                "PR": "7",
                "OWN_RUN": "9",
                "GH_CALLS": str(calls),
            })
            result = subprocess.run(
                [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("cancelled 1 queued policy run", result.stdout)
            posted = [
                json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
                if "-X" in line
            ]
            self.assertEqual(len(posted), 1)
            self.assertIn("repos/example/project/actions/runs/2/cancel", posted[0])
            self.assertNotIn("repos/example/project/actions/runs/3/cancel", posted[0])

    def test_head_advance_during_listing_cancels_only_the_old_run(self):
        old = "d" * 40
        advanced = "e" * 40
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = root / "calls.txt"
            listed = root / "listed"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text("#!" + sys.executable + "\n" + textwrap.dedent(f"""
                import json, os, pathlib, sys
                args = sys.argv[1:]
                pathlib.Path(os.environ["GH_CALLS"]).open("a").write(json.dumps(args) + "\\n")
                listed = pathlib.Path(os.environ["LISTED"])
                old = "{old}"
                advanced = "{advanced}"
                def item(run_id, sha, status="queued"):
                    return {{"id": run_id, "status": status, "event": "pull_request",
                             "head_sha": sha, "head_branch": "feature",
                             "path": ".github/workflows/attribution.yml",
                             "pull_requests": [{{"number": 7}}]}}
                if args[:2] == ["api", "--paginate"] and "/pulls/" in args[2]:
                    sha = advanced if listed.exists() else old
                    print(json.dumps({{"head": {{"sha": sha, "ref": "feature"}}}}))
                elif args[:2] == ["api", "--paginate"] and "status=queued" in args[2]:
                    listed.write_text("1")
                    print(json.dumps({{"workflow_runs": [item(2, old), item(5, advanced)]}}))
                elif args[:2] == ["api", "--paginate"] and args[2].endswith("/actions/runs/2"):
                    print(json.dumps(item(2, old)))
                elif args[:2] == ["api", "--paginate"]:
                    print(json.dumps({{"workflow_runs": []}}))
                elif args[:3] == ["api", "-X", "POST"]:
                    print("{{}}")
                else:
                    raise SystemExit(2)
            """))
            gh.chmod(0o755)
            env = os.environ.copy()
            env.update({
                "PATH": str(bin_dir) + os.pathsep + env["PATH"],
                "GH_TOKEN": "synthetic-token",
                "GITHUB_REPOSITORY": "example/project",
                "PR": "7",
                "OWN_RUN": "9",
                "GH_CALLS": str(calls),
                "LISTED": str(listed),
            })
            result = subprocess.run(
                [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            posted = [
                json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
                if "-X" in line
            ]
            self.assertEqual(len(posted), 1, posted)
            self.assertIn("repos/example/project/actions/runs/2/cancel", posted[0])
            self.assertNotIn("repos/example/project/actions/runs/5/cancel", posted[0])

    def test_head_change_before_cancel_cancels_nothing(self):
        first = "e" * 40
        second = "f" * 40
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = root / "calls.txt"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text("#!" + sys.executable + "\n" + textwrap.dedent(f"""
                import json, os, pathlib, sys
                args = sys.argv[1:]
                pathlib.Path(os.environ["GH_CALLS"]).open("a").write(json.dumps(args) + "\\n")
                count = pathlib.Path(os.environ["PULL_COUNT"])
                if args[:2] == ["api", "--paginate"] and "/pulls/" in args[2]:
                    seen = int(count.read_text() or "0") if count.exists() else 0
                    seen += 1
                    count.write_text(str(seen))
                    sha = "{first}" if seen == 1 else "{second}"
                    print(json.dumps({{"head": {{"sha": sha, "ref": "feature"}}}}))
                elif args[:2] == ["api", "--paginate"] and "status=queued" in args[2]:
                    print(json.dumps({{"workflow_runs": [{{
                        "id": 2, "status": "queued", "event": "pull_request",
                        "head_sha": "{"a" * 40}", "head_branch": "feature",
                        "path": ".github/workflows/attribution.yml",
                        "pull_requests": [{{"number": 7}}]
                    }}]}}))
                elif args[:2] == ["api", "--paginate"]:
                    print(json.dumps({{"workflow_runs": []}}))
                elif args[:3] == ["api", "-X", "POST"]:
                    print("{{}}")
                else:
                    raise SystemExit(2)
            """))
            gh.chmod(0o755)
            env = os.environ.copy()
            env.update({
                "PATH": str(bin_dir) + os.pathsep + env["PATH"],
                "GH_TOKEN": "synthetic-token",
                "GITHUB_REPOSITORY": "example/project",
                "PR": "7",
                "OWN_RUN": "9",
                "GH_CALLS": str(calls),
                "PULL_COUNT": str(root / "pull-count"),
            })
            result = subprocess.run(
                [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("head changed", result.stdout)
            posted = [line for line in calls.read_text(encoding="utf-8").splitlines() if "-X" in line]
            self.assertEqual(posted, [])

    def test_run_that_starts_or_cannot_be_reread_is_left_queued(self):
        current = "c" * 40
        old = "d" * 40
        for mode in ("started", "unreadable"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    calls = root / "calls.txt"
                    bin_dir = root / "bin"
                    bin_dir.mkdir()
                    gh = bin_dir / "gh"
                    status = "in_progress" if mode == "started" else "queued"
                    fail = "1" if mode == "unreadable" else "0"
                    gh.write_text("#!" + sys.executable + "\n" + textwrap.dedent(f"""
                        import json, os, pathlib, sys
                        args = sys.argv[1:]
                        pathlib.Path(os.environ["GH_CALLS"]).open("a").write(json.dumps(args) + "\\n")
                        if args[:2] == ["api", "--paginate"] and "/pulls/" in args[2]:
                            print(json.dumps({{"head": {{"sha": "{current}", "ref": "feature"}}}}))
                        elif args[:2] == ["api", "--paginate"] and "status=queued" in args[2]:
                            print(json.dumps({{"workflow_runs": [{{
                                "id": 2, "status": "queued", "event": "pull_request",
                                "head_sha": "{old}", "head_branch": "feature",
                                "path": ".github/workflows/attribution.yml",
                                "pull_requests": [{{"number": 7}}]
                            }}]}}))
                        elif args[:2] == ["api", "--paginate"] and args[2].endswith("/actions/runs/2"):
                            if "{fail}" == "1":
                                raise SystemExit(1)
                            print(json.dumps({{"id": 2, "status": "{status}", "event": "pull_request",
                              "head_sha": "{old}", "head_branch": "feature",
                              "path": ".github/workflows/attribution.yml",
                              "pull_requests": [{{"number": 7}}]}}))
                        elif args[:2] == ["api", "--paginate"]:
                            print(json.dumps({{"workflow_runs": []}}))
                        elif args[:3] == ["api", "-X", "POST"]:
                            print("{{}}")
                        else:
                            raise SystemExit(2)
                    """))
                    gh.chmod(0o755)
                    env = os.environ.copy()
                    env.update({
                        "PATH": str(bin_dir) + os.pathsep + env["PATH"],
                        "GH_TOKEN": "synthetic-token",
                        "GITHUB_REPOSITORY": "example/project",
                        "PR": "7",
                        "OWN_RUN": "9",
                        "GH_CALLS": str(calls),
                    })
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    posted = [
                        line for line in calls.read_text(encoding="utf-8").splitlines()
                        if "-X" in line
                    ]
                    self.assertEqual(posted, [])
                    self.assertIn("left it", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
