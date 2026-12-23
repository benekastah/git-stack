"""A command's ordinary code, run with its git in one execution of one Plan (docs/plan-port.md, phase D).

A command reads and writes through `GitClient`, which adds nodes to the command's plan and executes it
wherever the code needs an answer: a plan executed in checkpoints. py-git-client runs a plan for real
once, so `HandOff.run` executes the plan once, and the command runs on a thread of its own, in strict
hand-off with the plan's: where the command would execute its plan, the plan it was given
(`HandedOffPlan`) hands the nodes added since to the execution, which adds them, in an ErrorBoundary,
as the result of a `Map`, and waits; once they've run, a `Map` after them gives the command what they
did and waits for its next nodes, or its result. Only one of the two threads runs at a time, so the
command's code is what it was, and the plan's rounds are its checkpoints.

Not overlapping work, then, which is for nodes of a plan: one thread waits on the other. What stops
the execution (a Ctrl-C, which Python delivers to the plan's thread, or a misused plan) is raised in
the command's thread too, where it waits next, so the command unwinds as it would have; nodes it adds
from then on run in plans of their own, as before, and `run` raises it once the command has finished.
"""

import contextvars
import queue
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, cast, override

from git_client import Git
from git_client.plan import ErrorBoundary, ExecutionException, Map, Node, Plan, PlanError, PlanState, WithGit

# What py-git-client says refusing a node of the command's that read another round's, and what the
# command adds to it.
ROUND_REFUSAL = "A body's nodes must be exclusive to it"
ROUND_ERROR = (
    "a command handed off checkpoints its plan in rounds, each a plan of its own (an ErrorBoundary's body), so a "
    "node may read only nodes of its own round: carry an earlier answer as Value(node.get())"
)

# How often a waiting thread wakes to let a Ctrl-C through: on Windows, a lock's wait isn't
# interrupted by one.
WAKE_SECONDS = 0.05


@dataclass(frozen=True)
class _Nodes:
    """The nodes the command added since it last waited, for the plan to run."""

    nodes: tuple[Node[object] | WithGit, ...]


@dataclass(frozen=True)
class _Finished:
    """The command's result, or what it raised."""

    result: object
    error: BaseException | None


@dataclass(frozen=True)
class _Stopped:
    """What stopped the execution, for the command to raise where it waits."""

    error: BaseException


def _wait[T](channel: queue.Queue[T]) -> T:
    while True:
        try:
            return channel.get(timeout=WAKE_SECONDS)
        except queue.Empty:
            continue


class HandedOffPlan(Plan):
    """The plan a command handed off is given: `add` keeps a node for the execution, and `execute`
    hands what it kept to the execution and waits for it to have run, raising ExecutionException
    where one failed, as `Plan.execute` does; a dry run is a plan of its own. It's never executed
    itself; its nodes belong to the execution's plan.

    Each execution is a round of its own, in an ErrorBoundary: a node may read only nodes of its own
    round (a node belongs to one plan, here the round's body), so an answer an earlier round (or a
    dry run) gave is carried as `Value(node.get())`, as from one plan to the next; py-git-client
    refuses one that reads another round's node, which the command raises as ROUND_ERROR says. A node
    already run isn't added again. A round stops at its first failure, as a boundary's body does, so
    a read after it in the same round doesn't run, where Plan.execute would run it."""

    def __init__(self, git: Git, hand_off: HandOff) -> None:
        super().__init__(git)
        self._hand_off = hand_off
        self._pending: list[Node[object] | WithGit] = []
        # Every node added, kept (not only its id, which a freed node's successor may be given).
        self._added: dict[int, Node[object] | WithGit] = {}

    @override
    def add[N: Node[object] | WithGit](self, node: N) -> N:  # pyright: ignore[reportIncompatibleMethodOverride]
        # As a plan does, a node already in it, or already run, isn't added again.
        if id(node) not in self._added and not (isinstance(node, Node) and node.done):
            self._added[id(node)] = node
            self._pending.append(node)
        return node

    @override
    def execute(self, *, dry_run: bool = False) -> None:
        nodes, self._pending = tuple(self._pending), []
        if not nodes:
            return
        if dry_run:
            # Dry runs come before a plan's real one, and a boundary (an Effect) doesn't run in one: the
            # nodes to dry-run (a preview's) are a plan of their own, dry-run once, in this thread.
            plan = Plan(self._hand_off.git)
            for node in nodes:
                plan.add(node)
            plan.execute(dry_run=True)
            return
        self._hand_off.run_nodes(nodes)


class HandOff:
    """One execution of one Plan for a command's code (see the module): `run` is the execution."""

    def __init__(self, git: Git) -> None:
        self.git = git
        self.plan = Plan(git)
        self.handed = HandedOffPlan(git, self)
        self._to_plan: queue.Queue[_Nodes | _Finished] = queue.Queue()
        self._to_command: queue.Queue[PlanState | _Stopped] = queue.Queue()
        self._command_thread: threading.Thread | None = None
        self._stopped: BaseException | None = None
        self._stop_raised = False

    def run[T](self, command: Callable[[Plan], T]) -> T:
        """command's result, its plan (`handed`) executed as one execution of `plan`; or what it raised."""
        finished: _Finished | None = None

        def drive() -> Node[Any] | None:
            nonlocal finished
            message = _wait(self._to_plan)
            if isinstance(message, _Finished):
                finished = message
                return None
            # A round's nodes are its own: each belongs to one plan, the body of its round's boundary.
            return Map(resume, ErrorBoundary(message.nodes), adds_writes=True)

        def resume(state: PlanState) -> Node[Any] | None:
            self._to_command.put(state)
            return drive()

        self.plan.add(Map(drive, adds_writes=True))
        thread = self._command_thread = threading.Thread(
            target=contextvars.copy_context().run, args=(self._command, command), name="git-stack command", daemon=True
        )
        try:
            # In the try, so a Ctrl-C as soon as the command starts stops it too.
            thread.start()
            self.plan.execute()
        except BaseException as error:
            # Once the command has finished, what stopped the execution (a late Ctrl-C) is raised too.
            if finished is None and thread.is_alive():
                self._stop(error)
                # The command's account of a misused plan says what it did (see ROUND_ERROR).
                with suppress(queue.Empty):
                    message = self._to_plan.get_nowait()
                    if (
                        isinstance(message, _Finished)
                        and message.error is not None
                        and message.error.__cause__ is error
                    ):
                        raise message.error from error
            raise
        assert finished is not None
        if finished.error is not None:
            raise finished.error
        return cast("T", finished.result)

    def _command(self, command: Callable[[Plan], object]) -> None:
        try:
            result = command(self.handed)
        except BaseException as error:  # noqa: BLE001 -- raised again by run, in the plan's thread
            self._to_plan.put(_Finished(None, error))
        else:
            self._to_plan.put(_Finished(result, None))

    def run_nodes(self, nodes: Sequence[Node[object] | WithGit]) -> None:
        """In the command's thread: run nodes as part of the execution (or, once it stopped, in a plan of
        their own), raising ExecutionException as a plan does where one failed."""
        assert threading.current_thread() is self._command_thread, "a command's plan runs in its own thread"
        if self._stopped is not None:
            if not self._stop_raised:
                self._stop_raised = True
                raise self._stopped
            plan = Plan(self.git)
            for node in nodes:
                plan.add(node)
            plan.execute()
            return
        self._to_plan.put(_Nodes(tuple(nodes)))
        state = _wait(self._to_command)
        if isinstance(state, _Stopped):
            self._stop_raised = True
            if isinstance(state.error, PlanError) and ROUND_REFUSAL in str(state.error):
                raise PlanError(f"{state.error}: {ROUND_ERROR}") from state.error
            raise state.error
        if state.failed:
            first = next(iter(state.failed))
            raise ExecutionException(first, [first], state)

    def _stop(self, error: BaseException) -> None:
        """The execution stopped: let the command unwind, as it would have, and wait for it, through
        another Ctrl-C too: the command holds the repository's lock and snapshot (StackCore.exclusive)
        till it's done, so they're released only after it. Its git, run as it unwinds, gets a Ctrl-C
        as a terminal's process group does."""
        thread = self._command_thread
        assert thread is not None
        told = False
        while True:
            # All of it in the try, so another Ctrl-C wherever it lands only waits on.
            try:
                if not told:
                    self._stopped = error
                    self._to_command.put(_Stopped(error))
                    told = True
                while thread.is_alive():
                    thread.join(WAKE_SECONDS)
            except KeyboardInterrupt, SystemExit:
                continue
            return
