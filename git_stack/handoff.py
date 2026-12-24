"""A command's ordinary code, run with its git in one execution of one Plan (docs/plan-port.md, phase D).

A command reads and writes through `GitClient`, which adds nodes to the command's plan and executes it
wherever the code needs an answer: a plan executed in checkpoints. py-git-client runs a plan for real
once, so `HandOff.run` executes the plan once, on a thread of its own, in strict hand-off with the
command's, which stays the thread it was called in: where the command would execute its plan, the plan
it was given (`HandedOffPlan`) hands the nodes added since to the execution, which adds them, in an
ErrorBoundary, as the result of a `Map`, and the command waits; once they've run, a `Map` after them
gives the command what they did and waits for its next nodes, or for it to finish. Only one of the two
threads runs at a time, so the command's code is what it was, and the plan's rounds are its checkpoints.

Not overlapping work, then, which is for nodes of a plan: one thread waits on the other. The command
keeps the calling thread (the main one, for the command line) so a Ctrl-C, which Python delivers there,
reaches its code where it is, as before: in another client's plan it runs itself (an integration build
in its worktree), or as it waits for a round. Then the round starts no more git (the client's
`stopping` says so, and the clients copied from it ask it, `GitClient._git_with`), what it has running
is stopped (`stop_running`, as Plan.execute does for a Ctrl-C, and again for each one after), a stage
decides nothing on what its reads answered then (`evidence.stage`), and the command waits for the
round to end, through another Ctrl-C, so nothing of the execution runs beside it as it unwinds; what
it runs from then on runs in plans of their own, its git started again. What stops the execution in
the plan's thread (a misused plan) is raised in the command's where it waits.
"""

import contextvars
import queue
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, override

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


class _Finished:
    """The command has finished, or stopped waiting: the execution ends."""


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
            self._hand_off.run_alone(nodes, dry_run=True)
            return
        self._hand_off.run_nodes(nodes)


class HandOff:
    """One execution of one Plan for a command's code (see the module): `run` runs the command, the
    execution on a thread of its own."""

    def __init__(self, git: Git) -> None:
        self.git = git
        self.plan = Plan(git)
        self.handed = HandedOffPlan(git, self)
        self._to_plan: queue.Queue[_Nodes | _Finished] = queue.Queue()
        self._to_command: queue.Queue[PlanState | _Stopped] = queue.Queue()
        self._command_thread: threading.Thread | None = None
        self._plan_thread: threading.Thread | None = None
        # Once the execution has ended (the command stopped waiting, or a misused plan stopped it), the
        # command's nodes run in plans of their own.
        self._ended = False
        # While a Ctrl-C stops a round: git, asked before each git process starts, starts none (see _end).
        self._stopping = False

    def run[T](self, command: Callable[[Plan], T]) -> T:
        """command's result, its plan (`handed`) executed as one execution of `plan`; or what it raised."""

        def drive() -> Node[Any] | None:
            message = _wait(self._to_plan)
            if isinstance(message, _Finished):
                return None
            # A round's nodes are its own: each belongs to one plan, the body of its round's boundary.
            return Map(resume, ErrorBoundary(message.nodes), adds_writes=True)

        def resume(state: PlanState) -> Node[Any] | None:
            self._to_command.put(state)
            return drive()

        def execute() -> None:
            try:
                self.plan.execute()
            except BaseException as error:  # noqa: BLE001 -- raised in the command's thread, where it waits
                self._ended = True
                self._to_command.put(_Stopped(error))

        self._command_thread = threading.current_thread()
        self.plan.add(Map(drive, adds_writes=True))
        self._plan_thread = threading.Thread(
            target=contextvars.copy_context().run, args=(execute,), name="git-stack plan", daemon=True
        )
        previous = self.git.stopping
        self.git.stopping = lambda: self._stopping or (previous is not None and previous())
        try:
            # In the try, so the execution ends whatever stops the command, from its first moment.
            self._plan_thread.start()
            return command(self.handed)
        finally:
            self._end()
            self.git.stopping = previous

    def run_nodes(self, nodes: Sequence[Node[object] | WithGit]) -> None:
        """In the command's thread: run nodes as a round of the execution (or, once it ended, in a plan of
        their own), raising ExecutionException as a plan does where one failed."""
        assert threading.current_thread() is self._command_thread, "a command's plan is handed off in its thread"
        if self._ended:
            self.run_alone(nodes)
            return
        try:
            self._to_plan.put(_Nodes(tuple(nodes)))
            state = _wait(self._to_command)
        except BaseException:
            # A Ctrl-C as the round runs: it starts no more git, and the command unwinds once it's over.
            self._end(interrupted=True)
            raise
        if isinstance(state, _Stopped):
            if isinstance(state.error, PlanError) and ROUND_REFUSAL in str(state.error):
                raise PlanError(f"{state.error}: {ROUND_ERROR}") from state.error
            raise state.error
        if state.failed:
            first = next(iter(state.failed))
            raise ExecutionException(first, [first], state)

    def run_alone(self, nodes: Sequence[Node[object] | WithGit], *, dry_run: bool = False) -> None:
        """Run nodes in a plan of their own, in this thread."""
        plan = Plan(self.git)
        for node in nodes:
            plan.add(node)
        plan.execute(dry_run=dry_run)

    def _end(self, *, interrupted: bool = False) -> None:
        """End the execution and wait for it, through another Ctrl-C too: the command holds the repository's
        lock and snapshot (StackCore.exclusive) till it has unwound, and nothing of the execution may run
        beside what it does as it unwinds. Interrupted (a Ctrl-C as a round runs, which Python raises in the
        command's thread alone), the round starts no more git, and what it has running is stopped, as
        Plan.execute does for a Ctrl-C, and again for each Ctrl-C after (a git that ignores one is killed
        once it has had its time); then the command's git may start again, for what it runs as it unwinds."""
        thread = self._plan_thread
        assert thread is not None
        told = False
        while True:
            # All of it in the try, so another Ctrl-C wherever it lands only waits on.
            try:
                if not told:
                    self._ended = True
                    if interrupted:
                        self._stopping = True
                        self.git.stop_running()
                    self._to_plan.put(_Finished())
                    told = True
                while thread.is_alive():
                    thread.join(WAKE_SECONDS)
            except KeyboardInterrupt, SystemExit:
                if interrupted:
                    self.git.stop_running()
                continue
            self._stopping = False
            return
