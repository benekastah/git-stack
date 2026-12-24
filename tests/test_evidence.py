"""git_stack.evidence: the reads of many checks, answered together by one Plan."""

import functools
from collections.abc import Callable

import pytest
from git_client import Git, Revisions
from git_client.plan import ExecutionException, Map, Plan, RevCount, RevParse

from git_stack.adapters.git import GitAdapter
from git_stack.adapters.merge_state import MergeState
from git_stack.errors import StackError
from git_stack.evidence import Evidence, NeedsEvidence, add_checks, ask, asked_together, stage
from git_stack.git import DeferredWrites
from git_stack.stack import StackClient
from tests.git_support import GitCall
from tests.helpers import Repo


def merge_states(client: StackClient, pairs: list[tuple[str, str]], batched: bool) -> dict[tuple[str, str], object]:
    adapter = GitAdapter(client)
    checks: dict[tuple[str, str], Callable[[], MergeState]] = {
        pair: functools.partial(adapter.merge_state, *pair) for pair in pairs
    }
    # As a command runs them: within a snapshot, which a merge's commits are resolved in.
    with client.git.snapshot():
        if not batched:
            return {pair: check() for pair, check in checks.items()}
        return dict(ask(Evidence(client.git.plan), client.git, checks))


def landed_stack(repo: Repo) -> list[tuple[str, str]]:
    """main <- pr1 <- pr2 <- pr3, with pr1 squash-merged into main, and the local main brought up to it."""
    repo.make_stack()
    repo.client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("fetch", "--quiet")
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--ff-only", "origin/main")
    return [("pr1", "main"), ("pr2", "pr1"), ("pr3", "pr2")]


def test_a_batch_of_checks_decides_what_each_decides_alone(repo: Repo, client: StackClient) -> None:
    pairs = landed_stack(repo)

    assert merge_states(client, pairs, batched=True) == merge_states(client, pairs, batched=False)


def test_a_batch_starts_fewer_git_processes_than_one_check_at_a_time(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    """Six branches, each squash-merged into main on its own: each one's check reads the patches of
    what landed, which takes a process a branch one at a time, and a few together."""
    names = [f"s{n}" for n in range(6)]
    for name in names:
        client.branch(name, from_branch="main")
        repo.write(f"file-{name}", f"{name}\n")
        repo.git("add", f"file-{name}")
        repo.git("commit", "--quiet", "-m", f"{name} c1")
        client.push([name])
    for name in names:
        repo.squash_merge_on_forge(name)
    repo.git("fetch", "--quiet")
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--ff-only", "origin/main")
    pairs = [(name, "main") for name in names]
    git_calls.clear()

    alone = merge_states(client, pairs, batched=False)
    alone_processes = len(git_calls)
    # The answers are remembered between runs, which would leave nothing to ask.
    for name in names:
        for key in ("stackLandedCheck2", "stackRevertedCheck"):
            client.checks.set(name, key, "")
    client.git.forget_snapshot()
    git_calls.clear()

    together = merge_states(client, pairs, batched=True)

    assert together == alone
    assert len(git_calls) < alone_processes


def test_a_check_that_fails_has_no_answer_for_its_caller_to_ask_again(repo: Repo, client: StackClient) -> None:
    evidence = Evidence(client.git.plan)

    def fails() -> str:
        raise RuntimeError("boom")

    assert ask(evidence, client.git, {"fails": fails, "works": lambda: "yes"}) == {"works": "yes"}


@pytest.mark.parametrize("reuse_plan", [False, True])
def test_a_read_a_plan_cannot_answer_is_asked_one_at_a_time_instead(
    repo: Repo, client: StackClient, reuse_plan: bool
) -> None:
    evidence = Evidence(client.git.plan)
    walk = Revisions("refs/heads/nonexistent")
    asked: list[str] = []

    def check() -> str:
        if not evidence.disabled:
            evidence.read(("count", walk), lambda: RevCount(walk), int)
        asked.append("asked")
        return "answered"

    plan = client.git.plan() if reuse_plan else None
    assert ask(evidence, client.git, {"check": check}, plan=plan) == {"check": "answered"}
    assert evidence.disabled
    assert asked == ["asked"]
    if plan is not None:
        head = plan.add(RevParse("refs/heads/main"))
        plan.execute()
        assert head.get() == repo.git("rev-parse", "main")


def test_a_failing_read_costs_only_the_checks_that_wait_for_it(repo: Repo, client: StackClient) -> None:
    evidence = Evidence(client.git.plan)
    good, bad = Revisions("refs/heads/main"), Revisions("refs/heads/nonexistent")
    asked: list[str] = []

    def counting(walk: Revisions, name: str) -> Callable[[], int]:
        def check() -> int:
            if not evidence.disabled:
                return evidence.read(("count", walk), lambda: RevCount(walk), int)
            asked.append(name)
            return -1

        return check

    results = ask(evidence, client.git, {"good": counting(good, "good"), "bad": counting(bad, "bad")})

    # The good check kept its answer from the plan; only the one that waited for the failed read ran again.
    assert results == {"good": int(repo.git("rev-list", "--count", "main")), "bad": -1}
    assert asked == ["bad"]


def test_reads_several_checks_want_are_in_the_plan_once_each(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    """Two checks that want the same walk share one read, and a check that wants it after another
    answered it finds the answer."""
    evidence = Evidence(client.git.plan)
    walk = Revisions("refs/heads/main")

    def check() -> int:
        return evidence.read(("count", walk), lambda: RevCount(walk), int)

    git_calls.clear()
    results = ask(evidence, client.git, {1: check, 2: check, 3: check})

    assert results == dict.fromkeys((1, 2, 3), int(repo.git("rev-list", "--count", "main")))
    assert len([call for call in git_calls if call[:1] == ["rev-list"]]) <= 1


def test_checks_are_nodes_that_join_a_plan_with_other_nodes(repo: Repo, client: StackClient) -> None:
    """A plan holding other reads too runs the checks' reads with them, and each check's result is its node's."""
    evidence = Evidence(client.git.plan)
    walk = Revisions("refs/heads/main")
    plan = client.git.plan()
    head = plan.add(RevParse("HEAD"))

    nodes = add_checks(
        plan, evidence, client.git, {"count": lambda: evidence.read(("count", walk), lambda: RevCount(walk), int)}
    )
    plan.execute()

    assert nodes["count"].get() == int(repo.git("rev-list", "--count", "main"))
    assert head.get() == repo.git("rev-parse", "HEAD")


def test_a_read_that_isnt_answered_stops_its_check(repo: Repo, client: StackClient) -> None:
    evidence = Evidence(client.git.plan)
    walk = Revisions("refs/heads/main")

    with pytest.raises(NeedsEvidence):
        evidence.read(("count", walk), lambda: RevCount(walk), int)

    assert [key for key, _, _ in evidence.take()] == [("count", walk)]
    assert evidence.take() == []


def test_skipping_merged_branches_leaves_what_it_does_one_branch_at_a_time(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pr1 landed, so it's skipped and pr2, now on main, is asked again against it: both the
    branches asked together and the one asked after its parent was dropped are decided as alone."""
    landed_stack(repo)
    adapter = GitAdapter(client)

    def skipped(together: bool) -> tuple[list[str], dict[str, str]]:
        if not together:
            monkeypatch.setattr(client, "classify_together", lambda pairs: {})
        stacks = client.stacks()
        with client.git.snapshot():
            branches = ["pr1", "pr2", "pr3"]
            remaining = client.skip_merged(
                branches, stacks, adapter, client.moved_merge_states(branches, stacks, adapter)
            )
        return remaining, {b: stacks.parent(b) for b in remaining}

    alone = skipped(together=False)
    monkeypatch.undo()
    for name in ("pr1", "pr2", "pr3"):
        for key in ("stackLandedCheck2", "stackRevertedCheck"):
            client.checks.set(name, key, "")
    client.git.forget_snapshot()

    assert skipped(together=True) == alone == (["pr2", "pr3"], {"pr2": "main", "pr3": "pr2"})


def test_a_stage_answers_its_reads_in_one_execution(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    git = client.git

    def decide() -> tuple[str, str, bool]:
        # Each read waits for the one before (config, then refs), so the stage runs in several rounds.
        return git.tip("pr2"), git.config_get("pr3", "stackParent") or "", git.is_ancestor("pr1", "pr3")

    executions = 0

    def command(plan: Plan) -> tuple[str, str, bool]:
        # Each time the command's code would execute its plan: a round of the one execution.
        execute = plan.execute

        def count(*, dry_run: bool = False) -> None:
            nonlocal executions
            executions += 1
            execute(dry_run=dry_run)

        monkeypatch.setattr(plan, "execute", count)
        return git.run_step(stage(git, decide))

    with git.snapshot():
        result = git.run_command(command)

    assert result == (repo.git("rev-parse", "pr2"), "pr2", True)
    assert executions == 1


def test_a_stage_that_raises_fails_with_its_error(repo: Repo, client: StackClient) -> None:
    git = client.git

    def decide() -> None:
        git.tip("main")
        raise StackError("decided against it")

    with git.snapshot(), pytest.raises(StackError, match="decided against it"):
        git.run_command(lambda _: git.run_step(stage(git, decide)))


def test_a_read_in_a_stage_that_executes_a_plan_is_refused(repo: Repo, client: StackClient) -> None:
    git = client.git

    def decide() -> None:
        git.execute_plan(git.plan())

    with pytest.raises(AssertionError, match="through its Evidence"):
        git.run_command(lambda _: git.run_step(stage(git, decide)))


def test_deferred_writes_are_read_as_written_and_written_once_given_to_the_plan(
    repo: Repo, client: StackClient
) -> None:
    repo.make_stack()
    git = client.git

    def decide() -> DeferredWrites:
        with git.deferring_writes() as writes:
            git.config_set("pr2", "stackNote", "new")
            git.config_unset("pr3", "stackParent")
            seen = (git.config_get("pr2", "stackNote"), git.config_get("pr3", "stackParent"))
        assert seen == ("new", None)
        assert git.config_get("pr2", "stackNote") is None
        return writes

    def command(_: Plan) -> None:
        writes = git.run_step(stage(git, decide))
        assert repo.git("config", "branch.pr3.stackParent") == "pr2"
        git.run_step(git.config_writes(writes.required))
        assert git.config_get("pr2", "stackNote") == "new"

    with git.snapshot():
        git.run_command(command)

    assert repo.git("config", "branch.pr2.stackNote") == "new"
    assert repo.git("config", "--default", "", "branch.pr3.stackParent") == ""


def test_a_read_that_fails_in_a_stage_raises_where_it_is_read(repo: Repo, client: StackClient) -> None:
    git = client.git

    def decide() -> tuple[str | None, str]:
        # merge_base gives None where git fails, as it does outside a plan.
        return git.merge_base("main", "refs/heads/nonexistent"), git.tip("main")

    with git.snapshot():
        assert git.run_command(lambda _: git.run_step(stage(git, decide))) == (None, repo.git("rev-parse", "main"))


def test_checks_asked_together_leave_out_one_that_raises(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    git = client.git

    def refused() -> str:
        git.tip("pr1")
        raise StackError("refused")

    checks: dict[str, Callable[[], object]] = {
        "tip": lambda: git.tip("pr2"),
        "refused": refused,
        "ancestry": lambda: git.is_ancestor("pr1", "pr3"),
    }
    with git.snapshot():
        found = git.run_command(
            lambda _: git.run_step(stage(git, lambda: asked_together(checks, errors=(StackError,))))
        )

    assert found == {"tip": repo.git("rev-parse", "pr2"), "ancestry": True}


def test_a_stage_whose_client_is_stopping_decides_nothing(repo: Repo) -> None:
    """After a Ctrl-C, its reads were refused or stopped, which are no answers to decide on."""

    class Stopping:
        evidence: Evidence | None = None

        def __init__(self) -> None:
            self.stop = False

        def stopping(self) -> bool:
            return self.stop

    client = Stopping()
    decided: list[str] = []
    acted: list[str] = []

    def stop() -> None:
        client.stop = True

    plan = Plan(Git(repo.path))
    decision = stage(client, lambda: decided.append("decided"), Map(stop))
    plan.add(Map(lambda _: acted.append("acted"), decision))
    with pytest.raises(ExecutionException):
        plan.execute()

    assert decided == acted == []
    assert isinstance(decision.error, StackError)
    assert "stopping" in str(decision.error)


@pytest.mark.parametrize("when", ["before", "while deciding"])
def test_a_stage_on_a_stopping_git_client_decides_nothing_or_gives_nothing(
    repo: Repo, client: StackClient, when: str
) -> None:
    """GitClient.stopping is its git's (git_stack.handoff gives one while a command runs)."""
    git = client.git
    stop = [False]
    git._git.stopping = lambda: stop[0]  # pyright: ignore[reportPrivateUsage] -- what the hand-off sets
    decided: list[str] = []
    acted: list[str] = []

    def decide() -> str:
        decided.append("decided")
        if when == "while deciding":
            stop[0] = True
        return "decision"

    def flip() -> None:
        stop[0] = when == "before"

    def act(_: str) -> None:
        acted.append("acted")

    with pytest.raises(StackError, match="stopping"):
        git.run_command(lambda _: git.run_step(Map(act, stage(git, decide, Map(flip)))))

    assert decided == ([] if when == "before" else ["decided"])
    assert acted == []
