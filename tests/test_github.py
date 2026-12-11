"""The GitHub adapter, with tests/fake_gh.py standing in for gh."""

import pathlib
import re
import subprocess
from typing import Any

import pytest
from git_client.plan import ErrorBoundary, Fetch, Plan

from git_stack import events
from git_stack.adapters import github
from git_stack.adapters.git import PullRequestLink, PullRequestState
from git_stack.adapters.github import PullRequest, github_repo
from git_stack.errors import StackError
from git_stack.git import GitClient
from git_stack.git_command import ProcessEnv
from git_stack.stack import BranchStatus, StackClient
from tests import fake_gh
from tests.git_support import GitCall, real_git
from tests.helpers import FakeGitHub, Repo, install_command


def test_github_repo_needs_no_git_process_for_a_configured_url(
    repo: Repo, gh: FakeGitHub, git_calls: list[GitCall]
) -> None:
    assert github_repo(GitClient(repo.path, process_env=ProcessEnv()), "origin") == ("github.com", "acme", "widgets")
    assert git_calls == []


def test_pull_request_fields_batch_through_plan(repo: Repo, gh: FakeGitHub) -> None:
    adapter = github.GitHubAdapter(repo.client, "origin", "github.com", "acme", "widgets", fetch=False)
    numbers = range(1, 22)
    for number in numbers:
        gh.add_pr(number=number, state="OPEN")

    assert adapter.pull_request_fields(numbers, "number state") == {
        number: {"number": number, "state": "OPEN"} for number in numbers
    }
    requests = gh.calls("api", "graphql")
    assert len(requests) == 2
    assert [
        next(arg for arg in call if arg.startswith("query=")).count("pullRequest(number:") for call in requests
    ] == [
        20,
        1,
    ]
    assert all("--input" in call for call in requests)


@pytest.mark.parametrize("endpoint", ["direct", "rewritten", "pushurl", "push-rewritten", "multiple"])
def test_push_reuses_github_default_only_for_a_direct_remote(
    repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    repo.git("branch", "--no-track", "local-base", "main")
    repo.client.branch("feature", from_branch="local-base")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/main", "feature")
    if endpoint != "rewritten":
        repo.git("config", "--unset", f"url.{repo.origin}.insteadOf")
    if endpoint == "pushurl":
        repo.git("config", "remote.origin.pushurl", str(repo.origin))
    if endpoint == "push-rewritten":
        repo.git("config", f"url.{repo.origin}.pushInsteadOf", "https://github.com/")
    if endpoint == "multiple":
        repo.git("config", "--add", "remote.origin.url", "https://github.com/acme/widgets.git")
    # A clone can keep an old idea of origin's HEAD.
    repo.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/old")
    asked: list[str] = []

    def transport_default(git: GitClient, remote: str) -> str:
        asked.append(remote)
        return "main"

    def unexpected_push(git: GitClient, *args: object, **kwargs: object) -> bool:
        pytest.fail(f"default branch should have blocked a push to {args[0]}")

    monkeypatch.setattr(GitClient, "_ask_remote_default_branch", transport_default)
    monkeypatch.setattr(GitClient, "_default_at_resolved_url", lambda git, url: "main")
    monkeypatch.setattr(GitClient, "push", unexpected_push)
    before = repo.remote_subject("main")

    result = repo.stack("push", "--prs", expect_success=False)

    assert "rerun `git stack push --force`" in result.stderr
    assert repo.remote_subject("main") == before
    assert asked == ([] if endpoint == "direct" else ["origin"])
    if endpoint == "direct":
        assert gh.calls("api", "graphql")


def merge_pr1_on_forge_with_a_tweak(repo: Repo, gh: FakeGitHub) -> None:
    """Squash-merge pr1 as pull request #5 with an extra change, so the merge
    doesn't match pr1's changes."""
    repo.client.push()
    repo.git("pull", "--quiet", cwd=repo.forge)
    repo.git("merge", "--quiet", "--squash", "origin/pr1", cwd=repo.forge)
    (repo.forge / "a").write_text("tweaked by the maintainer\n")
    repo.git("commit", "--quiet", "-am", "pr1 (squashed)", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "main", ":pr1", cwd=repo.forge)
    gh.add_pr(
        number=5,
        state="MERGED",
        headRefName="pr1",
        headRefOid=repo.git("rev-parse", "pr1"),
        baseRefName="main",
        mergeCommit={"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    )
    gh.clear_calls()


def test_lookup_finds_open_pr_after_newer_closed_and_fork_prs(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1")
    client.push()
    head = repo.git("rev-parse", "pr1")
    gh.add_pr(number=1, state="OPEN", headRefName="pr1", headRefOid=head, baseRefName="main", mergeCommit=None)
    for number in range(2, 23):
        gh.add_pr(
            number=number,
            state="OPEN" if number % 2 else "CLOSED",
            isCrossRepository=True,
            headRefName="pr1",
            headRefOid=head,
            baseRefName="main",
            mergeCommit=None,
        )

    info = client.info(["pr1"])

    assert info[1].pull_request is not None
    assert info[1].pull_request.number == 1


def test_sync_respects_a_pull_request_with_a_differently_named_upstream(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    client.branch("local-feature")
    repo.commit("a", "first\n", "first")
    repo.git("push", "--quiet", "--set-upstream", "origin", "local-feature:remote-feature")
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="remote-feature",
        headRefOid=repo.git("rev-parse", "local-feature"),
        baseRefName="main",
        mergeCommit=None,
    )
    repo.commit("a", "second\n", "second")

    client.sync()

    assert repo.git("show", "remote-feature:a", cwd=repo.origin) == "second"
    assert client.info(["local-feature"])[1].pull_request is not None
    assert not gh.edited()


def test_sync_keeps_a_pr_based_on_its_parents_upstream_name(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("local-parent")
    repo.commit("a", "parent\n", "parent")
    repo.git("push", "--quiet", "--set-upstream", "origin", "local-parent:remote-parent")
    client.branch("local-child")
    repo.commit("b", "child\n", "child")
    repo.git("push", "--quiet", "--set-upstream", "origin", "local-child:remote-child")
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="remote-child",
        headRefOid=repo.git("rev-parse", "local-child"),
        baseRefName="remote-parent",
        mergeCommit=None,
    )
    repo.commit("b", "child updated\n", "child updated")

    client.sync()

    assert repo.git("show", "remote-child:b", cwd=repo.origin) == "child updated"
    assert not gh.edited()


def test_prs_opens_for_the_configured_upstream_name(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("local-feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("push", "--quiet", "--set-upstream", "origin", "local-feature:remote-feature")

    result = client.prs()

    assert result.steps[0].number is not None
    assert gh.load()["prs"][0]["headRefName"] == "remote-feature"


def test_sync_wont_guess_a_pr_base_from_another_remote(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("remote", "add", "other", str(repo.origin))
    repo.git("fetch", "--quiet", "other")
    repo.git("branch", "--set-upstream-to=other/pr1", "pr1")
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    repo.git("switch", "--quiet", "pr2")
    repo.commit("b", "updated\n", "updated")
    before = repo.git("rev-parse", "pr2", cwd=repo.origin)

    with pytest.raises(StackError, match="parent pr1 tracks other"):
        client.sync(remote="origin", only_remote=True, prs=True)
    assert repo.git("rev-parse", "pr2", cwd=repo.origin) == before
    assert not gh.edited()


def test_plain_push_does_not_report_missing_pull_requests(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr2")

    client.push()

    assert not [e for e in emitted if isinstance(e, events.NoPullRequests)]
    assert gh.calls("pr") == []


def test_push_retargets_pr_opened_elsewhere(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    emitted.clear()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="main",
        mergeCommit=None,
    )

    client.push(prs=True)

    assert events.PullRequestRetargeted("pr2", 7, "pr1") in emitted
    assert gh.load()["prs"][0]["baseRefName"] == "pr1"


def test_push_opens_a_new_pr_for_a_branch_whose_pr_was_closed(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    gh.add_pr(
        number=7,
        state="CLOSED",
        headRefName="pr3",
        headRefOid=repo.git("rev-parse", "main"),
        baseRefName="pr2",
        mergeCommit=None,
    )

    client.push(prs=True)

    assert any(pr["headRefName"] == "pr3" and pr["number"] != 7 for pr in gh.load()["prs"])
    assert 7 not in gh.edited()


def test_push_ignores_pr_from_fork_with_same_branch_name(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    gh.add_pr(
        number=7,
        state="OPEN",
        isCrossRepository=True,
        headRefName="pr3",
        headRefOid=repo.git("rev-parse", "main"),
        baseRefName="main",
        mergeCommit=None,
    )

    client.push(prs=True)

    assert any(pr["headRefName"] == "pr3" and pr["number"] != 7 for pr in gh.load()["prs"])
    assert 7 not in gh.edited()


def test_merged_pr_of_earlier_branch_with_same_name_is_ignored(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.commit("a", "old pr1\n", "old pr1")
    old_pr1 = repo.git("rev-parse", "HEAD")
    repo.commit("a", "later\n", "later")
    repo.git("push", "--quiet")
    gh.add_pr(
        number=3,
        state="MERGED",
        headRefName="pr1",
        headRefOid=old_pr1,
        baseRefName="main",
        mergeCommit={"oid": old_pr1},
    )
    repo.make_stack()
    repo.git("switch", "--quiet", "pr1")
    client.push()
    emitted.clear()

    client.sync()
    client.push()

    assert not any(isinstance(event, events.MergedWithNewCommits) for event in emitted)
    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])


def test_merged_pr_from_someone_elses_branch_with_same_name_is_ignored(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    client.branch("fix")
    repo.commit("a", "mine\n", "mine")
    repo.push_someone_elses_branch("fix")
    theirs = repo.git("rev-parse", "origin/fix")
    repo.git("push", "--quiet", "origin", "fix:main", cwd=repo.forge)
    gh.add_pr(
        number=9, state="MERGED", headRefName="fix", headRefOid=theirs, baseRefName="main", mergeCommit={"oid": theirs}
    )

    client.sync()

    assert not any(isinstance(event, events.MergedWithNewCommits) for event in emitted)
    assert repo.config("fix", "stackParent") == "main"
    assert repo.own_commits("fix", "main") == ["mine"]


def test_push_refuses_when_pr_lookup_fails(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr3")
    repo.commit("c", "pr3 again\n", "pr3 c2")
    gh.fail("api")

    with pytest.raises(StackError, match="couldn't look up pull requests on GitHub"):
        client.push()

    assert repo.remote_subject("pr3") == "pr3 c1"


def test_push_retargets_pr_whose_parent_changed(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr2")
    client.push()
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    repo.squash_merge_on_forge("pr1")
    client.sync()

    client.push(prs=True)

    assert events.PullRequestRetargeted("pr2", 1, "main") in emitted
    assert gh.load()["prs"][0]["baseRefName"] == "main"


def record_retargets_and_pushes(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record, in order, each pull request client retargets and each push it
    makes, as "retarget <branch>" and "push"."""
    order: list[str] = []
    client = repo.client

    def on_event(event: events.Event) -> None:
        if isinstance(event, events.PullRequestRetargeted):
            order.append(f"retarget {event.branch}")
        repo.emitted.append(event)

    push = client.git.push

    def recording_push(*args: Any, **kwargs: Any) -> bool:
        order.append("push")
        return push(*args, **kwargs)

    monkeypatch.setattr(client, "on_event", on_event)
    monkeypatch.setattr(client.git, "push", recording_push)
    return order


def test_push_retargets_pr_before_pushing_when_parent_was_merged(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr2")
    client.push()
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    repo.squash_merge_on_forge("pr1", delete_branch=False)
    client.sync(push=False)
    order = record_retargets_and_pushes(repo, monkeypatch)

    client.push(prs=True)

    assert order == ["retarget pr2", "push"]
    assert gh.load()["prs"][0]["baseRefName"] == "main"


def stack_whose_pull_requests_push_retargets_first(repo: Repo, gh: FakeGitHub) -> None:
    """pr1 <- pr2 <- pr3, pushed, with pull requests #1 for pr2 (on pr1) and #2
    for pr3 (on main, as if retargeted by hand). pr1 is then merged and
    pulled, which doesn't push, so push retargets #1 onto main and #2 onto pr2
    before it pushes."""
    repo.make_stack()
    repo.client.push()
    for number, branch, base in ((1, "pr2", "pr1"), (2, "pr3", "main")):
        gh.add_pr(
            number=number,
            state="OPEN",
            headRefName=branch,
            headRefOid=repo.git("rev-parse", branch),
            baseRefName=base,
            mergeCommit=None,
        )
    repo.squash_merge_on_forge("pr1")
    repo.stack("pull", "--prs")
    repo.git("switch", "--quiet", "pr3")
    repo.commit("c", "pr3 again\n", "pr3 c2")


def bases(gh: FakeGitHub) -> dict[int, str]:
    return {pr["number"]: pr["baseRefName"] for pr in gh.load()["prs"]}


def test_push_reports_retargets_it_left_when_the_push_fails(repo: Repo, gh: FakeGitHub) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    # Refused by the remote itself, as a protected branch would be, which
    # only the real push finds out.
    repo.add_hook(repo.origin, "pre-receive", "#!/bin/sh\nexit 1\n")

    result = repo.stack("push", "--prs", expect_success=False)

    assert "push failed, so nothing was pushed" in result.stderr
    assert bases(gh) == {1: "main", 2: "pr2"}
    assert "#1's base was changed from pr1 to main" in result.stderr
    assert "gh pr edit 2 --repo github.com/acme/widgets --base main" in result.stderr


def test_push_reports_retargets_it_left_when_a_later_one_fails(repo: Repo, gh: FakeGitHub) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    gh.fail_editing(2)
    pr3 = repo.git("rev-parse", "pr3", cwd=repo.origin)

    result = repo.stack("push", "--prs", expect_success=False)

    assert "Nothing was pushed." in result.stderr
    assert bases(gh) == {1: "main", 2: "main"}
    assert "#1's base was changed from pr1 to main" in result.stderr
    assert "#2's base" not in result.stderr
    assert repo.git("rev-parse", "pr3", cwd=repo.origin) == pr3


def test_push_reports_github_stacks_it_left_unstacked_when_the_push_fails(repo: Repo, gh: FakeGitHub) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    # Their bases can only change once they're out of their GitHub stack.
    gh.enable_stacks([1, 2])
    repo.add_hook(repo.origin, "pre-receive", "#!/bin/sh\nexit 1\n")

    result = repo.stack("push", "--prs", "--force", expect_success=False)

    assert gh.stacks() == []
    assert (
        "GitHub stack 1000 was unstacked (once they're pushed, `git stack prs` links a linear stack's pull "
        "requests into one again; one that branches out is left unlinked, with description sections)"
    ) in " ".join(result.stderr.split())


@pytest.mark.parametrize("fail", [False, True])
def test_rebuild_unstacks_before_batching_ready_retargets(
    repo: Repo, gh: FakeGitHub, git_calls: list[GitCall], fail: bool
) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    gh.enable_stacks([1, 2])
    if fail:
        gh.fail_editing(2)
    gh.clear_calls()
    git_calls.clear()

    result = repo.stack("push", "--prs", "--force", expect_success=not fail)

    pushes = [call for call in git_calls if call[0] == "push"]
    assert len(pushes) == (0 if fail else 1)
    assert all("--dry-run" not in call for call in pushes)

    assert bases(gh) == {1: "main", 2: "main" if fail else "pr2"}
    assert len(gh.calls("api", "--hostname", "github.com", "-X", "POST", "repos/acme/widgets/stacks/1000/unstack")) == 1
    assert len(gh.mutations()) == 1
    assert gh.stacks() == ([] if fail else [[1, 2]])
    if fail:
        assert "couldn't retarget #2" in result.stderr
        assert "#1's base was changed from pr1 to main" in result.stderr
        assert repo.remote_subject("pr3") != "pr3 c2"


def test_rebuild_rechecks_later_retarget_batches(repo: Repo, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    gh.enable_stacks([1, 2])
    update_pull_requests = fake_gh.update_pull_requests

    def change_base_after_first_update(request: dict[str, Any], state: dict[str, Any]) -> str:
        response = update_pull_requests(request, state)
        if any(v["pullRequestId"] == "PR_1" and "baseRefName" in v for v in request["variables"].values()):
            state["prs"][1]["baseRefName"] = "pr1"
        return response

    monkeypatch.setattr(github, "PR_UPDATE_BATCH_SIZE", 1)
    monkeypatch.setattr(fake_gh, "update_pull_requests", change_base_after_first_update)

    result = repo.stack("push", "--prs", "--force", expect_success=False)

    assert "PR #2 changed while preparing to retarget it" in result.stderr
    assert "#1's base was changed from pr1 to main" in result.stderr
    assert "Nothing was pushed." in result.stderr
    assert bases(gh) == {1: "main", 2: "pr1"}


def test_push_runs_the_pre_push_hook_once(repo: Repo, gh: FakeGitHub) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    runs = repo.tmp / "pre-push-runs"
    repo.add_hook(repo.path, "pre-push", f'#!/bin/sh\necho run >> "{runs.as_posix()}"\n')

    repo.stack("push", "--prs")

    assert runs.read_text().splitlines() == ["run"]


def test_stale_lease_preserves_remote_refs_and_reports_pre_push_pr_edits(
    repo: Repo, gh: FakeGitHub, git_calls: list[GitCall]
) -> None:
    stack_whose_pull_requests_push_retargets_first(repo, gh)
    # Someone pushes to pr3 after we last fetched.
    repo.commit_on_forge("pr3", "d", "theirs\n", "theirs")
    before = repo.git("show-ref", cwd=repo.origin)
    git_calls.clear()

    result = repo.stack("push", "--prs", expect_success=False)

    assert "push failed, so nothing was pushed" in result.stderr
    assert "pr3 -> pr3 (stale info)" in result.stderr
    assert "#1's base was changed from pr1 to main" in result.stderr
    assert "#2's base was changed from main to pr2" in result.stderr
    assert bases(gh) == {1: "main", 2: "pr2"}
    assert repo.git("show-ref", cwd=repo.origin) == before
    pushes = [call for call in git_calls if call[0] == "push"]
    assert len(pushes) == 1 and "--dry-run" not in pushes[0]


@pytest.mark.parametrize("no_stack_field", [False, True])
def test_push_retargets_pr_after_pushing_new_parent(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch, no_stack_field: bool
) -> None:
    state = gh.load()
    state["no_stack_field"] = no_stack_field
    gh.save(state)
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    repo.git("switch", "--quiet", "main")
    client.branch("other")
    repo.commit("a", "other\n", "other c1")
    repo.git("switch", "--quiet", "pr2")
    client.restack(onto="other")
    order = record_retargets_and_pushes(repo, monkeypatch)

    client.push(prs=True)

    assert order == ["push", "retarget pr2"]
    assert gh.load()["prs"][0]["baseRefName"] == "other"


def test_sync_trusts_merged_pr_whose_merge_differs_from_branch(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    merge_pr1_on_forge_with_a_tweak(repo, gh)

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])
    lookup, protection = gh.calls("api", "graphql")
    assert any("headRefName:" in arg for arg in lookup)
    assert any("associatedPullRequests" in arg or "baseRefName:" in arg for arg in protection)


def merge_pr1_after_update_branch(repo: Repo, gh: FakeGitHub) -> str:
    """On GitHub: "Update branch" merges a new main into pr1, then pr1 is
    squash-merged as pull request #5 with a tweak (so its changes don't match
    pr1's) and its branch deleted, all before we fetch the updated pr1.
    Returns pr1's updated head."""
    repo.client.push()
    repo.git("pull", "--quiet", cwd=repo.forge)
    repo.commit_on_forge("main", "d", "main moved\n", "main moved")
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "-C", "pr1", "origin/pr1", cwd=repo.forge)
    repo.git("merge", "--quiet", "--no-edit", "origin/main", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "pr1", cwd=repo.forge)
    updated_head = repo.git("rev-parse", "HEAD", cwd=repo.forge)
    repo.git("switch", "--quiet", "-C", "main", "origin/main", cwd=repo.forge)
    repo.git("merge", "--quiet", "--squash", "pr1", cwd=repo.forge)
    (repo.forge / "a").write_text("tweaked by the maintainer\n")
    repo.git("commit", "--quiet", "-am", "pr1 (squashed)", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "main", ":pr1", cwd=repo.forge)
    repo.git("update-ref", "refs/pull/5/head", updated_head, cwd=repo.origin)
    gh.add_pr(
        number=5,
        state="MERGED",
        headRefName="pr1",
        headRefOid=updated_head,
        baseRefName="main",
        mergeCommit={"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    )
    return updated_head


def test_push_preview_fetches_missing_pr_objects_without_updating_refs(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    head = merge_pr1_after_update_branch(repo, gh)
    repo.git("config", "--add", "remote.origin.fetch", "+refs/pull/*:refs/remotes/origin/pull/*")
    repo.git("tag", "preview-only", head, cwd=repo.origin)
    refs = repo.git("show-ref")
    repo.stack("push", "--dry-run", expect_success=False)
    assert repo.git("show-ref") == refs
    assert repo.git("cat-file", "-t", head) == "commit"


def test_sync_fetches_head_of_merged_pr_whose_branch_was_deleted(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    merge_pr1_after_update_branch(repo, gh)
    execute = Plan.execute
    plans: set[Plan] = set()

    def record(plan: Plan, *, dry_run: bool = False) -> None:
        execute(plan, dry_run=dry_run)
        if any(isinstance(node, Fetch) and not node.refspecs for node in plan.state().ran):
            plans.add(plan)

    monkeypatch.setattr(Plan, "execute", record)
    client.sync()

    [plan] = plans
    assert any(
        isinstance(query, Fetch) and query.refspecs
        for node in plan.state().ran
        if isinstance(node, ErrorBoundary)
        for query in node.get().ran
    )
    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])


def test_info_links_pull_requests(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    gh.add_pr(
        number=8,
        state="OPEN",
        isDraft=True,
        headRefName="pr3",
        headRefOid=repo.git("rev-parse", "pr3"),
        baseRefName="pr2",
        mergeCommit=None,
    )

    assert [(b.name, b.pull_request) for b in client.info()] == [
        ("main", None),
        ("pr1", None),
        ("pr2", PullRequestLink(7, "https://github.com/acme/widgets/pull/7", PullRequestState.OPEN)),
        ("pr3", PullRequestLink(8, "https://github.com/acme/widgets/pull/8", PullRequestState.DRAFT)),
    ]


def test_info_offline_does_not_ask_github(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    gh.clear_calls()

    assert [b.pull_request for b in client.info(offline=True)] == [None] * 4
    assert gh.calls() == []


def test_info_does_not_fetch_head_of_merged_pr(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    updated_head = merge_pr1_after_update_branch(repo, gh)
    repo.git("fetch", "--quiet", "--prune")

    client.info()

    assert client.git.rev(updated_head) is None


@pytest.mark.parametrize(
    "command",
    [("restack",), ("restack", "--prs"), ("sync", "--prs"), ("pull", "--prs"), ("push", "--prs")],
)
@pytest.mark.parametrize("selector", [(), ("pr2",), ("-g", "selected")])
def test_refresh_queries_only_selected_pull_requests(
    repo: Repo, gh: FakeGitHub, command: tuple[str, ...], selector: tuple[str, ...]
) -> None:
    repo.make_stack()
    repo.client.branch("unrelated", from_branch="main")
    repo.commit("a", "unrelated\n", "unrelated")
    repo.git("push", "--quiet", "--set-upstream", "origin", "pr1", "pr2", "pr3", "unrelated")
    repo.stack("group", "add", "selected", "pr1")
    repo.stack("group", "add", "other", "unrelated")
    repo.git("switch", "--quiet", "pr2")
    gh.clear_calls()

    repo.stack(*command, *selector)

    if command == ("restack",):
        assert gh.calls() == []
    else:
        lookup = gh.calls("api", "graphql")[0]
        expected = ["pr2", "pr3"] if command[0] == "restack" and selector == ("pr2",) else ["pr1", "pr2", "pr3"]
        query = fake_gh.opt_value(lookup, "query")
        heads = re.findall(r"pullRequests\(headRefName: \$(\w+)", query)
        assert sorted(fake_gh.opt_value(lookup, variable) for variable in heads) == expected


def test_restack_group_queries_each_selected_github_remote(repo: Repo, gh: FakeGitHub) -> None:
    repo.git("remote", "rename", "origin", "primary")
    repo.git("remote", "add", "origin", str(repo.origin))
    repo.git("config", "branch.main.remote", "origin")
    repo.git("remote", "add", "mirror", "https://github.com/other/widgets.git")
    repo.git("config", "stack.adapter", "github")
    for branch, remote, group in (
        ("primary", "primary", "selected"),
        ("secondary", "mirror", "selected"),
        ("unrelated", "mirror", "other"),
    ):
        repo.client.branch(branch, from_branch="main", group=group)
        repo.commit("a", branch + "\n", branch)
        repo.git("config", f"branch.{branch}.remote", remote)
        repo.git("config", f"branch.{branch}.merge", f"refs/heads/{branch}")

    repo.stack("restack", "--prs", "-g", "selected")

    queries = [
        sorted(arg for arg in call if arg.startswith(("owner=", "b0=", "b1="))) for call in gh.calls("api", "graphql")
    ]
    assert sorted(queries) == [["b0=primary", "owner=acme"], ["b0=secondary", "owner=other"]]


@pytest.mark.parametrize("local_merge", [False, True])
def test_restack_only_trusts_a_merged_pr_once_parent_has_the_merge(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event], local_merge: bool
) -> None:
    repo.make_stack()
    merge_pr1_on_forge_with_a_tweak(repo, gh)
    repo.git("fetch", "--quiet")
    if local_merge:
        repo.git("switch", "--quiet", "main")
        repo.git("merge", "--ff-only", "refs/remotes/origin/main")
    repo.git("switch", "--quiet", "pr2")

    client.restack(prs=True)

    assert (events.SkippedMerged("pr1", "main") in emitted) is local_merge
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.config("pr2", "stackParent") == ("main" if local_merge else "pr1")


def test_sync_skips_merged_pr_with_local_commits_after_merge(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    merge_pr1_on_forge_with_a_tweak(repo, gh)
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "after merge\n", "pr1 after merge")

    client.sync()

    assert events.MergedWithNewCommits("pr1", "main") in emitted
    assert repo.config("pr1", "stackParent") == "main"


@pytest.mark.parametrize("where", ["local", "remote"])
def test_sync_keeps_merged_pr_whose_branch_has_a_merge_with_changes_of_its_own(
    repo: Repo, gh: FakeGitHub, client: StackClient, where: str
) -> None:
    repo.make_stack()
    client.push()
    head = repo.git("rev-parse", "pr1")
    repo.squash_merge_on_forge("pr1", delete_branch=False)
    gh.add_pr(
        number=5,
        state="MERGED",
        headRefName="pr1",
        headRefOid=head,
        baseRefName="main",
        mergeCommit={"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    )
    # After the pull request merged, main is merged into pr1, with a change
    # that's in neither: its only commits besides that merge are main's.
    if where == "local":
        repo.git("fetch", "--quiet")
        repo.git("switch", "--quiet", "pr1")
        repo.merge_with_an_edit("origin/main", "d", "resolved\n")
    else:
        repo.git("switch", "--quiet", "-C", "pr1", "origin/pr1", cwd=repo.forge)
        repo.merge_with_an_edit("origin/main", "d", "resolved\n", cwd=repo.forge)
        repo.git("push", "--quiet", "origin", "pr1", cwd=repo.forge)

    result = repo.stack("sync", "--prs", "-d", "both")

    assert "skipping pr1: it was merged into main, but it or its remote branch has commits" in result.stderr
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.git("branch", "--list", "pr1") != ""
    assert repo.git("show", "pr1:d", cwd=repo.origin if where == "remote" else repo.path) == "resolved"


def test_sync_untracks_merged_pr_whose_later_merge_added_nothing_its_parent_lacks(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    head = repo.git("rev-parse", "pr1")
    repo.squash_merge_on_forge("pr1", delete_branch=False)
    gh.add_pr(
        number=5,
        state="MERGED",
        headRefName="pr1",
        headRefOid=head,
        baseRefName="main",
        mergeCommit={"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    )
    repo.commit_on_forge("main", "a", "main again\n", "main again")
    # main is merged into pr1, resolving the conflict as main did, so pr1's
    # merge has changes of its own, but main has them all.
    repo.git("fetch", "--quiet")
    repo.git("switch", "--quiet", "pr1")
    subprocess.run(
        [real_git(), "-C", str(repo.path), "merge", "--quiet", "origin/main"], capture_output=True, check=False
    )
    repo.git("checkout", "--theirs", "a")
    repo.git("add", "a")
    repo.git("commit", "--quiet", "--no-edit")
    repo.git("switch", "--quiet", "pr3")

    result = repo.stack("sync", "--prs", "-d", "both")

    assert "skipping pr1" not in result.stderr
    assert repo.git("branch", "--list", "pr1") == ""
    assert repo.config("pr2", "stackParent") == "main"


def test_sync_deletes_a_squash_merged_pr_whose_branch_was_kept(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    head = repo.git("rev-parse", "pr1")
    repo.squash_merge_on_forge("pr1", delete_branch=False)
    gh.add_pr(
        number=5,
        state="MERGED",
        headRefName="pr1",
        headRefOid=head,
        baseRefName="main",
        mergeCommit={"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    )

    repo.stack("sync", "--prs", "-d", "both")

    assert repo.git("branch", "--list", "pr1") == ""
    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""


def merge_pr1_and_delete_it_everywhere(repo: Repo, gh: FakeGitHub, merge_pr2: bool = False) -> None:
    """Squash-merge pr1 (and with merge_pr2, then pr2) into main on GitHub,
    deleting their remote branches, with pr2's pull request retargeted to main
    as GitHub does; then delete the local pr1 outside git-stack, as
    `gh pr merge --delete-branch` does, which forgets that it was tracked."""
    repo.client.push()
    for number, branch in enumerate(["pr1", "pr2"] if merge_pr2 else ["pr1"], start=1):
        head = repo.git("rev-parse", branch)
        repo.squash_merge_on_forge(branch)
        merge = {"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)}
        gh.add_pr(
            number=number, state="MERGED", headRefName=branch, headRefOid=head, baseRefName="main", mergeCommit=merge
        )
    if not merge_pr2:
        gh.add_pr(
            number=2, state="OPEN", headRefName="pr2", headRefOid=repo.git("rev-parse", "pr2"), baseRefName="main"
        )
    repo.git("switch", "--quiet", "pr3")
    repo.git("branch", "--quiet", "-D", "pr1")


def test_sync_moves_a_branch_whose_parent_was_merged_and_deleted_onto_its_prs_base(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    merge_pr1_and_delete_it_everywhere(repo, gh)

    client.sync()

    assert client.stacks().parents() == {"pr2": "main", "pr3": "pr2"}
    repo.assert_stacked("pr2", "main", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])
    assert repo.git("rev-parse", "refs/heads/main") == repo.git("rev-parse", "refs/remotes/origin/main")
    assert events.MovedOffDeletedParent("pr2", "pr1", "main") in emitted


def test_clean_untracks_merged_branches_whose_parent_was_merged_and_deleted(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    merge_pr1_and_delete_it_everywhere(repo, gh, merge_pr2=True)

    client.clean()

    assert client.stacks().parents() == {"pr3": "main"}
    assert repo.git("rev-parse", "refs/heads/main") == repo.git("rev-parse", "refs/remotes/origin/main")


def test_sync_fetches_the_remote_of_the_root_a_branch_moved_onto(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    repo.git("remote", "add", "upstream", str(repo.origin))
    repo.git("fetch", "--quiet", "upstream")  # so upstream/main won't have pr1's merge
    merge_pr1_and_delete_it_everywhere(repo, gh)
    repo.git("branch", "--quiet", "--set-upstream-to=upstream/main", "main")

    client.sync(push=False)  # pr2's pull request can't be retargeted onto upstream's main

    assert client.stacks().parents() == {"pr2": "main", "pr3": "pr2"}
    assert repo.git("rev-parse", "refs/heads/main") == repo.git("rev-parse", "refs/remotes/origin/main")


def test_clean_moves_a_branch_onto_the_local_branch_of_its_prs_base(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    merge_pr1_and_delete_it_everywhere(repo, gh)
    repo.git("branch", "--quiet", "-m", "main", "mainline")  # still tracking origin/main
    repo.git("branch", "--quiet", "--no-track", "main", "mainline")  # another branch, named like the base

    client.clean()

    assert client.stacks().parents() == {"pr2": "mainline", "pr3": "pr2"}


def test_clean_refuses_uncommitted_changes_on_the_root_a_branch_moved_onto(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    merge_pr1_and_delete_it_everywhere(repo, gh)
    repo.git("switch", "--quiet", "main")
    repo.write("a", "uncommitted\n")

    with pytest.raises(StackError, match="you have uncommitted changes"):
        client.clean()


def test_sync_moves_a_branch_off_a_deleted_parent_merged_with_commits_it_never_fetched(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "pr1 again\n", "pr1 c3")  # e.g. "Update branch", never fetched
    head = repo.git("rev-parse", "HEAD", cwd=repo.forge)
    repo.git("update-ref", "refs/pull/1/head", head, cwd=repo.origin)
    repo.git("switch", "--quiet", "-C", "main", "origin/main", cwd=repo.forge)
    repo.squash_merge_on_forge("pr1")
    merge = {"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)}
    gh.add_pr(number=1, state="MERGED", headRefName="pr1", headRefOid=head, baseRefName="main", mergeCommit=merge)
    gh.add_pr(number=2, state="OPEN", headRefName="pr2", headRefOid=repo.git("rev-parse", "pr2"), baseRefName="main")
    repo.git("switch", "--quiet", "pr3")
    repo.git("branch", "--quiet", "-D", "pr1")

    client.sync()

    assert client.stacks().parents() == {"pr2": "main", "pr3": "pr2"}


def test_sync_leaves_a_branch_whose_deleted_parent_wasnt_merged(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    repo.git("push", "--quiet", "origin", ":pr1", cwd=repo.forge)
    # Retargeted by hand, abandoning pr1.
    gh.add_pr(number=2, state="OPEN", headRefName="pr2", headRefOid=repo.git("rev-parse", "pr2"), baseRefName="main")
    repo.git("switch", "--quiet", "pr3")
    repo.git("branch", "--quiet", "-D", "pr1")

    client.sync()

    assert client.stacks().parents() == {"pr2": "pr1", "pr3": "pr2"}


def test_sync_leaves_a_branch_whose_deleted_parent_only_shares_its_name_with_a_merged_one(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    old_main = repo.git("rev-parse", "refs/heads/main")
    gh.add_pr(number=1, state="MERGED", headRefName="pr1", headRefOid=old_main, baseRefName="main", mergeCommit=None)
    repo.make_stack()
    client.push()
    repo.git("push", "--quiet", "origin", ":pr1", cwd=repo.forge)
    # Retargeted by hand, abandoning today's pr1.
    gh.add_pr(number=2, state="OPEN", headRefName="pr2", headRefOid=repo.git("rev-parse", "pr2"), baseRefName="main")
    repo.git("switch", "--quiet", "pr3")
    repo.git("branch", "--quiet", "-D", "pr1")

    client.sync()

    assert client.stacks().parents() == {"pr2": "pr1", "pr3": "pr2"}


def test_sync_leaves_a_branch_whose_deleted_parent_is_still_on_the_remote(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(number=2, state="OPEN", headRefName="pr2", headRefOid=repo.git("rev-parse", "pr2"), baseRefName="main")
    repo.git("switch", "--quiet", "pr3")
    repo.git("branch", "--quiet", "-D", "pr1")

    client.sync()

    assert client.stacks().parents() == {"pr2": "pr1", "pr3": "pr2"}


def test_open_pr_on_default_branch_overrides_local_detection(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=5,
        state="OPEN",
        headRefName="pr1",
        headRefOid=repo.git("rev-parse", "pr1"),
        baseRefName="main",
        mergeCommit=None,
    )
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--squash", "pr1")
    repo.git("commit", "--quiet", "-m", "pr1 (squashed)")
    repo.git("push", "--quiet")

    assert repo.branch_info("pr1").status is BranchStatus.UP_TO_DATE


def test_open_pr_on_stacked_parent_falls_back_to_local_detection(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=6,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )
    repo.git("switch", "--quiet", "pr1")
    repo.git("merge", "--quiet", "--squash", "pr2")
    repo.git("commit", "--quiet", "-m", "pr2 (squashed)")
    repo.git("push", "--quiet")

    client.sync()

    repo.assert_untracked("pr2")
    repo.assert_stacked("pr3", "pr1", ["pr3 c1"])


@pytest.mark.parametrize("command", ["sync", "clean"])
def test_refuses_to_change_anything_when_pr_lookup_fails(
    repo: Repo, gh: FakeGitHub, client: StackClient, command: str
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    old_main = repo.git("rev-parse", "origin/main")
    gh.fail("api")

    with pytest.raises(StackError, match="couldn't look up pull requests on GitHub"):
        getattr(client, command)()

    assert repo.git("rev-parse", "origin/main") == old_main
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.config("pr2", "stackParent") == "pr1"


def test_refuses_to_sync_when_pr_lookup_answer_is_malformed(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(number=5, state="MERGED", headRefName="pr1", headRefOid=None, baseRefName="main", mergeCommit=None)

    with pytest.raises(StackError, match="Invalid GitHub field headRefOid"):
        client.sync()


def test_info_falls_back_to_local_detection_when_pr_lookup_fails(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("fetch", "--quiet", "--prune")
    repo.git("branch", "--force", "main", "origin/main")
    gh.fail("api")

    assert repo.branch_info("pr1").status is BranchStatus.MERGED
    assert any(isinstance(event, events.PullRequestLookupFailed) for event in emitted)


def test_git_adapter_setting_leaves_github_alone(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    repo.git("config", "stack.adapter", "git")

    client.push()
    client.sync()

    assert gh.load()["calls"] == []


@pytest.fixture
def fake_ssh(repo: Repo, tmp_path: pathlib.Path) -> None:
    """An ssh whose config has `Host github-work` with `HostName github.com`
    (see tests/fake_ssh.py)."""
    install_command(tmp_path / "bin", "ssh", "tests.fake_ssh")


@pytest.mark.parametrize(
    "url",
    [
        "git@github-work:acme/widgets.git",
        "ssh://git@github-work/acme/widgets.git",
        "ssh://git@ssh.github.com:443/acme/widgets.git",
    ],
)
def test_github_repo_resolves_ssh_host_alias(repo: Repo, fake_ssh: None, url: str) -> None:
    repo.git("config", "remote.origin.url", url)

    assert github_repo(GitClient(repo.path, process_env=ProcessEnv()), "origin") == ("github.com", "acme", "widgets")


def test_github_repo_leaves_https_host_alone(repo: Repo, fake_ssh: None) -> None:
    repo.git("config", "remote.origin.url", "https://github-work/acme/widgets.git")

    assert github_repo(GitClient(repo.path, process_env=ProcessEnv()), "origin") == ("github-work", "acme", "widgets")


def test_sync_leaves_reverted_pr_alone_when_its_merge_was_tweaked(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    merge_pr1_on_forge_with_a_tweak(repo, gh)
    # The revert undoes the merge commit, tweak included, so it only matches that.
    repo.revert_on_forge("HEAD")

    client.sync()

    assert events.Reverted("pr1", "main", (repo.git("rev-parse", "main"),), ("pr2",)) in emitted
    assert repo.config("pr1", "stackParent") == "main"


def test_an_unknown_pull_request_state_is_an_error() -> None:
    data = {
        "number": 5,
        "state": "ARCHIVED",
        "isDraft": False,
        "isCrossRepository": False,
        "headRefOid": "abc",
        "baseRefName": "main",
        "mergeCommit": None,
    }

    with pytest.raises(StackError, match="pull request state git-stack doesn't know: ARCHIVED"):
        PullRequest.from_json(data)
