"""Answering the reads a batch of branch checks need together, with one git_client Plan.

`sync` asks, for each branch, whether its changes have landed in its parent: reads of git (a
merge, the patches of the commits, the files changed) that take a git process each, and that one
branch's check asks only after another read answers (`landed` is `contained_in(...) or
landed_as_patches(...)`). Run one branch at a time, `n` branches start `n` times as many processes
as the Plan's batch forms need.

An Evidence is the memory those reads are kept in, and the batch they're asked in: while
`GitClient.evidence` is set, each such read looks for its answer there, and if it isn't, notes the
read it wants and raises NeedsEvidence, which ends that one check. `ask` runs checks the way
`sync` would run them, collects what they all wanted, has a Plan answer it (a round's reads of
one kind are one git process, or none), and runs the checks that stopped again, until none does.
A check is the same function of the same reads as before, so what it decides doesn't change, only how
many processes it starts; a read made later, with other commits, is not in the memory and is asked
as it always was.
"""

from collections.abc import Callable, Hashable, Sequence
from typing import Any

from git_client.plan import ExecutionException, Node, Plan


class NeedsEvidence(Exception):
    """A read the check needs isn't in the Evidence yet: it's been noted, to be asked with the others'."""


class Evidence:
    def __init__(self, plan: Callable[[], Plan]) -> None:
        self._plan = plan
        self.answers: dict[Hashable, Any] = {}
        self._wanted: dict[Hashable, tuple[Node[Any], Callable[[Any], Any]]] = {}
        # Set once a Plan failed: every read is then asked as it always was, one at a time, which
        # raises the same errors as without an Evidence.
        self.disabled = False

    def read[T](self, key: Hashable, node: Callable[[], Node[Any]], convert: Callable[[Any], T]) -> T:
        """The answer to a read, if it's been asked; else note it, and stop the check."""
        if key in self.answers:
            answer: T = self.answers[key]
            return answer
        if key not in self._wanted:
            self._wanted[key] = (node(), convert)
        raise NeedsEvidence

    def read_all[T](self, reads: Sequence[tuple[Hashable, Callable[[], Node[Any]], Callable[[Any], T]]]) -> list[T]:
        """The answers to several reads, asking every one not answered yet before stopping the check,
        so a check that needs three reads has them asked in one round, not three."""
        missing = False
        for key, node, convert in reads:
            if key not in self.answers and key not in self._wanted:
                self._wanted[key] = (node(), convert)
            missing = missing or key not in self.answers
        if missing:
            raise NeedsEvidence
        return [self.answers[key] for key, _, _ in reads]

    def settle(self) -> bool:
        """Have a Plan answer every read wanted. False if it couldn't (the reads are then asked one
        at a time, and the checks raise whatever git says)."""
        wanted, self._wanted = self._wanted, {}
        if not wanted:
            return True
        plan = self._plan()
        for node, _ in wanted.values():
            plan.add(node)
        try:
            plan.execute()
        except ExecutionException:
            self.disabled = True
            return False
        for key, (node, convert) in wanted.items():
            self.answers[key] = convert(node.get())
        return True


def ask[K, T](evidence: Evidence, checks: dict[K, Callable[[], T]], *, at_least: int = 1) -> dict[K, T]:
    """Run every check, answering the reads they want together, a round at a time.

    A check that stops (NeedsEvidence) runs again once its reads are answered. If the reads can't
    be answered together (a Plan failed), each remaining check runs once more without the Evidence.
    If fewer than `at_least` checks want a read in the first round, there is nothing to batch (a Plan
    has a process of its own to start, which one check's reads wouldn't save): they're run without the
    Evidence, as if it had failed.

    A check that fails some other way has no result: the caller runs it itself, when it's its turn,
    which raises the same error then."""
    results: dict[K, T] = {}
    pending = dict(checks)
    while pending:
        stopped: dict[K, Callable[[], T]] = {}
        for key, check in pending.items():
            try:
                results[key] = check()
            except NeedsEvidence:
                stopped[key] = check
            except Exception:  # noqa: BLE001, S112 -- raised again, where it did before, by the caller's own run
                continue
        if not stopped:
            break
        if (len(stopped) < at_least and not evidence.answers) or not evidence.settle():
            evidence.disabled = True
            for key, check in stopped.items():
                try:
                    results[key] = check()
                except Exception:  # noqa: BLE001, S112 -- as above
                    continue
            break
        pending = stopped
    return results
