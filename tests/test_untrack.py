"""git stack untrack."""

import pytest

from git_stack.errors import StackError
from git_stack.stack import StackClient, Untracked
from tests.helpers import FakeGitHub, Repo


def test_untrack_current_branch_keeps_it(repo: Repo, client: StackClient) -> None:
    repo.make_stack()

    assert client.untrack() == [Untracked("pr3", children=())]

    repo.assert_untracked("pr3")
    assert repo.config("pr2", "stackParent") == "pr1"


def test_untrack_leaves_children_stacked_on_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("config", "branch.pr2.stackPulled", repo.git("rev-parse", "pr2"))

    assert client.untrack(["pr2"]) == [Untracked("pr2", children=("pr3",))]

    repo.assert_untracked("pr2")
    assert not repo.config_exists("pr2", "stackPulled")
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])
    client.restack()
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_untrack_refuses_branch_outside_a_stack(repo: Repo, client: StackClient) -> None:
    repo.make_stack()

    with pytest.raises(StackError, match="main isn't in a stack"):
        client.untrack(["main"])


def test_untrack_several_branches(repo: Repo, client: StackClient) -> None:
    repo.make_stack()

    assert client.untrack(["pr1", "pr2"]) == [Untracked("pr1", children=()), Untracked("pr2", children=("pr3",))]

    repo.assert_untracked("pr1")
    repo.assert_untracked("pr2")
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_untrack_changes_nothing_if_a_branch_isnt_tracked(repo: Repo, client: StackClient) -> None:
    repo.make_stack()

    with pytest.raises(StackError, match="main isn't in a stack"):
        client.untrack(["pr1", "main"])

    assert repo.config("pr1", "stackParent") == "main"


@pytest.mark.parametrize(
    ("options", "mode"),
    [
        (("--delete", "local"), "local"),
        (("--delete", "remote"), "remote"),
        (("--delete", "both"), "both"),
        (("-d",), "local"),
        (("--delete", "--", "pr3"), "local"),
    ],
)
def test_untrack_deletes_selected_unmerged_branch(repo: Repo, options: tuple[str, ...], mode: str) -> None:
    repo.make_stack()
    repo.client.push()
    tip = repo.git("rev-parse", "pr3")

    result = repo.stack("untrack", *options)

    assert bool(repo.git("branch", "--list", "pr3")) == (mode == "remote")
    assert bool(repo.git("branch", "--list", "pr3", cwd=repo.origin)) == (mode == "local")
    assert not repo.config_exists("pr3", "stackParent")
    assert repo.git("branch", "--show-current") == ("pr3" if mode == "remote" else "pr2")
    if mode != "remote":
        assert tip[:12] in result.stdout


def test_untrack_can_delete_a_parent_and_its_selected_children(repo: Repo) -> None:
    repo.make_stack()

    repo.stack("untrack", "-d", "local", "pr2", "pr3")

    assert repo.git("branch", "--list", "pr2", "pr3") == ""
    assert repo.git("branch", "--show-current") == "pr1"
    assert repo.config("pr1", "stackParent") == "main"


def test_untrack_refuses_to_delete_the_local_parent_of_an_unselected_branch(repo: Repo) -> None:
    repo.make_stack()
    repo.client.push()

    result = repo.stack("untrack", "-d", "both", "pr2", expect_success=False)

    assert "pr3 is still stacked on pr2" in result.stderr
    assert repo.git("rev-parse", "pr2") == repo.git("rev-parse", "pr2", cwd=repo.origin)
    assert repo.config("pr2", "stackParent") == "pr1"


def test_untrack_leaves_branch_tracked_if_remote_lease_fails(repo: Repo) -> None:
    repo.make_stack()
    repo.client.push()
    tip = repo.git("rev-parse", "pr3")
    repo.commit_on_forge("pr3", "c", "remote work\n", "new remote work")

    repo.stack("untrack", "-d", "both", expect_success=False)

    assert repo.config("pr3", "stackParent") == "pr2"
    assert repo.git("rev-parse", "pr3") == tip
    assert repo.remote_subject("pr3") == "new remote work"


@pytest.mark.parametrize(("queued", "reason"), [(False, "approved"), (True, "in the merge queue")])
def test_untrack_remote_deletion_checks_pr_protection(repo: Repo, gh: FakeGitHub, queued: bool, reason: str) -> None:
    repo.make_stack()
    repo.client.push()
    gh.add_pr(
        number=1,
        state="OPEN",
        headRefName="pr3",
        headRefOid=repo.git("rev-parse", "pr3"),
        baseRefName="pr2",
        isInMergeQueue=queued,
        reviewDecision="APPROVED",
    )

    result = repo.stack("untrack", "-d", "remote", expect_success=False)

    assert reason in result.stderr
    assert "--override" in result.stderr
    assert repo.config("pr3", "stackParent") == "pr2"
    assert repo.remote_subject("pr3") == "pr3 c1"
    repo.stack("untrack", "-d", "remote", "--override")
    assert not repo.config_exists("pr3", "stackParent")
    assert repo.git("branch", "--list", "pr3", cwd=repo.origin) == ""


def test_untrack_refuses_remote_deletion_when_pr_protection_is_unavailable(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()
    repo.client.push()
    gh.fail("api")

    repo.stack("untrack", "-d", "remote", expect_success=False)

    assert repo.config("pr3", "stackParent") == "pr2"
    assert repo.remote_subject("pr3") == "pr3 c1"


def test_untrack_remote_deletion_protects_the_remotes_default_branch(repo: Repo) -> None:
    repo.make_stack()
    repo.client.push()
    repo.git("symbolic-ref", "HEAD", "refs/heads/pr3", cwd=repo.origin)

    result = repo.stack("untrack", "-d", "remote", expect_success=False)

    assert "default branch" in result.stderr
    assert repo.config("pr3", "stackParent") == "pr2"
    assert repo.remote_subject("pr3") == "pr3 c1"


def test_untrack_remote_deletion_respects_pre_push_hook(repo: Repo) -> None:
    repo.make_stack()
    repo.client.push()
    repo.add_hook(repo.path, "pre-push", "#!/bin/sh\necho HOOK-DECLINED\nexit 1\n")

    result = repo.stack("untrack", "-d", "remote", expect_success=False)

    assert "HOOK-DECLINED" in result.stdout
    assert repo.config("pr3", "stackParent") == "pr2"
    repo.stack("untrack", "-d", "remote", "--no-verify")
    assert repo.git("branch", "--list", "pr3", cwd=repo.origin) == ""
    assert not repo.config_exists("pr3", "stackParent")


def test_untrack_only_deletes_shared_branches_with_allow_shared(repo: Repo) -> None:
    repo.make_stack()
    repo.stack("ownership", "shared")

    result = repo.stack("untrack", "-d", "local", expect_success=False)

    assert "--allow-shared" in result.stderr
    assert repo.config("pr3", "stackParent") == "pr2"
    repo.stack("untrack", "-d", "local", "--allow-shared")
    assert repo.git("branch", "--list", "pr3") == ""


def test_untrack_preflights_other_worktrees_before_remote_deletion(repo: Repo) -> None:
    repo.make_stack()
    repo.client.push()
    repo.git("switch", "main")
    repo.git("worktree", "add", "--quiet", str(repo.tmp / "linked"), "pr3")

    result = repo.stack("untrack", "-d", "both", "pr3", expect_success=False)

    assert "checked out in" in result.stderr
    assert repo.config("pr3", "stackParent") == "pr2"
    assert repo.remote_subject("pr3") == "pr3 c1"


def test_untrack_keeps_local_tip_moved_by_pre_push_hook(repo: Repo) -> None:
    repo.make_stack()
    repo.client.push()
    repo.git("switch", "pr2")
    moved = repo.git("rev-parse", "main")
    repo.add_hook(repo.path, "pre-push", f"#!/bin/sh\ngit update-ref refs/heads/pr3 {moved}\n")

    result = repo.stack("untrack", "-d", "both", "pr3", expect_success=False)

    assert "pr3 changed during untrack" in result.stderr
    assert repo.config("pr3", "stackParent") == "pr2"
    assert repo.git("rev-parse", "pr3") == moved
    assert repo.git("branch", "--list", "pr3", cwd=repo.origin) == ""

    repo.stack("untrack", "-d", "both", "pr3")
    assert repo.git("branch", "--list", "pr3") == ""


def test_untrack_keeps_local_tip_moved_by_post_checkout_hook(repo: Repo) -> None:
    repo.make_stack()
    moved = repo.git("rev-parse", "main")
    repo.add_hook(repo.path, "post-checkout", f"#!/bin/sh\ngit update-ref refs/heads/pr3 {moved}\n")

    result = repo.stack("untrack", "-d", "local", expect_success=False)

    assert "pr3 changed during untrack" in result.stderr
    assert repo.git("rev-parse", "pr3") == moved
    assert repo.config("pr3", "stackParent") == "pr2"
