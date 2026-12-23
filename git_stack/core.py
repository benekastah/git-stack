import enum
import fnmatch
import functools
import shlex
import threading
from collections import Counter
from collections.abc import Callable, Generator, Hashable, Iterable, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

from git_client import Commit, Revisions
from git_client.plan import CompareReplayedTrees, IsAncestor, Map, Node, Plan, RevList, RevParse

from git_stack import events
from git_stack.check_cache import CheckCache
from git_stack.errors import BrokenStackError, StackError, UnseenUpstreamMerges
from git_stack.file_lock import file_lock
from git_stack.git import GitClient, RebaseHistories, is_object_id
from git_stack.stacks import Ownership, StackNode, Stacks

PARENT_KEY = "stackParent"
INTEGRATION_KEY = "stackIntegration"
BASE_KEY = "stackBase"
# The last upstream tip the branch caught up with, by pulling it or pushing it.
# Commits it contains aren't new to the branch, even if the branch has since
# rebased them and its reflog no longer has them.
PULLED_KEY = "stackPulled"
# Bind a recorded pulled tip to its upstream, so changing upstreams can't make
# a previous remote's history look already integrated.
PULLED_UPSTREAM_KEY = "stackPulledUpstream"
# Upstream tip seen when explicitly re-tracking a branch with --base. It may
# contain either old rewritten commits or work that still needs to be pulled.
TRACK_UPSTREAM_KEY = "stackTrackUpstream"
# Written before a rebase starts and promoted to PARENT_KEY/BASE_KEY once the
# rebase is known to have finished. This lets the user resolve conflicts with a
# plain `git rebase --continue` (or back out with `git rebase --abort`).
# A restack that's started, as "<the branch's tip before> <the parent's tip
# it's rebased onto> <the parent>", in one setting, so it's recorded with one
# git process, and all of it or none (see restack_settlement). Older versions
# don't read it, so a restack this version stopped is finished with this
# version or a later one.
PENDING_RESTACK_KEY = "stackPendingRestack"
# A restack of a chain of branches in one `git rebase --update-refs` (see restack_chain), in one
# setting on the chain's first branch, written before the rebase starts and removed once the bases are
# recorded: "<the first's parent> <the commit it's rebased onto> <branch>:<its tip before> ..." for
# each branch of the chain. The new tips aren't known until the rebase has made them, and one that
# was stopped or interrupted is recorded from this (see batch_settlements). Older versions don't
# read it, so a restack this version stopped is finished with this version or a later one.
PENDING_BATCH_KEY = "stackPendingRestackBatch"
# How older versions recorded it, in three settings, which a restack they
# started and didn't finish may have left.
LEGACY_PENDING_PARENT_KEY = "stackPendingParent"
LEGACY_PENDING_BASE_KEY = "stackPendingBase"
LEGACY_PENDING_RESTACK_FROM_KEY = "stackPendingRestackFrom"
# Same idea for pulling upstream commits with `git cherry-pick`: the branch tip
# before the pull, the upstream tip being pulled, and the identity (see
# GitClient.identity_counts) of each commit being cherry-picked, one per line.
PENDING_PULL_FROM_KEY = "stackPendingPullFrom"
PENDING_PULLED_KEY = "stackPendingPulled"
PENDING_UPSTREAM_FF_KEY = "stackPendingUpstreamFastForward"
PENDING_PULL_UPSTREAM_KEY = "stackPendingPullUpstream"
LEGACY_PULL_IDENTITIES_KEY = "stackPendingPullIdentities"
PENDING_PULL_IDENTITIES_KEY = "stackPendingPullIdentityCounts"
# The last answers to whether the branch conflicts with its parent, whether its
# changes landed in its parent, and whether its parent then reverted them (see
# StackCore.remembered), kept in CHECK_CACHE_FILE. Each can take a second or
# more for a branch far behind main.
CHECK_CACHE_FILE = "git-stack-cache.json"
# Held (see StackCore.exclusive) by each command that changes stack metadata, so
# two never interleave their writes.
LOCK_FILE = "git-stack.lock"
CONFLICT_CHECK_KEY = "stackConflictCheck"
# Renamed whenever what the check counts as landed changes, so answers worked
# out the old way aren't used.
LANDED_CHECK_KEY = "stackLandedCheck2"
REVERTED_CHECK_KEY = "stackRevertedCheck"
STALE_BASE_CHECK_KEY = "stackStaleBaseCheck"
# The group of stacks the branch's stack is in. When a branch stacked on a
# stack's root (e.g. main) merges, the branches stacked on it become the
# bottoms of stacks of their own, and get its group (or, if it had none, its
# name), so commands on one of them still cover the others, as they did before
# it merged.
GROUP_KEY = "stackGroup"
# An omitted group selector, distinct from an explicitly empty group name.
CURRENT_GROUP = "\0"
# Ownership is stored on every tracked branch so it survives stack splits.
OWNERSHIP_KEY = "stackOwnership"


class _HeldEvents(threading.local):
    current: list[events.Event] | None = None


def replay_comparison(
    git: GitClient, fork: str, ours: Sequence[Commit], theirs: Sequence[Commit]
) -> CompareReplayedTrees:
    """A fresh node of GitClient.replay_comparison's, for histories it's known to compare."""
    node = git.replay_comparison(fork, ours, theirs)
    assert node is not None
    return node


@dataclass(frozen=True)
class UpstreamRebaseChecks:
    """History reads and replay results keyed by the exact local and upstream commit ranges."""

    histories: RebaseHistories
    replays: dict[tuple[Revisions, Revisions], bool]


@dataclass(frozen=True)
class TrunkUpstream:
    """The upstream of a trunk (e.g. main), by its name (e.g. origin/main)
    and its ref, with the trunk's commit and the upstream's."""

    name: str
    ref: str
    old: str
    new: str


@dataclass(frozen=True)
class Settlement:
    """What recording an interrupted restack or pull of branch writes (see
    StackCore.settle): parent, if set, as its parent, then each of sets, then
    each of unsets, only if it still has the value given (any, for None)."""

    branch: str
    parent: str | None = None
    sets: tuple[tuple[str, str], ...] = ()
    unsets: tuple[tuple[str, str | None], ...] = ()


@dataclass(frozen=True)
class RemoteDeletion:
    """An upstream branch and the tip a delete is allowed to remove."""

    remote: str
    ref: str
    tip: str
    children: tuple[tuple[str, str | None], ...] | None = None

    def with_dependents_from(self, earlier: RemoteDeletion) -> RemoteDeletion:
        """Preserve all dependents when aliases queue the same leased ref."""
        children = None
        if self.children is not None and earlier.children is not None:
            children = tuple(dict.fromkeys((*earlier.children, *self.children)))
        return RemoteDeletion(self.remote, self.ref, self.tip, children)

    @property
    def branch(self) -> str:
        return self.ref.removeprefix("refs/heads/")

    @property
    def upstream(self) -> str:
        return f"{self.remote}/{self.branch}"


@dataclass(frozen=True)
class MergedRemoval:
    """A checked removal and the upstream, if any, it would leave in place."""

    delete_local: bool
    remote_deletion: RemoteDeletion | None = None
    kept_upstream: tuple[str, str, str] | None = None
    warn_unconfirmed: bool = False


class Delete(enum.Enum):
    """What to delete besides untracking a branch. Values are what -d takes."""

    LOCAL = "local"
    REMOTE = "remote"
    BOTH = "both"

    @property
    def deletes_local(self) -> bool:
        return self in (Delete.LOCAL, Delete.BOTH)

    @property
    def deletes_remote(self) -> bool:
        return self in (Delete.REMOTE, Delete.BOTH)


class SyncCommand(enum.Enum):
    """Which command a sync is: sync, or pull, which syncs without pushing.
    Its messages say to rerun that one, since sync would push. Values are the
    commands' names."""

    SYNC = "sync"
    PULL = "pull"


def read_ownership(branch: str, value: str | None) -> Ownership | None:
    """branch's OWNERSHIP_KEY setting, value, as an Ownership, or None if it
    has none."""
    if not value:
        return None
    try:
        return Ownership(value)
    except ValueError:
        choices = " or ".join(o.value for o in Ownership)
        raise StackError(
            f"branch.{branch}.{OWNERSHIP_KEY} must be {choices}, not {value}; fix it with "
            f"`git config branch.{branch}.{OWNERSHIP_KEY} {Ownership.SHARED.value}` (or {Ownership.OWNED.value})"
        ) from None


def is_glob(name: str) -> bool:
    """Whether name is a glob rather than a branch or group name, which can't
    have these characters in them."""
    return any(c in name for c in "*?[")


class StackCore:
    """The building blocks of stack operations: reading and changing stack
    metadata in git config, and restacking, pulling and removing single branches.

    Progress and warnings are passed to on_event as git_stack.events objects
    rather than printed. Failures raise StackError.
    """

    def __init__(self, git: GitClient, on_event: Callable[[events.Event], None] | None = None) -> None:
        self.git = git
        self.on_event = on_event
        self._checks: CheckCache | None = None
        self._write_checks = True
        # See unpulled_commits.
        self._unpulled: dict[tuple[str, ...], tuple[str, ...]] = {}
        # How many exclusive blocks this client is in, so they can nest.
        self._exclusive_depth = 0
        # The events a step holds while it decides (see holding_events).
        self._held_events = _HeldEvents()

    @contextmanager
    def exclusive(self) -> Generator[None]:
        """Hold the repository's git-stack lock (see LOCK_FILE), waiting for
        another git-stack command to finish if it has it.

        Without it, a command could take a restack another one has just recorded
        as pending, but not started yet, for one that was aborted, and discard
        it (see settle). The lock is in the git directory every worktree
        shares, as the metadata is.

        Taken inside a snapshot (see GitClient.snapshot), as a command that
        only reads takes it to settle, it forgets what the snapshot and the
        branch config cache read before, which another command may have
        changed until then.

        A git-stack command run from a git hook of a command holding the lock
        waits for it forever: git-stack is never run from a hook.
        """
        if self._exclusive_depth:
            self._exclusive_depth += 1
            try:
                yield
            finally:
                self._exclusive_depth -= 1
            return

        def on_wait() -> None:
            self.emit(events.WaitingForLock())

        with file_lock(self.git.common_dir() / LOCK_FILE, on_wait):
            self.git.forget_snapshot()
            self._exclusive_depth = 1
            try:
                yield
            finally:
                self._exclusive_depth = 0

    @property
    def checks(self) -> CheckCache:
        """Where remembered keeps its answers."""
        if self._checks is None:
            self._checks = CheckCache(self.git.common_dir() / CHECK_CACHE_FILE)
        return self._checks

    def emit(self, event: events.Event) -> None:
        if (held := self._held_events.current) is not None:
            held.append(event)
        elif self.on_event is not None:
            self.on_event(event)

    @contextmanager
    def holding_events(self) -> Generator[list[events.Event]]:
        """Keep the events emitted in this thread in the list given, unemitted, for a step that decides
        what to report without reporting it (see evidence.stage): the Map acting on it emits them."""
        previous = self._held_events.current
        self._held_events.current = held = []
        try:
            yield held
        finally:
            self._held_events.current = previous

    def stacks(self) -> Stacks:
        """Every tracked branch that still exists, read from git config."""
        existing = self.git.local_branches()
        config = self.git.branch_config()
        return Stacks(
            StackNode(
                branch,
                parent,
                config.get((branch, GROUP_KEY.lower())) or None,
                read_ownership(branch, config.get((branch, OWNERSHIP_KEY.lower()))),
            )
            for (branch, key), parent in config.items()
            if key == PARENT_KEY.lower() and branch in existing
        )

    def save(self, stacks: Stacks) -> None:
        """Write what changed in stacks since it was read (or last saved) to
        git config: the settings that changed, and for a branch no longer
        tracked, none at all (see forget)."""
        git = self.git
        for branch, old, new in stacks.changes():
            if new is None:
                self.forget(branch)
                continue
            for key, before, after in (
                (OWNERSHIP_KEY, old and old.ownership and old.ownership.value, new.ownership and new.ownership.value),
                (GROUP_KEY, old and old.group, new.group),
                (PARENT_KEY, old and old.parent, new.parent),
            ):
                if after == before:
                    continue
                if after is None:
                    git.config_unset(branch, key)
                else:
                    git.config_set(branch, key, after)
        stacks.mark_saved()

    def set_parent(self, branch: str, parent: str) -> None:
        """Record parent as branch's parent (see Stacks.reparent)."""
        stacks = self.stacks()
        stacks.reparent(branch, parent)
        self.save(stacks)

    def matching(self, selector: str, stacks: Stacks) -> list[str]:
        """The tracked branches selector names, as a branch or a glob (as
        `git branch --list` would match it). Fails if it names none."""
        if not is_glob(selector):
            if selector not in stacks:
                raise StackError(f"{selector} isn't in a stack")
            return [selector]
        matches = [b for b in stacks if fnmatch.fnmatchcase(b, selector)]
        if not matches:
            raise StackError(f"{selector} matches no tracked branch")
        return matches

    def named(self, branches: Sequence[str], groups: Sequence[str], stacks: Stacks) -> list[str]:
        """The tracked branches that branches name (see matching), and the
        bottom branches of groups. Fails if any of them names none."""
        named = [b for selector in branches for b in self.matching(selector, stacks)]
        for group in groups:
            if group == CURRENT_GROUP:
                current = self.current_stacked_branch(stacks, "select")
                group = stacks.group(stacks.bottom(current)) or ""
                if not group:
                    named.append(current)
                    continue
            bottoms = stacks.bottoms_in(group)
            if not bottoms:
                raise StackError(f"there's no group {group}")
            named += bottoms
        return list(dict.fromkeys(named))

    def selected_stacks(
        self,
        branches: Sequence[str],
        groups: Sequence[str],
        stacks: Stacks,
        command: str,
    ) -> list[str]:
        """The branches in the stacks (see Stacks.stack_of) of the branches
        that branches and groups name (see named), or with neither, in the
        current stack. Each stack is parent-before-child."""
        if not branches and not groups:
            return stacks.stack_of(self.current_stacked_branch(stacks, command), groups=False)
        result: dict[str, None] = {}
        for branch in self.named(branches, groups, stacks):
            # Stacks never overlap, so one with branch in it is already all there.
            if branch not in result:
                result.update(dict.fromkeys(stacks.stack_of(branch, groups=False)))
        return list(result)

    def pull_request_scope(
        self,
        selected: Sequence[str],
        branches: Sequence[str],
        groups: Sequence[str],
        stacks: Stacks,
        *,
        everything: bool,
    ) -> frozenset[str]:
        """The branches of selected (what the command works on) that may be given a new pull request: each
        branch that branches name, or the current one, and every branch below it in its stack, so a
        branch's pull request never waits on a parent's that was never opened. All of selected with
        everything, with groups, or when the current branch isn't in a stack (an integration's)."""
        if everything or groups:
            return frozenset(selected)
        current = self.git.current_branch()
        names: list[str] = [current] if current is not None and current in stacks else []
        if branches:
            names = []
            for selector in branches:
                try:
                    names += self.named([selector], (), stacks)
                except StackError:
                    # A name that isn't in a stack (an integration's), which the command already checked
                    # is a branch: it adds nothing to the scope.
                    continue
        if not names:
            return frozenset(selected)
        scope: set[str] = set()
        for name in names:
            branch = name
            while branch in stacks and branch not in scope:
                scope.add(branch)
                branch = stacks.parent(branch)
        return frozenset(scope)

    def selected_bottoms(
        self, branches: Sequence[str], groups: Sequence[str], stacks: Stacks, command: str
    ) -> list[str]:
        """The bottom branches (on a stack's root) of the branches that branches
        and groups name (see named), or with neither, of the current branch.
        """
        if not branches and not groups:
            branches = [self.current_stacked_branch(stacks, command)]
        return list(dict.fromkeys(stacks.bottom(b) for b in self.named(branches, groups, stacks)))

    def current_stacked_branch(self, stacks: Stacks, command: str, hint: str | None = None) -> str:
        """Return the current branch, refusing unless it's in a stack.

        hint, if given, replaces the suggestion to switch to a stacked branch.
        """
        branch = self.git.current_branch()
        if branch is None:
            raise StackError("not on a branch")
        if branch not in stacks:
            hint = hint or f"switch to a stacked branch to {command} its stack"
            raise StackError(f"{branch} isn't in a stack; {hint}")
        return branch

    def current_checkout(self) -> str:
        """The current branch, or the commit HEAD is detached at."""
        return self.git.current_branch() or self.git.head()

    def ensure_no_operation_in_progress(self) -> None:
        if self.git.operation_in_progress():
            raise StackError(
                "a rebase, cherry-pick, revert or merge is in progress; finish it with "
                "`--continue` (or `--abort`), then rerun this command"
            )

    def ensure_clean_worktree(self) -> None:
        if self.git.has_tracked_changes():
            raise StackError("you have uncommitted changes; commit or stash them first")

    def settle(self, branch: str, forget_unfinished: bool = True, restack_completed: bool = False) -> None:
        """Record the result of an interrupted restack or pull, if there was one.

        If the rebase finished, the pending parent commit is now in the branch's
        history and becomes the new base. If it was aborted, it isn't, and the
        previous parent and base are kept.

        Likewise, if every upstream commit being cherry-picked made it onto the
        branch, the upstream tip counts as pulled. If the cherry-pick was aborted,
        or some commits were skipped, it doesn't, and the next sync tries again.

        A restack or pull that hasn't finished may also not have started yet,
        in another git-stack process. Unless forget_unfinished is set, which
        only commands that restack or pull themselves should do, it's left
        pending for that process to record. It's also left pending while
        branch is checked out or being rebased in another worktree, where it
        may have stopped on a conflict.

        Must not be called while a rebase or cherry-pick is in progress, since the
        branch hasn't been updated yet.
        """
        self.apply(self.restack_settlement(branch, forget_unfinished, restack_completed))
        for settlement in self.batch_settlements(branch, forget_unfinished):
            self.apply(settlement)
        self.apply(self.pull_settlement(branch, forget_unfinished))
        self.apply(self.upstream_fast_forward_settlement(branch, forget_unfinished))

    def apply(self, settlement: Settlement | None) -> None:
        """Write settlement, if there is one."""
        if settlement is None:
            return
        branch = settlement.branch
        if settlement.parent is not None:
            self.set_parent(branch, settlement.parent)
        for key, value in settlement.sets:
            self.git.config_set(branch, key, value)
        for key, expected in settlement.unsets:
            self.git.config_unset(branch, key, expected)

    def restack_settlement(self, branch: str, forget_unfinished: bool, completed: bool = False) -> Settlement | None:
        """What settle writes to record branch's restack, if anything,
        without writing it."""
        git = self.git
        before: str | None
        pending_base: str | None
        if (pending := git.config_get(branch, PENDING_RESTACK_KEY)) is not None:
            before, pending_base, pending_parent = pending.split(" ", 2)
            recorded = {PENDING_RESTACK_KEY: pending}
        else:
            legacy_parent = git.config_get(branch, LEGACY_PENDING_PARENT_KEY)
            if legacy_parent is None:
                return None
            pending_parent = legacy_parent
            pending_base = git.config_get(branch, LEGACY_PENDING_BASE_KEY)
            before = git.config_get(branch, LEGACY_PENDING_RESTACK_FROM_KEY)
            recorded = {
                key: value
                for key, value in (
                    (LEGACY_PENDING_PARENT_KEY, pending_parent),
                    (LEGACY_PENDING_BASE_KEY, pending_base),
                    (LEGACY_PENDING_RESTACK_FROM_KEY, before),
                )
                if value is not None
            }
        if (
            pending_base is not None
            and (completed or (before is not None and git.finished_rebase(branch, before, pending_base)))
            and git.is_ancestor(pending_base, f"refs/heads/{branch}")
        ):
            parent: str | None = pending_parent
            sets: tuple[tuple[str, str], ...] = ((BASE_KEY, pending_base),)
        elif not forget_unfinished or git.other_worktree_of(branch) is not None:
            # Another worktree may have stopped partway through it.
            return None
        else:
            parent, sets = None, ()
        # Only if it's unchanged, in case another process has started a new
        # restack since we read it.
        return Settlement(branch, parent, sets, tuple(recorded.items()))

    def batch_settlements(self, branch: str, forget_unfinished: bool) -> list[Settlement]:
        """What settle writes to record a restack of a chain (see restack_chain) that branch, its
        first, has the record of (PENDING_BATCH_KEY): for each branch of it that was rebased (it has
        moved, and has in its history the base to record, which is the tip its parent was rebased
        to, found in the parent's reflog, however far the parent has moved on since: a commit on it,
        an amend), that base, if it isn't recorded yet. Then the record's removal, last: only once
        every branch is settled, or, for what's left, by a command that may drop an unfinished
        restack (an aborted rebase leaves the tips where they were), and not while a branch is in
        another worktree. The rest is as for restack_settlement."""
        git = self.git
        record = git.config_get(branch, PENDING_BATCH_KEY)
        if record is None:
            return []
        parent, onto, *members = record.split(" ")
        chain = [(name, before) for name, _, before in (member.partition(":") for member in members)]
        # What each branch's base would be: where its parent was rebased to, or None if that's not known
        # (its parent's reflog is gone): that base stays, and is reported when the branch is next
        # restacked, as a rebase by hand is.
        bases: list[str | None] = [onto]
        for name, before in chain[:-1]:
            bases.append(self.rebased_tip(name, before))
        settlements: list[Settlement] = []
        valid = 0
        for position, ((name, before), base) in enumerate(zip(chain, bases, strict=True)):
            moved = git.rev(f"refs/heads/{name}") not in (None, before)
            if moved and (base is None or git.is_ancestor(base, f"refs/heads/{name}")):
                valid += 1
                parent_of_name = chain[position - 1][0] if position else parent
                # Only what would change something, so a branch whose base isn't known (its parent's reflog is
                # gone) isn't settled again and again.
                if (base is not None and git.config_get(name, BASE_KEY) != base) or (
                    git.config_get(name, PARENT_KEY) != parent_of_name
                ):
                    settlements.append(Settlement(name, parent_of_name, ((BASE_KEY, base),) if base else ()))
        removal = Settlement(branch, None, (), ((PENDING_BATCH_KEY, record),))
        if valid == len(chain):
            # Removed last, once every base is written: until then it's what's left to finish.
            return [*settlements, removal]
        if not forget_unfinished or any(git.other_worktree_of(name) is not None for name, _ in chain):
            # What's left is not started yet in another git-stack process, or stopped in another worktree.
            return settlements
        # Only if it's unchanged, in case another process has started a new restack since.
        return [*settlements, removal]

    def rebased_tip(self, branch: str, before: str) -> str | None:
        """The commit branch was moved to from before, the one after it in its reflog, or None if
        its reflog doesn't have before."""
        tips = self.git.reflog_tips(branch)
        return tips[tips.index(before) - 1] if before in tips and tips.index(before) > 0 else None

    def pull_settlement(self, branch: str, forget_unfinished: bool) -> Settlement | None:
        """What settle writes to record a pull into branch, if anything,
        without writing it."""
        git = self.git
        pending_pulled = git.config_get(branch, PENDING_PULLED_KEY)
        if pending_pulled is None:
            return None
        sets: list[tuple[str, str]] = []
        pull_from = git.config_get(branch, PENDING_PULL_FROM_KEY)
        pending_upstream = git.config_get(branch, PENDING_PULL_UPSTREAM_KEY)
        identities = git.config_get(branch, PENDING_PULL_IDENTITIES_KEY)
        picked = Counter((identities or "").splitlines())
        # Cherry-picking keeps each commit's author, date and subject, even
        # when the user resolves a conflict.
        if (
            pull_from
            and picked
            and git.is_ancestor(pull_from, f"refs/heads/{branch}")
            and picked <= git.identity_counts(Revisions(f"refs/heads/{branch}", exclude=pull_from))
        ):
            if pending_upstream is None or pending_upstream == self.upstream_identity(branch):
                sets.append((PULLED_KEY, pending_pulled))
                if pending_upstream is not None:
                    sets.append((PULLED_UPSTREAM_KEY, pending_upstream))
        elif not forget_unfinished or git.other_worktree_of(branch) is not None:
            return None
        unsets = (
            (PENDING_PULLED_KEY, pending_pulled),
            (PENDING_PULL_FROM_KEY, pull_from),
            (PENDING_PULL_UPSTREAM_KEY, pending_upstream),
            (PENDING_PULL_IDENTITIES_KEY, identities),
            (LEGACY_PULL_IDENTITIES_KEY, None),
        )
        return Settlement(branch, None, tuple(sets), unsets)

    def upstream_fast_forward_settlement(self, branch: str, forget_unfinished: bool) -> Settlement | None:
        """Record an upstream fast-forward only once its exact tip is in the branch."""
        git = self.git
        pending = git.config_get(branch, PENDING_UPSTREAM_FF_KEY)
        if pending is None:
            return None
        upstream_tip, base, identity = pending.split(" ", 2)
        sets: tuple[tuple[str, str], ...] = ()
        unsets = ((PENDING_UPSTREAM_FF_KEY, pending),)
        if identity == self.upstream_identity(branch) and git.is_ancestor(upstream_tip, f"refs/heads/{branch}"):
            sets = ((BASE_KEY, base), (PULLED_KEY, upstream_tip), (PULLED_UPSTREAM_KEY, identity))
            unsets += ((TRACK_UPSTREAM_KEY, None),)
        elif not forget_unfinished or git.other_worktree_of(branch) is not None:
            return None
        return Settlement(branch, None, sets, unsets)

    def settle_all(self, forget_unfinished: bool = True) -> None:
        for branch in self.stacks():
            self.settle(branch, forget_unfinished)

    def settle_waiting(self) -> bool:
        """Whether settle_all(forget_unfinished=False) would record anything
        now, found without writing or taking the lock. Never while a rebase,
        cherry-pick, revert or merge is in progress (see settle)."""
        if self.git.operation_in_progress():
            return False
        return any(
            self.restack_settlement(branch, forget_unfinished=False)
            or self.batch_settlements(branch, forget_unfinished=False)
            or self.pull_settlement(branch, forget_unfinished=False)
            or self.upstream_fast_forward_settlement(branch, forget_unfinished=False)
            for branch in self.stacks()
        )

    def recorded_base(self, branch: str, parent: str) -> str:
        """Return branch's base, checking that it is still in the branch's history."""
        base = self.git.config_get(branch, BASE_KEY)
        if base is None or not self.git.is_ancestor(base, f"refs/heads/{branch}"):
            raise BrokenStackError(
                f"{branch}'s recorded base isn't in its history (was it rebased by hand?); "
                f"fix it with `git stack track {parent} --base <sha>`"
            )
        return base

    def needs_restack(self, branch: str, parent: str, base: str | None, parent_tip: str, latest: bool) -> bool:
        """Whether branch, last rebased onto base, has to be rebased onto
        parent_tip, its parent's tip.

        It does if its parent moved since, except when the parent is a stack's
        root (e.g. main) and branch is still on the root's history: then it
        stays where it is unless it conflicts with the root's tip, or latest
        is set, so its pull request isn't rewritten (rerunning CI and maybe
        dismissing reviews) every time main moves.
        """
        if base == parent_tip:
            return False
        if (
            base is None
            or latest
            or any(self.git.config_get(parent, key) is not None for key in (PARENT_KEY, INTEGRATION_KEY))
        ):
            return True
        return not self.git.is_ancestor(base, parent_tip) or self.conflicts(branch, parent_tip)

    def conflicts(self, branch: str, parent_tip: str) -> bool:
        """Whether merging branch into parent_tip would conflict."""
        tip = self.git.tip(branch)
        return self.remembered(
            branch, CONFLICT_CHECK_KEY, [tip, parent_tip], lambda: self.git.conflicts(tip, parent_tip)
        )

    def remembered(self, branch: str, key: str, inputs: list[str], check: Callable[[], bool]) -> bool:
        """check(), which depends only on the commits inputs, remembered as
        branch's key in the check cache (see CheckCache) as
        "<inputs...> true|false", so it isn't run again until one of them
        changes. Failing to remember it only means checking again next time.
        """
        cached = (self.checks.get(branch, key) or "").split()
        if cached[:-1] == inputs and cached[-1:] in (["true"], ["false"]):
            return cached[-1] == "true"
        result = check()
        self.remember_check_result(branch, key, inputs, str(result).lower())
        return result

    def remember_check_result(self, branch: str, key: str, inputs: list[str], result: str) -> None:
        if self._write_checks:
            self.checks.set(branch, key, " ".join([*inputs, result]))

    @contextmanager
    def writing_checks(self) -> Generator[None]:
        """Write what the command's checks learned to the check cache, for the
        branches still tracked, once, when the block (the command) ends, failed
        or not, since a failed command's answers hold too (see CheckCache).
        Writing never raises: not writing only means checking again. Hold it
        around a command plan, not inside one: the config read it may make would
        join that plan and resume it, running again what failed."""
        try:
            yield
        finally:
            if self._checks is not None:
                with suppress(StackError):
                    self._checks.flush({b for (b, k) in self.git.branch_config() if k == PARENT_KEY.lower()})

    @contextmanager
    def read_only_checks(self) -> Generator[None]:
        """Reuse saved evidence during a preview without writing new answers."""
        previous = self._write_checks
        self._write_checks = False
        try:
            yield
        finally:
            self._write_checks = previous

    def restack_branch(self, branch: str, parent: str, latest: bool = False) -> bool:
        """Rebase branch's own commits onto parent's current tip, if it needs it
        (see needs_restack).

        parent may differ from the recorded one (restack --onto); it is recorded
        only once the rebase has finished.

        Returns False, changing nothing, if branch needs rebasing but is checked
        out in another worktree.
        """
        git = self.git
        parent_tip = git.rev(f"refs/heads/{parent}")
        if parent_tip is None:
            raise BrokenStackError(
                f"{branch}'s parent {parent} doesn't exist. "
                + events.move_off_missing_parent(branch, parent, git.config_get(branch, BASE_KEY))
            )
        base = self.recorded_base(branch, parent)
        if not self.needs_restack(branch, parent, base, parent_tip, latest):
            # There's no rebase to wait for.
            self.set_parent(branch, parent)
            return True
        branch_ref = f"refs/heads/{branch}"
        rebase_merges = git.has_merges(branch_ref, base)
        if rebase_merges:
            self.ensure_fresh_trunk_bases((branch,))
        if (worktree := git.other_worktree_of(branch)) is not None:
            self.emit(events.NotRestackedInOtherWorktree(branch, str(worktree)))
            return False
        if rebase_merges:
            self.ensure_restackable_merges(branch, parent, base, parent_tip)
        self.emit(events.Restacking(branch, parent))
        git.config_set(branch, PENDING_RESTACK_KEY, f"{git.tip(branch)} {parent_tip} {parent}")
        if git.rebase(base, branch, onto=parent_tip, update_refs=False, rebase_merges=True if rebase_merges else None):
            self.settle(branch, restack_completed=True)
            return True
        if git.operation_in_progress():
            raise self.stopped(f"restacking {branch}", "rebase", "rerun this command to finish the stack")
        git.config_unset(branch, PENDING_RESTACK_KEY)
        raise StackError(f"restacking {branch} onto {parent} failed; see git's output above")

    def ensure_restackable_merges(self, branch: str, parent: str, base: str, parent_tip: str) -> None:
        """Check that rebase can recreate the merges, with no side history outside its new base."""
        git = self.git
        merges = git.commits(f"refs/heads/{branch}", [base], merges=True)
        for merge in merges:
            if git.merge_has_own_changes(merge):
                reason = "isn't a clean two-parent merge"
            elif any(not git.is_ancestor(base, tip) and not git.is_ancestor(tip, parent_tip) for tip in merge.parents):
                reason = "has a parent outside both the replay range and the new base"
            else:
                continue
            track = shlex.join(("git", "stack", "track", parent, branch, "--base"))
            raise StackError(
                f"{branch} contains merge commits and {merge.id} {reason}. "
                f"Restack it manually while preserving merges, then run `{track} <sha>`"
            )

    def stale_trunk_base(self, branch: str) -> tuple[str, str, str] | None:
        """Find a repair candidate when every merge in the replay range belongs to trunk."""
        git = self.git
        parent = git.config_get(branch, PARENT_KEY)
        base = git.config_get(branch, BASE_KEY)
        if (
            not parent
            or not base
            or any(git.config_get(parent, key) is not None for key in (PARENT_KEY, INTEGRATION_KEY))
        ):
            return None
        trunk = git.rev(f"refs/heads/{parent}")
        if trunk is None:
            return None
        upstream = git.rev(f"{parent}@{{upstream}}") if git.config_get(parent, "merge") else None
        if upstream and upstream != trunk and git.is_ancestor(trunk, upstream):
            trunk = upstream
        if base == trunk:
            return None
        branch_ref = f"refs/heads/{branch}"
        tip = git.rev(branch_ref)
        if tip is None:
            return None
        fork = self.stale_trunk_fork(branch, base, trunk, tip)
        return (parent, fork, trunk) if fork else None

    def stale_trunk_fork(self, branch: str, base: str, trunk: str, tip: str) -> str | None:
        """Return a repair point, caching only checks on a complete commit graph."""
        git = self.git
        inputs = [tip, base, trunk]
        cacheable = is_object_id(base) and git.cacheable_history()
        if cacheable:
            cached = (self.checks.get(branch, STALE_BASE_CHECK_KEY) or "").split()
            if cached[:-1] == inputs:
                if cached[-1] == "-":
                    return None
                if is_object_id(cached[-1]):
                    return cached[-1]

        # A concurrent replacement, graft or shallow fetch must not change
        # a result that will outlive this snapshot under ordinary commit IDs.
        literal = cacheable
        try:
            forks = git.merge_bases(trunk, tip, literal_history=literal)
            fork = forks[0] if len(forks) == 1 else None
            is_candidate = (
                fork is not None and fork not in (base, tip) and git.check_ancestry(base, fork, literal_history=literal)
            )
        except StackError:
            # A missing object or a failed probe is not evidence of a clean base.
            return None
        if (
            fork is None
            or not is_candidate
            or not git.has_merges(fork, base, literal_history=literal)
            or git.has_merges(tip, fork, literal_history=literal)
        ):
            fork = None
        if cacheable:
            self.remember_check_result(branch, STALE_BASE_CHECK_KEY, inputs, fork or "-")
        return fork

    def ensure_fresh_trunk_bases(
        self, branches: Iterable[str], *, skip: Callable[[str, str, str], bool] | None = None
    ) -> None:
        for branch in branches:
            stale = self.stale_trunk_base(branch)
            if stale is None:
                continue
            parent, fork, trunk = stale
            if skip is not None and skip(branch, parent, trunk):
                continue
            repair = shlex.join(("git", "stack", "track", parent, branch, "--base", fork))
            raise StackError(
                f"{branch}'s recorded base puts trunk merge commits in its restack range. "
                f"If {fork} is the intended fork, run `{repair}` and retry"
            )

    def can_restack_in_a_chain(self, branch: str, parent: str, before: str | None, latest: bool) -> bool:
        """Whether branch can be rebased with the chain of branches it follows, whose last
        is before (None if it starts the chain), by one `git rebase --onto`: it's stacked on
        before, and has a base (so one rebase replays what's after it) that is before's tip,
        which before's rebase moves. The first needs restacking, as restack_branch checks.

        Branches in other worktrees and chains that would replay a merge are
        handled one at a time by restack_branch."""
        git = self.git
        parent_tip = git.rev(f"refs/heads/{parent}")
        if parent_tip is None or any(git.config_get(b, INTEGRATION_KEY) is not None for b in (branch, parent)):
            return False
        try:
            base = self.recorded_base(branch, parent)
        except BrokenStackError:
            return False
        if before is None:
            # A branch with no commits of its own is outside what the rebase replays, so git would
            # leave it where it is: that's for restack_branch.
            if git.tip(branch) == base or not self.needs_restack(branch, parent, base, parent_tip, latest):
                return False
        elif base != parent_tip:
            return False
        return git.other_worktree_of(branch) is None

    def chain_to_restack(self, first: str, candidates: set[str], stacks: Stacks, latest: bool) -> list[str]:
        """The longest chain of branches, from first, that one `git rebase --update-refs` can
        replay (see can_restack_in_a_chain), each one of candidates stacked on the one
        before; or none, if it isn't at least two, or any has merge commits in it. Where a
        branch has more than one branch stacked on it, the chain follows the first that fits:
        the others are restacked after, on the branch once it's moved."""
        chain: list[str] = []
        branch: str | None = first
        while branch is not None and self.can_restack_in_a_chain(
            branch, stacks.parent(branch), chain[-1] if chain else None, latest
        ):
            chain.append(branch)
            branch = next(
                (
                    child
                    for child in stacks.children(branch)
                    if child in candidates and self.can_restack_in_a_chain(child, branch, branch, latest)
                ),
                None,
            )
        if len(chain) < 2:
            return []
        # A merge needs its own merge-preserving rebase with update-refs disabled.
        base = self.git.config_get(chain[0], BASE_KEY)
        if base is None:
            return []
        if self.git.has_merges(f"refs/heads/{chain[-1]}", base):
            return []
        # `--update-refs` also moves every other branch that points at a commit it replays (a backup
        # of one of these, say), which is not ours to move: leave the chain to restack_branch.
        inside = self.git.refs_containing(base, merged=f"refs/heads/{chain[-1]}", pattern="refs/heads/")
        in_chain = {f"refs/heads/{name}" for name in chain}
        if any(name not in in_chain and oid != base for name, oid in inside.items()):
            return []
        return chain

    def restack_chain(self, chain: list[str], stacks: Stacks) -> None:
        """Rebase a chain of branches (see chain_to_restack) with one `git rebase --update-refs`
        of the last, which moves each of the others as it passes them, once it has finished:
        until then no branch has moved, so an abort leaves every one as it was, and a conflict
        is resolved in the one rebase, however many branches it's in.

        Where each was is recorded first, in one setting (see PENDING_BATCH_KEY), so that a
        rebase that stops, or a process that's interrupted or killed at any point, is recorded by
        settle: for the whole chain it's two writes, not two for each branch."""
        git = self.git
        first, last = chain[0], chain[-1]
        parent = stacks.parent(first)
        parent_tip = git.tip(parent)
        base = self.recorded_base(first, parent)
        before = {branch: git.tip(branch) for branch in chain}
        for branch in chain:
            self.emit(events.Restacking(branch, stacks.parent(branch)))
        # Read before the record is written, which makes the config be read again.
        reparented = [branch for branch in chain if git.config_get(branch, PARENT_KEY) != stacks.parent(branch)]
        record = " ".join([parent, parent_tip, *(f"{branch}:{before[branch]}" for branch in chain)])
        git.config_set(first, PENDING_BATCH_KEY, record)
        # git leaves a branch that's checked out alone when it updates the others a rebase passes,
        # so, before it starts, we can't be on one: the rebase moves to `last` anyway.
        if git.current_branch() in chain[:-1]:
            git.switch(last)
        if git.rebase(base, last, onto=parent_tip, update_refs=True):
            if unmoved := [branch for branch in chain if git.tip(branch) == before[branch]]:
                git.config_unset(first, PENDING_BATCH_KEY, record)
                raise StackError(
                    f"git rebased {last} but left {', '.join(unmoved)} where it was, so they're out of step: "
                    f"restore them with `git branch -f <branch> <commit>` from `git reflog` before restacking"
                )
            # The rebase finished, so each branch has its parent's new tip in its history: that's its
            # base (settle does the same for a rebase that was stopped and then finished by hand).
            bases = [parent_tip, *(git.tip(branch) for branch in chain[:-1])]
            for branch in reparented:
                self.set_parent(branch, stacks.parent(branch))
            for branch, new_base in zip(chain, bases, strict=True):
                git.config_set(branch, BASE_KEY, new_base)
            git.config_unset(first, PENDING_BATCH_KEY, record)
            return
        if git.operation_in_progress():
            raise self.stopped(
                f"restacking {self.conflicting_branch(chain, before)}",
                "rebase",
                "rerun this command to finish the stack",
            )
        git.config_unset(first, PENDING_BATCH_KEY, record)
        raise StackError(f"restacking {first} onto {parent} failed; see git's output above")

    def conflicting_branch(self, chain: list[str], before: dict[str, str]) -> str:
        """The branch of chain whose commit the stopped rebase of it couldn't apply, or the first
        if git doesn't say (REBASE_HEAD is the commit it was applying)."""
        git = self.git
        applying = git.rev("REBASE_HEAD")
        if applying is None:
            return chain[0]
        return next((branch for branch in chain if git.is_ancestor(applying, before[branch])), chain[0])

    def restack_all(self, branches: Iterable[str], stacks: Stacks, latest: bool = False) -> list[str]:
        """Restack branches, parent-before-child, returning the ones blocked by another worktree.

        Branches that follow one another are rebased together (see restack_chain)."""
        original = self.git.current_branch()
        skipped: set[str] = set()
        branches = list(branches)
        wanted = set(branches)
        done: set[str] = set()
        for branch in branches:
            parent = stacks.parent(branch)
            if branch in done:
                continue
            if parent in skipped:
                self.emit(events.ParentSkipped(branch, parent))
                skipped.add(branch)
            elif chain := self.chain_to_restack(branch, wanted, stacks, latest):
                self.restack_chain(chain, stacks)
                done.update(chain)
            elif not self.restack_branch(branch, parent, latest):
                skipped.add(branch)
        if original and self.git.current_branch() != original:
            self.git.switch(original)
        return sorted(skipped)

    def unpulled_commits(self, branch: str, parent: str, upstream_tip: str) -> list[str]:
        """Non-merge commits on upstream_tip that branch doesn't have, oldest first.

        A commit counts as already present if branch (or parent) contains it or an
        equivalent patch, if branch ever pointed at it or a descendant of it, or if
        an earlier pull or push already took it (so the old copies of commits we
        have since rebased don't count).

        upstream_tip must be a commit ID, not a ref, since the answer is
        remembered for the commits asked about.
        """
        git = self.git
        tip = git.tip(branch)
        if tip == upstream_tip:
            return []
        pulled = self.pulled_tip(branch)
        if pulled == upstream_tip and git.rev(upstream_tip) == upstream_tip:
            return []
        known = [tip, *git.reflog_tips(branch)]
        for ref in (f"refs/heads/{parent}", pulled):
            commit = git.rev(ref) if ref else None
            if commit:
                known.append(commit)
        # Commits don't change, so neither does the answer for the same ones,
        # which a command can ask for several times (e.g. before pulling, and
        # again before pushing).
        key = (upstream_tip, *known)
        if (cached := self._unpulled.get(key)) is not None:
            return list(cached)
        # Each commit, then its parents.
        walked = git.commits(upstream_tip, exclude=known)
        unseen = {commit.id for commit in walked}
        if any(len(commit.parents) > 1 for commit in walked):
            raise UnseenUpstreamMerges(branch, tuple(commit.id for commit in walked))
        commits: list[str] = []
        if unseen:
            new_patches = git.new_patches(tip, upstream_tip)
            commits = [commit for commit in new_patches if commit in unseen]
        self._unpulled[key] = tuple(commits)
        return commits

    def upstream_identity(self, branch: str) -> str | None:
        remote = self.git.config_get(branch, "remote")
        ref = self.git.config_get(branch, "merge")
        return f"{remote} {ref}" if remote and ref and remote != "." else None

    def pulled_tip(self, branch: str) -> str | None:
        """The recorded tip only if it belongs to the branch's current upstream."""
        git = self.git
        recorded = git.config_get(branch, PULLED_UPSTREAM_KEY)
        current = self.upstream_identity(branch)
        if recorded is not None:
            return git.config_get(branch, PULLED_KEY) if recorded == current else None
        # Older versions only recorded tips for same-named upstreams.
        remote = git.config_get(branch, "remote")
        return git.config_get(branch, PULLED_KEY) if remote and git.tracks_same_name(branch, remote) else None

    def ensure_upstream_not_rewritten(
        self, branch: str, parent: str, remote: str, allow: bool, command: SyncCommand
    ) -> None:
        """Refuse ambiguous upstream changes until the user explicitly chooses to pull them."""
        git = self.git
        if git.remote_branch(branch) is None:
            return
        upstream = git.rev(f"{branch}@{{upstream}}")
        if upstream is None or not self.unpulled_commits(branch, parent, upstream) or allow:
            return
        tip = git.tip(branch)
        if git.is_ancestor(tip, upstream):
            return
        previous = self.pulled_tip(branch)
        if previous and git.rev(previous) and git.is_ancestor(previous, upstream):
            return
        upstream_name = git.upstream_name(branch)
        raise StackError(
            f"{branch}'s upstream has unseen commits after its history was rewritten or its previous tip is unknown; "
            f"inspect `git log --left-right --oneline {branch}...{upstream_name}`. "
            f"To pull them, rerun `git stack {command.value} --rewritten-upstream`; "
            "to replace the remote with local history, use `git stack push --force`"
        )

    def ensure_pull_tracked_upstream(
        self, branch: str, commits: Sequence[str], allowed: bool, command: SyncCommand
    ) -> None:
        git = self.git
        tracked_upstream = git.config_get(branch, TRACK_UPSTREAM_KEY)
        if tracked_upstream and not allowed and any(git.is_ancestor(commit, tracked_upstream) for commit in commits):
            raise StackError(
                f"{branch}'s upstream has unseen commits from before it was re-tracked; "
                f"inspect them before proceeding. If they are wanted, rerun `git stack {command.value} --pull-tracked-upstream`; "
                "if they are obsolete copies of your own work, use `git stack push --force` to replace them"
            )

    def upstream_merge_fast_forward_base(self, branch: str, parent: str, upstream_tip: str) -> str | None:
        """Which base to record if the upstream extends the branch on the same parent history."""
        git = self.git
        if not git.is_ancestor(f"refs/heads/{branch}", upstream_tip):
            return None
        base = self.recorded_base(branch, parent)
        parent_tip = git.tip(parent)
        if not git.is_ancestor(base, parent_tip):
            return None
        return parent_tip if git.is_ancestor(parent_tip, upstream_tip) else base

    def fast_forward_upstream(self, branch: str, upstream_tip: str, base: str) -> bool:
        """Take an upstream merge as-is, using the standard checkout and ref guards."""
        git = self.git
        if (worktree := git.other_worktree_of(branch)) is not None:
            self.emit(events.NotPulledInOtherWorktree(branch, str(worktree)))
            return False
        identity = self.upstream_identity(branch)
        assert identity is not None
        previous = git.tip(branch)
        checked_out = branch == git.current_branch()
        git.config_set(branch, PENDING_UPSTREAM_FF_KEY, f"{upstream_tip} {base} {identity}")
        plan = git.plan()
        plan.add(git.fast_forward_node(branch, previous, upstream_tip, checked_out=checked_out))
        git.execute_plan(plan, ("merge",) if checked_out else ("update-ref",))
        self.apply(self.upstream_fast_forward_settlement(branch, True))
        self.emit(events.FastForwarded(branch, git.upstream_name(branch)))
        return True

    def pull_upstream(
        self, branch: str, parent: str, remote: str, pull_tracked_upstream: bool, command: SyncCommand
    ) -> bool:
        """Cherry-pick commits that others pushed to branch's upstream onto branch,
        for command, which its messages say to rerun.

        Uses the branch's configured remote-tracking upstream, which can have
        a different name. Commits already in its stack parent are not replayed.

        Returns False, changing nothing, if there are commits to pull but branch
        is checked out in another worktree.
        """
        git = self.git
        if git.remote_branch(branch) is None:
            return True
        upstream_tip = git.rev(f"{branch}@{{upstream}}")
        if upstream_tip is None:
            return True
        commits = self.unpulled_commits(branch, parent, upstream_tip)
        if not commits:
            return True
        self.ensure_pull_tracked_upstream(branch, commits, pull_tracked_upstream, command)
        if (worktree := git.other_worktree_of(branch)) is not None:
            self.emit(events.NotPulledInOtherWorktree(branch, str(worktree)))
            return False
        self.emit(events.PullingUpstream(branch, len(commits)))
        git.config_set(branch, PENDING_PULL_FROM_KEY, git.tip(branch))
        git.config_set(branch, PENDING_PULLED_KEY, upstream_tip)
        if (identity := self.upstream_identity(branch)) is not None:
            git.config_set(branch, PENDING_PULL_UPSTREAM_KEY, identity)
        git.config_set(
            branch,
            PENDING_PULL_IDENTITIES_KEY,
            "\n".join(sorted(git.identity_counts(Revisions(commits, no_walk=True)).elements())),
        )
        git.switch(branch)
        if git.cherry_pick(commits):
            self.settle(branch)
            git.config_unset(branch, TRACK_UPSTREAM_KEY)
            return True
        if git.operation_in_progress():
            stopped = self.stopped(
                f"pulling upstream commits into {branch}", "cherry-pick", f"rerun `git stack {command.value}`"
            )
            raise StackError(
                f"{stopped}\nIf these are old copies of your own rewritten commits, "
                "run `git cherry-pick --abort` and inspect the remote history before using `git stack push --force`."
            ) from stopped
        git.config_unset(branch, PENDING_PULLED_KEY)
        git.config_unset(branch, PENDING_PULL_FROM_KEY)
        git.config_unset(branch, PENDING_PULL_UPSTREAM_KEY)
        git.config_unset(branch, PENDING_PULL_IDENTITIES_KEY)
        git.config_unset(branch, LEGACY_PULL_IDENTITIES_KEY)
        raise StackError(f"pulling upstream commits into {branch} failed; see git's output above")

    def take_upstream_rebase(
        self,
        branch: str,
        parent: str,
        remote: str,
        allow_rewritten: bool = False,
        *,
        checks: UpstreamRebaseChecks | None = None,
    ) -> bool:
        """Move branch to its upstream if that's branch's own commits rebased
        onto parent somewhere else (e.g. by GitHub's "Rebase stack" button),
        so they're neither pulled in again nor pushed over. Its base becomes
        where the upstream forks from parent. Returns whether it moved.

        Only if branch hasn't changed since it was last pushed or pulled, so
        no local work is lost, and the upstream has the same commits, by
        author, date and subject, with nobody else's added. Not if branch is
        checked out in another worktree.
        """
        git = self.git
        if (target := self.upstream_rebase_target(branch, parent, remote, allow_rewritten, checks=checks)) is None:
            return False
        tip, upstream_tip, new_base = target
        if branch == git.current_branch():
            # Like a fast-forward, it keeps uncommitted changes, or fails
            # without touching them.
            git.reset_keep(upstream_tip)
            # A checkout can change the attributes used when generating or applying patches.
            if checks is not None:
                checks.replays.clear()
        elif git.other_worktree_of(branch) is not None:
            return False
        else:
            git.update_branch(branch, upstream_tip, tip)
        git.config_set(branch, BASE_KEY, new_base)
        git.config_set(branch, PULLED_KEY, upstream_tip)
        if (identity := self.upstream_identity(branch)) is not None:
            git.config_set(branch, PULLED_UPSTREAM_KEY, identity)
        self.emit(events.TookUpstreamRebase(branch, f"{remote}/{branch}"))
        return True

    def upstream_rebase_checks(self, branches: Sequence[str], stacks: Stacks, remote: str) -> UpstreamRebaseChecks:
        """Batch the history reads and likely replay comparisons before moving branches."""
        git = self.git
        walks, forks_by_range = self.upstream_rebase_ranges(branches, stacks, remote)
        if not walks:
            return UpstreamRebaseChecks({}, {})

        histories = git.read_each({walk: (("rev-list-all", walk), functools.partial(RevList, walk)) for walk in walks})
        # Moving even an unchecked-out branch can change the tree Git reads attributes from.
        if git.uses_tree_attributes():
            return UpstreamRebaseChecks(histories, {})
        comparisons: dict[tuple[Revisions, Revisions], tuple[Hashable, Callable[[], CompareReplayedTrees]]] = {}
        for (local_walk, upstream_walk), fork in forks_by_range.items():
            ours, theirs = histories.get(local_walk), histories.get(upstream_walk)
            if (
                not ours
                or not theirs
                or any(len(commit.parents) > 1 for history in (ours, theirs) for commit in history)
            ):
                continue
            if git.replay_comparison(fork, ours[::-1], theirs[::-1]) is not None:
                comparisons[local_walk, upstream_walk] = (
                    ("replay", fork, local_walk, upstream_walk),
                    functools.partial(replay_comparison, git, fork, ours[::-1], theirs[::-1]),
                )
        # Leave any failed check to the parent-first adoption, so errors surface in order.
        return UpstreamRebaseChecks(histories, git.read_each(comparisons) if comparisons else {})

    def upstream_rebase_ranges(
        self, branches: Sequence[str], stacks: Stacks, remote: str
    ) -> tuple[list[Revisions], dict[tuple[Revisions, Revisions], str]]:
        """The histories to prefetch and the likely fork for each pair to compare."""
        git = self.git
        walks: dict[Revisions, None] = {}
        forks_by_range: dict[tuple[Revisions, Revisions], str] = {}
        for branch in branches:
            inputs = self.upstream_rebase_inputs(branch, remote)
            if inputs is None:
                continue
            tip, upstream_tip, base = inputs
            if not is_object_id(base):
                continue
            if not walks and not git.cacheable_history():
                return [], {}
            local_walk = Revisions(tip, exclude=base)
            walks[local_walk] = None
            parent = stacks.parent(branch)
            upstream = git.rev(f"{parent}@{{upstream}}")
            local = git.rev(f"refs/heads/{parent}")
            # Prefer the newer tip when linear. After a stack rebase the parent's upstream
            # is normally the child's new base, but a tracking ref can also be stale.
            forks = (upstream, local)
            if upstream and local and upstream != local and git.is_ancestor(upstream, local):
                forks = (local, upstream)
            for fork in dict.fromkeys(forks):
                if fork is not None and git.is_ancestor(fork, upstream_tip):
                    upstream_walk = Revisions(upstream_tip, exclude=fork)
                    walks[upstream_walk] = None
                    forks_by_range[local_walk, upstream_walk] = fork
                    break
        return list(walks), forks_by_range

    def upstream_rebase_inputs(self, branch: str, remote: str) -> tuple[str, str, str] | None:
        """The local tip, upstream tip, and recorded base if the branch might adopt its upstream."""
        git = self.git
        if not git.tracks_same_name(branch, remote):
            return None
        tip = git.tip(branch)
        upstream_tip = git.rev(f"{branch}@{{upstream}}")
        base = git.config_get(branch, BASE_KEY)
        if upstream_tip in (None, tip) or base is None or git.config_get(branch, PULLED_KEY) != tip:
            return None
        return tip, upstream_tip, base

    def upstream_rebase_target(
        self,
        branch: str,
        parent: str,
        remote: str,
        allow_rewritten: bool = False,
        *,
        checks: UpstreamRebaseChecks | None = None,
    ) -> tuple[str, str, str] | None:
        """Find the local tip, rebased upstream tip, and new base without moving the branch."""
        inputs = self.upstream_rebase_inputs(branch, remote)
        if inputs is None:
            return None
        tip, upstream_tip, base = inputs
        git = self.git
        if checks is not None and checks.histories and not git.cacheable_history():
            checks = None
        histories = checks.histories if checks is not None else None
        local_walk = Revisions(tip, exclude=base)
        own = git.identity_counts(local_walk, histories=histories)
        # The upstream may be on commits the local parent doesn't have yet,
        # e.g. main's latest, when it hasn't been fetched and fast-forwarded.
        forks = (git.merge_base(ref, upstream_tip) for ref in (f"refs/heads/{parent}", f"{parent}@{{upstream}}"))
        new_base = next(
            (
                f
                for f in forks
                if f and git.identity_counts(Revisions(upstream_tip, exclude=f), histories=histories) == own
            ),
            None,
        )
        if not own or new_base is None:
            return None
        if git.has_merges(tip, base) or git.has_merges(upstream_tip, new_base):
            raise StackError(
                f"{remote}/{branch} may be a rebased copy of {branch}, but contains merge commits; "
                "inspect both histories before deciding how to proceed"
            )
        upstream_walk = Revisions(upstream_tip, exclude=new_base)
        matches = checks.replays.get((local_walk, upstream_walk)) if checks is not None else None
        if matches is None:
            matches = git.is_rebased_copy(base, tip, new_base, upstream_tip, histories=histories)
        if not matches:
            if allow_rewritten:
                return None
            raise StackError(
                f"{remote}/{branch} has commits matching {branch}'s authors, dates and subjects "
                "but different changes; inspect both histories. To replay the upstream changes, run "
                "`git stack pull --rewritten-upstream`; to replace the remote history, "
                "run `git stack push --force`"
            )
        return tip, upstream_tip, new_base

    def stopped(self, what: str, command: str, then: str) -> StackError:
        """The error for a rebase or cherry-pick (command) that stopped partway
        through what, saying how to carry on."""
        if self.git.has_conflicts():
            return StackError(f"{what} stopped on a conflict. Resolve it, run `git {command} --continue`, then {then}")
        # `git rebase --continue` retries the commit that couldn't be applied,
        # but `git cherry-pick --continue` skips it, so a cherry-pick has to be
        # started over.
        carry_on = "`git rebase --continue`" if command == "rebase" else f"`git {command} --abort`"
        return StackError(
            f"{what} stopped without a conflict; see git's output above (e.g. an untracked "
            f"file is in the way: move or delete it). Fix that, run {carry_on}, then {then}"
        )

    def fetch(self, remote: str, *, plan: Plan | None = None) -> None:
        """Fetch remote with --prune, saying so first, since in a busy
        repository it can take a while."""
        self.emit(events.Fetching(remote))
        self.git.fetch(remote, plan=plan)

    def trunk_upstream(self, root: str) -> TrunkUpstream | None:
        """An ordinary local root's upstream if it exists and is at another commit."""
        git = self.git
        if (
            git.config_get(root, INTEGRATION_KEY) is not None
            or not git.local_branch_exists(root)
            or git.upstream_is_at_tip(root)
        ):
            return None
        upstream = git.upstream_name(root, check=False)
        if not upstream:
            return None
        upstream_ref = git.upstream_ref(root)
        old, new = git.tip(root), git.rev(upstream_ref) if upstream_ref else None
        if new is None or old == new:
            return None
        return TrunkUpstream(upstream, upstream_ref, old, new)

    def fast_forward_target(self, root: str, upstream: TrunkUpstream | None) -> str | None:
        """The ref of root's upstream (as trunk_upstream gives it), if
        fast_forward_trunks would move root to it, or None if it would leave
        root where it is."""
        git = self.git
        if upstream is None or not git.is_ancestor(upstream.old, upstream.new):
            return None
        if root != git.current_branch() and git.worktree_of(root) is not None:
            return None
        return upstream.ref

    def fast_forward_trunks(self, roots: Iterable[str], *, plan: Plan | None = None) -> None:
        """Fast-forward untracked local parents (e.g. main) to their upstreams, all in one Plan.

        What each root's decision says is reported in the order of roots, as the writes finish: a
        root that was fast-forwarded is reported once its write is done, and a failed write ends the
        report there, with the roots before it already reported."""
        git = self.git
        current = git.current_branch()
        if plan is None:
            plan = git.plan()
        report: list[tuple[events.Event, Node[Any] | None]] = []
        for root in roots:
            if (found := self.trunk_upstream(root)) is None:
                continue
            upstream, old, new = found.name, found.old, found.new
            if not git.is_ancestor(old, new):
                report.append((events.TrunkDiverged(root, upstream), None))
                continue
            if root != current and (worktree := git.worktree_of(root)) is not None:
                # Moving the branch would leave that worktree's files behind.
                report.append((events.TrunkInOtherWorktree(root, upstream, str(worktree)), None))
                continue
            write = plan.add(git.fast_forward_node(root, old, new, checked_out=root == current))
            report.append((events.FastForwarded(root, upstream), write))
        try:
            if any(write is not None for _, write in report):
                git.execute_plan(plan, ("merge",), ("update-ref",))
        finally:
            for event, write in report:
                if write is not None and not write.done:
                    break
                self.emit(event)

    def trunk_previews(self, roots: Iterable[str]) -> list[Node[object]]:
        """Build root fast-forwards to schedule after the dry-run fetch."""
        git = self.git
        current = git.current_branch()
        previews: list[Node[object]] = []

        def decide(root: str, old: str, checked_out: bool, new: str | None) -> Node[Any] | None:
            if new is None or new == old:
                return None

            def fast_forward(ancestor: bool) -> Node[Any] | None:
                return git.fast_forward_node(root, old, new, checked_out=checked_out) if ancestor else None

            return Map(fast_forward, IsAncestor(old, new), adds_writes=True)

        for root in roots:
            if git.config_get(root, INTEGRATION_KEY) is not None or not git.local_branch_exists(root):
                continue
            checked_out = root == current
            if not checked_out and git.worktree_of(root) is not None:
                continue
            upstream = git.upstream_ref(root)
            if upstream:
                previews.append(
                    Map(
                        functools.partial(decide, root, git.tip(root), checked_out),
                        RevParse(upstream),
                        adds_writes=True,
                    )
                )
        return previews

    def forget(self, branch: str) -> None:
        """Remove all of branch's stack metadata: each of its settings that
        starts with "stack", as all of git-stack's do (and older versions'
        did)."""
        for name, key in list(self.git.branch_config()):
            if name == branch and key.startswith("stack"):
                self.git.config_unset(branch, key)
        self.checks.forget(branch)

    def remove_merged(self, branch: str, stacks: Stacks, delete: bool, *, deleted_tip: str | None = None) -> None:
        """Stop tracking merged branch, moving its children onto its parent
        (see Stacks.remove_merged), in stacks and in git config.

        If delete is set, the branch itself is deleted too, unless it's checked
        out in another worktree. If it was checked out here, its first child (or
        its parent) that isn't checked out elsewhere is checked out instead, or
        failing that, the parent's commit, detached.
        """
        git = self.git
        new_parent = stacks.parent(branch)
        children = tuple(stacks.remove_merged(branch))
        if deleted_tip is None and delete and (worktree := git.other_worktree_of(branch)) is not None:
            self.emit(events.NotDeletedInOtherWorktree(branch, str(worktree)))
            delete = False
        if deleted_tip is None and not delete:
            self.save(stacks)
            self.emit(events.Untracked(branch, new_parent, children, deleted_tip=None))
            return
        # Saved only once it's deleted, so if switching away from it or
        # deleting it fails, it's still tracked, and the next sync or clean
        # finds it merged again.
        if deleted_tip is not None:
            tip = deleted_tip
        elif git.current_branch() == branch:
            target = next(
                (
                    b
                    for b in (*sorted(children), new_parent)
                    if git.local_branch_exists(b) and git.worktree_of(b) is None
                ),
                None,
            )
            tip = git.delete_branch(
                branch, switch_to=target, detach_at=f"refs/heads/{new_parent}" if target is None else None
            )
        else:
            tip = git.delete_branch(branch)
        self.save(stacks)
        self.emit(events.Untracked(branch, new_parent, children, deleted_tip=tip))

    def untrack_merged(
        self,
        branch: str,
        stacks: Stacks,
        delete: Delete | None,
        allow_different_upstream: bool = False,
        confirmed: bool = True,
        no_verify: bool = False,
        defer: Callable[[RemoteDeletion], None] | None = None,
        protected_refs: frozenset[tuple[str, str]] = frozenset(),
        check_delete: Callable[[RemoteDeletion], None] | None = None,
    ) -> bool:
        """Stop tracking merged branch, deleting what delete says, and moving its children onto its parent (see remove_merged).
        Returns False, leaving branch alone, if its remote branch couldn't be
        deleted.

        Unless confirmed (see GitAdapter.merge_confirmed), nothing is deleted,
        since the changes in parent may not be branch's.
        """
        removal = self.prepare_merged_removal(
            branch, stacks, delete, confirmed, protected_refs, allow_different_upstream=allow_different_upstream
        )
        if (deletion := removal.remote_deletion) is not None:
            if check_delete is not None and defer is None:
                check_delete(deletion)
            if not self.delete_upstream(branch, deletion, no_verify, defer):
                return False
        self.finish_merged_removal(branch, stacks, removal)
        return True

    def prepare_merged_removal(
        self,
        branch: str,
        stacks: Stacks,
        delete: Delete | None,
        confirmed: bool,
        protected_refs: frozenset[tuple[str, str]],
        *,
        allow_different_upstream: bool = False,
    ) -> MergedRemoval:
        """Resolve deletion eligibility and pin any remote deletion to its observed tip."""
        stacks.ensure_group_available_for_merge(branch)
        git = self.git
        if not confirmed:
            return MergedRemoval(False, warn_unconfirmed=delete is not None)
        delete_local = delete is not None and delete.deletes_local
        remote = git.remote_branch(branch)
        if remote is None or (not allow_different_upstream and not git.tracks_same_name(branch, remote[0])):
            return MergedRemoval(delete_local)
        remote_name, ref, _ = remote
        root = stacks.root(branch)
        root_ref = f"refs/heads/{git.remote_branch_name(root, remote_name)}"
        if ref == root_ref or (remote_name, ref) in protected_refs:
            return MergedRemoval(delete_local)
        if delete is not None and delete.deletes_remote:
            return MergedRemoval(delete_local, self.prepare_remote_deletion(branch, stacks, remote))
        return MergedRemoval(
            delete_local, kept_upstream=(git.upstream_name(branch), remote_name, ref.removeprefix("refs/heads/"))
        )

    def prepare_remote_deletion(
        self, branch: str, stacks: Stacks, upstream: tuple[str, str, str]
    ) -> RemoteDeletion | None:
        """Pin the deletion to its observed tip, keeping any destination's default branch."""
        remote, ref, tip = upstream
        defaults = self.git.push_default_branches(remote)
        if defaults is None:
            upstream_name = self.git.upstream_name(branch)
            raise StackError(f"can't determine {remote}'s default branch; refusing to delete {upstream_name}")
        if ref.removeprefix("refs/heads/") in defaults:
            return None
        children = tuple((child, self.git.remote_branch_name(child, remote)) for child in stacks.children(branch))
        return RemoteDeletion(remote, ref, tip, children)

    def finish_merged_removal(
        self, branch: str, stacks: Stacks, removal: MergedRemoval, *, deleted_tip: str | None = None
    ) -> None:
        parent = stacks.parent(branch)
        self.remove_merged(branch, stacks, removal.delete_local, deleted_tip=deleted_tip)
        if removal.warn_unconfirmed:
            self.emit(events.NotDeletedUnconfirmedMerge(branch, parent))
        if removal.kept_upstream is not None:
            self.emit(events.RemoteBranchKept(*removal.kept_upstream))

    def delete_upstream(
        self,
        branch: str,
        deletion: RemoteDeletion,
        no_verify: bool,
        defer: Callable[[RemoteDeletion], None] | None = None,
    ) -> bool:
        """Queue a deletion for an atomic sync push, or delete it now."""
        if defer is not None:
            defer(deletion)
        elif self.git.delete_remote_branch(deletion.remote, deletion.ref, deletion.tip, no_verify=no_verify):
            self.emit(events.RemoteBranchDeleted(deletion.upstream))
        else:
            self.emit(events.RemoteBranchDeleteFailed(branch, deletion.upstream))
            return False
        return True

    def restore_checkout(self, original: str) -> None:
        """Switch back to original, a branch or (if it was deleted) a commit."""
        git = self.git
        if git.local_branch_exists(original):
            if git.current_branch() != original:
                git.switch(original)
        elif git.rev("HEAD") != original or git.current_branch():
            git.detach(original)
