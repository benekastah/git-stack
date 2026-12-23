"""git_stack.handoff: a command's code, its plan executed once."""

import threading

import pytest
from git_client import Git, Revisions
from git_client.plan import ExecutionException, Map, Plan, RevCount, RevParse

from git_stack.handoff import HandOff
from tests.helpers import Repo


def counting_executions(monkeypatch: pytest.MonkeyPatch) -> list[Plan]:
    """The plans executed for real outside another's execution (a boundary's body runs inside one)."""
    executed: list[Plan] = []
    depth = threading.local()
    execute = Plan.execute

    def count(plan: Plan, *, dry_run: bool = False) -> None:
        if not dry_run and not getattr(depth, "value", 0):
            executed.append(plan)
        depth.value = getattr(depth, "value", 0) + 1
        try:
            execute(plan, dry_run=dry_run)
        finally:
            depth.value -= 1

    monkeypatch.setattr(Plan, "execute", count)
    return executed


def test_a_command_executing_its_plan_in_checkpoints_executes_one_plan_once(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = Git(repo.path)
    hand_off = HandOff(git)
    executed = counting_executions(monkeypatch)

    def command(plan: Plan) -> tuple[str | None, str | None]:
        first = plan.add(RevParse("main"))
        plan.execute()
        # The second read is asked once the first has answered, as a checkpoint would.
        second = plan.add(RevParse(first.get() or ""))
        plan.execute()
        return first.get(), second.get()

    tip = repo.git("rev-parse", "main")
    assert hand_off.run(command) == (tip, tip)
    assert executed == [hand_off.plan]


def test_a_failed_read_raises_where_the_command_executes_as_a_plan_would(repo: Repo) -> None:
    hand_off = HandOff(Git(repo.path))
    handled: list[bool] = []

    def command(plan: Plan) -> None:
        # A failure a handler takes isn't raised, as Plan.execute doesn't raise it either.
        tolerated = plan.add(RevCount(Revisions("refs/heads/nonexistent")).on_failure(lambda _: True))
        plan.execute()
        handled.append(tolerated.error is not None)
        plan.add(RevCount(Revisions("refs/heads/nonexistent")))
        plan.execute()

    with pytest.raises(ExecutionException):
        hand_off.run(command)
    assert handled == [True]


def test_what_the_command_raises_is_raised_by_run(repo: Repo) -> None:
    hand_off = HandOff(Git(repo.path))

    def command(plan: Plan) -> None:
        plan.add(RevParse("main"))
        plan.execute()
        raise ValueError("decided against it")

    with pytest.raises(ValueError, match="decided against it"):
        hand_off.run(command)


def test_an_interrupted_execution_lets_the_command_unwind_first(repo: Repo) -> None:
    """A Ctrl-C reaches the plan's thread: the command raises it where it waits, and what it runs as it
    unwinds runs in a plan of its own."""
    hand_off = HandOff(Git(repo.path))
    unwound: list[tuple[str | None, bool]] = []
    plan_thread = threading.current_thread()

    def interrupt() -> None:
        assert threading.current_thread() is plan_thread
        raise KeyboardInterrupt

    def command(plan: Plan) -> None:
        try:
            plan.add(Map(interrupt))
            plan.execute()
        finally:
            recovery = plan.add(RevParse("main"))
            plan.execute()
            unwound.append((recovery.get(), threading.current_thread() is plan_thread))

    with pytest.raises(KeyboardInterrupt):
        hand_off.run(command)
    assert unwound == [(repo.git("rev-parse", "main"), False)]
