"""git stack push."""

import json
import pathlib
import re
import shlex
import sys
import threading
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

import pytest
from git_client import ConfigSet, ConfigUnset, PushDestination, PushRef, PushStatus, Revisions
from git_client import PushResult as GitPushResult
from git_client.plan import Plan

from git_stack import events
from git_stack.adapters.git import GitAdapter
from git_stack.core import UpstreamRebaseChecks
from git_stack.errors import StackError
from git_stack.git import GIT_VARIABLE, GitClient, split_command
from git_stack.git_command import ProcessEnv
from git_stack.push_repair import repairable_url
from git_stack.stack import StackClient
from tests.git_support import GitCall, real_git
from tests.helpers import FakeGitHub, Repo, install_command


def publication_calls(calls: list[GitCall]) -> list[list[str]]:
    commands = (split_command(tuple(call)) for call in calls)
    return [[command, *args] for command, args in commands if command == "push"]


@pytest.mark.parametrize("json_mode", [False, True])
def test_push_dry_run_lists_only_changed_and_new_branches(
    repo: Repo, git_calls: list[GitCall], json_mode: bool
) -> None:
    repo.make_stack()
    repo.stack("push")
    repo.git("switch", "--quiet", "pr2")
    repo.commit("b", "updated\n", "update pr2")
    repo.stack("create", "pr4")
    repo.commit("c", "new\n", "new branch")
    refs = repo.git("show-ref")
    remote_refs = repo.git("show-ref", cwd=repo.origin)
    config = repo.git("config", "--local", "--list")
    git_calls.clear()

    preview = repo.stack("push", "--dry-run", *(["--json"] if json_mode else []))

    if json_mode:
        result = json.loads(preview.stdout.splitlines()[-1])
        assert [(item["branch"], item["action"]) for item in result["updates"]] == [
            ("pr2", "update"),
            ("pr4", "create"),
        ]
    else:
        assert "Would update origin/pr2" in preview.stdout
        assert "Would create origin/pr4" in preview.stdout
        assert "origin/pr1" not in preview.stdout
        assert "origin/pr3" not in preview.stdout
    [push] = publication_calls(git_calls)
    assert {"--dry-run", "--no-verify"} <= set(push)
    assert repo.git("show-ref") == refs
    assert repo.git("show-ref", cwd=repo.origin) == remote_refs
    assert repo.git("config", "--local", "--list") == config


def test_push_dry_run_with_prs_leaves_up_to_date_branches_and_prs_alone(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    before = gh.load()["prs"]
    gh.clear_calls()

    preview = repo.stack("push", "--dry-run", "--prs")

    assert "No remote branches would change." in preview.stdout
    assert gh.load()["prs"] == before
    assert not gh.edited()


def test_push_dry_run_reports_a_stale_lease_instead_of_a_change(repo: Repo) -> None:
    repo.make_stack()
    repo.stack("push")
    repo.commit("c", "local update\n", "local work")
    repo.commit_on_forge("pr3", "c", "remote update\n", "remote work")

    preview = repo.stack("push", "--dry-run", expect_success=False)

    assert "pr3" in preview.stderr and "stale info" in preview.stderr
    assert "Would update" not in preview.stdout
    assert repo.remote_subject("pr3") == "remote work"


def test_push_caches_default_across_commands_and_refreshes_when_destination_changes(
    repo: Repo, git_calls: list[GitCall]
) -> None:
    repo.make_stack()
    repo.stack("push")
    git_calls.clear()
    repo.stack("push")
    assert any(call[0] == "ls-remote" for call in git_calls)

    git_calls.clear()
    repo.stack("push")
    assert not any(call[0] == "ls-remote" for call in git_calls)

    mirror = repo.tmp / "preview-mirror.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(mirror))
    repo.git("config", "remote.origin.pushurl", str(mirror))
    git_calls.clear()
    repo.stack("push")
    assert any(call[0] == "ls-remote" for call in git_calls)


@pytest.mark.parametrize("setting", ["pin", "opt-out", "preview"])
def test_push_can_avoid_default_branch_lookup(repo: Repo, git_calls: list[GitCall], setting: str) -> None:
    repo.make_stack()
    repo.stack("push")
    if setting == "pin":
        repo.git("config", "remote.origin.stackDefaultBranch", "main")
    elif setting == "opt-out":
        repo.git("config", "stack.protectDefaultBranch", "false")
    git_calls.clear()
    repo.stack("push", *(["--dry-run"] if setting == "preview" else []))
    assert not any(call[0] == "ls-remote" for call in git_calls)


def test_pinned_default_and_opt_out_preserve_stack_root_protection(repo: Repo) -> None:
    repo.git("push", "--quiet", "origin", "main:release")
    repo.git("fetch", "--quiet", "origin")
    repo.stack("create", "feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/release", "feature")
    repo.git("config", "remote.origin.stackDefaultBranch", "release")

    pinned = repo.stack("push", expect_success=False)
    assert "track origin's default branch" in pinned.stderr

    repo.git("config", "stack.protectDefaultBranch", "false")
    repo.stack("push")
    assert repo.remote_subject("release") == "feature"

    repo.git("branch", "--set-upstream-to=origin/main", "feature")
    root = repo.stack("push", expect_success=False)
    assert "stack root's remote branch" in root.stderr


@pytest.mark.parametrize("only_remote", [False, True])
@pytest.mark.parametrize("prs", [False, True])
def test_push_lists_pr_details_only_on_request(repo: Repo, gh: FakeGitHub, only_remote: bool, prs: bool) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    remote = ["--remote", "origin"] if only_remote else []
    flags = ["--prs"] if prs else []

    text = repo.stack("push", *remote, *flags).stdout
    assert ("github.com/acme/widgets/pull/" in text) == prs

    result = json.loads(repo.stack("push", *remote, *flags, "--json").stdout.splitlines()[-1])
    rows = result["stacks"]
    assert any(row["name"] == "pr3" for row in rows)
    assert any(row["pr"] is not None for row in rows) == prs


@pytest.mark.parametrize("command", [("sync",), ("pull",), ("clean", "--delete", "remote")])
@pytest.mark.parametrize("prs", [False, True])
def test_update_commands_list_pr_details_only_on_request(
    repo: Repo, gh: FakeGitHub, command: tuple[str, ...], prs: bool
) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    flags = ["--prs"] if prs else []

    text = repo.stack(*command, *flags).stdout
    assert ("github.com/acme/widgets/pull/" in text) == prs

    result = json.loads(repo.stack(*command, *flags, "--json").stdout.splitlines()[-1])
    assert any(row["pr"] is not None for row in result["stacks"]) == prs


@pytest.mark.parametrize("queued", [False, True])
def test_push_protects_ready_and_queued_prs_without_prs_flag(repo: Repo, gh: FakeGitHub, queued: bool) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    state = gh.load()
    state["prs"][-1].update(
        isDraft=False,
        isInMergeQueue=queued,
        reviewDecision="REVIEW_REQUIRED" if queued else "APPROVED",
        mergeStateStatus="BLOCKED" if queued else "CLEAN",
    )
    gh.save(state)
    repo.commit("c", "updated\n", "new change")
    blocked = repo.stack("push", expect_success=False)
    assert "#3" in blocked.stderr
    assert "--override" in blocked.stderr
    assert repo.remote_subject("pr3") != "new change"
    repo.stack("push", "--override")
    assert repo.remote_subject("pr3") == "new change"


def test_git_adapter_push_does_not_query_github(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.git("config", "stack.adapter", "git")
    gh.clear_calls()
    repo.stack("push")
    assert not gh.calls()


def test_plain_push_checks_prs_without_editing_them(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    before = gh.load()["prs"]
    gh.clear_calls()
    repo.commit("c", "more\n", "update work")
    repo.stack("push")
    assert gh.load()["prs"] == before
    assert gh.calls("api", "graphql")
    assert not gh.edited()


def test_push_lists_all_protected_prs_before_updating_refs(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    state = gh.load()
    for pr in state["prs"]:
        pr.update(isDraft=False, reviewDecision="APPROVED", mergeStateStatus="CLEAN")
    gh.save(state)
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "new parent\n", "updated first")
    repo.git("switch", "--quiet", "pr3")
    repo.commit("c", "new leaf\n", "updated third")
    result = repo.stack("push", expect_success=False)
    assert "#1" in result.stderr
    assert "#3" in result.stderr
    assert "--override" in result.stderr
    assert repo.remote_subject("pr1") != "updated first"
    assert repo.remote_subject("pr3") != "updated third"


def test_deep_stack_publishes_every_branch_with_one_atomic_push(
    repo: Repo, gh: FakeGitHub, git_calls: list[GitCall]
) -> None:
    chain = repo.make_chain(8)
    git_calls.clear()

    repo.stack("push", "--prs")

    assert {pr["headRefName"] for pr in gh.load()["prs"]} == set(chain)
    assert all(repo.git("rev-parse", b, cwd=repo.origin) == repo.git("rev-parse", b) for b in chain)
    pushes = publication_calls(git_calls)
    assert len(pushes) == 1
    assert "--dry-run" not in pushes[0]
    assert "--atomic" in pushes[0] and any(arg.startswith("--force-with-lease=") for arg in pushes[0])


def test_push_records_every_pulled_tip_in_one_write(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    batches: list[list[str]] = []
    write = GitClient._write_configs  # pyright: ignore[reportPrivateUsage]

    def recording(self: GitClient, changes: Sequence[ConfigSet | ConfigUnset]) -> None:
        batches.append([change.key for change in changes])
        write(self, changes)

    monkeypatch.setattr(GitClient, "_write_configs", recording)

    client.push()

    pulled = [batch for batch in batches if any(key.endswith(".stackPulled") for key in batch)]
    assert pulled == [
        [f"branch.{b}.{key}" for b in ("pr1", "pr2", "pr3") for key in ("stackPulled", "stackPulledUpstream")]
    ]
    assert all(repo.config(b, "stackPulled") == repo.git("rev-parse", b) for b in ("pr1", "pr2", "pr3"))


@pytest.mark.parametrize("prefix", [("config", "branch."), ("log", "--walk-reflogs"), ("rev-list", "--parents")])
def test_repush_skips_already_recorded_work(
    repo: Repo, client: StackClient, git_calls: list[GitCall], prefix: tuple[str, str]
) -> None:
    repo.make_stack()
    client.push()
    git_calls.clear()

    client.push()

    assert not any(len(call) >= 2 and call[0] == prefix[0] and call[1].startswith(prefix[1]) for call in git_calls)


def test_push_records_changed_tips_together(repo: Repo, client: StackClient, git_calls: list[GitCall]) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 advanced\n", "advance pr1")
    client.restack()
    git_calls.clear()

    client.push()

    assert not any(call[:2] in (["log", "--walk-reflogs"], ["rev-list", "--parents"]) for call in git_calls)
    publication = next(i for i, call in enumerate(git_calls) if call[0] == "push" and "--set-upstream" in call)
    # The refs are read once more, for all three, not for each as it is recorded.
    assert sum(call[:1] == ["for-each-ref"] for call in git_calls[publication + 1 :]) == 1
    for branch in ("pr1", "pr2", "pr3"):
        assert repo.config(branch, "stackPulled") == repo.git("rev-parse", f"refs/heads/{branch}")
        assert repo.config(branch, "stackPulledUpstream") == f"origin refs/heads/{branch}"


def test_push_records_remote_tip_if_a_hook_moves_the_local_branch(repo: Repo, client: StackClient) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    pushed = repo.git("rev-parse", "refs/heads/feature")
    tree = repo.git("rev-parse", f"{pushed}^{{tree}}")
    moved = repo.git("commit-tree", tree, "-p", pushed, "-m", "advanced by hook")
    repo.add_hook(repo.path, "pre-push", f"#!/bin/sh\ngit update-ref refs/heads/feature {moved}\n")

    client.push()

    assert repo.git("rev-parse", "refs/heads/feature") == moved
    assert repo.git("rev-parse", "refs/heads/feature", cwd=repo.origin) == pushed
    assert repo.config("feature", "stackPulled") == pushed


def test_push_does_not_record_a_tracking_ref_changed_after_publication(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    planned = repo.git("rev-parse", "feature")
    tree = repo.git("rev-parse", f"{planned}^{{tree}}")
    unseen = repo.git("commit-tree", tree, "-p", planned, "-m", "another writer's commit")
    push = client.git.push

    def publish_and_fetch(*args: Any, **kwargs: Any) -> bool:
        result = push(*args, **kwargs)
        if result:
            repo.git("push", "--quiet", str(repo.origin), f"{unseen}:refs/heads/feature")
            repo.git("fetch", "--quiet", "origin")
        return result

    monkeypatch.setattr(client.git, "push", publish_and_fetch)

    client.push()

    assert not repo.config_exists("feature", "stackPulled") or repo.config("feature", "stackPulled") != unseen
    with pytest.raises(StackError, match="has commits that feature doesn't"):
        client.push()


@pytest.mark.parametrize(
    "push_config",
    [
        "pushurls",
        "cleared pushurl",
        "custom executable",
        pytest.param(
            "trailing space", marks=pytest.mark.skipif(sys.platform == "win32", reason="Win32 trims the path")
        ),
    ],
)
def test_partial_push_reports_status_and_prints_a_leased_rollback(
    repo: Repo,
    client: StackClient,
    git_calls: list[GitCall],
    push_config: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    client.push()
    original = repo.git("rev-parse", "feature")
    name = f"{repo.origin.name} " if push_config == "trailing space" else "other-push.git"
    other = repo.origin.with_name(name)
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    divergent = repo.git("rev-parse", "main")
    repo.git("update-ref", "refs/heads/feature", divergent, cwd=other)
    if push_config != "cleared pushurl":
        repo.git("config", "--add", "remote.origin.pushurl", str(repo.origin))
        repo.git("config", "--add", "remote.origin.pushurl", str(other))
    else:
        repo.git("config", "--add", "remote.origin.url", str(other))
        repo.git("config", "--add", "remote.origin.pushurl", "")
    repo.commit("a", "local advance\n", "advance")

    program = real_git()
    if push_config == "custom executable":
        bin_dir = tmp_path / "alternate executable"
        bin_dir.mkdir()
        install_command(bin_dir, "fake-git", "tests.fake_git")
        program = str(bin_dir / ("fake-git.exe" if sys.platform == "win32" else "fake-git"))
        monkeypatch.setenv(GIT_VARIABLE, program)
        monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git-log.jsonl"))
        monkeypatch.setenv("REAL_GIT", real_git())
        client = StackClient(GitClient(repo.path, process_env=ProcessEnv()))

    git_calls.clear()
    with pytest.raises(StackError) as error:
        client.push()

    pushes = publication_calls(git_calls)
    assert len(pushes) == 1 and "--atomic" in pushes[0] and "--dry-run" not in pushes[0]
    published = repo.git("rev-parse", "feature")
    assert repo.git("rev-parse", "refs/heads/feature", cwd=repo.origin) == published
    assert repo.git("rev-parse", "refs/heads/feature", cwd=other) == divergent
    detail = str(error.value)
    assert "Push destination 1 updated refs/heads/feature" in detail
    assert "Push destination 2 rejected refs/heads/feature" in detail
    args = shlex.split(next(line for line in detail.splitlines() if " -c push.pushOption= push " in line))
    assert args[0] == pathlib.Path(program).as_posix()
    assert f"--force-with-lease=refs/heads/feature:{published}" in args
    assert f"{original}^{{commit}}:refs/heads/feature" in args

    # The command addresses just the successful destination and cannot undo a later update.
    repo.git("update-ref", "refs/heads/feature", divergent, cwd=repo.origin)
    with pytest.raises(pytest.fail.Exception, match="stale info"):
        repo.git(*args[1:])
    assert repo.git("rev-parse", "refs/heads/feature", cwd=repo.origin) == divergent
    repo.git("update-ref", "refs/heads/feature", published, cwd=repo.origin)

    repo.git("branch", original, published)
    repo.git(*args[1:])

    assert repo.git("rev-parse", "refs/heads/feature", cwd=repo.origin) == original
    assert repo.git("rev-parse", "refs/heads/feature", cwd=other) == divergent


@pytest.mark.parametrize(
    ("redacted_url", "configured_url"),
    [
        ("ssh://example.com/repo", "ssh://alice@example.com/repo"),
        ("example.com:project/repo", "alice@example.com:project/repo"),
        ("https://example.com/repo", "https://alice:token@example.com/repo"),
    ],
)
def test_partial_push_does_not_attribute_a_report_with_a_redacted_url_collision(
    redacted_url: str, configured_url: str
) -> None:
    ref = "refs/heads/feature"
    old, new = "a" * 40, "b" * 40
    refs = (PushRef(ref, ref, PushStatus.FAST_FORWARD, "", old, new),)
    independent = "ssh://example.com/independent"
    result = GitPushResult(
        1, "", "", (PushDestination(redacted_url, refs, True), PushDestination(independent, refs, True))
    )

    details, repairs = StackClient.describe_partial_push(
        result, (configured_url, redacted_url, independent), {redacted_url, independent}, {ref: (old, ref)}
    )

    assert details == [
        "Push destination 1 outcome uncertain",
        "Push destination 2 outcome uncertain",
        "Push destination 3 updated refs/heads/feature",
    ]
    assert repairs == []


def test_rollback_requires_a_slash_in_an_scp_destination() -> None:
    # A slashless destination can select a legacy remote of the same name.
    assert not repairable_url("example.com:repo")
    assert repairable_url("example.com:project/repo")


@pytest.mark.parametrize("fail_after_push", [False, True])
def test_partial_push_configuration_error_reports_retained_pr_retarget(
    repo: Repo, gh: FakeGitHub, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch, fail_after_push: bool
) -> None:
    repo.make_stack()
    repo.client.push()
    old = repo.git("rev-parse", "pr2")
    gh.add_pr(
        number=2,
        state="OPEN",
        headRefName="pr2",
        headRefOid=old,
        baseRefName="main",
        mergeCommit=None,
    )
    other = repo.tmp / "other.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    repo.git("update-ref", "refs/heads/pr2", repo.git("rev-parse", "main"), cwd=other)
    for destination in (repo.origin, other):
        repo.git("config", "--add", "remote.origin.pushurl", str(destination))
    repo.git("switch", "--quiet", "pr2")
    repo.commit("b", "local advance\n", "advance")
    repo.client.restack()
    addressable = GitClient.addressable_push_urls

    def read_config(self: GitClient, remote: str, urls: Iterable[str]) -> set[str]:
        if bool(publication_calls(git_calls)) == fail_after_push:
            raise StackError("Git config unavailable")
        return addressable(self, remote, urls)

    monkeypatch.setattr(GitClient, "addressable_push_urls", read_config)
    git_calls.clear()

    result = repo.stack("push", "--prs", expect_success=False)

    assert "#2's base was changed from main to pr1" in result.stderr
    assert "Git config unavailable" in result.stderr
    assert " -c push.pushOption= push " not in result.stderr
    assert len(publication_calls(git_calls)) == int(fail_after_push)
    assert gh.load()["prs"][0]["baseRefName"] == "pr1"
    if fail_after_push:
        assert "Push destination 1 updated refs/heads/pr2" in result.stderr
    else:
        assert "Nothing was pushed" in result.stderr


@pytest.mark.parametrize("remove_setting_in_hook", [False, True])
def test_partial_push_does_not_repair_with_a_different_receive_pack(
    repo: Repo, git_calls: list[GitCall], remove_setting_in_hook: bool
) -> None:
    repo.client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.client.push()
    other = repo.tmp / "other.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    repo.git("update-ref", "refs/heads/feature", repo.git("rev-parse", "main"), cwd=other)
    for destination in (repo.origin, other):
        repo.git("config", "--add", "remote.origin.pushurl", str(destination))
    repo.git("config", "remote.origin.receivepack", "git-receive-pack")
    if remove_setting_in_hook:
        repo.add_hook(repo.path, "pre-push", "#!/bin/sh\ngit config --unset remote.origin.receivepack || :\n")
    repo.commit("a", "local advance\n", "advance")
    git_calls.clear()

    result = repo.stack("push", expect_success=False)

    assert "Inspect each destination" in result.stderr
    assert " -c push.pushOption= push " not in result.stderr
    assert len(publication_calls(git_calls)) == 1
    assert "Push destination 1 updated refs/heads/feature" in result.stderr
    assert repo.remote_subject("feature") == "advance"


def test_partial_push_does_not_undo_an_up_to_date_destination(repo: Repo, git_calls: list[GitCall]) -> None:
    repo.client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.client.push()
    other = repo.tmp / "other.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    repo.git("update-ref", "refs/heads/feature", repo.git("rev-parse", "main"), cwd=other)
    for destination in (repo.origin, other):
        repo.git("config", "--add", "remote.origin.pushurl", str(destination))
    repo.commit("a", "local advance\n", "advance")
    # Publish the exact same value independently, leaving origin/feature stale.
    repo.git("push", str(repo.origin), "feature")
    git_calls.clear()

    result = repo.stack("push", expect_success=False)

    assert "Inspect each destination" in result.stderr
    assert "Push destination 1 up to date refs/heads/feature" in result.stderr
    assert " -c push.pushOption= push " not in result.stderr
    assert len(publication_calls(git_calls)) == 1
    assert repo.remote_subject("feature") == "advance"


def test_partial_push_reports_a_created_ref_without_guessing_a_rollback_lease(
    repo: Repo, git_calls: list[GitCall]
) -> None:
    repo.client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    other = repo.tmp / "other.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    repo.git("update-ref", "refs/heads/feature", repo.git("rev-parse", "main"), cwd=other)
    for destination in (repo.origin, other):
        repo.git("config", "--add", "remote.origin.pushurl", str(destination))
    git_calls.clear()

    result = repo.stack("push", expect_success=False)

    assert "Push destination 1 updated refs/heads/feature" in result.stderr
    assert "Push destination 2 rejected refs/heads/feature" in result.stderr
    assert " -c push.pushOption= push " not in result.stderr
    assert len(publication_calls(git_calls)) == 1
    assert repo.remote_subject("feature") == "feature"


@pytest.mark.parametrize("blocked_by", ["ambiguous report", "write protection"])
def test_partial_push_withholds_unsafe_repair_commands(
    repo: Repo, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch, blocked_by: str
) -> None:
    repo.client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.client.push()
    other = repo.tmp / "other.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    repo.git("update-ref", "refs/heads/feature", repo.git("rev-parse", "main"), cwd=other)
    for destination in (repo.origin, other):
        repo.git("config", "--add", "remote.origin.pushurl", str(destination))
    repo.commit("a", "local advance\n", "advance")
    report = GitClient.push_report
    protect = StackClient.protect_remote_heads

    def incomplete_report(git: GitClient, *args: Any, **kwargs: Any) -> GitPushResult:
        outcome = report(git, *args, **kwargs)
        return replace(outcome, destinations=outcome.destinations[:1])

    def protect_heads(client: StackClient, *args: Any, **kwargs: Any) -> None:
        if repo.remote_subject("feature") == "advance":
            raise StackError("PR entered the merge queue")
        protect(client, *args, **kwargs)

    if blocked_by == "ambiguous report":
        monkeypatch.setattr(GitClient, "push_report", incomplete_report)
    else:
        monkeypatch.setattr(StackClient, "protect_remote_heads", protect_heads)
    git_calls.clear()

    result = repo.stack("push", expect_success=False)

    assert "Inspect each destination" in result.stderr
    assert " -c push.pushOption= push " not in result.stderr
    assert ("PR entered the merge queue" in result.stderr) == (blocked_by == "write protection")
    assert "Push destination 1 updated refs/heads/feature" in result.stderr
    if blocked_by == "ambiguous report":
        assert "Push destination 2 outcome uncertain" in result.stderr
    assert len(publication_calls(git_calls)) == 1
    assert repo.remote_subject("feature") == "advance"


def test_successful_multi_destination_push_keeps_one_push_and_json_output(repo: Repo, git_calls: list[GitCall]) -> None:
    other = repo.tmp / "other.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(other))
    for destination in (repo.origin, other):
        repo.git("config", "--add", "remote.origin.pushurl", str(destination))
    repo.client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    git_calls.clear()

    result = repo.stack("push", "--json")

    assert json.loads(result.stdout.splitlines()[-1])["type"] == "result"
    assert len(publication_calls(git_calls)) == 1
    assert repo.git("config", "branch.feature.remote") == "origin"
    assert repo.git("rev-parse", "feature", cwd=other) == repo.git("rev-parse", "feature", cwd=repo.origin)


def test_push_reports_partial_success_when_a_second_attempt_fails(repo: Repo, client: StackClient) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    client.push()
    repo.git("config", "--add", "remote.origin.pushurl", str(repo.origin))
    repo.git("config", "--add", "remote.origin.pushurl", str(repo.origin))
    repo.commit("a", "local advance\n", "advance")
    tip = repo.git("rev-parse", "feature")
    repo.add_hook(repo.path, "pre-push", "#!/bin/sh\n[ ! -e .git/push-once ] || exit 1\n: > .git/push-once\n")

    with pytest.raises(StackError, match="Some destinations may have been updated"):
        client.push()

    assert repo.git("rev-parse", "refs/heads/feature", cwd=repo.origin) == tip


@pytest.mark.parametrize("push_config", ["pushurl", "pushInsteadOf", "multiple URLs", "second rewrite"])
def test_push_protects_the_default_branch_at_the_actual_push_destination(
    repo: Repo, client: StackClient, push_config: str
) -> None:
    repo.git("push", "--quiet", "origin", "main:release")
    other = repo.tmp / "push.git"
    repo.git("clone", "--quiet", "--bare", str(repo.origin), str(other))
    repo.git("symbolic-ref", "HEAD", "refs/heads/release", cwd=other)
    origin_url = repo.git("config", "--get", "remote.origin.url")
    other_url = other.as_posix()
    if push_config == "pushurl":
        repo.git("config", "remote.origin.pushurl", other_url)
    elif push_config in ("pushInsteadOf", "second rewrite"):
        repo.git("config", f"url.{other_url}.pushInsteadOf", origin_url)
        if push_config == "second rewrite":
            repo.git("config", f"url.{origin_url}.insteadOf", other_url)
    else:
        repo.git("config", "--add", "remote.origin.url", other_url)
    assert other_url in repo.git("remote", "get-url", "--push", "--all", "origin").splitlines()
    repo.git("fetch", "origin")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/release", "feature")
    before = repo.git("rev-parse", "refs/heads/release", cwd=other)

    result = repo.stack("push", expect_success=False)

    assert "rerun `git stack push --force`" in result.stderr
    assert repo.git("rev-parse", "refs/heads/release", cwd=other) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Win32 disallows newlines in paths")
def test_push_refuses_an_ambiguous_default_branch_probe(repo: Repo, client: StackClient) -> None:
    repo.git("push", "--quiet", "origin", "main:release")
    decoy = repo.tmp / "decoy.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(decoy))
    destination = repo.origin.with_name(f"{repo.origin.name}\n") / decoy.relative_to(decoy.anchor)
    destination.parent.mkdir(parents=True)
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(destination))
    repo.git("symbolic-ref", "HEAD", "refs/heads/release", cwd=destination)
    repo.git("config", "remote.origin.pushurl", str(destination))
    repo.git("fetch", "--quiet", "origin")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/release", "feature")
    before = repo.git("rev-parse", "refs/heads/release", cwd=destination)

    with pytest.raises(StackError, match="default branch isn't known"):
        client.push()

    assert repo.git("rev-parse", "refs/heads/release", cwd=destination) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Win32 disallows newlines in paths")
@pytest.mark.parametrize("multiple", [False, True])
def test_push_accepts_a_separate_unambiguous_destination(repo: Repo, client: StackClient, multiple: bool) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    client.push()
    fetch = repo.tmp / "fetch with a\nnewline.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(fetch))
    repo.git("config", "remote.origin.url", str(fetch))
    repo.git("config", "remote.origin.pushurl", str(repo.origin))
    if multiple:
        second = repo.tmp / "second.git"
        repo.git("clone", "--bare", "--quiet", str(repo.origin), str(second))
        repo.git("config", "--add", "remote.origin.pushurl", str(second))
    repo.commit("a", "local advance\n", "advance")

    client.push()

    assert repo.remote_subject("feature") == "advance"


@pytest.mark.parametrize(("advance", "git_budget"), [(True, 18), (False, 14)])
def test_push_prs_keeps_subprocess_work_bounded(
    repo: Repo, gh: FakeGitHub, git_calls: list[GitCall], advance: bool, git_budget: int
) -> None:
    repo.client.branch("lower")
    repo.commit("a", "lower\n", "first")
    repo.client.branch("upper")
    repo.commit("b", "upper\n", "second")
    repo.client.push()
    if advance:
        repo.git("switch", "--quiet", "lower")
        repo.commit("c", "lower advanced\n", "advance lower")
        repo.client.restack()
    # Other repositories' push rewrites should not add a remote probe here.
    repo.git("config", f"url.{repo.origin}.pushInsteadOf", "other-repositories:")
    gh.fail_opening("lower")
    gh.clear_calls()
    git_calls.clear()

    result = repo.stack("push", "--prs", expect_success=False)

    assert "opening a pull request for lower failed" in result.stderr
    assert repo.remote_subject("lower") == ("advance lower" if advance else "first")
    assert repo.remote_subject("upper") == "second"
    # The Git fixture counts each launched process, including the batch process once.
    assert len(git_calls) <= git_budget, git_calls
    gh_calls = gh.calls()
    # Changed remote refs need one batched live PR protection query.
    assert len(gh_calls) <= (3 if advance else 2), gh_calls


@pytest.mark.parametrize("command", ["push", "sync"])
def test_no_verify_skips_pre_push_hook(repo: Repo, client: StackClient, command: str) -> None:
    client.branch("feature")
    repo.commit("a", "first\n", "first")
    if command == "sync":
        client.push()
        repo.commit("a", "second\n", "second")
    repo.add_hook(repo.path, "pre-push", "#!/bin/sh\nexit 1\n")

    repo.stack(command, expect_success=False)
    repo.stack(command, "--no-verify")

    assert repo.remote_subject("feature") == ("second" if command == "sync" else "first")


def test_push_force_targets_the_configured_upstream_name(repo: Repo, client: StackClient) -> None:
    client.branch("local-feature")
    repo.commit("a", "local\n", "local")
    repo.git("push", "--quiet", "--set-upstream", "origin", "local-feature:remote-feature")
    repo.commit_on_forge("remote-feature", "b", "remote\n", "remote")
    repo.git("fetch", "--quiet")

    client.push(force=True)

    assert repo.git("show", "remote-feature:a", cwd=repo.origin) == "local"
    assert repo.git("rev-parse", "remote-feature", cwd=repo.origin) == repo.git("rev-parse", "local-feature")
    assert not repo.git("branch", "--list", "local-feature", cwd=repo.origin)
    assert repo.git("rev-parse", "--abbrev-ref", "local-feature@{upstream}") == "origin/remote-feature"


@pytest.mark.parametrize("options", [(), ("--override",)])
def test_push_refuses_to_drop_unpulled_commits(repo: Repo, client: StackClient, options: tuple[str, ...]) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")
    repo.git("fetch", "--quiet")

    result = repo.stack("push", *options, expect_success=False)

    assert "origin/pr1 has commits that pr1 doesn't" in result.stderr
    assert repo.remote_subject("pr1") == "collab"


def test_push_refuses_when_remote_moved_since_last_fetch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")

    with pytest.raises(StackError):
        client.push()

    assert repo.remote_subject("pr1") == "collab"


def test_push_pushes_no_branch_if_one_cant_be_pushed(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr3")
    repo.commit("c", "pr3 again\n", "pr3 c2")

    with pytest.raises(StackError, match="nothing was pushed"):
        client.push()

    assert repo.remote_subject("pr1") == "collab"
    assert repo.remote_subject("pr3") == "pr3 c1"


def test_push_force_drops_unpulled_commits(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")
    repo.git("fetch", "--quiet")

    client.push(force=True)

    assert repo.remote_subject("pr1") == "pr1 c3"


def test_push_force_refuses_when_remote_moved_since_last_fetch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")

    with pytest.raises(StackError):
        client.push(force=True)

    assert repo.remote_subject("pr1") == "collab"


def edit_near_on_main_then_rebase_on_forge(repo: Repo, client: StackClient) -> str:
    """Stack pr1 on main, editing a line of a file near one main then edits on
    the remote, so the commit rebased there differs from pr1's in more than
    its line numbers. Push pr1, then rebase it on the remote. Returns the
    rebased tip."""
    repo.write("d", "".join(f"line {n}\n" for n in range(1, 8)))
    repo.git("add", "d")
    repo.git("commit", "--quiet", "-m", "add d")
    repo.git("push", "--quiet")
    client.branch("pr1")
    repo.commit("d", (repo.path / "d").read_text().replace("line 5", "pr1"), "pr1 c1")
    client.push()
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "main", cwd=repo.forge)
    repo.git("pull", "--quiet", cwd=repo.forge)
    repo.commit_on_forge("main", "d", (repo.forge / "d").read_text().replace("line 2", "main"), "main c1")
    repo.rebase_stack_on_forge("pr1")
    return repo.git("rev-parse", "pr1", cwd=repo.origin)


def test_push_takes_a_rebase_from_the_remote(repo: Repo, client: StackClient) -> None:
    rebased = edit_near_on_main_then_rebase_on_forge(repo, client)

    client.push()

    assert repo.git("rev-parse", "pr1") == rebased == repo.git("rev-parse", "pr1", cwd=repo.origin)
    assert repo.config("pr1", "stackBase") == repo.git("rev-parse", "origin/main")


def test_push_classifies_and_reads_its_upstream_rebases_in_one_execution(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    edit_near_on_main_then_rebase_on_forge(repo, client)
    repo.git("fetch", "--quiet")
    git = client.git
    executions = 0

    def command(plan: Plan) -> tuple[list[str], UpstreamRebaseChecks | None]:
        stacks = client.stacks()
        # From here, each time the command's code would execute its plan: a round of the one execution.
        execute = plan.execute

        def count(*, dry_run: bool = False) -> None:
            nonlocal executions
            executions += 1
            execute(dry_run=dry_run)

        monkeypatch.setattr(plan, "execute", count)
        return git.run_step(client.push_classification(["pr1"], stacks, GitAdapter(client), "origin", force=False))

    with git.snapshot():
        remaining, checks = git.run_command(command)

    assert remaining == ["pr1"]
    # The merge state, the histories, and the replay they lead to.
    assert checks is not None and list(checks.replays.values()) == [True]
    assert executions == 1


def test_push_prefetch_uses_the_newer_local_parent_when_the_remote_parent_is_behind(
    repo: Repo, client: StackClient
) -> None:
    client.branch("topic")
    repo.commit("a", "topic\n", "topic work")
    client.push()
    old_tip = repo.git("rev-parse", "topic")
    old_base = repo.git("rev-parse", "origin/main")
    repo.git("switch", "main")
    repo.commit("b", "new trunk work\n", "move local trunk")
    new_base = repo.git("rev-parse", "main")
    repo.git("switch", "--detach", "main")
    repo.git("cherry-pick", old_tip)
    new_tip = repo.git("rev-parse", "HEAD")
    repo.git("push", "--force-with-lease", "origin", "HEAD:refs/heads/topic")
    repo.git("switch", "topic")

    with client.git.snapshot():
        checks = client.upstream_rebase_checks(["topic"], client.stacks(), "origin")

    local = Revisions(old_tip, exclude=old_base)
    upstream = Revisions(new_tip, exclude=new_base)
    assert set(checks.histories) == {local, upstream}
    assert checks.replays == {(local, upstream): True}
    client.push()
    assert repo.git("rev-parse", "topic") == new_tip
    assert repo.config("topic", "stackBase") == new_base


@pytest.mark.parametrize("attribute_source", ["environment", "config"])
def test_push_rechecks_replay_attributes_after_moving_their_source(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch, attribute_source: str
) -> None:
    lines = "".join(f"line {n}\n" for n in range(1, 13))
    repo.write("d", lines)
    repo.git("add", "d")
    repo.git("commit", "--quiet", "-m", "add d")
    repo.git("push", "--quiet")
    client.branch("lower")
    repo.commit("a", "lower\n", "lower work")
    client.branch("upper")
    repo.commit("d", lines.replace("line 12", "upper"), "upper work")
    local_upper = repo.git("rev-parse", "upper")
    client.push()
    repo.commit_on_forge("main", ".gitattributes", "d -merge\n", "disable text merge")
    repo.commit_on_forge("main", "d", lines.replace("line 1\n", "main\n"), "main work")
    # The forge enables text merging even after rebasing onto the new main.
    (repo.forge / ".git" / "info" / "attributes").write_text("d merge\n", encoding="utf-8")
    repo.rebase_stack_on_forge("lower", "upper")

    with monkeypatch.context() as probe:
        config = ()
        if attribute_source == "environment":
            probe.setenv("GIT_ATTR_SOURCE", "refs/remotes/origin/lower")
        else:
            config = ("-c", "attr.tree=refs/remotes/origin/lower")
        if repo.git(*config, "check-attr", "merge", "--", "d") != "d: merge: unset":
            pytest.skip("Git does not support the configured attribute source")

    if attribute_source == "environment":
        monkeypatch.setenv("GIT_ATTR_SOURCE", "refs/heads/lower")
    else:
        repo.git("config", "attr.tree", "refs/heads/lower")

    with pytest.raises(StackError, match="conflict|different changes"):
        client.push()

    assert repo.git("rev-parse", "lower") == repo.git("rev-parse", "origin/lower")
    assert repo.git("rev-parse", "upper") == local_upper


def test_push_rejects_a_remote_rebase_with_matching_identities_but_different_changes(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    edit_near_on_main_then_rebase_on_forge(repo, client)
    local_tip = repo.git("rev-parse", "pr1")
    (repo.forge / "d").write_text("different changes\n", encoding="utf-8")
    repo.git("add", "d", cwd=repo.forge)
    repo.git("commit", "--quiet", "--amend", "--no-edit", cwd=repo.forge)
    repo.git("push", "--quiet", "--force-with-lease", "origin", "pr1", cwd=repo.forge)
    repo.git("fetch", "--quiet")
    git_calls.clear()

    with pytest.raises(StackError, match="but different changes"):
        client.push()

    assert not publication_calls(git_calls)
    assert repo.git("rev-parse", "pr1") == local_tip


def test_upstream_rebase_must_change_the_same_occurrence(repo: Repo, client: StackClient) -> None:
    repo.write("d", "old\nseparator\nold\n")
    repo.git("add", "d")
    repo.git("commit", "--quiet", "-m", "add d")
    base = repo.git("rev-parse", "HEAD")
    client.branch("pr1")
    repo.commit("d", "new\nseparator\nold\n", "edit")
    local = repo.git("rev-parse", "HEAD")
    repo.commit("d", "old\nseparator\nnew\n", "temporary")
    repo.git("reset", "--soft", "HEAD~")
    repo.git("commit", "--quiet", "--amend", "--no-edit")
    remote = repo.git("rev-parse", "HEAD")

    assert not client.git.is_rebased_copy(base, local, base, remote)


def test_upstream_rebase_must_preserve_commit_order(repo: Repo, client: StackClient) -> None:
    base = repo.git("rev-parse", "HEAD")
    client.branch("pr1")
    repo.commit("a", "first\n", "first")
    first = repo.git("rev-parse", "HEAD")
    repo.commit("b", "second\n", "second")
    second = repo.git("rev-parse", "HEAD")
    repo.git("switch", "--quiet", "--detach", base)
    repo.git("cherry-pick", "--quiet", second)
    repo.git("cherry-pick", "--quiet", first)
    reordered = repo.git("rev-parse", "HEAD")

    assert not client.git.is_rebased_copy(base, second, base, reordered)


def test_push_doesnt_take_a_rebase_over_local_commits(repo: Repo, client: StackClient) -> None:
    rebased = edit_near_on_main_then_rebase_on_forge(repo, client)
    repo.commit("a", "pr1 again\n", "pr1 c2")

    with pytest.raises(StackError, match="origin/pr1 has commits that pr1 doesn't"):
        client.push()

    assert repo.git("rev-parse", "pr1", cwd=repo.origin) == rebased


def test_push_force_pushes_over_a_rebase_on_the_remote(repo: Repo, client: StackClient) -> None:
    edit_near_on_main_then_rebase_on_forge(repo, client)
    local = repo.git("rev-parse", "pr1")

    client.push(force=True)

    assert repo.git("rev-parse", "pr1", cwd=repo.origin) == local


@pytest.mark.parametrize("force", [False, True])
def test_push_refuses_to_overwrite_someone_elses_branch_of_the_same_name(
    repo: Repo, client: StackClient, force: bool
) -> None:
    client.branch("fix")
    repo.commit("a", "mine\n", "mine")
    repo.push_someone_elses_branch("fix")

    with pytest.raises(StackError, match="origin/fix exists but isn't fix's upstream"):
        client.push(force=force)

    assert repo.remote_subject("fix") == "theirs"


@pytest.mark.parametrize("force", [False, True])
def test_push_refuses_an_upstream_that_isnt_a_branch(repo: Repo, client: StackClient, force: bool) -> None:
    client.branch("feature")
    repo.commit("a", "mine\n", "mine")
    repo.push_someone_elses_branch("feature")
    # Names origin, but git resolves no upstream from a merge ref that isn't a
    # branch, so origin/feature isn't feature's.
    repo.git("config", "branch.feature.remote", "origin")
    repo.git("config", "branch.feature.merge", "refs/tags/unrelated")

    result = repo.stack("push", *(["--force"] if force else []), expect_success=False)

    assert "feature's upstream on origin isn't a branch" in result.stderr
    assert repo.remote_subject("feature") == "theirs"


def test_push_refuses_outside_a_stack(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")

    with pytest.raises(StackError, match="main isn't in a stack"):
        client.push()

    assert repo.git("branch", "--list", cwd=repo.origin) == "* main"


def test_push_refuses_untracked_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()

    with pytest.raises(StackError, match="main isn't in a stack"):
        client.push(["main"])


def test_push_skips_branch_merged_locally(repo: Repo, client: StackClient, emitted: list[events.Event]) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--squash", "pr1")
    repo.git("commit", "--quiet", "-m", "pr1 (squashed)")
    repo.git("switch", "--quiet", "pr2")

    client.push()

    assert events.SkippedMerged("pr1", "main") in emitted
    assert repo.git("branch", "--list", "--format=%(refname:short)", cwd=repo.origin) == "main\npr2\npr3"


def test_push_refuses_to_recreate_deleted_remote_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("fetch", "--quiet", "--prune")
    repo.git("switch", "--quiet", "pr2")
    repo.commit("b", "pr2 again\n", "pr2 c2")

    with pytest.raises(StackError, match="pr1's remote branch was deleted"):
        client.push()

    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""
    assert repo.remote_subject("pr2") == "pr2 c1"


def test_push_pushes_every_branch_in_stack(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr2")

    client.push()

    for branch in ("pr1", "pr2", "pr3"):
        assert repo.git("rev-parse", f"origin/{branch}") == repo.git("rev-parse", branch)
        assert repo.git("rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}") == f"origin/{branch}"


def test_push_named_branch_pushes_its_stack(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")

    client.push(["pr2"])

    for branch in ("pr1", "pr2", "pr3"):
        assert repo.git("rev-parse", f"origin/{branch}") == repo.git("rev-parse", branch)
    assert repo.git("branch", "--show-current") == "main"


def test_push_skips_reverted_branch_and_its_children(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.revert_on_forge("HEAD")
    repo.git("switch", "--quiet", "main")
    repo.git("pull", "--quiet")
    repo.git("switch", "--quiet", "pr2")
    repo.commit("b", "pr2 again\n", "pr2 c2")

    assert client.push().pushed == []
    assert events.Reverted("pr1", "main", (repo.git("rev-parse", "main"),), ("pr2",)) in emitted
    assert events.ParentSkipped("pr2", "pr1") in emitted
    assert repo.remote_subject("pr2") == "pr2 c1"


@pytest.mark.parametrize("command", ["push", "sync"])
@pytest.mark.parametrize(
    ("queued", "options", "error"),
    [
        (True, (), "merge queue"),
        (True, ("--force",), None),
        (False, (), "ready to merge"),
        (False, ("--override",), None),
    ],
)
def test_pr_protection_on_head_updates(
    repo: Repo, gh: FakeGitHub, command: str, queued: bool, options: tuple[str, ...], error: str | None
) -> None:
    repo.make_stack()
    repo.stack("push")
    gh.add_pr(
        number=3,
        state="OPEN",
        headRefName="pr3",
        baseRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr3"),
        mergeCommit=None,
        reviewDecision="APPROVED",
        mergeStateStatus="BLOCKED" if queued else "HAS_HOOKS",
        isInMergeQueue=queued,
    )
    repo.commit("c", "update\n", "advance pr3")

    result = repo.stack(command, *options, expect_success=error is None)

    if error:
        assert error in result.stderr
        assert "#3" in result.stderr
    assert repo.remote_subject("pr3") == ("pr3 c1" if error else "advance pr3")


@pytest.mark.parametrize(
    ("queued", "merge_status", "reason"), [(False, "CLEAN", "ready to merge"), (True, "BLOCKED", "merge queue")]
)
def test_protected_prs_keeps_ready_or_queued_pr_targeting_main(
    repo: Repo, gh: FakeGitHub, queued: bool, merge_status: str, reason: str
) -> None:
    repo.make_stack()
    repo.stack("push")
    gh.add_pr(
        number=2,
        state="OPEN",
        headRefName="pr2",
        baseRefName="main",
        headRefOid=repo.git("rev-parse", "pr2"),
        mergeCommit=None,
        reviewDecision="APPROVED",
        mergeStateStatus=merge_status,
        isInMergeQueue=queued,
        body="",
    )

    result = repo.stack("prs", expect_success=False)

    assert "#2" in result.stderr
    assert reason in result.stderr
    assert [pr["number"] for pr in gh.load()["prs"]] == [2]
    assert not gh.edited()


def test_protected_push_only_checks_prs_whose_heads_would_change(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push")
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="pr1",
        baseRefName="main",
        mergeCommit=None,
        headRefOid=repo.git("rev-parse", "pr1"),
        isInMergeQueue=True,
    )
    repo.commit("c", "updated\n", "advance pr3")

    repo.stack("push")

    assert repo.remote_subject("pr3") == "advance pr3"
    assert repo.remote_subject("pr1") == "pr1 c2"


@pytest.mark.parametrize("failed", [False, True])
def test_push_batches_retargets_to_published_bases(repo: Repo, gh: FakeGitHub, failed: bool) -> None:
    repo.make_stack()
    repo.stack("push")
    for number in (2, 3):
        gh.add_pr(
            number=number,
            state="OPEN",
            headRefName=f"pr{number}",
            baseRefName="main",
            headRefOid=repo.git("rev-parse", f"refs/heads/pr{number}"),
            mergeCommit=None,
            reviewDecision="APPROVED",
            mergeStateStatus="BLOCKED",
        )
    if failed:
        gh.fail_editing(2)
    repo.commit("c", "advance\n", "advance pr3")

    result = repo.stack("push", "--prs", expect_success=not failed)

    assert [pr["baseRefName"] for pr in gh.load()["prs"][:2]] == ["main" if failed else "pr1", "pr2"]
    assert repo.remote_subject("pr3") == ("pr3 c1" if failed else "advance pr3")
    if failed:
        assert "couldn't retarget #2" in result.stderr
        assert "#3's base was changed from main to pr2" in result.stderr


@pytest.mark.parametrize("queued", [False, True], ids=["partial-failure", "live-protection"])
def test_push_batches_retargets_after_publishing_their_new_bases(
    repo: Repo,
    client: StackClient,
    gh: FakeGitHub,
    emitted: list[events.Event],
    monkeypatch: pytest.MonkeyPatch,
    queued: bool,
) -> None:
    work_branches = ["work-1", "work-2"]
    for number, branch in enumerate(work_branches, start=1):
        repo.git("switch", "--quiet", "main")
        client.branch(f"base-{number}")
        repo.commit("a", f"base {number}\n", f"base {number}")
        client.branch(branch)
        repo.commit("b", f"work {number}\n", f"work {number}")
        # The existing PR was opened on main before its new parent was published.
        repo.git("push", "--quiet", "--set-upstream", "origin", f"refs/heads/{branch}")
        gh.add_pr(
            number=number,
            state="OPEN",
            headRefName=branch,
            baseRefName="main",
            headRefOid=repo.git("rev-parse", f"refs/heads/{branch}"),
            mergeCommit=None,
        )

    push = client.git.push

    def publish(*args: Any, **kwargs: Any) -> bool:
        assert not gh.edited()
        assert not gh.mutations()
        succeeded = push(*args, **kwargs)
        if succeeded and queued:
            state = gh.load()
            state["prs"][1]["isInMergeQueue"] = True
            gh.save(state)
        return succeeded

    monkeypatch.setattr(client.git, "push", publish)
    if not queued:
        gh.fail_editing(1)

    with pytest.raises(StackError, match="pushed, but updating pull requests failed") as error:
        client.push(work_branches, prs=True)

    assert [repo.remote_subject(f"base-{i}") for i in (1, 2)] == ["base 1", "base 2"]
    batches = gh.mutations()
    retargeted = [event for event in emitted if isinstance(event, events.PullRequestRetargeted)]
    bases = [pr["baseRefName"] for pr in gh.load()["prs"]]
    if queued:
        assert "PR #2" in str(error.value) and "merge queue" in str(error.value)
        assert batches == []
        assert retargeted == []
        assert bases == ["main", "main"]
    else:
        assert "couldn't retarget #1" in str(error.value)
        assert len(batches) == 1
        assert retargeted == [events.PullRequestRetargeted("work-2", 2, "base-2")]
        assert bases == ["main", "base-2"]


@pytest.mark.parametrize(
    ("decision", "merge_state", "draft", "allowed"),
    [
        (None, "CLEAN", False, False),
        ("APPROVED", "CLEAN", True, True),
        ("APPROVED", "DIRTY", False, True),
        ("APPROVED", "BLOCKED", False, True),
        ("APPROVED", "UNSTABLE", False, True),
        ("APPROVED", "UNKNOWN", False, True),
        ("REVIEW_REQUIRED", "CLEAN", False, True),
        ("CHANGES_REQUESTED", "CLEAN", False, True),
    ],
)
@pytest.mark.parametrize("command", ["push", "sync"])
def test_publication_protects_merge_ready_prs(
    repo: Repo, gh: FakeGitHub, decision: str | None, merge_state: str, draft: bool, allowed: bool, command: str
) -> None:
    repo.make_stack()
    repo.stack("push")
    gh.add_pr(
        number=3,
        state="OPEN",
        headRefName="pr3",
        baseRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr3"),
        mergeCommit=None,
        isDraft=draft,
        reviewDecision=decision,
        mergeStateStatus=merge_state,
        latestOpinionatedReviews=[] if decision is None else ["APPROVED"],
    )
    repo.commit("c", "update\n", "advance pr3")

    result = repo.stack(command, expect_success=allowed)

    if not allowed:
        assert "PR #3: it is ready to merge" in result.stderr
    assert repo.remote_subject("pr3") == ("advance pr3" if allowed else "pr3 c1")


def test_protected_prs_leaves_queued_description_alone(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push", "--prs")
    state = gh.load()
    state["prs"][0].update(isInMergeQueue=True, body="")
    gh.save(state)

    result = repo.stack("prs", expect_success=False)

    assert "merge queue" in result.stderr
    assert gh.load()["prs"][0]["body"] == ""


@pytest.mark.parametrize("merge_state", ["CLEAN", "DIRTY"])
def test_push_checks_merge_readiness_on_a_changed_base(repo: Repo, gh: FakeGitHub, merge_state: str) -> None:
    repo.client.branch("base")
    repo.commit("a", "base contribution\n", "publish base")
    repo.stack("push")
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="unselected",
        baseRefName="base",
        headRefOid=repo.git("rev-parse", "base"),
        mergeCommit=None,
        reviewDecision="APPROVED",
        mergeStateStatus=merge_state,
    )
    repo.commit("a", "base rewritten\n", "update base")

    ready = merge_state == "CLEAN"
    result = repo.stack("push", expect_success=not ready)

    if ready:
        assert "the base of PR #7: it is ready to merge" in result.stderr
    assert repo.remote_subject("base") == ("publish base" if ready else "update base")


def test_fork_pr_requires_consent_scoped_to_its_base_repo(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push")
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr3",
        baseRefName="main",
        headRefOid=repo.git("rev-parse", "pr3"),
        mergeCommit=None,
        isCrossRepository=True,
        headRepository="acme/widgets",
        baseRepository="upstream/widgets",
        isInMergeQueue=True,
    )
    repo.commit("c", "advance\n", "update fork")
    result = repo.stack("push", expect_success=False)

    assert "upstream/widgets#7" in result.stderr
    assert repo.remote_subject("pr3") == "pr3 c1"

    repo.stack("push", "--force")

    assert repo.remote_subject("pr3") == "update fork"


@pytest.mark.parametrize("command", ["push", "sync"])
def test_queue_protection_follows_ref_pagination(repo: Repo, gh: FakeGitHub, command: str) -> None:
    repo.make_stack()
    repo.stack("push")
    for number in range(1, 12):
        gh.add_pr(
            number=number,
            state="OPEN",
            headRefName="pr3",
            baseRefName="main",
            headRefOid=repo.git("rev-parse", "pr3"),
            mergeCommit=None,
            isInMergeQueue=number == 1,
        )
    repo.commit("c", "advance\n", "update pr3")

    result = repo.stack(command, expect_success=False)

    assert "PR #1: it is in the merge queue" in result.stderr
    assert repo.remote_subject("pr3") == "pr3 c1"


@pytest.mark.parametrize("command", ["clean", "sync"])
@pytest.mark.parametrize("queued", [False, True])
def test_remote_deletions_require_override_for_protected_prs(
    repo: Repo, gh: FakeGitHub, command: str, queued: bool
) -> None:
    repo.make_stack()
    repo.stack("push")
    repo.merge_on_forge("pr1", delete_branch=False)
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="unselected",
        baseRefName="pr1",
        headRefOid=repo.git("rev-parse", "pr1"),
        mergeCommit=None,
        isInMergeQueue=queued,
        reviewDecision="REVIEW_REQUIRED",
        latestOpinionatedReviews=["APPROVED"],
    )

    result = repo.stack(command, "--prs", "-d", "remote", expect_success=False)

    reason = "in the merge queue" if queued else "approved"
    assert f"the base of PR #7: it is {reason}" in result.stderr
    assert "--override" in result.stderr
    assert repo.remote_subject("pr1") == "pr1 c2"
    repo.stack(command, "--prs", "-d", "remote", "--override")
    assert not repo.git("branch", "--list", "pr1", cwd=repo.origin)


def test_push_does_not_check_a_github_fetch_repository_that_isnt_pushed(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push")
    gh.add_pr(
        number=3,
        state="OPEN",
        headRefName="pr3",
        baseRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr3"),
        mergeCommit=None,
        isInMergeQueue=True,
    )
    mirror = repo.tmp / "mirror.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(mirror))
    repo.git("config", "remote.origin.pushurl", str(mirror))
    repo.commit("c", "advance\n", "update mirror")

    repo.stack("push")

    assert repo.git("log", "-1", "--format=%s", "pr3", cwd=mirror) == "update mirror"
    assert repo.remote_subject("pr3") == "pr3 c1"


def test_bare_pr_consent_cannot_authorize_a_different_push_repository(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.stack("push")
    mirror = repo.tmp / "mirror.git"
    repo.git("clone", "--bare", "--quiet", str(repo.origin), str(mirror))
    url = "https://github.com/acme/mirror.git"
    repo.git("config", f"url.{mirror}.insteadOf", url)
    repo.git("config", "remote.origin.pushurl", url)
    gh.add_pr(
        number=3,
        state="OPEN",
        headRefName="pr3",
        baseRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr3"),
        mergeCommit=None,
        baseRepository="acme/mirror",
        reviewDecision="APPROVED",
        mergeStateStatus="CLEAN",
    )
    repo.commit("c", "advance\n", "update mirror")

    rejected = repo.stack("push", expect_success=False)
    assert "acme/mirror#3" in rejected.stderr
    assert repo.git("log", "-1", "--format=%s", "pr3", cwd=mirror) == "pr3 c1"

    repo.stack("push", "--force")

    assert repo.git("log", "-1", "--format=%s", "pr3", cwd=mirror) == "update mirror"
    assert repo.remote_subject("pr3") == "pr3 c1"


def test_nine_changed_refs_fit_one_protection_query(repo: Repo, gh: FakeGitHub) -> None:
    branches = repo.make_chain(9)
    repo.stack("push")
    for branch in branches:
        repo.git("switch", "--quiet", branch)
        repo.commit(f"{branch}.txt", "updated\n", "update branch")
    gh.clear_calls()

    repo.stack("push")

    checks = [call for call in gh.calls("api", "graphql") if any("associatedPullRequests" in arg for arg in call)]
    assert len(checks) == 1
    # Each branch's head ref and its name as a base.
    refs = [arg.partition("=")[2] for arg in checks[0] if re.fullmatch(r"q\d+=.*", arg)]
    assert sorted(refs) == sorted([*branches, *(f"refs/heads/{branch}" for branch in branches)])
    assert all(repo.remote_subject(branch) == "update branch" for branch in branches)


def hook(repo: Repo, script: str) -> None:
    repo.add_hook(repo.path, "pre-push", f"#!/bin/sh\n{script}\n")


def test_push_shows_what_the_pre_push_hook_prints_but_not_gits_machine_report(repo: Repo) -> None:
    repo.make_stack()
    hook(repo, "echo HOOK-STDOUT; echo HOOK-STDERR >&2")

    result = repo.stack("push")

    assert "HOOK-STDOUT" in result.stdout
    assert "HOOK-STDERR" in result.stderr
    assert "\t" not in result.stdout
    assert "Done" not in result.stdout.splitlines()
    assert "To " not in result.stdout


def test_push_keeps_hook_output_that_looks_like_gits_report(repo: Repo) -> None:
    repo.make_stack()
    url = repo.origin.as_posix()
    hook(repo, f"printf 'Done\\nTo {url}\\nDone\\n \\tindented\\n'")

    result = repo.stack("push")

    assert result.stdout.startswith(f"Done\nTo {url}\nDone\n \tindented\n")
    assert "refs/heads" not in result.stdout


def test_push_hides_gits_report_after_hook_output_with_no_final_newline(repo: Repo) -> None:
    repo.make_stack()
    hook(repo, "printf 'no newline'")

    result = repo.stack("push")

    assert result.stdout.startswith("no newline")
    assert "To " not in result.stdout
    assert "refs/heads" not in result.stdout


def test_push_to_two_urls_shows_the_hooks_output_once_each_and_no_report(repo: Repo, tmp_path: pathlib.Path) -> None:
    repo.make_stack()
    second = tmp_path / "second.git"
    repo.git("init", "--bare", "--quiet", str(second))
    repo.git("config", "remote.origin.pushurl", str(repo.origin))
    repo.git("config", "--add", "remote.origin.pushurl", str(second))
    hook(repo, 'echo "hook for $2"; case "$2" in *second.git) echo REFUSED >&2; exit 1;; esac')

    result = repo.stack("push", expect_success=False)

    assert result.stdout.count(f"hook for {repo.origin}") == 1
    assert result.stdout.count("hook for ") == 2
    assert "refs/heads" not in result.stdout
    assert "REFUSED" in result.stderr


@pytest.mark.parametrize("json_mode", [False, True])
def test_push_shows_a_failing_hooks_output(repo: Repo, json_mode: bool) -> None:
    repo.make_stack()
    hook(repo, "echo HOOK-STDOUT; echo REFUSED-BY-HOOK >&2; exit 1")

    result = repo.stack("push", *(["--json"] if json_mode else []), expect_success=False)

    assert "REFUSED-BY-HOOK" in result.stderr
    assert (result.stderr if json_mode else result.stdout).count("HOOK-STDOUT") == 1


def test_push_rejected_by_a_stale_lease_shows_the_hooks_output_once_and_names_the_ref(repo: Repo) -> None:
    repo.make_stack()
    repo.stack("push")
    repo.commit_on_forge("pr3", "d", "theirs\n", "theirs")
    repo.commit("c", "mine\n", "mine")
    hook(repo, "echo HOOK-STDOUT")

    result = repo.stack("push", expect_success=False)

    assert result.stdout.count("HOOK-STDOUT") == 1
    assert "refs/heads" not in result.stdout
    assert "pr3 -> pr3 (stale info)" in result.stderr


def test_push_executes_its_plan_once(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Phase D (docs/plan-port.md): push executes its plan once.
    repo.make_stack()
    client.push(prs=True)
    repo.git("switch", "--quiet", "pr2")
    repo.git("commit", "--quiet", "--amend", "-m", "pr2 amended")
    client.restack()
    executions = 0
    # An error boundary's body is a plan of its own, run within the execution around it, in its thread.
    depth = threading.local()
    execute = Plan.execute

    def count(plan: Plan, *, dry_run: bool = False) -> None:
        nonlocal executions
        executions += not dry_run and not getattr(depth, "value", 0)
        depth.value = getattr(depth, "value", 0) + 1
        try:
            execute(plan, dry_run=dry_run)
        finally:
            depth.value -= 1

    monkeypatch.setattr(Plan, "execute", count)

    client.push(prs=True)

    assert repo.remote_subject("pr2") == "pr2 amended"
    assert executions == 1


def test_push_records_a_restack_finished_by_hand_before_pushing(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr1")
    repo.commit("b", "pr1 change\n", "pr1 touches b")
    with pytest.raises(StackError, match="restacking pr2 stopped on a conflict"):
        client.restack()
    repo.write("b", "resolved\n")
    repo.git("add", "b")
    repo.git("rebase", "--continue")
    # Recorded by the next command, push here (see settle).
    assert repo.git("config", "branch.pr2.stackBase") != repo.git("rev-parse", "pr1")

    pushed = client.push()

    assert pushed.pushed == ["pr1", "pr2", "pr3"]
    assert repo.git("config", "branch.pr2.stackBase") == repo.git("rev-parse", "pr1")
    assert repo.git("rev-parse", "origin/pr2") == repo.git("rev-parse", "pr2")
