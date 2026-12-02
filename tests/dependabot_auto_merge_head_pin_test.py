#!/usr/bin/env python3
"""The Dependabot auto-merge workflow must merge only the commit it classified.

These tests execute `.github/workflows/dependabot-auto-merge.yml`. They fail
while that workflow approves a pull request and enables auto-merge without
binding the commit fetch-metadata classified. They pass once a later head,
including one looked up again between classification and the merge, cannot
be approved or squash-merged.

Run from the repository root:

    python3 tests/dependabot_auto_merge_head_pin_test.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "dependabot-auto-merge.yml"
PLATFORM = Path(__file__).resolve().parent / "platform_gh.py"
PR_URL = "https://github.com/example/repo/pull/7"

PATCH_SHA = "1111111111111111111111111111111111111111"
MINOR_SHA = "2222222222222222222222222222222222222222"
MAJOR_SHA = "3333333333333333333333333333333333333333"
ATTACK_SHA = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def dependabot_message(update_type, previous, new, name="prettier"):
    """Commit message shape parsed by dependabot/fetch-metadata.

    update_metadata.ts parse() (tag v3, commit 25dd0e34) reads the YAML block
    between `---` and `...` and uses dependency['update-type'] when present.
    """
    return (
        f"Bumps {name} from {previous} to {new}.\n"
        "---\n"
        "updated-dependencies:\n"
        f"- dependency-name: {name}\n"
        "  dependency-type: direct:development\n"
        f"  update-type: {update_type}\n"
        "...\n"
    )


def classify_update_type(commits, branch_name):
    """What fetch-metadata@v3 reports, from the source read at v3.

    verified_commits.ts getMessage() uses commits[0] only. The action's own
    test "it returns the commit message for a PR authored exclusively by
    Dependabot with verified commits" (verified_commits.test.ts) returns the
    first commit's message when a second commit is in the same response.
    output.ts set() writes that update type to outputs.update-type.
    No output carries the commit SHA.
    """
    if not commits:
        return None, "empty commit list"
    first = commits[0]
    if first["author"] != "dependabot[bot]":
        return None, "first commit author is not dependabot"
    if not first.get("verified", False):
        return None, "first commit signature is not verified"
    if not branch_name.startswith("dependabot"):
        return None, "branch is not a dependabot branch"
    message = first["message"]
    match = re.search(
        r"(?m)^-{3}\n(?P<dependencies>[\S|\s]*?)\n^\.{3}\n",
        message,
    )
    if not match:
        return None, "commit message has no metadata block"
    document = yaml.safe_load(match.group("dependencies"))
    updated = document.get("updated-dependencies") or []
    if not updated:
        return None, "metadata lists no dependencies"
    update_type = updated[0].get("update-type") or ""
    return update_type, None


class Expr:
    """Enough of the GitHub Actions expression language for this workflow."""

    def __init__(self, text):
        self.text = text
        self.index = 0

    def parse(self, context):
        value = self._or(context)
        self._skip()
        if self.index != len(self.text):
            raise ValueError(f"unparsed expression: {self.text[self.index:]}")
        return value

    def _skip(self):
        while self.index < len(self.text) and self.text[self.index].isspace():
            self.index += 1

    def _or(self, context):
        value = self._and(context)
        while True:
            self._skip()
            if not self.text.startswith("||", self.index):
                return value
            self.index += 2
            right = self._and(context)
            value = bool(value) or bool(right)

    def _and(self, context):
        value = self._cmp(context)
        while True:
            self._skip()
            if not self.text.startswith("&&", self.index):
                return value
            self.index += 2
            right = self._cmp(context)
            value = bool(value) and bool(right)

    def _cmp(self, context):
        value = self._unary(context)
        self._skip()
        for operator in ("==", "!="):
            if self.text.startswith(operator, self.index):
                self.index += len(operator)
                right = self._unary(context)
                equal = value == right
                return equal if operator == "==" else not equal
        return value

    def _unary(self, context):
        self._skip()
        if self.text.startswith("!", self.index):
            self.index += 1
            return not self._unary(context)
        return self._primary(context)

    def _primary(self, context):
        self._skip()
        if self.index >= len(self.text):
            raise ValueError("truncated expression")
        current = self.text[self.index]
        if current == "(":
            self.index += 1
            value = self._or(context)
            self._skip()
            if self.index >= len(self.text) or self.text[self.index] != ")":
                raise ValueError("missing )")
            self.index += 1
            return value
        if current in ("'", '"'):
            quote = current
            self.index += 1
            end = self.text.find(quote, self.index)
            if end < 0:
                raise ValueError("unterminated string")
            value = self.text[self.index : end]
            self.index = end + 1
            return value
        match = re.match(r"[A-Za-z_][A-Za-z0-9_.-]*", self.text[self.index :])
        if not match:
            raise ValueError(f"bad token at {self.text[self.index:]}")
        self.index += len(match.group(0))
        token = match.group(0)
        if token == "true":
            return True
        if token == "false":
            return False
        if token == "null":
            return None
        return lookup(context, token)


def lookup(context, path):
    value = context
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def substitute(text, context):
    def replace(match):
        value = Expr(match.group(1)).parse(context)
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", replace, text, flags=re.DOTALL)


def new_state(commits, head_sha):
    return {
        "head_sha": head_sha,
        "commits": commits,
        "branch": "dependabot/npm_and_yarn/prettier-3.10.1",
        "merge_state_status": "BLOCKED",
        "actions_can_approve": True,
        "auto_merge_allowed": True,
        "dismiss_stale_reviews": False,
        "require_last_push_approval": False,
        "last_pusher": "dependabot[bot]",
        "reviews": [],
        "comments": [],
        "commands": [],
        "auto_merge": None,
        "merged_sha": None,
        "merged_commits": [],
        "merge_method": None,
    }


def push(state, sha, author, has_write):
    """A commit landing on the Dependabot head after classification.

    Managing auto-merge (docs.github.com): auto-merge is disabled when
    someone without write permissions pushes. A push by someone with write
    permissions is not in that list, so auto-merge stays armed.
    Dismissing stale approvals is optional (about protected branches) and
    require_last_push_approval defaults to false (REST branch protection).
    """
    state["commits"].append(
        {
            "sha": sha,
            "message": "unrelated change\n",
            "author": author,
            "verified": False,
        }
    )
    state["head_sha"] = sha
    state["last_pusher"] = author
    if state["auto_merge"] and not has_write:
        state["auto_merge"] = None
    if state["dismiss_stale_reviews"]:
        for review in state["reviews"]:
            if review["head_at_submit"] != sha:
                review["counts"] = False


def reviews_that_count(state):
    counted = [
        review
        for review in state["reviews"]
        if review["state"] == "APPROVED" and review["counts"]
    ]
    if state["dismiss_stale_reviews"]:
        counted = [
            review
            for review in counted
            if review["head_at_submit"] == state["head_sha"]
        ]
    if state["require_last_push_approval"]:
        counted = [
            review
            for review in counted
            if review["head_at_submit"] == state["head_sha"]
            and review["author"] != state["last_pusher"]
        ]
    return counted


def settle(state):
    """Required reviews and checks are now met. Fire armed auto-merge.

    An omitted expected head performs no check. A stored head must match
    the current head or the merge does not happen.
    """
    armed = state["auto_merge"]
    if not armed:
        return
    if not reviews_that_count(state):
        return
    pin = armed["expected_head_oid"]
    if pin is not None and pin != state["head_sha"]:
        state["merge_refused"] = "head-mismatch"
        return
    state["merged_sha"] = state["head_sha"]
    state["merged_commits"] = [commit["sha"] for commit in state["commits"]]
    state["merge_method"] = armed["method"]


def load_workflow():
    with WORKFLOW.open(encoding="utf-8") as handle:
        document = yaml.safe_load(handle)
    jobs = document["jobs"]
    return jobs["dependabot"]


def run_called_workflow(state, actor, allow_minor, event_head_sha):
    """Run the reusable workflow the way workflow_call runs it.

    The called workflow's github.event is the caller event
    (events-that-trigger-workflows: workflow_call payload is the caller's).
    The caller documented in README.md uses pull_request_target, whose
    default activity types include synchronize, so a later push starts a
    new run. github.actor is the user that triggered that run.
    Steps use the default shell `bash -e` (workflow syntax, Linux, shell
    unspecified).
    """
    job = load_workflow()
    context = {
        "github": {
            "actor": actor,
            "event": {"pull_request": {"html_url": PR_URL, "head": {"sha": event_head_sha}}},
        },
        "inputs": {"allow-minor": allow_minor},
        "steps": {},
        "secrets": {"GITHUB_TOKEN": "ghs_actions_token_placeholder"},
    }
    if not Expr(job["if"]).parse(context):
        return {"job": "skipped"}

    with tempfile.TemporaryDirectory() as directory:
        state_path = Path(directory) / "state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        bin_dir = Path(directory) / "bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "gh"
        wrapper.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import os
                import runpy
                import sys
                os.environ["GH_STUB_STATE"] = {str(state_path)!r}
                sys.argv[0] = "gh"
                runpy.run_path({str(PLATFORM)!r}, run_name="__main__")
                """
            ),
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["GH_TOKEN"] = context["secrets"]["GITHUB_TOKEN"]

        for step in job["steps"]:
            condition = step.get("if")
            if condition is not None and not Expr(condition).parse(context):
                continue
            uses = step.get("uses") or ""
            if uses.startswith("dependabot/fetch-metadata@"):
                update_type, error = classify_update_type(
                    state["commits"], state["branch"]
                )
                step_id = step.get("id", "metadata")
                context["steps"][step_id] = {
                    "outputs": {"update-type": update_type or ""}
                }
                if error:
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    return {"job": "metadata-failed", "error": error}
                continue
            if "run" not in step:
                continue
            script = substitute(step["run"], context)
            step_env = env.copy()
            for key, value in (step.get("env") or {}).items():
                step_env[key] = substitute(str(value), context)
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                env=step_env,
                cwd=directory,
                capture_output=True,
                text=True,
                check=False,
            )
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if result.returncode != 0:
                return {
                    "job": "step-failed",
                    "step": step.get("name"),
                    "returncode": result.returncode,
                    "stderr": result.stderr,
                    "state": state,
                }
        state = json.loads(state_path.read_text(encoding="utf-8"))
    return {"job": "completed", "state": state}


def commit(sha, update_type, previous, new):
    return {
        "sha": sha,
        "message": dependabot_message(update_type, previous, new),
        "author": "dependabot[bot]",
        "verified": True,
    }


class DependabotAutoMergeHeadPinTest(unittest.TestCase):
    def test_patch_update_merges_the_classified_commit_when_the_head_stays(self):
        state = new_state(
            [commit(PATCH_SHA, "version-update:semver-patch", "3.9.9", "3.9.10")],
            PATCH_SHA,
        )
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=False, event_head_sha=PATCH_SHA
        )
        self.assertEqual(result["job"], "completed", result)
        settle(result["state"])
        self.assertEqual(result["state"]["merged_sha"], PATCH_SHA)
        self.assertEqual(result["state"]["merged_commits"], [PATCH_SHA])
        self.assertEqual(result["state"]["merge_method"], "SQUASH")

    def test_write_push_after_approval_does_not_squash_merge_the_new_commits(self):
        state = new_state(
            [commit(PATCH_SHA, "version-update:semver-patch", "3.9.9", "3.9.10")],
            PATCH_SHA,
        )
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=False, event_head_sha=PATCH_SHA
        )
        self.assertEqual(result["job"], "completed", result)
        state = result["state"]
        push(state, ATTACK_SHA, author="collaborator", has_write=True)
        follow_up = run_called_workflow(
            state,
            actor="collaborator",
            allow_minor=False,
            event_head_sha=ATTACK_SHA,
        )
        self.assertEqual(follow_up["job"], "skipped")
        settle(state)
        self.assertNotEqual(state["merged_sha"], ATTACK_SHA)
        self.assertNotIn(ATTACK_SHA, state["merged_commits"])
        self.assertIsNone(state["merged_sha"])

    def test_head_moved_after_classification_is_not_approved_or_merged(self):
        """The metadata step already classified PATCH_SHA. The live head is
        the attacker's commit before the approve step runs. Looking the head
        up again and pinning that SHA still merges the unclassified commit.
        """
        state = new_state(
            [
                commit(PATCH_SHA, "version-update:semver-patch", "3.9.9", "3.9.10"),
                {
                    "sha": ATTACK_SHA,
                    "message": "unrelated change\n",
                    "author": "collaborator",
                    "verified": False,
                },
            ],
            ATTACK_SHA,
        )
        update_type, error = classify_update_type(state["commits"], state["branch"])
        self.assertIsNone(error)
        self.assertEqual(update_type, "version-update:semver-patch")
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=False, event_head_sha=PATCH_SHA
        )
        state = result.get("state", state)
        settle(state)
        self.assertNotEqual(state["merged_sha"], ATTACK_SHA)
        self.assertNotIn(ATTACK_SHA, state["merged_commits"])
        self.assertFalse(state["reviews"])
        self.assertFalse(state["comments"])
        self.assertIsNone(state["auto_merge"])

    def test_minor_update_is_not_merged_unless_allow_minor_is_set(self):
        state = new_state(
            [commit(MINOR_SHA, "version-update:semver-minor", "3.9.9", "3.10.0")],
            MINOR_SHA,
        )
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=False, event_head_sha=MINOR_SHA
        )
        self.assertIn(result["job"], {"completed", "step-failed"})
        produced = result.get("state", state)
        settle(produced)
        self.assertIsNone(produced["merged_sha"])
        self.assertFalse(produced["reviews"])

    def test_allowed_minor_update_does_not_merge_a_later_write_push(self):
        state = new_state(
            [commit(MINOR_SHA, "version-update:semver-minor", "3.9.9", "3.10.0")],
            MINOR_SHA,
        )
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=True, event_head_sha=MINOR_SHA
        )
        self.assertEqual(result["job"], "completed", result)
        state = result["state"]
        push(state, ATTACK_SHA, author="collaborator", has_write=True)
        settle(state)
        self.assertIsNone(state["merged_sha"])
        self.assertNotIn(ATTACK_SHA, state["merged_commits"])

    def test_major_update_is_not_auto_merged(self):
        state = new_state(
            [commit(MAJOR_SHA, "version-update:semver-major", "3.9.9", "4.0.0")],
            MAJOR_SHA,
        )
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=True, event_head_sha=MAJOR_SHA
        )
        produced = result.get("state", state)
        settle(produced)
        self.assertIsNone(produced["merged_sha"])
        self.assertFalse(produced["reviews"])

    def test_non_dependabot_actor_does_not_approve(self):
        state = new_state(
            [commit(PATCH_SHA, "version-update:semver-patch", "3.9.9", "3.9.10")],
            PATCH_SHA,
        )
        result = run_called_workflow(
            state, actor="collaborator", allow_minor=True, event_head_sha=PATCH_SHA
        )
        self.assertEqual(result["job"], "skipped")
        settle(state)
        self.assertIsNone(state["merged_sha"])
        self.assertFalse(state["reviews"])

    def test_push_without_write_disables_auto_merge_before_checks_pass(self):
        """Control for the platform rule. A non-write push must not be able
        to ride an armed auto-merge. The write-push tests are the finding.
        """
        state = new_state(
            [commit(PATCH_SHA, "version-update:semver-patch", "3.9.9", "3.9.10")],
            PATCH_SHA,
        )
        result = run_called_workflow(
            state, actor="dependabot[bot]", allow_minor=False, event_head_sha=PATCH_SHA
        )
        self.assertEqual(result["job"], "completed", result)
        state = result["state"]
        push(state, ATTACK_SHA, author="outsider", has_write=False)
        settle(state)
        self.assertIsNone(state["merged_sha"])
        self.assertNotIn(ATTACK_SHA, state["merged_commits"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
