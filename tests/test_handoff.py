"""git_stack.handoff: a command's code, its plan executed once."""

import _thread
import signal
import threading
import time
from collections.abc import Callable, Iterator

import pytest
from git_client import Git, RefUpdate, Revisions
from git_client.plan import ExecutionException, Map, Plan, PlanError, RevCount, RevParse, UpdateRef

from git_stack.handoff import ROUND_REFUSAL, HandOff
from tests.helpers import PROCESS_TIMEOUT, Repo


@pytest.fixture
def sigint_raises() -> Iterator[Callable[[type[BaseException]], None]]:
    """Make a SIGINT (which _thread.interrupt_main sends) raise what the test says, so the interrupt tests
    test something where they run with SIGINT ignored (under nohup, in a background job)."""
    previous = signal.getsignal(signal.SIGINT)

    def raising(stop: type[BaseException]) -> None:
        def handler(signum: int, frame: object) -> None:
            del signum, frame
            raise stop

        signal.signal(signal.SIGINT, handler)

    yield raising
    signal.signal(signal.SIGINT, previous)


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


def test_what_stops_the_execution_is_raised_where_the_command_waits_and_it_unwinds_alone(repo: Repo) -> None:
    """Raised in the plan's thread (a misused plan, here a Map's interrupt): the command raises it where it
    waits, and what it runs as it unwinds runs in a plan of its own, in its own thread."""
    hand_off = HandOff(Git(repo.path))
    unwound: list[tuple[str | None, bool]] = []
    command_thread = threading.current_thread()

    def interrupt() -> None:
        assert threading.current_thread() is not command_thread
        raise KeyboardInterrupt

    def command(plan: Plan) -> None:
        try:
            plan.add(Map(interrupt))
            plan.execute()
        finally:
            recovery = plan.add(RevParse("main"))
            plan.execute()
            unwound.append((recovery.get(), threading.current_thread() is command_thread))

    with pytest.raises(KeyboardInterrupt):
        hand_off.run(command)
    assert unwound == [(repo.git("rev-parse", "main"), True)]


def test_reads_after_a_dry_run_all_run(repo: Repo) -> None:
    """A dry run's nodes are freed once it's done; a node made after them is still a new one."""
    hand_off = HandOff(Git(repo.path))

    def command(plan: Plan) -> list[str | None]:
        found: list[str | None] = []
        for _ in range(50):
            plan.add(RevParse("main"))
            plan.execute(dry_run=True)
            read = plan.add(RevParse("main"))
            plan.execute()
            found.append(read.get())
        return found

    assert hand_off.run(command) == [repo.git("rev-parse", "main")] * 50


def test_a_node_reading_an_earlier_rounds_node_is_refused_where_it_is_added(repo: Repo) -> None:
    hand_off = HandOff(Git(repo.path))

    def command(plan: Plan) -> None:
        first = plan.add(RevParse("main"))
        plan.execute()
        plan.add(Map(lambda tip: tip, first))
        plan.execute()

    with pytest.raises(PlanError, match="only nodes of its own round"):
        hand_off.run(command)


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_a_ctrl_c_as_a_round_runs_waits_for_the_round_even_if_interrupted_again(
    repo: Repo, stop: type[BaseException], sigint_raises: Callable[[type[BaseException]], None]
) -> None:
    """The command holds the lock: nothing of the execution runs beside it once it unwinds."""
    sigint_raises(stop)
    hand_off = HandOff(Git(repo.path))
    round_over = threading.Event()

    def slow_round() -> None:
        # A Ctrl-C as the round runs, and another while the command waits for it to end.
        _thread.interrupt_main()
        time.sleep(0.2)
        _thread.interrupt_main()
        time.sleep(0.2)
        round_over.set()

    def command(plan: Plan) -> None:
        plan.add(Map(slow_round))
        plan.execute()

    with pytest.raises(stop):
        hand_off.run(command)
    assert round_over.is_set()


def test_a_ctrl_c_while_the_command_runs_is_raised_where_it_is(
    repo: Repo, sigint_raises: Callable[[type[BaseException]], None]
) -> None:
    """In its own code, as before the hand-off (an integration build in another client's plan, say)."""
    sigint_raises(KeyboardInterrupt)
    hand_off = HandOff(Git(repo.path))
    reached: list[str] = []

    def command(plan: Plan) -> None:
        try:
            _thread.interrupt_main()
            time.sleep(1)
        except KeyboardInterrupt:
            reached.append("interrupted")
            raise
        plan.add(RevParse("main"))
        plan.execute()
        reached.append("went on")

    with pytest.raises(KeyboardInterrupt):
        hand_off.run(command)
    assert reached == ["interrupted"]
    assert hand_off._plan_thread is not None and not hand_off._plan_thread.is_alive()  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("through", ["map", "input", "expansion"])
def test_a_node_reading_an_earlier_rounds_node_at_any_depth_is_refused(repo: Repo, through: str) -> None:
    hand_off = HandOff(Git(repo.path))

    def command(plan: Plan) -> None:
        first = RevParse("main")
        if through == "input":
            # The earlier round ran it as a Map's input, never added itself.
            plan.add(Map(lambda tip: tip, first))
        elif through == "expansion":
            # The earlier round's Map added it.
            plan.add(Map(lambda: first, adds_writes=True))
        else:
            plan.add(first)
        plan.execute()
        # Read through a Map of this round.
        plan.add(Map(lambda tip: tip, Map(lambda tip: tip, first)))
        plan.execute()

    with pytest.raises(PlanError, match="only nodes of its own round") as refused:
        hand_off.run(command)
    # From py-git-client's refusal, which says where it was.
    assert isinstance(refused.value.__cause__, PlanError)
    assert ROUND_REFUSAL in str(refused.value.__cause__)


def test_a_node_an_earlier_round_ran_is_not_added_again(repo: Repo) -> None:
    hand_off = HandOff(Git(repo.path))

    def command(plan: Plan) -> str | None:
        first = RevParse("main")
        plan.add(Map(lambda tip: tip, first))
        plan.execute()
        # As a plan takes a node it has, whether it was added or read.
        plan.add(first)
        plan.execute()
        return first.get()

    assert hand_off.run(command) == repo.git("rev-parse", "main")


def test_a_second_interrupt_while_the_execution_is_told_to_end_still_waits_for_it(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    hand_off = HandOff(Git(repo.path))
    queue_ = hand_off._to_plan  # pyright: ignore[reportPrivateUsage] -- where the second interrupt lands
    put = queue_.put
    interrupted = False

    def interrupted_once(item: object) -> None:
        nonlocal interrupted
        if not interrupted and not hasattr(item, "nodes"):
            interrupted = True
            raise KeyboardInterrupt
        put(item)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(queue_, "put", interrupted_once)

    def command(plan: Plan) -> None:
        plan.add(RevParse("main"))
        plan.execute()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        hand_off.run(command)
    assert interrupted
    assert hand_off._plan_thread is not None and not hand_off._plan_thread.is_alive()  # pyright: ignore[reportPrivateUsage]


def test_another_plan_error_is_raised_as_it_is(repo: Repo) -> None:
    hand_off = HandOff(Git(repo.path))

    def misused() -> None:
        raise PlanError("misused otherwise")

    def command(plan: Plan) -> None:
        plan.add(Map(misused))
        plan.execute()

    with pytest.raises(PlanError, match="misused otherwise") as raised:
        hand_off.run(command)
    assert "own round" not in str(raised.value)


def test_what_the_command_raises_as_it_unwinds_from_a_stop_is_raised(repo: Repo) -> None:
    """The command's code is in charge, as any code that catches what stops it."""
    hand_off = HandOff(Git(repo.path))

    def stopping() -> None:
        raise KeyboardInterrupt

    def command(plan: Plan) -> None:
        try:
            plan.add(Map(stopping))
            plan.execute()
        except KeyboardInterrupt:
            raise PlanError("unrelated, while unwinding") from None

    with pytest.raises(PlanError, match="unrelated, while unwinding"):
        hand_off.run(command)


def test_a_ctrl_c_as_a_round_runs_starts_no_more_of_its_git_and_runs_the_unwinding_alone(
    repo: Repo, sigint_raises: Callable[[type[BaseException]], None]
) -> None:
    """As Plan.execute stops at a Ctrl-C: the round's later writes aren't made, and what the command runs
    as it unwinds runs, in a plan of its own, with what it asked for."""
    sigint_raises(KeyboardInterrupt)
    hand_off = HandOff(Git(repo.path))
    main = repo.git("rev-parse", "main")
    unwound: list[str | None] = []

    def interrupted() -> None:
        _thread.interrupt_main()
        # Till the command has seen it, before the round's next node would start.
        wait_until(lambda: hand_off.git.stopping is not None and hand_off.git.stopping())

    def command(plan: Plan) -> None:
        try:
            plan.add(Map(interrupted))
            plan.add(UpdateRef(RefUpdate("refs/heads/after-the-interrupt", main)))
            plan.execute()
        finally:
            recovery = plan.add(RevParse("main"))
            plan.execute()
            unwound.append(recovery.get())

    with pytest.raises(KeyboardInterrupt):
        hand_off.run(command)
    assert unwound == [main]
    assert repo.git("branch", "--list", "after-the-interrupt") == ""


def test_a_ctrl_c_as_a_round_runs_stops_its_git_again_at_each_ctrl_c(
    repo: Repo, sigint_raises: Callable[[type[BaseException]], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """For a git that ignores one: py-git-client kills what it asks to stop once it has had its time."""
    sigint_raises(KeyboardInterrupt)
    hand_off = HandOff(Git(repo.path))
    stops: list[int] = []
    monkeypatch.setattr(hand_off.git, "stop_running", lambda: stops.append(len(stops)))

    def interrupted_twice() -> None:
        _thread.interrupt_main()
        wait_until(lambda: len(stops) == 1)
        _thread.interrupt_main()
        wait_until(lambda: len(stops) == 2)

    def command(plan: Plan) -> None:
        plan.add(Map(interrupted_twice))
        plan.execute()

    with pytest.raises(KeyboardInterrupt):
        hand_off.run(command)
    assert stops == [0, 1]


def wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + PROCESS_TIMEOUT
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        time.sleep(0.01)
