#!/usr/bin/env python3
"""Stand-in for the GitHub CLI and the pull-request merge rules it calls.

The workflow under test shells out to `gh`. This process is what that command
hits. It follows the CLI and API behavior cited in each branch; it does not
invent a commit pin the CLI never sends.

Citations are for cli/cli v2.105.0 (GitHub-hosted ubuntu-24.04 image lists
GitHub CLI 2.105.0) and the public GitHub GraphQL and docs pages read for
this test.
"""

from __future__ import annotations

import json
import os
import sys


IMMEDIATELY_MERGEABLE = {"CLEAN", "HAS_HOOKS", "UNSTABLE"}


def load_state():
    path = os.environ["GH_STUB_STATE"]
    with open(path, encoding="utf-8") as handle:
        return path, json.load(handle)


def save_state(path, state):
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(temporary, path)


def fail(message):
    sys.stderr.write(message + "\n")
    return 1


def command_after(args, name):
    """Return the positional arguments that follow `gh pr <name>`."""
    if len(args) < 2 or args[0] != "pr" or args[1] != name:
        return None
    return args[2:]


def parse_merge(rest):
    """Flags from `gh pr merge` (cli/cli v2.105.0 pkg/cmd/pr/merge/merge.go)."""
    method = None
    auto = False
    match_head = None
    admin = False
    positionals = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--auto":
            auto = True
        elif token == "--squash":
            method = "SQUASH"
        elif token == "--merge":
            method = "MERGE"
        elif token == "--rebase":
            method = "REBASE"
        elif token == "--admin":
            admin = True
        elif token == "--match-head-commit":
            index += 1
            if index >= len(rest):
                return fail("flag needs an argument: --match-head-commit")
            match_head = rest[index]
        elif token.startswith("--match-head-commit="):
            match_head = token.split("=", 1)[1]
        elif token.startswith("-"):
            return fail(f"unknown flag: {token}")
        else:
            positionals.append(token)
        index += 1
    return {
        "method": method,
        "auto": auto,
        "match_head": match_head,
        "admin": admin,
        "positionals": positionals,
    }


def review(rest, state):
    """`gh pr review --approve`.

    api/queries_pr_review.go AddReview (v2.105.0, lines 249-273) sends
    PullRequestID, Event and Body only. It does not send a commit OID.
    """
    approve = False
    positionals = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--approve":
            approve = True
        elif token.startswith("-"):
            return fail(f"unknown flag: {token}")
        else:
            positionals.append(token)
        index += 1
    if not approve or len(positionals) != 1:
        return fail("usage: gh pr review --approve <url>")
    if not state.get("actions_can_approve", False):
        return fail(
            "GraphQL: GitHub Actions is not permitted to approve pull requests"
        )
    state["reviews"].append(
        {
            "state": "APPROVED",
            "author": "github-actions[bot]",
            "head_at_submit": state["head_sha"],
            "counts": True,
        }
    )
    state["commands"].append(
        {"cmd": "review", "approve": True, "head": state["head_sha"]}
    )
    return 0


def comment(rest, state):
    body = None
    positionals = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--body":
            index += 1
            if index >= len(rest):
                return fail("flag needs an argument: --body")
            body = rest[index]
        elif token.startswith("-"):
            return fail(f"unknown flag: {token}")
        else:
            positionals.append(token)
        index += 1
    if body is None or len(positionals) != 1:
        return fail("usage: gh pr comment <url> --body <text>")
    state["comments"].append({"body": body, "head": state["head_sha"]})
    state["commands"].append({"cmd": "comment", "head": state["head_sha"]})
    return 0


def view(rest, state):
    """`gh pr view --json headRefOid` returns the pull request's current head.

    PullRequest.headRefOid is the oid of the head ref (GitHub GraphQL docs).
    A later read is a new lookup, not the commit an earlier step classified.
    """
    json_fields = []
    jq = None
    positionals = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--json":
            index += 1
            if index >= len(rest):
                return fail("flag needs an argument: --json")
            json_fields = rest[index].split(",")
        elif token == "--jq":
            index += 1
            if index >= len(rest):
                return fail("flag needs an argument: --jq")
            jq = rest[index]
        elif token.startswith("-"):
            return fail(f"unknown flag: {token}")
        else:
            positionals.append(token)
        index += 1
    if positionals and len(positionals) != 1:
        return fail("usage: gh pr view <url> --json headRefOid")
    payload = {}
    if "headRefOid" in json_fields or not json_fields:
        payload["headRefOid"] = state["head_sha"]
    state["commands"].append({"cmd": "view", "head": state["head_sha"]})
    if jq in (None, ".headRefOid"):
        sys.stdout.write(payload["headRefOid"] + "\n")
        return 0
    return fail(f"unsupported jq: {jq}")


def merge(parsed, state):
    """Enable auto-merge or merge, including the head check the CLI forwards.

    pkg/cmd/pr/merge/merge.go (v2.105.0):
    - `--match-head-commit` is "Commit SHA that the pull request head must
      match to allow merge" (flag text around line 184).
    - autoMerge is `--auto` AND the pull request is not immediately mergeable
      (NewMergeContext, isImmediatelyMergeable: CLEAN, HAS_HOOKS, UNSTABLE).
    - merge() copies MatchHeadCommit into expectedHeadOid.

    pkg/cmd/pr/merge/http.go:
    - expectedHeadOid is sent only when non-empty.
    - `--auto` calls enablePullRequestAutoMerge with that input.
    - otherwise it calls mergePullRequest.

    MergePullRequestInput.expectedHeadOid (GitHub GraphQL docs): "OID that the
    pull request head ref must match to allow merge; if omitted, no check is
    performed." The same field is forwarded to enablePullRequestAutoMerge.
    A mismatch refuses the call and does not arm auto-merge.

    The stored value is applied again when auto-merge later fires, because the
    flag text says the head must match to allow the merge, not only to accept
    the enable call. An omitted value performs no check, so the merge uses the
    head at fire time. AutoMergeRequest's public fields (authorEmail,
    commitBody, commitHeadline, enabledAt, enabledBy, mergeMethod, pullRequest)
    do not include a head oid; the pin exists only when this command sent one.
    """
    if isinstance(parsed, int):
        return parsed
    if len(parsed["positionals"]) != 1:
        return fail("usage: gh pr merge <url>")
    if not state.get("auto_merge_allowed", False) and parsed["auto"]:
        return fail("GraphQL: Auto merge is not allowed for this repository")

    status = state["merge_state_status"]
    use_auto = parsed["auto"] and status not in IMMEDIATELY_MERGEABLE
    if parsed["method"] is None and not state.get("interactive", False):
        return fail(
            "--merge, --rebase, or --squash required when not running interactively"
        )

    expected = parsed["match_head"] or ""
    if expected and expected != state["head_sha"]:
        state["commands"].append(
            {
                "cmd": "merge",
                "refused": "head-mismatch",
                "expected": expected,
                "head": state["head_sha"],
            }
        )
        return fail(
            "GraphQL: expected head oid does not match the pull request head"
        )

    if status == "BLOCKED" and not use_auto and not parsed["admin"]:
        return fail("the base branch policy prohibits the merge")

    if use_auto:
        state["auto_merge"] = {
            "method": parsed["method"],
            "expected_head_oid": expected or None,
            "head_at_enable": state["head_sha"],
        }
    else:
        state["merged_sha"] = state["head_sha"]
        state["merged_commits"] = [commit["sha"] for commit in state["commits"]]
        state["merge_method"] = parsed["method"]
        state["auto_merge"] = None
    state["commands"].append(
        {
            "cmd": "merge",
            "auto": use_auto,
            "method": parsed["method"],
            "expected_head_oid": expected or None,
            "head": state["head_sha"],
        }
    )
    return 0


def main():
    path, state = load_state()
    rest = sys.argv[1:]
    if command_after(rest, "review") is not None:
        code = review(command_after(rest, "review"), state)
    elif command_after(rest, "comment") is not None:
        code = comment(command_after(rest, "comment"), state)
    elif command_after(rest, "view") is not None:
        code = view(command_after(rest, "view"), state)
    elif command_after(rest, "merge") is not None:
        code = merge(parse_merge(command_after(rest, "merge")), state)
    else:
        code = fail("unsupported gh command: " + " ".join(rest))
    save_state(path, state)
    return code


if __name__ == "__main__":
    sys.exit(main())
