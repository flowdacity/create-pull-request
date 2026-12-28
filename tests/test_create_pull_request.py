import os
import subprocess
import tempfile
import unittest

from fake_github import REPO, FakeGitHub

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "create-pull-request.sh")
BRANCH = "bot/bump"
DOCKERFILE = 'FROM alpine\nARG A="1"\nRUN one\nRUN two\nARG B="1"\n'


class Run:
    """What one run of the action did."""

    def __init__(self, process, outputs):
        self.code = process.returncode
        self.log = process.stdout + process.stderr
        self.result = outputs["result"]
        self.created = outputs["created"]
        self.url = outputs["pull-request-url"]


class ActionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.github = FakeGitHub(self.directory)
        self.addCleanup(self.github.close)
        self.checkouts = 0
        self.push_to_main({"Dockerfile": DOCKERFILE, "README.md": "Hello\n"})

    # --- helpers --------------------------------------------------------------

    def git(self, directory, *args):
        return subprocess.run(
            ["git", "-c", "user.name=alice", "-c", "user.email=alice@example.com", *args],
            cwd=directory, check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip

    def checkout(self, branch="main", depth=1):
        """A new checkout, shallow like the one of actions/checkout."""
        self.checkouts += 1
        directory = os.path.join(self.directory, f"checkout-{self.checkouts}")
        shallow = [f"--depth={depth}"] if depth else []
        url = f"file://{self.github.origin}"
        subprocess.run(
            ["git", "clone", "-q", *shallow, "--no-single-branch", url, directory], check=True, capture_output=True
        )
        if self.github.branch_sha(branch):
            self.git(directory, "checkout", "-q", branch)
        return directory

    def write(self, directory, files):
        for name, content in files.items():
            with open(os.path.join(directory, name), "w", encoding="utf-8") as file:
                file.write(content)

    def push_commit(self, branch, files, message="Change by a human"):
        directory = self.checkout(branch, depth=None)
        self.write(directory, files)
        self.git(directory, "add", "-A")
        self.git(directory, "commit", "-q", "-m", message)
        self.git(directory, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    def push_to_main(self, files):
        self.push_commit("main", files)

    def update_branch(self):
        """The "Update branch" button: merges the base branch into the branch."""
        directory = self.checkout(BRANCH, depth=None)
        self.git(directory, "merge", "-q", "--no-edit", "origin/main")
        self.git(directory, "push", "-q", "origin", BRANCH)

    def run_action(self, files=None, directory=None, **inputs):
        """Runs the action in a new checkout of main, after changing the given files there."""
        directory = directory or self.checkout()
        self.write(directory, files or {})
        output = os.path.join(self.directory, "output")
        open(output, "w", encoding="utf-8").close()
        env = {
            "PATH": os.environ["PATH"],
            "HOME": self.directory,
            "GH_CONFIG_DIR": self.github.config_dir,
            "GH_HOST": "github.localhost",
            "GH_TOKEN": "secret-token",
            "GH_REPO": REPO,
            "SERVER_URL": "https://github.localhost",
            "GITHUB_OUTPUT": output,
            "GITHUB_STEP_SUMMARY": os.path.join(self.directory, "summary"),
            "BRANCH": BRANCH,
            "BASE_BRANCH": "main",
            "TITLE": "Bump A",
            "COMMIT_USER_NAME": "demo-bot[bot]",
            **inputs,
        }
        process = subprocess.run(
            [SCRIPT], check=False, cwd=directory, env=env, capture_output=True, text=True, timeout=60
        )
        with open(output, encoding="utf-8") as file:
            outputs = dict(line.rstrip("\n").split("=", 1) for line in file)
        self.assertNotIn("secret-token", process.stdout + process.stderr)
        return Run(process, outputs)

    def bump(self, version, **inputs):
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('A="1"', f'A="{version}"')}, **inputs)
        self.assertEqual(run.code, 0, run.log)
        return run

    def on_branch(self, name, branch=BRANCH):
        return self.github.git("show", f"{branch}:{name}") + "\n"

    @property
    def pull(self):
        return self.github.pulls[-1]


class CreateTest(ActionTest):
    def test_creates_a_pull_request(self):
        run = self.bump("2", BODY="Bumps A.", LABELS="dependencies, a b ,", COMMIT_MESSAGE="Bump A\n\nDetails")
        self.assertEqual((run.result, run.created, run.url), ("created", "true", self.pull["html_url"]))
        self.assertEqual((self.pull["title"], self.pull["base"]["ref"]), ("Bump A", "main"))
        self.assertTrue(self.pull["body"].startswith("Bumps A.\n\n## Changes\n\n### `Dockerfile`\n"))
        self.assertIn('```diff\n-ARG A="1"\n+ARG A="2"\n```', self.pull["body"])
        self.assertEqual(self.pull["labels"], ["dependencies", "a b"])
        self.assertIn('ARG A="2"', self.on_branch("Dockerfile"))
        commit = self.github.git("log", "-1", "--format=%an|%ae|%cn|%B", BRANCH)
        self.assertEqual(
            commit, "demo-bot[bot]|1234+demo-bot[bot]@users.noreply.github.com|demo-bot[bot]|Bump A\n\nDetails"
        )

    def test_default_message_and_given_user_id(self):
        self.bump("2", COMMIT_USER_ID="99")
        self.assertEqual(
            self.github.git("log", "-1", "--format=%ae|%s", BRANCH),
            "99+demo-bot[bot]@users.noreply.github.com|Bump A",
        )

    def test_without_changes(self):
        run = self.run_action()
        self.assertEqual((run.code, run.result, run.created, run.url), (0, "up-to-date", "false", ""))
        self.assertEqual(self.github.pulls, [])

    def test_untracked_files_are_left_out(self):
        self.run_action({"README.md": "Changed\n", "new.txt": "new\n"})
        self.assertEqual(self.github.git("diff", "--name-only", "main", BRANCH), "README.md")

    def test_only_the_given_files(self):
        directory = self.checkout()
        self.write(directory, {"README.md": "Changed\n"})
        self.git(directory, "add", "README.md")
        files = {"new ü.txt": "new\n", "Dockerfile": "FROM scratch\n"}
        run = self.run_action(files, directory, FILES="\n  new ü.txt  \n\n")
        self.assertEqual(run.result, "created", run.log)
        self.assertEqual(self.github.git("diff", "--name-only", "-z", "main", BRANCH), "new ü.txt\0")
        run = self.run_action({"new ü.txt": "new\n"}, FILES="new ü.txt")
        self.assertEqual(run.result, "unchanged", run.log)

    def test_deleted_and_executable_files(self):
        directory = self.checkout()
        os.remove(os.path.join(directory, "README.md"))
        os.chmod(os.path.join(directory, "Dockerfile"), 0o755)
        run = self.run_action(directory=directory)
        self.assertEqual(run.result, "created", run.log)
        self.assertEqual(
            self.github.git("ls-tree", "-r", "--format=%(objectmode) %(path)", BRANCH), "100755 Dockerfile"
        )

    def test_markdown_list_items_and_fences_in_the_changes(self):
        self.run_action({"README.md": "- item\n```\ncode\n```\n"})
        self.assertIn("````diff\n-Hello\n+- item\n+```\n+code\n+```\n````", self.pull["body"])

    def test_changes_too_long_for_a_pull_request(self):
        run = self.run_action({"Dockerfile": "x" * 70000 + "\n", "README.md": "Changed\n"}, BODY="b" * 40000)
        self.assertEqual(run.result, "created", run.log)
        self.assertIn("### `Dockerfile`\n\nToo many changes", self.pull["body"])
        self.assertIn("+Changed", self.pull["body"])

    def test_body_too_long_for_a_pull_request(self):
        run = self.bump("2", BODY="b" * 100000)
        self.assertEqual(run.result, "created")
        self.assertIn("### `Dockerfile`", self.pull["body"])

    def test_a_label_that_cannot_be_added_is_a_warning(self):
        self.github.failures[("POST", ".*/labels")] = 1
        run = self.bump("2", LABELS="one,two")
        self.assertEqual((run.result, self.pull["labels"]), ("created", ["two"]))
        self.assertIn("::warning::Could not add the 'one' label", run.log)

    def test_invalid_inputs(self):
        for inputs in (
            {"BRANCH": "--force"},
            {"BRANCH": "a..b"},
            {"BRANCH": "main"},
            {"COMMIT_USER_NAME": "a b"},
            {"COMMIT_USER_ID": "x"},
            {"COMMIT_USER_NAME": "nobody"},
        ):
            with self.subTest(inputs):
                run = self.run_action({"README.md": "Changed\n"}, **inputs)
                self.assertEqual((run.code, run.result), (1, ""))
                self.assertIn("::error::", run.log)
        self.assertEqual(self.github.requests, [])


class ExistingPullRequestTest(ActionTest):
    def test_same_result_is_not_pushed_again(self):
        self.bump("2")
        sha, requests = self.github.branch_sha(BRANCH), len(self.github.requests)
        run = self.bump("2")
        self.assertEqual((run.result, run.created, run.url), ("unchanged", "false", self.pull["html_url"]))
        self.assertEqual(self.github.branch_sha(BRANCH), sha)
        self.assertEqual(len(self.github.requests), requests)

    def test_new_result_updates_the_open_pull_request(self):
        self.bump("2")
        run = self.bump("3", TITLE="Bump A to 3", BODY="New")
        self.assertEqual((run.result, run.created, len(self.github.pulls)), ("updated", "false", 1))
        self.assertEqual(self.pull["title"], "Bump A to 3")
        self.assertIn('+ARG A="3"', self.pull["body"])
        self.assertEqual(self.github.git("rev-list", "--count", f"main..{BRANCH}"), "1")

    def test_rebuilds_when_the_base_branch_changed_the_file(self):
        self.bump("2")
        self.push_to_main({"Dockerfile": DOCKERFILE.replace('B="1"', 'B="2"')})
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('="1"', '="2"')})
        self.assertEqual(run.result, "updated", run.log)
        self.assertEqual(self.github.git("diff", "--numstat", "main", BRANCH), "1\t1\tDockerfile")

    def test_other_changes_of_the_base_branch_do_not_matter(self):
        self.bump("2")
        self.push_to_main({"README.md": "Changed\n"})
        self.assertEqual(self.bump("2").result, "unchanged")

    def test_obsolete_pull_request_is_closed(self):
        self.bump("2")
        self.push_to_main({"Dockerfile": DOCKERFILE.replace('A="1"', 'A="2"')})
        run = self.run_action()
        self.assertEqual((run.code, run.result, run.url), (0, "closed", self.pull["html_url"]), run.log)
        self.assertEqual((self.pull["state"], len(self.pull["comments"])), ("closed", 1))
        self.assertEqual(self.github.branch_sha(BRANCH), "")

    def test_a_new_pull_request_after_closing_an_obsolete_one(self):
        self.bump("2")
        self.run_action()
        self.assertEqual(self.pull["state"], "closed")
        self.assertEqual(self.bump("2").result, "created")

    def test_a_new_pull_request_after_a_merge(self):
        self.bump("2")
        self.github.merge_pull(self.pull)
        self.assertEqual(self.run_action().result, "up-to-date")
        run = self.bump("3")
        self.assertEqual((run.result, len(self.github.pulls)), ("created", 2))

    def test_target_branch_is_changed(self):
        self.bump("2")
        self.github.git("branch", "release", "main")
        run = self.bump("2", BASE_BRANCH="release")
        self.assertEqual((run.result, self.pull["base"]["ref"]), ("updated", "release"))

    def test_description_is_repaired_after_a_failed_update(self):
        self.bump("2")
        self.github.failures[("PATCH", ".*/pulls/1")] = 1
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('A="1"', 'A="3"')}, TITLE="Bump A to 3")
        self.assertNotEqual(run.code, 0)
        self.assertEqual(self.pull["title"], "Bump A")
        sha = self.github.branch_sha(BRANCH)
        self.assertEqual(self.bump("3", TITLE="Bump A to 3").result, "updated")
        self.assertEqual((self.pull["title"], self.github.branch_sha(BRANCH)), ("Bump A to 3", sha))
        self.assertEqual(self.bump("3", TITLE="Bump A to 3").result, "unchanged")

    def test_edits_of_the_description_are_kept_while_the_result_is_the_same(self):
        self.bump("2")
        self.pull.update(title="My title", body="My text")
        self.assertEqual(self.bump("2").result, "unchanged")
        self.assertEqual((self.pull["title"], self.pull["body"]), ("My title", "My text"))

    def test_pull_request_of_somebody_else_is_not_touched(self):
        self.push_commit(BRANCH, {"README.md": "Mine\n"})
        self.github.add_pull(BRANCH, "alice")
        run = self.run_action({"README.md": "Changed\n"})
        self.assertEqual((run.code, run.result), (1, ""))
        self.assertIn("was opened by alice", run.log)
        self.assertEqual(self.on_branch("README.md"), "Mine\n")

    def test_pull_request_of_a_fork_is_ignored(self):
        self.push_commit("fork", {"README.md": "Fork\n"})
        fork = self.github.add_pull("fork", "alice", repo="octo/demo-fork")
        fork["head"]["ref"] = BRANCH
        self.assertEqual(self.bump("2").result, "created")

    def test_owner_of_the_token_is_recognised(self):
        self.github.login = "alice"
        self.assertEqual(self.bump("2").result, "created")
        self.assertEqual(self.pull["user"]["login"], "alice")
        self.assertEqual(self.bump("3").result, "updated")


class DeclinedTest(ActionTest):
    def decline(self):
        self.github.close_pull(self.pull, "alice")

    def test_declined_result_is_not_offered_again(self):
        self.bump("2")
        self.decline()
        run = self.bump("2")
        self.assertEqual((run.result, run.created, len(self.github.pulls)), ("declined", "false", 1))

    def test_still_declined_after_an_unrelated_change_of_the_same_file(self):
        self.bump("2")
        self.decline()
        self.push_to_main({"Dockerfile": DOCKERFILE.replace('B="1"', 'B="2"')})
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('="1"', '="2"')})
        self.assertEqual(run.result, "declined", run.log)

    def test_still_declined_after_the_branch_was_updated(self):
        self.bump("2")
        self.push_to_main({"README.md": "Changed\n"})
        self.update_branch()
        self.decline()
        self.assertEqual(self.bump("2").result, "declined")

    def test_different_result_is_offered(self):
        self.bump("2")
        self.decline()
        run = self.bump("3")
        self.assertEqual((run.result, len(self.github.pulls)), ("created", 2))


class ForeignCommitsTest(ActionTest):
    def test_commits_by_others_are_not_overwritten(self):
        self.bump("2")
        self.push_commit(BRANCH, {"README.md": "Fix\n"})
        sha = self.github.branch_sha(BRANCH)
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('A="1"', 'A="3"')})
        self.assertEqual((run.code, run.result), (1, ""))
        self.assertIn("has commits by somebody else", run.log)
        self.assertEqual(self.github.branch_sha(BRANCH), sha)

    def test_obsolete_pull_request_with_commits_by_others_stays_open(self):
        self.bump("2")
        self.push_commit(BRANCH, {"README.md": "Fix\n"})
        sha = self.github.branch_sha(BRANCH)
        run = self.run_action()
        self.assertEqual((run.code, run.result, run.url), (0, "up-to-date", self.pull["html_url"]))
        self.assertIn("::warning::", run.log)
        self.assertEqual((self.pull["state"], self.github.branch_sha(BRANCH)), ("open", sha))

    def test_branch_without_a_pull_request_is_protected(self):
        self.push_commit(BRANCH, {"README.md": "Mine\n"})
        run = self.run_action({"README.md": "Changed\n"})
        self.assertEqual(run.code, 1)
        self.assertEqual(self.on_branch("README.md"), "Mine\n")

    def test_branch_left_by_a_run_that_failed_is_reused(self):
        self.github.failures[("POST", ".*/pulls")] = 1
        run = self.run_action({"README.md": "Changed\n"})
        self.assertNotEqual(run.code, 0)
        self.assertNotEqual(self.github.branch_sha(BRANCH), "")
        self.assertEqual(self.run_action({"README.md": "Changed\n"}).result, "created")

    def test_branch_of_a_closed_pull_request_is_reused(self):
        self.bump("2")
        self.push_commit(BRANCH, {"README.md": "Fix\n"})
        self.github.close_pull(self.pull, "alice")
        self.assertEqual(self.bump("3").result, "created")

    def test_update_branch_merges_are_fine(self):
        self.bump("2")
        self.push_to_main({"README.md": "Changed\n"})
        self.update_branch()
        self.assertEqual(self.bump("2").result, "unchanged")
        self.assertEqual(self.bump("3").result, "updated")


class ConcurrencyTest(ActionTest):
    def test_a_push_during_the_run_is_not_overwritten(self):
        self.bump("2")
        directory = self.checkout(BRANCH, depth=None)
        self.write(directory, {"README.md": "Late fix\n"})
        self.git(directory, "commit", "-aqm", "Late fix")
        # The commits were read before the push, so only --force-with-lease can notice it.
        original = self.github.commits

        def commits(base, head):
            answer = original(base, head)
            self.github.commits = original
            self.git(directory, "push", "-q", "origin", BRANCH)
            return answer

        self.github.commits = commits
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('A="1"', 'A="3"')})
        self.assertEqual((run.code, run.result), (1, ""), run.log)
        self.assertIn("::error::Could not push", run.log)
        self.assertEqual(self.on_branch("README.md"), "Late fix\n")

    def test_a_branch_created_during_the_run_is_not_overwritten(self):
        directory = self.checkout()
        self.write(directory, {"README.md": "Mine\n"})
        self.git(directory, "commit", "-aqm", "Mine")
        # A git that creates the branch right before the action pushes.
        wrapper = os.path.join(self.directory, "bin")
        os.mkdir(wrapper)
        with open(os.path.join(wrapper, "git"), "w", encoding="utf-8") as script:
            script.write(
                f'#!/bin/sh\nPATH="${{PATH#*:}}"\n'
                f'[ "$1" = push ] && git -C "{directory}" push -q origin HEAD:refs/heads/{BRANCH}\nexec git "$@"\n'
            )
        os.chmod(os.path.join(wrapper, "git"), 0o755)
        run = self.run_action({"README.md": "Changed\n"}, PATH=f"{wrapper}:{os.environ['PATH']}")
        self.assertEqual((run.code, run.result), (1, ""), run.log)
        self.assertEqual(self.on_branch("README.md"), "Mine\n")

    def test_base_branch_gets_the_result_during_the_run(self):
        self.bump("2")
        directory = self.checkout()  # before the merge
        self.github.merge_pull(self.pull)
        run = self.run_action({"Dockerfile": DOCKERFILE.replace('A="1"', 'A="2"')}, directory)
        self.assertEqual((run.result, len(self.github.pulls)), ("up-to-date", 1))


if __name__ == "__main__":
    unittest.main()
