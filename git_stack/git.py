import functools
import hashlib
import json
import os
import pathlib
import re
import sys
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Generator, Hashable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from typing import Literal, NamedTuple, Self, TextIO, cast, override

from git_client import (
    Backend,
    Changed,
    Commit,
    CommitPatches,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
    CreateBranch,
    DiffPatch,
    FetchRefspec,
    Git,
    GitCache,
    GitError,
    Head,
    MergeTreeResult,
    MoveBranch,
    NoAnswerError,
    Peel,
    PerformanceRecorder,
    PushRejectedError,
    PushResult,
    PushStatus,
    PushUpdate,
    Ref,
    ReflogEntry,
    RefUpdate,
    RemoteRefs,
    Revisions,
    SetUpstream,
    Status,
    TreeChange,
    Unmerged,
    Upstream,
    Worktree,
    check_ref_format,
    decode,
    parse_revision,
    revert,
    switch,
)
from git_client import branch as git_branch
from git_client import push as git_push
from git_client.plan import (
    BranchDelete,
    BranchSetUpstream,
    CherryPick,
    CompareReplayedTrees,
    ConfigColorbool,
    ConfigList,
    ConfigValue,
    ErrorBoundary,
    ExecutionException,
    Fetch,
    ForEachRef,
    ForkPoint,
    Independent,
    IsAncestor,
    LsRemote,
    LsTree,
    Map,
    Merge,
    MergeBases,
    Node,
    OperationStopped,
    Plan,
    Push,
    ReadObject,
    Rebase,
    Reflog,
    RefTransaction,
    Remote,
    RepositoryPath,
    Reset,
    RevCount,
    RevList,
    RevParse,
    Switch,
    SymbolicRef,
    TypedConfig,
    UpdateRef,
    Var,
    WithGit,
    WorktreeAdd,
    WorktreeList,
    WorktreeRemove,
    WriteConfig,
)
from git_client.plan import DiffTree as DiffTreeNode
from git_client.plan import MergeTree as MergeTreeNode
from git_client.plan import PatchId as PatchIdNode
from git_client.plan import Sequence as SequenceNode
from git_client.plan import Status as StatusNode

from git_stack.errors import StackError
from git_stack.evidence import Evidence, NeedsEvidence
from git_stack.git_command import ProcessEnv, find_git
from git_stack.handoff import HandOff
from git_stack.performance import active_timeline, record_phase

DEFAULT_REMOTE = "origin"
# For a broad literal path filter, reading bounded linear history in bulk can
# be much cheaper than asking git log to apply each pathspec during the walk.
PATCH_WALK_MIN_PATHS = 1024
PATCH_WALK_MAX_COMMITS = 4096

type RebaseHistories = Mapping[Revisions, list[Commit]]
"""Prefetched histories keyed by commit ranges, newest commit first."""

# The git commands git-stack runs that never move a ref or HEAD, or change a
# branch's upstream, so the ref snapshot (see GitClient.snapshot) outlives them.
# See changes_refs for a few more.
READ_ONLY_COMMANDS = frozenset(
    {
        "cat-file",
        "diff",
        "diff-tree",
        "for-each-ref",
        "log",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "merge-tree",
        "patch-id",
        "rev-list",
        "rev-parse",
        "show",
        "show-ref",
        "status",
        "var",
    }
)
# Options to git itself that take a value as the next argument.
GIT_OPTIONS_WITH_VALUES = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace"})
# git switch only takes branches, so a tag with the name of the one it's given can't be what's meant, but
# git still warns that the name is ambiguous, which this turns off. Everywhere else, branches are named as
# refs/heads/<name>.
AMBIGUOUS_REFS_OFF = {"core.warnAmbiguousRefs": "false"}
# How long the upstreams' refnames can be, together, for the ref snapshot to
# name them to git (see GitClient._snapshot_refs).
MAX_UPSTREAM_PATTERNS_LENGTH = 16384
# The environment variable that names the git to run, if not the one on PATH.
GIT_VARIABLE = "GIT_STACK_GIT"
# Characters a branch name can't have, but a revision (e.g. main~1) can.
REVISION_SYNTAX = frozenset("~^:?*[\\ ")


def config_key(key: str) -> str:
    """key as git-stack looks it up in config_list's keys: the section and name in lower case, the
    subsection as written."""
    section, dot, rest = key.partition(".")
    subsection, last_dot, name = rest.rpartition(".")
    return f"{section.lower()}{dot}{subsection}{last_dot}{name.lower()}"


def split_command(args: tuple[str, ...]) -> tuple[str, list[str]]:
    """The command `git <args>` runs, and its arguments: the first argument
    that isn't an option to git itself (e.g. --literal-pathspecs), or the value
    of one (e.g. -c's), and the rest."""
    start = 0
    while start < len(args) and args[start].startswith("-"):
        start += 2 if args[start] in GIT_OPTIONS_WITH_VALUES else 1
    return (args[start], list(args[start + 1 :])) if start < len(args) else ("", [])


def changes_refs(args: tuple[str, ...]) -> bool:
    """Whether `git <args>` may move a ref or HEAD, or change a branch's
    upstream, which the ref snapshot holds. Only commands known to be read-only
    don't."""
    command, rest = split_command(args)
    if command in READ_ONLY_COMMANDS:
        return False
    if command == "branch":
        return rest != ["--show-current"]
    if command == "worktree":
        return rest[:1] != ["list"]
    if command == "remote":
        return rest[:1] not in ([], ["get-url"])
    if command == "config":
        return not any(a.startswith("--get") for a in rest)
    if command == "symbolic-ref":
        # Given a ref to point it at, it changes it.
        return len([a for a in rest if not a.startswith("-")]) != 1
    # Including switch, which creates a branch from a remote one of its name
    # (--guess) when there's no local one.
    return True


def changes_worktrees(args: tuple[str, ...]) -> bool:
    """Whether `git <args>`, which changes refs (see changes_refs), may also
    change which branch a worktree has checked out (or that it's detached, or
    rebasing), or the worktrees themselves. Only commands known to leave
    every worktree's HEAD alone don't."""
    command, rest = split_command(args)
    if command == "update-ref":
        return "HEAD" in rest
    return command not in {"fetch", "push", "config", "remote", "tag"}


def is_branch_name(name: str) -> bool:
    """Whether name could be a branch's (or ref's) name, rather than a revision
    such as main~1 or main@{upstream}."""
    return bool(name) and "@{" not in name and REVISION_SYNTAX.isdisjoint(name)


def is_object_id(name: str) -> bool:
    """Whether name is as long as a full object ID (40 hex digits for SHA-1, 64
    for SHA-256), which, unlike a ref, can't come to name another object."""
    return len(name) in (40, 64) and all(c in "0123456789abcdef" for c in name)


def same_file(a: pathlib.Path, b: pathlib.Path) -> bool:
    """Whether a and b are the same file or directory, however each is spelled:
    on a case-insensitive filesystem (as macOS's and Windows' usually are),
    paths that differ in case can be. False if either doesn't exist."""
    try:
        return a.samefile(b)
    except OSError:
        return False


@contextmanager
def git_errors() -> Generator[None]:
    """Report a git command that fails in the block as a StackError, which
    the command line prints as git-stack's own errors."""
    try:
        yield
    except GitError as e:
        command = " ".join(os.fsdecode(arg) for arg in e.command)
        raise StackError(f"git {command} failed:\n{e.stderr.strip()}") from e
    except NoAnswerError as e:
        raise StackError(str(e)) from e


class LineCountTrees(NamedTuple):
    """Tree IDs whose line counts need Git's diff engine."""

    before: str
    after: str


class _PreviewPush(Node[PushResult]):
    """Read Git's porcelain report using an atomic, hook-free push dry run."""

    def __init__(self, remote: str, updates: Sequence[PushUpdate]) -> None:
        self.remote = remote
        self.updates = updates

    @override
    def describe(self) -> str:
        return f"Preview push to {self.remote}"

    @override
    @classmethod
    def execute_group(cls, nodes: Sequence[Self], plan: Plan) -> None:
        [node] = nodes  # Each preview has its own group.
        try:
            result = git_push(plan.git, node.remote, node.updates, atomic=True, dry_run=True, no_verify=True)
        except PushRejectedError as error:
            result = error.result
        plan.set_result(node, result)


def _with_writes(
    config: Mapping[tuple[str, str], str], writes: Iterable[ConfigSet | ConfigUnset]
) -> dict[tuple[str, str], str]:
    """config (see GitClient.branch_config) as writes of branch settings, in turn, would leave it."""
    result = dict(config)
    for change in writes:
        branch, _, name = change.key.removeprefix("branch.").rpartition(".")
        key = (branch, name.lower())
        if isinstance(change, ConfigSet):
            result[key] = change.value
        elif change.value is None or result.get(key) == change.value:
            result.pop(key, None)
    return result


class _EvidenceContext(threading.local):
    current: Evidence | None = None


@dataclass
class DeferredWrites:
    """The branch settings a step decided to write (see GitClient.deferring_writes): those that must be
    made, and the caches, whose failure leaves the command to go on."""

    required: list[ConfigSet | ConfigUnset] = field(default_factory=list[ConfigSet | ConfigUnset])
    optional: list[ConfigSet | ConfigUnset] = field(default_factory=list[ConfigSet | ConfigUnset])

    def nodes(self, git: GitClient) -> list[Node[None]]:
        """The writes, as nodes for the command's plan: the required first, in order."""
        return [
            *([git.config_writes(self.required)] if self.required else []),
            *([git.config_writes(self.optional, optional=True)] if self.optional else []),
        ]


class _DeferredWrites(threading.local):
    current: DeferredWrites | None = None


class GitClient:
    """Runs git in directory, as `git -C <directory>` does: $GIT_STACK_GIT if
    set, otherwise the git on PATH. Local object and graph lookups use pygit2
    where it can read the graph Git uses."""

    def __init__(self, directory: str | os.PathLike[str] = ".", *, process_env: ProcessEnv) -> None:
        self.directory = pathlib.Path(directory)
        # What the processes this client starts besides git get on top of os.environ
        # (see ProcessEnv): a new one for a new command, and the command's own for a
        # client it makes (see at).
        self.process_env = process_env
        try:
            timeline = active_timeline.get()
            self._git = Git(
                self.directory,
                program=find_git(GIT_VARIABLE),
                performance=timeline.git if timeline else None,
            )
        except (FileNotFoundError, ValueError) as e:
            # No git on PATH, or on Windows, a batch file.
            raise StackError(str(e)) from e
        self._common_dir: pathlib.Path | None = None
        self._toplevel: pathlib.Path | None = None
        # See _object, is_ancestor and merged_tree: what they've found, for the
        # commits they were asked about.
        self._objects: dict[tuple[str, str], str] = {}
        self._ancestry: dict[tuple[str, str], bool] = {}
        self._merged_trees: dict[tuple[str, str], str | None] = {}
        # See branch_config: whether it has read the config file, and the
        # file's contents when it did (None if there was no file).
        self._config_read = False
        self._config_contents: bytes | None = None
        self._branch_config: dict[tuple[str, str], str] = {}
        self._config: dict[str, list[str | None]] = {}
        # See snapshot: how many snapshot blocks we're in; the refs by full name, the
        # upstreams' refnames they were listed for, and the branch HEAD is on,
        # if it's one of them; `git worktree list --porcelain`'s output,
        # {worktree: the branch a rebase in it is rebasing} and {branch: its
        # reflog's commits}, once read; and {remote: its default branch}. The
        # lock is for commands that read them in several threads.
        self._snapshot_depth = 0
        self._refs: dict[str, Ref] | None = None
        self._has_replacements = False
        self._refs_config: dict[str, list[str | None]] = {}
        self._listed_upstreams: frozenset[str] = frozenset()
        self._head: str | None = None
        self._worktrees: list[Worktree] | None = None
        self._rebasing: dict[pathlib.Path, frozenset[str]] = {}
        self._reflogs: dict[str, tuple[str, ...]] = {}
        self._remote_defaults: dict[str, str | None] = {}
        self._push_defaults: dict[str, frozenset[str] | None] = {}
        self._refs_lock = threading.Lock()
        # Where the stdout of git commands that print to the terminal goes (default:
        # ours), e.g. stderr when our stdout is for --json output.
        self.passthrough_stdout: TextIO | None = None
        # While checks are asked together (see git_stack.evidence), the batch their reads are made in.
        self._evidence = _EvidenceContext()
        # The branch settings a step decided to write, while it's deciding (see deferring_writes).
        self._deferred_writes = _DeferredWrites()
        # The command's Plan that replay and publication join, if there is one (see use_sync_plan).
        self._sync_plan: Plan | None = None
        self._command_plan: Plan | None = None

    @property
    def evidence(self) -> Evidence | None:
        return self._evidence.current

    @evidence.setter
    def evidence(self, current: Evidence | None) -> None:
        self._evidence.current = current

    def plan(self) -> Plan:
        """A Plan that runs git as this client does."""
        return self._command_plan if self._command_plan is not None else Plan(self._git)

    @staticmethod
    def read_together[T](reads: Sequence[Callable[[], T]]) -> list[T]:
        """Each read's answer, where a step (see evidence.stage) asks what they all want in one round
        rather than one round each: each that wants something not answered yet still runs the rest."""
        answers: list[T] = []
        missing = False
        for read in reads:
            try:
                answers.append(read())
            except NeedsEvidence:
                missing = True
        if missing:
            raise NeedsEvidence
        return answers

    def read_each[K, T](self, reads: Mapping[K, tuple[Hashable, Callable[[], Node[T]]]]) -> dict[K, T]:
        """The answer to each read (its evidence key, and its node), leaving out those that fail: in a
        step (see evidence.stage), asked together through its Evidence; else in one execution, in an
        ErrorBoundary, so a failed read isn't run again when the command's plan executes later."""
        if self.evidence is not None:
            found: dict[K, T] = {}
            missing = False
            for name, (key, node) in reads.items():
                try:
                    found[name] = self._read(node(), evidence_key=key)
                except NeedsEvidence:
                    missing = True
                except StackError:
                    continue
            if missing:
                raise NeedsEvidence
            return found
        nodes = {name: node() for name, (_, node) in reads.items()}
        plan = self.plan()
        plan.add(ErrorBoundary(nodes.values()))
        self.execute_plan(plan)
        return {name: node.get() for name, node in nodes.items() if node.done}

    def run_step[T](self, node: Node[T]) -> T:
        """A step of the command (see evidence.stage), added to its plan and executed: its result, or
        its error raised. Under run_command (push's), that's a round of the plan's one execution;
        elsewhere, an execution of the command's plan (docs/plan-port.md, phase D)."""
        plan = self.plan()
        plan.add(node)
        self.execute_plan(plan)
        if node.error is not None:
            with git_errors():
                raise node.error
        return node.get()

    def run_command[T](self, command: Callable[[Plan], T]) -> T:
        """command, a command's work, run with its plan executed once (see git_stack.handoff): command is
        given the plan, which is its command plan while it runs: a read or a write adds its nodes to it and
        executes it, a round of the one execution."""
        previous = self._command_plan
        hand_off = HandOff(self._git)
        self._command_plan = hand_off.handed
        try:
            return hand_off.run(command)
        finally:
            self._command_plan = previous

    def _read[T](self, node: Node[T], *, git: Git | None = None, evidence_key: Hashable | None = None) -> T:
        if self._command_plan is not None:
            if (evidence := self.evidence) is not None:
                assert evidence_key is not None, "a read in a command Plan check needs an evidence key"
                with git_errors():
                    if git is None or git is self._git:
                        return evidence.read(evidence_key, lambda: node, lambda result: cast(T, result))
                    # Another client's read (another worktree, other settings) is that client's node, which only a
                    # stage's ErrorBoundary takes.
                    assert evidence.in_boundary, "a check reads through the command's own client"
                    return evidence.read(evidence_key, lambda: WithGit(git, [node]), lambda _: node.get())
            # Some callers deliberately recover from a failed read. A later
            # checkpoint must never retry it after the repository has changed.
            plan = self._command_plan
            node.on_failure(lambda _: True)
            plan.add(node if git is None or git is self._git else WithGit(git, [node]))
        else:
            plan = self.plan() if git is None else Plan(git)
            plan.add(node)
        self.execute_plan(plan)
        if node.error is not None:
            with git_errors():
                raise node.error
        return node.get()

    def _read_all[T](self, nodes: Sequence[Node[T]]) -> list[T]:
        """Several reads in one execution, as _read makes one, grouped as their classes allow. They run
        inside an ErrorBoundary, so a failed one isn't run again when the command's plan executes later
        (a boundary is done whether or not its body failed)."""
        plan = self.plan()
        plan.add(ErrorBoundary(nodes))
        self.execute_plan(plan)
        for node in nodes:
            if node.error is not None:
                with git_errors():
                    raise node.error
        return [node.get() for node in nodes]

    @contextmanager
    def record_performance(self, recorder: PerformanceRecorder) -> Generator[None]:
        """Send Git events to the command's recorder while it runs."""
        original = self._git.performance
        self._git.performance = recorder
        try:
            yield
        finally:
            self._git.performance = original

    def at(self, directory: str | os.PathLike[str]) -> GitClient:
        """A client for directory (e.g. another worktree) for the same command: it shares this
        one's process_env."""
        return GitClient(directory, process_env=self.process_env)

    def _git_with(
        self,
        *,
        cache: GitCache | None = None,
        literal_history: bool = False,
        config: Mapping[str, str] | None = None,
        backend: Backend = Backend.SMART,
    ) -> Git:
        base = self._git

        def stopping() -> bool:
            # The client it's made from's, whatever that is when asked (git_stack.handoff gives one while a
            # command runs).
            return base.stopping is not None and base.stopping()

        return Git(
            self.directory,
            program=self._git.program,
            performance=self._git.performance,
            cache=cache,
            literal_history=literal_history,
            config=config,
            backend=backend,
            stopping=stopping,
        )

    def stopping(self) -> bool:
        """Whether this client's git starts nothing more: a command handed off, after a Ctrl-C as its plan
        runs (see git_stack.handoff)."""
        stopping = self._git.stopping
        return stopping is not None and stopping()

    def _ran(self, args: tuple[str, ...]) -> None:
        """Forget the ref snapshot if `git <args>`, which just ran, may have
        changed it, whether or not it succeeded."""
        if changes_refs(args):
            worktrees = changes_worktrees(args)
            if worktrees:
                self._git.forget()
            self._forget_refs(worktrees=worktrees)

    def execute_plan(self, plan: Plan, *commands: tuple[str, ...], dry_run: bool = False) -> None:
        """Execute a plan, translating Git failures and invalidating snapshots for its writes."""
        # A step running in a plan (evidence.stage) reads through its Evidence, never by executing.
        assert self.evidence is None or plan is not self._command_plan, "a read in a step must go through its Evidence"
        try:
            with record_phase("plan", "execute"):
                plan.execute(dry_run=dry_run)
        except ExecutionException as failed:
            cause = failed.__cause__
            if isinstance(cause, OperationStopped):
                cause = cause.error
            if isinstance(cause, Exception):
                with git_errors():
                    raise cause from None
            raise
        finally:
            for args in commands:
                self._ran(args)

    def _forget_refs(self, worktrees: bool = True) -> None:
        """Forget the ref snapshot and the reflogs, and unless worktrees is
        false, the worktrees' branches, so a thread reading them meanwhile
        can't then keep what it read from before the change: this waits for a
        thread holding the lock, and the others store what they read only if
        this hasn't replaced their dict meanwhile (see reflog_tips)."""
        with self._refs_lock:
            self._refs = None
            self._objects = {}
            self._reflogs = {}
            if worktrees:
                self._worktrees = None
                self._rebasing = {}

    @property
    def program(self) -> str:
        """The selected Git executable, including any user-supplied wrapper."""
        return self._git.program

    def addressable_push_urls(self, remote: str, urls: Iterable[str]) -> set[str]:
        """The URLs a repair can address without losing named transport settings."""
        self.branch_config(fresh=True)
        # An explicit URL would drop connection and server-command settings
        # attached to the named remote, potentially addressing another repo.
        transport_settings = ("receivepack", "vcs", "proxy", "proxyauthmethod", "mirror")
        if any(config_key(f"remote.{remote}.{key}") in self._config for key in transport_settings):
            return set()
        rules = ("insteadof", "pushinsteadof")
        configured = self._configured_remote_urls(remote, "pushurl") or self._configured_remote_urls(remote, "url")
        if self._ambiguous_push_urls(configured, rules):
            return set()
        return {
            url
            for url in urls
            if not self._url_is_rewritten(url, *rules)
            and config_key(f"remotes.{url}") not in self._config
            and not any(key.startswith(f"remote.{url}.") for key in self._config)
        }

    @contextmanager
    def snapshot(self) -> Generator[None]:
        """Within this, read every local branch's commit and upstream, its
        upstream's commit, and which is checked out (see current_branch), with
        one git call, and read them again only after a git call that may have
        changed them (see changes_refs). A command asks about the same few refs
        over and over, and each git call is slow enough to add up. The
        worktrees' branches (see worktree_of) and branches' reflogs (see
        reflog_tips) are read once too, and forgotten along with the refs
        (the worktrees' branches only after a git call that may move a
        worktree's HEAD; see changes_worktrees), and each remote's default
        branch (see remote_default_branch) is asked once.

        Other remote-tracking branches aren't read (unless there are too many
        upstreams to name), since a clone can have tens of thousands of them;
        they're asked of git as they're needed.

        Changes made meanwhile by anything else, such as another process, or
        a test running git, aren't seen, so a snapshot is only for the length
        of one command, which holds the lock (see StackCore.exclusive) if it
        changes anything. Blocks can nest; the snapshot is forgotten when the
        outermost one ends, along with the library's cache of Git metadata.

        A ref the snapshot doesn't have is still asked of git, which on a
        case-insensitive filesystem (as macOS's and Windows' usually are) can
        find it under a name that differs in case.
        """
        original_git = self._git
        if not self._snapshot_depth:
            self._git = self._git_with(cache=GitCache())
        self._snapshot_depth += 1
        try:
            yield
        finally:
            self._snapshot_depth -= 1
            if not self._snapshot_depth:
                self._git = original_git
                self._forget_refs()
                self._remote_defaults = {}
                self._push_defaults = {}
                self._refs_config = {}
                self._ancestry.clear()

    def forget_snapshot(self) -> None:
        """Within a snapshot, forget the refs, worktrees and reflogs it has
        read, the ancestry found from them, and the branch config, so they're
        read again: for when another process may have changed them since
        (see StackCore.exclusive). The rest is kept: each remote's default
        branch and push destinations, asked of the remotes, and the library's
        cache of where the repository is and its object format.
        Outside a snapshot, it does nothing."""
        if not self._snapshot_depth:
            return
        self._forget_refs()
        self._refs_config = {}
        self._ancestry.clear()
        self._config_read = False

    def _snapshot_refs(self) -> dict[str, Ref] | None:
        """The refs (see snapshot), reading them if they haven't been, or None
        outside a snapshot block."""
        if not self._snapshot_depth:
            return None
        with self._refs_lock:
            if self._refs is None:
                upstreams = self._upstream_refs()
                config = self._config
                # Unless there are too many to name on a command line (Windows
                # limits one to 32767 characters); then list every
                # remote-tracking branch.
                patterns = (
                    upstreams
                    if sum(len(u) + 1 for u in upstreams) <= MAX_UPSTREAM_PATTERNS_LENGTH
                    else ["refs/remotes/"]
                )
                listed = self._read(
                    ForEachRef("refs/heads/", "refs/replace/", *patterns), evidence_key=("snapshot-refs", *patterns)
                )
                head = next((ref.name.removeprefix("refs/heads/") for ref in listed.values() if ref.head), None)
                self._has_replacements = any(ref.startswith("refs/replace/") for ref in listed)
                self._refs = listed
                self._refs_config = config
                self._listed_upstreams, self._head = frozenset(upstreams), head
            return self._refs

    @contextmanager
    def preview_branch_tips(self, tips: Mapping[str, str]) -> Generator[None]:
        """Use predicted tips for local branches in the current snapshot."""
        refs = self._snapshot_refs()
        assert refs is not None
        self._refs = refs | {
            name: replace(refs[name], object=tip)
            for branch, tip in tips.items()
            if (name := f"refs/heads/{branch}") in refs
        }
        try:
            yield
        finally:
            self._refs = refs

    def cacheable_history(self) -> bool:
        """Whether commit IDs describe the same graph across commands."""
        if self._snapshot_refs() is None or self._has_replacements:
            return False
        if {"GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE", "GIT_NAMESPACE"} & os.environ.keys():
            return False
        common = self.common_dir()
        return not ((common / "shallow").exists() or (common / "info" / "grafts").exists())

    def _upstream_refs(self) -> list[str]:
        """The refnames of local branches' upstreams on remotes, as their
        config (branch.<name>.remote and .merge) gives them with the usual
        fetch refspec (refs/remotes/<remote>/<branch>)."""
        config = self.branch_config()
        return sorted(
            {
                f"refs/remotes/{remote}/{merge.removeprefix('refs/heads/')}"
                for (branch, key), remote in config.items()
                if key == "remote"
                and remote != "."
                and (merge := config.get((branch, "merge"), "")).startswith("refs/heads/")
            }
        )

    def common_dir(self) -> pathlib.Path:
        """Where all worktrees share Git metadata."""
        if self._common_dir is None:
            common = self._read(RepositoryPath("git_common_dir"), evidence_key=("common-dir",))
            assert common is not None
            self._common_dir = common
        return self._common_dir

    def branch_config(self, fresh: bool = False) -> dict[tuple[str, str], str]:
        """Every branch.<name>.<key> setting, as {(name, key in lower case): value}.

        Read with one git call, and read again only once the repository's config
        file's contents have changed, which is whenever anything (a git command
        we run, or another process) writes to it, or once we write a setting
        ourselves. Commands look up the same few keys of every tracked branch
        over and over, and each git call is slow enough to add up, while
        reading the file starts no process and costs far less than one. Its
        contents decide, not its inode, mtime and size, which a filesystem that
        reuses inodes and two same-size writes in one timestamp tick could leave
        looking unchanged. With fresh, it's read again regardless, for settings
        in other config files, which the file's contents don't show (see "The
        config cache doesn't see other config files" in docs/issues.md).
        """
        # Before reading, so a write that lands in between is read again next time.
        contents: bytes | None
        try:
            contents = (self.common_dir() / "config").read_bytes()
        except FileNotFoundError:
            # git works without one, as if it were empty.
            contents = None
        if fresh or not self._config_read or contents != self._config_contents:
            branches: dict[tuple[str, str], str] = {}
            entries = self._read(ConfigList(), evidence_key=("config-list",))
            for key, values in entries.items():
                if key.startswith("branch."):
                    # Branch names can contain dots, but keys can't. The last
                    # value wins, as git reads it; a key with none is "".
                    branch, _, name = key.removeprefix("branch.").rpartition(".")
                    branches[branch, name] = values[-1] or ""
            self._config, self._branch_config = entries, branches
            self._config_contents, self._config_read = contents, True
        if (deferred := self._deferred_writes.current) is not None and deferred.required:
            return _with_writes(self._branch_config, deferred.required)
        return self._branch_config

    def config_value(self, key: str) -> str | None:
        """key's value, as `git config --get` gives it (the last, and "" for
        a key with none), or None if it's unset. Read with the branch config
        (see branch_config), so it's no git call of its own, and read again
        when it is: once .git/config changes or git-stack writes a setting."""
        self.branch_config()
        values = self._config.get(config_key(key))
        return None if values is None else values[-1] or ""

    def direct_remote_url(self, remote: str) -> str | None:
        """The configured URL when fetch and push use it without a rewrite."""
        url = self._shared_remote_url(remote)
        return None if url is not None and self._url_is_rewritten(url, "insteadof") else url

    def _shared_remote_url(self, remote: str) -> str | None:
        """A single configured URL that both fetch and push resolve the same way."""
        self.branch_config()
        urls = self._config.get(config_key(f"remote.{remote}.url"), [])
        if len(urls) != 1 or not urls[0] or config_key(f"remote.{remote}.pushurl") in self._config:
            return None
        url = urls[0]
        return None if self._url_is_rewritten(url, "pushinsteadof") else url

    def _url_is_rewritten(self, url: str, *rules: str) -> bool:
        return any(
            prefix is None or url.startswith(prefix)
            for key, prefixes in self._config.items()
            if key.startswith("url.") and key.rpartition(".")[2] in rules
            for prefix in prefixes
        )

    def config_get(self, branch: str, key: str) -> str | None:
        return self.branch_config().get((branch, key.lower())) or None

    def config_set(self, branch: str, key: str, value: str) -> None:
        self._write_configs([ConfigSet(f"branch.{branch}.{key}", value)])

    def config_set_all(self, settings: Iterable[tuple[str, str, str]]) -> None:
        """Set each (branch, key, value) in turn, in one plan execution, stopping at the first that fails."""
        self._write_configs([ConfigSet(f"branch.{branch}.{key}", value) for branch, key, value in settings])

    def config_unset(self, branch: str, key: str, value: str | None = None) -> None:
        """Unset a branch setting, optionally only if it still has the given value."""
        self._write_configs([ConfigUnset(f"branch.{branch}.{key}", value)])

    def _write_configs(self, changes: Sequence[ConfigSet | ConfigUnset], *, optional: bool = False) -> None:
        """Write branch settings in order through one plan execution, as config_writes does. While
        writes are deferred (see deferring_writes), they're kept for the caller to write instead,
        with the optional ones (a cache's) apart."""
        if (deferred := self._deferred_writes.current) is not None:
            (deferred.optional if optional else deferred.required).extend(changes)
            return
        writes = {WriteConfig(change): change for change in changes}
        if not writes:
            return
        plan = self.plan()
        plan.add(ErrorBoundary(writes))
        try:
            plan.execute()
        except ExecutionException as failure:
            # The writes' own outcome was never read: take every one as made.
            self._wrote_configs(list(changes))
            error = failure.failures[failure.node]
            if isinstance(error, NoAnswerError):
                raise StackError(str(error)) from error
            raise error from None
        self._config_writes_done(writes, None)

    def config_writes(self, changes: Sequence[ConfigSet | ConfigUnset], *, optional: bool = False) -> Node[None]:
        """Branch settings written in order, as nodes for a plan: together, retrying while the config
        file is locked; the first that fails leaves the rest unmade, and fails the node (unless they're
        optional, a cache's), after the cache has forgotten what the writes may have changed. They run
        inside an ErrorBoundary, so a failed write isn't run again when the command's plan executes
        later."""
        writes = {WriteConfig(change): change for change in changes}
        return cast(
            "Node[None]",
            Map(functools.partial(self._config_writes_done, writes, optional=optional), ErrorBoundary(writes)),
        )

    def _config_writes_done(
        self, writes: Mapping[WriteConfig, ConfigSet | ConfigUnset], _: object, *, optional: bool = False
    ) -> None:
        # Unless git says it changed nothing (an unset of a setting that isn't
        # there, or of one with several values), assume it changed something.
        # An unset git found nothing for, though the cache has the setting,
        # counts as a change too: the cache may be stale (see _cache_has).
        self._wrote_configs(
            [
                change
                for write, change in writes.items()
                if not write.done
                or (result := write.get()) is ConfigResult.CHANGED
                or (result is ConfigResult.NOT_FOUND and self._cache_has(change.key, change.value))
            ]
        )
        error = next((write.error for write in writes if write.error is not None), None)
        if optional:
            return
        if isinstance(error, NoAnswerError):
            raise StackError(str(error)) from error
        if not isinstance(error, GitError):
            if error is not None:
                raise error
            return
        change = next(change for write, change in writes.items() if write.error is error)
        if isinstance(change, ConfigSet):
            raise StackError(f"git config {change.key} {change.value} failed:\n{error.stderr.strip()}") from error

    def _wrote_configs(self, changed: Sequence[ConfigSet | ConfigUnset]) -> None:
        """Forget what the cache holds that changed may have changed."""
        if changed:
            # The write may not have touched .git/config's contents (e.g.
            # with GIT_CONFIG set, git config writes that file), so the
            # cache wouldn't see it change.
            self._config_read = False
            if any(not change.key.rpartition(".")[2].lower().startswith("stack") for change in changed):
                # It may have changed an upstream. A config write can't
                # move a worktree's HEAD.
                self._forget_refs(worktrees=False)

    @contextmanager
    def deferring_writes(self) -> Generator[DeferredWrites]:
        """Keep the branch settings written in this thread, unwritten, in the list given, for a step that
        decides what to write without writing it (see evidence.stage), whose caller then writes them
        (config_writes). branch_config, and so config_get, sees them in the block as if written; the
        cache is unchanged."""
        previous = self._deferred_writes.current
        self._deferred_writes.current = deferred = DeferredWrites()
        try:
            yield deferred
        finally:
            self._deferred_writes.current = previous

    def _cache_has(self, key: str, value: str | None) -> bool:
        """Whether the cached config has key (with value, if one is given).
        If git found no such setting to unset, it may have been removed behind
        the cache's back (e.g. from the file GIT_CONFIG names), so the cache
        may be stale and is read again. It may not be: the cache also holds
        settings from files `git config --unset` doesn't write (the global,
        system, worktree and included ones)."""
        if not self._config_read:
            return False
        values = self._config.get(config_key(key))
        return values is not None and (value is None or value in values)

    def rev(self, ref: str) -> str | None:
        """The commit ref names, or None if it names none. A local or
        remote-tracking branch's full refname, or a local branch's
        <name>@{upstream}, is looked up in the snapshot, if there is one and
        has it (see snapshot)."""
        return self.revs([ref])[ref]

    def revs(self, refs: Iterable[str]) -> dict[str, str | None]:
        """What rev gives for each of refs, with those the snapshot and the object cache can't answer
        resolved together, in one execution."""
        found: dict[str, str | None] = {}
        asked: dict[str, Peel] = {}
        for ref in dict.fromkeys(refs):
            known = self._known_rev(ref)
            if known is _UNKNOWN:
                asked[ref] = Peel(parse_revision(ref), "commit")
            else:
                found[ref] = cast("str | None", known)
        for ref, commit in zip(asked, self._resolve_all(list(asked.values())), strict=True):
            if commit is not None and is_object_id(ref):
                self._objects[ref, "commit"] = commit
            found[ref] = commit
        return found

    def _known_rev(self, ref: str) -> str | None | object:
        """What rev gives for ref without reading anything, or _UNKNOWN."""
        if not ref:
            return None
        if is_object_id(ref):
            return self._objects.get((ref, "commit"), _UNKNOWN)
        branch = ref.removesuffix("@{upstream}")
        # Only read the snapshot if it could answer, e.g. not for HEAD.
        cacheable = is_branch_name(branch) and (branch != ref or ref.startswith(("refs/heads/", "refs/remotes/")))
        refs = self._snapshot_refs() if cacheable else None
        if refs is not None and ref in refs:
            return refs[ref].object
        if refs is not None and branch != ref and (local := refs.get(f"refs/heads/{branch}")):
            upstream = local.upstream
            if not upstream:
                return None
            if upstream in refs:
                return refs[upstream].object
        return _UNKNOWN

    def tip(self, branch: str) -> str:
        """The commit a local branch points at. Fail if the branch does not exist."""
        if (tip := self.rev(f"refs/heads/{branch}")) is not None:
            return tip
        found = self._read(RevParse(parse_revision(f"refs/heads/{branch}")), evidence_key=("tip", branch))
        if found is None:
            raise StackError(f"git rev-parse --verify refs/heads/{branch} failed:\nneeded a single revision")
        return found

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """Whether the two revisions resolve to commits and one is an ancestor of the other."""
        a, d = self.rev(ancestor), self.rev(descendant)
        if a is None or d is None:
            return False
        if (a, d) in self._ancestry and self._snapshot_depth:
            return self._ancestry[a, d]
        answer = self._is_ancestor(a, d)
        if self._snapshot_depth:
            self._ancestry[a, d] = answer
        return answer

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """`git merge-base --is-ancestor`: false too for a name that names nothing."""
        try:
            return self._read(
                IsAncestor(parse_revision(ancestor), parse_revision(descendant)),
                evidence_key=("ancestor", ancestor, descendant),
            )
        except StackError:
            return False

    def check_ancestry(self, ancestor: str, descendant: str, *, literal_history: bool = False) -> bool:
        """Check ancestry without memoization. Git errors are not a negative answer. With
        literal_history, replace refs, grafts and shallow files are ignored."""
        git = self._git_with(literal_history=True) if literal_history else self._git
        return self._read(
            IsAncestor(parse_revision(ancestor), parse_revision(descendant)),
            git=git,
            evidence_key=("check-ancestry", ancestor, descendant, literal_history),
        )

    def tree(self, rev: str) -> str | None:
        """The tree of the commit rev names, or None if it names none."""
        commit = self.rev(rev)
        return self._object(commit, "tree") if commit is not None else None

    def line_changes(self, base: str | None, ref: str) -> tuple[int, int] | LineCountTrees | None:
        """The trees to count the text changes between, for a batched diff (batch_line_changes)."""
        if not base or (tip := self.rev(ref)) is None or not self.is_ancestor(base, tip):
            return None
        if base == tip:
            return 0, 0
        before_tree, after_tree = self.tree(base), self.tree(tip)
        if before_tree is None or after_tree is None:
            return None
        return LineCountTrees(before_tree, after_tree)

    def batch_line_changes(self, trees: Iterable[LineCountTrees]) -> dict[LineCountTrees, tuple[int, int]]:
        """Count every remaining tree pair with one Git process."""
        pairs = list(dict.fromkeys(trees))
        if not pairs:
            return {}
        plan = self.plan()
        nodes = [
            plan.add(DiffTreeNode((pair.before, pair.after), output="numstat", ignore_submodules=True))
            for pair in pairs
        ]
        self.execute_plan(plan)
        changes = [node.get() for node in nodes]
        # Binary files have no counts.
        return {
            pair: (
                sum(change.added or 0 for change in found),
                sum(change.removed or 0 for change in found),
            )
            for pair, found in zip(pairs, changes, strict=True)
        }

    def first_subject(self, base: str, branch: str) -> str | None:
        """The first subject Git displays for commits on branch since base."""
        commits = self.commits(f"refs/heads/{branch}", [base], reverse=True)
        return commits[0].subject if commits else None

    def first_named_blob(self, ref: str, directories: Sequence[str], names: Collection[str]) -> str | None:
        """Read the first matching blob in the given top-level directories, in Git tree order."""
        try:
            root = self._read(LsTree(Peel(parse_revision(ref), "tree")), evidence_key=("root-tree", ref))
        except StackError:
            return None
        subtrees = {entry.path: entry.id for entry in root if entry.type == "tree"}
        for directory in directories:
            entries = root
            if directory:
                tree = subtrees.get(directory)
                if tree is None:
                    continue
                try:
                    entries = self._read(LsTree(tree), evidence_key=("ls-tree", tree))
                except StackError:
                    continue
            for entry in entries:
                if entry.type == "blob" and entry.path.lower() in names:
                    result = self._read(ReadObject(entry.id, "blob"), evidence_key=("blob", entry.id))
                    if result is None:
                        raise StackError(f"git could not read blob {entry.id}")
                    return decode(result[1]).strip()
        return None

    def _object(self, object_id: str, kind: Literal["commit", "tree"]) -> str | None:
        """Resolve an object by type, caching results until the next ref change."""
        if (known := self._objects.get((object_id, kind))) is not None:
            return known
        found = self._resolve(Peel(parse_revision(object_id), kind))
        if found is not None:
            self._objects[object_id, kind] = found
        return found

    def _resolve(self, rev: Peel) -> str | None:
        """Resolve a revision."""
        return self._read(RevParse(rev), evidence_key=("resolve", rev))

    def _resolve_all(self, revs: Sequence[Peel]) -> list[str | None]:
        """Resolve revisions together, as _resolve resolves one."""
        if len(revs) <= 1:
            return [self._resolve(rev) for rev in revs]
        if self._command_plan is not None and (evidence := self.evidence) is not None:
            return evidence.read_all([(("resolve", rev), functools.partial(RevParse, rev), _same) for rev in revs])
        return self._read_all([RevParse(rev) for rev in revs])

    def author_email(self) -> str | None:
        """The email address git authors commits with, or None if it has none."""
        ident = self._read(Var("GIT_AUTHOR_IDENT"), evidence_key=("author-ident",)) or ""
        start, end = ident.find("<"), ident.rfind(">")
        if not 0 <= start < end:
            return None
        return ident[start + 1 : end] or None

    def current_branch(self) -> str | None:
        """The branch checked out in this worktree, or None if HEAD is
        detached. Read from the snapshot if there is one and HEAD is on a
        branch that has a commit; an unborn one isn't a ref yet."""
        if self._snapshot_refs() is not None and self._head is not None:
            return self._head
        name = self._read(SymbolicRef("HEAD"), evidence_key=("current-branch",))
        return name.removeprefix("refs/heads/") if name is not None and name.startswith("refs/heads/") else None

    def local_branch_exists(self, name: str) -> bool:
        if (refs := self._snapshot_refs()) is not None and f"refs/heads/{name}" in refs:
            return True
        return f"refs/heads/{name}" in self._read(ForEachRef(f"refs/heads/{name}"), evidence_key=("local-branch", name))

    def local_branches(self) -> set[str]:
        if (refs := self._snapshot_refs()) is not None:
            return {ref.removeprefix("refs/heads/") for ref in refs if ref.startswith("refs/heads/")}
        return {
            ref.removeprefix("refs/heads/")
            for ref in self._read(ForEachRef("refs/heads"), evidence_key=("local-branches",))
        }

    def switch(self, branch: str) -> None:
        plan = self.plan()
        plan.add(Switch(branch, warn_ambiguous_refs=False))
        self.execute_plan(plan, ("switch",))

    def operation_in_progress(self) -> bool:
        """Whether a rebase, cherry-pick, revert or merge has stopped and is
        waiting for the user.

        A cherry-pick (or revert) of several commits that stopped before
        changing anything (e.g. because of an untracked file in the way) leaves
        only its sequencer state behind, not CHERRY_PICK_HEAD.
        """
        names = ("rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "MERGE_HEAD")
        if (evidence := self.evidence) is not None:
            found = evidence.read_all(
                [(("git-path", name), functools.partial(RepositoryPath, "git_path", name), _same) for name in names]
            )
        else:
            plan = self.plan()
            paths = [plan.add(RepositoryPath("git_path", name)) for name in names]
            self.execute_plan(plan)
            found = [node.get() for node in paths]
        return any(path is not None and path.exists() for path in found)

    def has_conflicts(self) -> bool:
        """Whether the index has unmerged paths, i.e. a merge stopped on a
        conflict, anywhere in the worktree, even with diff.relative set."""
        return any(isinstance(entry, Unmerged) for entry in self._status(StatusNode()).entries)

    def _status(self, node: StatusNode) -> Status:
        plan = self.plan()
        plan.add(node)
        self.execute_plan(plan)
        return node.get()

    def worktree_of(self, branch: str, *, fresh: bool = False) -> pathlib.Path | None:
        """The path of the worktree branch is checked out in, if any, or that a
        rebase of branch is in progress in. The rebase detaches that worktree's
        HEAD, so `git worktree list` doesn't show the branch."""
        for worktree in self._worktree_list(fresh=fresh):
            if worktree.branch == f"refs/heads/{branch}" or (
                worktree.detached and branch in self.rebasing_in(worktree.path)
            ):
                return worktree.path
        return None

    def _worktree_list(self, *, fresh: bool = False) -> list[Worktree]:
        """`git worktree list`'s worktrees, read once per snapshot."""
        if not self._snapshot_depth:
            return self._read(WorktreeList(), evidence_key=("worktree-list",))
        with self._refs_lock:
            if fresh or self._worktrees is None:
                self._worktrees = self._read(WorktreeList(), evidence_key=("worktree-list",))
            return self._worktrees

    def rebasing_in(self, worktree: pathlib.Path) -> frozenset[str]:
        """The branches a rebase in progress in worktree is rebasing, or will move as it
        passes them (`--update-refs`), if any, found once per snapshot."""
        rebasing = self._rebasing
        if self._snapshot_depth and worktree in rebasing:
            return rebasing[worktree]
        branch = self._read_rebasing(worktree)
        with self._refs_lock:
            # As in reflog_tips.
            if self._snapshot_depth and self._rebasing is rebasing:
                rebasing[worktree] = branch
        return branch

    def _read_rebasing(self, worktree: pathlib.Path) -> frozenset[str]:
        try:
            git_dir = self._read(
                RepositoryPath("git_dir"), git=self.at(worktree)._git, evidence_key=("worktree-git-dir", worktree)
            )
            assert git_dir is not None
        except StackError:  # e.g. the worktree was deleted without `git worktree remove`
            return frozenset()
        for name in ("rebase-merge", "rebase-apply"):
            directory = pathlib.Path(git_dir) / name
            try:
                head = (directory / "head-name").read_text(encoding="utf-8").strip()
            except OSError:
                continue
            branches: set[str] = {head} if head.startswith("refs/heads/") else set()
            try:
                # With --update-refs, three lines for each branch it will move as it passes: the ref,
                # the commit it was at, and where it moved to (zeros until git does, when it finishes).
                lines = (directory / "update-refs").read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            branches.update(line for line in lines if line.startswith("refs/heads/"))
            return frozenset(ref.removeprefix("refs/heads/") for ref in branches)
        return frozenset()

    def other_worktree_of(self, branch: str, *, fresh: bool = False) -> pathlib.Path | None:
        """The path of the worktree branch is checked out (or being rebased) in,
        if that isn't this one. git won't check out, rebase or delete a branch
        that's checked out or being rebased elsewhere."""
        path = self.worktree_of(branch, fresh=fresh)
        if path is None or same_file(path, self.toplevel()):
            return None
        return path

    def upstream_gone(self, branch: str) -> bool:
        """Whether branch has an upstream that no longer exists, e.g. after
        `git fetch --prune` saw it deleted."""
        if (refs := self._snapshot_refs()) is not None:
            local = refs.get(f"refs/heads/{branch}")
            upstream = local.upstream if local is not None else ""
            if not upstream or upstream in refs:
                return False
            # Unless it wasn't listed, as with an unusual fetch refspec.
            if upstream.startswith("refs/heads/") or upstream in self._listed_upstreams:
                return True
        found = self._read(ForEachRef(f"refs/heads/{branch}", track=True), evidence_key=("upstream-gone", branch)).get(
            f"refs/heads/{branch}"
        )
        return found is not None and found.track is not None and found.track.gone

    def remotes(self) -> list[str]:
        return list(self._read(Remote(fetch_urls=False, push_urls=False), evidence_key=("remotes",)))

    def tracks_same_name(self, branch: str, remote: str) -> bool:
        """Whether branch's upstream is the branch of the same name on remote,
        which is how `git stack push` (or `git push -u`) sets it up."""
        return (
            self.config_get(branch, "remote") == remote and self.config_get(branch, "merge") == f"refs/heads/{branch}"
        )

    def upstream_is_at_tip(self, branch: str) -> bool:
        """Whether the ref snapshot proves that the branch and its upstream match."""
        self.branch_config()
        refs = self._snapshot_refs()
        if refs is None or self._refs_config != self._config:
            return False
        local = refs.get(f"refs/heads/{branch}")
        upstream = refs.get(local.upstream) if local is not None else None
        return upstream is not None and local is not None and upstream.object == local.object

    def has_branch_upstream(self, branch: str, remote: str) -> bool:
        """Whether branch's upstream is a branch on remote that git resolves to
        its remote-tracking branch, rather than config that only names remote
        (e.g. with a merge ref that isn't a branch, which git ignores)."""
        ref = self.config_get(branch, "merge")
        if self.config_get(branch, "remote") != remote or ref is None or not ref.startswith("refs/heads/"):
            return False
        expected = f"refs/remotes/{remote}/{ref.removeprefix('refs/heads/')}"
        if (refs := self._snapshot_refs()) is not None:
            local = refs.get(f"refs/heads/{branch}")
            upstream = refs.get(expected)
            # rev-parse dereferences symbolic refs and fails if the upstream is missing.
            # A fetch-refspec edit can change the mapping without moving any refs.
            fetch_key = config_key(f"remote.{remote}.fetch")
            if (
                local is not None
                and local.upstream == expected
                and upstream is not None
                and not upstream.symref
                and self._refs_config.get(fetch_key) == self._config.get(fetch_key)
            ):
                return True
        try:
            upstream = self._read(
                RevParse(Upstream(branch), symbolic_full_name=True), evidence_key=("upstream-full-name", branch)
            )
        except StackError:
            return False
        return upstream == expected

    def remote_branch_name(self, branch: str, remote: str) -> str:
        """The configured branch name on remote, or branch if it has no such upstream."""
        ref = self.config_get(branch, "merge")
        if self.config_get(branch, "remote") == remote and ref and ref.startswith("refs/heads/"):
            return ref.removeprefix("refs/heads/")
        return branch

    def toplevel(self) -> pathlib.Path:
        """The top directory of the worktree directory is in."""
        if self._toplevel is None:
            top = self._read(RepositoryPath("show_toplevel"), evidence_key=("toplevel",))
            if top is None:
                raise StackError("git rev-parse --show-toplevel failed:\nthis operation must be run in a work tree")
            self._toplevel = top
        return self._toplevel

    def remote_default_branch(self, remote: str, *, known: str | None = None) -> str | None:
        """The branch remote's HEAD points at on the server, or None if it can't
        be asked or its HEAD isn't a branch.

        Asked once per snapshot unless the caller already knows the answer
        from the server. The local refs/remotes/<remote>/HEAD can be stale.
        """
        if self._snapshot_depth and remote in self._remote_defaults:
            return self._remote_defaults[remote]
        default = known if known is not None else self._ask_remote_default_branch(remote)
        if self._snapshot_depth:
            self._remote_defaults[remote] = default
        return default

    def _ask_remote_default_branch(self, remote: str) -> str | None:
        try:
            return self._default_from_heads(
                self._read(LsRemote(remote, ["HEAD"], symrefs=True), evidence_key=("remote-head-probe", remote))
            )
        except StackError:
            return None

    @staticmethod
    def _default_from_heads(found: RemoteRefs) -> str | None:
        target = found.symrefs.get("HEAD", "")
        return target.removeprefix("refs/heads/") if target.startswith("refs/heads/") else None

    def protected_push_defaults(self, remote: str, *, known: str | None = None) -> frozenset[str] | None:
        """Resolve the update guard's pinned or discovered defaults for this destination."""
        setting = "stack.protectDefaultBranch"
        if self.config_value(setting) is not None and self.config_bool(setting) is False:
            return frozenset()
        pins = self._config.get(config_key(f"remote.{remote}.stackDefaultBranch"), [])
        if pins:
            return frozenset(pin for pin in pins if pin) if all(pins) else None

        key = f"remote.{remote}.stackDefaultBranchCache"
        identity = self.push_default_identity(remote)
        if identity is None:
            return self.push_default_branches(remote, known=known)
        with suppress(ValueError):
            cached: object = json.loads(self.config_value(key) or "null")
            if isinstance(cached, dict):
                entry = cast("dict[str, object]", cached)
                branches = entry.get("branches")
                if entry.get("destination") == identity and isinstance(branches, list):
                    values = cast("list[object]", branches)
                    names = tuple(b for b in values if isinstance(b, str) and b)
                    if names and len(names) == len(values) and (known is None or known in names):
                        return frozenset(names)

        defaults = self.push_default_branches(remote, known=known)
        if defaults is not None:
            # This is a cache: a busy config lock should not prevent an otherwise safe push.
            with suppress(StackError):
                self._write_configs(
                    [ConfigSet(key, json.dumps({"destination": identity, "branches": sorted(defaults)}))],
                    optional=True,
                )
        return defaults

    def push_default_identity(self, remote: str) -> str | None:
        """Fingerprint effective URLs without storing them, since they can contain credentials."""
        urls = self._configured_remote_urls(remote, "url")
        explicit = self._configured_remote_urls(remote, "pushurl")
        if self._ambiguous_push_urls(urls + explicit, ("insteadof", "pushinsteadof")):
            return None
        shared = self._shared_remote_url(remote)
        if shared is not None:
            rewrites = tuple(
                (key, values)
                for key, values in self._config.items()
                if key.startswith("url.")
                and key.endswith(".insteadof")
                and any(shared.startswith(prefix or "") for prefix in values)
            )
            endpoints = ("shared", shared, rewrites)
        else:
            try:
                found = self._read(Remote(remote), evidence_key=("remote", remote))[remote]
            except StackError, KeyError:
                return None
            if not found.fetch or not found.push:
                return None
            endpoints = ("distinct", found.fetch, found.push)
        return hashlib.sha256(json.dumps(endpoints).encode()).hexdigest()

    def push_default_branches(self, remote: str, *, known: str | None = None) -> frozenset[str] | None:
        """Protect the fetch default and every distinct push destination's default."""
        if self._snapshot_depth and remote in self._push_defaults:
            return self._push_defaults[remote]
        if self._shared_remote_url(remote) is not None:
            default = self.remote_default_branch(remote, known=known)
            defaults = frozenset({default}) if default is not None else None
        else:
            defaults = self._push_destination_defaults(remote, known=known)
        if self._snapshot_depth:
            self._push_defaults[remote] = defaults
        return defaults

    def push_urls(self, remote: str) -> tuple[str, ...]:
        """The effective push URLs for a remote."""
        shared_url = self._shared_remote_url(remote)
        # The main config file can stay unchanged when an include or worktree
        # config changes, even during a restack hook. Ask Git in those cases.
        separate_config = any(
            key in ("include.path", "extensions.worktreeconfig") or key.startswith("includeif.") for key in self._config
        )
        return self._resolved_push_urls(remote) if shared_url is None or separate_config else (shared_url,)

    def configured_push_urls(self, remote: str) -> list[str]:
        """Original destinations, for host identity behind an insteadOf transport rewrite."""
        explicit = self._configured_remote_urls(remote, "pushurl")
        return explicit or [
            url
            for url in self._configured_remote_urls(remote, "url")
            if not self._url_is_rewritten(url, "pushinsteadof")
        ]

    def _resolved_push_urls(self, remote: str) -> tuple[str, ...]:
        try:
            return self._read(Remote(remote, fetch_urls=False), evidence_key=("remote-push-urls", remote))[remote].push
        except StackError as error:
            if isinstance(error.__cause__, GitError):
                return ()
            raise

    def _push_destination_defaults(self, remote: str, *, known: str | None) -> frozenset[str] | None:
        push_urls = self._resolved_push_urls(remote)
        if not push_urls:
            return None
        urls = self._configured_remote_urls(remote, "url")
        explicit = self._configured_remote_urls(remote, "pushurl")
        rules = ("insteadof",) if explicit else ("insteadof", "pushinsteadof")
        if len(push_urls) > 1 and self._ambiguous_push_urls(explicit or urls, rules):
            return None
        fetch_url = urls[0] if urls else None
        if fetch_url is not None and self._url_is_rewritten(fetch_url, "insteadof"):
            fetch_url = None
        distinct = [url for url in dict.fromkeys(push_urls) if url != fetch_url]
        if self.evidence is not None:
            # In a step, every probe is asked in one round.
            default, *branches = self.read_together(
                [functools.partial(self.remote_default_branch, remote, known=known)]
                + [functools.partial(self._default_at_resolved_url, url) for url in distinct]
            )
            return self._combine_defaults(default, branches)
        if self._command_plan is not None or not distinct or (len(distinct) == 1 and known is not None):
            default = self.remote_default_branch(remote, known=known)
            return self._combine_defaults(default, map(self._default_at_resolved_url, distinct))
        # The transports can wait independently. Keep fetch errors first and
        # join every probe before releasing the ref snapshot or publishing.
        with ThreadPoolExecutor(max_workers=min(4, len(distinct))) as pool:
            probes = [pool.submit(self._default_at_resolved_url, url) for url in distinct]
            default = self.remote_default_branch(remote, known=known)
            return self._combine_defaults(default, (probe.result() for probe in probes))

    @staticmethod
    def _combine_defaults(default: str | None, branches: Iterable[str | None]) -> frozenset[str] | None:
        if default is None:
            return None
        defaults = {default}
        for branch in branches:
            if branch is None:
                return None
            defaults.add(branch)
        return frozenset(defaults)

    def _configured_remote_urls(self, remote: str, setting: str) -> list[str]:
        """Configured URLs after the last empty value clears the list."""
        urls: list[str] = []
        for url in self._config.get(config_key(f"remote.{remote}.{setting}"), []):
            if url:
                urls.append(url)
            else:
                urls.clear()
        return urls

    def _ambiguous_push_urls(self, configured: list[str], rules: tuple[str, ...]) -> bool:
        """Git separates URLs with newlines and leaves newlines in URLs unescaped."""
        return any("\n" in url for url in configured) or any(
            key.startswith("url.")
            and "\n" in key
            and key.rpartition(".")[2] in rules
            and any(url.startswith(prefix or "") for prefix in prefixes for url in configured)
            for key, prefixes in self._config.items()
        )

    def _default_at_resolved_url(self, url: str) -> str | None:
        # Git has already applied the URL rewrite for the push. A single
        # rewrite from a temporary name avoids applying a second rule, and
        # keeps credentials in the URL out of the command line.
        probe = f"git-stack-probe-{uuid.uuid4().hex}"
        git = self._git_with(config={f"url.{url}.insteadOf": probe})
        try:
            heads = self._read(LsRemote(probe, ["HEAD"], symrefs=True), git=git, evidence_key=("default-at-url", url))
        except StackError as error:
            if isinstance(error.__cause__, GitError):
                return None
            raise
        return self._default_from_heads(heads)

    def remote_branch(self, branch: str) -> tuple[str, str, str] | None:
        """Return (remote, ref, tip) for branch's upstream on a remote, or None."""
        remote = self.config_get(branch, "remote")
        ref = self.config_get(branch, "merge")
        tip = self.rev(f"{branch}@{{upstream}}")
        if not remote or remote == "." or not ref or tip is None:
            return None
        return remote, ref, tip

    def delete_remote_branch(self, remote: str, ref: str, tip: str, no_verify: bool = False) -> bool:
        """Delete ref on remote, failing if it no longer points at tip."""
        if self._command_plan is not None:
            return ref in self.delete_remote_branches(remote, {ref: tip}, no_verify=no_verify)
        try:
            result = self._push_updates(remote, [PushUpdate(ref, None, lease=tip)], atomic=False, no_verify=no_verify)
        except StackError as error:
            self._show_push_error(error)
            return False
        self._print(result)
        return result.returncode == 0

    def delete_remote_branches(self, remote: str, leases: Mapping[str, str], *, no_verify: bool) -> set[str]:
        """Delete independent refs in a leased, non-atomic push and return confirmed deletions."""
        destination_count = len(self.push_urls(remote))
        plan = self.plan()
        pushes = {
            ref: Push(remote, PushUpdate(ref, None, lease=tip), atomic=False, no_verify=no_verify)
            for ref, tip in leases.items()
        }
        plan.add(ErrorBoundary(pushes.values()))
        self.execute_plan(plan, ("push",))
        shown: set[int] = set()
        deleted: set[str] = set()
        for ref, push in pushes.items():
            error = push.error
            report = push.get() if push.done else None
            result = (
                report.result if report is not None else error.result if isinstance(error, PushRejectedError) else None
            )
            if result is not None:
                if id(result) not in shown:
                    shown.add(id(result))
                    self._print(result)
                if (
                    report is not None
                    and report.destinations
                    and (result.returncode == 0 or len(report.destinations) == destination_count)
                    and all(
                        destination.done
                        and any(
                            update.status in (PushStatus.DELETED, PushStatus.UP_TO_DATE) for update in destination.refs
                        )
                        for destination in report.destinations
                    )
                ):
                    deleted.add(ref)
            elif isinstance(error, GitError) and id(error) not in shown:
                shown.add(id(error))
                self._print_stdout(without_report(error.stdout or ""))
                print(error.stderr, end="", file=sys.stderr)
            elif error is not None and not isinstance(error, GitError):
                raise error
        return deleted

    def fetch_plan(self, remotes: Iterable[str], *, plan: Plan | None = None) -> Plan:
        if plan is None:
            plan = self.plan()
        for remote in remotes:
            plan.add(
                Fetch(remote, prune=True, write_fetch_head=True, inherit_output=True, stdout=self.passthrough_stdout)
            )
        return plan

    def fetch(self, remote: str, *, plan: Plan | None = None) -> None:
        plan = self.fetch_plan([remote], plan=plan)
        try:
            self.execute_plan(plan, ("fetch",))
        except StackError as e:
            raise StackError(f"fetching {remote} failed") from e

    def reflog_tips(self, branch: str) -> list[str]:
        """Every commit branch has pointed at, as far back as its reflog goes.
        Read once per snapshot, and forgotten with the refs (moving a branch
        adds to its reflog)."""
        reflogs = self._reflogs
        if self._snapshot_depth and (known := reflogs.get(branch)) is not None:
            return list(known)
        tips = [entry.id for entry in self._reflog(branch)]
        with self._refs_lock:
            # Unless _forget_refs, which replaces the dict, ran meanwhile.
            if self._snapshot_depth and self._reflogs is reflogs:
                reflogs[branch] = tuple(tips)
        return tips

    def finished_rebase(self, branch: str, before: str, onto: str) -> bool:
        """Whether the branch reflog records a rebase onto onto since before."""
        finished = False
        for entry in self._reflog(branch):
            if entry.id == before:
                return finished
            if entry.message == f"rebase (finish): refs/heads/{branch} onto {onto}":
                finished = True
        return False

    def _reflog(self, branch: str) -> list[ReflogEntry]:
        """branch's reflog, newest first; none if it has none, or no such branch."""
        try:
            return self._read(Reflog(f"refs/heads/{branch}"), evidence_key=("reflog", branch))
        except StackError:
            return []

    def conflicts(self, branch: str, target: str) -> bool:
        """Whether merging branch into target would conflict. In an evidence run it shares its merge with
        `merged_tree`'s, which asks the same pair of commits, in the same order."""
        result = self._merge_tree_result(target, branch)
        if result.error is not None:
            raise StackError(
                f"git merge-tree {target} {branch} failed:\n{result.error.stderr.strip()}"
            ) from result.error
        # merge-tree's no (1) is a conflict.
        return not result.clean

    def contained_in(self, branch: str, target: str) -> bool:
        """Whether merging branch into target would change nothing.

        This is true after a squash merge even though none of branch's commits are
        in target's history. False if target names no commit.
        """
        tree = self.tree(target)
        if tree is None:
            return False
        branch_tree = self.tree(branch)
        if branch_tree is not None and self.is_ancestor(branch, target):
            return True
        if branch_tree is not None and self.is_ancestor(target, branch):
            return branch_tree == tree
        return self.merged_tree(target, branch) == tree

    def merged_tree(self, ours: str, theirs: str) -> str | None:
        """The tree merging theirs into ours gives, or None if it conflicts (or
        either names no commit). Within a snapshot (see is_ancestor), asked
        once for the same two commits."""
        if not self._snapshot_depth:
            return self._merge_tree(ours, theirs)
        a, b = self.rev(ours), self.rev(theirs)
        if a is None or b is None:
            return None
        if (a, b) not in self._merged_trees:
            self._merged_trees[a, b] = self._merge_tree(a, b)
        return self._merged_trees[a, b]

    def _merge_tree(self, ours: str, theirs: str) -> str | None:
        result = self._merge_tree_result(ours, theirs)
        return result.tree if result.clean else None

    def _merge_tree_result(self, ours: str, theirs: str) -> MergeTreeResult:
        # A conflict check and a containment check can ask about the same commits, so they share one key:
        # the two full ids. Without a command plan `_read` has no evidence of its own, so ask it here.
        key = ("merge-tree", ours, theirs)
        if (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(
                key,
                lambda: MergeTreeNode((ours, theirs)),
                lambda result: cast(MergeTreeResult, result),
            )
        return self._read(MergeTreeNode((ours, theirs)), evidence_key=key)

    def config_text(self, key: str) -> str:
        """key's value, or "" if it's unset or can't be read: git config --get, which fails quietly."""
        try:
            return self._read(ConfigValue(key), evidence_key=("config-value", key)) or ""
        except StackError:
            return ""

    def config_int(self, key: str) -> int:
        """key's value as an integer (with git's suffixes, e.g. 1k), or 0 if it's unset or isn't one."""
        try:
            return self._read(ConfigValue(key).as_int(default=0), evidence_key=("config-int", key))
        except StackError:
            return 0

    def config_bool(self, key: str) -> bool | None:
        """key's value as git reads a boolean, or None if it's unset or isn't one."""
        try:
            return self._read(TypedConfig[bool | None](key, "bool", None), evidence_key=("config-bool", key))
        except StackError:
            return None

    def color_enabled(self, key: str, *, tty: bool) -> bool:
        """Whether git's color settings (key, color.ui) say to color, given whether output is a terminal."""
        try:
            return self._read(ConfigColorbool(key, stdout_is_tty=tty), evidence_key=("colorbool", key, tty))
        except StackError:
            return False

    def fetch_refs(self, remote: str, refs: Sequence[str], *, plan: Plan | None = None, dry_run: bool = False) -> None:
        """Fetch refs without touching FETCH_HEAD, ignoring a failure."""
        fetch = Fetch(remote, (FetchRefspec(ref) for ref in refs))
        # A later live checkpoint would rerun a previewed Fetch as a write.
        if plan is None or dry_run:
            plan = self.plan()
            plan.add(fetch)
        else:
            plan.add(ErrorBoundary([fetch]))
        with suppress(StackError):
            self.execute_plan(plan, ("fetch",), dry_run=dry_run)
            if fetch.error is not None:
                with git_errors():
                    raise fetch.error

    def fetch_url(self, remote: str) -> str:
        """The URL remote is fetched from, as git rewrites it, or "" if there's no such remote."""
        try:
            return self._read(Remote(remote, push_urls=False), evidence_key=("remote-fetch-urls", remote))[
                remote
            ].fetch[0]
        except StackError, KeyError, IndexError:
            return ""

    def create_branch(self, name: str, start: str | None = None) -> None:
        """Create the branch name at start (HEAD's commit by default), with no upstream."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, create=CreateBranch(name, parse_revision(start) if start else Head(), track=False))

    def switch_create(self, name: str, start: str | None = None) -> None:
        """Create the branch name at start (HEAD's commit by default), with no upstream, and switch to it."""
        self._ran(("switch",))
        with git_errors():
            switch(self._git, create=CreateBranch(name, parse_revision(start) if start else Head(), track=False))

    def create_tracking_branch(self, name: str, start: str) -> None:
        """Create the branch name at start, a remote-tracking branch, which it tracks."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, create=CreateBranch(name, parse_revision(start), track=True))

    def set_upstream(self, name: str, upstream: str) -> None:
        """Make upstream, a remote-tracking branch, name's upstream."""
        plan = self.plan()
        plan.add(BranchSetUpstream(SetUpstream(name, upstream)))
        self.execute_plan(plan, ("branch",))

    def unset_upstream(self, name: str) -> None:
        """Give name no upstream."""
        plan = self.plan()
        plan.add(BranchSetUpstream(SetUpstream(name, None)))
        self.execute_plan(plan, ("branch",))

    def move_branch(self, old: str, new: str) -> None:
        """Rename the branch old to new, with its settings."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, move=MoveBranch(old, new))

    def fork_point(self, parent_ref: str, branch_ref: str) -> str | None:
        """Where branch_ref forked from parent_ref, as its reflog tells, or None if it can't be told."""
        try:
            found = self._read(
                ForkPoint(parse_revision(parent_ref), parse_revision(branch_ref)),
                evidence_key=("fork-point", parent_ref, branch_ref),
            )
        except StackError:
            return None
        return found if isinstance(found, str) else None

    def independent(self, commits: Sequence[str]) -> list[str]:
        """Those of commits that aren't ancestors of another."""
        found = self._read(
            Independent(*(parse_revision(c) for c in commits)), evidence_key=("independent", tuple(commits))
        )
        return list(found)

    def revert(self, commits: Sequence[str]) -> bool:
        """Revert commits, with git's output going to the terminal. Whether it finished."""
        try:
            with git_errors():
                revert(
                    self._git,
                    *(parse_revision(c) for c in commits),
                    inherit_output=True,
                    stdout=self.passthrough_stdout,
                )
        except StackError:
            return False
        finally:
            self._ran(("revert",))
        return True

    def remote_head(self, remote: str) -> str:
        """The remote-tracking branch remote's HEAD names (origin/main), or "" if it names none."""
        try:
            return (
                self._read(SymbolicRef(f"refs/remotes/{remote}/HEAD", short=True), evidence_key=("remote-head", remote))
                or ""
            )
        except StackError:
            return ""

    def switch_visible(self, branch: str) -> bool:
        """Switch to branch, with git's output going to the terminal. Whether it did."""
        self._ran(("switch",))
        try:
            with git_errors():
                switch(
                    self._git_with(config=AMBIGUOUS_REFS_OFF),
                    branch,
                    quiet=True,
                    inherit_output=True,
                    stdout=self.passthrough_stdout,
                )
        except StackError:
            return False
        return True

    def valid_branch_name(self, name: str) -> bool:
        """Whether name can name a branch."""
        with git_errors():
            return check_ref_format(self._git, name)

    def remote_heads(self, remote: str, refs: Iterable[str]) -> set[str]:
        """Which of refs (full names of branches) remote has."""
        wanted = list(refs)
        found = self._read(
            LsRemote(remote, wanted, heads=True), evidence_key=("remote-heads", remote, tuple(wanted))
        ).refs
        return {ref for ref in found if ref in wanted}

    def fetch_into(self, remote: str, refs: Mapping[str, str]) -> None:
        """Fetch each of refs, a ref of remote, into the local ref it maps to, without touching FETCH_HEAD."""
        plan = self.plan()
        plan.add(Fetch(remote, (FetchRefspec(source, destination) for source, destination in refs.items())))
        self.execute_plan(plan, ("fetch",))

    def refs_between(self, prefix: str, merged: str, not_merged: str) -> dict[str, str]:
        """{ref: its commit} for each ref under prefix that's merged into merged but not into not_merged."""
        found = self._read(
            ForEachRef(prefix, merged=parse_revision(merged), no_merged=parse_revision(not_merged)),
            evidence_key=("refs-between", prefix, merged, not_merged),
        )
        return {name: ref.object for name, ref in found.items()}

    def push_updates(self, leases: Sequence[str], refspecs: Sequence[str]) -> list[PushUpdate]:
        """What `git push <remote> <refspecs>` with each of leases (`--force-with-lease=<ref>:<commit>`,
        in the order of refspecs) changes: the refspec `<source>:<ref>` (`:<ref>` deletes it), or a branch's
        own name, which is that branch pushed to its own name."""
        updates: list[PushUpdate] = []
        for lease, refspec in zip(leases, refspecs, strict=True):
            _, _, old = lease.rpartition(":")
            source, separator, target = refspec.partition(":")
            if not separator:
                source = target = f"refs/heads/{source}"
            updates.append(PushUpdate(target, parse_revision(source) if source else None, lease=old))
        return updates

    def preview_push(self, plan: Plan, remote: str, leases: Sequence[str], refspecs: Sequence[str]) -> PushResult:
        report = plan.add(_PreviewPush(remote, self.push_updates(leases, refspecs)))
        self.execute_plan(plan, dry_run=True)
        return report.get()

    @contextmanager
    def use_sync_plan(self, plan: Plan) -> Generator[None]:
        """Append replay and publication to the command's existing Plan."""
        previous = self._sync_plan
        self._sync_plan = plan
        try:
            yield
        finally:
            self._sync_plan = previous

    def _push_updates(
        self,
        remote: str,
        updates: Sequence[PushUpdate],
        *,
        atomic: bool,
        no_verify: bool,
        set_upstream: bool = False,
    ) -> PushResult:
        """Make updates with a Plan of Push nodes, which run as one `git push`, and give git's whole report
        of it, as a rejected push gives it too (its returncode isn't 0). Git's own output is captured
        (a plan's gits may run at once), so it comes when the push ends, not as it runs. Any other failure
        is a StackError.

        The pushes run inside an ErrorBoundary, which is done whether or not they fail, so a command's
        plan executed again later doesn't push a second time."""
        # git's argument limit can split a non-atomic push into several gits, each reporting its own part.
        assert atomic or len(updates) == 1, "a non-atomic push of several updates would report only part"
        plan = self._sync_plan if self._sync_plan is not None else self.plan()
        pushes = [
            Push(remote, update, atomic=atomic, no_verify=no_verify, set_upstream=set_upstream) for update in updates
        ]
        plan.add(ErrorBoundary(pushes))
        self.execute_plan(plan, ("push",))
        error = pushes[0].error
        if isinstance(error, PushRejectedError):
            return error.result
        if isinstance(error, GitError):
            self._print_stdout(without_report(error.stdout or ""))
        if error is not None:
            with git_errors():
                raise error
        return pushes[0].get().result

    def push(
        self,
        remote: str,
        leases: Sequence[str],
        refspecs: Sequence[str],
        *,
        no_verify: bool,
        set_upstream: bool,
    ) -> bool:
        """Push refspecs atomically, each leased as leases say. Whether it did: git's output is shown, with
        the refs it refused if it refused any."""
        try:
            result = self._push_updates(
                remote, self.push_updates(leases, refspecs), atomic=True, no_verify=no_verify, set_upstream=set_upstream
            )
        except StackError as error:
            self._show_push_error(error)
            return False
        self._print_stdout(without_report(result.stdout))
        if result.returncode != 0:
            self._show_refs(result)
            return False
        print(result.stderr or "", end="", file=sys.stderr)
        return True

    def push_report(
        self,
        remote: str,
        leases: Sequence[str],
        refspecs: Sequence[str],
        *,
        no_verify: bool,
        set_upstream: bool,
    ) -> PushResult:
        """Push refspecs atomically, each leased as leases say, with a structured result for each reported
        destination. A rejected update is the returned result's (its returncode isn't 0), as for any
        destination that failed after others finished; any other failure is a StackError."""
        result = self._push_updates(
            remote, self.push_updates(leases, refspecs), atomic=True, no_verify=no_verify, set_upstream=set_upstream
        )
        self._print(result)
        return result

    def _changes(self, a: str, b: str) -> list[TreeChange]:
        """What differs between the trees of a and b, as git's raw diff lists it."""
        if (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(
                ("diff-tree", a, b), lambda: DiffTreeNode((parse_revision(a), parse_revision(b))), list
            )
        changes = self._read(DiffTreeNode((parse_revision(a), parse_revision(b))), evidence_key=("changes", a, b))
        return changes

    def differs(self, a: str, b: str) -> bool:
        """Whether the trees of a and b differ, every file counting, even with diff.relative set."""
        return bool(self._changes(a, b))

    def changed_paths(self, a: str, b: str) -> list[str]:
        """The files b changes since a, from the top of the worktree, as git lists them (a renamed one by its new path)."""
        return [change.path for change in self._changes(a, b)]

    def head(self) -> str:
        """The commit HEAD names."""
        found = self._read(RevParse("HEAD"), evidence_key=("head",))
        if found is None:
            raise StackError("git rev-parse HEAD failed:\nHEAD names no commit")
        return found

    def has_tracked_changes(self) -> bool:
        """Whether a tracked file differs from HEAD, in the index or the worktree."""
        return bool(self._status(StatusNode(untracked="no", renames=False)).entries)

    def has_merges(self, tip: str, exclude: str, *, literal_history: bool = False) -> bool:
        """Whether a merge commit is reachable from tip but not from exclude."""
        walk = Revisions(parse_revision(tip), exclude=parse_revision(exclude), merges=True)
        if not literal_history and (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(("has-merges", walk), lambda: RevCount(walk, max_count=1), bool)
        git = self._git_with(literal_history=True) if literal_history else self._git
        return bool(
            self._read(RevCount(walk, max_count=1), git=git, evidence_key=("has-merges", walk, literal_history))
        )

    def merge_bases(self, a: str, b: str, *, literal_history: bool = False) -> list[str]:
        """Every best common ancestor of a and b."""
        git = self._git_with(literal_history=True) if literal_history else self._git
        return self._read(
            MergeBases(parse_revision(a), parse_revision(b), all=True),
            git=git,
            evidence_key=("merge-bases", a, b, literal_history),
        )

    def merge_base(self, a: str, b: str) -> str | None:
        """The best common ancestor of a and b, or None if they have none (or either names no commit)."""
        try:
            found = self._read(MergeBases(parse_revision(a), parse_revision(b)), evidence_key=("merge-base", a, b))
        except StackError:
            return None
        return found[0] if found else None

    def commits(
        self,
        tip: str,
        exclude: Sequence[str] = (),
        *,
        merges: bool | None = None,
        reverse: bool = False,
        short_ids: bool = False,
    ) -> list[Commit]:
        """The commits reachable from tip but not from any of exclude, newest first."""
        walk = Revisions(parse_revision(tip), exclude=[parse_revision(x) for x in exclude], merges=merges)
        if (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(
                ("rev-list", walk, reverse, short_ids),
                lambda: RevList(walk, reverse=reverse, short_ids=short_ids),
                list,
            )
        return self._read(RevList(walk, reverse=reverse, short_ids=short_ids))

    def commit_authors(self, tip: str, exclude: str) -> set[str]:
        """The email addresses, in lower case, of the authors of the commits reachable from tip but not from exclude."""
        return {commit.author.email.lower() for commit in self.commits(tip, [exclude])}

    def commit(self, rev: str) -> Commit:
        """The commit rev names, with its whole message."""
        [commit] = self._read(
            RevList(Revisions(parse_revision(rev), no_walk=True), messages=True), evidence_key=("commit", rev)
        )
        return commit

    def config_is_set(self, key: str) -> bool:
        """Whether git has a value for key, whatever it is."""
        return self._read(ConfigValue(key), evidence_key=("config-value", key)) is not None

    def tree_paths(self, rev: str) -> list[str]:
        """Every path in rev's tree, files and submodules."""
        return [
            entry.path
            for entry in self._read(LsTree(parse_revision(rev), recursive=True), evidence_key=("tree-paths", rev))
        ]

    def changed_in(self, tip: str, exclude: str) -> list[str]:
        """The paths each commit reachable from tip but not from exclude changes, with renames as
        a deletion and an addition."""
        commits = self._read(
            RevList(Revisions(parse_revision(tip), exclude=parse_revision(exclude), merges=False)),
            evidence_key=("changed-in", tip, exclude),
        )
        plan = self.plan()
        changes = [plan.add(DiffTreeNode(commit.id, renames=False)) for commit in commits]
        self.execute_plan(plan)
        return [change.path for node in changes for change in node.get()]

    def has_changes(self, *, untracked: Literal["normal", "all"] = "normal", all_submodules: bool = False) -> bool:
        """Whether the worktree or index differs from HEAD, or has untracked files."""
        return bool(
            self._status(StatusNode(untracked=untracked, ignore_submodules="none" if all_submodules else None)).entries
        )

    def has_staged_changes(self) -> bool:
        """Whether the index differs from HEAD."""
        return any(
            isinstance(entry, Changed | Unmerged) and entry.index != "." for entry in self._status(StatusNode()).entries
        )

    def worktree_paths(self) -> list[pathlib.Path]:
        """The paths of the repository's worktrees."""
        return [worktree.path for worktree in self._worktree_list(fresh=True)]

    def add_detached_worktree(self, path: pathlib.Path, commit: str) -> None:
        """Make a worktree at path, with HEAD detached at commit."""
        plan = self.plan()
        plan.add(WorktreeAdd(path, parse_revision(commit), detach=True))
        self.execute_plan(plan, ("worktree", "add"))

    def remove_worktree(self, path: pathlib.Path, *, force: bool) -> None:
        """Remove the worktree at path."""
        plan = self.plan()
        plan.add(WorktreeRemove(path, force=force))
        self.execute_plan(plan, ("worktree", "remove"))

    def merge_no_ff(self, commit: str, message: str) -> None:
        """Merge commit, always with a merge commit, whose message is message."""
        plan = self.plan()
        plan.add(Merge(parse_revision(commit), ff="no", message=message, quiet=False))
        self.execute_plan(plan, ("merge",))

    def pick(self, commit: str) -> None:
        """Cherry-pick commit, noting where it came from, even if it's empty."""
        plan = self.plan()
        plan.add(CherryPick(parse_revision(commit), record_origin=True, allow_empty=True))
        self.execute_plan(plan, ("cherry-pick",))

    def skip_pick(self) -> None:
        """Skip the commit a stopped cherry-pick can't apply."""
        plan = self.plan()
        plan.add(SequenceNode("cherry-pick", "skip"))
        self.execute_plan(plan, ("cherry-pick",))

    def abort(self, command: Literal["merge", "cherry-pick"]) -> bool:
        """Abort a stopped merge or cherry-pick: whether it did."""
        plan = self.plan()
        plan.add(SequenceNode(command, "abort"))
        try:
            self.execute_plan(plan, (command,))
        except StackError:
            return False
        return True

    def new_patches(self, tip: str, upstream: str) -> list[str]:
        """The commits upstream has, oldest first, with no patch-equivalent commit in tip's history."""
        walk = Revisions(parse_revision(upstream), exclude=parse_revision(tip), cherry_pick=True, merges=False)
        if (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(
                ("new-patches", walk),
                lambda: RevList(walk, reverse=True, topo_order=True),
                lambda commits: [commit.id for commit in commits],
            )
        return [commit.id for commit in self._read(RevList(walk, reverse=True, topo_order=True))]

    def refs_containing(self, commit: str, *, merged: str, pattern: str) -> dict[str, str]:
        """{ref: its commit} for each ref under pattern that has commit in its history and is merged into merged."""
        found = self._read(
            ForEachRef(pattern, contains=parse_revision(commit), merged=parse_revision(merged)),
            evidence_key=("refs-containing", commit, merged, pattern),
        )
        return {name: ref.object for name, ref in found.items()}

    def upstream_name(self, branch: str, *, check: bool = True) -> str:
        """The short name of branch's upstream (origin/main), or "" if it has none: an error with check."""
        ref = f"refs/heads/{branch}"
        found = self._read(ForEachRef(ref, short_names=True), evidence_key=("upstream-short", branch)).get(ref)
        name = found.upstream_short_name if found is not None else None
        if not name:
            if check:
                raise StackError(
                    f"git rev-parse --abbrev-ref {branch}@{{upstream}} failed:\nno upstream configured for {branch}"
                )
            return ""
        return name

    def upstream_ref(self, branch: str) -> str:
        """The full name of branch's upstream (refs/remotes/origin/main), or "" if it has none."""
        try:
            name = self._read(
                RevParse(Upstream(branch), symbolic_full_name=True), evidence_key=("upstream-full-name", branch)
            )
        except StackError:
            return ""
        return name or ""

    def rebase(
        self, base: str, branch: str, *, onto: str, update_refs: bool, rebase_merges: bool | None = None
    ) -> bool:
        """Rebase the commits of branch after base onto onto, with git's output going to the terminal.
        Whether it finished: False if it stopped, e.g. on a conflict."""
        return self._replay(
            Rebase(
                parse_revision(base),
                branch,
                onto=parse_revision(onto),
                update_refs=update_refs,
                rebase_merges=rebase_merges,
                inherit_output=True,
                stdout=self.passthrough_stdout,
            ),
            "rebase",
        )

    def cherry_pick(self, commits: Sequence[str]) -> bool:
        """Cherry-pick commits, fast-forwarding where it can, with git's output going to the terminal.
        Whether it finished."""
        return self._replay(
            CherryPick(
                *(parse_revision(c) for c in commits),
                ff=True,
                inherit_output=True,
                stdout=self.passthrough_stdout,
            ),
            "cherry-pick",
        )

    def _replay(self, node: Rebase | CherryPick, command: str) -> bool:
        """Retain a stopped replay in the shared Plan for sync's recovery logic."""
        if self._sync_plan is None:
            plan = self.plan()
            plan.add(node)
        else:
            plan = self._sync_plan
            plan.add(ErrorBoundary([node]))
        try:
            self.execute_plan(plan, (command,))
            cause = node.error
            if isinstance(cause, OperationStopped):
                cause = cause.error
            if cause is not None:
                with git_errors():
                    raise cause
        except StackError:
            return False
        return True

    def reset_keep(self, commit: str) -> None:
        """Move HEAD and its branch to commit, keeping uncommitted changes or failing without touching them."""
        plan = self.plan()
        plan.add(Reset(parse_revision(commit), mode="keep"))
        self.execute_plan(plan, ("reset",))

    def update_branch(self, branch: str, new: str, old: str | None = None) -> None:
        """Point branch at new, if it's at old (wherever it is, by default)."""
        plan = self.plan()
        plan.add(
            UpdateRef(RefUpdate(f"refs/heads/{branch}", parse_revision(new), parse_revision(old) if old else None))
        )
        self.execute_plan(plan, ("update-ref",))

    def fast_forward_node(self, branch: str, old: str, new: str, *, checked_out: bool) -> Merge | UpdateRef:
        """Build the fast-forward of a local trunk, updating its worktree if checked out here."""
        if checked_out:
            return Merge(parse_revision(new), ff="only")
        return UpdateRef(RefUpdate(f"refs/heads/{branch}", parse_revision(new), parse_revision(old)))

    def detach(self, rev: str) -> None:
        """Detach HEAD at rev."""
        plan = self.plan()
        plan.add(Switch(parse_revision(rev), detach=True))
        self.execute_plan(plan, ("switch",))

    def delete_branch(self, branch: str, *, switch_to: str | None = None, detach_at: str | None = None) -> str:
        """Return the tip of the deleted branch, optionally moving its checkout first."""
        original_tip = self.tip(branch)
        plan = self.plan()
        if switch_to is not None:
            checkout = plan.add(Switch(switch_to, warn_ambiguous_refs=False))
        elif detach_at is not None:
            checkout = plan.add(Switch(parse_revision(detach_at), detach=True))
        else:
            checkout = None
        delete = plan.add(BranchDelete(branch, force=True, after=() if checkout is None else (checkout,)))
        commands = (("branch",),) if checkout is None else (("switch",), ("branch",))
        self.execute_plan(plan, *commands)
        deleted = delete.get()
        # Git reports the target ref name when it deletes a symbolic branch.
        return deleted if is_object_id(deleted) else original_tip

    def delete_branches(self, branches: Sequence[str]) -> tuple[dict[str, str], StackError | None]:
        """Delete independent branches and report successes even if Git refused one."""
        tips = {branch: self.tip(branch) for branch in branches}
        if not tips:
            return {}, None
        plan = self.plan()
        deletes = {branch: BranchDelete(branch, force=True) for branch in tips}
        boundary = plan.add(ErrorBoundary(deletes.values()))
        self.execute_plan(plan, ("branch",))
        failure = None
        try:
            if (error := next(iter(boundary.get().failed.values()), None)) is not None:
                with git_errors():
                    raise error
        except StackError as error:
            failure = error
        deleted: dict[str, str] = {}
        for branch, node in deletes.items():
            if node.done:
                tip = node.get()
                deleted[branch] = tip if is_object_id(tip) else tips[branch]
        return deleted, failure

    def ref_transaction(self, refs: Mapping[str, str | None], update: tuple[str, str] | None) -> None:
        """Check, in one ref transaction, that each branch of refs is at its commit (None: it
        doesn't exist), and make update's change, a (branch, commit), in it. Without an update,
        the transaction is prepared to check its inputs and then aborted, so every ref and
        reflog stays as it was."""
        expected = {f"refs/heads/{branch}": tip for branch, tip in refs.items()}
        change = None
        if update is not None:
            branch, tip = update
            ref = f"refs/heads/{branch}"
            change = RefUpdate(ref, tip, expected.pop(ref) or "0" * len(tip))
        plan = self.plan()
        plan.add(RefTransaction(expected, update=change))
        self.execute_plan(plan, *(("update-ref",),) if change is not None else ())

    def merge_has_own_changes(self, commit: Commit) -> bool:
        """Whether a merge's tree can't be reconstructed by cleanly merging its parents."""
        return len(commit.parents) != 2 or self.merged_tree(*commit.parents) != self.tree(commit.id)

    def merges_with_own_changes(self, tip: str, not_in: Sequence[str]) -> list[str]:
        """The merge commits reachable from tip, but not from any of not_in, that
        change something merging their parents wouldn't: their tree isn't what a
        clean merge of their parents gives, as for a resolved conflict or an edit
        made while merging. Merges of more than two parents always count.

        Their own changes are in neither parent, so commits alone don't
        account for them.
        """
        walk = Revisions(parse_revision(tip), exclude=[parse_revision(name) for name in not_in], merges=True)
        if (evidence := self.evidence) is not None and not evidence.disabled:
            merges = evidence.read(("merges", walk), lambda: RevList(walk), list)
        else:
            merges = self._read(RevList(walk))
        return [commit.id for commit in merges if self.merge_has_own_changes(commit)]

    def commit_patch_ids(self, *specs: CommitPatches | DiffPatch) -> list[list[tuple[str, str]]]:
        """For each of specs, (patch-id, commit) for each commit it gives, in the
        order git gives them, with one `git patch-id` for them all. For a diff, the
        commit is all zeros. Paths of a walk are as git lists them (e.g. `git diff
        --name-only`): from the top of the worktree, and taken literally."""
        walks: dict[int, list[str]] = {}
        for index, spec in enumerate(specs):
            if isinstance(spec, CommitPatches):
                try:
                    commits = self._large_patch_walk(spec)
                except StackError:
                    # Git's path walk may succeed without the additional raw diffs.
                    continue
                if commits is not None:
                    walks[index] = commits
        if not walks:
            return self._read_patch_ids(specs)

        selected: dict[int, CommitPatches | DiffPatch] = {}
        for index, spec in enumerate(specs):
            if index not in walks:
                selected[index] = spec
            elif commits := walks[index]:
                assert isinstance(spec, CommitPatches)
                selected[index] = replace(spec, revisions=Revisions(commits, no_walk=True), full_diff=False)
        answers = dict(zip(selected, self._read_patch_ids(tuple(selected.values())), strict=True))
        # Git's no-walk sorts by timestamp. Revert checks need the same
        # ancestry order as the original commit walk, even with clock skew.
        for index, commits in walks.items():
            patches = {commit: (patch, commit) for patch, commit in answers.get(index, ())}
            answers[index] = [patches[commit] for commit in commits if commit in patches]
        return [answers[index] for index in range(len(specs))]

    def _read_patch_ids(self, specs: Sequence[CommitPatches | DiffPatch]) -> list[list[tuple[str, str]]]:
        if not specs:
            return []
        if (evidence := self.evidence) is not None and not evidence.disabled:
            # Each spec is one read, so a spec several branches share is asked once.
            return evidence.read_all([(("patch-id", spec), self._patch_id_node(spec), list) for spec in specs])
        plan = self.plan()
        nodes = [plan.add(PatchIdNode(spec)) for spec in specs]
        self.execute_plan(plan)
        return [node.get() for node in nodes]

    def _large_patch_walk(self, spec: CommitPatches) -> list[str] | None:
        """Return candidate commits for a large linear walk, or use Git's path walk."""
        walk = spec.revisions
        if (
            not spec.full_diff
            or len(walk.paths) < PATCH_WALK_MIN_PATHS
            or walk.merges is not False
            or len(walk.include) != 1
            or len(walk.exclude) != 1
            or not isinstance(walk.include[0], str)
            or not isinstance(walk.exclude[0], str)
            or walk.first_parent
            or walk.cherry_pick
            or walk.since is not None
            or walk.author is not None
            or any(path.endswith("/") for path in walk.paths)
        ):
            return None
        unfiltered = replace(walk, paths=(), merges=None)
        history = functools.partial(RevList, unfiltered, max_count=PATCH_WALK_MAX_COMMITS + 1)
        evidence = self.evidence
        commits = (
            evidence.read(("patch-walk", unfiltered), history, list)
            if evidence is not None and not evidence.disabled
            else self._read(history())
        )
        # Git may simplify a merge to the parent that agrees on the selected
        # paths. A raw diff filter gives the same selection only on linear history.
        if len(commits) > PATCH_WALK_MAX_COMMITS or any(len(commit.parents) > 1 for commit in commits):
            return None

        paths = set(walk.paths)
        if not commits or "" in paths:
            return [commit.id for commit in commits]
        if evidence is not None and not evidence.disabled:
            changed = evidence.read_all(
                [
                    (("patch-walk-diff", commit.id), functools.partial(DiffTreeNode, commit.id, renames=False), list)
                    for commit in commits
                ]
            )
        else:
            changed = self._read_all([DiffTreeNode(commit.id, renames=False) for commit in commits])
        return [
            commit.id
            for commit, changes in zip(commits, changed, strict=True)
            if any(self._matches_literal_path(change.path, paths) for change in changes)
        ]

    @staticmethod
    def _matches_literal_path(path: str, filters: set[str]) -> bool:
        while path:
            if path in filters:
                return True
            path = path.rpartition("/")[0]
        return False

    @staticmethod
    def _patch_id_node(spec: CommitPatches | DiffPatch) -> Callable[[], PatchIdNode]:
        return lambda: PatchIdNode(spec)

    def identity_counts(self, revisions: Revisions, *, histories: RebaseHistories | None = None) -> Counter[str]:
        """Count commit identities, including repeated author, date and subject."""
        commits = histories.get(revisions) if histories is not None else None
        if commits is None:
            commits = self._read(RevList(revisions), evidence_key=("rev-list-all", revisions))
        return Counter(_identity(commit) for commit in commits)

    def uses_tree_attributes(self) -> bool:
        """Whether Git is configured to read attributes from a tree that a ref may name."""
        return "GIT_ATTR_SOURCE" in os.environ or self.config_value("attr.tree") is not None

    def is_rebased_copy(
        self, base: str, tip: str, new_base: str, new_tip: str, *, histories: RebaseHistories | None = None
    ) -> bool:
        """Compare an upstream history with replaying our commits into an isolated index."""

        plan = self.plan()
        walks = (Revisions(tip, exclude=base), Revisions(new_tip, exclude=new_base))
        known: RebaseHistories = {} if histories is None else histories
        reads = {walk: plan.add(RevList(walk, reverse=True)) for walk in dict.fromkeys(walks) if walk not in known}
        if reads:
            self.execute_plan(plan)
        ours, theirs = (reads[walk].get() if walk in reads else list(reversed(known[walk])) for walk in walks)
        matches = self.replay_comparison(new_base, ours, theirs)
        if matches is None:
            return False
        plan = self.plan()
        plan.add(matches)
        self.execute_plan(plan)
        return matches.get()

    @staticmethod
    def replay_comparison(
        new_base: str, ours: Sequence[Commit], theirs: Sequence[Commit]
    ) -> CompareReplayedTrees | None:
        """Verify the replay of two histories in oldest-first order if their identities match."""
        if [_identity(commit) for commit in ours] != [_identity(commit) for commit in theirs]:
            return None
        pairs = ((source.id, expected.id) for source, expected in zip(ours, theirs, strict=True))
        return CompareReplayedTrees(parse_revision(new_base), pairs)

    @staticmethod
    def _show_push_error(error: StackError) -> None:
        """Show captured stderr when the caller reports failure without raising the error."""
        if isinstance(cause := error.__cause__, GitError):
            print(cause.stderr, end="", file=sys.stderr)

    def _show_refs(self, result: PushResult) -> None:
        """Say what each destination did with each ref, as `git push` does (`To <url>`, then ` * [new branch]
        a -> a`, `   abc1234..def5678  a -> a` or ` ! [rejected]  a -> a (stale info)`), then what git
        printed to stderr (None where it went to the terminal)."""
        for destination in result.destinations:
            print(f"To {destination.url}", file=sys.stderr)
            for ref in destination.refs:
                source = ref.source.removeprefix("refs/heads/") or "(delete)"
                target = ref.target.removeprefix("refs/heads/")
                flag = {"unknown": "!"}.get(ref.status, ref.status.value)
                label, _, reason = ref.summary.partition(" (")
                if ref.status in (PushStatus.FAST_FORWARD, PushStatus.FORCED) and ref.old_oid and ref.new_oid:
                    dots = "..." if ref.status is PushStatus.FORCED else ".."
                    label = f"{ref.old_oid[:7]}{dots}{ref.new_oid[:7]}"
                print(
                    f" {flag} {label:<20} {source} -> {target}" + (f" ({reason}" if reason else ""),
                    file=sys.stderr,
                )
        print(result.stderr or "", end="", file=sys.stderr)

    def _print(self, result: PushResult) -> None:
        """Show what a push printed as it would have gone to the terminal: the pre-push hook's stdout,
        without git's report of each destination (see _show_refs), then stderr (None where it did)."""
        self._print_stdout(without_report(result.stdout or ""))
        print(result.stderr or "", end="", file=sys.stderr)

    def _print_stdout(self, text: str) -> None:
        print(text, end="", file=self.passthrough_stdout or sys.stdout)


# Git's --porcelain report of one destination: `To <url>`, a line for each ref, and `Done`.
# The messages git prints about upstreams come between the refs and `Done`; they stay. The URL
# has no `To ` in it, so hook text glued before the report (no final newline) is kept even if it has one.
_UNKNOWN = object()
"""What GitClient._known_rev gives for a ref it would have to read."""


def _same[T](value: T) -> T:
    return value


_PUSH_REPORT = re.compile(r"To (?:(?!To )[^\n])*\n(?:[ +\-*=!]\t[^\n]*\n)+((?:branch '[^\n]*\n)*)(?:Done\n)?")


def without_report(stdout: str) -> str:
    """stdout of a push without git's report of each destination, which follows the hook's output
    (even one that ends without a newline). A hook's own lines survive, unless they look like a
    destination's whole report."""
    return _PUSH_REPORT.sub(r"\1", stdout)


def _identity(commit: Commit) -> str:
    """Who made a commit, when, and its subject, as one line."""
    author = commit.author
    return f"{author.name} <{author.email}> {author.raw_date} {commit.subject}"
