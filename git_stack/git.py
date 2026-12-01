import os
import pathlib
import sys
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from typing import Literal, NamedTuple, TextIO

import pygit2
from git_client import (
    Backend,
    CatFile,
    Changed,
    Commit,
    CommitPatches,
    ConfigResult,
    ConfigSet,
    ConfigUnset,
    CreateBranch,
    DeleteBranches,
    DiffPatch,
    FetchRefspec,
    ForkPoint,
    Git,
    GitCache,
    GitError,
    IsAncestor,
    MoveBranch,
    NoAnswerError,
    Patch,
    PatchFailedError,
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
    TemporaryIndex,
    TreeChange,
    TreePath,
    Unmerged,
    Upstream,
    Worktree,
    apply,
    check_ref_format,
    cherry_pick,
    config_get,
    config_get_colorbool,
    config_list,
    decode,
    diff_tree,
    fetch,
    for_each_ref,
    ls_remote,
    ls_tree,
    merge,
    merge_base,
    merge_tree,
    parse_revision,
    patch_id,
    rebase,
    reflog,
    reset,
    rev_list,
    rev_parse,
    revert,
    status,
    switch,
    symbolic_ref,
    update_ref,
    worktree_add,
    worktree_list,
    worktree_remove,
)
from git_client import branch as git_branch
from git_client import ref_transaction as git_ref_transaction
from git_client import remote as git_remote
from git_client.plan import DiffTree as DiffTreeNode
from git_client.plan import ExecutionException, Plan, Push, RevCount, RevList
from git_client.plan import MergeTree as MergeTreeNode
from git_client.plan import PatchId as PatchIdNode

from git_stack import git_read
from git_stack.errors import StackError
from git_stack.evidence import Evidence
from git_stack.git_command import ProcessEnv, find_git
from git_stack.git_read import config_key
from git_stack.performance import active_timeline, measure_native

DEFAULT_REMOTE = "origin"
# How long to keep retrying a git config write that finds the config file locked
# by another process, which usually only holds it for a moment.
CONFIG_LOCK_TIMEOUT = 5.0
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


class _NativeReads(threading.local):
    # Each worker owns its libgit2 repository handle, including its caches.
    repository: pygit2.Repository | None = None


class _GraphSafety:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.usable: bool | None = None


class LineCountTrees(NamedTuple):
    """Tree IDs whose line counts need Git's diff engine."""

    before: str
    after: str


class GitClient:
    """Runs git in directory, as `git -C <directory>` does: $GIT_STACK_GIT if
    set, otherwise the git on PATH. Local object and graph lookups use pygit2
    where it can read the graph Git uses."""

    def __init__(self, directory: str | os.PathLike[str] = ".", *, process_env: ProcessEnv) -> None:
        self.directory = pathlib.Path(directory)
        # What the processes this client starts get on top of os.environ:
        # a new one for a new command, and the command's own for a client it
        # makes (see at), so a hook its git runs is told the lock is held.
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
        self._native = _NativeReads()
        self._graph_safety = _GraphSafety()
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
        # Where passthrough sends git's stdout (default: ours), e.g. stderr when
        # our stdout is for --json output.
        self.passthrough_stdout: TextIO | None = None
        # While checks are asked together (see git_stack.evidence), the batch their reads are made in.
        self.evidence: Evidence | None = None

    def plan(self) -> Plan:
        """A Plan that runs git as this client does."""
        return Plan(self._git)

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
        """A client for directory (e.g. another worktree) for the same command: its processes
        get this one's process_env."""
        return GitClient(directory, process_env=self.process_env)

    def _git_with(
        self,
        *,
        cache: GitCache | None = None,
        literal_history: bool = False,
        config: Mapping[str, str] | None = None,
        backend: Backend = Backend.SMART,
    ) -> Git:
        return Git(
            self.directory,
            program=self._git.program,
            performance=self._git.performance,
            cache=cache,
            literal_history=literal_history,
            config=config,
            backend=backend,
        )

    def _ran(self, args: tuple[str, ...]) -> None:
        """Forget the ref snapshot if `git <args>`, which just ran, may have
        changed it, whether or not it succeeded."""
        if changes_refs(args):
            worktrees = changes_worktrees(args)
            if worktrees:
                self._git.forget()
            self._forget_refs(worktrees=worktrees)

    def _forget_refs(self, worktrees: bool = True) -> None:
        """Forget the ref snapshot and the reflogs, and unless worktrees is
        false, the worktrees' branches, so a thread reading them meanwhile
        can't then keep what it read from before the change: this waits for a
        thread holding the lock, and the others store what they read only if
        this hasn't replaced their dict meanwhile (see reflog_tips)."""
        with self._refs_lock:
            self._refs = None
            self._native = _NativeReads()
            self._graph_safety = _GraphSafety()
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
                with git_errors():
                    listed = for_each_ref(self._git, "refs/heads/", "refs/replace/", *patterns)
                head = next((ref.name.removeprefix("refs/heads/") for ref in listed.values() if ref.head), None)
                self._has_replacements = any(ref.startswith("refs/replace/") for ref in listed)
                self._refs = listed
                self._refs_config = config
                self._listed_upstreams, self._head = frozenset(upstreams), head
            return self._refs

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

    def _open_repository(self) -> pygit2.Repository | None:
        if not self._snapshot_depth:
            return git_read.open_repository(self.directory)
        if self._native.repository is None:
            self._native.repository = git_read.open_repository(self.directory)
        return self._native.repository

    def _graph_repository(self) -> pygit2.Repository | None:
        repo = self._open_repository()
        if repo is None:
            return None
        if not self._snapshot_depth:
            return repo if self._check_graph_safety(repo) else None
        safety = self._graph_safety
        with safety.lock:
            if safety.usable is None:
                safety.usable = self._check_graph_safety(repo)
            return repo if safety.usable else None

    def _check_graph_safety(self, repo: pygit2.Repository) -> bool:
        """Check the graph semantics once for all workers in a ref snapshot."""

        try:
            with measure_native("graph"):
                common = git_read.common_directory(repo)
                has_replacements = (
                    self._has_replacements
                    if self._refs is not None
                    else any(ref.startswith("refs/replace/") for ref in repo.listall_references())
                )
                config = repo.config
                return (
                    not repo.is_shallow
                    and not has_replacements
                    and not (common / "info" / "grafts").exists()
                    and "extensions.partialclone" not in config
                    and not any(
                        entry.name.endswith(".promisor") for entry in config if entry.name.startswith("remote.")
                    )
                )
        except pygit2.GitError, ValueError, OSError:
            return False

    def common_dir(self) -> pathlib.Path:
        """Where all worktrees share Git metadata."""
        if self._common_dir is None:
            repo = self._open_repository()
            if repo is not None:
                self._common_dir = git_read.common_directory(repo)
            else:
                with git_errors():
                    self._common_dir = rev_parse(self._git, git_common_dir=True)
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
            with git_errors():
                entries = config_list(self._git)
            for key, values in entries.items():
                if key.startswith("branch."):
                    # Branch names can contain dots, but keys can't. The last
                    # value wins, as git reads it; a key with none is "".
                    branch, _, name = key.removeprefix("branch.").rpartition(".")
                    branches[branch, name] = values[-1] or ""
            self._config, self._branch_config = entries, branches
            self._config_contents, self._config_read = contents, True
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
        self._write_config(ConfigSet(f"branch.{branch}.{key}", value))

    def config_unset(self, branch: str, key: str, value: str | None = None) -> None:
        """Unset a branch setting, optionally only if it still has the given value."""
        self._write_config(ConfigUnset(f"branch.{branch}.{key}", value))

    def _write_config(self, change: ConfigSet | ConfigUnset) -> None:
        """Write branch config, retrying while the config file is locked."""
        # Unless git says it changed nothing (an unset of a setting that isn't
        # there, or of one with several values), assume it changed something.
        # An unset git found nothing for, though the cache has the setting,
        # counts as a change too: the cache may be stale (see _cache_has).
        changed = True
        try:
            [result] = self._git.write_configs(change, wait=CONFIG_LOCK_TIMEOUT)
            changed = result is ConfigResult.CHANGED or (
                result is ConfigResult.NOT_FOUND and self._cache_has(change.key, change.value)
            )
        except GitError as error:
            if isinstance(change, ConfigSet):
                raise StackError(f"git config {change.key} {change.value} failed:\n{error.stderr.strip()}") from error
        except NoAnswerError as error:
            raise StackError(str(error)) from error
        finally:
            if changed:
                # The write may not have touched .git/config's contents (e.g.
                # with GIT_CONFIG set, git config writes that file), so the
                # cache wouldn't see it change.
                self._config_read = False
                if not change.key.rpartition(".")[2].lower().startswith("stack"):
                    # It may have changed an upstream. A config write can't
                    # move a worktree's HEAD.
                    self._forget_refs(worktrees=False)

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
        if not ref:
            return None
        if is_object_id(ref):
            return self._object(ref, "commit")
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
        return self._resolve(Peel(parse_revision(ref), "commit"))

    def tip(self, branch: str) -> str:
        """The commit a local branch points at. Fail if the branch does not exist."""
        if (tip := self.rev(f"refs/heads/{branch}")) is not None:
            return tip
        with git_errors():
            [found] = rev_parse(self._git, parse_revision(f"refs/heads/{branch}"))
        if found is None:
            raise StackError(f"git rev-parse --verify refs/heads/{branch} failed:\nneeded a single revision")
        return found

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """Whether the two revisions resolve to commits and one is an ancestor of the other."""
        if not self._snapshot_depth and self._graph_repository() is None:
            return self._is_ancestor(ancestor, descendant)
        a, d = self.rev(ancestor), self.rev(descendant)
        if a is None or d is None:
            return False
        if (a, d) in self._ancestry and self._snapshot_depth:
            return self._ancestry[a, d]
        repo = self._graph_repository()
        answer = self._descendant_of(repo, d, a)
        if self._snapshot_depth:
            self._ancestry[a, d] = answer
        return answer

    def _descendant_of(self, repo: pygit2.Repository | None, descendant: str, ancestor: str) -> bool:
        if repo is not None:
            if ancestor == descendant:
                return True
            try:
                with measure_native("ancestry"):
                    return repo.descendant_of(descendant, ancestor)
            except pygit2.GitError, ValueError:
                pass
        return self._is_ancestor(ancestor, descendant)

    def _is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """`git merge-base --is-ancestor`: false too for a name that names nothing."""
        try:
            with git_errors():
                return merge_base(
                    self._git, is_ancestor=IsAncestor(parse_revision(ancestor), parse_revision(descendant))
                )
        except StackError:
            return False

    def check_ancestry(self, ancestor: str, descendant: str, *, literal_history: bool = False) -> bool:
        """Check ancestry without memoization. Git errors are not a negative answer. With
        literal_history, replace refs, grafts and shallow files are ignored."""
        git = self._git_with(literal_history=True) if literal_history else self._git
        with git_errors():
            return merge_base(git, is_ancestor=IsAncestor(parse_revision(ancestor), parse_revision(descendant)))

    def tree(self, rev: str) -> str | None:
        """The tree of the commit rev names, or None if it names none."""
        commit = self.rev(rev)
        return self._object(commit, "tree") if commit is not None else None

    def line_changes(self, base: str | None, ref: str) -> tuple[int, int] | LineCountTrees | None:
        """Count text changes natively, or return the trees for a batched Git diff."""
        if not base or (tip := self.rev(ref)) is None or not self.is_ancestor(base, tip):
            return None
        if base == tip:
            return 0, 0
        if (repo := self._graph_repository()) is not None:
            try:
                with measure_native("diff-stats"):
                    before = repo[base].peel(pygit2.Tree)
                    after = repo[tip].peel(pygit2.Tree)
                    flags = pygit2.enums.DiffOption.IGNORE_SUBMODULES | pygit2.enums.DiffOption.INDENT_HEURISTIC
                    diff = before.diff_to_tree(after, flags=flags)
                    diff.find_similar(flags=pygit2.enums.DiffFind.FIND_RENAMES)
                    stats = diff.stats
                    return stats.insertions, stats.deletions
            except KeyError, pygit2.GitError, ValueError:
                pass

        before_tree, after_tree = self.tree(base), self.tree(tip)
        if before_tree is None or after_tree is None:
            return None
        return LineCountTrees(before_tree, after_tree)

    def batch_line_changes(self, trees: Iterable[LineCountTrees]) -> dict[LineCountTrees, tuple[int, int]]:
        """Count every remaining tree pair with one Git process."""
        pairs = list(dict.fromkeys(trees))
        if not pairs:
            return {}
        with git_errors():
            changes = diff_tree(
                self._git,
                [(pair.before, pair.after) for pair in pairs],
                output="numstat",
                renames=True,
                ignore_submodules=True,
            )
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
        ref = f"refs/heads/{branch}"
        repo = self._graph_repository()
        if repo is not None and all(
            self.config_value(key) is None
            for key in ("i18n.logOutputEncoding", "i18n.commitEncoding", "log.showSignature")
        ):
            tip = self.tip(branch)
            if tip == base:
                return None
            # In a linear range the oldest commit is the one based on base.
            # Git still orders merged histories and formats unusual messages.
            try:
                with measure_native("subject"):
                    commit = repo[tip].peel(pygit2.Commit)
                    while len(commit.parent_ids) == 1:
                        parent = commit.parent_ids[0]
                        if str(parent) == base:
                            first, _, rest = commit.raw_message.decode("utf-8").partition("\n")
                            if (
                                not commit.message_encoding
                                and first
                                and first == first.strip()
                                and first.splitlines() == [first]
                                and "\0" not in first
                                and (not rest or rest.startswith("\n"))
                            ):
                                return first
                            break
                        commit = repo[parent].peel(pygit2.Commit)
            except KeyError, pygit2.GitError, ValueError:
                pass
        with git_errors():
            commits = rev_list(self._git, Revisions(parse_revision(ref), exclude=parse_revision(base)), reverse=True)
        return commits[0].subject if commits else None

    def first_named_blob(self, ref: str, directories: Sequence[str], names: Collection[str]) -> str | None:
        """Read the first matching blob in the given directories, in Git tree order."""
        repo = self._graph_repository()
        tip = self.rev(ref)
        if repo is not None and tip is not None:
            try:
                with measure_native("tree-blob"):
                    return git_read.first_named_blob(repo[tip].peel(pygit2.Tree), directories, names)
            except KeyError, pygit2.GitError, ValueError:
                pass
        for directory in directories:
            try:
                with git_errors():
                    entries = ls_tree(self._git, TreePath(parse_revision(ref), directory))
            except StackError:
                # No such directory, as `check=False` had it.
                continue
            for entry in entries:
                if entry.type == "blob" and entry.path.lower() in names:
                    with git_errors(), CatFile(self._git) as cat_file:
                        return decode(cat_file.read(entry.id, "blob")[1]).strip()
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
        """Resolve a revision, simple ones in pygit2 and git's syntax left to Git."""
        base = str(rev.rev) if isinstance(rev.rev, str) else ""
        suffix = rev.type
        simple = (
            is_object_id(base)
            or base == "HEAD"
            or (base.startswith(("refs/heads/", "refs/remotes/")) and is_branch_name(base))
        )
        if simple and suffix in {"commit", "tree"} and (repo := self._graph_repository()) is not None:
            kind = pygit2.Commit if suffix == "commit" else pygit2.Tree
            with measure_native("resolve"):
                try:
                    if is_object_id(base):
                        return str(repo[base].peel(kind).id)
                    try:
                        reference = repo.lookup_reference(base)
                    except KeyError:
                        return None
                    return str(reference.peel(kind).id)
                except KeyError, pygit2.GitError, ValueError, TypeError:
                    # Git can resolve objects that need a lazy fetch from a promisor remote.
                    pass
        with git_errors():
            [found] = rev_parse(self._git, rev)
        return found

    def author_email(self) -> str | None:
        """The email address git authors commits with, or None if it has none."""
        with git_errors():
            ident = self._git.var("GIT_AUTHOR_IDENT") or ""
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
        repo = self._open_repository()
        if repo is not None:
            try:
                with measure_native("current-branch"):
                    target = repo.lookup_reference("HEAD").target
                    if isinstance(target, pygit2.Oid):
                        return None
                    # Git resolves chained aliases with its own traversal limit.
                    if target.startswith("refs/heads/") and isinstance(
                        repo.lookup_reference(target).target, pygit2.Oid
                    ):
                        return target.removeprefix("refs/heads/")
            except KeyError, pygit2.GitError, ValueError:
                pass
        with git_errors():
            name = symbolic_ref(self._git, "HEAD")
        return name.removeprefix("refs/heads/") if name is not None and name.startswith("refs/heads/") else None

    def local_branch_exists(self, name: str) -> bool:
        if (refs := self._snapshot_refs()) is not None and f"refs/heads/{name}" in refs:
            return True
        with git_errors():
            return f"refs/heads/{name}" in for_each_ref(self._git, f"refs/heads/{name}")

    def local_branches(self) -> set[str]:
        if (refs := self._snapshot_refs()) is not None:
            return {ref.removeprefix("refs/heads/") for ref in refs if ref.startswith("refs/heads/")}
        with git_errors():
            return {ref.removeprefix("refs/heads/") for ref in for_each_ref(self._git, "refs/heads")}

    def switch(self, branch: str) -> None:
        self._ran(("switch",))
        with git_errors():
            switch(self._git_with(config=AMBIGUOUS_REFS_OFF), branch, quiet=True)

    def operation_in_progress(self) -> bool:
        """Whether a rebase, cherry-pick, revert or merge has stopped and is
        waiting for the user.

        A cherry-pick (or revert) of several commits that stopped before
        changing anything (e.g. because of an untracked file in the way) leaves
        only its sequencer state behind, not CHERRY_PICK_HEAD.
        """
        names = ("rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "MERGE_HEAD")
        if (repo := self._open_repository()) is not None:
            return any((pathlib.Path(repo.path) / name).exists() for name in names)
        with git_errors():
            paths = rev_parse(self._git, git_path=list(names))
        return any(path.exists() for path in paths)

    def has_conflicts(self) -> bool:
        """Whether the index has unmerged paths, i.e. a merge stopped on a
        conflict, anywhere in the worktree, even with diff.relative set."""
        with git_errors():
            return any(isinstance(entry, Unmerged) for entry in status(self._git).entries)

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
            with git_errors():
                return worktree_list(self._git)
        with self._refs_lock:
            if fresh or self._worktrees is None:
                with git_errors():
                    self._worktrees = worktree_list(self._git)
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
            with git_errors():
                git_dir = rev_parse(self.at(worktree)._git, git_dir=True)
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
        with git_errors():
            found = for_each_ref(self._git, f"refs/heads/{branch}", track=True).get(f"refs/heads/{branch}")
        return found is not None and found.track is not None and found.track.gone

    def remotes(self) -> list[str]:
        with git_errors():
            return list(git_remote(self._git, fetch_urls=False, push_urls=False))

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
            with git_errors():
                [upstream] = rev_parse(self._git, Upstream(branch), symbolic_full_name=True)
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
            repo = self._open_repository()
            if repo is not None and not repo.is_bare:
                gitdir = pathlib.Path(repo.path)
                # Git detects inside-git-dir calls and honors worktree-specific core.worktree.
                if not (gitdir / "config.worktree").exists() and not self.directory.resolve().is_relative_to(
                    gitdir.resolve()
                ):
                    self._toplevel = pathlib.Path(repo.workdir)
            if self._toplevel is None:
                with git_errors():
                    top = rev_parse(self._git, show_toplevel=True)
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
            with git_errors():
                return self._default_from_heads(ls_remote(self._git, remote, ["HEAD"], symrefs=True))
        except StackError:
            return None

    @staticmethod
    def _default_from_heads(found: RemoteRefs) -> str | None:
        target = found.symrefs.get("HEAD", "")
        return target.removeprefix("refs/heads/") if target.startswith("refs/heads/") else None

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
            return git_remote(self._git, [remote], fetch_urls=False)[remote].push
        except GitError:
            return ()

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
        if not distinct or (len(distinct) == 1 and known is not None):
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
            heads = ls_remote(git, probe, ["HEAD"], symrefs=True)
        except GitError:
            return None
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
        try:
            result = self._push_updates(remote, [PushUpdate(ref, None, lease=tip)], atomic=False, no_verify=no_verify)
        except StackError:
            return False
        self._print(result)
        return result.returncode == 0

    def fetch(self, remote: str) -> None:
        try:
            with git_errors():
                fetch(self._git, [remote], prune=True, inherit_output=True, stdout=self.passthrough_stdout)
        except StackError as e:
            raise StackError(f"fetching {remote} failed") from e
        finally:
            self._ran(("fetch",))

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
            with git_errors():
                return reflog(self._git, f"refs/heads/{branch}")[f"refs/heads/{branch}"]
        except StackError:
            return []

    def conflicts(self, branch: str, target: str) -> bool:
        """Whether merging branch into target would conflict."""
        [result] = merge_tree(self._git, [(target, branch)])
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
        if self._graph_repository() is not None:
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
        if (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(
                ("merge-tree", ours, theirs),
                lambda: MergeTreeNode((ours, theirs)),
                lambda result: result.tree if result.clean else None,
            )
        [result] = merge_tree(self._git, [(ours, theirs)])
        return result.tree if result.clean else None

    def config_text(self, key: str) -> str:
        """key's value, or "" if it's unset or can't be read: git config --get, which fails quietly."""
        try:
            return config_get(self._git, key)[key] or ""
        except GitError, NoAnswerError:
            return ""

    def config_int(self, key: str) -> int:
        """key's value as an integer (with git's suffixes, e.g. 1k), or 0 if it's unset or isn't one."""
        try:
            return config_get(self._git, key, type="int")[key] or 0
        except GitError, NoAnswerError:
            return 0

    def config_bool(self, key: str) -> bool | None:
        """key's value as git reads a boolean, or None if it's unset or isn't one."""
        try:
            return config_get(self._git, key, type="bool")[key]
        except GitError, NoAnswerError:
            return None

    def color_enabled(self, key: str, *, tty: bool) -> bool:
        """Whether git's color settings (key, color.ui) say to color, given whether output is a terminal."""
        try:
            return config_get_colorbool(self._git, key, stdout_is_tty=tty)
        except GitError, NoAnswerError:
            return False

    def fetch_refs(self, remote: str, refs: Sequence[str]) -> None:
        """Fetch refs from remote, without touching FETCH_HEAD, ignoring a failure."""
        self._ran(("fetch",))
        with suppress(GitError, NoAnswerError):
            fetch(self._git, [remote], [FetchRefspec(ref) for ref in refs], write_fetch_head=False)

    def fetch_url(self, remote: str) -> str:
        """The URL remote is fetched from, as git rewrites it, or "" if there's no such remote."""
        try:
            return git_remote(self._git, [remote], push_urls=False)[remote].fetch[0]
        except GitError, NoAnswerError, KeyError, IndexError:
            return ""

    def create_branch(self, name: str, start: str | None = None) -> None:
        """Create the branch name at start (HEAD's commit by default), with no upstream."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, create=CreateBranch(name, parse_revision(start) if start else None, track=False))

    def switch_create(self, name: str, start: str | None = None) -> None:
        """Create the branch name at start (HEAD's commit by default), with no upstream, and switch to it."""
        self._ran(("switch",))
        with git_errors():
            switch(self._git, create=CreateBranch(name, parse_revision(start) if start else None, track=False))

    def create_tracking_branch(self, name: str, start: str) -> None:
        """Create the branch name at start, a remote-tracking branch, which it tracks."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, create=CreateBranch(name, parse_revision(start), track=True))

    def set_upstream(self, name: str, upstream: str) -> None:
        """Make upstream, a remote-tracking branch, name's upstream."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, set_upstream=SetUpstream(name, upstream))

    def unset_upstream(self, name: str) -> None:
        """Give name no upstream."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, set_upstream=SetUpstream(name, None))

    def move_branch(self, old: str, new: str) -> None:
        """Rename the branch old to new, with its settings."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, move=MoveBranch(old, new))

    def fork_point(self, parent_ref: str, branch_ref: str) -> str | None:
        """Where branch_ref forked from parent_ref, as its reflog tells, or None if it can't be told."""
        try:
            with git_errors():
                found = merge_base(
                    self._git, fork_point=ForkPoint(parse_revision(parent_ref), parse_revision(branch_ref))
                )
        except StackError:
            return None
        return found if isinstance(found, str) else None

    def independent(self, commits: Sequence[str]) -> list[str]:
        """Those of commits that aren't ancestors of another."""
        with git_errors():
            found = merge_base(self._git, *(parse_revision(c) for c in commits), independent=True)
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
            with git_errors():
                return symbolic_ref(self._git, f"refs/remotes/{remote}/HEAD", short=True) or ""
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
            return not name.startswith("-") and check_ref_format(self._git, f"refs/heads/{name}")

    def remote_heads(self, remote: str, refs: Iterable[str]) -> set[str]:
        """Which of refs (full names of branches) remote has."""
        wanted = list(refs)
        with git_errors():
            found = ls_remote(self._git, remote, wanted, heads=True).refs
        return {ref for ref in found if ref in wanted}

    def fetch_into(self, remote: str, refs: Mapping[str, str]) -> None:
        """Fetch each of refs, a ref of remote, into the local ref it maps to, without touching FETCH_HEAD."""
        self._ran(("fetch",))
        with git_errors():
            fetch(
                self._git,
                [remote],
                [FetchRefspec(source, destination) for source, destination in refs.items()],
                write_fetch_head=False,
            )

    def refs_between(self, prefix: str, merged: str, not_merged: str) -> dict[str, str]:
        """{ref: its commit} for each ref under prefix that's merged into merged but not into not_merged."""
        with git_errors():
            found = for_each_ref(self._git, prefix, merged=parse_revision(merged), no_merged=parse_revision(not_merged))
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
        is a StackError."""
        plan = self.plan()
        pushes = [
            plan.add(Push(remote, update, atomic=atomic, no_verify=no_verify, set_upstream=set_upstream))
            for update in updates
        ]
        try:
            try:
                plan.execute()
            except ExecutionException as failed:
                cause = failed.__cause__
                if isinstance(cause, PushRejectedError):
                    return cause.result
                if isinstance(cause, Exception):
                    with git_errors():
                        raise cause from None
                raise
            return pushes[0].get().result
        finally:
            self._ran(("push",))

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
        except StackError:
            return False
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
        with git_errors():
            [changes] = diff_tree(self._git, [(parse_revision(a), parse_revision(b))])
        return changes

    def differs(self, a: str, b: str) -> bool:
        """Whether the trees of a and b differ, every file counting, even with diff.relative set."""
        return bool(self._changes(a, b))

    def changed_paths(self, a: str, b: str) -> list[str]:
        """The files b changes since a, from the top of the worktree, as git lists them (a renamed one by its new path)."""
        return [change.path for change in self._changes(a, b)]

    def head(self) -> str:
        """The commit HEAD names."""
        with git_errors():
            [found] = rev_parse(self._git, "HEAD")
        if found is None:
            raise StackError("git rev-parse HEAD failed:\nHEAD names no commit")
        return found

    def has_tracked_changes(self) -> bool:
        """Whether a tracked file differs from HEAD, in the index or the worktree."""
        with git_errors():
            return bool(status(self._git, untracked="no", renames=False).entries)

    def has_merges(self, tip: str, exclude: str, *, literal_history: bool = False) -> bool:
        """Whether a merge commit is reachable from tip but not from exclude."""
        walk = Revisions(parse_revision(tip), exclude=parse_revision(exclude), merges=True)
        if not literal_history and (evidence := self.evidence) is not None and not evidence.disabled:
            return evidence.read(("has-merges", walk), lambda: RevCount(walk, max_count=1), bool)
        git = self._git_with(literal_history=True) if literal_history else self._git
        with git_errors():
            return bool(rev_list(git, walk, count=True, max_count=1))

    def merge_bases(self, a: str, b: str, *, literal_history: bool = False) -> list[str]:
        """Every best common ancestor of a and b."""
        git = self._git_with(literal_history=True) if literal_history else self._git
        with git_errors():
            return merge_base(git, parse_revision(a), parse_revision(b), all=True)

    def merge_base(self, a: str, b: str) -> str | None:
        """The best common ancestor of a and b, or None if they have none (or either names no commit)."""
        try:
            with git_errors():
                found = merge_base(self._git, parse_revision(a), parse_revision(b))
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
        with git_errors():
            return rev_list(self._git, walk, reverse=reverse, short_ids=short_ids)

    def commit_authors(self, tip: str, exclude: str) -> set[str]:
        """The email addresses, in lower case, of the authors of the commits reachable from tip but not from exclude."""
        return {commit.author.email.lower() for commit in self.commits(tip, [exclude])}

    def commit(self, rev: str) -> Commit:
        """The commit rev names, with its whole message."""
        with git_errors():
            [commit] = rev_list(self._git, Revisions(parse_revision(rev), no_walk=True), messages=True)
        return commit

    def config_is_set(self, key: str) -> bool:
        """Whether git has a value for key, whatever it is."""
        with git_errors():
            return config_get(self._git, key)[key] is not None

    def tree_paths(self, rev: str) -> list[str]:
        """Every path in rev's tree, files and submodules."""
        with git_errors():
            return [entry.path for entry in ls_tree(self._git, parse_revision(rev), recursive=True)]

    def changed_in(self, tip: str, exclude: str) -> list[str]:
        """The paths each commit reachable from tip but not from exclude changes, with renames as
        a deletion and an addition."""
        with git_errors():
            changes = diff_tree(
                self._git, Revisions(parse_revision(tip), exclude=parse_revision(exclude)), renames=False
            )
        return [change.path for found in changes.values() for change in found]

    def has_changes(self, *, untracked: Literal["normal", "all"] = "normal", ignore_submodules: bool = False) -> bool:
        """Whether the worktree or index differs from HEAD, or has untracked files."""
        with git_errors():
            return bool(
                status(self._git, untracked=untracked, ignore_submodules="none" if ignore_submodules else None).entries
            )

    def has_staged_changes(self) -> bool:
        """Whether the index differs from HEAD."""
        with git_errors():
            return any(
                isinstance(entry, Changed | Unmerged) and entry.index != "." for entry in status(self._git).entries
            )

    def worktree_paths(self) -> list[pathlib.Path]:
        """The paths of the repository's worktrees."""
        return [worktree.path for worktree in self._worktree_list(fresh=True)]

    def add_detached_worktree(self, path: pathlib.Path, commit: str) -> None:
        """Make a worktree at path, with HEAD detached at commit."""
        self._ran(("worktree", "add"))
        with git_errors():
            worktree_add(self._git, path, parse_revision(commit), detach=True)

    def remove_worktree(self, path: pathlib.Path, *, force: bool) -> None:
        """Remove the worktree at path."""
        self._ran(("worktree", "remove"))
        with git_errors():
            worktree_remove(self._git, path, force=force)

    def merge_no_ff(self, commit: str, message: str) -> None:
        """Merge commit, always with a merge commit, whose message is message."""
        self._ran(("merge",))
        with git_errors():
            merge(self._git, parse_revision(commit), ff="no", message=message)

    def pick(self, commit: str) -> None:
        """Cherry-pick commit, noting where it came from, even if it's empty."""
        self._ran(("cherry-pick",))
        with git_errors():
            cherry_pick(self._git, parse_revision(commit), record_origin=True, allow_empty=True)

    def skip_pick(self) -> None:
        """Skip the commit a stopped cherry-pick can't apply."""
        self._ran(("cherry-pick",))
        with git_errors():
            cherry_pick(self._git, action="skip")

    def abort(self, command: Literal["merge", "cherry-pick"]) -> bool:
        """Abort a stopped merge or cherry-pick: whether it did."""
        self._ran((command,))
        try:
            with git_errors():
                if command == "merge":
                    merge(self._git, action="abort")
                else:
                    cherry_pick(self._git, action="abort")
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
        with git_errors():
            return [commit.id for commit in rev_list(self._git, walk, reverse=True, topo_order=True)]

    def refs_containing(self, commit: str, *, merged: str, pattern: str) -> dict[str, str]:
        """{ref: its commit} for each ref under pattern that has commit in its history and is merged into merged."""
        with git_errors():
            found = for_each_ref(self._git, pattern, contains=parse_revision(commit), merged=parse_revision(merged))
        return {name: ref.object for name, ref in found.items()}

    def upstream_name(self, branch: str, *, check: bool = True) -> str:
        """The short name of branch's upstream (origin/main), or "" if it has none: an error with check."""
        ref = f"refs/heads/{branch}"
        with git_errors():
            found = for_each_ref(self._git, ref, short_names=True).get(ref)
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
            with git_errors():
                [name] = rev_parse(self._git, Upstream(branch), symbolic_full_name=True)
        except StackError:
            return ""
        return name or ""

    def rebase(self, base: str, branch: str, *, onto: str, update_refs: bool) -> bool:
        """Rebase the commits of branch after base onto onto, with git's output going to the terminal.
        Whether it finished: False if it stopped, e.g. on a conflict."""
        try:
            with git_errors():
                rebase(
                    self._git,
                    parse_revision(base),
                    branch,
                    onto=parse_revision(onto),
                    update_refs=update_refs,
                    inherit_output=True,
                    stdout=self.passthrough_stdout,
                )
        except StackError:
            return False
        finally:
            self._ran(("rebase",))
        return True

    def cherry_pick(self, commits: Sequence[str]) -> bool:
        """Cherry-pick commits, fast-forwarding where it can, with git's output going to the terminal.
        Whether it finished."""
        try:
            with git_errors():
                cherry_pick(
                    self._git,
                    *(parse_revision(c) for c in commits),
                    ff=True,
                    inherit_output=True,
                    stdout=self.passthrough_stdout,
                )
        except StackError:
            return False
        finally:
            self._ran(("cherry-pick",))
        return True

    def reset_keep(self, commit: str) -> None:
        """Move HEAD and its branch to commit, keeping uncommitted changes or failing without touching them."""
        self._ran(("reset",))
        with git_errors():
            reset(self._git, parse_revision(commit), mode="keep", quiet=True)

    def update_branch(self, branch: str, new: str, old: str | None = None) -> None:
        """Point branch at new, if it's at old (wherever it is, by default)."""
        self._ran(("update-ref",))
        with git_errors():
            update_ref(
                self._git,
                [RefUpdate(f"refs/heads/{branch}", parse_revision(new), parse_revision(old) if old else None)],
            )

    def merge_ff_only(self, commit: str) -> None:
        """Fast-forward the current branch to commit."""
        self._ran(("merge",))
        with git_errors():
            merge(self._git, parse_revision(commit), ff="only", quiet=True)

    def detach(self, rev: str) -> None:
        """Detach HEAD at rev."""
        self._ran(("switch",))
        with git_errors():
            switch(self._git, parse_revision(rev), detach=True, quiet=True)

    def delete_branch(self, branch: str) -> None:
        """Delete branch, whether or not it's merged."""
        self._ran(("branch",))
        with git_errors():
            git_branch(self._git, delete=DeleteBranches(branch, force=True))

    def ref_transaction(self, refs: Mapping[str, str | None], update: tuple[str, str] | None) -> None:
        """Check, in one ref transaction, that each branch of refs is at its commit (None: it
        doesn't exist), and make update's change, a (branch, commit), in it. Without an update,
        the transaction is prepared to check its inputs and then aborted, so every ref and
        reflog stays as it was."""
        if update is not None:
            self._ran(("update-ref",))
        with git_errors(), git_ref_transaction(self._git, deref=False) as transaction:
            for branch, tip in refs.items():
                ref = f"refs/heads/{branch}"
                if update and branch == update[0]:
                    transaction.update(ref, update[1], tip or "0" * len(update[1]))
                else:
                    transaction.verify(ref, tip)
            transaction.prepare()
            if update is not None:
                transaction.commit()
            else:
                transaction.abort()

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
            with git_errors():
                merges = rev_list(self._git, walk)
        return [
            commit.id
            for commit in merges
            if len(commit.parents) != 2 or self.merged_tree(*commit.parents) != self.tree(commit.id)
        ]

    def commit_patch_ids(self, *specs: CommitPatches | DiffPatch) -> list[list[tuple[str, str]]]:
        """For each of specs, (patch-id, commit) for each commit it gives, in the
        order git gives them, with one `git patch-id` for them all. For a diff, the
        commit is all zeros. Paths of a walk are as git lists them (e.g. `git diff
        --name-only`): from the top of the worktree, and taken literally."""
        if not specs:
            return []
        if (evidence := self.evidence) is not None and not evidence.disabled:
            # Each spec is one read, so a spec several branches share is asked once.
            return evidence.read_all([(("patch-id", spec), self._patch_id_node(spec), list) for spec in specs])
        with git_errors():
            return patch_id(self._git, list(specs))

    @staticmethod
    def _patch_id_node(spec: CommitPatches | DiffPatch) -> Callable[[], PatchIdNode]:
        return lambda: PatchIdNode(spec)

    def identity_counts(self, revisions: Revisions) -> Counter[str]:
        """Count commit identities, including repeated author, date and subject."""
        with git_errors():
            commits = rev_list(self._git, revisions)
        return Counter(_identity(commit) for commit in commits)

    def is_rebased_copy(self, base: str, tip: str, new_base: str, new_tip: str) -> bool:
        """Compare an upstream history with replaying our commits into an isolated index."""

        def commits(upstream: str, head: str) -> list[tuple[str, str]]:
            with git_errors():
                walked = rev_list(
                    self._git, Revisions(parse_revision(head), exclude=parse_revision(upstream)), reverse=True
                )
            return [(commit.id, _identity(commit)) for commit in walked]

        ours, theirs = commits(base, tip), commits(new_base, new_tip)
        if len(ours) != len(theirs) or [i for _, i in ours] != [i for _, i in theirs]:
            return False
        with git_errors(), TemporaryIndex(self._git) as index:
            index.read_tree(new_base)
            for (commit, _), (upstream, _) in zip(ours, theirs, strict=True):
                # Every file's changes, even with diff.relative set.
                [files] = diff_tree(self._git, [parse_revision(commit)], output=Patch(binary=True))
                patch = b"".join(file.patch for file in files)
                if patch:
                    try:
                        apply(self._git, patch, cached=True, three_way=True, index=index)
                    except PatchFailedError:
                        return False
                if index.write_tree() != self.tree(upstream):
                    return False
        return True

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
        """Show what a push printed, as it would have if it went to the terminal."""
        # None where git printed it itself (inherit_output).
        print(result.stdout or "", end="", file=self.passthrough_stdout or sys.stdout)
        print(result.stderr or "", end="", file=sys.stderr)


def _identity(commit: Commit) -> str:
    """Who made a commit, when, and its subject, as one line."""
    author = commit.author
    return f"{author.name} <{author.email}> {author.raw_date} {commit.subject}"
