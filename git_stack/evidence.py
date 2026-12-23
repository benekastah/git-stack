"""Checks that read git, added to a git_client Plan as nodes, so their reads are answered together.

`sync` asks, for each branch, whether its changes have landed in its parent: reads of git (a
merge, the patches of the commits, the files changed) that take a git process each, and that one
branch's check asks only after another read answers (`landed` is `contained_in(...) or
landed_as_patches(...)`). Run one branch at a time, `n` branches start `n` times as many processes
as the Plan's batch forms need.

A check here is an ordinary function (`GitAdapter.merge_state`, say) that reads through `GitClient`.
While `GitClient.evidence` is set, each of its reads that starts a git process looks for its answer
in an Evidence, and if it isn't there, notes the read it wants (a Plan node) and raises
NeedsEvidence, which ends the check. `add_checks` puts a check in a Plan as an expanding `Map`: it runs
the check, and where the check stopped, returns the nodes it wanted, which join the plan, and a `Map` of
them that records their answers and runs the check again, until it finishes. Every check's reads of
one round are in the plan together, and so are the reads of anything else the plan holds.

A check is the same function of the same reads as before, so what it decides doesn't change, only how
many processes it starts; a read made later, with other commits, is not in the memory and is asked
as it always was.

A check runs inside a `Map`, which the plan takes to read and write nothing: add checks to a plan
before the writes that may change what they read, or after them with `after=`.
"""

import functools
from collections.abc import Callable, Hashable, Sequence
from typing import Any, Protocol, cast

from git_client.plan import ErrorBoundary, ExecutionException, Map, Node, Plan, PlanState, WithGit

from git_stack.errors import StackError
from git_stack.performance import record_phase


class NeedsEvidence(Exception):
    """A read the check needs isn't in the Evidence yet: it's been noted, to be asked with the others'."""


class Failed:
    """What a check that raised has, instead of a result: the caller runs the check itself when it's its
    turn, which raises the same error then."""

    def __init__(self, error: Exception) -> None:
        self.error = error


class Client(Protocol):
    """Where checks find their Evidence: a GitClient."""

    @property
    def evidence(self) -> Evidence | None: ...

    @evidence.setter
    def evidence(self, current: Evidence | None) -> None: ...

    def stopping(self) -> bool:
        """Whether the command is stopping (a Ctrl-C as its plan runs: see git_stack.handoff)."""
        ...


class Evidence:
    def __init__(self, new_plan: Callable[[], Plan] | None = None, *, in_boundary: bool = False) -> None:
        # Where ask executes the checks, when it isn't given a plan.
        self.new_plan = new_plan
        # Whether its reads are asked in an ErrorBoundary (a stage's), which takes another client's
        # reads too (WithGit), where a check's are a Map's inputs, which are nodes.
        self.in_boundary = in_boundary
        self.answers: dict[Hashable, Any] = {}
        # The reads the check that is running wants, in order, each a node of its own and how its
        # result becomes the answer. Two checks wanting one read make equal nodes, which the plan
        # answers with one git, so no node is shared between checks, or carried into another plan.
        self._wanted: dict[Hashable, tuple[Node[Any] | WithGit, Callable[[Any], Any]]] = {}
        # Set once a Plan failed: every read is then asked as it always was, one at a time, which
        # raises the same errors as without an Evidence.
        self.disabled = False

    def read[T](self, key: Hashable, node: Callable[[], Node[Any] | WithGit], convert: Callable[[Any], T]) -> T:
        """The answer to a read, if it's been asked; else note it, and stop the check."""
        if key in self.answers:
            answer = self.answers[key]
            if isinstance(answer, Raised):
                raise answer.error
            return cast("T", answer)
        self._want(key, node, convert)
        raise NeedsEvidence

    def read_all[T](self, reads: Sequence[tuple[Hashable, Callable[[], Node[Any]], Callable[[Any], T]]]) -> list[T]:
        """The answers to several reads, asking every one not answered yet before stopping the check,
        so a check that needs three reads has them asked in one round, not three."""
        missing = False
        for key, node, convert in reads:
            if key not in self.answers:
                self._want(key, node, convert)
                missing = True
        if missing:
            raise NeedsEvidence
        answers = [self.answers[key] for key, _, _ in reads]
        if raised := next((answer for answer in answers if isinstance(answer, Raised)), None):
            raise raised.error
        return answers

    def _want(self, key: Hashable, node: Callable[[], Node[Any] | WithGit], convert: Callable[[Any], Any]) -> None:
        if key not in self._wanted:
            self._wanted[key] = (node(), convert)

    def take(self) -> list[tuple[Hashable, Node[Any] | WithGit, Callable[[Any], Any]]]:
        """The reads the check that just stopped wanted, to be added to the plan."""
        wanted, self._wanted = self._wanted, {}
        return [(key, *read) for key, read in wanted.items()]


def add_checks[K, T](
    plan: Plan, evidence: Evidence, client: Client, checks: dict[K, Callable[[], T]]
) -> dict[K, Node[T | Failed]]:
    """Add each check to plan as a node, whose result is what the check returns, or Failed for one that
    raised. The reads they want are added as they're found, a round at a time."""

    nodes = _check_nodes(evidence, client, checks)
    for node in nodes.values():
        plan.add(node)
    return nodes


def _check_nodes[K, T](
    evidence: Evidence, client: Client, checks: dict[K, Callable[[], T]]
) -> dict[K, Node[T | Failed]]:
    """Build the expanding nodes used to ask for each check's evidence."""

    def run(check: Callable[[], T]) -> T | Failed | Node[Any]:
        client.evidence = evidence
        try:
            with record_phase("callback", "evidence.check"):
                return check()
        except NeedsEvidence:
            wanted = evidence.take()
            return Map(
                functools.partial(resume, check, [(key, convert) for key, _, convert in wanted]),
                *(cast("Node[Any]", node) for _, node, _ in wanted),
            )
        except Exception as error:  # noqa: BLE001 -- raised again, where it did before, by the caller's own run
            return Failed(error)
        finally:
            client.evidence = None

    def resume(check: Callable[[], T], keys: list[tuple[Hashable, Callable[[Any], Any]]], *results: Any) -> Any:
        for (key, convert), result in zip(keys, results, strict=True):
            evidence.answers[key] = convert(result)
        return run(check)

    return cast(
        "dict[K, Node[T | Failed]]",
        {key: Map(functools.partial(run, check)) for key, check in checks.items()},
    )


def ask[K, T](
    evidence: Evidence, client: Client, checks: dict[K, Callable[[], T]], *, plan: Plan | None = None
) -> dict[K, T]:
    """Run every check, with the reads they want answered together by one plan, and return the results of
    those that finished.

    A read that fails fails only the checks that wait for it (a plan runs the rest): those run once more
    without the Evidence, as they would have, so the error is the one they raise alone. A check that fails
    some other way has no result: the caller runs it itself, when it's its turn, which raises the same
    error then."""
    with record_phase("plan", "evidence.execute"):
        if plan is None:
            assert evidence.new_plan is not None, "ask without a plan needs an Evidence that makes one"
            plan = evidence.new_plan()
            nodes = add_checks(plan, evidence, client, checks)
            try:
                plan.execute()
            except ExecutionException:
                failed = True
            else:
                failed = False
        else:
            nodes = _check_nodes(evidence, client, checks)
            # A failed evidence read falls back to the ordinary check. Keep that failure
            # inside the checkpoint so later sync stages can still use the command Plan.
            boundary = plan.add(ErrorBoundary(nodes.values()))
            plan.execute()
            failed = bool(boundary.get().failed)
    if failed:
        evidence.disabled = True
    results: dict[K, T] = {}
    for key, node in nodes.items():
        if node.done and not isinstance(value := node.get(), Failed):
            results[key] = value
        elif failed and not node.done:
            try:
                results[key] = checks[key]()
            except Exception:  # noqa: BLE001, S112 -- as above
                continue
    return results


class Raised:
    """A stage's answer to a read that failed: reading it raises the error, as the read alone would."""

    def __init__(self, error: Exception) -> None:
        self.error = error


def stage[T](client: Client, decide: Callable[[], T], *inputs: Node[object]) -> Node[T]:
    """A step of a command as a node of its plan (docs/plan-port.md, phase D): `decide`, a function
    that only reads (through `GitClient`, so through the Evidence), run as a check is, again after
    each round of the reads it wants, till it returns. Its result is the node's, and an error it
    raises fails the node. It runs once `inputs` are done (the writes before it).

    A round's reads are in an ErrorBoundary of their own, where they're batched together: one that
    fails is an answer that raises its error where `decide` reads it, which `decide` may handle as
    it would outside a plan. Being run again, `decide` must change nothing: what it decides is acted
    on by a `Map` reading its result, which runs once (events, the command's state, the writes it
    adds)."""
    evidence = Evidence(in_boundary=True)

    def run() -> T | Node[T]:
        # Once the command is stopping (a Ctrl-C), its reads may have been refused or stopped, which are no
        # answers to decide on: before deciding, and after, the stage fails rather than give a decision
        # for what acts on it. What acts on one given just before still runs, its git refused.
        if client.stopping():
            raise StackError("the command is stopping")
        client.evidence = evidence
        try:
            with record_phase("callback", "stage.decide"):
                decided = decide()
            if client.stopping():
                raise StackError("the command is stopping")
            return decided
        except NeedsEvidence:
            wanted = evidence.take()
            boundary = ErrorBoundary(node for _, node, _ in wanted)
            return cast("Node[T]", Map(functools.partial(resume, wanted), boundary, adds_writes=True))
        finally:
            client.evidence = None

    def resume(
        wanted: list[tuple[Hashable, Node[Any] | WithGit, Callable[[Any], Any]]], state: PlanState
    ) -> T | Node[T]:
        for key, node, convert in wanted:
            read = node if isinstance(node, Node) else cast("Node[Any]", node.nodes[0])
            if (error := state.failed.get(read)) is not None:
                evidence.answers[key] = Raised(error)
            elif read.done:
                evidence.answers[key] = convert(read.get())
            # A read the boundary didn't reach, after one that failed, is wanted again.
        return run()

    return cast("Node[T]", Map(lambda *_: run(), *inputs, adds_writes=True))


def asked_together[K, T](checks: dict[K, Callable[[], T]], *, errors: tuple[type[Exception], ...]) -> dict[K, T]:
    """In a step (see stage), each check's result, every check's reads asked in each round, as ask does in
    a plan of its own: one that raises one of errors is left out, for its caller to run alone when it's
    its turn, which raises what it raises then."""
    found: dict[K, T] = {}
    missing = False
    for key, check in checks.items():
        try:
            found[key] = check()
        except NeedsEvidence:
            missing = True
        except errors:
            continue
    if missing:
        raise NeedsEvidence
    return found
