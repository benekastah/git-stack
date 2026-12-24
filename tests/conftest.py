import faulthandler
import os
import pathlib
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from typing import Any

import git_client.client
import pytest
from git_client import ConfigSet, ConfigUnset, Git, config_get
from git_client.plan import Plan

from git_stack import events
from git_stack.adapters import github
from git_stack.git import GIT_VARIABLE, GitClient
from git_stack.stack import StackClient
from tests import operations
from tests.git_support import GitCall, isolate_libgit2_config, real_git, without_config
from tests.helpers import FakeGitHub, InProcessGh, Repo, install_command

ROOT = pathlib.Path(__file__).resolve().parent.parent


CI_WORKERS = 8
"""pytest -n auto's workers in CI, rather than one per CPU (3 or 4 on its runners): the tests
spend most of their time waiting for the git processes they start, and the files they write,
so more keep the CPUs busy."""


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    """-n auto's workers: CI_WORKERS in CI ($CI set), unless PYTEST_XDIST_AUTO_NUM_WORKERS
    says how many; otherwise (None) pytest-xdist's own choice."""
    if os.environ.get("CI") and "PYTEST_XDIST_AUTO_NUM_WORKERS" not in os.environ:
        return CI_WORKERS
    return None


# git itself, rather than a wrapper (such as git-ai) or shim on PATH, which can
# make each of the tests' many git processes several times slower. git-stack,
# which reads $GIT_STACK_GIT, runs it too.
os.environ[GIT_VARIABLE] = real_git()
GIT_EXEC_PATH = pathlib.Path(real_git()).parent


HANG_TIMEOUT = 60
"""Seconds after which fail_hung_test ends a test: over how long the slowest takes (about 5
seconds on a laptop, and CI's Windows runners are about 6 times slower, and vary by up to 2
times), and over helpers.PROCESS_TIMEOUT, whose failure says more; and short enough that a hang
reports itself inside CI's time limits (3 minutes for the Linux test and coverage jobs, which take
about 2) rather than being cut off with them. A hang late in coverage has only a few seconds to
spare, so raising that job's limit or growing its run means revisiting this."""
LARGE_HANG_TIMEOUT = 25 * 60
"""HANG_TIMEOUT for the tests marked large, under large.yml's job limit."""

_hang_report: list[int] = []
"""A file descriptor for the process's stderr as it was before pytest captured it."""


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "large: a test of a large repository (tests/large); run by `dev.py large-tests`, never by default"
    )
    # pytest doesn't capture stderr while it configures, but does during each test, when what
    # fail_hung_test wrote to it would be lost as the process exits.
    _hang_report.append(os.dup(2))


def pytest_unconfigure(config: pytest.Config) -> None:
    while _hang_report:
        os.close(_hang_report.pop())


@pytest.fixture(autouse=True)
def fail_hung_test(request: pytest.FixtureRequest) -> Iterator[None]:
    """Past HANG_TIMEOUT, print every thread's traceback, and end the process running the test
    (pytest-xdist's worker, which it replaces, reporting the test as failed): a test that
    deadlocks, e.g. on git-stack's lock, then fails, and says where, rather than hang the run
    until CI's time limit. The fixtures that a test uses with a wider scope, which may take
    longer, are set up before it starts."""
    timeout = LARGE_HANG_TIMEOUT if request.node.get_closest_marker("large") else HANG_TIMEOUT
    faulthandler.dump_traceback_later(timeout, exit=True, file=_hang_report[-1])
    yield
    faulthandler.cancel_dump_traceback_later()


def pytest_ignore_collect(collection_path: pathlib.Path, config: pytest.Config) -> bool | None:
    """Collect tests/large only when `-m large` asks for it: building and copying the repository
    takes minutes and a few hundred MB, so it's never part of `dev.py tests` or CI's test jobs."""
    if collection_path == ROOT / "tests" / "large" and "large" not in (config.getoption("markexpr") or ""):
        return True
    return None


TEST_GIT_CONFIG = """\
[user]
    name = Test
    email = test@example.com
[init]
    defaultBranch = main
[maintenance]
    auto = false
[gc]
    auto = 0
[core]
    excludesFile =
    attributesFile =
"""


@pytest.fixture(scope="session", autouse=True)
def git_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[pathlib.Path]:
    """Isolate Git and libgit2 before constructing session-scoped repositories."""
    directory = tmp_path_factory.mktemp("git-environment")
    global_config = directory / ".gitconfig"
    global_config.write_text(TEST_GIT_CONFIG, encoding="utf-8")
    ceilings = (tmp_path_factory.getbasetemp().resolve(), pathlib.Path(tempfile.gettempdir()).resolve())

    with pytest.MonkeyPatch.context() as patch, isolate_libgit2_config(directory):
        for name in tuple(os.environ):
            if (name.startswith("GIT_") and name != GIT_VARIABLE) or name == "SSH_ASKPASS":
                patch.delenv(name)
        # NO_COLOR spares `info` its `git config --get-colorbool`, so a developer's setting
        # would change the processes a test counts, and what `info` prints.
        patch.delenv("NO_COLOR", raising=False)
        patch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
        patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        patch.setenv("GIT_ATTR_NOSYSTEM", "1")
        patch.setenv("GIT_CEILING_DIRECTORIES", os.pathsep.join(map(str, ceilings)))
        patch.setenv("GIT_ALLOW_PROTOCOL", "file")
        patch.setenv("GIT_TERMINAL_PROMPT", "0")
        patch.setenv("GIT_EDITOR", "true")
        # py-git-client notes HOME and XDG_CONFIG_HOME at its first in-process read and then
        # answers by git when they differ, so a worker whose first read is in a test that sets
        # HOME would start a process for every read after it.
        warm = directory / "warm"
        subprocess.run([real_git(), "init", "--quiet", str(warm)], check=True)
        config_get(Git(str(warm)), "user.name")

        yield global_config


@pytest.fixture(autouse=True)
def git_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, git_environment: pathlib.Path
) -> Iterator[pathlib.Path]:
    """Give each test its own global config and a working directory outside any repository."""
    directory = tmp_path_factory.mktemp("git-environment")
    config = directory / ".gitconfig"
    shutil.copyfile(git_environment, config)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.chdir(directory)

    with isolate_libgit2_config(directory):
        yield config


@pytest.fixture
def performance_log(tmp_path: pathlib.Path) -> pathlib.Path:
    """A log path for tests that enable performance reporting."""
    return tmp_path / "perf log" / "perf.log"


@pytest.fixture
def performance_enabled(git_config: pathlib.Path, performance_log: pathlib.Path) -> None:
    with git_config.open("a", encoding="utf-8") as config:
        config.write(f'\n[stack]\n\tperfLog = "{performance_log.as_posix()}"\n')


def make_repositories(directory: pathlib.Path) -> None:
    """origin.git, local and forge as the repo fixture starts with them."""
    repo = Repo(path=directory / "local", origin=directory / "origin.git", forge=directory / "forge", tmp=directory)
    repo.git("init", "--quiet", "--bare", str(repo.origin), cwd=directory)
    repo.git("clone", "--quiet", str(repo.origin), str(repo.path), cwd=directory)
    for name in ("a", "b", "c"):
        repo.write(name, "base\n")
    repo.git("add", ".")
    repo.git("commit", "--quiet", "-m", "init")
    repo.git("push", "--quiet", "--set-upstream", "origin", "main")
    repo.git("clone", "--quiet", str(repo.origin), str(repo.forge), cwd=directory)


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory: pytest.TempPathFactory, git_environment: pathlib.Path) -> pathlib.Path:
    """Build a repository and its two clones once per test worker."""
    directory = tmp_path_factory.mktemp("repo-template")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_CONFIG_GLOBAL", str(git_environment))
        make_repositories(directory)
    for sample in directory.glob("**/hooks/*.sample"):
        sample.unlink()
    return directory


@pytest.fixture(params=[1, 3, 10], ids=lambda size: f"{size}-branches")
def chain(repo: Repo, request: pytest.FixtureRequest) -> list[str]:
    """A stack of 1, 3 and 10 branches, the last checked out: the sizes the performance tests
    (tests/test_operations_*.py) run each scenario at, to show what grows with the stack. A
    fixture, so that the commits it makes aren't counted by a decorator on the test."""
    return repo.make_chain(request.param)


@pytest.fixture
def separate_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """For performance tests: git stack runs only as a process of its own (`Repo.stack_process`),
    as a user runs it, so nothing Python caches in this process between runs skews a count."""

    def refuse(self: Repo, *args: str, **kwargs: Any) -> None:
        pytest.fail(
            "a performance test runs git stack with stack_process: in this process, Python caches what it learns"
        )

    monkeypatch.setattr(Repo, "stack", refuse)


@pytest.fixture(autouse=True)
def commands_run_each_plan_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a push, sync (or pull) or clean, or a preview of one, that executes a plan for real a second
    time, which py-git-client refuses after 4489abd (docs/plan-port.md, phase D), or dry-runs it after
    its real run."""
    running = 0
    # The plans themselves, so no other plan is made with one's id.
    ran: dict[int, Plan] = {}
    execute = Plan.execute

    def once(plan: Plan, *, dry_run: bool = False) -> None:
        if running:
            assert id(plan) not in ran, f"a command executed a plan again: {plan!r}"
            if not dry_run:
                ran[id(plan)] = plan
        execute(plan, dry_run=dry_run)

    def while_running(method: Any) -> Any:
        def run(*args: Any, **kwargs: Any) -> Any:
            nonlocal running
            running += 1
            try:
                return method(*args, **kwargs)
            finally:
                running -= 1

        return run

    monkeypatch.setattr(Plan, "execute", once)
    for command in ("push", "preview_push", "sync", "preview_sync", "clean", "preview_clean"):
        monkeypatch.setattr(StackClient, command, while_running(getattr(StackClient, command)))


@pytest.fixture(autouse=True)
def count_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the git processes and gh commands a test runs, for tests.operations.expect_operations."""
    operations.install(monkeypatch)


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[GitCall]:
    calls: list[GitCall] = []
    process, popen = git_client.client.start_process, git_client.client.start_popen

    def recording(git: Git, args: Sequence[str], *rest: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(GitCall(without_config(args), git.program))
        return process(git, args, *rest, **kwargs)

    def recording_popen(git: Git, args: Sequence[str], *rest: Any) -> subprocess.Popen[bytes]:
        calls.append(GitCall(without_config(args), git.program))
        return popen(git, args, *rest)

    # Where every git process of every client starts (the seam git_client's own git_calls uses).
    monkeypatch.setattr(git_client.client, "start_process", recording)
    monkeypatch.setattr(git_client.client, "start_popen", recording_popen)
    return calls


@pytest.fixture
def config_writes(monkeypatch: pytest.MonkeyPatch) -> list[ConfigSet | ConfigUnset]:
    """Each setting git-stack writes, in order (a write is in this process, so no git process shows it)."""
    changes: list[ConfigSet | ConfigUnset] = []
    write = GitClient._write_configs  # pyright: ignore[reportPrivateUsage]

    def recording(self: GitClient, batch: Sequence[ConfigSet | ConfigUnset]) -> None:
        changes.extend(batch)
        write(self, batch)

    monkeypatch.setattr(GitClient, "_write_configs", recording)
    return changes


@pytest.fixture
def repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, repo_template: pathlib.Path) -> Repo:
    """A repository with a, b and c committed to main and pushed to origin,
    made once per test worker and copied for each test, which is much quicker
    than making them with git each time.

    PATH has tmp_path / "bin" first, which other fixtures can add commands to
    (see install_command), then GIT_EXEC_PATH, so git is the git there; and
    PYTHONPATH has the repository's root, so git stack runs from it.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), str(GIT_EXEC_PATH), os.environ["PATH"]]))
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    repos = tmp_path / "repos"
    shutil.copytree(repo_template, repos, symlinks=True)
    repo = Repo(path=repos / "local", origin=repos / "origin.git", forge=repos / "forge", tmp=repos)
    for clone in (repo.path, repo.forge):
        repo.git("remote", "set-url", "origin", str(repo.origin), cwd=clone)
    return repo


@pytest.fixture
def gh(repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """Make repo look like a GitHub repository, with tests/fake_gh.py as gh."""
    # For git-stack run as a process of its own; in this one, the adapter
    # runs fake_gh in the test's process (see InProcessGh), which is much
    # quicker than starting Python for each gh command.
    install_command(tmp_path / "bin", "gh", "tests.fake_gh")
    monkeypatch.setattr(github, "subprocess", InProcessGh())
    gh = FakeGitHub(tmp_path / "gh-state.json")
    gh.save({"prs": [], "calls": [], "fail": []})
    monkeypatch.setenv("FAKE_GH_STATE", str(gh.state_path))
    # Look like a GitHub repository while still using the local origin.
    url = "https://github.com/acme/widgets.git"
    repo.git("config", f"url.{repo.origin}.insteadOf", url)
    repo.git("config", "remote.origin.url", url)
    return gh


@pytest.fixture
def client(repo: Repo) -> StackClient:
    """A StackClient working in repo, as a script would use one."""
    return repo.client


@pytest.fixture
def emitted(repo: Repo) -> list[events.Event]:
    """The events client has emitted."""
    return repo.emitted
