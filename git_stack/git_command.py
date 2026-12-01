"""Git executable selection and the variables git-stack adds to what it starts."""

import os
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path

# These variables can direct Git to a different repository, config or graph.
GIT_REPOSITORY_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_GRAFT_FILE",
        "GIT_SHALLOW_FILE",
        "GIT_REPLACE_REF_BASE",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
    }
)


class ProcessEnv:
    """Variables for the processes a command starts (git, and so its hooks, and gh) on top of
    os.environ, which stays as it is: changing it would race with C code reading it in other
    threads of a host process using git-stack, and reach what they start too. A command's
    clients share one (see GitClient.at), so its threads and its clients for other worktrees
    pass the variables on too, and another command's clients don't."""

    def __init__(self) -> None:
        # Replaced whole, never changed, so a thread starting a process meanwhile reads the
        # old variables or the new ones.
        self.variables: Mapping[str, str] = {}

    @contextmanager
    def adding(self, variables: Mapping[str, str]) -> Generator[None]:
        """Add variables to what processes started meanwhile get."""
        before = self.variables
        self.variables = {**before, **variables}
        try:
            yield
        finally:
            self.variables = before

    def environ(self) -> dict[str, str] | None:
        """A whole environment for a process that isn't git's (e.g. gh): os.environ with the
        variables, or None, for os.environ as it is, if there are none."""
        return {**os.environ, **self.variables} if self.variables else None


def find_git(variable: str) -> str:
    if program := os.environ.get(variable):
        if sys.platform == "win32" and Path(program).suffix.lower() in {".bat", ".cmd"}:
            raise ValueError(f"${variable} must name an executable, not a batch file")
        return program
    executable = "git.exe" if sys.platform == "win32" else "git"
    for directory in os.get_exec_path():
        # A repository can contain its own executable. Ignore relative PATH entries.
        candidate = Path(directory) / executable
        if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise FileNotFoundError(f"git isn't in any directory on PATH; ${variable} can name it")
