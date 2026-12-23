import enum
import fnmatch
import functools
import shlex
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from itertools import takewhile
from pathlib import Path
from typing import Concatenate

from git_client import PushResult as GitPushResult
from git_client import PushStatus
from git_client.plan import Map, Node, Plan
from git_client.plan.github import GitHubQueryError

from git_stack import events
from git_stack.adapters import (
    ADAPTER_SETTING,
    Adapter,
    make_adapter,
)
from git_stack.adapters.git import GitAdapter, PullRequestLink
from git_stack.adapters.github import (
    GitHubAdapter,
    GitHubState,
    OpenPullRequest,
    PRProtection,
    PullRequest,
    check_github_login,
    github_repo_from_url,
)
from git_stack.adapters.merge_state import MergeState
from git_stack.core import (
    BASE_KEY,
    CURRENT_GROUP,
    INTEGRATION_KEY,
    PULLED_KEY,
    PULLED_UPSTREAM_KEY,
    TRACK_UPSTREAM_KEY,
    Delete,
    MergedRemoval,
    RemoteDeletion,
    StackCore,
    SyncCommand,
    TrunkUpstream,
    UpstreamRebaseChecks,
    is_glob,
)
from git_stack.errors import BrokenStackError, StackError, UnseenUpstreamMerges
from git_stack.evidence import Evidence, ask, asked_together, stage
from git_stack.git import DEFAULT_REMOTE, DeferredWrites, LineCountTrees
from git_stack.integrations import Integration, Integrations, RetiredSource, Source
from git_stack.json_fields import json_name
from git_stack.performance import active_timeline
from git_stack.push_repair import (
    PushRepair,
    destination_status,
    redacted_push_url,
    repairable_url,
    rollback_for_destination,
)
from git_stack.stacks import Ownership, Stacks

DEFAULT_PR_PROTECTION = PRProtection()
MAX_PR_DEPTH_SETTING = "stack.maxPrDepth"


def exclusive[Client: StackCore, **Params, Result](
    method: Callable[Concatenate[Client, Params], Result],
) -> Callable[Concatenate[Client, Params], Result]:
    """Run method holding the repository's git-stack lock (see
    StackCore.exclusive), as every command that changes stack metadata does,
    and with a snapshot of its refs (see GitClient.snapshot), taken once it
    has the lock, writing the check cache when it ends (see StackCore.writing_checks)."""

    @functools.wraps(method)
    def locked(client: Client, /, *args: Params.args, **kwargs: Params.kwargs) -> Result:
        with client.exclusive(), client.git.snapshot(), client.writing_checks():
            return method(client, *args, **kwargs)

    return locked


def snapshot[Client: StackCore, **Params, Result](
    method: Callable[Concatenate[Client, Params], Result],
) -> Callable[Concatenate[Client, Params], Result]:
    """Run method, a command that only reads, with a snapshot of the
    repository's refs (see GitClient.snapshot), writing the check cache when
    it ends (see StackCore.writing_checks)."""

    @functools.wraps(method)
    def snapshotted(client: Client, /, *args: Params.args, **kwargs: Params.kwargs) -> Result:
        with client.git.snapshot(), client.writing_checks():
            return method(client, *args, **kwargs)

    return snapshotted


class BranchStatus(enum.Enum):
    """Values are what `git stack info --json` prints."""

    UP_TO_DATE = "up-to-date"
    NEEDS_RESTACK = "needs-restack"
    PARENT_MISSING = "parent-missing"
    STALE_BASE = "stale-base"
    MERGED = "merged"
    MERGED_WITH_NEW_COMMITS = "merged-with-new-commits"
    REVERTED = "reverted"


@dataclass(frozen=True)
class BranchInfo:
    """A branch in info()'s listing. parent and status are None for a stack's
    root (e.g. main), which isn't tracked. pull_request is None for a root and
    for a branch without a pull request the adapter knows of. group is the
    group of a branch on a stack's root, if another branch on a stack's root (this one or
    another) is in it too (see GROUP_KEY). Line counts are for the change from
    the recorded base, when requested and available."""

    name: str
    parent: str | None
    status: BranchStatus | None
    current: bool
    pull_request: PullRequestLink | None = field(default=None, metadata=json_name("pr"))
    group: str | None = None
    integration_sources: tuple[tuple[str, bool], ...] | None = None
    integration_needs_restack: bool = False
    additions: int | None = None
    deletions: int | None = None


@dataclass(frozen=True)
class Integrated:
    """The integration branch and its tip, or None after aborting a build."""

    name: str
    tip: str | None


@dataclass
class RefreshSelection:
    """Selected work branches and the integration roots they need."""

    branches: list[str]
    integrations: dict[str, Integration]
    explicit: tuple[str, ...] = ()
    recovered_sources: frozenset[str] = frozenset()
    selected_groups: frozenset[str] = frozenset()
    recovery_remotes: dict[str, set[str]] = field(default_factory=dict)

    restack_inputs: dict[str, Integration] = field(default_factory=dict)

    def ordered(self, stacks: Stacks) -> tuple[list[str], list[str]]:
        """Process selected source stacks before refreshing integration roots."""
        selected_bottoms = {stacks.bottom(branch) for branch in self.branches}
        source_bottoms = {
            stacks.bottom(source)
            for integration in self.integrations.values()
            for source in Integrations.source_names(integration, stacks)
            if source in stacks
        } & selected_bottoms
        source_bottoms.update(
            stacks.bottom(branch)
            for branch in self.recovered_sources
            if branch in stacks and stacks.root(branch) not in self.integrations
        )
        sources: list[str] = []
        remaining: list[str] = []
        for branch in self.branches:
            (sources if stacks.bottom(branch) in source_bottoms else remaining).append(branch)
        return sources, remaining


@dataclass(frozen=True)
class PushClassification:
    """What push's classification found (see StackClient.push_classification): the branches it pushes,
    the upstream-rebase reads, the events it held, the merged branches to drop from the stacks, and the
    error a check raised, reported after the events before it."""

    remaining: list[str]
    checks: UpstreamRebaseChecks | None
    events: list[events.Event]
    dropped: list[str]
    error: StackError | None


@dataclass(frozen=True)
class PushStart:
    """What push's first step found (see StackClient.push_start)."""

    stacks: Stacks
    stack: list[str]
    remote: str
    selection: RefreshSelection
    # The branches whose pull requests push looks up: its own, and with prs, their groups'.
    lookup_branches: list[str]
    pr_scope: frozenset[str] | None


@dataclass(frozen=True)
class IntegrationPush:
    """The observed local inputs and leased remote destination of a rebuild."""

    name: str
    target: str
    remote_tip: str | None
    refs: dict[str, str | None]


@dataclass(frozen=True)
class Tracked:
    branch: str
    parent: str
    base: str


@dataclass(frozen=True)
class Untracked:
    """children are the branches still stacked on branch, which is now the
    bottom of their stack."""

    branch: str
    children: tuple[str, ...]


@dataclass(frozen=True)
class Renamed:
    """upstream is the remote branch old was pushed to, if any. It isn't
    renamed, and new no longer tracks it."""

    old: str
    new: str
    children: tuple[str, ...]
    upstream: str | None


@dataclass(frozen=True)
class Unreverted:
    """What unrevert did: created branch on parent, with commits reverting
    reverts (newest first), and moved children, the branches it was given to
    stack on it, onto it."""

    branch: str
    parent: str
    reverts: tuple[str, ...]
    children: tuple[str, ...]


def not_github(remote: str) -> str:
    """Why prs can't open pull requests, without the GitHub adapter."""
    return f"{remote} isn't a GitHub repository, gh isn't installed, or {ADAPTER_SETTING} is git"


def ensure_github(adapter: GitAdapter, remote: str) -> GitHubAdapter:
    """adapter, failing unless it's the GitHub adapter, which prs needs."""
    if not isinstance(adapter, GitHubAdapter):
        raise StackError(f"prs opens pull requests on GitHub, but {not_github(remote)}")
    return adapter


def lookup_failed(error: StackError) -> StackError:
    """The error for import when GitHub couldn't be asked for pull requests."""
    return StackError(
        f"couldn't look up pull requests on GitHub; check `gh auth status` (and, for "
        f"an organization with SSO, that gh's token is authorized for it): {error}"
    )


class ImportAction(enum.Enum):
    CREATE = "create"  # create the local branch from its remote branch, and track it
    CREATE_ROOT = "create-root"  # create a shared trunk without tracking it in a stack
    TRACK = "track"
    ALREADY_TRACKED = "already-tracked"
    PARENT_DIFFERS = "parent-differs"  # already tracked, on another parent
    SKIP = "skip"


@dataclass(frozen=True)
class ImportStep:
    """What import did, or in a dry run would do, for the pull request
    number of branch into parent.

    base is the commit branch is tracked as built on (CREATE and TRACK),
    tracked_parent the parent it's already tracked on instead
    (PARENT_DIFFERS), and reason why it was skipped (SKIP). other_authors is
    the pull request's author, if it isn't the gh user's (CREATE and TRACK,
    which then need force)."""

    branch: str
    parent: str
    number: int
    action: ImportAction
    base: str | None = None
    tracked_parent: str | None = None
    reason: str | None = None
    other_authors: list[str] = field(default_factory=list)


class PullRequestAction(enum.Enum):
    OPEN = "open"
    EXISTS = "exists"  # it already has a pull request, open or merged
    NO_COMMITS = "no-commits"  # GitHub won't open a pull request without changes
    DEPTH_LIMIT = "depth-limit"
    NOT_SELECTED = "not-selected"  # above the branches selected: no pull request yet


@dataclass(frozen=True)
class PullRequestStep:
    """What prs did, or in a dry run would do, for branch, stacked on parent.

    title is the pull request's title (OPEN). number is its number, and url
    its URL, for one that was opened (OPEN, unless a dry run) or already
    existed (EXISTS, number only)."""

    branch: str
    parent: str
    action: PullRequestAction
    title: str | None = None
    number: int | None = None
    url: str | None = None


@dataclass(frozen=True)
class PrsResult:
    """What prs did: a PullRequestStep for each branch it looked at, and the
    stacks it looked at, as info() lists them, with the pull requests it
    opened."""

    steps: list[PullRequestStep]
    branches: list[BranchInfo] = field(metadata=json_name("stacks"))


@dataclass(frozen=True)
class ImportStepWithoutPr:
    """What import did, or in a dry run would do, for branch: a branch on
    the remote, without a pull request or a local branch, that one of the
    user's pull requests is built on. Its parent is found from history (see
    ImportPlanner.find_parent).

    action is CREATE or SKIP. base is the commit branch is tracked as built
    on (CREATE), and reason why it was skipped (SKIP). other_authors are the
    email addresses of its commits' authors besides the user (CREATE, which
    then needs force)."""

    branch: str
    parent: str | None
    action: ImportAction
    base: str | None = None
    reason: str | None = None
    other_authors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ImportResult:
    """What import did: an ImportStep for each pull request, and the
    stacks of the branches it tracked or found tracked, as info() lists them
    (none in a dry run, which tracks nothing). without_prs has what it did for
    the branches without a pull request that pull requests are built on,
    parents before children. remote is the remote it imported from."""

    steps: list[ImportStep]
    branches: list[BranchInfo] = field(metadata=json_name("stacks"))
    without_prs: list[ImportStepWithoutPr] = field(default_factory=list)
    remote: str = DEFAULT_REMOTE


@dataclass(frozen=True)
class SyncResult:
    """What sync did: the branches that now differ from their remote branch,
    and the stacks it synced, as info() lists them."""

    unpushed: list[str]
    branches: list[BranchInfo] = field(metadata=json_name("stacks"))


@dataclass(frozen=True)
class SyncPreview:
    """The Git plan preview and the reason it stops."""

    plan: str
    stop_reason: str
    github_default_branch: str | None = None


@dataclass(frozen=True)
class CleanAction:
    branch: str
    parent: str
    delete_local: bool
    delete_upstream: str | None


@dataclass(frozen=True)
class CleanPreview:
    plan: str
    actions: list[CleanAction]
    stop_reason: str | None = None


@dataclass(frozen=True)
class CleanBranch:
    """The refs on which a branch's merge decision depends."""

    name: str
    parent: str
    tip: str | None
    parent_tip: str | None
    upstream_tip: str | None


@dataclass(frozen=True)
class PushResult:
    """What push did: the branches it pushed, and the stacks it pushed, as
    info() lists them. With prs, steps is what opening pull requests did, as
    for PrsResult, or None without it, or if they couldn't be opened: then
    error says why, and the command fails, though it pushed (see cli.main)."""

    pushed: list[str]
    branches: list[BranchInfo] = field(metadata=json_name("stacks"))
    steps: list[PullRequestStep] | None = None
    error: str | None = None


@dataclass(frozen=True)
class PushPreviewRef:
    branch: str
    action: str
    destination: int


@dataclass(frozen=True)
class PushPreview:
    remote: str
    updates: list[PushPreviewRef]
    destinations: int


@dataclass
class QueuedRemoteDeletion:
    deletion: RemoteDeletion
    journals: set[str] = field(default_factory=set)

    def add(self, journal: str, deletion: RemoteDeletion) -> None:
        self.journals.add(journal)
        self.deletion = deletion.with_dependents_from(self.deletion)


@dataclass
class SyncState:
    """A sync's options, and how far it got, as it goes through the stack.

    original is where to leave the user afterwards: their branch, or wherever
    deleting it left them. stacks is the tracked branches, without the merged
    ones untracked so far. skipped are the branches left alone, whose children
    are left alone too. blocked are those that couldn't be restacked or pulled
    into because of another worktree (or are stacked on one), which a push
    can't include. pushable are the branches to push, and unpushed those that
    differ from their remote branch but won't be pushed. ignore_reverts are
    the branches whose reverts to ignore (see StackClient.sync). command is
    sync or pull, for messages saying what to rerun. retry_groups are, for
    each integration, the selected groups whose work on it was untracked, with
    the remote, to record if the sync stops before publishing it.
    """

    original: str
    stacks: Stacks
    remote: str
    delete: Delete | None
    latest: bool
    push: bool
    ignore_reverts: frozenset[str] = frozenset()
    pull_tracked_upstream: bool = False
    rewritten_upstream: bool = False
    scope: frozenset[str] = frozenset()
    protected: frozenset[str] = frozenset()
    command: SyncCommand = SyncCommand.SYNC
    no_verify: bool = False
    prs: bool = False
    skipped: set[str] = field(default_factory=set)
    blocked: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    confirmed_merged: dict[str, str | None] = field(default_factory=dict)
    defer_delete: Callable[[RemoteDeletion], None] | None = None
    check_delete: Callable[[RemoteDeletion], None] | None = None
    protected_deletes: frozenset[tuple[str, str]] = frozenset()
    pushable: list[str] = field(default_factory=list)
    unpushed: list[str] = field(default_factory=list)
    retry_groups: dict[str, dict[str, str]] = field(default_factory=dict)
    # What the adapter says of each (branch, parent), asked of every branch before the first is synced
    # (see StackClient.classify), so the reads they need are made together.
    merge_states: dict[tuple[str, str], MergeState] = field(default_factory=dict)
    # The branches that took commits from their upstream, which changes what their children's
    # merge_states were asked against (a child may have been merged in the commits pulled), unlike a
    # restack, which keeps every patch.
    changed: set[str] = field(default_factory=set)
    # The branches whose restack was put off (see StackClient.sync_unmerged), in order, to be
    # restacked together by flush_restacks, which the next branch that isn't put off, and the end of
    # the stacks sync_selected goes through, ask for.
    deferred: list[str] = field(default_factory=list)


class StackClient(StackCore):
    """The operations behind each `git stack` command.

    Like StackCore's, they run git in the current directory, report progress
    and warnings through on_event, and raise StackError when they fail.
    """

    # The branches the running command may give a new pull request (see pull_request_scope), or None for
    # any. Each command that opens pull requests sets it as it starts.
    new_pr_scope: frozenset[str] | None = None

    @snapshot
    def get_ownership(self, branches: Sequence[str] = (), groups: Sequence[str] = ()) -> tuple[Ownership, list[str]]:
        """Return the selected branches' ownership, shared if any belongs to a
        shared stack, and the selected branches."""
        stacks = self.stacks()
        selected = self.selected_stacks(branches, groups, stacks, "inspect")
        ownership = Ownership.SHARED if any(stacks.is_shared(b) for b in selected) else Ownership.OWNED
        return ownership, selected

    @exclusive
    def set_ownership(
        self, ownership: Ownership, branches: Sequence[str] = (), groups: Sequence[str] = ()
    ) -> list[str]:
        """Mark the selected stacks as owned or shared."""
        self.ensure_no_operation_in_progress()
        stacks = self.stacks()
        selected = self.selected_stacks(branches, groups, stacks, "mark")
        for branch in selected:
            stacks.set_ownership(branch, ownership)
        self.save(stacks)
        return selected

    def ensure_owned(self, branches: Iterable[str], stacks: Stacks, allow_shared: bool, command: str) -> None:
        """Refuse an operation on tracked branches in a shared stack without an
        explicit override."""
        if not allow_shared:
            shared = [b for b in branches if stacks.is_shared(b)]
            if shared:
                raise StackError(
                    f"{', '.join(shared)} belong to a shared stack; "
                    f"rerun `git stack {command} --allow-shared` with the same arguments to proceed"
                )

    @exclusive
    def branch(self, name: str, group: str | None = None, from_branch: str | None = None) -> str:
        """Create name on top of from_branch (default: the current branch) and
        track it, switching to it and putting its stack in group, if given.
        Returns the parent.

        Refuses, creating nothing, if the stack is in another group already.
        """
        git = self.git
        parent = from_branch or git.current_branch()
        if parent is None:
            raise StackError("not on a branch")
        if from_branch and not git.local_branch_exists(from_branch):
            raise StackError(f"{from_branch} isn't a local branch")
        if not git.local_branch_exists(parent):
            # git would switch to name without creating it, leaving it
            # tracked on parent with nothing to stack on.
            raise StackError(f"{parent} has no commits yet, so there's nothing to build {name} on; commit to it first")
        self.ensure_name_free_on_remotes(name)
        # The branch at the bottom of name's stack, which is what's in a group,
        # or None if that's name itself.
        bottom = None
        stacks = self.stacks()
        if group is not None:
            self.ensure_group_name(group)
            if parent in stacks:
                bottom = stacks.bottom(parent)
                current = stacks.group(bottom)
                if current is not None and current != group:
                    raise StackError(
                        f"{parent}'s stack is in group {current} already; run `git stack group add --move {group}` "
                        f"from it to move it, or `git stack group rename {group}` to rename the group"
                    )
        # Without --no-track, branch.autoSetupMerge=inherit (or always) would give
        # name its parent's upstream, which sync and push take as its own.
        git.switch_create(name, f"refs/heads/{from_branch}" if from_branch else None)
        stacks.reparent(name, parent)
        if group is not None:
            if not stacks.bottoms_in(group):
                Integrations(self).replace_group(group)
            stacks.set_group(bottom or name, group)
        self.save(stacks)
        git.config_set(name, BASE_KEY, git.tip(name))
        return parent

    @exclusive
    def track(self, parent: str, branches: Iterable[str] = (), base: str | None = None) -> list[Tracked]:
        """Track branches (default: the current branch) as a stack on parent, each
        on the one before it. base is where the first branch starts (default:
        where it forked from parent, see fork_point). Returns a Tracked for each
        branch.
        """
        git = self.git
        # Settle first, so a restack the user finished by hand can't overwrite
        # the parent and base written here later.
        self.ensure_no_operation_in_progress()
        self.settle_all()
        branches = list(branches)
        if not branches:
            branch = git.current_branch()
            if branch is None:
                raise StackError("not on a branch")
            branches = [branch]
        self.ensure_local_branch_parent(parent)
        for branch in branches:
            if not git.local_branch_exists(branch):
                raise StackError(f"{branch} isn't a local branch")
        if len(set(branches)) != len(branches) or parent in branches:
            raise StackError("each branch can only appear once")

        # Work out the whole chain before writing anything, so a bad argument
        # doesn't leave the stack half-tracked.
        stacks = self.stacks()
        plan: list[Tracked] = []
        explicit_base = base is not None
        base_arg = base
        for branch in branches:
            stacks.ensure_no_cycle(branch, parent)
            base = git.rev(base_arg) if base_arg else self.fork_point(parent, branch)
            if base is None:
                raise StackError(
                    f"{base_arg} isn't a commit" if base_arg else f"{branch} has no history in common with {parent}"
                )
            if not git.is_ancestor(base, f"refs/heads/{branch}"):
                raise StackError(f"{base_arg} isn't in {branch}'s history")
            stacks.reparent(branch, parent)
            plan.append(Tracked(branch, parent, base))
            parent, base_arg = branch, None

        self.validate_integrations(stacks)
        self.save(stacks)
        for tracked in plan:
            git.config_set(tracked.branch, BASE_KEY, tracked.base)
        self.remember_tracked_upstream(plan[0].branch, explicit_base)
        return plan

    def remember_tracked_upstream(self, branch: str, explicit_base: bool) -> None:
        """Remember the same-named upstream present at an explicit re-track."""
        if not explicit_base:
            return
        git = self.git
        remote = git.remote_branch(branch)
        if remote and git.tracks_same_name(branch, remote[0]):
            git.config_set(branch, TRACK_UPSTREAM_KEY, remote[2])
        else:
            git.config_unset(branch, TRACK_UPSTREAM_KEY)

    def fork_point(self, parent: str, branch: str) -> str | None:
        """Where branch forked from parent, or None if they share no history.

        Like `git rebase`, uses parent's reflog, so if parent was rewritten after
        branch was created from it, this is the old parent commit branch was
        built on rather than their (older) merge-base.
        """
        git = self.git
        parent_ref = parent if parent.startswith("refs/") else f"refs/heads/{parent}"
        branch_ref = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
        return git.fork_point(parent_ref, branch_ref) or git.merge_base(parent_ref, branch_ref)

    def ensure_name_free_on_remotes(self, name: str) -> None:
        """Refuse a new branch name that a remote already has a branch of, which
        is most likely someone else's: pushing ours would overwrite it."""
        for remote in self.git.remotes():
            if self.git.rev(f"refs/remotes/{remote}/{name}") is not None:
                raise StackError(
                    f"{remote}/{name} already exists, so {name} is probably someone else's "
                    f"branch; pick another name. To work on {remote}/{name} itself, "
                    f"`git switch {name}` and track it with `git stack track <parent>`"
                )

    @exclusive
    def import_stacks(
        self,
        remote: str | None = None,
        dry_run: bool = False,
        force: bool = False,
        author: str | None = None,
        branches: Sequence[str] = (),
        prs: Sequence[str] = (),
    ) -> ImportResult:
        """Track open pull requests on GitHub, drafts included, as stacks: each
        one's branch on the branch it merges into, creating local branches
        from remote for those that don't have one. Branches that are already
        tracked are left alone. The untracked branches the ones it creates or
        tracks go on (e.g. main) are fast-forwarded to their upstreams.

        The pull requests are author's (a GitHub login), or the gh user's.
        branches and prs (pull request numbers or URLs, whoever's they are)
        narrow them to the stack trees containing those. The pull requests of
        anyone but the gh user are only tracked with force.

        A pull request may merge into a branch that's only on remote, without a
        pull request: that branch is created and tracked too, on the branch
        its history says it's built on. If it has commits by anyone but the
        user, only with force.

        With dry_run, nothing is changed (besides fetching remote), and the
        steps are what force would do.
        """
        if author is not None:
            check_github_login(author)
        self.ensure_no_operation_in_progress()
        self.settle_all()
        remote = remote or self.fallback_remote()
        adapter = make_adapter(self, remote, fetch=True)
        if not isinstance(adapter, GitHubAdapter):
            raise StackError(
                f"import finds stacks from pull requests on GitHub, but {remote} isn't a "
                f"GitHub repository, gh isn't installed, or {ADAPTER_SETTING} is git"
            )
        numbers = sorted({adapter.pull_request_number(pr) for pr in prs})
        # The user's own pull requests, unless only pull requests were named.
        mine = bool(branches) or not numbers
        open_prs = self.look_up_open_pull_requests(adapter, author, numbers, mine)
        self.fetch(remote)
        planner = ImportPlanner(
            self, open_prs, remote, adapter.default_branch, adapter.viewer, force or dry_run, adapter
        )
        plan, without_prs = planner.plan_all(), list(planner.without_prs.values())
        if branches or numbers:
            plan, without_prs = planner.select(branches, numbers, plan, without_prs)
        if dry_run:
            return ImportResult(plan, [], without_prs, remote)
        stacks = self.stacks()
        self.validate_import_integrations(stacks, plan, without_prs)
        self.fast_forward_import_trunks(plan, without_prs, stacks)
        previous_ownership = {b: stacks[b].ownership for b in stacks}
        self.apply_import(plan, without_prs, remote, stacks)
        self.classify_imported_stacks(plan, without_prs, open_prs, adapter.viewer, previous_ownership, stacks)
        shown = [s.branch for s in plan] + [s.branch for s in without_prs]
        return ImportResult(plan, self.stack_infos(shown, adapter), without_prs, remote)

    def validate_import_integrations(
        self, stacks: Stacks, plan: list[ImportStep], without_prs: list[ImportStepWithoutPr]
    ) -> None:
        if Integrations(self).names():
            proposed = stacks.copy()
            for step in [*without_prs, *plan]:
                if step.base is not None and step.parent is not None:
                    proposed.reparent(step.branch, step.parent)
            self.validate_integrations(proposed)

    def classify_imported_stacks(
        self,
        plan: list[ImportStep],
        without_prs: list[ImportStepWithoutPr],
        prs: list[OpenPullRequest],
        viewer: str | None,
        previous_ownership: dict[str, Ownership | None],
        stacks: Stacks,
    ) -> None:
        """Mark newly imported stacks shared when their contributors aren't solely the user."""
        git = self.git
        email = (git.author_email() or "").lower()
        authors = {pr.number: pr.author for pr in prs}
        all_steps: list[ImportStep | ImportStepWithoutPr] = [*plan, *without_prs]
        candidates = [
            step
            for step in all_steps
            if step.action
            in (ImportAction.CREATE, ImportAction.TRACK, ImportAction.ALREADY_TRACKED, ImportAction.PARENT_DIFFERS)
        ]
        shared: set[str] = set()
        imported: set[str] = set()
        for step in candidates:
            members = stacks.stack_of(step.branch, groups=False)
            imported.update(members)
            if any(previous_ownership.get(b) is Ownership.SHARED for b in members):
                shared.update(members)
                continue
            # An explicit choice takes precedence over automatic classification.
            if any(previous_ownership.get(b) is Ownership.OWNED for b in members):
                continue
            base = step.base or git.config_get(step.branch, BASE_KEY)
            commit_authors = git.commit_authors(f"refs/heads/{step.branch}", base) if base else set[str]()
            pr_is_other = isinstance(step, ImportStep) and (not viewer or authors.get(step.number) != viewer)
            if not email or not commit_authors or commit_authors != {email} or pr_is_other:
                shared.update(members)
        for branch in imported:
            if branch in shared:
                stacks.set_ownership(branch, Ownership.SHARED)
            else:
                stacks.set_ownership(branch, previous_ownership.get(branch))
        self.save(stacks)

    def look_up_open_pull_requests(
        self, adapter: GitHubAdapter, author: str | None, numbers: Sequence[int], mine: bool
    ) -> list[OpenPullRequest]:
        """The open pull requests numbers, those of their authors and of
        author, and (if author is None and mine) of the gh user, saying whose
        it looks up as it goes. Those from forks are left out."""
        if numbers:
            self.emit(events.LookingUpNamedPullRequests(tuple(numbers)))
        try:
            named = {number: adapter.open_pull_request_by_number(number) for number in numbers}
        except StackError as e:
            raise lookup_failed(e) from e
        if closed := [number for number, pr in named.items() if pr is None]:
            raise StackError(f"#{closed[0]} isn't an open pull request")
        # A deleted account's pull requests can't be searched for, so those
        # named are kept as they were looked up.
        prs = {pr.number: pr for pr in named.values() if pr is not None and not pr.fork}
        authors = {author} if author else ({"@me"} if mine else set[str]())
        # The lookups said who the gh user is, whose are searched for as @me.
        authors |= {
            "@me" if pr.author == adapter.viewer else pr.author for pr in named.values() if pr is not None and pr.author
        }
        try:
            for login in sorted(authors):
                self.emit(events.LookingUpPullRequests(None if login == "@me" else login))
                prs |= {pr.number: pr for pr in adapter.open_pull_requests(login)}
        except StackError as e:
            raise lookup_failed(e) from e
        return list(prs.values())

    def fast_forward_import_trunks(
        self, plan: list[ImportStep], without_prs: list[ImportStepWithoutPr], stacks: Stacks
    ) -> None:
        """Fast-forward the untracked branches (e.g. main) that the branches
        import creates or tracks go on, as their bases were worked out for
        (see ImportPlanner.trunk_ref), and no others."""
        imported = [s for s in plan if s.action in (ImportAction.CREATE, ImportAction.TRACK)]
        imported += [s for s in without_prs if s.action is ImportAction.CREATE]
        heads = {s.branch for s in plan} | {s.branch for s in without_prs}
        trunks = {s.parent for s in imported if s.parent is not None} - heads - set(stacks)
        self.fast_forward_trunks(sorted(trunks))

    def apply_import(
        self, plan: list[ImportStep], without_prs: list[ImportStepWithoutPr], remote: str, stacks: Stacks
    ) -> None:
        """Create and track the branches import planned to, in stacks and git
        config, the branches without a pull request first. Each one it tracks
        is shared, with the branches on it."""
        git = self.git
        self.apply_import_without_prs(without_prs, remote, stacks)
        for step in plan:
            if step.action is ImportAction.CREATE:
                git.create_tracking_branch(step.branch, f"refs/remotes/{remote}/{step.branch}")
            elif (
                step.action is ImportAction.TRACK
                and git.config_get(step.branch, "remote") is None
                and git.rev(f"refs/remotes/{remote}/{step.branch}") is not None
            ):
                git.set_upstream(step.branch, f"refs/remotes/{remote}/{step.branch}")
            if step.base is not None:
                stacks.reparent(step.branch, step.parent)
                if stacks[step.branch].ownership is None:
                    stacks.share(step.branch)
            elif step.action is not ImportAction.SKIP and stacks[step.branch].ownership is None:
                # Already tracked: its stack is left as it is.
                stacks.set_ownership(step.branch, Ownership.SHARED)
            self.save(stacks)
            if step.base is not None:
                git.config_set(step.branch, BASE_KEY, step.base)

    def apply_import_without_prs(self, without_prs: list[ImportStepWithoutPr], remote: str, stacks: Stacks) -> None:
        """Create and track the branches without a pull request import planned to."""
        git = self.git
        for without_pr in without_prs:
            if without_pr.action is ImportAction.CREATE_ROOT:
                git.create_tracking_branch(without_pr.branch, f"refs/remotes/{remote}/{without_pr.branch}")
            if without_pr.action is ImportAction.CREATE and without_pr.parent and without_pr.base:
                branch = without_pr.branch
                git.create_tracking_branch(branch, f"refs/remotes/{remote}/{branch}")
                stacks.reparent(branch, without_pr.parent)
                stacks.share(branch)
                self.save(stacks)
                git.config_set(branch, BASE_KEY, without_pr.base)

    def ensure_local_branch_parent(self, parent: str) -> None:
        """Refuse a parent that isn't a local branch: sync fast-forwards a stack's
        root, and pull requests are based on the parent, which both need a
        branch."""
        if not self.git.local_branch_exists(parent):
            raise StackError(
                f"{parent} isn't a local branch; branches can only be stacked on local "
                f"branches (e.g. branch, not origin/branch)"
            )

    def remove_merged(self, branch: str, stacks: Stacks, delete: bool, *, deleted_tip: str | None = None) -> None:
        """Clear stale recovery selectors when a merge creates a new group."""
        creates_group = stacks.is_bottom(branch) and stacks.group(branch) is None and bool(stacks.children(branch))
        super().remove_merged(branch, stacks, delete, deleted_tip=deleted_tip)
        if creates_group:
            Integrations(self).replace_group(branch)

    @exclusive
    def group_add(
        self, name: str, branches: Sequence[str] = (), groups: Sequence[str] = (), move: bool = False
    ) -> list[str]:
        """Put the stacks of the branches that branches and groups name (see
        named; default: the current branch), each by its bottom branch, in the
        group name. Returns those bottom branches.

        Refuses, changing nothing, if any of them is in another group, unless
        move is set, in which case they leave it. A glob can easily match a
        stack in another group, and moving it silently splits that group.
        """
        self.ensure_no_operation_in_progress()
        self.settle_all()
        stacks = self.stacks()
        self.ensure_group_name(name)
        bottoms = self.selected_bottoms(branches, groups, stacks, "group")
        if not move:
            moves = [
                f"{bottom}'s stack, from group {group}"
                for bottom in bottoms
                if (group := stacks.group(bottom)) not in (None, name)
            ]
            if moves:
                raise StackError(
                    "some of those stacks are in another group already; pass --move to move them into "
                    f"{name}:\n" + "\n".join(f"  {m}" for m in moves)
                )
        if not stacks.bottoms_in(name):
            Integrations(self).replace_group(name)
        for bottom in bottoms:
            stacks.set_group(bottom, name)
        self.save(stacks)
        return bottoms

    @exclusive
    def group_remove(self, branches: Sequence[str] = (), groups: Sequence[str] = ()) -> list[tuple[str, str]]:
        """Take the stacks of the branches that branches and groups name (see
        named; default: the current branch), each by its bottom branch, out of
        their groups. Returns (bottom branch, its old group) for those that
        were in one."""
        self.ensure_no_operation_in_progress()
        self.settle_all()
        stacks = self.stacks()
        removed: list[tuple[str, str]] = []
        for bottom in self.selected_bottoms(branches, groups, stacks, "ungroup"):
            if (group := stacks.group(bottom)) is not None:
                stacks.set_group(bottom, None)
                removed.append((bottom, group))
        self.save(stacks)
        return removed

    @exclusive
    def group_rename(self, new: str, old: str | None = None) -> tuple[str, list[str]]:
        """Rename the group old (default: the current branch's stack's) to new.
        Returns old and the branches that were in it. Refuses if a branch is in
        new already, so groups aren't merged by mistake."""
        self.ensure_no_operation_in_progress()
        self.settle_all()
        stacks = self.stacks()
        if old is None:
            current = self.current_stacked_branch(stacks, "rename", hint="name the group to rename")
            bottom = stacks.bottom(current)
            old = stacks.group(bottom)
            if old is None:
                raise StackError(f"{bottom}'s stack isn't in a group; name the group to rename")
        self.ensure_group_name(new)
        groups = stacks.groups()
        if new in groups.values():
            raise StackError(
                f"group {new} already exists; to merge {old} into it, run `git stack group add --move {new} -g {old}`"
            )
        members = [b for b, g in groups.items() if g == old]
        if not members:
            raise StackError(f"there's no group {old}")
        Integrations(self).replace_group(new, old)
        for branch in members:
            stacks.set_group(branch, new)
        self.save(stacks)
        return old, members

    def ensure_group_name(self, name: str) -> None:
        """Refuse a group name that's empty or has spaces in it."""
        if not name or any(c.isspace() for c in name):
            raise StackError(f"{name!r} can't be a group name: it can't be empty, or have spaces in it")

    @exclusive
    def untrack(
        self,
        branches: Iterable[str] = (),
        *,
        delete: Delete | None = None,
        allow_shared: bool = False,
        no_verify: bool = False,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
    ) -> list[Untracked]:
        """Stop tracking selected branches, optionally deleting them even if unmerged.

        Resolve every selector before changing anything. Children stay on their
        parent unless selected too, so local deletion requires selecting them.
        """
        self.ensure_no_operation_in_progress()
        self.settle_all()
        stacks = self.stacks()
        selectors = list(branches) or [
            self.current_stacked_branch(stacks, "untrack", hint="name the branches to untrack")
        ]
        selected = dict.fromkeys(branch for selector in selectors for branch in self.matching(selector, stacks))
        untracked = [
            Untracked(branch, tuple(child for child in stacks.children(branch) if child not in selected))
            for branch in selected
        ]
        if delete is None:
            stacks.untrack(selected)
            self.save(stacks)
        else:
            self.ensure_owned(selected, stacks, allow_shared, "untrack")
            self.delete_selected_branches(untracked, stacks, delete, no_verify, protection)
        return untracked

    def delete_selected_branches(
        self,
        selected: list[Untracked],
        stacks: Stacks,
        delete: Delete,
        no_verify: bool,
        protection: PRProtection,
    ) -> None:
        git = self.git
        tips = {item.branch: git.tip(item.branch) for item in selected}
        if delete.deletes_local:
            self.check_untrack_local_deletions(selected)
        deletions: dict[str, RemoteDeletion] = {}
        if delete.deletes_remote:
            protected = self.integration_deletion_refs(delete, stacks.roots(), DEFAULT_REMOTE)
            for branch in tips:
                if (deletion := self.prepare_untrack_upstream(branch, stacks, protected)) is not None:
                    adapter = make_adapter(self, deletion.remote, fetch=False, allow_local_remote=True)
                    self.protect_deletion(deletion, adapter, protection, deletion.remote)
                    deletions[branch] = deletion

        # A partial failure must leave surviving children with their parents.
        order = reversed(stacks.in_order()) if delete.deletes_local else iter(tips)
        integrations = Integrations(self)
        git.forget_snapshot()
        for branch in order:
            if branch not in tips:
                continue
            deletion = deletions.get(branch)
            if delete.deletes_local:
                integrations.check_unselected_source_deletion(branch, DEFAULT_REMOTE, True)
            if deletion is not None and not self.delete_upstream(branch, deletion, no_verify):
                raise StackError(f"{branch} is still tracked because its remote deletion failed")
            if delete.deletes_local:
                self.delete_untracked_local_branch(branch, stacks, tips)
            stacks.untrack([branch])
            self.save(stacks)

    def check_untrack_local_deletions(self, selected: list[Untracked]) -> None:
        git = self.git
        current = git.current_branch()
        for item in selected:
            branch = item.branch
            if item.children:
                child = item.children[0]
                raise StackError(
                    f"can't delete {branch}: {child} is still stacked on {branch}; select its children too "
                    "or restack them first"
                )
            if (path := git.other_worktree_of(branch)) is not None:
                raise StackError(f"can't delete {branch}: it's checked out in {path}")
            if branch == current:
                self.ensure_clean_worktree()

    def prepare_untrack_upstream(
        self, branch: str, stacks: Stacks, protected: frozenset[tuple[str, str]]
    ) -> RemoteDeletion | None:
        git = self.git
        remote = git.config_get(branch, "remote")
        if not remote or remote == "." or not git.config_get(branch, "merge"):
            return None
        if not git.tracks_same_name(branch, remote):
            raise StackError(f"can't delete {branch}'s upstream: it tracks a branch with a different name")
        ref = f"refs/heads/{branch}"
        if (upstream := git.remote_branch(branch)) is None:
            urls = git.push_urls(remote)
            if not urls or any(git.remote_heads(url, [ref]) for url in urls):
                raise StackError(f"can't delete {remote}/{branch} without a local tracking tip; fetch {remote} first")
            return None
        if (remote, ref) in protected or any(git.remote_branch_name(root, remote) == branch for root in stacks.roots()):
            raise StackError(f"can't delete {remote}/{branch}: it is used by a stack or integration")
        if (deletion := self.prepare_remote_deletion(branch, stacks, upstream)) is None:
            raise StackError(f"can't delete {remote}/{branch}: it is a default branch")
        return deletion

    def delete_untracked_local_branch(self, branch: str, stacks: Stacks, tips: Mapping[str, str]) -> None:
        git = self.git
        tip = tips[branch]
        self.ensure_untrack_tip(branch, tip)
        if branch == git.current_branch():
            target = next(
                (
                    parent
                    for parent in stacks.ancestry(branch)[1:]
                    if parent not in tips and git.local_branch_exists(parent) and git.other_worktree_of(parent) is None
                ),
                None,
            )
            if target is None:
                git.detach(tip)
            else:
                git.switch(target)
            # A post-checkout hook can update the branch we just left.
            self.ensure_untrack_tip(branch, tip)
        self.emit(events.LocalBranchDeleted(branch, git.delete_branch(branch)))

    def ensure_untrack_tip(self, branch: str, tip: str) -> None:
        if self.git.rev(f"refs/heads/{branch}") != tip:
            raise StackError(f"{branch} changed during untrack; rerun untrack to check it again")

    @exclusive
    def rename(self, new: str, old: str | None = None) -> Renamed:
        """Rename old (default: the current branch) to new, keeping the branches
        stacked on it. Returns a Renamed.
        """
        git = self.git
        self.ensure_no_operation_in_progress()
        self.settle_all()
        old = old or git.current_branch()
        if old is None:
            raise StackError("not on a branch; name the branch to rename")
        if not git.local_branch_exists(old):
            raise StackError(f"{old} isn't a local branch")
        integrations = Integrations(self)
        updated_inputs = integrations.renamed_inputs(old, new)
        self.ensure_name_free_on_remotes(new)
        upstream = git.upstream_name(old, check=False) or None
        if integrations.read(old) is not None and (integrations.path(old) / ".git").is_file():
            integrations.remove_worktree(old, force=False)
        git.move_branch(old, new)
        for name, config in updated_inputs.items():
            integrations.save(name, config)
        # The move took old's settings, and so its place in its stack, with
        # it, but the branches stacked on it still name old.
        stacks = self.stacks()
        children = tuple(stacks.children(old))
        for child in children:
            stacks.reparent(child, new)
        self.save(stacks)
        if upstream:
            # Leaving the old upstream would make sync pull from it, and report it
            # as gone once it's deleted.
            git.unset_upstream(new)
        return Renamed(old, new, children, upstream)

    @exclusive
    def unrevert(
        self,
        name: str,
        reverts: Sequence[str],
        from_branch: str | None = None,
        stack: Sequence[str] = (),
        remote: str | None = None,
        allow_shared: bool = False,
    ) -> Unreverted:
        """Create name on from_branch (default: the root of stack's first
        branch, or else remote's default branch), track it, and revert reverts
        there, newest first, bringing back a merged branch they reverted. Move
        the branches in stack onto it, keeping their bases, and restack them
        onto it. A merged, reverted branch they leave with nothing stacked on
        it is untracked. Returns an Unreverted.

        The branches are moved before the reverts are, so if one stops on a
        conflict, resolving it with `git revert --continue` and running
        `git stack restack` finishes the job.
        """
        git = self.git
        self.ensure_no_operation_in_progress()
        self.ensure_clean_worktree()
        self.settle_all()
        stacks = self.stacks()
        if git.local_branch_exists(name):
            raise StackError(f"{name} already exists; pick another name")
        self.ensure_name_free_on_remotes(name)
        if len(set(stack)) != len(stack):
            raise StackError("each branch can only appear once")
        for branch in stack:
            if branch not in stacks:
                raise StackError(f"{branch} isn't in a stack")
        remote = remote or self.default_remote(stack, stacks)
        parent = from_branch or (stacks.root(stack[0]) if stack else self.default_branch(remote))
        affected = (
            b
            for branch in (*stack, parent)
            if stack and branch in stacks
            for b in stacks.stack_of(branch, groups=False)
        )
        self.ensure_owned(affected, stacks, allow_shared, "unrevert")
        self.ensure_local_branch_parent(parent)
        planned = stacks.copy()
        planned.reparent(name, parent)
        for branch in stack:
            planned.ensure_no_cycle(branch, name)
            planned.reparent(branch, name)
        self.validate_integrations(planned)
        commits = self.reverts_to_revert(reverts, parent)
        # The merged branches the stack is leaving, to untrack once nothing is
        # stacked on them, which they'd otherwise be left as forever.
        adapter = make_adapter(self, remote, fetch=False)
        left = [
            old
            for old in dict.fromkeys(stacks.parent(b) for b in stack)
            if old in stacks
            and all(b in stack for b in stacks.children(old))
            and adapter.merge_state(old, stacks.parent(old)) is MergeState.REVERTED
        ]
        # So name, if it's at the bottom of a stack, stays in the group the
        # stack was in, with the other stacks in it.
        bottoms = [] if parent in stacks else [stacks.bottom(b) for b in stack]
        group = next((g for b in bottoms if (g := stacks.group(b))), None)

        git.create_branch(name, f"refs/heads/{parent}")
        stacks = planned
        if group is not None:
            stacks.set_group(name, group)
        self.save(stacks)
        git.config_set(name, BASE_KEY, git.tip(name))
        for old in left:
            self.remove_merged(old, stacks, delete=False)
        git.switch(name)
        if not git.revert(commits):
            moved = f" to move {', '.join(stack)} onto {name}" if stack else ""
            raise StackError(
                f"unreverting stopped; see git's output above. Resolve any conflicts and run "
                f"`git revert --continue`, then `git stack restack`{moved}"
            )
        self.restack_all(stacks.descendants(name), stacks)
        return Unreverted(name, parent, tuple(commits), tuple(stack))

    def default_branch(self, remote: str, *, from_option: bool = True) -> str:
        """remote's default branch, as its HEAD names it (e.g. main)."""
        head = self.git.remote_head(remote)
        if not head:
            override = "pass --from, or " if from_option else ""
            raise StackError(
                f"{remote}'s default branch isn't known; {override}run `git remote set-head {remote} --auto`"
            )
        return head.removeprefix(f"{remote}/")

    def reverts_to_revert(self, reverts: Sequence[str], parent: str) -> list[str]:
        """The commits reverts names, newest first, so undoing them one after
        another doesn't conflict where a later one changed what an earlier one
        did. Fails unless each is in parent's history."""
        git = self.git
        commits = []
        for revert in reverts:
            commit = git.rev(f"{revert}^{{commit}}")
            if commit is None:
                raise StackError(f"{revert} isn't a commit")
            if not git.is_ancestor(commit, f"refs/heads/{parent}"):
                raise StackError(f"{revert} isn't in {parent}'s history")
            commits.append(commit)

        def newest_first(a: str, b: str) -> int:
            return -1 if git.is_ancestor(b, a) else 1 if git.is_ancestor(a, b) else 0

        return sorted(dict.fromkeys(commits), key=functools.cmp_to_key(newest_first))

    def settled_stacks(self) -> Stacks:
        """Like stacks, but first picks up the result of a restack or
        pull the user finished by hand. One that hasn't finished is left alone,
        even if it looks aborted, since it may be about to start in another
        git-stack process, so this is safe to call at any time.

        For the commands that only read: it checks first, without the lock
        and writing nothing, whether there's anything to record (see
        settle_waiting), as there usually isn't. If there is, it takes the
        lock (waiting for another command that has it) only while it
        records it, checking again under the lock, since that command may
        have recorded it meanwhile."""
        if self.settle_waiting():
            with self.exclusive():
                if not self.git.operation_in_progress():
                    self.settle_all(forget_unfinished=False)
        return self.stacks()

    def stacked_branch(self, branch: str | None, stacks: Stacks) -> str:
        """Return branch, or the current branch if it's None, refusing unless it's
        in a stack."""
        if branch is None:
            return self.current_stacked_branch(stacks, "", hint="name a stacked branch, or switch to one")
        if branch not in stacks:
            raise StackError(f"{branch} isn't in a stack")
        return branch

    @snapshot
    def parent(self, branch: str | None = None) -> str:
        """The branch that branch (default: the current branch) is stacked on."""
        stacks = self.settled_stacks()
        return stacks.parent(self.stacked_branch(branch, stacks))

    @snapshot
    def base(self, branch: str | None = None) -> str:
        """The commit branch (default: the current branch) was last rebased onto."""
        stacks = self.settled_stacks()
        branch = self.stacked_branch(branch, stacks)
        return self.recorded_base(branch, stacks.parent(branch))

    @snapshot
    def show_stack(self, branch: str | None = None) -> list[str]:
        """The branches in branch's (default: the current branch's) stack,
        parent-before-child."""
        stacks = self.settled_stacks()
        return stacks.stack_of(self.stacked_branch(branch, stacks))

    @snapshot
    def next(self) -> str:
        """Switch to the branch stacked on the current one, and return it."""
        # Settling first, which may wait for the lock, so the current branch
        # is read after anything that held it.
        stacks = self.settled_stacks()
        current = self.git.current_branch()
        if current is None:
            raise StackError("not on a branch")
        children = stacks.children(current)
        if not children:
            raise StackError(f"no branch is stacked on {current}")
        if len(children) > 1:
            raise StackError(
                f"several branches are stacked on {current}: {', '.join(children)}; switch to one with `git switch`"
            )
        self.switch_to(children[0])
        return children[0]

    @snapshot
    def prev(self) -> str:
        """Switch to the current branch's parent, and return it."""
        stacks = self.settled_stacks()
        parent = stacks.parent(self.current_stacked_branch(stacks, "", hint="there's no previous branch"))
        if not self.git.local_branch_exists(parent):
            raise StackError(f"{parent} doesn't exist")
        self.switch_to(parent)
        return parent

    def switch_to(self, branch: str) -> None:
        """Switch to branch, showing git's output (e.g. why it couldn't)."""
        if not self.git.switch_visible(branch):
            raise StackError(f"switching to {branch} failed; see git's output above")

    @snapshot
    def info(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        offline: bool = False,
        current: bool = False,
        *,
        count_lines: bool = False,
    ) -> list[BranchInfo]:
        """Every tracked stack (or the stacks of the branches that branches and
        groups name, see named), as a list of BranchInfo: each stack's root, then its
        branches, parent-before-child. current selects the checkout's stack when
        it has one. offline checks for merges locally, without asking GitHub."""
        stacks = self.settled_stacks()
        integration_roots = Integrations(self).names() & self.git.local_branches()
        if current and not (branches or groups):
            checkout = self.git.current_branch()
            current = checkout is None or checkout in stacks or checkout in integration_roots
        if current or branches or groups:
            selected = self.refresh_selection(branches, groups, stacks, "show")
            stacks = stacks.restricted(selected.branches)
            integration_roots &= selected.integrations.keys()
        adapter = (
            GitAdapter(self)
            if offline
            else make_adapter(self, self.default_remote(stacks, stacks), fetch=False, lookup_branches=stacks)
        )
        return self.branch_infos(
            stacks,
            adapter,
            integration_roots,
            show_single_groups=True,
            overlap_root_info=True,
            count_lines=count_lines,
            batch_checks=True,
        )

    def branch_infos(
        self,
        stacks: Stacks,
        adapter: GitAdapter,
        extra_roots: Iterable[str] = (),
        *,
        show_single_groups: bool = False,
        overlap_root_info: bool = False,
        count_lines: bool = False,
        batch_checks: bool = False,
        show_prs: bool = True,
        plan: Plan | None = None,
    ) -> list[BranchInfo]:
        """The branches in stacks, as info() lists them, checked with adapter,
        so a command that already has one (and its pull requests) can show
        them without looking them up again. show_single_groups keeps names
        visible even when the displayed selection has only one stack in a group."""
        git = self.git
        current = git.current_branch()

        def branch_details(branch: str) -> tuple[BranchStatus, tuple[int, int] | LineCountTrees | None]:
            branch_status = self._branch_status(branch, stacks.parent(branch), adapter)
            counts = git.line_changes(git.config_get(branch, BASE_KEY), f"refs/heads/{branch}") if count_lines else None
            return branch_status, counts

        roots = sorted(set(stacks.roots()) | set(extra_roots))

        def root_infos() -> tuple[list[BranchInfo], list[events.PullRequestLookupFailed]]:
            integrations = Integrations(self)
            warnings: list[events.PullRequestLookupFailed] = []
            rows = [self.integration_root_info(root, current, integrations, adapter, warnings) for root in roots]
            return rows, warnings

        # Each status can take a few git calls, and checking whether a branch on
        # main conflicts with it can take a second or more in a big repository
        # if the branch is far behind, so they're worked out in parallel, while
        # the adapter looks up pull requests (about a second on GitHub).
        branches = list(stacks)
        if plan is not None:
            adapter.prefetch()
            root_results = None

            # Every branch's reads in each round: one whose check raises is checked alone below.
            details = (
                git.run_step(
                    stage(
                        git,
                        lambda: asked_together(
                            {branch: functools.partial(branch_details, branch) for branch in branches},
                            errors=(StackError,),
                        ),
                    )
                )
                if len(branches) > 1
                else {}
            )
            details.update((branch, branch_details(branch)) for branch in branches if branch not in details)
        else:
            with ThreadPoolExecutor(initializer=active_timeline.set, initargs=(active_timeline.get(),)) as pool:
                prefetched = pool.submit(adapter.prefetch)
                root_results = pool.submit(root_infos) if overlap_root_info else None
                details = (
                    ask(
                        Evidence(git.plan),
                        git,
                        {branch: functools.partial(branch_details, branch) for branch in branches},
                    )
                    if batch_checks and len(branches) > 1
                    else {}
                )
                remaining = [branch for branch in branches if branch not in details]
                details.update(zip(remaining, pool.map(branch_details, remaining), strict=True))
                prefetched.result()
        fallback_counts = git.batch_line_changes(
            count for _, count in details.values() if isinstance(count, LineCountTrees)
        )
        shown_groups = {
            b: g
            for b, g in stacks.groups().items()
            if stacks.is_bottom(b) and (show_single_groups or len(stacks.group_bottoms(b)) > 1)
        }
        result: list[BranchInfo] = []
        root_rows, warnings = root_results.result() if root_results else root_infos()
        for warning in warnings:
            self.emit(warning)
        for root, root_info in zip(roots, root_rows, strict=True):
            result.append(root_info)
            for branch in stacks.descendants(root):
                branch_status, counts = details[branch]
                additions, deletions = (fallback_counts[counts] if isinstance(counts, LineCountTrees) else counts) or (
                    None,
                    None,
                )
                result.append(
                    BranchInfo(
                        branch,
                        stacks.parent(branch),
                        branch_status,
                        branch == current,
                        adapter.pull_request_link(branch) if show_prs else None,
                        shown_groups.get(branch),
                        additions=additions,
                        deletions=deletions,
                    )
                )
        return result

    def _branch_status(self, branch: str, parent: str, adapter: GitAdapter) -> BranchStatus:
        git = self.git
        parent_tip = git.rev(f"refs/heads/{parent}")
        if parent_tip is None:
            return BranchStatus.PARENT_MISSING
        # Worked out before merge_state, which may wait for the adapter's
        # lookup, so the two overlap. It's wasted on merged branches.
        needs_restack = self.needs_restack(branch, parent, git.config_get(branch, BASE_KEY), parent_tip, latest=False)
        state = adapter.merge_state(branch, parent)
        if state is MergeState.MERGED:
            return BranchStatus.MERGED
        if state is MergeState.MERGED_WITH_NEW_COMMITS:
            return BranchStatus.MERGED_WITH_NEW_COMMITS
        if state is MergeState.REVERTED:
            return BranchStatus.REVERTED
        if self.stale_trunk_base(branch):
            return BranchStatus.STALE_BASE
        return BranchStatus.NEEDS_RESTACK if needs_restack else BranchStatus.UP_TO_DATE

    def integration_root_info(
        self,
        root: str,
        current: str | None,
        integrations: Integrations,
        adapter: GitAdapter,
        warnings: list[events.PullRequestLookupFailed],
    ) -> BranchInfo:
        git = self.git
        config = integrations.read(root)
        integration_sources = None
        root_status = None
        if config is not None:
            root_tip = git.rev(f"refs/heads/{config['root']}")
            selected = integrations.selected_sources(config, self.stacks()) if "group" in config else config["sources"]
            sources = [source.copy() for source in selected]
            if root_tip:
                unresolved = [source for source in sources if not integrations.local_landing(source, root_tip)]
                if isinstance(adapter, GitHubAdapter) and unresolved:
                    try:
                        landed, _ = adapter.source_landings({(s["head"], s["tip"]) for s in unresolved}, root_tip)
                    except StackError as error:
                        warnings.append(events.PullRequestLookupFailed(str(error)))
                    else:
                        for source in unresolved:
                            source["landing"] = landed.get((source["head"], source["tip"]))
            integration_sources = tuple((source["name"], bool(source["landing"])) for source in sources)
            changed = (
                root_tip != config["root_tip"]
                or [source["name"] for source in sources] != [source["name"] for source in config["sources"]]
                or any(
                    git.rev(f"refs/heads/{source['name']}") not in (None, source["tip"])
                    or bool(source["landing"]) != bool(original["landing"])
                    for source, original in zip(sources, config["sources"], strict=True)
                )
            )
            if changed:
                root_status = BranchStatus.NEEDS_RESTACK
        return BranchInfo(
            root,
            None,
            None,
            root == current,
            integration_sources=integration_sources,
            integration_needs_restack=root_status is BranchStatus.NEEDS_RESTACK,
        )

    def stack_infos(
        self, branches: Iterable[str], adapter: GitAdapter, *, show_prs: bool = True, plan: Plan | None = None
    ) -> list[BranchInfo]:
        """The stacks of those of branches that are still tracked, as info() lists them (see branch_infos),
        for a command to show what it left them as."""
        stacks = self.stacks()
        return self.branch_infos(
            stacks.restricted(s for b in branches if b in stacks for s in stacks.stack_of(b, groups=False)),
            adapter,
            show_prs=show_prs,
            plan=plan,
        )

    def checked_adapter(
        self, remote: str, *, lookup_branches: Iterable[str] | None = None, plan: Plan | None = None
    ) -> GitAdapter:
        """The adapter for sync and clean. Fails unless it can say which
        branches were merged, since
        checking locally instead could untrack (or delete) a branch whose pull
        request is open, or restack one that was merged."""
        adapter = make_adapter(self, remote, fetch=True, lookup_branches=lookup_branches)
        if isinstance(adapter, GitHubAdapter):
            adapter.command_plan = plan
        self.ensure_adapter_available(adapter)
        return adapter

    @staticmethod
    def ensure_adapter_available(adapter: GitAdapter) -> None:
        try:
            adapter.ensure_available()
        except StackError as e:
            raise StackError(
                f"{e}\nNothing was changed. To only check for merges locally, run "
                f"`git -c {ADAPTER_SETTING}=git stack ...`"
            ) from e

    @staticmethod
    def configure_pr_protection(adapter: GitAdapter, protection: PRProtection, force: bool) -> PRProtection:
        if force and not protection.force:
            protection = replace(protection, force=True)
        if isinstance(adapter, GitHubAdapter):
            adapter.protection = protection
        return protection

    @staticmethod
    def configure_orphan_closures(adapter: GitAdapter, close_orphaned_prs: bool, rebuild_stack: bool) -> None:
        if rebuild_stack and isinstance(adapter, GitHubAdapter):
            adapter.close_orphaned_prs = close_orphaned_prs

    def skip_merged(
        self,
        branches: Iterable[str],
        stacks: Stacks,
        adapter: GitAdapter,
        known: Mapping[tuple[str, str], MergeState],
        *,
        branch_adapters: dict[str, GitAdapter] | None = None,
    ) -> list[str]:
        """Leave merged branches out of branches (parent-before-child), moving
        their children down in stacks (see Stacks.drop). Leave reverted ones
        out too, with the branches stacked on them, as sync does.

        known is the merge state of the (branch, parent) pairs the caller asked together (see
        merge_states, or classify_together for a command without a plan of its own); a branch
        it doesn't have, such as one whose parent is dropped as merged, is asked alone, against
        its new parent."""
        branches = list(branches)

        def adapter_of(branch: str) -> GitAdapter:
            return branch_adapters.get(branch, adapter) if branch_adapters is not None else adapter

        remaining: list[str] = []
        skipped: set[str] = set()
        for branch in branches:
            parent = stacks.parent(branch)
            if parent in skipped:
                self.emit(events.ParentSkipped(branch, parent))
                skipped.add(branch)
                continue
            branch_adapter = adapter_of(branch)
            state = known.get((branch, parent)) or branch_adapter.merge_state(branch, parent)
            if state is MergeState.MERGED:
                self.emit(events.SkippedMerged(branch, parent))
                stacks.drop(branch)
            elif state is MergeState.REVERTED:
                # Restacking it could drop its commits, as already in parent.
                self.emit(self.reverted(branch, stacks, branch_adapter))
                skipped.add(branch)
            else:
                remaining.append(branch)
        return remaining

    @exclusive
    def integrate(
        self,
        name: str,
        sources: Sequence[str],
        *,
        root: str | None = None,
        group: bool = False,
        adopt: bool = False,
        abort: bool = False,
    ) -> Integrated:
        """Create, replace or adopt an integration root, or abort its pending build."""
        git = self.git
        integrations = Integrations(self)
        if not git.valid_branch_name(name):
            raise StackError(f"{name} isn't a valid integration branch name")
        integrations.restore_pending_checkout()
        if abort:
            if sources or root is not None or group:
                raise StackError("--abort takes only the integration name")
            integrations.abort(name)
            return Integrated(name, None)
        integrations.finish_interrupted(name)
        previous = integrations.read(name)
        expected = git.rev(f"refs/heads/{name}")
        if previous:
            if adopt:
                raise StackError(f"{name} is already a registered integration")
            integrations.preflight(name)
        elif adopt != (expected is not None):
            raise StackError(f"{name} already exists; use --adopt" if expected else f"{name} isn't a local branch")
        stacks = self.stacks()
        root, sources, source_group = self.choose_integration_inputs(sources, root, group, previous, stacks)
        original_stacks = stacks
        if adopt and name in stacks:
            stacks = stacks.copy()
            stacks.untrack([name])
        integrations.validate(
            name, root, sources, stacks, previous["tip"] if previous and previous["root_tip"] else None
        )
        integrations.ensure_independent(name, stacks, original_stacks)
        captured = [integrations.source(source, git.tip(source)) for source in sources]
        if adopt:
            assert expected is not None
            self.save(stacks)
            config = Integration(root=root, sources=captured, root_tip=None, tip=expected)
            if source_group is not None:
                config["group"] = source_group
            integrations.save(name, config)
        else:
            remote = self.stack_remote(set(), self.upstream_remotes([root]))
            desired, observed = integrations.inputs(
                name, root, captured, remote, fetch=False, previous=previous, group=source_group
            )
            integrations.build(name, desired, observed, previous, expected)
        return Integrated(name, git.tip(name))

    def choose_integration_inputs(
        self,
        sources: Sequence[str],
        root: str | None,
        group: bool,
        previous: Integration | None,
        stacks: Stacks,
    ) -> tuple[str, Sequence[str], str | None]:
        if group:
            if sources or root is not None:
                raise StackError("--group supplies both the root and the sources")
            current = self.current_stacked_branch(stacks, "integrate", hint="switch to a stack in a group")
            group_name = stacks.group(stacks.bottom(current))
            if group_name is None:
                raise StackError(f"{current}'s stack isn't in a group")
            remote = self.stack_remote(set(), self.upstream_remotes([stacks.root(current)]))
            root = self.default_branch(remote, from_option=False)
            leaves = (
                Integrations.source_names(previous, stacks)
                if previous and previous["root"] == root and previous.get("group") == group_name
                else stacks.group_leaves(group_name, root)
            )
            if not leaves:
                raise StackError(f"group {group_name} has no stacks on {root}")
            return root, leaves, group_name
        minimum = 1 if previous else 2
        if len(sources) < minimum or len(set(sources)) != len(sources):
            raise StackError(f"an integration needs at least {minimum} distinct local sources")
        return root if root is not None else previous["root"] if previous else "main", sources, None

    def refresh_selection(
        self, branches: Sequence[str], groups: Sequence[str], stacks: Stacks, command: str
    ) -> RefreshSelection:
        """Use ordinary selection, also allowing an integration root as a selector."""
        integrations = Integrations(self)
        names = integrations.names()
        explicit = [name for name in branches if name in names]
        current = self.git.current_branch()
        if not branches and not groups and current in names:
            assert current is not None
            explicit = [current]
        ordinary = [name for name in branches if name not in names]
        retired, replaced = self.retired_source_selectors(ordinary, stacks, integrations, names)
        recovery_remotes: dict[str, set[str]] = {}
        retired_groups = {
            entry["group"]
            for entries in retired.values()
            for _, entry in entries
            if "integration_groups" not in entry and entry["group"] is not None
        }
        selected_groups = set(groups)
        if CURRENT_GROUP in selected_groups and current is not None and current in stacks:
            selected_groups.add(stacks.group(stacks.bottom(current)) or "")
        if groups:
            retired_groups.update(self.group_recovery(integrations, names, selected_groups, recovery_remotes))
        ordinary = [name for name in ordinary if name not in replaced]
        groups = [group for group in groups if group not in retired_groups or stacks.bottoms_in(group)]
        selected = (
            self.selected_stacks(ordinary, groups, stacks, command)
            if ordinary or groups or not (explicit or replaced or retired or recovery_remotes)
            else []
        )
        expanded = dict.fromkeys(selected)
        for root in dict.fromkeys(explicit):
            expanded.update(dict.fromkeys(stacks.descendants(root)))
        recovered = frozenset[str]()
        if retired:
            roots = set(explicit) | recovery_remotes.keys() | {stacks.root(b) for b in expanded}
            recovered = self.resume_retired_stacks(retired, replaced, roots, expanded, stacks, recovery_remotes)
        roots = dict.fromkeys([*explicit, *sorted(recovery_remotes), *(stacks.root(b) for b in expanded)])
        return RefreshSelection(
            list(expanded),
            {root: integration for root in roots if (integration := integrations.read(root)) is not None},
            tuple(explicit),
            recovered,
            frozenset(selected_groups),
            recovery_remotes,
        )

    def group_recovery(
        self,
        integrations: Integrations,
        names: Iterable[str],
        selected_groups: set[str],
        recovery_remotes: dict[str, set[str]],
    ) -> set[str]:
        """Add the integrations an earlier sync of selected groups left to retry
        to recovery_remotes, and return the groups that recorded them."""
        recorded: set[str] = set()
        for name in names:
            config = integrations.read(name)
            assert config is not None
            for group, refresh_remote in config.get("retry_groups", {}).items():
                if group in selected_groups:
                    recovery_remotes.setdefault(name, set()).add(refresh_remote)
                    recorded.add(group)
            for entry in config.get("retired_sources", {}).values():
                recovery_groups = entry.get("integration_groups", [])
                matching_groups = selected_groups.intersection(recovery_groups)
                if matching_groups:
                    remotes = recovery_remotes.setdefault(name, set())
                    if "refresh_remote" in entry:
                        remotes.add(entry["refresh_remote"])
                    recorded.update(matching_groups)
        return recorded

    def retired_source_selectors(
        self, ordinary: Sequence[str], stacks: Stacks, integrations: Integrations, names: set[str]
    ) -> tuple[dict[str, list[tuple[str, RetiredSource]]], set[str]]:
        """Allow selectors that matched sources removed by an earlier sync."""
        missing = {name for name in ordinary if name not in stacks}
        if not missing:
            return {}, set()
        owners: dict[str, list[tuple[str, RetiredSource]]] = {}
        for name in names:
            config = integrations.read(name)
            assert config is not None
            for branch, entry in config.get("retired_sources", {}).items():
                owners.setdefault(branch, []).append((name, entry))
        retired = {branch: owners[branch] for branch in missing.intersection(owners)}
        replaced = set(retired)
        for selector in filter(is_glob, missing):
            matched = [
                owner
                for branch, entries in owners.items()
                if fnmatch.fnmatchcase(branch, selector)
                for owner in entries
            ]
            if matched:
                retired[selector] = matched
                if not any(fnmatch.fnmatchcase(branch, selector) for branch in stacks):
                    replaced.add(selector)
        return retired, replaced

    def resume_retired_stacks(
        self,
        retired: dict[str, list[tuple[str, RetiredSource]]],
        replaced: set[str],
        roots: set[str],
        expanded: dict[str, None],
        stacks: Stacks,
        recovery_remotes: dict[str, set[str]],
    ) -> frozenset[str]:
        """Keep surviving parts of a selected source stack in the retry's scope."""
        recovered: set[str] = set()
        for selector, owners in retired.items():
            matched = False
            for name, entry in owners:
                branches = (
                    self.surviving_source_members(entry["members"], entry["parent"], stacks)
                    if "members" in entry
                    else [
                        branch
                        for bottom in stacks.continuation_bottoms(entry["parent"], entry["group"])
                        for branch in stacks.stack_of(bottom, groups=False)
                    ]
                )
                if roots and name not in roots and all(stacks.root(branch) != name for branch in branches):
                    continue
                matched = True
                remotes = recovery_remotes.setdefault(name, set())
                if "refresh_remote" in entry:
                    remotes.add(entry["refresh_remote"])
                recovered.update(branches)
            if not matched and selector in replaced:
                raise StackError(f"{selector} is no longer tracked. Name the work stack to resume its integration.")
        if recovered:
            expanded.update(dict.fromkeys(branch for branch in stacks.in_order() if branch in recovered))
        return frozenset(recovered)

    def surviving_source_members(self, recorded: Sequence[str], bottom: str | None, stacks: Stacks) -> list[str]:
        """Recover only recorded branches still in a stack from the original scope."""
        bottoms = {*recorded, bottom}
        return [branch for branch in recorded if branch in stacks and stacks.bottom(branch) in bottoms]

    def validate_integrations(self, stacks: Stacks) -> None:
        """Reject stack changes that would make an integration depend on another."""
        integrations = Integrations(self)
        names = integrations.names()
        if not names:
            return
        previous = self.stacks()
        for name in names:
            config = integrations.read(name)
            assert config is not None
            root = config["root"]
            for branch in (name, root):
                if branch in stacks and branch not in previous:
                    raise StackError(f"{branch} must remain an untracked root for integration {name}")
            for branch in integrations.source_dependencies(config, previous):
                root_after = stacks.root(branch)
                if root_after in names and root_after != previous.root(branch):
                    raise StackError(f"{branch} is an integration or depends on one")

    def preflight_integrations(
        self, selection: RefreshSelection, stacks: Stacks, force: str | None = None
    ) -> dict[str, str | None]:
        """Check each integration before any selected branch can be updated."""
        integrations = Integrations(self)
        expected: dict[str, str | None] = {}
        names = integrations.names()
        for name in selection.integrations:
            config = integrations.preflight(name, force=name == force)
            tip = self.git.tip(name)
            if tip != config["tip"] and name != force:
                raise StackError(f"integration {name} moved during preflight; retry")
            integrations.validate(
                name,
                config["root"],
                integrations.source_names(config, stacks),
                stacks,
                config["tip"] if config["root_tip"] else None,
                names=names,
            )
            selection.integrations[name] = config
            expected[name] = tip
        return expected

    def preflight_integration_worktrees(
        self,
        selection: RefreshSelection,
        expected: dict[str, str | None],
        update_roots: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """Catch known blocked rebuilds before changing the trunk or source refs."""
        git = self.git
        integrations = Integrations(self)
        for name, config in selection.integrations.items():
            if (path := git.other_worktree_of(name)) is None:
                continue
            root = config["root"]
            upstream = self.trunk_upstream(root) if root in update_roots else None
            root_tip = self.fast_forward_target(root, upstream) or f"refs/heads/{root}"
            if (
                expected[name] != config["tip"]
                or git.rev(root_tip) != config["root_tip"]
                or (
                    integrations.group_inputs_changed(config, self.stacks())
                    if "group" in config
                    else any(
                        (tip := git.rev(f"refs/heads/{source['name']}")) != source["tip"]
                        and (tip is not None or not source["landing"])
                        for source in config["sources"]
                    )
                )
            ):
                raise StackError(f"can't move integration {name}: checked out in another worktree at {path}")

    def observe_integration_inputs(
        self,
        integrations: Integrations,
        name: str,
        config: Integration,
        sources: list[Source],
        remote: str,
        *,
        fetch: bool,
        prs: bool = True,
        prior: Integration | None = None,
    ) -> tuple[Integration, dict[str, str | None]]:
        root = config["root"]
        evidence_remote = integrations.evidence_remote(root, remote)
        if prior is not None:
            evidence = {source["name"]: source for source in prior["sources"]}
            sources = [evidence.get(source["name"], source) for source in sources]
        return integrations.inputs(
            name, root, sources, evidence_remote, fetch, prs=prs, previous=prior or config, group=config.get("group")
        )

    def select_restack_dependencies(
        self, selection: RefreshSelection, stacks: Stacks, remote: str, *, prs: bool
    ) -> dict[str, list[str]]:
        """Plan source restacks while the original tips can still prove landing."""
        integrations = Integrations(self)
        for name, config in selection.integrations.items():
            if not any(source in stacks for source in integrations.source_names(config, stacks)):
                continue
            sources = integrations.selected_sources(config, stacks)
            inputs, _ = self.observe_integration_inputs(
                integrations, name, config, sources, remote, fetch=False, prs=prs
            )
            selection.restack_inputs[name] = inputs
        # A landed input can also be an ancestor of an active input. Its
        # exact tip must stay put to preserve the integration's landing proof.
        landed = {
            source["name"]
            for inputs in selection.restack_inputs.values()
            for source in inputs["sources"]
            if source["landing"]
        }
        dependencies = {
            name: list(
                dict.fromkeys(
                    branch
                    for source in inputs["sources"]
                    for branch in reversed(
                        list(
                            takewhile(
                                lambda ancestor: ancestor in stacks and ancestor not in landed,
                                stacks.ancestry(source["name"]),
                            )
                        )
                    )
                )
            )
            for name, inputs in selection.restack_inputs.items()
        }
        selection.branches = list(
            dict.fromkeys([*(branch for branches in dependencies.values() for branch in branches), *selection.branches])
        )
        return dependencies

    def preflight_restack_dependencies(
        self, dependencies: dict[str, list[str]], unmerged: set[str], stacks: Stacks, latest: bool
    ) -> None:
        """Don't move a source when its integration can't accept changed inputs."""
        integrations = Integrations(self)
        for name, branches in dependencies.items():
            path = self.git.other_worktree_of(name)
            if path is None and integrations.pending(name) is None:
                continue
            if not any(self.source_needs_restack(branch, stacks, latest) for branch in branches if branch in unmerged):
                continue
            if path is not None:
                raise StackError(f"can't move integration {name}: checked out in another worktree at {path}")
            raise StackError(
                f"integration {name} has a stopped build that needs its current source tips. "
                f"Run `git stack integrate --abort {name}` before restacking its sources."
            )

    def ensure_restack_preserves_landings(
        self, selection: RefreshSelection, unmerged: set[str], stacks: Stacks, latest: bool
    ) -> None:
        """An explicitly selected branch can still contain a proven landed input."""
        for name, inputs in selection.restack_inputs.items():
            for source in inputs["sources"]:
                branch = source["name"]
                if (
                    source["landing"]
                    and branch in unmerged
                    and any(
                        self.source_needs_restack(ancestor, stacks, latest)
                        for ancestor in stacks.ancestry(branch)
                        if ancestor in unmerged
                    )
                ):
                    raise StackError(
                        f"can't restack {branch}: its exact tip is recorded as landed for integration {name}"
                    )

    def source_needs_restack(self, branch: str, stacks: Stacks, latest: bool) -> bool:
        parent = stacks.parent(branch)
        parent_tip = self.git.rev(f"refs/heads/{parent}")
        return parent_tip is not None and self.needs_restack(
            branch, parent, self.recorded_base(branch, parent), parent_tip, latest
        )

    def restack_adapters(self, selected: list[str], *, prs: bool) -> dict[str, GitAdapter]:
        """Group the selected branches' PR lookups by upstream remote."""
        if not prs:
            return {}
        git = self.git
        by_remote: dict[str, list[str]] = {}
        for branch in selected:
            if (upstream := git.config_get(branch, "remote")) and upstream != ".":
                by_remote.setdefault(upstream, []).append(branch)
        result: dict[str, GitAdapter] = {}
        for upstream, branches in by_remote.items():
            adapter = make_adapter(
                self, upstream, fetch=False, lookup_branches=branches, allow_local_remote=len(by_remote) > 1
            )
            result.update(dict.fromkeys(branches, adapter))
        return result

    def refresh_integrations(
        self,
        selection: RefreshSelection,
        remote: str,
        expected: dict[str, str | None],
        *,
        fetch: bool,
        prs: bool = True,
    ) -> dict[str, dict[str, str | None]]:
        integrations = Integrations(self)
        verified: dict[str, dict[str, str | None]] = {}
        for name in selection.integrations:
            # Source processing may have updated the stored retry selectors.
            config = integrations.read(name)
            assert config is not None
            selection.integrations[name] = config
            root = config["root"]
            sources = config["sources"]
            if "group" in config:
                stacks = self.stacks()
                sources = integrations.selected_sources(config, stacks)
                generated_tip = config["tip"] if config["root_tip"] else None
                integrations.validate(name, root, [source["name"] for source in sources], stacks, generated_tip)
            desired, observed = self.observe_integration_inputs(
                integrations,
                name,
                config,
                sources,
                remote,
                fetch=fetch,
                prs=prs,
                prior=selection.restack_inputs.get(name),
            )
            verified[name] = integrations.build(name, desired, observed, config, expected[name])
        return verified

    def restack_selection(self, branches: Sequence[str], groups: Sequence[str], stacks: Stacks) -> RefreshSelection:
        """An exact branch can select its subtree without retargeting it."""
        if not groups and len(branches) == 1 and (branch := branches[0]) in stacks:
            return self.restack_subtree(branch, stacks)
        return self.refresh_selection(branches, groups, stacks, "restack")

    def restack_subtree(self, branch: str, stacks: Stacks) -> RefreshSelection:
        root = stacks.root(branch)
        config = Integrations(self).read(root)
        return RefreshSelection([branch, *stacks.descendants(branch)], {root: config} if config else {})

    def validate_restack_selection(self, branches: Sequence[str], groups: Sequence[str], onto: str | None) -> None:
        """Reject invalid selectors before settling interrupted work in other stacks."""
        initial = self.stacks()
        if onto:
            if branches and branches[0] not in initial:
                raise StackError(f"{branches[0]} isn't in a stack; use `git stack track` first")
            if not branches:
                self.current_stacked_branch(initial, "restack", hint="use `git stack track` first")
        else:
            self.restack_selection(branches, groups, initial)

    @exclusive
    def restack(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        onto: str | None = None,
        latest: bool = False,
        allow_shared: bool = False,
        force: bool = False,
        prs: bool = False,
    ) -> None:
        """Rebase every branch that needs it onto its parent, bottom-up (see
        needs_restack), in the current stack, or in the stacks of the branches
        that branches and groups name (see named). One exact branch selects
        that branch and its descendants. If a selected stack uses
        an integration, first restack the integration's tracked sources and
        their ancestors, then rebuild it.

        onto first retargets one branch: the one branches names, or the
        current one if it names none. It can't be combined with groups or
        more branches. latest moves branches on a stack's root onto its tip
        even if they don't conflict with it. prs also consults GitHub for
        merge evidence for the selected work.
        """
        if onto and (groups or len(branches) > 1):
            raise StackError(
                "--onto moves one branch: name just that branch (or none, for the current one), without --group"
            )
        force_name = None
        if force:
            named_integrations = set(branches) & Integrations(self).names()
            if len(named_integrations) != 1 or onto:
                raise StackError("--force requires one explicitly named integration branch")
            force_name = named_integrations.pop()
        self.ensure_no_operation_in_progress()
        self.ensure_clean_worktree()
        Integrations(self).restore_pending_checkout()
        self.validate_restack_selection(branches, groups, onto)
        self.settle_all()
        stacks = self.stacks()
        original = self.current_checkout()
        if onto:
            if branches:
                branch = branches[0]
                if branch not in stacks:
                    raise StackError(f"{branch} isn't in a stack; use `git stack track` first")
            else:
                branch = self.current_stacked_branch(stacks, "restack", hint="use `git stack track` first")
            self.ensure_local_branch_parent(onto)
            stacks.ensure_no_cycle(branch, onto)
            self.ensure_owned(stacks.stack_of(branch, groups=False), stacks, allow_shared, "restack")
            if onto in stacks:
                self.ensure_owned(stacks.stack_of(onto, groups=False), stacks, allow_shared, "restack")
            # Only in stacks, which isn't saved: restack_branch records the
            # new parent once the rebase has finished.
            was_integrated = self.git.config_get(stacks.root(branch), INTEGRATION_KEY) is not None
            stacks.reparent(branch, onto)
            self.validate_integrations(stacks)
            selection = self.restack_subtree(branch, stacks)
            latest = latest or was_integrated
        else:
            selection = self.restack_selection(branches, groups, stacks)
        remote = self.default_remote(selection.branches, stacks) if selection.integrations else DEFAULT_REMOTE
        expected = self.preflight_integrations(selection, stacks, force_name)
        dependencies = self.select_restack_dependencies(selection, stacks, remote, prs=prs)
        self.ensure_owned(selection.branches, stacks, allow_shared, "restack")
        adapter = GitAdapter(self)
        branch_adapters = self.restack_adapters(selection.branches, prs=prs)
        self.ensure_fresh_trunk_bases(
            selection.branches,
            skip=lambda branch, _parent, _trunk: (
                branch_adapters.get(branch, adapter).merge_state(branch, stacks.parent(branch))
                in {MergeState.MERGED, MergeState.REVERTED}
            ),
        )
        self.preflight_integration_worktrees(selection, expected)
        sources, remaining = selection.ordered(stacks)
        unmerged = self.skip_merged(
            sources,
            stacks,
            adapter,
            self.moved_merge_states(sources, stacks, adapter, branch_adapters),
            branch_adapters=branch_adapters,
        )
        unmerged_names = set(unmerged)
        self.ensure_restack_preserves_landings(selection, unmerged_names, stacks, latest)
        self.preflight_restack_dependencies(dependencies, unmerged_names, stacks, latest)
        if unmerged:
            blocked = self.restack_all(unmerged, stacks, latest)
            if blocked:
                raise StackError(f"couldn't update selected integration source stacks: {', '.join(blocked)}")
        self.refresh_integrations(selection, remote, expected, fetch=False, prs=prs)
        known = self.moved_merge_states(remaining, stacks, adapter, branch_adapters)
        self.restack_all(
            self.skip_merged(remaining, stacks, adapter, known, branch_adapters=branch_adapters), stacks, latest
        )
        self.restore_checkout(original)

    def sync_selection(
        self,
        selection: RefreshSelection,
        stacks: Stacks,
        remote: str,
        only_remote: bool,
        command: SyncCommand,
    ) -> tuple[RefreshSelection, set[str]]:
        """Filter a selection to one remote's stacks and their integration roots."""

        def recovered_remotes(name: str) -> set[str]:
            recorded = selection.recovery_remotes[name]
            upstream = self.git.config_get(name, "remote")
            return {upstream} if upstream else recorded

        if only_remote:
            selection.branches = [b for b in selection.branches if self.git.config_get(b, "remote") == remote]
            needed = {stacks.root(b) for b in selection.branches}
            selection.integrations = {
                name: config
                for name, config in selection.integrations.items()
                if name in needed
                or (name in selection.explicit and self.git.config_get(name, "remote") in (None, remote))
                or (
                    name in selection.recovery_remotes
                    and (not (recorded := recovered_remotes(name)) or remote in recorded)
                )
            }
            if not selection.branches and not selection.integrations:
                raise StackError(f"none of the selected branches track {remote}")
        remotes = self.upstream_remotes([*selection.branches, *selection.integrations])
        if not only_remote:
            for name in selection.recovery_remotes.keys() & selection.integrations.keys():
                remotes.update(recovered_remotes(name) - {"."})
        if len(remotes) > 1 or (only_remote and remotes - {remote}):
            raise StackError(f"can't {command.value} branches on multiple remotes atomically; select one with --remote")
        return selection, remotes

    def upstream_remotes(self, branches: Iterable[str]) -> set[str]:
        """The remotes branches' upstreams are on."""
        return {name for b in branches if (name := self.git.config_get(b, "remote")) and name != "."}

    def stack_remote(self, upstream_remotes: set[str], root_remotes: set[str]) -> str:
        """The remote for stacks without --remote: the one their branches'
        upstreams are on (upstream_remotes), if there's one, or else the one
        their roots' are on (root_remotes), if there's one, or else
        fallback_remote. So a clone without origin works."""
        for remotes in (upstream_remotes, root_remotes):
            if len(remotes) == 1:
                return next(iter(remotes))
        return self.fallback_remote()

    def fallback_remote(self) -> str:
        """The remote for a command without --remote, when nothing it works on
        says which: origin, or the repository's only remote if it has no
        origin."""
        remotes = self.git.remotes()
        return remotes[0] if len(remotes) == 1 else DEFAULT_REMOTE

    def default_remote(self, branches: Iterable[str], stacks: Stacks) -> str:
        """stack_remote for branches, tracked branches of stacks."""
        branches = list(branches)
        return self.stack_remote(
            self.upstream_remotes(branches), self.upstream_remotes({stacks.root(b) for b in branches})
        )

    def protected_sync_destinations(
        self,
        branches: list[str],
        roots: set[str],
        remote: str,
        *,
        known_default: str | None = None,
        check_default: bool = True,
    ) -> set[str]:
        """Those of branches whose upstream is remote's default branch, or the
        remote branch of one of roots, which only --force pushes to. Fails if
        any of them tracks remote and the server can't say what its default
        branch is."""
        git = self.git
        if not any(git.config_get(b, "remote") == remote for b in branches):
            return set()
        defaults = git.protected_push_defaults(remote, known=known_default) if check_default else frozenset[str]()
        if defaults is None:
            raise StackError(
                f"{remote}'s default branch isn't known (couldn't ask {remote}, or its HEAD isn't a branch); "
                "use --force to allow the configured upstream"
            )
        protected = defaults | {git.remote_branch_name(root, remote) for root in roots}
        return {
            b
            for b in branches
            if git.config_get(b, "remote") == remote and git.remote_branch_name(b, remote) in protected
        }

    def ensure_sync_destination(
        self,
        branches: list[str],
        roots: set[str],
        remote: str,
        force: bool,
        command: str = "sync",
        *,
        known_default: str | None = None,
        check_default: bool = True,
    ) -> None:
        if force:
            return
        blocked = sorted(
            self.protected_sync_destinations(
                branches, roots, remote, known_default=known_default, check_default=check_default
            )
        )
        if blocked:
            raise StackError(
                f"{', '.join(blocked)} track {remote}'s default branch, or a stack root's remote branch; "
                f"rerun `git stack {command} --force` to allow pushing to it"
            )

    def destination_check(
        self,
        branches: list[str],
        roots: set[str],
        remote: str,
        force: bool,
        command: str,
        *,
        known_default: str | None,
        check_default: bool,
    ) -> Node[list[None]]:
        """ensure_sync_destination as a step of the command's plan: the probes of the remote's default
        branches in one round, and the cache of what they found written after."""

        def check() -> DeferredWrites:
            with self.git.deferring_writes() as writes:
                self.ensure_sync_destination(
                    branches, roots, remote, force, command, known_default=known_default, check_default=check_default
                )
            return writes

        def write(writes: DeferredWrites) -> list[Node[None]]:
            return writes.nodes(self.git)

        return Map(write, stage(self.git, check), adds_writes=True)

    def protected_destinations(
        self, branches: list[str], roots: set[str], remote: str, *, known_default: str | None
    ) -> Node[set[str]]:
        """protected_sync_destinations as a step of the command's plan, as destination_check is: the probes
        in one round, and the cache of what they found written after."""

        def find() -> tuple[set[str], DeferredWrites]:
            with self.git.deferring_writes() as writes:
                found = self.protected_sync_destinations(branches, roots, remote, known_default=known_default)
            return found, writes

        def write(decided: tuple[set[str], DeferredWrites]) -> list[Node[None]]:
            return decided[1].nodes(self.git)

        def protected(decided: tuple[set[str], DeferredWrites], _: object) -> set[str]:
            return decided[0]

        found = stage(self.git, find)
        return Map(protected, found, Map(write, found, adds_writes=True))

    def sync_roots_to_update(
        self, selection: RefreshSelection, roots: set[str], remote: str, only_remote: bool
    ) -> set[str]:
        return {config["root"] for config in selection.integrations.values()} | {
            root
            for root in roots - selection.integrations.keys()
            if not only_remote or self.git.config_get(root, "remote") == remote
        }

    @snapshot
    def preview_sync(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        *,
        remote: str = DEFAULT_REMOTE,
        only_remote: bool = False,
        allow_shared: bool = False,
        prs: bool = False,
    ) -> SyncPreview:
        """Preview fetched updates and trunk fast-forwards without moving refs."""
        stacks = self.stacks()
        selection = self.refresh_selection(branches, groups, stacks, "sync")
        self.ensure_owned(selection.branches, stacks, allow_shared, "sync")
        selection, upstream_remotes = self.sync_selection(selection, stacks, remote, only_remote, SyncCommand.SYNC)
        roots = {stacks.root(branch) for branch in selection.branches} | selection.integrations.keys()
        roots_to_update = self.sync_roots_to_update(selection, roots, remote, only_remote)
        root_remotes = self.upstream_remotes(roots_to_update)
        push_remote = remote if only_remote else self.stack_remote(upstream_remotes, root_remotes)
        remotes = sorted({push_remote} | upstream_remotes | root_remotes, key=lambda name: (name != remote, name))
        plan = self.git.fetch_plan(remotes)
        github_default = None
        if prs:
            adapter = make_adapter(self, push_remote, fetch=False)
            if isinstance(adapter, GitHubAdapter):
                github_default = plan.add(adapter.query_nodes().default_branch())
        for trunk in self.trunk_previews(sorted(roots_to_update)):
            plan.add(trunk)
        try:
            self.git.execute_plan(plan, dry_run=True)
        except GitHubQueryError as error:
            raise StackError(f"couldn't query GitHub during sync preview: {error}") from error
        message = (
            "This preview covers fetches, trunk fast-forwards, and repository metadata."
            if github_default
            else "This preview covers fetches and trunk fast-forwards."
        )
        return SyncPreview(str(plan), message, github_default.get() if github_default else None)

    @exclusive
    def sync(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        remote: str = DEFAULT_REMOTE,
        delete: Delete | None = None,
        latest: bool = False,
        push: bool = True,
        ignore_reverts: Sequence[str] = (),
        allow_shared: bool = False,
        pull_tracked_upstream: bool = False,
        rewritten_upstream: bool = False,
        force: bool = False,
        only_remote: bool = False,
        rebuild_stack: bool = False,
        no_verify: bool = False,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
        close_orphaned_prs: bool = False,
        prs: bool = False,
        *,
        override: bool = False,
        all_prs: bool = False,
    ) -> SyncResult:
        """Fetch, untrack the merged branches in the current stack, or in the
        stacks of the branches that branches and groups name (see named), deleting what
        delete says, restack them (see restack
        for latest), and pull in commits others pushed. Then, if push is set, push
        the branches that differ from the upstream they already have on remote.
        Branches with no such upstream are never pushed.

        A branch in ignore_reverts counts as merged even if its parent has since
        reverted it.

        Returns the branches that now differ from their remote branch, which
        with push are only those it didn't push, and the stacks it synced.

        With push, raises StackError if another worktree blocks a branch or its parent.
        For an ordinary stack, pushes the remaining eligible branches first.
        A blocked integration dependent prevents the atomic push.

        Override consents to protected PR updates and remote deletions already
        selected by delete. Destination and upstream history checks still apply.
        """

        # The command's work, with its plan executed once (see git_stack.handoff).
        def sync_on(plan: Plan) -> SyncResult:
            nonlocal protection
            # Without push, it's `git stack pull`, which its messages must suggest
            # rerunning rather than sync, which would push.
            command = SyncCommand.SYNC if push else SyncCommand.PULL
            self.ensure_no_operation_in_progress()
            self.ensure_clean_worktree()
            Integrations(self).restore_pending_checkout()
            stacks = self.stacks()
            if only_remote:
                initial = self.refresh_selection(branches, groups, stacks, command.value)
                initial, _ = self.sync_selection(initial, stacks, remote, only_remote, command)
                for branch in initial.branches:
                    self.settle(branch)
            else:
                self.settle_all()
            stacks = self.stacks()
            selection = self.refresh_selection(branches, groups, stacks, command.value)
            self.ensure_owned(selection.branches, stacks, allow_shared, command.value)
            # With prs, pull requests open as `prs` does (see pull_request_scope).
            self.new_pr_scope = (
                self.pull_request_scope(selection.branches, branches, groups, stacks, everything=all_prs)
                if prs
                else None
            )
            selection, upstream_remotes = self.sync_selection(selection, stacks, remote, only_remote, command)
            expected = self.preflight_integrations(selection, stacks)
            stack = selection.branches
            retired = {
                branch
                for config in selection.integrations.values()
                for branch in config.get("retired_sources", {})
                if branch not in stacks
            }
            self.ensure_ignorable_reverts(ignore_reverts, [*stack, *retired], "the stacks being synced")
            roots = {stacks.root(b) for b in stack} | selection.integrations.keys()
            ordinary_roots = {config["root"] for config in selection.integrations.values()}
            roots_to_update = self.sync_roots_to_update(selection, roots, remote, only_remote)
            root_remotes = self.upstream_remotes(roots_to_update)
            push_remote = remote if only_remote else self.stack_remote(upstream_remotes, root_remotes)
            adapter = self.checked_adapter(push_remote, lookup_branches=stack, plan=plan)
            self.configure_orphan_closures(adapter, close_orphaned_prs, rebuild_stack)
            if push:
                protection = replace(protection, override_flag="--override", merge_ready_only=True)
            protection = self.configure_pr_protection(adapter, protection, force or override)
            known_default = (
                adapter.default_branch_for_push() if push and not force and isinstance(adapter, GitHubAdapter) else None
            )
            destinations = [*stack, *selection.integrations]
            protected_roots = roots | ordinary_roots
            protected = (
                self.git.run_step(
                    self.protected_destinations(destinations, protected_roots, push_remote, known_default=known_default)
                )
                if push and not force
                else set[str]()
            )
            original = self.current_checkout()
            remotes = {push_remote} | upstream_remotes | root_remotes
            for name in sorted(remotes, key=lambda name: (name != remote, name)):
                self.fetch(name, plan=plan)
            # Fetch may reveal a newer fork before the local trunk moves.
            self.check_sync_trunk_bases(stack, adapter, roots_to_update)
            if self.move_off_deleted_parents(stack, stacks, adapter, push_remote, selection, expected):
                roots = {stacks.root(b) for b in stack} | selection.integrations.keys()
                ordinary_roots = {config["root"] for config in selection.integrations.values()}
                protected_roots = roots | ordinary_roots
                destinations = [*stack, *selection.integrations]
                roots_to_update = self.sync_roots_to_update(selection, roots, remote, only_remote)
                for name in sorted(self.upstream_remotes(roots_to_update) - remotes):
                    self.fetch(name, plan=plan)
                if push and not force:
                    protected = self.git.run_step(
                        self.protected_destinations(
                            destinations, protected_roots, push_remote, known_default=known_default
                        )
                    )
            integration_leases = self.integration_leases(selection, push_remote, force, protected_roots) if push else {}
            # A group's stacks can be on different roots.
            self.preflight_integration_worktrees(selection, expected, roots_to_update)
            self.fast_forward_trunks(sorted(roots_to_update), plan=plan)

            state = SyncState(
                original,
                stacks,
                push_remote,
                delete,
                latest,
                push,
                frozenset(ignore_reverts),
                pull_tracked_upstream,
                rewritten_upstream,
                frozenset(stack),
                frozenset(protected),
                command,
                no_verify,
            )
            state.prs = push and prs
            state.protected_deletes = self.integration_deletion_refs(delete, roots, push_remote)
            state.check_delete = lambda deletion: self.protect_deletion(deletion, adapter, protection, push_remote)
            self.refresh_and_push(
                selection, expected, adapter, state, integration_leases, rebuild_stack, protection, plan
            )
            if push and state.blocked:
                raise StackError(
                    f"didn't push {', '.join(state.blocked)}: checked out in another worktree, or stacked on a branch "
                    f"that is"
                )
            shown = self.branch_infos(
                stacks.restricted(stack), adapter, selection.integrations, show_prs=prs, plan=plan
            )
            return SyncResult(state.unpushed, shown)

        return self.git.run_command(sync_on)

    def integration_deletion_refs(
        self, delete: Delete | None, roots: Iterable[str], fallback_remote: str
    ) -> frozenset[tuple[str, str]]:
        """Keep the remote branches used as an integration or its configured root."""
        if not delete or not delete.deletes_remote:
            return frozenset()
        integrations = Integrations(self)
        names = integrations.names()
        if not names:
            return frozenset()
        configured = {config["root"] for name in names if (config := integrations.read(name)) is not None}
        protected: set[tuple[str, str]] = set()
        for name in {*roots, *names, *configured}:
            upstream = self.git.config_get(name, "remote")
            remote = upstream if upstream and upstream != "." else fallback_remote
            protected.add((remote, f"refs/heads/{self.git.remote_branch_name(name, remote)}"))
        return frozenset(protected)

    def check_sync_trunk_bases(self, stack: list[str], adapter: GitAdapter, roots_to_update: set[str]) -> None:
        """Reject stale bases only when sync would need to replay the branch."""

        def skip_replay(branch: str, parent: str, trunk: str) -> bool:
            if parent in roots_to_update and trunk != self.git.rev(f"refs/heads/{parent}"):
                target = self.fast_forward_target(parent, self.trunk_upstream(parent))
                if target is not None:
                    return self.lands_on_updated_trunk(adapter, branch, parent, trunk)
            return adapter.merge_state(branch, parent) is not MergeState.NOT_MERGED

        self.ensure_fresh_trunk_bases(stack, skip=skip_replay)

    def lands_on_updated_trunk(self, adapter: GitAdapter, branch: str, parent: str, trunk: str) -> bool:
        """Recognize a landing against the commit sync will install as the local trunk."""
        git = self.git
        if isinstance(adapter, GitHubAdapter) and (pr := adapter.pull_requests().get(branch)):
            if (
                pr.state is GitHubState.OPEN
                and git.remote_branch_name(parent, adapter.remote) == adapter.default_branch
            ):
                return False
            if (
                pr.state is GitHubState.MERGED
                and pr.merge_oid
                and git.rev(pr.head_oid)
                and git.is_ancestor(pr.merge_oid, trunk)
            ):
                return True
        if not (git.upstream_gone(branch) or adapter.changes_something(branch)):
            return False
        return git.contained_in(f"refs/heads/{branch}", trunk) or adapter.landed_as_patches(branch, trunk)

    def refresh_and_push(
        self,
        selection: RefreshSelection,
        expected: dict[str, str | None],
        adapter: GitAdapter,
        state: SyncState,
        leases: dict[str, tuple[str, str | None]],
        rebuild_stack: bool,
        protection: PRProtection,
        plan: Plan,
    ) -> None:
        integrations = Integrations(self)
        pending: dict[str, QueuedRemoteDeletion] = {}
        if selection.integrations and state.delete and state.delete.deletes_remote:
            pending, known = self.retry_deletions(selection, state, integrations)
            journal = next(iter(selection.integrations))

            def defer(deletion: RemoteDeletion) -> None:
                entry = known.setdefault(deletion.ref, QueuedRemoteDeletion(deletion))
                entry.add(journal, deletion)
                integrations.remember_deletion(journal, entry.deletion)
                pending[deletion.ref] = entry

            state.defer_delete = defer
        published: set[str] = set()
        try:
            with self.git.use_sync_plan(plan):
                verified = self.sync_selected(selection, expected, adapter, state, plan)
            self.restore_checkout(state.original)
            failed = [b for b in dict.fromkeys([*state.blocked, *state.broken]) if state.stacks.root(b) in leases]
            if failed:
                raise StackError(f"didn't push: couldn't update integration work on {', '.join(failed)}")
            integration_pushes = [
                IntegrationPush(name, target, remote_tip, verified[name])
                for name, (target, remote_tip) in leases.items()
            ]
            deletions = self.ready_remote_deletions(pending, state, adapter)
            with self.git.use_sync_plan(plan):
                self.push_branches(
                    state.pushable,
                    state.stacks,
                    adapter,
                    state.remote,
                    opening=state.prs,
                    rebuild_stack=rebuild_stack,
                    scope=selection.branches,
                    use_upstreams=True,
                    set_upstream=False,
                    no_verify=state.no_verify,
                    integration_pushes=integration_pushes,
                    deletions=deletions,
                    protection=protection,
                )
            if state.prs and isinstance(adapter, GitHubAdapter) and state.pushable:
                self.open_pull_requests(
                    state.pushable, state.stacks, adapter, state.remote, rebuild_stack=rebuild_stack, preflight=False
                )
            if not (state.blocked or state.broken) and len(deletions) == len(pending):
                integrations.clear_retired_sources(leases, state.stacks, state.scope)
                published = set(leases)
        finally:
            for entry in pending.values():
                deletion = entry.deletion
                if self.git.rev(f"refs/remotes/{deletion.upstream}") is None:
                    for journal in entry.journals:
                        integrations.forget_deletion(journal, deletion)
                else:
                    self.emit(events.RemoteBranchKept(deletion.upstream, deletion.remote, deletion.branch))
            self.record_retry_groups(
                integrations, {name: groups for name, groups in state.retry_groups.items() if name not in published}
            )

    def record_retry_groups(self, integrations: Integrations, retry_groups: dict[str, dict[str, str]]) -> None:
        """Record the groups that must still select integrations this sync
        didn't publish. Called while another error may be on its way out, so a
        failure here is a warning rather than an error that would replace it."""
        try:
            integrations.add_retry_groups(retry_groups)
        except StackError as error:
            for name, groups in retry_groups.items():
                for group in groups:
                    self.emit(events.RetryGroupNotRecorded(name, group, str(error)))

    def retry_deletions(
        self, selection: RefreshSelection, state: SyncState, integrations: Integrations
    ) -> tuple[dict[str, QueuedRemoteDeletion], dict[str, QueuedRemoteDeletion]]:
        """Retry only the exact remote tips a previous sync was authorized to delete."""
        known: dict[str, QueuedRemoteDeletion] = {}
        pending: dict[str, QueuedRemoteDeletion] = {}
        recorded: list[tuple[str, RemoteDeletion]] = []
        for journal, deletion in integrations.pending_deletions(integrations.names(), state.remote):
            known.setdefault(deletion.ref, QueuedRemoteDeletion(deletion)).add(journal, deletion)
            if journal in selection.integrations:
                recorded.append((journal, deletion))
        if not recorded:
            return pending, known
        defaults = self.git.push_default_branches(state.remote)
        if defaults is None:
            raise StackError(f"can't determine {state.remote}'s default branch; refusing queued deletions")
        for journal, deletion in recorded:
            current = self.git.rev(f"refs/remotes/{deletion.upstream}")
            protected = (deletion.remote, deletion.ref) in state.protected_deletes
            if current == deletion.tip and deletion.branch not in defaults and not protected:
                entry = known[deletion.ref]
                entry.add(journal, deletion)
                pending[deletion.ref] = entry
            elif current is None:
                for owner in known[deletion.ref].journals:
                    integrations.forget_deletion(owner, deletion)
            else:
                integrations.forget_deletion(journal, deletion)
                self.emit(events.RemoteBranchKept(deletion.upstream, deletion.remote, deletion.branch))
        return pending, known

    def ready_remote_deletions(
        self, pending: dict[str, QueuedRemoteDeletion], state: SyncState, adapter: GitAdapter
    ) -> list[RemoteDeletion]:
        """Keep a remote base until its surviving children can be published and retargeted."""
        ready: list[RemoteDeletion] = []
        pushable = set(state.pushable)
        unavailable = state.skipped | set(state.blocked)
        pending_refs = frozenset(pending)
        prs = adapter.pull_requests() if pending and isinstance(adapter, GitHubAdapter) else {}
        for entry in pending.values():
            deletion = entry.deletion
            children = deletion.children
            if children is None:
                # Older records can only be retried with all potential children on this remote selected.
                children = tuple(
                    (b, self.git.remote_branch_name(b, state.remote))
                    for b in state.stacks
                    if self.git.config_get(b, "remote") in (None, state.remote)
                )
            if any(
                not self.deletion_child_ready(child, deletion, state, unavailable, prs, pending_refs)
                for child in children
            ):
                continue
            ready.append(deletion)
            for branch, _ in children:
                if (
                    branch in state.stacks
                    and branch not in pushable
                    and self.git.has_branch_upstream(branch, state.remote)
                ):
                    # Even an unchanged child may need its open PR retargeted.
                    state.pushable.append(branch)
                    pushable.add(branch)
        return ready

    def deletion_child_ready(
        self,
        child: tuple[str, str | None],
        deletion: RemoteDeletion,
        state: SyncState,
        unavailable: set[str],
        prs: dict[str, PullRequest],
        pending_refs: frozenset[str],
    ) -> bool:
        branch, old_upstream = child
        if branch in state.confirmed_merged and state.confirmed_merged[branch] == old_upstream:
            return True
        current_upstream = (
            self.git.remote_branch_name(branch, state.remote)
            if self.git.has_branch_upstream(branch, state.remote)
            else None
        )
        if (
            old_upstream
            and (branch not in state.stacks or current_upstream != old_upstream)
            and self.git.rev(f"refs/remotes/{state.remote}/{old_upstream}") is not None
        ):
            return False
        if branch not in state.stacks:
            return True
        if branch not in state.scope or branch in unavailable:
            return False
        pr = prs.get(branch)
        if pr is None or pr.state is not GitHubState.OPEN or pr.base != deletion.branch:
            return True
        parent = self.git.remote_branch_name(state.stacks.parent(branch), state.remote)
        return (
            f"refs/heads/{parent}" not in pending_refs
            and self.git.rev(f"refs/remotes/{state.remote}/{parent}") is not None
        )

    def sync_selected(
        self,
        selection: RefreshSelection,
        expected: dict[str, str | None],
        adapter: GitAdapter,
        state: SyncState,
        plan: Plan,
    ) -> dict[str, dict[str, str | None]]:
        """Sync selected sources first, then refresh roots before touching their work branches."""
        sources, remaining = selection.ordered(state.stacks)
        preserve_source = self.source_retirement(
            selection,
            sources,
            state.stacks,
            state.remote,
            state.retry_groups,
            delete_local=bool(state.delete and state.delete.deletes_local),
        )
        self.classify(adapter, sources, state, plan)
        for branch in sources:
            self.sync_branch(branch, adapter, state, preserve_source)
        self.flush_restacks(state)
        if selection.integrations:
            self.restore_checkout(state.original)
        failed = dict.fromkeys([*state.blocked, *state.broken])
        if failed:
            raise StackError(f"couldn't update selected integration source stacks: {', '.join(failed)}")
        verified = self.refresh_integrations(selection, state.remote, expected, fetch=True)
        self.classify(adapter, remaining, state, plan)
        for branch in remaining:
            self.sync_branch(branch, adapter, state, preserve_source)
        self.flush_restacks(state)
        return verified

    def flush_restacks(self, state: SyncState) -> None:
        """Restack the branches sync_unmerged put off, parent before child, those that follow one another
        with one rebase (see restack_all), and note which of them now differ from their upstream and so
        need pushing, as sync_unmerged does for one it restacks itself."""
        branches, state.deferred = state.deferred, []
        if not branches:
            return
        wanted = set(branches)
        done: set[str] = set()
        for branch in branches:
            if branch in done:
                continue
            parent = state.stacks.parent(branch)
            if parent in state.skipped:
                self.emit(events.ParentSkipped(branch, parent))
                state.skipped.add(branch)
                if parent in state.blocked:
                    state.blocked.append(branch)
            elif chain := self.chain_to_restack(branch, wanted, state.stacks, state.latest):
                self.restack_chain(chain, state.stacks)
                done.update(chain)
                for name in chain:
                    self.note_if_unpushed(name, state)
            elif self.restack_one(branch, parent, state):
                self.note_if_unpushed(branch, state)

    def restack_one(self, branch: str, parent: str, state: SyncState) -> bool:
        """restack_branch for sync: a broken stack is reported, and a branch left alone because another
        worktree has it is noted as blocked. Whether it was restacked."""
        try:
            restacked = self.restack_branch(branch, parent, state.latest)
        except BrokenStackError as e:
            self.emit(events.BrokenBranch(branch, str(e)))
            state.broken.append(branch)
            restacked = False
        if not restacked:
            state.skipped.add(branch)
            # Restacking only fails without an error for another worktree.
            if self.git.other_worktree_of(branch) is not None:
                state.blocked.append(branch)
        return restacked

    def note_if_unpushed(self, branch: str, state: SyncState) -> None:
        """Note, for a branch sync has brought up to date, whether it now differs from its upstream, and
        so would be pushed, or only differs."""
        git = self.git
        upstream_tip = git.rev(f"{branch}@{{upstream}}")
        if upstream_tip and upstream_tip != git.rev(f"refs/heads/{branch}"):
            if state.push and git.remote_branch(branch) is not None:
                state.pushable.append(branch)
            else:
                state.unpushed.append(branch)

    def classify(self, adapter: GitAdapter, branches: Sequence[str], state: SyncState, plan: Plan) -> None:
        """Ask the adapter whether each of branches has landed in its parent, all together: the reads
        that take a git process each (merges, patch ids, changed files) are answered for every branch
        at once in the command Plan (see git_stack.evidence), where one branch at a time each would
        start its own. Each is judged against the commits it has now, not those its parent has
        by the time sync reaches it (restacked, or taken from its upstream), which don't change what
        landed. A branch whose parent gets untracked is asked again, against its new parent, by
        sync_branch.

        A branch whose check fails is left to sync_branch, which asks it again when it's its turn and
        raises what it raises then."""
        state.merge_states.update(
            self.merge_states(
                [(branch, state.stacks.parent(branch)) for branch in branches],
                lambda _: adapter,
                ignore_reverts=state.ignore_reverts,
                plan=plan,
            )
        )

    def moved_merge_states(
        self,
        branches: Iterable[str],
        stacks: Stacks,
        adapter: GitAdapter,
        branch_adapters: Mapping[str, GitAdapter] | None = None,
    ) -> dict[tuple[str, str], MergeState]:
        """For skip_merged, in a command without a plan of its own yet (docs/plan-port.md): the merge
        state of each of branches whose parent has moved, asked together (see classify_together); a
        command with a plan asks every branch's in it, with merge_states."""
        found = branch_adapters or {}
        return self.classify_together(
            [(branch, stacks.parent(branch), found.get(branch, adapter)) for branch in branches]
        )

    def classify_together(self, pairs: Sequence[tuple[str, str, GitAdapter]]) -> dict[tuple[str, str], MergeState]:
        """The merge state of each (branch, parent) pair whose parent has moved since the branch was based on
        it (the others have nothing to read), asked together (see merge_states)."""
        git = self.git
        adapters = {branch: adapter for branch, _, adapter in pairs}
        return self.merge_states(
            [
                (branch, parent)
                for branch, parent, _ in pairs
                if git.config_get(branch, BASE_KEY) != git.rev(f"refs/heads/{parent}")
            ],
            adapters.__getitem__,
        )

    def merge_states(
        self,
        pairs: Iterable[tuple[str, str]],
        adapter_of: Callable[[str], GitAdapter],
        *,
        ignore_reverts: Collection[str] = (),
        plan: Plan | None = None,
    ) -> dict[tuple[str, str], MergeState]:
        """The merge state of each (branch, parent) pair, as adapter_of(branch) says, ignoring the
        reverts of ignore_reverts' branches: the classification push, sync and clean each make,
        asked together (see ask_merge_states)."""
        return self.ask_merge_states(
            {
                (branch, parent): functools.partial(
                    adapter_of(branch).merge_state, branch, parent, ignore_revert=branch in ignore_reverts
                )
                for branch, parent in pairs
            },
            plan=plan,
        )

    def ask_merge_states(
        self, checks: dict[tuple[str, str], Callable[[], MergeState]], *, plan: Plan | None = None
    ) -> dict[tuple[str, str], MergeState]:
        """Run the merge-state checks of several (branch, parent) pairs together: the reads that take a git
        process each are answered for every branch at once, a round at a time (see git_stack.evidence). A
        pair whose check fails is left out, for its caller to ask when it's its turn and raise what it
        raises then."""
        if not checks or (plan is None and len(checks) < 2):
            return {}
        return ask(Evidence(self.git.plan), self.git, checks, plan=plan)

    def source_retirement(
        self,
        selection: RefreshSelection,
        branches: Sequence[str],
        stacks: Stacks,
        remote: str,
        retry_groups: dict[str, dict[str, str]],
        *,
        delete_local: bool,
    ) -> Callable[[str, bool], None]:
        """Capture merged sources and the selectors for their surviving stacks."""
        integrations = Integrations(self)
        # A selected, merged source may be deleted while syncing. Preserve the
        # live input and its upstream identity so exact landing proof is still required.
        selected_sources = set(branches)
        members_by_bottom: dict[str, list[str]] = {}
        groups_by_root: dict[str, set[str]] = {}
        for branch in selection.branches:
            bottom = stacks.bottom(branch)
            members_by_bottom.setdefault(bottom, []).append(branch)
            group = stacks.group(bottom)
            if group is not None and group in selection.selected_groups:
                groups_by_root.setdefault(stacks.root(bottom), set()).add(group)
        inputs: dict[str, list[tuple[str, Source]]] = {}
        for name, config in selection.integrations.items():
            for source in integrations.selected_sources(config, stacks):
                if source["name"] in selected_sources:
                    inputs.setdefault(source["name"], []).append((name, source))

        source_members = {branch: members_by_bottom[stacks.bottom(branch)] for branch in inputs}

        def preserve_source(branch: str, confirmed: bool) -> None:
            entries = inputs.get(branch, ())
            deleting_locally = delete_local and confirmed and self.git.other_worktree_of(branch) is None
            integrations.check_unselected_source_deletion(
                branch, remote, deleting_locally, (name for name, _ in entries)
            )
            if not entries:
                self.note_retry_group(selection, branch, stacks, remote, retry_groups)
                return
            tip = self.git.tip(branch)
            parent = stacks.parent(branch)
            bottom = stacks.bottom(branch)
            group = stacks.group(bottom)
            if parent not in stacks and not group and stacks.children(branch):
                # remove_merged gives the children a group named after their old parent.
                group = branch
            for name, source in entries:
                config = integrations.read(name)
                assert config is not None
                refresh_groups = groups_by_root.get(name, set()) | (
                    selection.selected_groups & {config.get("group", "")}
                )
                captured = integrations.source(branch, tip, source)
                integrations.check_source_deletion(
                    name, config["root"], captured, remote, deleting_locally and "group" not in config, recorded=source
                )
                config.setdefault("retired_sources", {})[branch] = RetiredSource(
                    source=captured,
                    parent=bottom if parent in stacks else None,
                    group=group,
                    members=source_members[branch],
                    integration_groups=sorted(refresh_groups),
                    refresh_remote=remote,
                )
                integrations.save(name, config)

        return preserve_source

    @staticmethod
    def note_retry_group(
        selection: RefreshSelection,
        branch: str,
        stacks: Stacks,
        remote: str,
        retry_groups: dict[str, dict[str, str]],
    ) -> None:
        """Note the selected group of branch's work on an integration: once that
        work is untracked, a retry of the group has nothing else that leads to
        the integration (see SyncState.retry_groups)."""
        bottom = stacks.bottom(branch)
        group, root = stacks.group(bottom), stacks.root(bottom)
        if group is not None and group in selection.selected_groups and root in selection.integrations:
            retry_groups.setdefault(root, {})[group] = remote

    def integration_leases(
        self, selection: RefreshSelection, remote: str, force: bool, roots: set[str]
    ) -> dict[str, tuple[str, str | None]]:
        """Pin the integration destinations before rebuilding their local refs."""
        git = self.git
        self.recover_first_pushes(selection.integrations, remote)
        self.ensure_remote_branches_ours(list(selection.integrations), remote)
        protected = {git.remote_branch_name(root, remote) for root in roots - selection.integrations.keys()}
        if selection.integrations and not force:
            defaults = git.protected_push_defaults(remote)
            if defaults is None:
                raise StackError(f"{remote}'s default branch isn't known; rerun `git stack sync --force`")
            protected.update(defaults)
        leases: dict[str, tuple[str, str | None]] = {}
        for name, config in selection.integrations.items():
            target = git.remote_branch_name(name, remote)
            if not force and target in protected:
                raise StackError(f"{name} targets a protected remote branch; rerun `git stack sync --force`")
            remote_tip = git.rev(f"refs/remotes/{remote}/{target}")
            known = self.pulled_tip(name)
            safe_tip = (
                remote_tip in (known, config["tip"])
                if known
                else (not remote_tip or git.is_ancestor(remote_tip, config["tip"]))
            )
            if remote_tip and not force and not safe_tip:
                raise StackError(
                    f"{remote}/{target} has unexpected commits; rerun `git stack sync --force` to replace it"
                )
            leases[name] = target, remote_tip
        return leases

    def recover_first_pushes(self, names: Iterable[str], remote: str) -> None:
        """Finish bookkeeping when the server accepted the exact planned publication."""
        integrations = Integrations(self)
        git = self.git
        for name in names:
            intent = integrations.first_push(name)
            if not intent:
                continue
            chosen_remote, target, tip = intent
            if chosen_remote != remote or git.rev(f"refs/remotes/{remote}/{target}") != tip:
                continue
            configured = git.config_get(name, "remote")
            if configured is None or (configured == remote and git.remote_branch_name(name, remote) == target):
                self.record_published_branches(integrations, remote, [(name, target, tip)])

    def move_off_deleted_parents(
        self,
        branches: Sequence[str],
        stacks: Stacks,
        adapter: GitAdapter,
        remote: str,
        selection: RefreshSelection | None = None,
        expected: dict[str, str | None] | None = None,
    ) -> bool:
        """Move each of branches stacked on a root that's gone, locally and on
        remote, onto the branch the root was merged into, if the adapter can
        tell (see GitAdapter.deleted_parent_merged_into), and say whether any
        moved.

        That's what a merged branch deleted outside git-stack (e.g. by
        `gh pr merge --delete-branch`) leaves: deleting it forgot it was
        tracked, so nothing local says where it went, but GitHub retargets the
        pull requests on it to the branch it was merged into. Each keeps its
        base, the deleted branch's commit it was built on, so restacking it
        replays only its own commits. The rest are left on the missing root,
        for sync and clean to say how to move them.
        """
        git = self.git
        moved = False
        for branch in branches:
            parent = stacks.parent(branch)
            if (
                parent in stacks
                or git.local_branch_exists(parent)
                or git.rev(f"refs/remotes/{remote}/{parent}") is not None
            ):
                continue
            new_parent = adapter.deleted_parent_merged_into(branch, parent)
            if new_parent is None:
                continue
            try:
                stacks.ensure_no_cycle(branch, new_parent)
            except StackError:
                continue
            stacks.reparent(branch, new_parent)
            self.check_recovered_integration(new_parent, stacks, remote, selection, expected)
            self.save(stacks)
            self.emit(events.MovedOffDeletedParent(branch, parent, new_parent))
            moved = True
        return moved

    def check_recovered_integration(
        self,
        parent: str,
        stacks: Stacks,
        remote: str,
        selection: RefreshSelection | None,
        expected: dict[str, str | None] | None,
    ) -> None:
        """Check a managed root found during recovery before saving the new parent."""
        root = stacks.root(parent)
        config = Integrations(self).read(root)
        if config is None:
            return
        self.validate_integrations(stacks)
        if selection is None or expected is None or root in selection.integrations:
            return
        if self.upstream_remotes([root]) - {remote}:
            raise StackError(f"recovered integration {root} tracks another remote; select its upstream remote")
        added = RefreshSelection([], {root: config})
        expected.update(self.preflight_integrations(added, stacks))
        selection.integrations.update(added.integrations)

    def sync_branch(
        self,
        branch: str,
        adapter: GitAdapter,
        state: SyncState,
        preserve_source: Callable[[str, bool], None] | None = None,
    ) -> None:
        """Untrack branch if it was merged, and otherwise bring it up to date (see
        sync_unmerged), unless its parent was skipped."""
        parent = state.stacks.parent(branch)
        if parent in state.skipped:
            self.flush_restacks(state)
            self.emit(events.ParentSkipped(branch, parent))
            state.skipped.add(branch)
            if parent in state.blocked:
                state.blocked.append(branch)
            return
        merge_state = None if parent in state.changed else state.merge_states.get((branch, parent))
        if merge_state is None:
            merge_state = adapter.merge_state(branch, parent, ignore_revert=branch in state.ignore_reverts)
        if merge_state is MergeState.MERGED:
            self.flush_restacks(state)
            self.sync_merged(branch, parent, adapter, state, preserve_source)
        elif merge_state is MergeState.MERGED_WITH_NEW_COMMITS:
            self.flush_restacks(state)
            # Restacking would replay the merged commits onto parent.
            self.emit(events.MergedWithNewCommits(branch, parent))
            state.skipped.add(branch)
        elif merge_state is MergeState.REVERTED:
            self.flush_restacks(state)
            self.emit(self.reverted(branch, state.stacks, adapter))
            state.skipped.add(branch)
        else:
            self.sync_unmerged(branch, parent, state)

    def sync_merged(
        self,
        branch: str,
        parent: str,
        adapter: GitAdapter,
        state: SyncState,
        preserve_source: Callable[[str, bool], None] | None,
    ) -> None:
        outside = [b for b in state.stacks.children(branch) if b not in state.scope]
        if outside:
            raise StackError(
                f"can't untrack {branch}: it has children outside the selected remote: {', '.join(outside)}"
            )
        confirmed = adapter.merge_confirmed(branch, parent)
        merged_upstream = (
            self.git.remote_branch_name(branch, state.remote)
            if confirmed and state.defer_delete is not None and self.git.has_branch_upstream(branch, state.remote)
            else None
        )
        if preserve_source is not None:
            preserve_source(branch, confirmed)
        if not self.untrack_merged(
            branch,
            state.stacks,
            state.delete,
            allow_different_upstream=True,
            confirmed=confirmed,
            no_verify=state.no_verify,
            defer=state.defer_delete,
            check_delete=state.check_delete,
            protected_refs=state.protected_deletes,
        ):
            state.skipped.add(branch)
            return
        if confirmed:
            state.confirmed_merged[branch] = merged_upstream
        if branch == state.original:
            state.original = self.current_checkout()

    def reverted(self, branch: str, stacks: Stacks, adapter: GitAdapter) -> events.Reverted:
        """The warning that branch, which stacks says is stacked on its parent,
        was merged and then reverted, with what unrevert needs to bring it back."""
        parent = stacks.parent(branch)
        children = tuple(stacks.children(branch))
        return events.Reverted(branch, parent, tuple(adapter.reverts(branch, parent)), children)

    def ensure_ignorable_reverts(self, ignore_reverts: Iterable[str], scope: Sequence[str], where: str) -> None:
        """Refuse a branch to ignore the reverts of (see sync) that isn't in
        scope, the branches the command will look at, since the command would
        never come across a revert of it. where says what scope is, for the
        error."""
        for branch in ignore_reverts:
            if branch not in scope:
                raise StackError(f"there's no revert of {branch} to ignore in {where}: it isn't one of their branches")

    def sync_unmerged(self, branch: str, parent: str, state: SyncState) -> None:
        """Take a rebase of branch from its upstream (see take_upstream_rebase),
        restack branch, which isn't merged, onto parent and pull in commits
        others pushed to it, then note whether it needs pushing."""
        git = self.git
        if branch in state.protected:
            raise StackError(
                f"{branch} tracks {state.remote}'s default branch, or a stack root's remote branch; "
                "rerun `git stack sync --force` to allow pushing to it"
            )
        if git.upstream_gone(branch):
            self.emit(events.UpstreamGone(branch, parent))
        # With nothing in its upstream to take or pull (it is where the branch is), what's left is the
        # restack, which a chain of such branches does with one rebase (flush_restacks).
        upstream_tip = git.rev(f"{branch}@{{upstream}}")
        if upstream_tip is None or upstream_tip == git.rev(f"refs/heads/{branch}"):
            state.deferred.append(branch)
            return
        self.flush_restacks(state)
        took = self.take_upstream_rebase(branch, parent, state.remote, allow_rewritten=state.rewritten_upstream)
        try:
            self.ensure_upstream_not_rewritten(branch, parent, state.remote, state.rewritten_upstream, state.command)
        except UnseenUpstreamMerges as error:
            if (base := self.upstream_merge_fast_forward_base(branch, parent, upstream_tip)) is None:
                raise
            self.ensure_pull_tracked_upstream(branch, error.commits, state.pull_tracked_upstream, state.command)
            if not self.fast_forward_upstream(branch, upstream_tip, base):
                state.skipped.add(branch)
                state.blocked.append(branch)
                return
            took = True
        if not self.restack_one(branch, parent, state):
            return
        restacked_tip = git.rev(f"refs/heads/{branch}")
        pulled = self.pull_upstream(branch, parent, state.remote, state.pull_tracked_upstream, state.command)
        if took or git.rev(f"refs/heads/{branch}") != restacked_tip:
            state.changed.add(branch)
        if not pulled:
            state.blocked.append(branch)
            return
        self.note_if_unpushed(branch, state)

    def clean(
        self,
        remote: str | None = None,
        delete: Delete | None = None,
        ignore_reverts: Sequence[str] = (),
        allow_shared: bool = False,
        no_verify: bool = False,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
        *,
        prs: bool = False,
    ) -> list[BranchInfo]:
        """Fetch and untrack merged branches in every stack, deleting what delete
        says, without restacking anything. ignore_reverts is as for sync; no_verify
        skips the pre-push hook when deleting remote branches.
        Returns every stack, as info() lists them."""
        with self.git.snapshot(), self.exclusive(), self.writing_checks():
            # With its plan executed once (see git_stack.handoff).
            return self.git.run_command(
                lambda plan: self.clean_on_plan(
                    plan, remote, delete, ignore_reverts, allow_shared, no_verify, protection, prs
                )
            )

    def clean_on_plan(
        self,
        plan: Plan,
        remote: str | None,
        delete: Delete | None,
        ignore_reverts: Sequence[str],
        allow_shared: bool,
        no_verify: bool,
        protection: PRProtection,
        prs: bool,
    ) -> list[BranchInfo]:
        self.ensure_no_operation_in_progress()
        self.settle_all()
        stacks = self.stacks()
        remote = remote or self.default_remote(stacks, stacks)
        if delete is not None:
            self.ensure_owned(stacks, stacks, allow_shared, "clean")
        self.ensure_clean_worktree_for_clean(stacks, delete)
        self.ensure_ignorable_reverts(ignore_reverts, list(stacks), "any stack")
        # Where to leave the user afterwards: their branch (or the commit they had
        # detached at), or wherever deleting their branch left them.
        original = self.current_checkout()
        adapter = self.checked_adapter(remote, plan=plan)
        self.fetch(remote, plan=plan)
        if self.move_off_deleted_parents(list(stacks), stacks, adapter, remote):
            # The current branch may be the root a branch moved onto. The move
            # is saved already, which is right whether or not this refuses.
            self.ensure_clean_worktree_for_clean(stacks, delete)
        self.fast_forward_trunks(stacks.roots(), plan=plan)
        order = stacks.in_order()
        original = self.clean_branches(
            plan, stacks, adapter, remote, delete, ignore_reverts, no_verify, protection, original
        )
        self.restore_checkout(original)
        return self.stack_infos(order, adapter, show_prs=prs, plan=plan)

    def clean_branches(
        self,
        plan: Plan,
        stacks: Stacks,
        adapter: GitAdapter,
        remote: str,
        delete: Delete | None,
        ignore_reverts: Sequence[str],
        no_verify: bool,
        protection: PRProtection,
        original: str,
    ) -> str:
        git = self.git
        protected_deletes = self.integration_deletion_refs(delete, stacks.roots(), remote)
        integrations = Integrations(self)
        known = self.clean_merge_states(plan, stacks, adapter, ignore_reverts)
        pending: dict[CleanBranch, MergedRemoval] = {}

        def flush() -> None:
            batch = pending.copy()
            pending.clear()
            self.clean_remove_leaves(stacks, batch, no_verify=no_verify)

        try:
            for branch in stacks.in_order():
                upstream = git.config_get(branch, "remote")
                independent = (
                    branch != original
                    and not stacks.children(branch)
                    and (upstream is None or git.tracks_same_name(branch, upstream))
                )
                if not independent:
                    flush()
                parent = stacks.parent(branch)
                checked = self.clean_branch(branch, parent)
                state = self.clean_merge_state(known, adapter, checked, branch in ignore_reverts)
                if state is MergeState.NOT_MERGED:
                    continue
                if state is not MergeState.MERGED:
                    flush()
                    self.report_clean_skip(branch, parent, state, stacks, adapter)
                    continue
                removal = self.prepare_clean_removal(
                    branch, stacks, adapter, integrations, remote, delete, protection, protected_deletes
                )
                deletion = removal.remote_deletion
                if independent and (removal.delete_local or deletion is not None):
                    pending[checked] = removal
                    continue
                flush()
                if deletion is None or self.delete_upstream(branch, deletion, no_verify):
                    self.ensure_clean_branch_unchanged(checked)
                    self.finish_merged_removal(branch, stacks, removal)
                    if branch == original:
                        original = self.current_checkout()
        except StackError:
            flush()
            raise
        flush()
        return original

    def report_clean_skip(
        self, branch: str, parent: str, state: MergeState | None, stacks: Stacks, adapter: GitAdapter
    ) -> None:
        if state is None:
            self.emit(events.ParentMissing(branch, parent, self.git.config_get(branch, BASE_KEY)))
        elif state is MergeState.MERGED_WITH_NEW_COMMITS:
            self.emit(events.MergedWithNewCommits(branch, parent))
        elif state is MergeState.REVERTED:
            self.emit(self.reverted(branch, stacks, adapter))

    def prepare_clean_removal(
        self,
        branch: str,
        stacks: Stacks,
        adapter: GitAdapter,
        integrations: Integrations,
        remote: str,
        delete: Delete | None,
        protection: PRProtection,
        protected: frozenset[tuple[str, str]],
        *,
        dry_run: bool = False,
    ) -> MergedRemoval:
        confirmed = adapter.merge_confirmed(branch, stacks.parent(branch))
        local = confirmed and delete is not None and delete.deletes_local and self.git.other_worktree_of(branch) is None
        integrations.check_unselected_source_deletion(branch, remote, local, dry_run=dry_run)
        removal = self.prepare_merged_removal(branch, stacks, delete, confirmed, protected)
        if removal.remote_deletion is not None:
            self.protect_deletion(removal.remote_deletion, adapter, protection, remote)
        return removal

    def clean_merge_states(
        self, plan: Plan, stacks: Stacks, adapter: GitAdapter, ignore_reverts: Sequence[str]
    ) -> dict[CleanBranch, MergeState]:
        """Check the original parents and upstream tips together before changing them."""
        checked = [
            clean
            for clean in (self.clean_branch(branch, stacks.parent(branch)) for branch in stacks)
            if clean.parent_tip
        ]
        states = self.merge_states(
            [(clean.name, clean.parent) for clean in checked],
            lambda _: adapter,
            ignore_reverts=ignore_reverts,
            plan=plan,
        )
        return {clean: states[clean.name, clean.parent] for clean in checked if (clean.name, clean.parent) in states}

    def clean_branch(self, branch: str, parent: str) -> CleanBranch:
        git = self.git
        return CleanBranch(
            branch,
            parent,
            git.rev(f"refs/heads/{branch}"),
            git.rev(f"refs/heads/{parent}"),
            git.rev(f"{branch}@{{upstream}}"),
        )

    @staticmethod
    def clean_merge_state(
        known: dict[CleanBranch, MergeState], adapter: GitAdapter, checked: CleanBranch, ignore_revert: bool
    ) -> MergeState | None:
        if checked.parent_tip is None:
            return None
        # Earlier removals can change the parent or one of the refs we checked.
        state = known.get(checked)
        return (
            state
            if state is not None
            else adapter.merge_state(checked.name, checked.parent, ignore_revert=ignore_revert)
        )

    def ensure_clean_branch_unchanged(self, checked: CleanBranch) -> None:
        # The push can run hooks and other Git processes don't take our lock.
        # Its upstream may now be gone, so verify only the local refs here.
        if (
            self.git.rev(f"refs/heads/{checked.name}") != checked.tip
            or self.git.rev(f"refs/heads/{checked.parent}") != checked.parent_tip
        ):
            raise StackError(
                f"{checked.name} changed during clean, or its parent moved. Rerun clean to check it again."
            )

    def clean_remove_leaves(self, stacks: Stacks, batch: dict[CleanBranch, MergedRemoval], *, no_verify: bool) -> None:
        """Run independent deletes together and untrack only their confirmed results."""
        if not batch:
            return
        leases: dict[str, dict[str, str]] = defaultdict(dict)
        for removal in batch.values():
            if (deletion := removal.remote_deletion) is not None:
                leases[deletion.remote][deletion.ref] = deletion.tip
        pushed = {
            remote: self.git.delete_remote_branches(remote, updates, no_verify=no_verify)
            for remote, updates in leases.items()
        }
        if not pushed:
            self.git.forget_snapshot()
        accepted, changed = self.confirm_clean_removals(batch, pushed)
        local = {
            branch
            for branch, removal in accepted.items()
            if removal.delete_local and self.git.other_worktree_of(branch) is None
        }
        deleted, error = self.git.delete_branches(tuple(branch for branch in accepted if branch in local))
        for branch, removal in accepted.items():
            if branch not in local or branch in deleted:
                self.finish_merged_removal(branch, stacks, removal, deleted_tip=deleted.get(branch))
        if error is not None:
            raise error
        if changed:
            raise StackError("\n".join(map(str, changed)))

    def confirm_clean_removals(
        self,
        batch: dict[CleanBranch, MergedRemoval],
        pushed: dict[str, set[str]],
    ) -> tuple[dict[str, MergedRemoval], list[StackError]]:
        """Keep successful remote deletions and check the corresponding local refs again."""
        accepted: dict[str, MergedRemoval] = {}
        changed: list[StackError] = []
        for checked, removal in batch.items():
            branch = checked.name
            if (deletion := removal.remote_deletion) is not None:
                if deletion.ref not in pushed[deletion.remote]:
                    self.emit(events.RemoteBranchDeleteFailed(branch, deletion.upstream))
                    continue
                self.emit(events.RemoteBranchDeleted(deletion.upstream))
            try:
                self.ensure_clean_branch_unchanged(checked)
            except StackError as error:
                changed.append(error)
                continue
            accepted[branch] = removal
        return accepted, changed

    def preview_clean(
        self,
        remote: str | None,
        delete: Delete | None,
        ignore_reverts: Sequence[str],
        allow_shared: bool,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
    ) -> CleanPreview:
        """Preview trunk moves and removals from refs already in the repository."""
        git = self.git
        with git.snapshot(), self.read_only_checks():
            # With its plan executed once (see git_stack.handoff).
            def preview_on(plan: Plan) -> CleanPreview:
                nonlocal remote
                self.ensure_no_operation_in_progress()
                stacks = self.stacks()
                remote = remote or self.default_remote(stacks, stacks)
                if delete is not None:
                    self.ensure_owned(stacks, stacks, allow_shared, "clean")
                self.ensure_clean_worktree_for_clean(stacks, delete)
                self.ensure_ignorable_reverts(ignore_reverts, list(stacks), "any stack")
                roots = stacks.roots()
                trunks = {
                    root: upstream
                    for root in roots
                    if (upstream := self.trunk_upstream(root)) is not None and self.fast_forward_target(root, upstream)
                }
                summary = "\n".join(
                    [
                        "Preview uses current local and remote-tracking refs. A fetch can change the result.",
                        *(f"Would fast-forward {root} to {upstream.name}" for root, upstream in trunks.items()),
                    ]
                )
                reason = self.clean_preview_stop_reason(roots)
                actions: list[CleanAction] = []
                if reason is None and stacks:
                    self.emit(events.CheckingCleanPreview())
                    adapter = make_adapter(self, remote, fetch=False)
                    if isinstance(adapter, GitHubAdapter):
                        adapter.command_plan = plan
                    self.ensure_adapter_available(adapter)
                    with git.preview_branch_tips({root: upstream.new for root, upstream in trunks.items()}):
                        actions, reason = self.preview_clean_removals(
                            plan, stacks, adapter, remote, delete, ignore_reverts, protection
                        )
                if reason is not None:
                    return CleanPreview(summary, [], f"Clean cannot preview removals because {reason}.")
                return CleanPreview(summary, actions)

            return git.run_command(preview_on)

    def clean_preview_stop_reason(self, roots: Sequence[str]) -> str | None:
        if self.settle_waiting():
            return "pending stack recovery can change the branches"
        if any(not self.git.local_branch_exists(root) for root in roots):
            return "a stack root is missing and may be recovered"
        return None

    def preview_clean_removals(
        self,
        plan: Plan,
        stacks: Stacks,
        adapter: GitAdapter,
        remote: str,
        delete: Delete | None,
        ignore_reverts: Sequence[str],
        protection: PRProtection,
    ) -> tuple[list[CleanAction], str | None]:
        git = self.git
        protected = self.integration_deletion_refs(delete, stacks.roots(), remote)
        integrations = Integrations(self)
        known = self.clean_merge_states(plan, stacks, adapter, ignore_reverts)
        actions: list[CleanAction] = []
        deleted_upstreams: set[tuple[str, str]] = set()
        for branch in stacks.in_order():
            parent = stacks.parent(branch)
            upstream = git.remote_branch(branch)
            if upstream is not None and upstream[:2] in deleted_upstreams:
                return [], "an earlier deletion would change another branch's upstream"
            if (
                self.clean_merge_state(known, adapter, self.clean_branch(branch, parent), branch in ignore_reverts)
                is not MergeState.MERGED
            ):
                continue
            removal = self.prepare_clean_removal(
                branch, stacks, adapter, integrations, remote, delete, protection, protected, dry_run=True
            )
            local = removal.delete_local and git.other_worktree_of(branch) is None
            deletion = removal.remote_deletion
            if deletion is not None:
                deleted_upstreams.add((deletion.remote, deletion.ref))
            stacks.remove_merged(branch)
            actions.append(CleanAction(branch, parent, local, deletion.upstream if deletion is not None else None))
        return actions, None

    def ensure_clean_worktree_for_clean(self, stacks: Stacks, delete: Delete | None) -> None:
        """Refuse uncommitted changes that clean could get in the way of: only
        fast-forwarding the current branch, if it's a stack's root, or deleting
        it (and so switching away) touches the worktree, and either could fail
        partway."""
        current = self.git.current_branch()
        if current in stacks.roots() or (delete is not None and delete.deletes_local and current in stacks):
            self.ensure_clean_worktree()

    def select_push_remote(
        self, selected: list[str], stacks: Stacks, remote: str, only_remote: bool
    ) -> tuple[list[str], str]:
        stack = [
            branch for branch in selected if not only_remote or self.git.config_get(branch, "remote") in (None, remote)
        ]
        if not stack:
            raise StackError(f"none of the selected branches can be pushed to {remote}")
        remotes = self.upstream_remotes(stack)
        if len(remotes) > 1:
            raise StackError("can't push branches on multiple remotes atomically; select one with --remote")
        roots = {stacks.root(branch) for branch in stack}
        return stack, remote if only_remote else self.stack_remote(remotes, self.upstream_remotes(roots))

    @snapshot
    def preview_push(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        *,
        remote: str = DEFAULT_REMOTE,
        only_remote: bool = False,
        force: bool = False,
        allow_shared: bool = False,
    ) -> PushPreview:
        """Preview the remote branch changes of a push without applying them."""

        # The command's reads, with its plan executed once, and its dry runs plans of their own (see
        # git_stack.handoff).
        def preview_on(plan: Plan) -> PushPreview:
            self.ensure_no_operation_in_progress()
            stacks = self.stacks()
            selected = self.selected_stacks(branches, groups, stacks, "push")
            self.ensure_owned(selected, stacks, allow_shared, "push")
            stack, push_remote = self.select_push_remote(selected, stacks, remote, only_remote)
            roots = {stacks.root(branch) for branch in stack}
            if any(Integrations(self).read(root) is not None for root in roots):
                raise StackError(
                    "can't preview this push: publishing an integration requires rebuilding and restacking it"
                )
            adapter = self.checked_push_adapter(
                push_remote, stack, RefreshSelection(stack, {}), roots, force, plan=plan, preview=True
            )
            candidates = self.skip_merged(stack, stacks, adapter, self.moved_merge_states(stack, stacks, adapter))
            if not candidates:
                return PushPreview(push_remote, [], 0)
            self.ensure_remote_branches_ours(candidates, push_remote)
            tips = {branch: self.git.tip(branch) for branch in candidates}
            if not force:
                for branch in candidates:
                    target = self.upstream_rebase_target(branch, stacks.parent(branch), push_remote)
                    if target is not None and self.git.other_worktree_of(branch) is None:
                        tips[branch] = target[1]
            leases, refspecs = self.push_refspecs(candidates, stacks, push_remote, force, True, tips)
            report = self.git.preview_push(plan, push_remote, leases, refspecs)
            if report.returncode:
                rejected = [
                    f"{ref.target.removeprefix('refs/heads/')}: {ref.summary}"
                    for destination in report.destinations
                    for ref in destination.refs
                    if ref.status is PushStatus.REJECTED
                ]
                detail = "\n".join(rejected) or (report.stderr or "").strip() or "Git did not report the ref outcomes"
                raise StackError(f"push preview failed: {detail}")
            actions = {
                PushStatus.CREATED: "create",
                PushStatus.FAST_FORWARD: "update",
                PushStatus.FORCED: "force-update",
            }
            targets = {spec.partition(":")[2] for spec in refspecs}
            updates = [
                PushPreviewRef(ref.target.removeprefix("refs/heads/"), actions[ref.status], index)
                for index, destination in enumerate(report.destinations, start=1)
                for ref in destination.refs
                if ref.target in targets and ref.status in actions
            ]
            return PushPreview(push_remote, updates, len(report.destinations))

        return self.git.run_command(preview_on)

    @exclusive
    def push(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        remote: str = DEFAULT_REMOTE,
        force: bool = False,
        prs: bool = False,
        allow_shared: bool = False,
        rebuild_stack: bool = False,
        only_remote: bool = False,
        no_verify: bool = False,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
        close_orphaned_prs: bool = False,
        *,
        override: bool = False,
        all_prs: bool = False,
    ) -> PushResult:
        """Force-push (with lease) every unmerged branch in the current stack, or
        in the stacks of the branches that branches and groups name (see named), then let
        the adapter update their pull requests. Returns the pushed branches,
        which is empty if every branch looks merged, and the stacks. With prs,
        then opens their pull requests as prs does; without the GitHub adapter,
        it pushes anyway, and the result's error says it opened none.

        If the selected work uses an integration, rebuild it and restack that
        work before pushing both together. Unless force is set, a branch whose
        remote branch has its commits rebased (see take_upstream_rebase) is moved
        there first. Refuses if a remote branch has commits the local one doesn't,
        unless force is set. Either way, the push fails if a remote branch changed
        since it was last fetched. Override gives consent for protected pull
        request updates while retaining the remote history and destination checks.
        """

        # The command's work, with its plan executed once (see git_stack.handoff).
        def push_on(plan: Plan) -> PushResult:
            nonlocal branches, protection
            start = self.git.run_step(
                self.push_start(branches, groups, remote, only_remote, allow_shared, prs, all_prs)
            )
            stacks, stack, push_remote, selection = start.stacks, start.stack, start.remote, start.selection
            lookup_branches, roots = start.lookup_branches, {stacks.root(branch) for branch in stack}
            self.new_pr_scope = start.pr_scope
            adapter = self.checked_push_adapter(push_remote, lookup_branches, selection, roots, force, plan=plan)
            self.configure_orphan_closures(adapter, close_orphaned_prs, rebuild_stack)
            protection = replace(protection, override_flag="--override", merge_ready_only=True)
            protection = self.configure_pr_protection(adapter, protection, force or override)
            github = adapter if prs and isinstance(adapter, GitHubAdapter) else None
            branches, integration_pushes = self.prepare_push(selection, stacks, adapter, push_remote, force)
            pushed = self.push_branches(
                branches,
                stacks,
                adapter,
                push_remote,
                force,
                opening=github is not None,
                rebuild_stack=rebuild_stack,
                use_upstreams=True,
                no_verify=no_verify,
                protection=protection,
                integration_pushes=integration_pushes,
            )
            steps = (
                self.open_pull_requests(
                    pushed, stacks, github, push_remote, rebuild_stack=rebuild_stack, preflight=False
                )
                if github and pushed
                else None
            )
            error = None
            if prs and github is None and pushed:
                error = f"pushed, but didn't open or update any pull requests: {not_github(push_remote)}"
            shown = (
                self.branch_infos(stacks.restricted(stack), adapter, show_prs=prs, plan=plan)
                if only_remote
                else self.stack_infos(stack, adapter, show_prs=prs, plan=plan)
            )
            return PushResult([*(push.name for push in integration_pushes), *pushed], shown, steps, error)

        return self.git.run_command(push_on)

    def push_start(
        self,
        branches: Sequence[str],
        groups: Sequence[str],
        remote: str,
        only_remote: bool,
        allow_shared: bool,
        prs: bool,
        all_prs: bool,
    ) -> Node[PushStart]:
        """Push's first step: the checks and reads before anything else, in one round, and a restack
        or pull finished by hand recorded (see settle) before the selection is read again."""

        def settled() -> tuple[str, DeferredWrites]:
            self.ensure_no_operation_in_progress()
            stacks = self.stacks()
            selected = self.selected_stacks(branches, groups, stacks, "push")
            self.ensure_owned(selected, stacks, allow_shared, "push")
            stack, push_remote = self.select_push_remote(selected, stacks, remote, only_remote)
            with self.git.deferring_writes() as writes:
                if only_remote:
                    for branch in stack:
                        self.settle(branch)
                else:
                    self.settle_all()
            return push_remote, writes

        def write(decision: tuple[str, DeferredWrites]) -> list[Node[None]]:
            return decision[1].nodes(self.git)

        def start() -> PushStart:
            push_remote, _ = decided.get()
            stacks = self.stacks()
            selected = self.selected_stacks(branches, groups, stacks, "push")
            self.ensure_owned(selected, stacks, allow_shared, "push")
            stack = [b for b in selected if not only_remote or self.git.config_get(b, "remote") in (None, remote)]
            remotes = self.upstream_remotes(stack)
            if not stack or len(remotes) > 1 or (remotes and push_remote not in remotes):
                raise StackError("the selected upstreams changed while settling; retry the push")
            lookup_branches = dict.fromkeys(stack)
            if prs:
                # PR descriptions show the full group, even if push selected one stack.
                branches_for_sections: dict[str, None] = {}
                for branch in stack:
                    if branch not in branches_for_sections:
                        branches_for_sections.update(dict.fromkeys(stacks.stack_of(branch)))
                lookup_branches.update(branches_for_sections)
            roots = {stacks.root(branch) for branch in stack}
            integrations = Integrations(self)
            return PushStart(
                stacks,
                stack,
                push_remote,
                RefreshSelection(
                    stack, {root: config for root in sorted(roots) if (config := integrations.read(root)) is not None}
                ),
                list(lookup_branches),
                # Every branch is pushed; with prs, pull requests open as `prs` does (see pull_request_scope).
                self.pull_request_scope(selected, branches, groups, stacks, everything=all_prs) if prs else None,
            )

        decided = stage(self.git, settled)
        return stage(self.git, start, Map(write, decided, adds_writes=True))

    def checked_push_adapter(
        self,
        remote: str,
        lookup_branches: Iterable[str],
        selection: RefreshSelection,
        roots: set[str],
        force: bool,
        *,
        plan: Plan | None = None,
        preview: bool = False,
    ) -> GitAdapter:
        """Validate discovery, destination and the checkout before preparing a push."""
        adapter = make_adapter(self, remote, fetch=True, lookup_branches=lookup_branches)
        if isinstance(adapter, GitHubAdapter):
            adapter.command_plan = plan
            adapter.fetch_dry_run = preview
        self.ensure_adapter_available(adapter)
        known_default = adapter.default_branch_for_push() if not force and isinstance(adapter, GitHubAdapter) else None
        self.git.run_step(
            self.destination_check(
                selection.branches, roots, remote, force, "push", known_default=known_default, check_default=not preview
            )
        )
        # After the destination checks, whose errors come first. It reads the
        # checkout, which GitHub discovery leaves alone; it could overlap with
        # it as nodes of the command's plan (docs/plan-port.md, "One plan,
        # passed in"), not in a thread of git-stack's own.
        if selection.integrations:
            self.ensure_clean_worktree()
        return adapter

    def prepare_push(
        self, selection: RefreshSelection, stacks: Stacks, adapter: GitAdapter, remote: str, force: bool
    ) -> tuple[list[str], list[IntegrationPush]]:
        """Prepare selected work and any generated bases for a single push."""
        if not selection.integrations:
            return self.take_branches_for_push(selection.branches, stacks, adapter, remote, force), []
        expected = self.preflight_integrations(selection, stacks)
        self.preflight_integration_worktrees(selection, expected)
        roots = {stacks.root(branch) for branch in selection.branches}
        protected = roots | {config["root"] for config in selection.integrations.values()}
        self.ensure_sync_destination(selection.branches, protected, remote, force, "push")
        self.fetch_missing_integration_upstreams(selection.integrations, remote)
        leases = self.integration_leases(selection, remote, force, protected)
        sources, remaining = selection.ordered(stacks)
        source_branches = self.take_branches_for_push(sources, stacks, adapter, remote, force)
        verified = self.refresh_integrations(selection, remote, expected, fetch=False)
        work_branches = self.take_branches_for_push(remaining, stacks, adapter, remote, force)
        integrated_work = [b for b in work_branches if stacks.root(b) in selection.integrations]
        self.restack_work_for_push(integrated_work, stacks)
        return [*source_branches, *work_branches], [
            IntegrationPush(name, target, tip, verified[name]) for name, (target, tip) in leases.items()
        ]

    def take_branches_for_push(
        self, branches: list[str], stacks: Stacks, adapter: GitAdapter, remote: str, force: bool
    ) -> list[str]:
        remaining, checks = self.git.run_step(self.push_classification(branches, stacks, adapter, remote, force))
        if checks is not None:
            for branch in remaining:
                self.take_upstream_rebase(branch, stacks.parent(branch), remote, checks=checks)
        return remaining

    def push_classification(
        self, branches: list[str], stacks: Stacks, adapter: GitAdapter, remote: str, force: bool
    ) -> Node[tuple[list[str], UpstreamRebaseChecks | None]]:
        """skip_merged as a step of the command's plan: every branch's merge state asked together, and
        unless force, the reads that decide whether a branch's upstream is its commits rebased (see
        take_upstream_rebase). The Map after it reports what was skipped and drops it from stacks."""

        def classify() -> PushClassification:
            pairs = [(branch, stacks.parent(branch)) for branch in branches]
            known = self.merge_states_together(pairs, adapter)
            decided = stacks.copy()
            with self.holding_events() as held:
                try:
                    remaining = self.skip_merged(branches, decided, adapter, known)
                except StackError as error:
                    return PushClassification([], None, held, [], error)
            dropped = [branch for branch in branches if branch in stacks and branch not in decided]
            checks = None if force else self.upstream_rebase_checks(remaining, decided, remote)
            return PushClassification(remaining, checks, held, dropped, None)

        def act(found: PushClassification) -> tuple[list[str], UpstreamRebaseChecks | None]:
            for event in found.events:
                self.emit(event)
            if found.error is not None:
                raise found.error
            for branch in found.dropped:
                stacks.drop(branch)
            return found.remaining, found.checks

        return Map(act, stage(self.git, classify))

    def merge_states_together(
        self, pairs: Sequence[tuple[str, str]], adapter: GitAdapter
    ) -> dict[tuple[str, str], MergeState]:
        """In a step (see evidence.stage), the merge state of each (branch, parent) pair, their reads
        asked together, a round at a time: a pair whose check fails is left out, for skip_merged to
        ask when it's its turn and raise what it raises then (as ask_merge_states does)."""
        return asked_together(
            {(branch, parent): functools.partial(adapter.merge_state, branch, parent) for branch, parent in pairs},
            errors=(StackError,),
        )

    def restack_work_for_push(self, branches: list[str], stacks: Stacks) -> None:
        """Ensure every selected work branch includes its newly generated base."""
        if blocked := self.restack_all(branches, stacks):
            raise StackError(f"couldn't restack {', '.join(blocked)}; nothing was pushed")
        git = self.git
        for branch in branches:
            root = stacks.root(branch)
            if not git.is_ancestor(git.tip(root), git.tip(branch)):
                raise StackError(f"{branch} isn't based on the latest {root}; restack its full stack before pushing")

    def fetch_missing_integration_upstreams(self, names: Iterable[str], remote: str) -> None:
        """Restore missing tracking refs for published integrations without fetching work branches."""
        git = self.git
        targets = [git.remote_branch_name(name, remote) for name in names if git.config_get(name, "remote") == remote]
        missing = {f"refs/heads/{target}": f"refs/remotes/{remote}/{target}" for target in targets}
        missing = {ref: tracking for ref, tracking in missing.items() if git.rev(tracking) is None}
        if missing:
            found = git.remote_heads(remote, missing)
            if found:
                git.fetch_into(remote, {ref: missing[ref] for ref in found})

    def push_refspecs(
        self,
        branches: list[str],
        stacks: Stacks,
        remote: str,
        force: bool,
        use_upstreams: bool,
        work_tips: dict[str, str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Validate destinations and pin leases to the remote tips we checked."""
        git = self.git
        leases: list[str] = []
        refspecs: list[str] = []
        destinations: set[str] = set()
        targets = {b: git.remote_branch_name(b, remote) if use_upstreams else b for b in branches}
        tips = git.revs(f"refs/remotes/{remote}/{target}" for target in targets.values())
        remote_tips = {b: tips[f"refs/remotes/{remote}/{target}"] for b, target in targets.items()}
        sources = {b: work_tips[b] if work_tips is not None else f"refs/heads/{b}" for b in branches}
        if not force:
            # unpulled_commits resolves the pulled tip of each branch it's asked about: ask them together.
            git.revs(
                pulled
                for b, tip in remote_tips.items()
                if tip and tip != sources[b] and (pulled := self.pulled_tip(b)) is not None
            )
        for b in branches:
            target = targets[b]
            if target in destinations:
                raise StackError(f"multiple local branches track {remote}/{target}; refusing to push")
            destinations.add(target)
            remote_tip = remote_tips[b]
            if use_upstreams and git.config_get(b, "remote") == remote and remote_tip is None:
                raise StackError(f"{b}'s upstream {remote}/{target} is unavailable; refusing to push")
            source = sources[b]
            if (
                remote_tip
                and source != remote_tip
                and not force
                and self.unpulled_commits(b, stacks.parent(b), remote_tip)
            ):
                raise StackError(
                    f"{remote}/{target} has commits that {b} doesn't; run `git stack sync` "
                    f"to pull them in first, or push with --force to drop them"
                )
            leases.append(f"--force-with-lease=refs/heads/{target}:{remote_tip or ''}")
            refspecs.append(f"{source}:refs/heads/{target}" if use_upstreams else b)
        return leases, refspecs

    def push_branches(
        self,
        branches: list[str],
        stacks: Stacks,
        adapter: GitAdapter,
        remote: str,
        force: bool = False,
        opening: bool = False,
        rebuild_stack: bool = False,
        scope: list[str] | None = None,
        use_upstreams: bool = False,
        set_upstream: bool = True,
        no_verify: bool = False,
        integration_pushes: Sequence[IntegrationPush] = (),
        deletions: list[RemoteDeletion] | None = None,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
    ) -> list[str]:
        """Force-push (with lease) branches, which must be unmerged, in one atomic
        push, then let the adapter update their pull requests (see
        GitAdapter.after_push for opening). Returns branches.

        Checks and fails as push does.
        """
        git = self.git
        if not branches and not integration_pushes and not deletions:
            return []
        if integration_pushes:
            self.recover_first_pushes(branches, remote)
        self.ensure_remote_branches_ours(branches, remote)

        # Force-pushing is only safe if we've seen everything on the remote branch.
        # Refuse if we know of commits we haven't pulled (unless told to drop
        # them), and pin each lease to the remote-tracking ref we checked, so a
        # push that raced with someone else's fails instead of overwriting it.
        work_tips = {branch: git.tip(branch) for branch in branches}
        pinned = work_tips if integration_pushes else None
        leases, refspecs = self.push_refspecs(branches, stacks, remote, force, use_upstreams, pinned)
        self.add_integration_refspecs(integration_pushes, deletions or (), leases, refspecs, remote)
        integrations = Integrations(self)
        for integration in integration_pushes:
            integrations.verify(integration.refs)
        push_urls = git.push_urls(remote)
        multiple_destinations = len(push_urls) > 1
        self.retarget_before_push(
            branches,
            stacks,
            adapter,
            remote,
            leases,
            refspecs,
            rebuild_stack,
            scope,
            opening,
            push_urls,
            protection,
            integration=bool(integration_pushes),
        )
        # Publish the entire selection in one Git push, regardless of stack
        # depth. Git checks every lease and applies the refs atomically at each
        # destination. PR changes are separate and reported if the push fails.
        try:
            for integration in integration_pushes:
                integrations.verify(integration.refs)
            self.remember_atomic_push(integrations, integration_pushes, remote, pinned)
        except StackError as e:
            raise StackError(f"Nothing was pushed.\n{e}{self.changes_left(adapter)}") from e
        if multiple_destinations:
            self.publish_to_multiple_destinations(
                push_urls, leases, refspecs, remote, adapter, protection, no_verify=no_verify, set_upstream=set_upstream
            )
        elif not git.push(remote, leases, refspecs, no_verify=no_verify, set_upstream=set_upstream):
            raise StackError(
                "push failed, so nothing was pushed; if the remote has new commits, run `git stack sync` and try "
                f"again{self.changes_left(adapter)}"
            )
        self.record_pushed(branches, integration_pushes, deletions, remote, work_tips)
        try:
            if opening:
                adapter.after_push(branches, stacks, opening, rebuild_stack, scope)
        except StackError as e:
            raise StackError(f"pushed, but updating pull requests failed\n{e}") from e
        return branches

    def publish_to_multiple_destinations(
        self,
        urls: tuple[str, ...],
        leases: list[str],
        refspecs: list[str],
        remote: str,
        adapter: GitAdapter,
        protection: PRProtection,
        *,
        no_verify: bool,
        set_upstream: bool,
    ) -> None:
        executable = Path(self.git.program)
        program = executable.as_posix()
        executable_known = executable.is_absolute() and program.isprintable()
        if executable_known:
            inspect = shlex.join((program, "remote", "get-url", "--push", "--all", remote))
            inspection = f"Inspect each destination listed by `{inspect}`."
        else:
            inspection = "Inspect each destination configured for this remote using the selected Git executable."
        try:
            addressable = self.git.addressable_push_urls(remote, filter(repairable_url, urls))
        except StackError as e:
            raise StackError(f"Nothing was pushed.\n{e}{self.changes_left(adapter)}") from e

        try:
            result = self.git.push_report(remote, leases, refspecs, no_verify=no_verify, set_upstream=set_upstream)
        except StackError as e:
            raise StackError(
                f"{e}\nSome destinations may have been updated. {inspection}{self.changes_left(adapter)}"
            ) from e
        if result.returncode == 0:
            return

        planned: dict[str, tuple[str, str]] = {}
        for lease, refspec in zip(leases, refspecs, strict=True):
            target, _, old = lease.removeprefix("--force-with-lease=").partition(":")
            source, separator, _ = refspec.partition(":")
            planned[target] = (old, source if separator else f"refs/heads/{source}")
        details, repairs = self.describe_partial_push(result, urls, addressable, planned)
        if repairs and executable_known:
            details.extend(self.rollback_instructions(repairs, remote, adapter, protection, urls, program))
        details.append(inspection)
        detail = "\n".join(details)
        raise StackError(
            f"push failed, so some destinations may have been updated.\n{detail}{self.changes_left(adapter)}"
        )

    @staticmethod
    def describe_partial_push(
        result: GitPushResult, urls: tuple[str, ...], addressable: set[str], planned: dict[str, tuple[str, str]]
    ) -> tuple[list[str], list[PushRepair]]:
        configured = Counter(urls)
        possible_labels = configured.copy()
        possible_labels.update(label for url in urls if (label := redacted_push_url(url)) is not None)
        reported = Counter(destination.url for destination in result.destinations)
        by_url = {destination.url: destination for destination in result.destinations}
        # Git can redact user information in its displayed URLs. Require a
        # complete one-to-one match before suggesting any literal destination.
        # Nothing here reads a destination's `done`: each ref is judged by its
        # own row, and a rollback needs a row with a known outcome for every
        # planned ref, so a stray `Done` (e.g. a pre-push hook's output) can't
        # change the outcome. A destination that printed no `To` line (only
        # with --quiet or nothing to push, which these pushes never use) would
        # be missing, which makes the match incomplete.
        complete = configured == reported and len(configured) == len(urls)
        details: list[str] = []
        repairs: list[PushRepair] = []
        for index, url in enumerate(urls, start=1):
            label = f"Push destination {index}"
            if possible_labels[url] != 1 or reported[url] != 1:
                details.append(f"{label} outcome uncertain")
                continue
            destination = by_url[url]
            details.append(f"{label} {destination_status(destination, planned)}")
            if complete and url in addressable and (repair := rollback_for_destination(destination, planned)):
                repairs.append(repair)
        return details, repairs

    def rollback_instructions(
        self,
        repairs: list[PushRepair],
        remote: str,
        adapter: GitAdapter,
        protection: PRProtection,
        urls: tuple[str, ...],
        program: str,
    ) -> list[str]:
        try:
            addressable = self.git.addressable_push_urls(remote, (repair.url for repair in repairs))
            repairs = [repair for repair in repairs if repair.url in addressable]
            if not repairs:
                return []
            heads = {ref.removeprefix("refs/heads/") for repair in repairs for ref, _, _ in repair.refs}
            self.protect_remote_heads(remote, adapter, protection, heads, urls)
        except StackError as e:
            return [f"Could not verify rollback commands. {e}"]
        return [
            "To roll back the confirmed changes, first verify the destinations and affected pull requests.",
            "Run these commands from this repository in a POSIX shell.",
            *(repair.command(program) for repair in repairs),
        ]

    def branches_for_new_prs(
        self, branches: Iterable[str], stacks: Stacks, prs: Mapping[str, PullRequest]
    ) -> Iterable[str]:
        """Branches without a PR that have their own commits, and that the command may open one for."""
        return (
            b
            for b in branches
            if b not in prs
            and (self.new_pr_scope is None or b in self.new_pr_scope)
            and self.git.tip(b) != self.recorded_base(b, stacks.parent(b))
        )

    def unselected_pull_requests(self, branches: Iterable[str], prs: Mapping[str, PullRequest]) -> set[str]:
        """Branches with no PR that the command isn't opening one for: those above its selection."""
        scope = self.new_pr_scope
        return set() if scope is None else {b for b in branches if b not in prs and b not in scope}

    def deferred_pull_requests(self, branches: list[str], stacks: Stacks, prs: Mapping[str, PullRequest]) -> set[str]:
        """Branches that get no new PR now: the drafts that would add a PR to a path already at its open
        PR limit, and the branches above the selection (see unselected_pull_requests), which GitHub stacks
        and descriptions leave out alike."""
        unselected = self.unselected_pull_requests(branches, prs)
        return unselected | self.depth_limited_pull_requests(branches, stacks, prs)

    def depth_limited_pull_requests(
        self, branches: list[str], stacks: Stacks, prs: Mapping[str, PullRequest]
    ) -> set[str]:
        """Drafts that would add a PR to a path already at its open PR limit."""
        setting = self.git.config_value(MAX_PR_DEPTH_SETTING)
        if setting is None:
            return set()
        # Only plain digits are a limit: int() would also take "+3", " 3 " and "1_0". Anything else,
        # including a number of more than 4300 digits (int() refuses it), is the same as no setting, with
        # no error or warning, by the maintainer's decision.
        try:
            limit = int(setting) if setting.isascii() and setting.isdecimal() else None
        except ValueError:
            limit = None
        if limit is None:
            return set()

        candidates = set(self.branches_for_new_prs(branches, stacks, prs))
        existing = {branch for branch, pr in prs.items() if pr.state is GitHubState.OPEN}
        bottoms = dict.fromkeys(stacks.bottom(branch) for branch in branches)
        order = [branch for bottom in bottoms for branch in stacks.stack_of(bottom, groups=False)]
        # Reserve room for the open PRs on the deepest path below each branch, including
        # PRs opened out of order or before the limit was set.
        below: dict[str, int] = {}
        for branch in reversed(order):
            parent = stacks.parent(branch)
            below[parent] = max(below.get(parent, 0), below.get(branch, 0) + (branch in existing))

        deferred: set[str] = set()
        depth: dict[str, int] = {}
        for branch in order:
            count = depth.get(stacks.parent(branch), 0) + (branch in existing)
            if branch in candidates:
                # A draft opens only on a base that has a pull request, so one waits for its parent's.
                if stacks.parent(branch) not in deferred and count + below.get(branch, 0) < limit:
                    count += 1
                else:
                    deferred.add(branch)
            depth[branch] = count
        return deferred

    def protect_pr_opening(
        self, branches: list[str], stacks: Stacks, adapter: GitHubAdapter, *, deferred: set[str]
    ) -> None:
        prs = adapter.pull_requests()
        opening = self.branches_for_new_prs((b for b in branches if b not in deferred), stacks, prs)
        adapter.protect_pr_opening(branches, opening, stacks)

    def protect_push(
        self,
        leases: list[str],
        refspecs: list[str],
        remote: str,
        adapter: GitAdapter,
        protection: PRProtection,
        urls: tuple[str, ...],
    ) -> None:
        changed = set[str]()
        deleted = set[str]()
        for lease, refspec in zip(leases, refspecs, strict=True):
            _, _, old = lease.rpartition(":")
            source, separator, target = refspec.partition(":")
            if not separator:
                source = target = f"refs/heads/{source}"
            # An empty lease can only create a branch. A no-op under a
            # nonempty lease can't change the ref in any destination.
            if old and old != (self.git.rev(source) if source else None):
                heads = deleted if not source and protection.merge_ready_only and not protection.force else changed
                heads.add(target.removeprefix("refs/heads/"))
        if deleted:
            # Deletions also protect PRs with individual approvals.
            self.protect_remote_heads(remote, adapter, replace(protection, merge_ready_only=False), deleted, urls)
        self.protect_remote_heads(remote, adapter, protection, changed, urls)

    def protect_remote_heads(
        self,
        remote: str,
        adapter: GitAdapter,
        protection: PRProtection,
        heads: set[str],
        urls: tuple[str, ...],
        *,
        primary_remote: bool = True,
    ) -> None:
        if not heads or not isinstance(adapter, GitHubAdapter):
            return
        repositories = self.github_push_adapters(remote, adapter, urls)
        number_repo = adapter.repo.casefold()
        errors: list[str] = []
        for github in repositories:
            # Bare PR numbers refer to the selected repository, even if Git
            # pushes to a different repository or clean deletes other refs.
            github.protection = protection
            github.command_plan = adapter.command_plan
            try:
                github.protect_ref_updates(heads, allow_number=primary_remote and github.repo == number_repo)
            except FileNotFoundError as error:
                raise StackError(f"checking the pull requests on {github.repo} requires gh on PATH") from error
            except StackError as error:
                errors.append(str(error))
        if errors:
            raise StackError("\n".join(errors))

    def github_push_adapters(self, remote: str, adapter: GitAdapter, urls: tuple[str, ...]) -> list[GitHubAdapter]:
        """Find GitHub repositories behind the push URLs, which can differ from fetch."""
        hosts = {"github.com"}
        if isinstance(adapter, GitHubAdapter):
            hosts.add(adapter.host)
        # An explicit GitHub adapter also covers Enterprise push destinations
        # on a different host from the fetch repository.
        github_hosts = None if self.git.config_value(ADAPTER_SETTING) == Adapter.GITHUB.value else hosts
        repositories = self.github_push_repositories(urls, github_hosts)
        if len(repositories) < len(set(urls)) or not urls:
            repositories.update(self.github_push_repositories(self.git.configured_push_urls(remote), github_hosts))
        return [GitHubAdapter(self, remote, *repo, fetch=False) for repo in sorted(repositories)]

    @staticmethod
    def github_push_repositories(urls: Iterable[str], hosts: set[str] | None) -> set[tuple[str, str, str]]:
        repositories: set[tuple[str, str, str]] = set()
        for url in urls:
            # Local paths can also have three slash-separated components.
            if ":" not in url.partition("/")[0] or url.startswith("file:"):
                continue
            if (repo := github_repo_from_url(url)) is not None and (hosts is None or repo[0] in hosts):
                host, owner, name = repo
                repositories.add((host, owner.casefold(), name.casefold()))
        return repositories

    def protect_deletion(
        self, deletion: RemoteDeletion, adapter: GitAdapter, protection: PRProtection, primary_remote: str
    ) -> None:
        self.protect_remote_heads(
            deletion.remote,
            adapter,
            replace(protection, merge_ready_only=False),
            {deletion.ref.removeprefix("refs/heads/")},
            self.git.push_urls(deletion.remote),
            primary_remote=deletion.remote == primary_remote,
        )

    def retarget_before_push(  # noqa: C901 -- preflight aggregates independent protection failures
        self,
        branches: list[str],
        stacks: Stacks,
        adapter: GitAdapter,
        remote: str,
        leases: list[str],
        refspecs: list[str],
        rebuild_stack: bool,
        scope: list[str] | None,
        opening: bool,
        push_urls: tuple[str, ...],
        protection: PRProtection,
        *,
        integration: bool,
    ) -> None:
        """Run PR protections before applying pre-push retargets."""
        try:
            problems: list[str] = []
            retarget = None
            try:
                retarget = (
                    adapter.prepare_push_retargets(branches, stacks, rebuild_stack, scope, opening) if opening else None
                )
            except StackError as error:
                problems.append(str(error))
            deferred: set[str] = set()
            if opening and isinstance(adapter, GitHubAdapter):
                try:
                    deferred = self.deferred_pull_requests(branches, stacks, adapter.pull_requests())
                except StackError as error:
                    problems.append(str(error))
            if opening and not rebuild_stack and isinstance(adapter, GitHubAdapter):
                try:
                    adapter.update_stack_sections(
                        [branch for branch in (scope or branches) if branch in stacks],
                        stacks,
                        rebuild_stack=False,
                        dry_run=True,
                        deferred=deferred,
                    )
                except StackError as error:
                    problems.append(str(error))
            try:
                self.protect_push(leases, refspecs, remote, adapter, protection, push_urls)
            except StackError as error:
                problems.append(str(error))
            if opening and isinstance(adapter, GitHubAdapter):
                try:
                    self.protect_pr_opening(branches, stacks, adapter, deferred=deferred)
                except StackError as error:
                    problems.append(str(error))
            if problems:
                raise StackError("\n\n".join(dict.fromkeys(problems)))
            if integration and (retarget is not None or len(push_urls) > 1):
                self.emit(events.CheckingPush(remote))
            if retarget is not None:
                retarget(lambda: self.protect_push(leases, refspecs, remote, adapter, protection, push_urls))
        except StackError as e:
            raise StackError(f"Nothing was pushed.\n{e}{self.changes_left(adapter)}") from e

    def add_integration_refspecs(
        self,
        integrations: Sequence[IntegrationPush],
        deletions: Sequence[RemoteDeletion],
        leases: list[str],
        refspecs: list[str],
        remote: str,
    ) -> None:
        """Add integration updates to the same atomic push as the work."""
        destinations = {lease.rsplit(":", 1)[0] for lease in leases}
        for integration in integrations:
            tip = integration.refs[integration.name]
            assert tip is not None
            self.add_leased_refspec(
                leases, refspecs, destinations, remote, f"refs/heads/{integration.target}", integration.remote_tip, tip
            )

        for deletion in deletions:
            assert deletion.remote == remote
            self.add_leased_refspec(leases, refspecs, destinations, remote, deletion.ref, deletion.tip, "")

    @staticmethod
    def add_leased_refspec(
        leases: list[str],
        refspecs: list[str],
        destinations: set[str],
        remote: str,
        target: str,
        remote_tip: str | None,
        tip: str,
    ) -> None:
        lease = f"--force-with-lease={target}"
        if lease in destinations:
            raise StackError(f"multiple updates target {remote}/{target.removeprefix('refs/heads/')}; refusing to push")
        destinations.add(lease)
        leases.append(f"{lease}:{remote_tip or ''}")
        refspecs.append(f"{tip}:{target}")

    def remember_atomic_push(
        self,
        integrations: Integrations,
        pushes: Sequence[IntegrationPush],
        remote: str,
        work_tips: dict[str, str] | None,
    ) -> None:
        for push in pushes:
            if self.git.config_get(push.name, "remote") is None:
                tip = push.refs[push.name]
                assert tip is not None
                integrations.remember_first_push(push.name, remote, push.target, tip)

        for branch, tip in (work_tips or {}).items():
            if self.git.config_get(branch, "remote") is None:
                integrations.remember_first_push(branch, remote, branch, tip)

    def record_published_branches(
        self, integrations: Integrations, remote: str, published: list[tuple[str, str, str]]
    ) -> None:
        missing = [(name, target) for name, target, _ in published if self.git.config_get(name, "remote") is None]
        for name, target in missing:
            self.git.set_upstream(name, f"refs/remotes/{remote}/{target}")
        self.record_pulled_tips((name, tip) for name, _, tip in published)
        for name, _, _ in published:
            integrations.forget_first_push(name)

    def record_pulled_tips(self, tips: Iterable[tuple[str, str]]) -> None:
        """Plan metadata writes before making any, so they share one config read."""
        git = self.git
        updates: list[tuple[str, str, str]] = []
        for branch, tip in tips:
            if git.config_get(branch, PULLED_KEY) != tip:
                updates.append((branch, PULLED_KEY, tip))
            identity = self.upstream_identity(branch)
            if identity is not None and git.config_get(branch, PULLED_UPSTREAM_KEY) != identity:
                updates.append((branch, PULLED_UPSTREAM_KEY, identity))
        git.config_set_all(updates)

    def record_pushed(
        self,
        branches: list[str],
        pushes: Sequence[IntegrationPush],
        deletions: list[RemoteDeletion] | None,
        remote: str,
        work_tips: dict[str, str],
    ) -> None:
        """Remember exactly the pushed tips and configure a newly published integration's upstream."""
        for deletion in deletions or ():
            self.emit(events.RemoteBranchDeleted(deletion.upstream))
        integrations = Integrations(self)
        if not pushes:
            # Hooks can move local refs while publishing, and a concurrent
            # fetch can replace the tracking ref. Only record matching tips.
            self.record_pulled_tips(
                (name, work_tips[name])
                for name in branches
                if (upstream := self.git.remote_branch(name)) is not None
                and upstream[0] == remote
                and upstream[2] == work_tips[name]
            )
            return
        published: list[tuple[str, str, str]] = []
        for push in pushes:
            tip = push.refs[push.name]
            assert tip is not None
            published.append((push.name, push.target, tip))
        published.extend((name, self.git.remote_branch_name(name, remote), work_tips[name]) for name in branches)
        self.record_published_branches(integrations, remote, published)

    def changes_left(self, adapter: GitAdapter) -> str:
        """What adapter changed before a push failed, for its error, or ""."""
        if not adapter.changes:
            return ""
        changes = "".join(f"\n  {change}" for change in adapter.changes)
        return (
            f"\nBefore that, these were changed on GitHub, and were left as they are:{changes}\n"
            "They're what the push needs, so push again once it can succeed, or undo them as shown."
        )

    def ensure_remote_branches_ours(self, branches: list[str], remote: str) -> None:
        """Refuse to push a branch whose remote branch was deleted, or is someone
        else's branch of the same name."""
        git = self.git
        targets = {b: git.remote_branch_name(b, remote) for b in branches}
        remote_tips = git.revs(f"refs/remotes/{remote}/{target}" for target in targets.values())
        for b in branches:
            # A remote branch deleted since we pushed it was most likely deleted
            # when its pull request was merged, so pushing it again would recreate it.
            if git.upstream_gone(b):
                raise StackError(
                    f"{b}'s remote branch was deleted; run `git stack sync` to stop tracking "
                    f"it if it was merged, or `git branch --unset-upstream {b}` to push it "
                    f"again"
                )
            # Someone else's branch of the same name. Overwriting it isn't what
            # --force is for, so it doesn't override this.
            configured = git.config_get(b, "remote")
            if configured and configured != remote:
                raise StackError(f"{b} tracks {configured}, not {remote}; select its upstream remote")
            # Otherwise the push would go to a remote branch named after b,
            # which nothing says is b's.
            if configured == remote and not git.has_branch_upstream(b, remote):
                raise StackError(
                    f"{b}'s upstream on {remote} isn't a branch (branch.{b}.merge is "
                    f"{git.config_get(b, 'merge')!r}); fix it with `git branch --set-upstream-to "
                    f"{remote}/<branch> {b}`, or `git branch --unset-upstream {b}`"
                )
            if remote_tips[f"refs/remotes/{remote}/{targets[b]}"] is not None and configured != remote:
                raise StackError(
                    f"{remote}/{b} exists but isn't {b}'s upstream, so it's probably someone "
                    f"else's branch; rename yours with `git stack rename {b} <new>`. If "
                    f"{remote}/{b} is yours, run `git branch --set-upstream-to {remote}/{b} {b}` "
                    f"and `git stack sync` first"
                )

    @exclusive
    def prs(
        self,
        branches: Sequence[str] = (),
        groups: Sequence[str] = (),
        remote: str | None = None,
        dry_run: bool = False,
        rebuild_stack: bool = False,
        protection: PRProtection = DEFAULT_PR_PROTECTION,
        close_orphaned_prs: bool = False,
        all_branches: bool = False,
    ) -> PrsResult:
        """Open a draft pull request into its stack parent for each unmerged
        branch that has none, bottom-up, from the bottom of its stack through the
        current branch, or through each of the branches that branches name (see
        pull_request_scope): a branch's pull request never waits on a parent's
        that was never opened, and branches above are left for later. With
        all_branches, or groups, every branch of those stacks (see named). Its title is the
        branch's oldest commit's subject, and its body the repository's pull
        request template. Points the other open ones at their stack parents, as
        push does, in case one was opened or retargeted elsewhere since. Then
        rewrites the stack section in each open pull request's description
        that's out of date (see GitHubAdapter.update_stack_sections).

        Refuses unless every unmerged branch in the stack was pushed with `git
        stack push` and matches its remote branch, so each pull request shows
        what's local. Returns a PullRequestStep for each branch, and the stacks
        as info() lists them. With dry_run, nothing is opened, retargeted or
        rewritten.
        """
        self.ensure_no_operation_in_progress()
        self.settle_all()
        stacks = self.stacks()
        stack = self.selected_stacks(branches, groups, stacks, "open pull requests for")
        self.new_pr_scope = self.pull_request_scope(stack, branches, groups, stacks, everything=all_branches)
        remote = remote or self.default_remote(stack, stacks)
        adapter = ensure_github(make_adapter(self, remote, fetch=True), remote)
        adapter.ensure_available()
        self.configure_orphan_closures(adapter, close_orphaned_prs, rebuild_stack)
        adapter.protection = protection
        branches = self.skip_merged(stack, stacks, adapter, self.moved_merge_states(stack, stacks, adapter))
        self.ensure_published_pr_roots({stacks.root(b) for b in branches}, remote)
        steps = self.open_pull_requests(branches, stacks, adapter, remote, dry_run, rebuild_stack)
        return PrsResult(steps, self.stack_infos(stack, adapter))

    def open_pull_requests(
        self,
        branches: list[str],
        stacks: Stacks,
        adapter: GitHubAdapter,
        remote: str,
        dry_run: bool = False,
        rebuild_stack: bool = False,
        *,
        preflight: bool = True,
    ) -> list[PullRequestStep]:
        """Do what prs does for branches, which must be unmerged,
        parent-before-child. Returns a PullRequestStep for each."""
        git = self.git
        self.ensure_on_remote(branches, sorted({stacks.root(b) for b in branches}), remote)
        prs = adapter.pull_requests()
        deferred = self.deferred_pull_requests(branches, stacks, prs)
        # Branches above the ones selected, with no pull request yet (see pull_request_scope).
        unselected = self.unselected_pull_requests(branches, prs)
        allowed = {prs[b].number for b in branches if b in prs and prs[b].state is GitHubState.OPEN}
        if not dry_run:
            adapter.protect_retargets(branches, stacks)
            self.protect_pr_opening(branches, stacks, adapter, deferred=deferred)
            if preflight and not rebuild_stack:
                changes = {number: base for number, base in adapter.retarget_edits(branches, stacks).items() if base}
                if changes:
                    adapter.validate_push_retargets(changes, False, allowed)
                adapter.update_stack_sections(branches, stacks, rebuild_stack=False, dry_run=True, deferred=deferred)

        titles = ask(
            Evidence(git.plan),
            git,
            {
                branch: functools.partial(self.pull_request_title, branch, stacks.parent(branch))
                for branch in branches
                if branch not in prs and branch not in deferred and branch not in unselected
            },
        )
        steps = {b: PullRequestStep(b, stacks.parent(b), PullRequestAction.DEPTH_LIMIT) for b in deferred - unselected}
        steps.update({b: PullRequestStep(b, stacks.parent(b), PullRequestAction.NOT_SELECTED) for b in unselected})
        opening: list[tuple[str, str, str]] = []
        for b in (branch for branch in branches if branch not in deferred and branch not in unselected):
            parent = stacks.parent(b)
            pr = prs.get(b)
            if pr is not None:
                if not dry_run:
                    adapter.retarget(b, parent, rebuild_stack, allowed)
                steps[b] = PullRequestStep(b, parent, PullRequestAction.EXISTS, number=pr.number)
                continue
            title = titles[b] if b in titles else self.pull_request_title(b, parent)
            action = PullRequestAction.NO_COMMITS if title is None else PullRequestAction.OPEN
            steps[b] = PullRequestStep(b, parent, action, title=title)
            if title is not None and not dry_run:
                opening.append((b, parent, title))
        for b, number, url in adapter.create_draft_pull_requests(opening):
            steps[b] = replace(steps[b], number=number, url=url)
        if branches and (not dry_run or rebuild_stack):
            self.update_stack_sections(branches, stacks, adapter, rebuild_stack, dry_run, deferred=deferred)
        return [steps[b] for b in branches]

    def pull_request_title(self, branch: str, parent: str) -> str | None:
        """The first subject since the branch's recorded base."""
        return self.git.first_subject(self.recorded_base(branch, parent), branch)

    def update_stack_sections(
        self,
        branches: list[str],
        stacks: Stacks,
        adapter: GitHubAdapter,
        rebuild_stack: bool = False,
        dry_run: bool = False,
        *,
        deferred: set[str],
    ) -> None:
        """Update the stack sections of branches' pull requests (see
        GitHubAdapter.update_stack_sections)."""
        try:
            adapter.update_stack_sections(branches, stacks, rebuild_stack, dry_run, deferred=deferred)
        except StackError as e:
            raise StackError(f"updating the stack in pull request descriptions failed: {e}") from e

    def ensure_published_pr_roots(self, roots: set[str], remote: str) -> None:
        """Check integration bases on the server before opening PRs."""
        git = self.git
        refs = {
            root: f"refs/heads/{git.remote_branch_name(root, remote)}"
            for root in sorted(roots)
            if git.config_get(root, INTEGRATION_KEY)
        }
        if not refs:
            return
        # A cached remote-tracking ref can be stale or missing.
        found = git.remote_heads(remote, refs.values())
        for root, ref in refs.items():
            if ref not in found:
                upstream = f"{remote}/{ref.removeprefix('refs/heads/')}"
                hint = (
                    f" If its upstream was deleted, restore it or unset it with "
                    f"`git branch --unset-upstream {root}` before publishing under the local name."
                    if git.config_get(root, "remote") == remote
                    else ""
                )
                raise StackError(
                    f"integration base {upstream} is missing; publish it with `git stack push --prs` from a work branch.{hint}"
                )

    def ensure_on_remote(self, branches: list[str], roots: list[str], remote: str) -> None:
        """Refuse unless each of branches was pushed with `git stack push` and
        matches its remote branch, and their stacks' roots are on remote, so
        pull requests can be opened for them that show what's local."""
        git = self.git
        unpushed = [
            b
            for b in branches
            if git.config_get(b, "remote") != remote
            or git.rev(f"refs/remotes/{remote}/{git.remote_branch_name(b, remote)}") != git.tip(b)
        ]
        if unpushed:
            raise StackError(
                f"these branches aren't pushed, or differ from their remote branches: "
                f"{', '.join(unpushed)}; run `git stack push` first"
            )
        for root in roots:
            # Push publishes integration bases itself. Standalone prs checks
            # those bases on the server before it gets here.
            if git.config_get(root, INTEGRATION_KEY):
                continue
            if git.rev(f"refs/remotes/{remote}/{git.remote_branch_name(root, remote)}") is None:
                raise StackError(f"{root} isn't on {remote}, so pull requests can't merge into it")


class ImportPlanner:
    """Works out what import should do for prs, without changing anything.

    viewer is the gh user's login. Branches of anyone else's pull requests,
    or with commits by anyone else, are only planned to be tracked with
    allow_others."""

    def __init__(
        self,
        stack: StackClient,
        prs: list[OpenPullRequest],
        remote: str,
        default_branch: str | None,
        viewer: str | None,
        allow_others: bool,
        adapter: GitHubAdapter,
    ) -> None:
        self.stack = stack
        self.git = stack.git
        self.prs = prs
        self.remote = remote
        self.default_branch = default_branch
        self.viewer = viewer
        self.allow_others = allow_others
        self.adapter = adapter
        # The tracked branches, and the ones planned to be tracked so far.
        self.stacks = stack.stacks()
        self.by_head = {pr.head: pr for pr in prs}
        self.planned: dict[str, ImportStep] = {}
        # The plans for branches without a pull request, parents first.
        self.without_prs: dict[str, ImportStepWithoutPr] = {}
        # Branches whose plan is being worked out, to catch a cycle.
        self.visiting: set[str] = set()
        # {trunk: its upstream, and where import fast-forwards it to}, as
        # trunk_ref works them out.
        self.trunks: dict[str, tuple[TrunkUpstream | None, str | None]] = {}

    def plan_all(self) -> list[ImportStep]:
        """An ImportStep for each pull request, parents before children."""
        for pr in self.prs:
            self.plan(pr)
        return list(self.planned.values())

    def plan(self, pr: OpenPullRequest) -> ImportStep:
        """pr's plan, working it out (after its parent's) if it hasn't been yet."""
        if pr.head not in self.planned:
            self.visiting.add(pr.head)
            self.planned[pr.head] = self.plan_one(pr)
            self.visiting.discard(pr.head)
        return self.planned[pr.head]

    def plan_one(self, pr: OpenPullRequest) -> ImportStep:
        branch, parent = pr.head, pr.base
        if self.git.config_get(branch, INTEGRATION_KEY):
            return self.skip(pr, "it's an integration root")
        if branch not in self.stacks:
            return self.plan_untracked(pr)
        if self.stacks.parent(branch) == parent:
            return ImportStep(branch, parent, pr.number, ImportAction.ALREADY_TRACKED)
        return ImportStep(
            branch, parent, pr.number, ImportAction.PARENT_DIFFERS, tracked_parent=self.stacks.parent(branch)
        )

    def plan_untracked(self, pr: OpenPullRequest) -> ImportStep:
        """The plan for pr, whose branch isn't tracked: track it, creating it
        first if there's no local branch, unless it has to be skipped."""
        git, remote = self.git, self.remote
        branch, parent = pr.head, pr.base
        remote_ref = f"refs/remotes/{remote}/{branch}"
        local = git.local_branch_exists(branch)
        if not local and git.rev(remote_ref) is None:
            return self.skip(pr, f"{remote}/{branch} doesn't exist")
        try:
            others = self.other_author(pr, local)
        except StackError as e:
            return self.skip(pr, str(e))
        try:
            parent_ref = self.merges_into_ref(parent, f"refs/heads/{branch}" if local else remote_ref)
            self.stacks.ensure_no_cycle(branch, parent)
        except StackError as e:
            return self.skip(pr, str(e))
        base = self.stack.fork_point(parent_ref, branch if local else remote_ref)
        if base is None:
            return self.skip(pr, f"it has no history in common with {parent}")
        self.stacks.reparent(branch, parent)
        action = ImportAction.TRACK if local else ImportAction.CREATE
        return ImportStep(branch, parent, pr.number, action, base=base, other_authors=others)

    def merges_into_ref(self, parent: str, built: str) -> str:
        """The ref of parent, which a pull request of built (a full ref, e.g.
        refs/heads/pr1, never a bare name a tag could have too) merges
        into, after planning it if it's to be created. Raises StackError if the
        pull request has to be skipped for it."""
        git, remote = self.git, self.remote
        if git.config_get(parent, INTEGRATION_KEY) and git.local_branch_exists(parent):
            return f"refs/heads/{parent}"
        if parent in self.by_head:
            if parent in self.visiting:
                raise StackError("the pull requests it's based on are based on it")
            if self.plan(self.by_head[parent]).action is ImportAction.SKIP:
                raise StackError(f"{parent}, which it merges into, was skipped")
            return f"refs/heads/{parent}" if git.local_branch_exists(parent) else f"refs/remotes/{remote}/{parent}"
        if git.local_branch_exists(parent):
            return self.trunk_ref(parent, built)
        if (without_pr := self.plan_without_pr(parent)).action in (ImportAction.CREATE, ImportAction.CREATE_ROOT):
            return f"refs/remotes/{remote}/{parent}"
        raise StackError(f"{parent}, which it merges into, isn't a local branch ({without_pr.reason})")

    def other_author(self, pr: OpenPullRequest, local: bool) -> list[str]:
        """pr's author, unless it's the gh user. Raises StackError if that means
        pr's branch can't be tracked: without allow_others, or if local, the
        user's local branch of the same name isn't the one on the remote."""
        if pr.author == self.viewer:
            return []
        author = pr.author or "a deleted account"
        if not self.allow_others:
            raise StackError(f"it's {author}'s pull request; import it with --include-shared")
        if local and not self.git.tracks_same_name(pr.head, self.remote):
            # Most likely the user's own branch that happens to share its name.
            raise StackError(f"your local {pr.head} isn't {self.remote}/{pr.head}'s branch")
        return [author]

    def skip(self, pr: OpenPullRequest, reason: str) -> ImportStep:
        return ImportStep(pr.head, pr.base, pr.number, ImportAction.SKIP, reason=reason)

    def plan_without_pr(self, branch: str) -> ImportStepWithoutPr:
        """The plan for branch, which has no pull request or local branch,
        working it out (after its parent's) if it hasn't been yet."""
        if branch not in self.without_prs:
            self.visiting.add(branch)
            self.without_prs[branch] = self.plan_one_without_pr(branch)
            self.visiting.discard(branch)
        return self.without_prs[branch]

    def plan_one_without_pr(self, branch: str) -> ImportStepWithoutPr:
        """Create and track branch from its remote branch, on the parent its
        history says it's built on, if all of its own commits are the user's."""
        remote_ref = f"refs/remotes/{self.remote}/{branch}"
        if self.git.rev(remote_ref) is None:
            reason = f"{self.remote}/{branch} doesn't exist"
            return ImportStepWithoutPr(branch, None, ImportAction.SKIP, reason=reason)
        try:
            if self.adapter.has_merged_pull_requests_into(branch):
                return ImportStepWithoutPr(branch, None, ImportAction.CREATE_ROOT)
        except StackError as e:
            return ImportStepWithoutPr(
                branch, None, ImportAction.SKIP, reason=f"couldn't check its merged pull requests: {e}"
            )
        try:
            parent = self.find_parent(branch)
        except StackError as e:
            return ImportStepWithoutPr(branch, None, ImportAction.SKIP, reason=str(e))
        try:
            parent_ref = self.built_on_ref(parent, remote_ref)
            others = self.other_authors(parent, parent_ref, remote_ref)
            if others and not self.allow_others:
                raise StackError(f"it has commits by {', '.join(others)}; import it with --include-shared")
            self.stacks.ensure_no_cycle(branch, parent)
            base = self.stack.fork_point(parent_ref, remote_ref)
            if base is None:
                raise StackError(f"it has no history in common with {parent}")
        except StackError as e:
            return ImportStepWithoutPr(branch, parent, ImportAction.SKIP, reason=str(e))
        self.stacks.reparent(branch, parent)
        return ImportStepWithoutPr(branch, parent, ImportAction.CREATE, base=base, other_authors=others)

    def built_on_ref(self, parent: str, built: str) -> str:
        """The ref of parent, which built, the ref of a branch without a pull
        request, is built on, after planning it if it's to be created. Raises
        StackError if it won't be a local branch, or see trunk_ref."""
        git, remote = self.git, self.remote
        if parent in self.visiting:
            raise StackError(f"{parent}, which it's built on, is built on it")
        if parent in self.by_head:
            if self.plan(self.by_head[parent]).action is ImportAction.SKIP:
                raise StackError(f"{parent}, which it's built on, was skipped")
            return f"refs/heads/{parent}" if git.local_branch_exists(parent) else f"refs/remotes/{remote}/{parent}"
        if parent == self.default_branch:
            if not git.local_branch_exists(parent):
                raise StackError(f"{parent}, which it's built on, isn't a local branch")
            return self.trunk_ref(parent, built)
        if git.local_branch_exists(parent):
            return self.trunk_ref(parent, built)
        if self.plan_without_pr(parent).action is ImportAction.SKIP:
            raise StackError(f"{parent}, which it's built on, was skipped")
        return f"refs/remotes/{remote}/{parent}"

    def trunk_ref(self, branch: str, built: str) -> str:
        """The ref of local branch, which built (a full ref, as for
        merges_into_ref) is built on, as import leaves it: if it's untracked
        (a trunk, e.g. main), import fast-forwards it to its upstream when it
        tracks a branch on it, so a stale trunk doesn't make bases too old.

        Raises StackError if built has commits of the upstream that the trunk
        lacks, and the trunk can't be fast-forwarded (it's checked out in
        another worktree, or diverged): tracked on it, built would count them
        as its own, or later be restacked without them.
        """
        git, local = self.git, f"refs/heads/{branch}"
        if branch in self.stacks:
            return local
        if branch not in self.trunks:
            found = self.stack.trunk_upstream(branch)
            self.trunks[branch] = (found, self.stack.fast_forward_target(branch, found))
        upstream, target = self.trunks[branch]
        if upstream is None:
            return local
        if target is not None:
            return target
        built_on = git.merge_base(upstream.new, built)
        if not built_on or git.is_ancestor(built_on, local):
            return local
        if not git.is_ancestor(upstream.old, upstream.new):
            raise StackError(
                f"it's built on {upstream.name}, which {branch} has diverged from; bring {branch} in line with "
                "it, then import again"
            )
        path = git.worktree_of(branch)
        raise StackError(
            f"{branch} is behind {upstream.name}, which it's built on, but checked out in {path}; run "
            f"`git -C {path} merge --ff-only`, then import again"
        )

    def other_authors(self, parent: str, parent_ref: str, remote_ref: str) -> list[str]:
        """The email addresses of the authors besides the user of the commits
        at remote_ref that parent doesn't have. Raises StackError if there are
        no such commits."""
        git = self.git
        email = (git.author_email() or "").lower()
        authors = git.commit_authors(remote_ref, parent_ref)
        if not authors:
            raise StackError(f"it has no commits that {parent} doesn't")
        return sorted(authors - {email})

    def select(
        self,
        branches: Sequence[str],
        numbers: Sequence[int],
        plan: list[ImportStep],
        without_prs: list[ImportStepWithoutPr],
    ) -> tuple[list[ImportStep], list[ImportStepWithoutPr]]:
        """The steps of plan and without_prs in the stack trees containing
        branches and the pull requests numbers. Raises StackError for one that
        isn't in any."""
        parents = {s.branch: s.parent for s in plan} | {s.branch: s.parent for s in without_prs if s.parent}
        by_number = {s.number: s.branch for s in plan}

        def bottom(branch: str) -> str:
            seen = {branch}
            while (parent := parents.get(branch)) in parents and parent not in seen:
                branch = parent
                seen.add(branch)
            return branch

        bottoms: set[str] = set()
        for number in numbers:
            if number not in by_number:
                # It's open, so its author's pull requests were looked up.
                raise StackError(f"#{number} isn't from a branch in the repository (e.g. it's from a fork)")
            bottoms.add(bottom(by_number[number]))
        for branch in branches:
            if branch not in parents:
                raise StackError(
                    f"{branch} isn't the branch of an open pull request it looked up, or a branch one is built on"
                )
            bottoms.add(bottom(branch))
        return (
            [s for s in plan if bottom(s.branch) in bottoms],
            [s for s in without_prs if bottom(s.branch) in bottoms],
        )

    def find_parent(self, branch: str) -> str:
        """The branch that remote branch is most likely built on: of the
        remote's branches it contains that have commits the default branch
        doesn't, the closest to it, or else the default branch. Raises
        StackError if there's no one closest.

        Only finds it while branch is built on the parent's current tip: if
        the parent was rewritten since, its old commits are in branch, so it
        looks built on what's below the parent."""
        git, remote = self.git, self.remote
        if self.default_branch is None:
            raise StackError(f"{remote} has no default branch to look for its parent on")
        prefix = f"refs/remotes/{remote}/"
        tip = git.rev(prefix + branch)
        below: dict[str, list[str]] = {}
        listing = git.refs_between(prefix, f"{prefix}{branch}", f"{prefix}{self.default_branch}")
        for ref, oid in listing.items():
            if oid != tip:
                below.setdefault(oid, []).append(ref.removeprefix(prefix))
        if not below:
            return self.default_branch
        nearest = git.independent(list(below))
        candidates = sorted(name for oid in nearest for name in below[oid])
        if len(candidates) > 1:
            raise StackError(f"it could be built on any of {', '.join(candidates)}")
        return candidates[0]
