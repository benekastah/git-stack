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

from git_client.plan import ErrorBoundary, ExecutionException, Map, Node, Plan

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


class Evidence:
    def __init__(self, new_plan: Callable[[], Plan]) -> None:
        self.new_plan = new_plan
        self.answers: dict[Hashable, Any] = {}
        # Every read ever wanted, as a node (made once, so two checks wanting one share it), and
        # how its result becomes the answer.
        self._nodes: dict[Hashable, tuple[Node[Any], Callable[[Any], Any]]] = {}
        # The reads the check that is running wants, in order.
        self._wanted: list[Hashable] = []
        # Set once a Plan failed: every read is then asked as it always was, one at a time, which
        # raises the same errors as without an Evidence.
        self.disabled = False

    def read[T](self, key: Hashable, node: Callable[[], Node[Any]], convert: Callable[[Any], T]) -> T:
        """The answer to a read, if it's been asked; else note it, and stop the check."""
        if key in self.answers:
            answer: T = self.answers[key]
            return answer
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
        return [self.answers[key] for key, _, _ in reads]

    def _want(self, key: Hashable, node: Callable[[], Node[Any]], convert: Callable[[Any], Any]) -> None:
        if key not in self._nodes:
            self._nodes[key] = (node(), convert)
        if key not in self._wanted:
            self._wanted.append(key)

    def take(self) -> list[tuple[Hashable, Node[Any], Callable[[Any], Any]]]:
        """The reads the check that just stopped wanted, to be added to the plan."""
        wanted, self._wanted = self._wanted, []
        return [(key, *self._nodes[key]) for key in wanted]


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
                *(node for _, node, _ in wanted),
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
