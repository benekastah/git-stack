"""Profiling a git-stack command, when GIT_STACK_PROFILE or GIT_STACK_SAMPLE asks for it.

GIT_STACK_PROFILE profiles the command in its own process with cProfile, which needs nothing
more, but keeps one call stack for every thread, so worker threads' cumulative times are
unreliable (their own times are right). GIT_STACK_SAMPLE=1 runs the command in a child process
instead and attaches Python's sampling profiler to it, which sees each thread as it is, but has
to read another process's memory: on macOS only root may, so it asks sudo first.

Each profile is a file of its own, `<directory>/YYYY-MM-DD/<command>-HHMMSS-<pid>.prof`, in
pstats' format, and the oldest are deleted to keep the directory under GIT_STACK_PROFILE_MAX_MB,
so profiling can stay on, and a slow command's profile is there to look at afterwards."""

import contextlib
import cProfile
import datetime
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
from collections.abc import Generator, Mapping

PROFILE_ENV = "GIT_STACK_PROFILE"
"""1 for the default directory, or a directory, to profile each command into."""
SAMPLE_ENV = "GIT_STACK_SAMPLE"
"""1 to profile with the sampling profiler instead of cProfile."""
MAX_MB_ENV = "GIT_STACK_PROFILE_MAX_MB"
"""How many megabytes of profiles to keep (DEFAULT_MAX_MB if unset)."""
DEFAULT_MAX_MB = 100

SAMPLER = [sys.executable, "-m", "profiling.sampling"]
"""How to start the sampling profiler (replaced in tests, which can't attach to a process)."""

_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_PROFILE = re.compile(r".+-\d{6}-\d+\.prof")


def default_directory() -> pathlib.Path:
    """Where profiles go unless GIT_STACK_PROFILE names a directory: beside the performance
    log the README suggests."""
    return pathlib.Path.home() / ".local" / "git-stack" / "profiles"


def profile_directory(environ: Mapping[str, str]) -> pathlib.Path | None:
    """The directory environ asks to profile into, or None to profile nothing."""
    value = environ.get(PROFILE_ENV, "")
    if value not in ("", "1"):
        return pathlib.Path(value).expanduser()
    if value == "1" or sampling(environ):
        return default_directory()
    return None


def sampling(environ: Mapping[str, str]) -> bool:
    return environ.get(SAMPLE_ENV, "") == "1"


def max_bytes(environ: Mapping[str, str]) -> int:
    value = environ.get(MAX_MB_ENV, "")
    if not value:
        return DEFAULT_MAX_MB * 1_000_000
    try:
        megabytes = float(value)
    except ValueError:
        megabytes = math.nan
    if not 0 <= megabytes < math.inf:
        print(
            f"git stack: {MAX_MB_ENV}={value!r} isn't a number of megabytes; keeping {DEFAULT_MAX_MB}",
            file=sys.stderr,
        )
        return DEFAULT_MAX_MB * 1_000_000
    return int(megabytes * 1_000_000)


def profile_path(directory: pathlib.Path, command: str) -> pathlib.Path:
    """A file for this process's profile of command, in a directory for the day it started,
    named for the time (without colons, which Windows forbids) and the process, so a git-stack
    that one of this one's hooks starts in the same second writes its own."""
    started = datetime.datetime.now()
    return directory / f"{started:%Y-%m-%d}" / f"{command}-{started:%H%M%S}-{os.getpid()}.prof"


def prune(directory: pathlib.Path, limit: int, keep: pathlib.Path | None = None) -> None:
    """Delete the oldest profiles in directory's day directories until the rest take no more
    than limit bytes, then the day directories it emptied, but never keep (the profile just
    written, whose path the command prints). Only names this module gives are touched; another
    process may be pruning too, so a file already gone is fine."""
    profiles: list[tuple[float, int, pathlib.Path]] = []
    with contextlib.suppress(OSError):
        for day in directory.iterdir():
            if not _DAY.fullmatch(day.name) or not day.is_dir():
                continue
            for path in day.iterdir():
                if _PROFILE.fullmatch(path.name) and path != keep:
                    with contextlib.suppress(OSError):
                        status = path.stat()
                        profiles.append((status.st_mtime, status.st_size, path))
    total = sum(size for _, size, _ in profiles)
    if keep is not None:
        with contextlib.suppress(OSError):
            total += keep.stat().st_size
    for _, size, path in sorted(profiles):
        if total <= limit:
            break
        with contextlib.suppress(OSError):
            path.unlink()
        total -= size
        with contextlib.suppress(OSError):
            path.parent.rmdir()  # only once it's empty


@contextlib.contextmanager
def profiled(directory: pathlib.Path, command: str, environ: Mapping[str, str]) -> Generator[None]:
    """Profile what runs inside with cProfile, then write the stats into directory, prune it,
    and say where on stderr. A profile it can't write is a warning: the command's result is its
    own."""
    path = profile_path(directory, command)
    profile = cProfile.Profile()
    try:
        profile.enable()
    except ValueError:  # Python runs one profiler at a time
        print("git stack: not profiled: another profiler is running in this process", file=sys.stderr)
        yield
        return
    try:
        yield
    finally:
        profile.disable()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            profile.dump_stats(path)
        except OSError as error:
            print(f"git stack: couldn't write the profile to {path}: {error}", file=sys.stderr)
        else:
            prune(directory, max_bytes(environ), keep=path)
            print(f"git stack: wrote the profile to {path}", file=sys.stderr)


def run_sampled(argv: list[str], directory: pathlib.Path, command: str, environ: Mapping[str, str]) -> int:
    """Run `git stack <argv>` in a child process, without the variables that ask for profiling
    (so it doesn't do this again), with the sampling profiler attached, and return its exit
    status. sudo, where there is one, asks for a password first: the profiler runs as root, but
    the command doesn't, so what it writes in the repository stays the user's."""
    path = profile_path(directory, command)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Made by us, the file stays ours when the profiler, as root, writes into it.
        path.touch()
    except OSError as error:
        print(f"git stack: couldn't write the profile to {path}: {error}", file=sys.stderr)
        return 1
    sudo = shutil.which("sudo")
    if sudo is not None and subprocess.run([sudo, "-v"], check=False).returncode != 0:
        print("git stack: sudo refused, so the command wasn't profiled or run", file=sys.stderr)
        return 1
    environment = {name: value for name, value in environ.items() if name not in (PROFILE_ENV, SAMPLE_ENV)}
    child = subprocess.Popen([sys.executable, "-m", "git_stack", *argv], env=environment)
    as_root = [sudo, "-n"] if sudo is not None else []
    attach = [*SAMPLER, "attach", "--all-threads", "--pstats", "--no-summary", "-o", str(path), str(child.pid)]
    sampler = subprocess.Popen([*as_root, *attach])
    try:
        status = child.wait()
        profiled_ok = sampler.wait() == 0
    except KeyboardInterrupt:
        # The terminal interrupts both processes too; wait for them to finish.
        status = child.wait()
        profiled_ok = sampler.wait() == 0
    if profiled_ok:
        prune(directory, max_bytes(environ), keep=path)
        print(f"git stack: wrote the profile to {path}", file=sys.stderr)
    else:
        print(f"git stack: the sampling profiler failed; see its output above ({path})", file=sys.stderr)
    return status
