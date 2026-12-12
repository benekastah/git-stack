import cProfile
import datetime
import os
import pathlib
import pstats
import re
import sys

import pytest

from git_stack import profiler
from tests.helpers import Repo, install_command

PROFILE_NAME = r"(?P<command>[a-z-]+)-\d{6}-(?P<pid>\d+)\.prof"


def profiles(directory: pathlib.Path) -> list[pathlib.Path]:
    return sorted(directory.glob("*/*.prof"))


def test_a_command_writes_its_profile_where_git_stack_profile_says(
    repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each command profiled writes its own stats file, in a directory for the day, named for the
    command, the time and the process, into the directory (made if it's missing), says where on
    stderr, and prints what it would have printed on stdout."""
    repo.make_stack()
    plain = repo.stack("show-stack", "pr2").stdout
    directory = tmp_path / "profiles" / "new"
    monkeypatch.setenv("GIT_STACK_PROFILE", str(directory))

    result = repo.stack("show-stack", "pr2")

    assert result.stdout == plain
    [profile] = profiles(directory)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", profile.parent.name)
    assert datetime.date.fromisoformat(profile.parent.name) >= datetime.date.today() - datetime.timedelta(days=1)
    match = re.fullmatch(PROFILE_NAME, profile.name)
    assert match and match["command"] == "show-stack" and match["pid"] == str(os.getpid())
    assert result.stderr == f"git stack: wrote the profile to {profile}\n"
    # The stats are of the command's own work.
    assert "show_stack" in pstats.Stats(str(profile)).get_stats_profile().func_profiles


def test_git_stack_profile_1_profiles_into_the_default_directory(
    repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    monkeypatch.setattr(profiler, "default_directory", lambda: tmp_path / "default")
    monkeypatch.setenv("GIT_STACK_PROFILE", "1")

    repo.stack("parent", "pr2")

    [profile] = profiles(tmp_path / "default")
    assert profile.name.startswith("parent-")


def test_the_default_directory_is_beside_the_performance_log(monkeypatch: pytest.MonkeyPatch) -> None:
    assert profiler.default_directory() == pathlib.Path.home() / ".local" / "git-stack" / "profiles"


def test_json_output_is_unchanged_when_profiled(
    repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    plain = repo.stack("--json", "parent", "pr2").stdout
    monkeypatch.setenv("GIT_STACK_PROFILE", str(tmp_path / "profiles"))

    assert repo.stack("--json", "parent", "pr2").stdout == plain


def test_no_profiler_runs_without_git_stack_profile(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.make_stack()

    def refuse() -> None:
        raise AssertionError("profiled without GIT_STACK_PROFILE")

    monkeypatch.setattr(cProfile, "Profile", refuse)

    assert repo.stack("show-stack", "pr2").stderr == ""


def test_a_profile_it_cant_write_leaves_the_command_alone(
    repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Profiling is for looking at a command, so failing to write the profile is a warning, and
    the command's output and exit status stay its own."""
    repo.make_stack()
    plain = repo.stack("show-stack", "pr2").stdout
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_STACK_PROFILE", str(blocker / "profiles"))

    result = repo.stack("show-stack", "pr2")

    assert result.stdout == plain
    assert "couldn't write the profile" in result.stderr


def test_a_failing_command_is_profiled_too(repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo.make_stack()
    monkeypatch.setenv("GIT_STACK_PROFILE", str(tmp_path / "profiles"))

    result = repo.stack("parent", "no-such-branch", expect_success=False)

    [profile] = profiles(tmp_path / "profiles")
    assert profile.name.startswith("parent-")
    assert str(profile) in result.stderr


def make_profile(directory: pathlib.Path, day: str, name: str, size: int, age: int) -> pathlib.Path:
    path = directory / day / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (1_000_000_000 + age, 1_000_000_000 + age))
    return path


def test_pruning_deletes_the_oldest_profiles_and_the_days_it_empties(tmp_path: pathlib.Path) -> None:
    oldest = make_profile(tmp_path, "2026-01-01", "sync-090000-1.prof", 400, age=1)
    older = make_profile(tmp_path, "2026-01-02", "push-090000-2.prof", 400, age=2)
    newer = make_profile(tmp_path, "2026-01-02", "info-100000-3.prof", 400, age=3)
    newest = make_profile(tmp_path, "2026-01-03", "info-090000-4.prof", 400, age=4)

    profiler.prune(tmp_path, 1000)

    assert profiles(tmp_path) == sorted([newer, newest])
    assert not oldest.parent.exists()
    assert not older.exists() and older.parent.exists()


def test_pruning_leaves_what_it_didnt_name_alone(tmp_path: pathlib.Path) -> None:
    other = [
        make_profile(tmp_path, "2026-01-01", "notes.txt", 400, age=1),
        make_profile(tmp_path, "keep", "sync-090000-1.prof", 400, age=1),
    ]
    (tmp_path / "perf.log").write_bytes(b"x" * 400)

    profiler.prune(tmp_path, 0)

    assert all(path.exists() for path in other)
    assert (tmp_path / "perf.log").exists()


def test_a_command_keeps_the_profiles_under_git_stack_profile_max_mb(
    repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    directory = tmp_path / "profiles"
    old = make_profile(directory, "2020-01-01", "sync-090000-1.prof", 600_000, age=0)
    monkeypatch.setenv("GIT_STACK_PROFILE", str(directory))
    monkeypatch.setenv("GIT_STACK_PROFILE_MAX_MB", "0.5")

    repo.stack("parent", "pr2")

    assert not old.exists()
    [profile] = profiles(directory)
    assert profile.name.startswith("parent-")


@pytest.mark.parametrize(("value", "expected"), [("", 100_000_000), ("2", 2_000_000), ("0.5", 500_000), ("0", 0)])
def test_max_bytes(value: str, expected: int) -> None:
    assert profiler.max_bytes({"GIT_STACK_PROFILE_MAX_MB": value} if value else {}) == expected


@pytest.mark.parametrize("value", ["lots", "-1", "inf", "nan"])
def test_a_max_that_isnt_a_size_keeps_the_default(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert profiler.max_bytes({"GIT_STACK_PROFILE_MAX_MB": value}) == 100_000_000
    assert "isn't a number of megabytes" in capsys.readouterr().err


def test_pruning_keeps_the_profile_just_written(tmp_path: pathlib.Path) -> None:
    older = make_profile(tmp_path, "2026-01-01", "sync-090000-1.prof", 400, age=1)
    written = make_profile(tmp_path, "2026-01-02", "info-090000-2.prof", 400, age=2)

    profiler.prune(tmp_path, 0, keep=written)

    assert profiles(tmp_path) == [written]
    assert not older.exists()


@pytest.fixture
def sampling(repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """GIT_STACK_SAMPLE with a sudo and a sampling profiler that log what they're asked to do
    (the real profiler can't attach to a process without root on macOS, or ptrace's leave on
    Linux). Returns the directory profiles go in."""
    install_command(tmp_path / "bin", "sudo", "tests.fake_sudo")
    monkeypatch.setattr(profiler, "SAMPLER", [sys.executable, "-m", "tests.fake_sampler"])
    monkeypatch.setenv("FAKE_SUDO_LOG", str(tmp_path / "sudo.log"))
    monkeypatch.setenv("FAKE_SAMPLER_LOG", str(tmp_path / "sampler.log"))
    monkeypatch.setenv("GIT_STACK_SAMPLE", "1")
    monkeypatch.setenv("GIT_STACK_PROFILE", str(tmp_path / "profiles"))
    return tmp_path / "profiles"


def test_sampling_runs_the_command_in_a_child_with_the_profiler_attached_as_root(
    repo: Repo, tmp_path: pathlib.Path, sampling: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sudo asks for a password first, the command runs as the user, unprofiled itself, and the
    profiler runs through sudo, attached to it, writing into a file that's the user's."""
    repo.make_stack()
    monkeypatch.delenv("GIT_STACK_SAMPLE")
    monkeypatch.delenv("GIT_STACK_PROFILE")
    plain = repo.stack("show-stack", "pr2").stdout
    monkeypatch.setenv("GIT_STACK_SAMPLE", "1")
    monkeypatch.setenv("GIT_STACK_PROFILE", str(sampling))

    result = repo.stack("show-stack", "pr2")

    assert result.stdout == plain
    [profile] = profiles(sampling)  # one: the child didn't profile itself too
    assert profile.name.startswith("show-stack-")
    assert result.stderr.endswith(f"git stack: wrote the profile to {profile}\n")
    sudo_calls = (tmp_path / "sudo.log").read_text(encoding="utf-8").splitlines()
    assert sudo_calls[0] == "-v"
    assert sudo_calls[1].startswith("-n ") and " -m tests.fake_sampler attach --all-threads --pstats" in sudo_calls[1]
    [attached] = (tmp_path / "sampler.log").read_text(encoding="utf-8").splitlines()
    assert attached.split()[-3:-1] == ["-o", str(profile)]
    assert int(attached.split()[-1]) != os.getpid()


def test_sampling_passes_the_commands_exit_status_through(repo: Repo, sampling: pathlib.Path) -> None:
    repo.make_stack()

    result = repo.stack("parent", "no-such-branch", expect_success=False)

    assert result.returncode == 1
    assert "isn't in a stack" in result.stderr


def test_sampling_runs_nothing_if_sudo_refuses(
    repo: Repo, tmp_path: pathlib.Path, sampling: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    monkeypatch.setenv("FAKE_SUDO_REFUSE", "1")

    result = repo.stack("show-stack", "pr2", expect_success=False)

    assert result.stdout == ""
    assert "sudo refused" in result.stderr
    assert not (tmp_path / "sampler.log").exists()


def test_a_command_runs_unprofiled_under_another_profiler(
    repo: Repo, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python allows one profiler at a time, so inside one already running (e.g. a script that
    calls git-stack, profiled itself), the command still runs, and says it wasn't profiled."""
    repo.make_stack()
    plain = repo.stack("show-stack", "pr2").stdout
    monkeypatch.setenv("GIT_STACK_PROFILE", str(tmp_path / "profiles"))
    outer = cProfile.Profile()
    outer.enable()
    try:
        result = repo.stack("show-stack", "pr2")
    finally:
        outer.disable()

    assert result.stdout == plain
    assert "another profiler is running" in result.stderr
    assert profiles(tmp_path / "profiles") == []
