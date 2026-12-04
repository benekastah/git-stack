"""How many git processes the commands that rewrite branches locally run, at several stack sizes.

Each command is a `git stack` process of its own, in a repository of its own, so nothing is
cached in Python, or left by another test, to skew a count. The counts that grow with the stack
are declared per size, so a change in how they grow shows."""

import pytest

from tests.helpers import Repo, assert_chain_stacked, chain_tips
from tests.operations import expect_operations

pytestmark = pytest.mark.usefixtures("separate_processes")

# Each count below is for a stack of 1, 3 and 10 branches (the `chain` fixture), keyed by its
# size and with the formula that fits all three. A formula is how the count grows, so a change
# to it, not just to the number, shows up in review.
#
# Restacking replays the branches above the one that changed in one `git rebase` of the last of them.
# What's left for each branch of that chain is writing its base; 20 processes are shared: the record
# of where each was (a write before and one after, and the config read again after the first, which
# the refs read after the rebase need), and the checks and reads of any restack (20 + the branches
# above the one that changed). A stack of one only checks its base.
RESTACK_BEHIND = {1: 3, 3: 20, 10: 27}
# Every branch has a commit of its own that git-stack didn't make, so none of them has a remembered
# check of whether it has landed in its parent: the checks of all the branches are asked together.
# What grows is the rebase of each (they don't follow one another in history, so aren't one chain) and
# its writes.
RESTACK_EACH_CHANGED = {1: 3, 3: 15, 10: 43}
# The ancestry of an up-to-date stack is checked in process.
RESTACK_UP_TO_DATE = {1: 3, 3: 3, 10: 3}
# Pull and clean end by printing the stack, asking `git config --get-colorbool` whether to color it.
PULL_NOTHING = {1: 6, 3: 6, 10: 6}
CLEAN_NOTHING = {1: 5, 3: 5, 10: 5}
# Renaming moves what's recorded for the branch, and rewrites the parent (recorded by name) of the
# branch stacked directly on it, but not that of the ones above that: so it grows from 1 branch to 2,
# not after.
RENAME_BOTTOM = {1: 7, 3: 8, 10: 8}
RENAME_TOP = {1: 7, 3: 7, 10: 7}
UNTRACK_TOP = {1: 4, 3: 4, 10: 4}
# Untracking every branch: 1 + 3 * branches.
UNTRACK_ALL = {1: 3, 3: 7, 10: 21}


def commit_to_bottom(repo: Repo) -> None:
    """A commit on the lowest branch, which the ones above it have to be restacked onto: every
    other branch in the stack is then behind its parent."""
    # `switch` rather than a stack command, since the point is a change git-stack didn't make.
    repo.git("switch", "--quiet", "chain1")
    repo.write("extra.txt", "extra\n")
    repo.git("add", "extra.txt")
    repo.git("commit", "--quiet", "-m", "extra")


def test_restack_replays_each_branch_above_a_change(repo: Repo, chain: list[str]) -> None:
    commit_to_bottom(repo)

    with expect_operations(git=RESTACK_BEHIND[len(chain)]):
        repo.stack_process("restack")

    # Every branch above the one that changed has it in its history now.
    assert_chain_stacked(repo, chain)


def test_restack_replays_a_stack_each_of_whose_branches_changed(repo: Repo, chain: list[str]) -> None:
    for branch in chain:
        repo.git("switch", "--quiet", branch)
        repo.write(f"{branch}-extra.txt", "extra\n")
        repo.git("add", f"{branch}-extra.txt")
        repo.git("commit", "--quiet", "-m", f"extra on {branch}")

    with expect_operations(git=RESTACK_EACH_CHANGED[len(chain)]):
        repo.stack_process("restack")

    assert_chain_stacked(repo, chain)


def test_restack_checks_each_branch_of_an_up_to_date_stack(repo: Repo, chain: list[str]) -> None:
    # Nothing is changed after the chain's made, so no branch needs replaying: this is only the checking.
    before = chain_tips(repo, chain)

    with expect_operations(git=RESTACK_UP_TO_DATE[len(chain)]):
        repo.stack_process("restack")

    assert chain_tips(repo, chain) == before


def test_pull_with_nothing_to_pull(repo: Repo, chain: list[str]) -> None:
    # Pushed, so each branch has an upstream to compare with (the origin has nothing new for it).
    repo.client.push()
    before = chain_tips(repo, chain)

    with expect_operations(git=PULL_NOTHING[len(chain)]):
        repo.stack_process("pull")

    assert chain_tips(repo, chain) == before
    assert_chain_stacked(repo, chain)


def test_clean_with_nothing_merged(repo: Repo, chain: list[str]) -> None:
    with expect_operations(git=CLEAN_NOTHING[len(chain)]):
        repo.stack_process("clean")

    # Nothing merged, so every branch is still there and tracked.
    assert_chain_stacked(repo, chain)


def test_rename_the_bottom_branch(repo: Repo, chain: list[str]) -> None:
    # `rename` renames the branch you're on, and the bottom one has the others stacked on it, which
    # is recorded by name, so they have to be updated too.
    repo.git("switch", "--quiet", "chain1")

    with expect_operations(git=RENAME_BOTTOM[len(chain)]):
        repo.stack_process("rename", "renamed")

    assert repo.git("branch", "--list", "chain1") == ""
    assert_chain_stacked(repo, ["renamed", *chain[1:]])


def test_rename_the_top_branch(repo: Repo, chain: list[str]) -> None:
    with expect_operations(git=RENAME_TOP[len(chain)]):
        repo.stack_process("rename", "renamed")

    assert repo.git("branch", "--list", chain[-1]) == ""
    assert_chain_stacked(repo, [*chain[:-1], "renamed"])


def test_untrack_the_top_branch(repo: Repo, chain: list[str]) -> None:
    before = chain_tips(repo, chain)

    with expect_operations(git=UNTRACK_TOP[len(chain)]):
        repo.stack_process("untrack")

    assert not repo.config_exists(chain[-1], "stackParent")
    assert_chain_stacked(repo, chain[:-1])
    # Untracked, not deleted: the branch is where it was.
    assert chain_tips(repo, chain) == before


def test_untrack_every_branch(repo: Repo, chain: list[str]) -> None:
    # A glob (git-stack expands it, not the shell: it's quoted for that), like `untrack 'fix-*'`.
    before = chain_tips(repo, chain)

    with expect_operations(git=UNTRACK_ALL[len(chain)]):
        repo.stack_process("untrack", "chain*")

    assert not any(repo.config_exists(branch, "stackParent") for branch in chain)
    assert chain_tips(repo, chain) == before


# `push` of a stack already on the remote, after the stack was rewritten locally (a commit on the
# bottom, restacked): 6 processes for any size (the refs, the remote's URLs and default branch, the
# push, the refs again and the colour query); the config it records is written in process.
PUSH_REWRITTEN = {1: 7, 3: 7, 10: 7}
# `push` after GitHub's "Rebase stack" rebased the pushed stack on the remote: each branch is moved
# to its upstream and has its base, pulled tip and upstream recorded. One batch reads the histories
# used to identify and verify the rebases, but the tree comparisons still replay each branch.
PUSH_AFTER_REMOTE_REBASE = {1: 19, 3: 32, 10: 74}
# `push --group` of 2 and 5 stacks of two branches, each pushed before `main` moved on: each stack's
# bottom branch is classified against the new `main`.
PUSH_GROUP_MAIN_MOVED = {2: 17, 5: 26}


def test_push_after_a_local_rewrite(repo: Repo, chain: list[str]) -> None:
    repo.client.push()
    commit_to_bottom(repo)
    repo.client.restack()
    repo.git("switch", "--quiet", chain[-1])

    with expect_operations(git=PUSH_REWRITTEN[len(chain)]):
        repo.stack_process("push")

    assert {b: repo.git("rev-parse", b, cwd=repo.origin) for b in chain} == chain_tips(repo, chain)


def test_push_after_the_remote_rebased_the_stack(repo: Repo, chain: list[str]) -> None:
    repo.client.push()
    repo.commit_on_forge("main", "d", "main\n", "main c1")
    repo.rebase_stack_on_forge(*chain)
    rebased = {b: repo.git("rev-parse", b, cwd=repo.origin) for b in chain}

    with expect_operations(git=PUSH_AFTER_REMOTE_REBASE[len(chain)]):
        repo.stack_process("push")

    # Taken from the remote, not pushed over it.
    assert chain_tips(repo, chain) == rebased
    assert {b: repo.git("rev-parse", b, cwd=repo.origin) for b in chain} == rebased
    parent_tips = [repo.git("rev-parse", "origin/main"), *(rebased[b] for b in chain[:-1])]
    assert [repo.config(b, "stackBase") for b in chain] == parent_tips


@pytest.mark.parametrize("count", [2, 5])
def test_push_a_group_whose_main_moved(repo: Repo, count: int) -> None:
    stacks = [(f"lower-{i}", f"upper-{i}") for i in range(count)]
    for lower, upper in stacks:
        repo.git("switch", "--quiet", "main")
        for name in (lower, upper):
            repo.client.branch(name)
            repo.write(f"{name}.txt", f"{name}\n")
            repo.git("add", f"{name}.txt")
            repo.git("commit", "--quiet", "-m", name)
    repo.client.group_add("work", [lower for lower, _ in stacks])
    repo.client.push(groups=["work"])
    repo.git("switch", "--quiet", "main")
    repo.write("main-moved.txt", "main moved\n")
    repo.git("add", "--", "main-moved.txt")
    repo.git("commit", "--quiet", "-m", "main moves")

    with expect_operations(git=PUSH_GROUP_MAIN_MOVED[count]):
        repo.stack_process("push", "--group", "work")

    # Still pushed where it was: they weren't restacked, so there was nothing new to push.
    assert all(repo.git("rev-parse", b, cwd=repo.origin) == repo.git("rev-parse", b) for pair in stacks for b in pair)
