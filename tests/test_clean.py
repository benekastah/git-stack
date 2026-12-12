"""git stack clean."""

import json

import pytest
from git_client import Git

import git_stack.git as git_module
from git_stack import events
from git_stack.core import CHECK_CACHE_FILE, Delete
from git_stack.errors import StackError
from git_stack.output import message
from git_stack.stack import StackClient
from tests.git_support import GitCall
from tests.helpers import Repo


def test_clean_untracks_merged_branches_in_every_stack_without_restacking(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "main")
    client.branch("solo")
    repo.commit("c", "solo\n", "solo c1")
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.squash_merge_on_forge("solo")
    repo.git("switch", "--quiet", "main")
    pr2 = repo.git("rev-parse", "pr2")

    branches = client.clean()

    assert [(b.name, b.parent) for b in branches] == [("main", None), ("pr2", "main"), ("pr3", "pr2")]

    assert events.Untracked("pr1", "main", ("pr2",), deleted_tip=None) in emitted
    repo.assert_untracked("pr1")
    repo.assert_untracked("solo")
    assert repo.config("pr2", "stackParent") == "main"
    assert repo.git("rev-parse", "pr2") == pr2
    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "origin/main")


def test_clean_rechecks_a_child_against_its_new_parent(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.squash_merge_on_forge("pr2")

    client.clean()

    repo.assert_untracked("pr1")
    repo.assert_untracked("pr2")
    assert repo.config("pr3", "stackParent") == "main"


@pytest.mark.parametrize(("options", "delete_remote"), [(("-d",), False), (("-d", "both"), True)])
def test_clean_deletes_merged_branch(
    repo: Repo, client: StackClient, options: tuple[str, ...], delete_remote: bool
) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)
    repo.git("switch", "--quiet", "pr1")

    repo.stack("clean", *options)

    assert repo.git("branch", "--list", "pr1") == ""
    assert bool(repo.git("branch", "--list", "pr1", cwd=repo.origin)) is not delete_remote
    assert repo.git("branch", "--show-current") == "pr2"


@pytest.fixture
def merged_leaves(repo: Repo, client: StackClient) -> tuple[str, str]:
    for branch, path in (("first", "a"), ("second", "b")):
        repo.git("switch", "--quiet", "main")
        client.branch(branch)
        repo.commit(path, f"{branch}\n", branch)
        client.push()
        repo.merge_on_forge(branch, delete_branch=False)
    repo.git("switch", "--quiet", "main")
    return "first", "second"


def test_clean_batches_checks_and_deletions_on_one_plan(
    repo: Repo,
    client: StackClient,
    merged_leaves: tuple[str, str],
    git_calls: list[GitCall],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_plan = git_module.Plan
    plans: list[git_module.Plan] = []

    def record_plan(git: Git) -> git_module.Plan:
        plan = original_plan(git)
        plans.append(plan)
        return plan

    monkeypatch.setattr(git_module, "Plan", record_plan)
    git_calls.clear()

    client.clean(delete=Delete.BOTH)

    assert sum(call[0] == "patch-id" for call in git_calls) == 1
    assert sum(call[0] == "push" for call in git_calls) == 1
    assert sum(call[0] == "branch" and "-D" in call for call in git_calls) == 1
    assert len(plans) == 1
    for branch in merged_leaves:
        assert repo.git("branch", "--list", branch) == ""
        assert repo.git("branch", "--list", branch, cwd=repo.origin) == ""


def test_clean_removes_only_refs_confirmed_by_the_batched_push(
    repo: Repo,
    client: StackClient,
    merged_leaves: tuple[str, str],
    git_calls: list[GitCall],
    emitted: list[events.Event],
) -> None:
    refused, accepted = merged_leaves
    repo.git("config", "receive.hideRefs", f"refs/heads/{refused}", cwd=repo.origin)
    git_calls.clear()

    client.clean(delete=Delete.BOTH)

    assert sum(call[0] == "push" for call in git_calls) == 1
    assert events.RemoteBranchDeleteFailed(refused, f"origin/{refused}") in emitted
    assert events.RemoteBranchDeleted(f"origin/{accepted}") in emitted
    assert repo.config(refused, "stackParent") == "main"
    assert repo.git("branch", "--list", refused, cwd=repo.origin).strip() == refused
    assert repo.git("branch", "--list", accepted) == ""
    assert repo.git("branch", "--list", accepted, cwd=repo.origin) == ""


def test_clean_keeps_a_branch_that_advances_during_the_deletion_push(
    repo: Repo, merged_leaves: tuple[str, str]
) -> None:
    first, second = merged_leaves
    old = repo.git("rev-parse", f"refs/heads/{second}")
    repo.git("switch", "--detach", old)
    repo.commit("c", "new work\n", "new work")
    new = repo.git("rev-parse", "HEAD")
    repo.git("switch", "main")
    repo.add_hook(
        repo.path,
        "pre-push",
        "#!/bin/sh\n"
        "while read local_ref local_oid remote_ref remote_oid; do\n"
        f'  if [ "$remote_ref" = refs/heads/{first} ]; then\n'
        f"    git update-ref refs/heads/{second} {new} {old} || exit 1\n"
        "  fi\n"
        "done\n",
    )

    result = repo.stack("clean", "-d", "both", expect_success=False)

    assert f"{second} changed during clean" in result.stderr
    assert repo.git("rev-parse", f"refs/heads/{second}") == new
    assert repo.config(second, "stackParent") == "main"
    assert repo.git("branch", "--list", first) == ""


def test_clean_dry_run_shows_merges_without_removing_anything(
    repo: Repo, merged_leaves: tuple[str, str], git_calls: list[GitCall]
) -> None:
    # origin/main has the merges, but the local trunk hasn't fast-forwarded.
    repo.git("fetch", "--quiet", "origin")
    checkout = repo.git("symbolic-ref", "HEAD")
    refs = repo.git("show-ref")
    remote_refs = repo.git("show-ref", cwd=repo.origin)
    config = repo.git("config", "--local", "--list")
    fetch_head = repo.path / ".git" / "FETCH_HEAD"
    fetch_before = fetch_head.read_bytes()
    cache = repo.path / ".git" / CHECK_CACHE_FILE
    cache_before = cache.read_bytes() if cache.exists() else None
    git_calls.clear()

    result = repo.stack("clean", "--dry-run", "--delete", "both", "--json")

    preview = json.loads(result.stdout.splitlines()[-1])
    assert preview["type"] == "result"
    assert "Would fast-forward main to origin/main" in preview["plan"]
    assert preview["actions"] == [
        {"branch": branch, "parent": "main", "delete_local": True, "delete_upstream": f"origin/{branch}"}
        for branch in merged_leaves
    ]
    assert preview["stop_reason"] is None
    assert not any(call[0] in {"fetch", "merge", "push", "switch", "update-ref"} or "-D" in call for call in git_calls)
    assert repo.git("show-ref") == refs
    assert repo.git("show-ref", cwd=repo.origin) == remote_refs
    assert repo.git("symbolic-ref", "HEAD") == checkout
    assert repo.git("config", "--local", "--list") == config
    assert fetch_head.read_bytes() == fetch_before
    assert (cache.read_bytes() if cache.exists() else None) == cache_before


def test_clean_dry_run_lists_cleanup_even_when_remote_has_new_commits(
    repo: Repo, merged_leaves: tuple[str, str], git_calls: list[GitCall]
) -> None:
    repo.git("pull", "--quiet", "--ff-only")
    repo.commit_on_forge("main", "d", "new upstream work\n", "move main")
    refs = repo.git("show-ref")
    git_calls.clear()

    result = repo.stack("clean", "-n", "-d", "both")

    assert result.stdout.splitlines()[0] == "checking tracked branches for cleanup"
    assert "current local and remote-tracking refs" in result.stdout
    assert "Would fast-forward" not in result.stdout
    assert "RepositoryPath" not in result.stdout
    assert not any("fetch" in call for call in git_calls)
    assert repo.git("show-ref") == refs
    for branch in merged_leaves:
        assert f"Would untrack {branch} (merged into main)" in result.stdout
        assert repo.config(branch, "stackParent") == "main"


def test_clean_dry_run_shares_patches_for_overlapping_history_walks(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    original = "".join(f"line {n}\n" for n in range(20))
    repo.commit("a", original, "common base")
    for branch, line in (("first", 2), ("second", 15)):
        repo.git("switch", "--quiet", "main")
        client.branch(branch)
        repo.commit("a", original.replace(f"line {line}\n", f"{branch}\n"), branch)
    repo.git("switch", "--quiet", "main")
    repo.git("cherry-pick", "-x", "first", "second")
    # Further edits to both hunks mean only patch history proves the branches landed.
    landed = (repo.path / "a").read_text(encoding="utf-8")
    repo.commit("a", landed.replace("first", "edited first").replace("second", "edited second"), "edit both hunks")
    git_calls.clear()

    result = repo.stack("clean", "--dry-run")

    assert "Would untrack first (merged into main)" in result.stdout
    assert "Would untrack second (merged into main)" in result.stdout
    walks = [call for call in git_calls if call[0] == "log" and "--full-diff" in call]
    assert len(walks) >= 2
    assert all("--no-patch" in call for call in walks)


def test_clean_batches_large_linear_history_path_selection(
    repo: Repo, client: StackClient, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_module, "PATCH_WALK_MIN_PATHS", 2)
    original = "".join(f"line {n}\n" for n in range(20))
    repo.commit("a", original, "common base")
    client.branch("feature")
    repo.write("a", original.replace("line 2\n", "first\n"))
    repo.write("b", "second\n")
    repo.git("add", "a", "b")
    repo.git("commit", "--quiet", "-m", "feature")
    repo.git("switch", "--quiet", "main")
    repo.git("cherry-pick", "-x", "feature")
    repo.commit("c", "irrelevant\n", "unrelated change")
    # A later edit makes tree containment insufficient on its own.
    repo.commit("a", original.replace("line 2\n", "edited first\n"), "edit the landed hunk")
    git_calls.clear()

    result = repo.stack("clean", "--dry-run")

    assert "Would untrack feature (merged into main)" in result.stdout
    assert not any(call[0] == "log" and "--full-diff" in call for call in git_calls)


def test_clean_preserves_path_simplification_at_merges(
    repo: Repo, client: StackClient, git_calls: list[GitCall], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_module, "PATCH_WALK_MIN_PATHS", 1)
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("switch", "--quiet", "-c", "side", "main")
    repo.git("cherry-pick", "-x", "feature")
    repo.git("switch", "--quiet", "main")
    repo.commit("b", "on main\n", "advance main to a distinct merge parent")
    repo.git("merge", "--quiet", "--no-ff", "-s", "ours", "side")
    git_calls.clear()

    result = repo.stack("clean", "--dry-run")

    assert "No merged branches to remove" in result.stdout
    assert any(call[0] == "log" and "--full-diff" in call for call in git_calls)


def test_clean_no_verify_skips_hook_when_deleting_merged_remote_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)
    repo.add_hook(repo.path, "pre-push", "#!/bin/sh\nexit 1\n")

    repo.stack("clean", "--delete", "remote", "--no-verify")

    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""


def test_clean_delete_remote_keeps_the_servers_default_branch(repo: Repo, client: StackClient) -> None:
    repo.git("switch", "--quiet", "main")
    client.branch("trunk")
    repo.commit("a", "trunk\n", "trunk c1")
    client.push()
    repo.merge_on_forge("trunk", delete_branch=False)
    # The server's default branch is now trunk, but the clone's origin/HEAD
    # still says main, which fetch doesn't change.
    repo.git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=repo.origin)
    repo.git("remote", "set-head", "origin", "main")
    repo.git("switch", "--quiet", "main")

    repo.stack("clean", "-d", "remote")

    repo.assert_untracked("trunk")
    assert repo.git("branch", "--list", "trunk", cwd=repo.origin) != ""


def test_clean_delete_remote_refuses_without_the_servers_default_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)
    # A HEAD that isn't a branch says nothing about which branch is the default.
    repo.git("update-ref", "--no-deref", "HEAD", repo.git("rev-parse", "main", cwd=repo.origin), cwd=repo.origin)
    repo.git("switch", "--quiet", "main")

    result = repo.stack("clean", "-d", "remote", expect_success=False)

    assert "can't determine origin's default branch" in result.stderr
    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) != ""


def test_clean_refuses_a_merged_branch_whose_remote_branch_has_unseen_merges(repo: Repo, client: StackClient) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature c1")
    local = repo.git("rev-parse", "feature")
    client.push()
    repo.squash_merge_on_forge("feature", delete_branch=False)
    # Then someone merges main into the remote branch, with a change that's in
    # neither.
    repo.git("switch", "--quiet", "-C", "feature", "origin/feature", cwd=repo.forge)
    repo.merge_with_an_edit("origin/main", "d", "resolved\n", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "feature", cwd=repo.forge)
    repo.git("switch", "--quiet", "main")

    result = repo.stack("clean", "-d", "both", expect_success=False)

    assert "feature's upstream contains unseen merge commits" in result.stderr
    assert repo.config("feature", "stackParent") == "main"
    assert repo.git("rev-parse", "feature") == local
    assert repo.git("show", "feature:d", cwd=repo.origin) == "resolved"


def test_clean_keeps_tracking_reverted_branch(repo: Repo, client: StackClient, emitted: list[events.Event]) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.revert_on_forge("HEAD")

    client.clean()

    assert events.Reverted("pr1", "main", (repo.git("rev-parse", "main"),), ("pr2",)) in emitted
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.config("pr2", "stackParent") == "pr1"


def test_clean_ignore_revert_untracks_reverted_branch_as_merged(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.revert_on_forge("HEAD")

    client.clean(ignore_reverts=["pr1"])

    repo.assert_untracked("pr1")
    assert repo.config("pr2", "stackParent") == "main"


def test_clean_ignore_revert_refuses_branch_with_no_revert_to_ignore(repo: Repo, client: StackClient) -> None:
    repo.make_stack()

    with pytest.raises(StackError, match="there's no revert of nope to ignore in any stack"):
        client.clean(ignore_reverts=["nope"])


@pytest.mark.parametrize(
    ("checkout", "delete"),
    [
        ("main", None),  # a root, which clean fast-forwards
        ("pr3", Delete.LOCAL),  # a tracked branch, which clean could delete
        ("pr3", Delete.BOTH),
    ],
)
def test_clean_refuses_uncommitted_changes_it_could_get_in_the_way_of(
    repo: Repo, client: StackClient, checkout: str, delete: Delete | None
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("switch", "--quiet", checkout)
    repo.write("a", "uncommitted\n")

    with pytest.raises(StackError, match="uncommitted changes"):
        client.clean(delete=delete)

    assert repo.config("pr1", "stackParent") == "main"


@pytest.mark.parametrize(
    ("checkout", "delete"),
    [
        ("pr3", None),  # tracked, but not deleted
        ("feature", Delete.LOCAL),  # neither a root nor tracked
    ],
)
def test_clean_runs_with_uncommitted_changes_it_doesnt_touch(
    repo: Repo, client: StackClient, checkout: str, delete: Delete | None
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("switch", "--quiet", "-C", "feature", "pr3")
    repo.git("switch", "--quiet", checkout)
    repo.write("c", "uncommitted\n")

    client.clean(delete=delete)

    assert not repo.config_exists("pr1", "stackParent")
    assert repo.git("branch", "--show-current") == checkout
    assert (repo.path / "c").read_text() == "uncommitted\n"


def test_clean_says_how_to_move_a_branch_off_a_deleted_parent(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("switch", "--quiet", "pr3")
    repo.git("branch", "--quiet", "-D", "pr1")
    base = repo.config("pr2", "stackBase")

    client.clean()

    assert events.ParentMissing("pr2", "pr1", base) in emitted
    assert message(events.ParentMissing("pr2", "pr1", base)) == (
        "skipping pr2: its parent pr1 doesn't exist. If pr1 was merged, move pr2 onto the branch it was "
        f"merged into with `git stack track <parent> pr2 --base {base[:12]}`"
    )
    client.track("main", ["pr2"], base=base[:12])
    client.sync()
    repo.assert_stacked("pr2", "main", ["pr2 c1"])


def test_clean_delete_remote_prints_no_machine_report(repo: Repo) -> None:
    repo.make_stack()
    repo.stack("push")
    repo.merge_on_forge("pr1", delete_branch=False)

    result = repo.stack("clean", "--delete", "remote")

    assert "\t" not in result.stdout
    assert "[deleted]" not in result.stdout


def test_clean_delete_remote_with_a_failing_hook_shows_its_output_once(repo: Repo) -> None:
    repo.make_stack()
    repo.stack("push")
    repo.merge_on_forge("pr1", delete_branch=False)
    repo.add_hook(repo.path, "pre-push", "#!/bin/sh\necho HOOK-STDOUT\nexit 1\n")

    result = repo.stack("clean", "--delete", "remote")

    assert result.stdout.count("HOOK-STDOUT") == 1
    assert repo.git("branch", "--list", "pr1", cwd=repo.origin).strip() == "pr1"
