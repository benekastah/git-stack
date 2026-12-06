"""CheckCache, where StackCore.remembered keeps its answers."""

import json
import pathlib

import pytest

from git_stack.check_cache import CheckCache
from git_stack.stack import StackClient
from tests.helpers import Repo


def written(path: pathlib.Path) -> dict[str, dict[str, str]]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_answers_are_written_only_when_flushed(tmp_path: pathlib.Path) -> None:
    """A check's answer is the plan's result, written once the command is done with it: the file
    isn't touched until then, but the answer is there to read at once."""
    path = tmp_path / "git-stack-cache.json"
    cache = CheckCache(path)

    cache.set("pr1", "stackConflictCheck", "abc def false")
    cache.forget("pr2")

    assert not path.exists()
    assert cache.get("pr1", "stackConflictCheck") == "abc def false"

    cache.flush(tracked={"pr1"})

    assert written(path) == {"pr1": {"stackConflictCheck": "abc def false"}}


def test_flushing_keeps_what_another_process_wrote_and_forgets_untracked_branches(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "git-stack-cache.json"
    cache = CheckCache(path)
    assert cache.get("pr1", "stackConflictCheck") is None  # read before the other process writes
    path.write_text(
        json.dumps({"pr2": {"stackConflictCheck": "theirs"}, "pr3": {"k": "v"}, "gone": {"k": "v"}}), encoding="utf-8"
    )

    cache.set("pr1", "stackConflictCheck", "ours")
    cache.forget("pr3")
    cache.flush(tracked={"pr1", "pr2", "pr3"})

    assert written(path) == {"pr1": {"stackConflictCheck": "ours"}, "pr2": {"stackConflictCheck": "theirs"}}


def test_forgetting_some_keys_keeps_the_rest(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "git-stack-cache.json"
    path.write_text(json.dumps({"pr1": {"a": "1", "b": "2"}}), encoding="utf-8")
    cache = CheckCache(path)

    cache.forget("pr1", ["a"])

    assert cache.get("pr1", "a") is None
    cache.flush(tracked={"pr1"})
    assert written(path) == {"pr1": {"b": "2"}}


def test_flushing_nothing_writes_nothing(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "git-stack-cache.json"

    CheckCache(path).flush(tracked={"pr1"})

    assert not path.exists()


def test_a_failed_write_leaves_no_temporary_file(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = CheckCache(tmp_path / "git-stack-cache.json")

    def refuse(self: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
        # As on Windows, while another process has the file open.
        raise PermissionError(f"{target} is in use")

    monkeypatch.setattr(pathlib.Path, "replace", refuse)

    cache.set("pr1", "stackConflictCheck", "abc def false")
    cache.flush(tracked={"pr1"})

    assert list(tmp_path.iterdir()) == []
    # Failing to write only means checking again.
    assert cache.get("pr1", "stackConflictCheck") == "abc def false"


# clean takes the lock itself, not through a decorator.
@pytest.mark.parametrize("command", ["info", "clean"])
def test_a_command_writes_the_cache_once_when_it_ends(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    repo.make_stack()
    writes: list[dict[str, dict[str, str]]] = []
    write = CheckCache._write  # pyright: ignore[reportPrivateUsage]

    def count(self: CheckCache, entries: dict[str, dict[str, str]]) -> None:
        # Outside the command's plan, which a read made while writing would resume.
        assert client.git._command_plan is None  # pyright: ignore[reportPrivateUsage]
        writes.append(entries)
        write(self, entries)

    monkeypatch.setattr(CheckCache, "_write", count)

    getattr(client, command)()

    assert len(writes) == 1
    assert set(writes[0]) == {"pr1", "pr2", "pr3"}
