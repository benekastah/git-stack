"""Commands running at once: the git-stack lock, and git config's."""

import json
import os
import pathlib
import subprocess
import sys
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from functools import partial

import pytest
from git_client import ConfigSet
from git_client.client import write_config_changes
from git_client.plan import config as plan_config

from git_stack import core, events
from git_stack.errors import StackError
from git_stack.file_lock import file_lock
from git_stack.git import GitClient
from git_stack.git_command import ProcessEnv
from git_stack.stack import BranchStatus, StackClient
from tests.helpers import PROCESS_TIMEOUT, Repo, kill_tree, start_process

# The commands that only read, each run on pr2 of make_stack's stack (see
# settled_stacks).
READING_COMMANDS: dict[str, Callable[[StackClient], object]] = {
    "parent": lambda client: client.parent(),
    "base": lambda client: client.base(),
    "show-stack": lambda client: client.show_stack(),
    "next": lambda client: client.next(),
    "prev": lambda client: client.prev(),
    "info": lambda client: client.info(offline=True),
}


@pytest.fixture
def locks_taken(monkeypatch: pytest.MonkeyPatch) -> list[pathlib.Path]:
    """The git-stack locks (see StackCore.exclusive) taken from now on."""
    taken: list[pathlib.Path] = []
    file_lock = core.file_lock

    @contextmanager
    def recording(path: pathlib.Path, on_wait: Callable[[], None]) -> Generator[None]:
        taken.append(path)
        with file_lock(path, on_wait):
            yield

    monkeypatch.setattr(core, "file_lock", recording)
    return taken


def restack_finished_by_hand(repo: Repo) -> str:
    """Make a restack of pr2 stop on a conflict, then finish it with git, as
    the user would, leaving it to be recorded, and return the commit pr2 is
    now on (its new base)."""
    repo.make_stack()
    repo.git("switch", "--quiet", "pr1")
    repo.commit("b", "pr1 conflicts with pr2\n", "pr1 c3")
    with pytest.raises(StackError, match="restacking pr2 stopped on a conflict"):
        repo.client.restack()
    repo.write("b", "resolved\n")
    repo.git("add", "b")
    repo.git("-c", "core.editor=true", "rebase", "--continue")
    # The rebase of pr3, which was stopped at pr2's conflict, finished on pr3.
    repo.git("switch", "--quiet", "pr2")
    assert repo.config_exists("pr2", core.PENDING_BATCH_KEY)
    return repo.git("rev-parse", "pr1")


@pytest.mark.parametrize("command", READING_COMMANDS.values(), ids=READING_COMMANDS.keys())
def test_reading_command_with_nothing_to_settle_takes_no_lock_and_writes_nothing(
    repo: Repo, client: StackClient, locks_taken: list[pathlib.Path], command: Callable[[StackClient], object]
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr2")
    config = (repo.path / ".git" / "config").read_bytes()
    locks_taken.clear()

    command(client)

    assert locks_taken == []
    assert (repo.path / ".git" / "config").read_bytes() == config


@pytest.mark.parametrize("command", READING_COMMANDS.values(), ids=READING_COMMANDS.keys())
def test_reading_command_settles_under_the_lock(
    repo: Repo, client: StackClient, locks_taken: list[pathlib.Path], command: Callable[[StackClient], object]
) -> None:
    new_base = restack_finished_by_hand(repo)
    locks_taken.clear()

    command(client)

    assert locks_taken == [client.git.common_dir() / core.LOCK_FILE]
    assert not repo.config_exists("pr2", core.PENDING_BATCH_KEY)
    assert repo.config("pr2", core.BASE_KEY) == new_base


def test_base_gives_the_base_it_settles(repo: Repo, client: StackClient) -> None:
    new_base = restack_finished_by_hand(repo)

    assert client.base("pr2") == new_base


def start_waiting_for_lock(
    repo: Repo, command: Callable[[StackClient], object]
) -> tuple[threading.Thread, list[object]]:
    """Start command in a thread, with a client of its own, once the caller
    holds the lock, and return the thread, once the command is waiting for the
    lock, and a list it puts what the command returns in."""
    waiting = threading.Event()

    def on_event(event: events.Event) -> None:
        if isinstance(event, events.WaitingForLock):
            waiting.set()

    reader = StackClient(GitClient(repo.path, process_env=ProcessEnv()), on_event=on_event)
    result: list[object] = []
    thread = threading.Thread(target=lambda: result.append(command(reader)), daemon=True)
    thread.start()
    assert waiting.wait(timeout=PROCESS_TIMEOUT)
    return thread, result


def test_reading_command_waits_for_the_lock_to_settle(repo: Repo, client: StackClient) -> None:
    new_base = restack_finished_by_hand(repo)

    with client.exclusive():
        thread, result = start_waiting_for_lock(repo, lambda reader: reader.base("pr2"))
        # Nothing's recorded while another command has the lock.
        assert repo.config_exists("pr2", core.PENDING_BATCH_KEY)
        assert thread.is_alive()
    thread.join(timeout=PROCESS_TIMEOUT)

    assert result == [new_base]
    assert not repo.config_exists("pr2", core.PENDING_BATCH_KEY)


def test_reading_command_finds_under_the_lock_what_another_settled(repo: Repo, client: StackClient) -> None:
    new_base = restack_finished_by_hand(repo)

    with client.exclusive():
        thread, result = start_waiting_for_lock(repo, lambda reader: reader.base("pr2"))
        # The command holding the lock records it meanwhile.
        client.settle_all()
        config = (repo.path / ".git" / "config").read_bytes()
    thread.join(timeout=PROCESS_TIMEOUT)

    assert result == [new_base]
    assert (repo.path / ".git" / "config").read_bytes() == config


def test_reading_command_reads_refs_again_under_the_lock(repo: Repo, client: StackClient) -> None:
    """The refs it read before waiting may have moved meanwhile."""
    restack_finished_by_hand(repo)
    old_base = repo.git("rev-parse", "pr1~1")
    pending = repo.config("pr2", core.PENDING_BATCH_KEY)

    with client.exclusive():
        thread, result = start_waiting_for_lock(repo, lambda reader: reader.base("pr2"))
        # Another command moves pr2 to its old base, so its reflog still says
        # the restack finished, but what it was restacked onto isn't in its
        # history any more.
        repo.git("update-ref", "refs/heads/pr2", old_base)
    thread.join(timeout=PROCESS_TIMEOUT)

    assert result == [old_base]
    assert repo.config("pr2", core.BASE_KEY) == old_base
    assert repo.config("pr2", core.PENDING_BATCH_KEY) == pending


def test_reading_command_records_nothing_once_an_operation_stops(repo: Repo, client: StackClient) -> None:
    """Another command may have stopped on a conflict while it waited."""
    restack_finished_by_hand(repo)
    old_base = repo.git("rev-parse", "pr1~1")
    pending = repo.config("pr2", core.PENDING_BATCH_KEY)
    repo.git("switch", "--quiet", "-c", "side", "pr2~1")
    repo.commit("b", "side\n", "side c1")
    repo.git("switch", "--quiet", "pr2")

    with client.exclusive():
        thread, result = start_waiting_for_lock(repo, lambda reader: reader.base("pr2"))
        assert not client.git.cherry_pick(["refs/heads/side"])
        assert client.git.operation_in_progress()
    thread.join(timeout=PROCESS_TIMEOUT)

    assert result == [old_base]
    assert repo.config("pr2", core.PENDING_BATCH_KEY) == pending


def test_next_goes_on_from_the_branch_checked_out_once_it_has_the_lock(repo: Repo, client: StackClient) -> None:
    restack_finished_by_hand(repo)

    with client.exclusive():
        thread, result = start_waiting_for_lock(repo, lambda reader: reader.next())
        # The command holding the lock switches branches meanwhile.
        repo.git("switch", "--quiet", "pr1")
    thread.join(timeout=PROCESS_TIMEOUT)

    assert result == ["pr2"]


def main_moves_on(repo: Repo) -> None:
    """Commit a new file to main, so the stack needs restacking (with --latest)."""
    repo.git("switch", "--quiet", "main")
    repo.write("d", "main\n")
    repo.git("add", "d")
    repo.git("commit", "--quiet", "-m", "main c2")
    repo.git("switch", "--quiet", "pr1")


@contextmanager
def lock_held_by_another_command(repo: Repo) -> Generator[None]:
    """Hold git-stack's lock, as another git-stack process would."""
    with file_lock(repo.path / ".git" / core.LOCK_FILE, lambda: None):
        yield


@pytest.fixture
def start_waiting_command(repo: Repo) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    """A function that starts `git stack <args>` as a process, while the
    caller holds the lock, and returns it once it says on stderr that it's
    waiting for the lock. One still running when the test ends (e.g. because
    it failed) is killed, with what it started, so it can't hold the lock or
    keep the test waiting."""
    started: list[subprocess.Popen[str]] = []

    def start(*args: str) -> subprocess.Popen[str]:
        command = start_process(
            [sys.executable, "-m", "tests.stack_entry", "-C", str(repo.path), *args],
            cwd=repo.tmp,
            # Unbuffered, so it prints that it's waiting as it starts to.
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        started.append(command)
        stderr = command.stderr
        assert stderr is not None
        # Read in a thread, to give up if it never says it's waiting.
        first_line: list[str] = []
        reader = threading.Thread(target=lambda: first_line.append(stderr.readline()), daemon=True)
        reader.start()
        reader.join(timeout=PROCESS_TIMEOUT)
        assert first_line == ["waiting for another git stack command in this repository to finish\n"]
        assert command.poll() is None
        return command

    yield start

    for command in started:
        if command.poll() is None:
            kill_tree(command)
        # Closes its pipes, once it's gone.
        with command:
            pass


def test_command_waits_for_another_holding_the_lock(
    repo: Repo, start_waiting_command: Callable[..., subprocess.Popen[str]]
) -> None:
    repo.make_stack()
    main_moves_on(repo)
    with lock_held_by_another_command(repo):
        restack = start_waiting_command("restack", "--latest")
    out, err = restack.communicate(timeout=PROCESS_TIMEOUT)

    assert restack.returncode == 0, err
    assert "restacking pr1 onto main" in out
    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])


def test_parent_prints_only_the_parent_after_waiting_for_the_lock(
    repo: Repo, start_waiting_command: Callable[..., subprocess.Popen[str]]
) -> None:
    """Saying it's waiting goes to stderr, so `$(git stack parent)` still
    gets the branch alone."""
    restack_finished_by_hand(repo)
    with lock_held_by_another_command(repo):
        parent = start_waiting_command("parent")
    out, err = parent.communicate(timeout=PROCESS_TIMEOUT)

    assert parent.returncode == 0, err
    assert out == "pr1\n"


def test_info_json_prints_only_its_list_after_waiting_for_the_lock(
    repo: Repo, start_waiting_command: Callable[..., subprocess.Popen[str]]
) -> None:
    restack_finished_by_hand(repo)
    with lock_held_by_another_command(repo):
        info = start_waiting_command("info", "--json")
    out, err = info.communicate(timeout=PROCESS_TIMEOUT)

    assert info.returncode == 0, err
    assert [branch["name"] for branch in json.loads(out)] == ["main", "pr1", "pr2", "pr3"]


def test_lock_is_shared_by_every_worktree(repo: Repo) -> None:
    repo.git("worktree", "add", "--quiet", "-b", "elsewhere", str(repo.tmp / "elsewhere"))

    assert (
        GitClient(repo.tmp / "elsewhere", process_env=ProcessEnv()).common_dir()
        == GitClient(repo.path, process_env=ProcessEnv()).common_dir()
    )


def test_config_write_waits_while_another_process_has_config_locked(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    # Newer versions of git wait for the lock themselves; older ones, and this
    # one with this setting, fail at once.
    repo.git("config", "core.configLockTimeout", "0")
    config_lock = repo.path / ".git" / "config.lock"
    config_lock.touch()
    unlocked = threading.Event()

    def unlock() -> None:
        # Set first: a write that lands as soon as the lock goes still finds it set.
        unlocked.set()
        config_lock.unlink()

    threading.Timer(0.1, unlock).start()

    client.git.config_set("pr1", "stackBase", "x")

    # It waited for the lock, rather than failing while it was held.
    assert unlocked.is_set()
    assert repo.config("pr1", "stackBase") == "x"


def test_config_write_gives_up_once_config_stays_locked(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a StackError, which the command line reports as its own. The runner retries while the config lock is held."""
    monkeypatch.setattr(plan_config, "write_config_changes", partial(write_config_changes, wait=0))
    repo.git("config", "core.configLockTimeout", "0")
    (repo.path / ".git" / "config.lock").touch()

    with pytest.raises(StackError, match="could not lock config file"):
        client.branch("pr1")


@pytest.mark.parametrize("optional", [True, False])
def test_a_step_gives_up_on_an_optional_write_once_config_stays_locked(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch, optional: bool
) -> None:
    """A cache's write (the remote's default branches) doesn't fail the command."""
    monkeypatch.setattr(plan_config, "write_config_changes", partial(write_config_changes, wait=0))
    repo.git("config", "core.configLockTimeout", "0")
    (repo.path / ".git" / "config.lock").touch()
    git = client.git

    with git.use_command_plan():
        node = git.config_writes([ConfigSet("remote.origin.stackDefaultBranchCache", "{}")], optional=optional)
        if optional:
            git.run_step(node)
        else:
            with pytest.raises(StackError, match="could not lock config file"):
                git.run_step(node)

    assert repo.git("config", "--default", "", "remote.origin.stackDefaultBranchCache") == ""


def test_info_writes_nothing_to_git_config(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    repo.commit("a", "main\n", "main c1")
    config = (repo.path / ".git" / "config").read_text()
    (repo.path / ".git" / "config.lock").touch()

    assert repo.branch_info("pr1").status is BranchStatus.NEEDS_RESTACK

    assert (repo.path / ".git" / "config").read_text() == config
    assert repo.cached_check("pr1", "stackConflictCheck") is not None
