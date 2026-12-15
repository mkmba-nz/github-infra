"""Tests for production_revisions.py, against a scratch git repository.

GitHub's cancelling of pending runs in a concurrency group cannot be reproduced here, so the tests
cover what each run decides for its own push and that the deploy reads the entry in the checkout,
which each production deploy makes at the production branch's head.

Run with: python3 -m unittest discover -s actions/production-revisions
"""

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import production_revisions as pr

A = "a" * 40
B = "b" * 40
C = "c" * 40
WORKER = "5" * 40
CRON = "e" * 40


class ScratchRepo(unittest.TestCase):
    def setUp(self):
        self.cwd = os.getcwd()
        self.dir = tempfile.TemporaryDirectory()
        os.chdir(self.dir.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "test")
        self.git("commit", "-q", "--allow-empty", "-m", "start")

    def tearDown(self):
        os.chdir(self.cwd)
        self.dir.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def commit_file(self, text):
        os.makedirs(".mkmba", exist_ok=True)
        with open(pr.PATH, "w") as f:
            f.write(text)
        self.git("add", pr.PATH)
        self.git("commit", "-q", "-m", "change the release file")
        return self.head()


class DeployDecisionTest(ScratchRepo):
    # The service whose entry the tests change, and the entries the file starts with.
    SERVICE = "web"
    ENTRIES = {"web": "f" * 40, "worker": WORKER, "cron": CRON, "task_lambda": "d" * 40,
               "task_lambda_alpha": "d" * 40}

    def commit_entries(self, revision, comment="# Production revisions", **changes):
        entries = {**self.ENTRIES, self.SERVICE: revision, **changes}
        return self.commit_file(comment + "\n" + "".join(f'{s}: "{r}"\n' for s, r in entries.items()))

    def deploys(self, before, after):
        """The services a run for the push from before to after deploys."""
        return {s for s in self.ENTRIES if pr.changed(s, before, after)}

    def test_creating_the_file_deploys_nothing(self):
        start = self.head()
        created = self.commit_entries(A)
        self.assertEqual(self.deploys(start, created), set())

    def test_a_change_to_one_entry_deploys_only_that_service(self):
        before = self.commit_entries(A)
        after = self.commit_entries(A, worker="6" * 40)
        self.assertEqual(self.deploys(before, after), {"worker"})

    def test_a_change_to_a_comment_deploys_nothing(self):
        before = self.commit_entries(A)
        after = self.commit_entries(A, comment="# Edited comment")
        self.assertEqual(self.deploys(before, after), set())

    def test_an_entry_changed_by_an_earlier_commit_of_the_push_deploys(self):
        before = self.commit_entries(A)
        self.commit_entries(B)
        after = self.commit_entries(B, comment="# Edited comment")
        self.assertEqual(self.deploys(before, after), {self.SERVICE})

    def test_adding_or_removing_a_service_deploys_nothing(self):
        before = self.commit_file(f'worker: "{WORKER}"\n')
        added = self.commit_file(f'worker: "{WORKER}"\n{self.SERVICE}: "{A}"\n')
        removed = self.commit_file(f'worker: "{WORKER}"\n')
        self.assertEqual(self.deploys(before, added), set())
        self.assertEqual(self.deploys(added, removed), set())

    def test_the_run_left_after_a_cancelled_pending_run_deploys_the_latest_entry(self):
        # The service's entry changes A -> B -> C in three pushes, and the B run is cancelled while
        # pending: the C run deploys, and deploys C.
        self.commit_entries(A)
        to_b = self.commit_entries(B)
        to_c = self.commit_entries(C)
        self.assertEqual(self.deploys(to_b, to_c), {self.SERVICE})
        self.assertEqual(pr.entry(self.SERVICE), C)

    def test_a_later_push_changing_another_service_does_not_deploy_this_one(self):
        # A push changing the service's entry is followed, before its run starts, by one changing
        # only worker's. The second push's run for the service deploys nothing, so it cannot cancel
        # or replace the first's pending deploy, which deploys the service's new entry.
        base = self.commit_entries(A)
        service_push = self.commit_entries(B)
        worker_push = self.commit_entries(B, worker="6" * 40)
        self.assertEqual(self.deploys(service_push, worker_push), {"worker"})
        self.assertEqual(self.deploys(base, service_push), {self.SERVICE})
        self.assertEqual(pr.entry(self.SERVICE), B)

    def test_re_running_an_old_run_deploys_the_entry_at_the_branch_head(self):
        # The service's entry changes A -> B -> C; re-running the run that deployed A, as an operator
        # does to redeploy without changing the file, deploys C.
        base = self.commit_entries("9" * 40)
        to_a = self.commit_entries(A)
        self.commit_entries(B)
        self.commit_entries(C)
        self.assertEqual(self.deploys(base, to_a), {self.SERVICE})
        self.assertEqual(pr.entry(self.SERVICE), C)


class LambdaDeployDecisionTest(DeployDecisionTest):
    """The same decisions for a Lambda service, deployed by its own workflows."""
    SERVICE = "task_lambda"

    def test_a_change_to_the_other_variant_deploys_only_that_variant(self):
        # Both variants are deployed by one workflow, from one revision until they diverge.
        before = self.commit_entries(A, task_lambda_alpha=A)
        after = self.commit_entries(A, task_lambda_alpha=B)
        self.assertEqual(self.deploys(before, after), {"task_lambda_alpha"})


class ParseTest(unittest.TestCase):
    def test_reads_entries_and_skips_comments_and_blanks(self):
        self.assertEqual(pr.parse(f'# comment\n\nweb: "{A}"\n'), {"web": A})

    def test_rejects_an_unquoted_entry(self):
        with self.assertRaisesRegex(pr.ReleaseFileError, ":1: expected"):
            pr.parse(f"web: {A}\n")

    def test_rejects_a_second_entry_for_a_service(self):
        with self.assertRaisesRegex(pr.ReleaseFileError, ":2: web has a second entry"):
            pr.parse(f'web: "{A}"\nweb: "{B}"\n')


STAGING_WORKFLOWS = {
    "web": "deploy-staging-web.yml",
    "worker": "deploy-staging-worker.yml",
    "cron": "deploy-staging-cron.yml",
}


class CheckTest(ScratchRepo):
    def setUp(self):
        super().setUp()
        self.deployed = self.head()
        self.git("commit", "-q", "--allow-empty", "-m", "not deployed to staging")
        self.undeployed = self.head()
        self.git("checkout", "-q", "-b", "branch")
        self.git("commit", "-q", "--allow-empty", "-m", "only on a branch")
        self.branch_only = self.head()
        self.git("checkout", "-q", "main")
        patcher = mock.patch.object(pr, "staging_deploy_succeeded",
                                    side_effect=lambda workflow, revision: revision == self.deployed)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_passes_on_deployed_commits_of_promoted_services(self):
        entries = {"web": self.deployed, "worker": self.deployed, "cron": self.deployed}
        self.assertEqual(pr.problems(entries, STAGING_WORKFLOWS, "main"), [])

    def test_fails_on_each_kind_of_bad_entry(self):
        unknown = "0" * 40
        def problems(**changes):
            entries = {"web": self.deployed, "worker": self.deployed, "cron": self.deployed}
            entries.update(changes)
            return pr.problems({s: r for s, r in entries.items() if r is not None}, STAGING_WORKFLOWS, "main")

        self.assertEqual(problems(web=self.deployed[:12]),
                         [f"web: '{self.deployed[:12]}' is not a full commit hash"])
        self.assertEqual(problems(web=unknown),
                         [f"web: {unknown} is not a commit in this repository"])
        self.assertEqual(problems(web=self.branch_only),
                         [f"web: {self.branch_only} is not on main"])
        self.assertEqual(problems(worker=self.undeployed),
                         [f"worker: {self.undeployed} has no successful deploy-staging-worker.yml run, "
                          "so there is no image of it to deploy"])
        self.assertEqual(problems(extra=self.deployed),
                         ["extra is not promoted by the release file"])
        self.assertEqual(problems(cron=None), ["cron has no entry"])

    def check(self, revision, *args):
        """Runs the check command on a release file with one entry, whose staging deploy succeeded."""
        self.commit_file(f'web: "{revision}"\n')
        argv = ["check", "--staging-workflow", "web=deploy-staging-web.yml", *args]
        with mock.patch.object(pr, "staging_deploy_succeeded", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            return pr.main(argv), out.getvalue()

    def test_the_branch_defaults_to_main(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.assertEqual(self.check(self.undeployed), (0, ""))
        status, output = self.check(self.branch_only)
        self.assertEqual(status, 1)
        self.assertIn(f"web: {self.branch_only} is not on origin/main", output)

    def test_a_named_branch_is_the_one_entries_must_be_on(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("update-ref", "refs/remotes/origin/mkmba/production", "branch")
        self.assertEqual(self.check(self.branch_only, "--branch", "mkmba/production"), (0, ""))

    def test_an_entry_off_the_named_branch_fails(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("update-ref", "refs/remotes/origin/mkmba/production", "branch")
        status, output = self.check(self.branch_only, "--branch", "main")
        self.assertEqual(status, 1)
        self.assertIn(f"web: {self.branch_only} is not on origin/main", output)


class MissingFileTest(ScratchRepo):
    def test_entry_reports_missing_file_as_error_annotation(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            status = pr.main(["entry", "web"])
        self.assertEqual(status, 1)
        self.assertEqual(err.getvalue().strip(), f"::error file={pr.PATH}::{pr.PATH}: file not found")

    def test_check_reports_missing_file_as_error_annotation(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            status = pr.main(["check", "--staging-workflow", "web=deploy-staging-web.yml"])
        self.assertEqual(status, 1)
        self.assertEqual(err.getvalue().strip(), f"::error file={pr.PATH}::{pr.PATH}: file not found")


if __name__ == "__main__":
    unittest.main()
