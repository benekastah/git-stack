"""tests/operations.py: declaring how many git and gh operations a test (or a block of it) runs."""

import os
import threading
import warnings
from typing import Any

import pytest

from tests import helpers, operations
from tests.helpers import FakeGitHub, InProcessGh, Repo
from tests.operations import (
    TRACE_PARENT_VARIABLE,
    TRACE_VARIABLE,
    UnderBudget,
    expect_operations,
    subcommand,
)


def list_worktrees(repo: Repo) -> None:
    """A git process: `git worktree list`, which libgit2 can't answer."""
    repo.client.git.worktree_paths()


def check_status(repo: Repo) -> None:
    """A git process: `git status`."""
    repo.client.git.has_changes()


LOOKUP = ["api", "graphql", "-f", "query=pullRequests(baseRefName: $base, states: MERGED", "-f", "base=main"]
"""A gh command the fake answers."""


def run_gh() -> None:
    InProcessGh().run(["gh", *LOOKUP], capture_output=True)


def test_a_with_block_counts_the_git_processes_it_starts(repo: Repo) -> None:
    with expect_operations(git=2) as operations:
        list_worktrees(repo)
        check_status(repo)

    # Whole commands, with the directory git is run in, so a test can say which command ran.
    assert operations.git == [
        ["-C", str(repo.path), "worktree", "list", "--porcelain", "-z"],
        ["-C", str(repo.path), "--no-optional-locks", "status", "--porcelain=v2", "-z", "--untracked-files=normal"],
    ]
    assert operations.gh == []


def test_a_with_block_counts_the_gh_commands_it_runs(repo: Repo, gh: FakeGitHub) -> None:
    with expect_operations(git=0, gh=2) as operations:
        run_gh()
        run_gh()

    assert operations.gh == [LOOKUP, LOOKUP]
    assert operations.git == []


def test_a_with_block_counts_nothing_before_or_after_it(repo: Repo) -> None:
    list_worktrees(repo)
    with expect_operations(git=1):
        list_worktrees(repo)
    list_worktrees(repo)


def test_gh_defaults_to_none(repo: Repo, gh: FakeGitHub) -> None:
    with pytest.raises(AssertionError, match="ran 1 gh command, 0 allotted"), expect_operations(git=0):
        run_gh()


@pytest.mark.parametrize("allotted", [1, 0])
def test_more_git_processes_than_allotted_fails_and_lists_them(repo: Repo, allotted: int) -> None:
    with pytest.raises(AssertionError) as failure, expect_operations(git=allotted):
        list_worktrees(repo)
        check_status(repo)

    message = str(failure.value)
    assert f"ran 2 git processes, {allotted} allotted" in message
    assert "git worktree list --porcelain -z" in message
    assert "git --no-optional-locks status --porcelain=v2 -z --untracked-files=normal" in message


def test_fewer_git_processes_than_allotted_warns_to_lower_the_number(repo: Repo) -> None:
    @expect_operations(git=3)
    def two() -> None:
        list_worktrees(repo)
        check_status(repo)

    with pytest.warns(UnderBudget, match="ran 2 of the 3 git processes allotted: lower the number to 2"):
        two()


def test_exactly_the_allotted_number_is_silent(repo: Repo, gh: FakeGitHub) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with expect_operations(git=1, gh=1):
            list_worktrees(repo)
            run_gh()


def test_fewer_gh_commands_than_allotted_warns_to_lower_the_number(repo: Repo, gh: FakeGitHub) -> None:
    with (
        pytest.warns(UnderBudget, match="ran 1 of the 2 gh commands allotted: lower the number to 1"),
        expect_operations(git=0, gh=2),
    ):
        run_gh()


def test_more_gh_commands_than_allotted_fails_and_lists_them(repo: Repo, gh: FakeGitHub) -> None:
    with pytest.raises(AssertionError) as failure, expect_operations(git=0, gh=1):
        run_gh()
        run_gh()

    assert "ran 2 gh commands, 1 allotted" in str(failure.value)
    assert "gh api graphql -f 'query=pullRequests(baseRefName: $base, states: MERGED' -f base=main" in str(
        failure.value
    )


def test_it_does_not_hide_an_error_in_the_block(repo: Repo) -> None:
    with pytest.raises(ValueError, match="in the block"), expect_operations(git=5):
        raise ValueError("in the block")


def test_nested_blocks_each_count_what_ran_inside_them(repo: Repo) -> None:
    with expect_operations(git=3):
        list_worktrees(repo)
        with expect_operations(git=2):
            check_status(repo)
            list_worktrees(repo)


def test_it_counts_git_processes_started_in_other_threads(repo: Repo) -> None:
    # git-stack checks each branch's status from worker threads.
    with expect_operations(git=2):
        threads = [threading.Thread(target=list_worktrees, args=(repo,)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()


# As the performance tests use it: on the test itself, which pytest still gives its fixtures and
# parameters, and runs once for each.
@pytest.mark.parametrize("name", ["first", "second"])
@expect_operations(git=1)
def test_the_decorator_leaves_a_tests_fixtures_and_parameters_alone(repo: Repo, name: str) -> None:
    list_worktrees(repo)


def test_the_decorator_checks_each_call_afresh(repo: Repo) -> None:
    # Calling it twice must count one each time, not two the second time.
    @expect_operations(git=1)
    def once() -> None:
        list_worktrees(repo)

    once()
    once()


def test_the_decorator_fails_the_test_that_runs_a_different_number(repo: Repo) -> None:
    @expect_operations(git=1)
    def twice() -> None:
        list_worktrees(repo)
        list_worktrees(repo)

    with pytest.raises(AssertionError, match="ran 2 git processes, 1 allotted"):
        twice()


def test_a_with_block_counts_the_git_processes_of_a_git_stack_process(repo: Repo) -> None:
    # The stack is made before the block, so that what it takes isn't counted.
    repo.make_stack()

    # The library asks git for the paths of a stopped operation's files, and the refs.
    with expect_operations(git=2) as operations:
        repo.stack_process("parent")

    assert [subcommand(command)[0] for command in operations.git] == ["rev-parse", "for-each-ref"]
    assert all(command[0] == "-C" for command in operations.git)


def test_a_git_stack_process_runs_the_same_git_processes_as_one_in_this_process(repo: Repo) -> None:
    # The two ways of counting must agree, or the counts in tests that use one mean nothing for
    # the others.
    repo.make_stack()
    with expect_operations(git=2) as here:
        repo.stack("parent")

    with expect_operations(git=2) as separate:
        repo.stack_process("parent")

    # The same commands, whole: both are given the repository as the same `-C <path>`.
    assert separate.git == here.git


def test_a_with_block_counts_the_gh_commands_of_a_git_stack_process(repo: Repo, gh: FakeGitHub) -> None:
    repo.make_stack()

    with expect_operations(git=13, gh=7) as operations:
        repo.stack_process("push", "--prs")

    # The process opened the three pull requests in one GraphQL mutation on stdin, and gave them
    # their descriptions in another.
    assert len(gh.load()["prs"]) == 3
    assert [command[:2] + command[-2:] for command in operations.gh].count(["api", "graphql", "--input", "-"]) == 2


def test_only_what_git_stack_starts_is_counted_not_what_git_starts_for_it(repo: Repo) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")

    with expect_operations(git=22) as operations:
        repo.stack_process("restack")

    # pr2 and pr3 are rebased by one `git rebase`, which runs `git notes copy` itself.
    ran = [subcommand(command)[0] for command in operations.git]
    assert [name for name in ran if name in ("rebase", "notes")] == ["rebase"]


def test_the_tests_own_git_is_not_counted_in_a_block_with_a_git_stack_process(repo: Repo) -> None:
    repo.make_stack()

    # Only the new process is traced, so this status isn't one of the 2.

    with expect_operations(git=2):
        repo.git("status", "--porcelain")
        repo.stack_process("parent")


def test_nested_blocks_each_count_a_git_stack_process(repo: Repo) -> None:
    repo.make_stack()

    with expect_operations(git=2), expect_operations(git=2):
        repo.stack_process("parent")


@pytest.mark.usefixtures("separate_processes")
def test_a_performance_test_cant_run_git_stack_in_this_process(repo: Repo) -> None:
    repo.make_stack()

    with pytest.raises(pytest.fail.Exception, match="stack_process"):
        repo.stack("parent")

    assert repo.stack_process("parent").stdout == "pr2\n"


def test_a_block_that_ends_first_doesnt_end_an_equal_one_around_it(repo: Repo) -> None:
    # Both are empty when the inner one ends, so equal; the outer one must still be recording.
    with expect_operations(git=1):
        with expect_operations(git=0):
            pass
        list_worktrees(repo)


def test_only_the_git_stack_process_gets_the_trace_variable(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.make_stack()
    environments: list[dict[str, str] | None] = []
    start: Any = helpers.start_process

    def spy(*args: Any, **kwargs: Any) -> Any:
        # As the process starts, when it would inherit this process's environment: a variable set
        # here for the length of the call and restored after would be caught by nothing later.
        assert TRACE_VARIABLE not in os.environ
        environments.append(kwargs.get("env"))
        return start(*args, **kwargs)

    # What `stack_process` starts the process with (see tests/helpers.py's run_process).
    monkeypatch.setattr(helpers, "start_process", spy)

    with expect_operations(git=2):
        repo.stack_process("parent")

    # And not left in it after, for every later process this one starts to inherit.
    assert TRACE_VARIABLE not in os.environ
    (child,) = environments
    assert child is not None
    assert TRACE_VARIABLE in child


def test_a_trace_session_inherited_from_the_test_run_doesnt_hide_git_stacks_processes(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    # As if the tests were run by a git with trace2 on: every process then has a parent session, and
    # so a `/` in its own, which is what marks one that git started for git-stack.
    monkeypatch.setenv(TRACE_PARENT_VARIABLE, "20260101T000000Z-H0-P0")

    # Counted, not just allotted: counting none would only warn.
    with expect_operations(git=2) as ran:
        repo.stack_process("parent")
    assert len(ran.git) == 2


def test_a_block_records_how_long_it_took_and_is_reported_once_it_finishes(repo: Repo) -> None:
    operations.FINISHED.clear()

    with expect_operations(git=1) as ran:
        list_worktrees(repo)

    assert ran.seconds > 0
    assert [ran] == operations.FINISHED


def test_a_block_that_failed_is_not_reported(repo: Repo) -> None:
    operations.FINISHED.clear()

    # One more process than allotted.
    with pytest.raises(AssertionError), expect_operations(git=0):
        list_worktrees(repo)

    assert operations.FINISHED == []


def test_a_block_that_ran_fewer_than_allotted_is_reported(repo: Repo) -> None:
    operations.FINISHED.clear()

    with pytest.warns(operations.UnderBudget), expect_operations(git=2) as ran:
        list_worktrees(repo)

    assert [ran] == operations.FINISHED
