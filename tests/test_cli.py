"""The CLI: how each command maps its arguments onto StackClient, and prints
what it returns. StackClient is a mock; tests/test_end_to_end.py runs the
real thing."""

import json
import sys
from typing import Any
from unittest.mock import create_autospec

import pytest

from git_stack import events
from git_stack.adapters.git import PullRequestLink, PullRequestState
from git_stack.adapters.github import PRProtection
from git_stack.cli import main
from git_stack.core import CURRENT_GROUP, Delete
from git_stack.errors import StackError
from git_stack.git import GIT_VARIABLE, GitClient
from git_stack.json_fields import to_json
from git_stack.stack import (
    BranchInfo,
    BranchStatus,
    CleanAction,
    CleanPreview,
    ImportAction,
    ImportResult,
    ImportStep,
    ImportStepWithoutPr,
    Integrated,
    PrsResult,
    PullRequestAction,
    PullRequestStep,
    PushResult,
    Renamed,
    StackClient,
    SyncResult,
    Tracked,
    Unreverted,
    Untracked,
)
from git_stack.stacks import Ownership

# A stack, and how print_tree draws it without color.
STACK = [
    BranchInfo("main", None, None, current=False),
    BranchInfo("pr1", "main", BranchStatus.UP_TO_DATE, current=True),
]
STACK_TREE = "main\n└─ pr1 *\n"


@pytest.fixture(scope="session")
def autospec_stack() -> Any:
    """A mock StackClient whose methods check their arguments against the real
    ones, made once: create_autospec takes about 50ms, most of this file's
    time if each test made its own."""
    stack = create_autospec(StackClient, instance=True)
    stack.git = create_autospec(GitClient, instance=True)
    return stack


@pytest.fixture
def stack(autospec_stack: Any) -> Any:
    """autospec_stack, as no test has used it: with no calls recorded, and
    these return values."""
    stack = autospec_stack
    stack.reset_mock(return_value=True, side_effect=True)
    stack.git.config_text.return_value = ""
    stack.git.config_int.return_value = 0
    stack.git.color_enabled.return_value = False
    stack.git.config_value.return_value = None  # every setting unset
    stack.branch.return_value = "main"
    stack.integrate.return_value = Integrated("combined", "abc")
    stack.git.config_get.return_value = None
    stack.track.return_value = []
    stack.import_stacks.return_value = ImportResult([], [])
    stack.untrack.return_value = [Untracked("pr1", children=())]
    stack.rename.return_value = Renamed("old", "new", children=(), upstream=None)
    stack.info.return_value = []
    stack.sync.return_value = SyncResult([], [])
    stack.push.return_value = PushResult(["pr1"], [])
    stack.clean.return_value = []
    stack.prs.return_value = PrsResult([], [])
    stack.next.return_value = "pr2"
    stack.prev.return_value = "main"
    stack.parent.return_value = "main"
    stack.base.return_value = "a" * 40
    stack.show_stack.return_value = ["pr1", "pr2"]
    stack.group_add.return_value = ["pr1"]
    stack.group_remove.return_value = []
    stack.group_rename.return_value = ("old", [])
    return stack


@pytest.mark.parametrize(
    ("argv", "method", "args", "kwargs"),
    [
        (["branch", "pr1"], "branch", ("pr1",), {"group": None, "from_branch": None}),
        (["create", "pr1"], "branch", ("pr1",), {"group": None, "from_branch": None}),
        (["create", "pr1", "--group", "feat"], "branch", ("pr1",), {"group": "feat", "from_branch": None}),
        (["branch", "pr1", "--group", "feat"], "branch", ("pr1",), {"group": "feat", "from_branch": None}),
        (["create", "pr2", "--from", "pr1"], "branch", ("pr2",), {"group": None, "from_branch": "pr1"}),
        (["track", "main"], "track", ("main", []), {"base": None}),
        (["track", "main", "pr1", "pr2", "--base", "abc123"], "track", ("main", ["pr1", "pr2"]), {"base": "abc123"}),
        (
            ["import"],
            "import_stacks",
            (),
            {"remote": None, "dry_run": False, "force": False, "author": None, "branches": [], "prs": []},
        ),
        (
            ["import", "-n", "--remote", "upstream", "--author", "alice", "api", "12", "--pr", "3", "--pr", "4"],
            "import_stacks",
            (),
            {
                "remote": "upstream",
                "dry_run": True,
                "force": False,
                "author": "alice",
                "branches": ["api", "12"],
                "prs": ["3", "4"],
            },
        ),
        (
            ["autocreate", "-f"],
            "import_stacks",
            (),
            {"remote": None, "dry_run": False, "force": True, "author": None, "branches": [], "prs": []},
        ),
        (["untrack"], "untrack", ([],), {}),
        (["untrack", "pr1", "pr2"], "untrack", (["pr1", "pr2"],), {}),
        (["rename", "new"], "rename", ("new",), {"old": None}),
        (["rename", "old", "new"], "rename", ("new",), {"old": "old"}),
        (["info"], "info", ([], []), {"count_lines": False, "offline": True, "current": True}),
        (
            ["info", "fix-*", "-g", "search"],
            "info",
            (["fix-*"], ["search"]),
            {"count_lines": False, "offline": True, "current": True},
        ),
        (["info", "--json"], "info", ([], []), {"count_lines": False, "offline": True, "current": True}),
        (["info", "--all", "--json"], "info", (), {"count_lines": False, "offline": True}),
        (["info", "-a"], "info", (), {"count_lines": False, "offline": True}),
        (["info", "--prs"], "info", ([], []), {"count_lines": False, "offline": False, "current": True}),
        (["info", "--all", "--prs"], "info", (), {"count_lines": False, "offline": False}),
        (["info", "-g"], "info", ([], [CURRENT_GROUP]), {"count_lines": False, "offline": True, "current": True}),
        (["info", "--group="], "info", ([], [""]), {"count_lines": False, "offline": True, "current": True}),
        (["info", "-alp"], "info", (), {"count_lines": True, "offline": False}),
        (
            ["pull"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": False, "push": False, "ignore_reverts": []},
        ),
        (
            ["pull", "-l"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": True, "push": False, "ignore_reverts": []},
        ),
        (["next"], "next", (), {}),
        (["prev"], "prev", (), {}),
        (["restack"], "restack", ([], []), {"onto": None, "latest": False}),
        (["restack", "combined", "--force"], "restack", (["combined"], []), {"onto": None, "latest": False}),
        (
            ["integrate", "--adopt", "combined", "a", "b", "--root", "release"],
            "integrate",
            ("combined", ["a", "b"]),
            {"root": "release", "group": False, "adopt": True, "abort": False},
        ),
        (["restack", "--prs"], "restack", ([], []), {"onto": None, "latest": False}),
        (["restack", "-l"], "restack", ([], []), {"onto": None, "latest": True}),
        (["restack", "--allow-shared"], "restack", ([], []), {"onto": None, "latest": False}),
        (["restack", "pr2", "--onto", "main"], "restack", (["pr2"], []), {"onto": "main", "latest": False}),
        (
            ["restack", "--onto", "main", "--latest"],
            "restack",
            ([], []),
            {"onto": "main", "latest": True},
        ),
        (
            ["sync"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": False, "push": True, "ignore_reverts": []},
        ),
        (
            ["sync", "-l"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": True, "push": True, "ignore_reverts": []},
        ),
        (
            ["sync", "--allow-shared"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": False, "push": True, "ignore_reverts": []},
        ),
        (
            ["sync", "--prs", "--force"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": False, "push": True, "ignore_reverts": []},
        ),
        (
            ["sync", "--prs", "--all-prs"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": False, "push": True, "ignore_reverts": []},
        ),
        (
            ["sync", "b", "-g", "one", "--group", "two", "--remote", "upstream", "-d", "local", "--latest"],
            "sync",
            (["b"], ["one", "two"]),
            {"remote": "upstream", "delete": Delete.LOCAL, "latest": True, "push": True, "ignore_reverts": []},
        ),
        (["clean"], "clean", (), {"remote": None, "delete": None, "ignore_reverts": []}),
        (
            ["clean", "--delete", "both", "--ignore-revert", "a", "--ignore-revert", "b"],
            "clean",
            (),
            {"remote": None, "delete": Delete.BOTH, "ignore_reverts": ["a", "b"]},
        ),
        (["clean", "--no-verify"], "clean", (), {"remote": None, "delete": None, "ignore_reverts": []}),
        (["clean", "--override"], "clean", (), {"remote": None, "delete": None, "ignore_reverts": []}),
        (["push"], "push", ([], []), {"remote": "origin", "force": False, "prs": False}),
        (
            ["push", "pr1", "b-*", "--remote", "upstream"],
            "push",
            (["pr1", "b-*"], []),
            {"remote": "upstream", "force": False, "prs": False},
        ),
        (["push", "--force"], "push", ([], []), {"remote": "origin", "force": True, "prs": False}),
        (["push", "--prs", "--override"], "push", ([], []), {"remote": "origin", "force": False, "prs": True}),
        (["push", "--no-verify"], "push", ([], []), {"remote": "origin", "force": False, "prs": False}),
        (
            ["sync", "--no-verify"],
            "sync",
            ([], []),
            {"remote": "origin", "delete": None, "latest": False, "push": True, "ignore_reverts": []},
        ),
        (["push", "--prs", "--force"], "push", ([], []), {"remote": "origin", "force": True, "prs": True}),
        (["push", "--allow-shared"], "push", ([], []), {"remote": "origin", "force": False, "prs": False}),
        (["push", "--prs"], "push", ([], []), {"remote": "origin", "force": False, "prs": True}),
        (["push", "--prs", "--all-prs"], "push", ([], []), {"remote": "origin", "force": False, "prs": True}),
        (["push", "--pr"], "push", ([], []), {"remote": "origin", "force": False, "prs": True}),
        (["group", "add", "feat", "feat-*", "-g", "old"], "group_add", ("feat", ["feat-*"], ["old"]), {"move": False}),
        (["group", "add", "--move", "feat"], "group_add", ("feat", [], []), {"move": True}),
        (["group", "remove"], "group_remove", ([], []), {}),
        (["ungroup", "pr1", "-g", "feat"], "group_remove", (["pr1"], ["feat"]), {}),
        (["group", "rename", "new"], "group_rename", ("new",), {"old": None}),
        (["group", "rename", "old", "new"], "group_rename", ("new",), {"old": "old"}),
        (["ownership", "shared"], "set_ownership", (Ownership.SHARED, [], []), {}),
        (["prs"], "prs", ([], []), {"remote": None, "dry_run": False, "rebuild_stack": False}),
        (["prs", "--all"], "prs", ([], []), {"remote": None, "dry_run": False, "rebuild_stack": False}),
        (["pr", "--force"], "prs", ([], []), {"remote": None, "dry_run": False, "rebuild_stack": True}),
        (["prs", "--override"], "prs", ([], []), {"remote": None, "dry_run": False, "rebuild_stack": False}),
        (["prs", "--rebuild-pr-stack"], "prs", ([], []), {"remote": None, "dry_run": False, "rebuild_stack": True}),
        (
            ["prs", "--rebuild-pr-stack", "--close-blocking-drafts"],
            "prs",
            ([], []),
            {"remote": None, "dry_run": False, "rebuild_stack": True},
        ),
        (
            ["prs", "pr1", "-n", "--remote", "upstream"],
            "prs",
            (["pr1"], []),
            {"remote": "upstream", "dry_run": True, "rebuild_stack": False},
        ),
        (["pr"], "prs", ([], []), {"remote": None, "dry_run": False, "rebuild_stack": False}),
        (["unrevert", "pr1-unrevert", "abc"], "unrevert", ("pr1-unrevert", ["abc"], None, []), {"remote": None}),
        (
            ["unrevert", "new", "abc", "def", "--from", "release", "--stack", "pr2", "--stack", "pr2b"],
            "unrevert",
            ("new", ["abc", "def"], "release", ["pr2", "pr2b"]),
            {"remote": None},
        ),
        (["parent"], "parent", (None,), {}),
        (["parent", "pr1"], "parent", ("pr1",), {}),
        (["base"], "base", (None,), {}),
        (["base", "pr1"], "base", ("pr1",), {}),
        (["show-stack"], "show_stack", (None,), {}),
        (["show-stack", "-q", "pr1"], "show_stack", ("pr1",), {}),
    ],
)
def test_command_calls_its_client_method(
    stack: Any, argv: list[str], method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> None:
    assert main(argv, stack=stack) == 0

    if method in ("restack", "sync", "push", "clean", "unrevert"):
        kwargs = {**kwargs, "allow_shared": "--allow-shared" in argv}
    if method == "restack":
        kwargs = {**kwargs, "force": "--force" in argv, "prs": "--prs" in argv}
    if method == "clean":
        kwargs = {**kwargs, "no_verify": "--no-verify" in argv, "prs": "--prs" in argv}
    kwargs = {**kwargs, **({"all_branches": "--all" in argv} if method == "prs" else {})}
    legacy_rebuild = "--force" in argv and ("--prs" in argv or argv[0] in ("prs", "pr"))
    rebuild = legacy_rebuild or "--rebuild-pr-stack" in argv
    if argv[0] in ("sync", "push", "prs", "pr"):
        kwargs = {**kwargs, "close_orphaned_prs": legacy_rebuild or "--close-blocking-drafts" in argv}
    if method in ("sync", "push"):
        kwargs = {**kwargs, "rebuild_stack": rebuild}
        if argv[0] != "pull":
            kwargs = {**kwargs, "no_verify": "--no-verify" in argv}
    if method == "push":
        kwargs = {**kwargs, "only_remote": "--remote" in argv, "override": "--override" in argv}
        kwargs = {**kwargs, "all_prs": "--all-prs" in argv}
    if method == "sync":
        kwargs = {**kwargs, "pull_tracked_upstream": "--pull-tracked-upstream" in argv}
        kwargs = {**kwargs, "rewritten_upstream": "--rewritten-upstream" in argv}
        kwargs = {**kwargs, "only_remote": "--remote" in argv, "prs": "--prs" in argv}
        if argv[0] == "sync":
            kwargs = {**kwargs, "force": "--force" in argv, "override": "--override" in argv}
            kwargs = {**kwargs, "all_prs": "--all-prs" in argv}
    getattr(stack, method).assert_called_once_with(*args, **kwargs, **pr_protection_options(method, argv))


def pr_protection_options(method: str, argv: list[str]) -> dict[str, PRProtection]:
    if method in ("clean", "prs"):
        return {"protection": PRProtection(force="--force" in argv or "--override" in argv, override_flag="--override")}
    return {}


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["prs", "--close-blocking-drafts"], "--close-blocking-drafts requires --rebuild-pr-stack"),
        (["push", "--rebuild-pr-stack"], "require --prs"),
        (["sync", "--rebuild-pr-stack"], "require --prs"),
    ],
)
def test_rebuild_flags_require_the_associated_pr_operation(
    argv: list[str], message: str, stack: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv, stack=stack) == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("command", ["push", "sync", "prs"])
def test_rejects_removed_rebuild_stack_option(command: str, stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main([command, "--rebuild-stack"], stack=stack)

    assert error.value.code == 2
    assert "unrecognized arguments: --rebuild-stack" in capsys.readouterr().err


IMPORTED = [
    ImportStep("pr1", "main", 1, ImportAction.CREATE, base="a" * 40),
    ImportStep("pr2", "pr1", 2, ImportAction.TRACK, base="b" * 40),
    ImportStep("pr3", "pr2", 3, ImportAction.ALREADY_TRACKED),
    ImportStep("pr4", "pr2", 4, ImportAction.PARENT_DIFFERS, tracked_parent="main"),
    ImportStep("pr5", "theirs", 5, ImportAction.SKIP, reason="theirs isn't a local branch"),
    ImportStep("pr6", "main", 6, ImportAction.CREATE, base="d" * 40, other_authors=["alice"]),
]
WITHOUT_PRS = [
    ImportStepWithoutPr("base", "main", ImportAction.CREATE, base="c" * 40),
    ImportStepWithoutPr("hers", "base", ImportAction.CREATE, base="e" * 40, other_authors=["alice@example.com"]),
    ImportStepWithoutPr("theirs", "main", ImportAction.SKIP, reason="it has commits by someone@example.com"),
]
PARENT_DIFFERS = (
    "pr4 is tracked on main, but #4 merges it into pr2; leaving it (to follow GitHub, run `git stack track pr2 pr4`)"
)


def test_import_dry_run_says_what_it_would_do_for_each_pull_request(
    stack: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.import_stacks.return_value = ImportResult(IMPORTED, [], WITHOUT_PRS)

    main(["import", "--dry-run"], stack=stack)

    assert capsys.readouterr().out.splitlines() == [
        "would create base from origin/base, tracking it on main (no pull request)",
        "would create hers from origin/hers, tracking it on base (no pull request, commits by alice@example.com, needs --include-shared)",
        "would create pr1 from origin/pr1, tracking it on main (#1)",
        "would track pr2 on pr1 (#2)",
        "pr3 is already tracked on pr2 (#3)",
        PARENT_DIFFERS,
        "skipping pr5 (#5): theirs isn't a local branch",
        "would create pr6 from origin/pr6, tracking it on main (#6, by alice, needs --include-shared)",
    ]


def test_import_shows_the_stacks_with_what_it_tracked_in_green(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.git.color_enabled.return_value = True

    def info(name: str, parent: str, number: int) -> BranchInfo:
        url = f"https://github.com/acme/widgets/pull/{number}"
        link = PullRequestLink(number, url, PullRequestState.OPEN)
        return BranchInfo(name, parent, BranchStatus.UP_TO_DATE, current=False, pull_request=link)

    stack.import_stacks.return_value = ImportResult(
        IMPORTED,
        [BranchInfo("main", None, None, current=False), info("pr1", "main", 1), info("pr2", "pr1", 2)],
    )

    main(["import"], stack=stack)

    assert capsys.readouterr().out.splitlines() == [
        PARENT_DIFFERS,
        "skipping pr5 (#5): theirs isn't a local branch",
        "\033[1mmain\033[m",
        "\033[2m└─ \033[mpr1     \033[32mhttps://github.com/acme/widgets/pull/1\033[m",
        "\033[2m   └─ \033[mpr2  \033[32mhttps://github.com/acme/widgets/pull/2\033[m",
    ]


def test_import_without_pull_requests_says_so(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    main(["import"], stack=stack)

    assert capsys.readouterr().out == "you have no open pull requests from branches in this repository\n"


def test_import_without_another_authors_pull_requests_says_so(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    main(["import", "--author", "alice"], stack=stack)

    assert capsys.readouterr().out == "alice has no open pull requests from branches in this repository\n"


def test_import_takes_dry_run_or_force_but_not_both(stack: Any) -> None:
    with pytest.raises(SystemExit):
        main(["import", "-n", "-f"], stack=stack)

    stack.import_stacks.assert_not_called()


@pytest.mark.parametrize("dry_run", [False, True])
def test_prs_shows_the_stack_with_new_pull_requests_in_green(
    stack: Any, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    stack.git.color_enabled.return_value = True
    url = "https://github.com/acme/widgets/pull/1"
    existing = PullRequestLink(7, "https://github.com/acme/widgets/pull/7", PullRequestState.OPEN)
    stack.prs.return_value = PrsResult(
        [
            PullRequestStep(
                "pr1", "main", PullRequestAction.OPEN, "Add the API", *((None, None) if dry_run else (1, url))
            ),
            PullRequestStep("pr2", "pr1", PullRequestAction.EXISTS, number=7),
            PullRequestStep("pr3", "pr2", PullRequestAction.NO_COMMITS),
        ],
        [
            BranchInfo("main", None, None, current=False),
            BranchInfo(
                "pr1",
                "main",
                BranchStatus.UP_TO_DATE,
                current=False,
                pull_request=None if dry_run else PullRequestLink(1, url, PullRequestState.DRAFT),
            ),
            BranchInfo("pr2", "pr1", BranchStatus.UP_TO_DATE, current=False, pull_request=existing),
            BranchInfo("pr3", "pr2", BranchStatus.UP_TO_DATE, current=False),
        ],
    )

    main(["prs", *(["--dry-run"] if dry_run else [])], stack=stack)

    new = "would open: Add the API" if dry_run else url
    width = max(len(new), len(existing.url))
    assert capsys.readouterr().out.splitlines() == [
        "skipping pr3: it has no commits of its own",
        "\033[1mmain\033[m",
        f"\033[2m└─ \033[mpr1     \033[32m{new.rjust(width)}\033[m",
        f"\033[2m   └─ \033[mpr2  \033[34m{existing.url.rjust(width)}\033[m",
        "\033[2m      └─ \033[mpr3",
    ]


def test_prs_fits_colored_dry_run_text_by_display_width(
    stack: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("COLUMNS", "27")
    monkeypatch.delenv("NO_COLOR", raising=False)
    stack.git.color_enabled.return_value = True
    stack.prs.return_value = PrsResult(
        [PullRequestStep("feature", "main", PullRequestAction.OPEN, "機能")],
        [
            BranchInfo("main", None, None, current=False),
            BranchInfo("feature", "main", BranchStatus.UP_TO_DATE, current=False),
        ],
    )

    assert main(["prs", "--dry-run"], stack=stack) == 0
    assert capsys.readouterr().out.splitlines() == [
        "\033[1mmain\033[m",
        "\033[2m└─ \033[mfeature",
        "\033[2m   \033[m\033[32mwould open: 機能\033[m",
    ]


@pytest.mark.parametrize(
    ("argv", "where"), [([], "pr1's stack"), (["pr2"], "those stacks"), (["-g", "api"], "those stacks")]
)
def test_prs_says_when_everything_looks_merged(
    stack: Any, capsys: pytest.CaptureFixture[str], argv: list[str], where: str
) -> None:
    stack.git.current_branch.return_value = "pr1"

    main(["prs", *argv], stack=stack)

    assert capsys.readouterr().out == f"nothing to open: every branch in {where} looks merged\n"


def test_stack_error_is_printed_and_fails(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.restack.side_effect = StackError("main isn't in a stack")

    assert main(["restack"], stack=stack) == 1

    assert capsys.readouterr() == ("", "git stack: main isn't in a stack\n")


def test_branch_prints_parent(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    main(["branch", "pr1"], stack=stack)

    assert capsys.readouterr().out == "created pr1 on top of main\n"


def test_track_prints_each_branch(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.track.return_value = [Tracked("pr1", "main", "a" * 40), Tracked("pr2", "pr1", "b" * 40)]

    main(["track", "main", "pr1", "pr2"], stack=stack)

    assert capsys.readouterr().out == (
        f"tracking pr1 on top of main (base {'a' * 12})\ntracking pr2 on top of pr1 (base {'b' * 12})\n"
    )


def test_rename_prints_moved_children_and_old_upstream(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.rename.return_value = Renamed("pr1", "first", children=("pr2", "pr2b"), upstream="origin/pr1")

    main(["rename", "pr1", "first"], stack=stack)

    out = capsys.readouterr().out
    assert out.startswith("renamed pr1 to first and moved pr2, pr2b onto it\n")
    assert "note: origin/pr1 wasn't renamed" in out


def test_info_draws_each_stack_as_a_tree(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo(
            "pr1",
            "main",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(9, "https://github.com/acme/widgets/pull/9", PullRequestState.OPEN),
        ),
        BranchInfo(
            "pr2",
            "pr1",
            BranchStatus.NEEDS_RESTACK,
            current=False,
            pull_request=PullRequestLink(13, "https://github.com/acme/widgets/pull/13", PullRequestState.OPEN),
        ),
        BranchInfo("pr2b", "pr1", BranchStatus.MERGED, current=False),
        BranchInfo("solo", "main", BranchStatus.MERGED_WITH_NEW_COMMITS, current=True),
        BranchInfo("undone", "main", BranchStatus.REVERTED, current=False),
        BranchInfo("release", None, None, current=False),
        BranchInfo("hotfix", "release", BranchStatus.PARENT_MISSING, current=False),
    ]

    main(["info", "--prs"], stack=stack)

    assert capsys.readouterr().out == (
        "main\n"
        "├─ pr1                      https://github.com/acme/widgets/pull/9\n"
        "│  ├─ pr2 (needs restack)  https://github.com/acme/widgets/pull/13\n"
        "│  └─ pr2b (merged)\n"
        "├─ solo * (merged, with new commits)\n"
        "└─ undone (merged, then reverted)\n"
        "release\n"
        "└─ hotfix (parent release missing)\n"
    )


@pytest.mark.parametrize(
    ("columns", "tty", "expected"),
    [
        (80, True, ["├─ short              URL1", "│  ├─ longer-feature  URL2"]),
        (50, False, ["├─ short              URL1", "│  ├─ longer-feature  URL2"]),
        (50, True, ["├─ short", "│  URL1", "│  ├─ longer-feature", "│  │  URL2"]),
        (43, True, ["├─ short", "│  URL1", "│  ├─ longer-feature", "│  │  #2"]),
        (40, True, ["├─ short", "│  #1", "│  ├─ longer-feature", "│  │  #2"]),
    ],
)
def test_info_fits_full_pr_links_to_terminal_width(
    stack: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    columns: int,
    tty: bool,
    expected: list[str],
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setenv("COLUMNS", str(columns))
    urls = [f"https://github.com/acme/widgets/pull/{number}" for number in (1, 2)]
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo(
            "short",
            "main",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(1, urls[0], PullRequestState.OPEN),
        ),
        BranchInfo(
            "longer-feature",
            "short",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(2, urls[1], PullRequestState.DRAFT),
        ),
        BranchInfo("sibling", "short", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("other", "main", BranchStatus.UP_TO_DATE, current=False),
    ]

    assert main(["info"], stack=stack) == 0

    lines = [line.replace("URL1", urls[0]).replace("URL2", urls[1]) for line in expected]
    assert capsys.readouterr().out.splitlines() == ["main", *lines, "│  └─ sibling", "└─ other"]


def test_narrow_info_keeps_the_root_at_bottom_tree_connected(
    stack: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("COLUMNS", "40")
    stack.git.config_value.side_effect = lambda key: "root-at-bottom" if key == "stack.orientation" else None
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo("first", "main", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo(
            "second",
            "main",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(2, "https://github.com/acme/widgets/pull/2", PullRequestState.OPEN),
        ),
    ]

    assert main(["info"], stack=stack) == 0
    assert capsys.readouterr().out.splitlines() == ["┌─ second", "│  #2", "├─ first", "main"]


def test_info_integration_heading_does_not_pad_pr_links(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    sources = ("team/prepare-the-first-change", "team/prepare-the-second-change")
    config = json.dumps({"sources": [{"name": name} for name in sources]})
    stack.git.config_get.side_effect = lambda branch, key: config if branch == "combined" else None
    url = "https://github.com/acme/widgets/pull/"
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo(
            "short",
            "main",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(1, f"{url}1", PullRequestState.OPEN),
        ),
        BranchInfo("combined", None, None, current=False),
        BranchInfo(
            "longer",
            "combined",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(2, f"{url}2", PullRequestState.OPEN),
        ),
    ]

    main(["info", "--prs"], stack=stack)

    assert capsys.readouterr().out.splitlines() == [
        "main",
        f"└─ short   {url}1",
        f"combined (of {', '.join(sources)})",
        f"└─ longer  {url}2",
    ]


def test_info_colors_each_part(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.git.color_enabled.return_value = True
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo(
            "pr1",
            "main",
            BranchStatus.MERGED,
            current=False,
            pull_request=PullRequestLink(1, "https://github.com/acme/widgets/pull/1", PullRequestState.MERGED),
        ),
        BranchInfo(
            "pr2",
            "pr1",
            BranchStatus.NEEDS_RESTACK,
            current=True,
            pull_request=PullRequestLink(2, "https://github.com/acme/widgets/pull/2", PullRequestState.OPEN),
        ),
        BranchInfo(
            "pr3",
            "pr2",
            BranchStatus.UP_TO_DATE,
            current=False,
            pull_request=PullRequestLink(3, "https://github.com/acme/widgets/pull/3", PullRequestState.DRAFT),
        ),
    ]

    main(["info", "--prs"], stack=stack)

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "\033[1mmain\033[m"
    assert "pr1 \033[36m(merged)\033[m" in lines[1]
    assert "\033[1;33mpr2 *\033[m !" in lines[2]
    assert "(needs restack)" not in lines[2]
    assert "\033[35mhttps://github.com/acme/widgets/pull/1\033[m" in lines[1]
    assert "\033[34mhttps://github.com/acme/widgets/pull/2\033[m" in lines[2]
    assert "\033[90mhttps://github.com/acme/widgets/pull/3\033[m" in lines[3]


def test_info_colors_non_current_branch_needing_restack(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.git.color_enabled.return_value = True
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo("pr1", "main", BranchStatus.NEEDS_RESTACK, current=False),
    ]

    main(["info"], stack=stack)

    assert "\033[33mpr1\033[m !" in capsys.readouterr().out


def test_info_can_draw_each_stack_with_its_root_at_the_bottom(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.git.config_value.side_effect = lambda key: "root-at-bottom" if key == "stack.orientation" else None
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo("pr1", "main", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("pr2", "pr1", BranchStatus.UP_TO_DATE, current=True),
        BranchInfo("pr2b", "pr1", BranchStatus.UP_TO_DATE, current=False),
    ]

    main(["info"], stack=stack)

    assert capsys.readouterr().out == ("   ┌─ pr2b\n   ├─ pr2 *\n┌─ pr1\nmain\n")


def test_info_compacts_deep_tree_connectors(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo("first", "main", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("second", "first", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("third", "second", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("fourth", "third", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("sibling", "second", BranchStatus.UP_TO_DATE, current=False),
    ]

    main(["info"], stack=stack)

    assert capsys.readouterr().out.splitlines() == [
        "main",
        "└─ first",
        "   └─ second",
        "      ├─ third",
        "      │  └─ fourth",
        "      └─ sibling",
    ]


def test_info_refuses_an_unknown_orientation(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.git.config_value.side_effect = lambda key: "sideways" if key == "stack.orientation" else None
    stack.info.return_value = [BranchInfo("main", None, None, current=False)]

    assert main(["info"], stack=stack) == 1

    assert "stack.orientation must be root-at-top or root-at-bottom, not sideways" in capsys.readouterr().err


def test_info_without_stacks(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    main(["info"], stack=stack)

    assert capsys.readouterr().out == "no tracked branches\n"


@pytest.mark.parametrize("selectors", [["pr1"], ["--group", "feature"]])
def test_info_all_rejects_other_selectors(stack: Any, capsys: pytest.CaptureFixture[str], selectors: list[str]) -> None:
    assert main(["info", "--all", *selectors], stack=stack) == 1
    assert "--all cannot be combined with branches or groups" in capsys.readouterr().err
    stack.info.assert_not_called()


@pytest.mark.parametrize("command", [["push"], ["restack"], ["prs"], ["ungroup"], ["group", "remove"]])
def test_stack_commands_accept_current_group(stack: Any, command: list[str]) -> None:
    assert main([*command, "-g"], stack=stack) == 0


@pytest.mark.parametrize("command", ["sync", "pull"])
def test_sync_and_pull_accept_current_group(stack: Any, command: str) -> None:
    main([command, "-g"], stack=stack)
    assert stack.sync.call_args.args == ([], [CURRENT_GROUP])


def test_pull_does_not_accept_remote_deletion(stack: Any) -> None:
    with pytest.raises(SystemExit) as error:
        main(["pull", "--delete", "remote"], stack=stack)
    assert error.value.code == 2
    stack.sync.assert_not_called()


def test_sync_no_longer_accepts_no_push(stack: Any) -> None:
    with pytest.raises(SystemExit) as error:
        main(["sync", "--no-push"], stack=stack)
    assert error.value.code == 2
    stack.sync.assert_not_called()


def test_restack_no_longer_accepts_squash(stack: Any) -> None:
    with pytest.raises(SystemExit) as error:
        main(["restack", "--squash"], stack=stack)
    assert error.value.code == 2
    stack.restack.assert_not_called()


def test_ownership_bare_group_selects_current_group(stack: Any) -> None:
    stack.get_ownership.return_value = (Ownership.OWNED, ["pr1"])
    assert main(["ownership", "-g"], stack=stack) == 0
    stack.get_ownership.assert_called_once_with([], [CURRENT_GROUP])
    assert main(["ownership", "shared", "-g"], stack=stack) == 0
    stack.set_ownership.assert_called_once_with(Ownership.SHARED, [], [CURRENT_GROUP])


def test_sync_shows_the_stacks_then_lists_branches_left_to_push(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.sync.return_value = SyncResult(["pr2", "pr3"], STACK)

    main(["sync"], stack=stack)

    assert capsys.readouterr().out == STACK_TREE + (
        "note: run `git stack push --prs` to update the remote branches and pull requests of:\n  pr2\n  pr3\n"
    )


def test_sync_with_nothing_to_push_prints_nothing(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    main(["sync"], stack=stack)

    assert capsys.readouterr().out == ""


def test_push_shows_the_stacks(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.push.return_value = PushResult(["pr1"], STACK)

    main(["push"], stack=stack)

    assert capsys.readouterr().out == STACK_TREE


def test_push_highlights_branches_needing_restack(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.git.color_enabled.return_value = True
    stack.push.return_value = PushResult(
        ["pr1"],
        [BranchInfo("main", None, None, current=False), BranchInfo("pr1", "main", BranchStatus.NEEDS_RESTACK, False)],
    )

    main(["push"], stack=stack)

    out = capsys.readouterr().out
    assert "\033[33mpr1\033[m !" in out
    assert "(needs restack)" not in out


def test_push_with_prs_shows_what_it_skipped_then_the_stacks(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.push.return_value = PushResult(["pr1"], STACK, [PullRequestStep("pr1", "main", PullRequestAction.NO_COMMITS)])

    main(["push", "--prs"], stack=stack)

    assert capsys.readouterr().out == f"skipping pr1: it has no commits of its own\n{STACK_TREE}"


PUSHED_WITHOUT_PRS = PushResult(["pr1"], STACK, error="pushed, but didn't open or update any pull requests: no gh")


def test_push_with_prs_shows_the_stacks_then_fails_if_it_opened_none(
    stack: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.push.return_value = PUSHED_WITHOUT_PRS

    assert main(["push", "--prs"], stack=stack) == 1

    out, err = capsys.readouterr()
    assert out == STACK_TREE
    assert err == "git stack: pushed, but didn't open or update any pull requests: no gh\n"


def test_push_with_prs_json_has_the_result_then_fails_if_it_opened_none(
    stack: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.push.return_value = PUSHED_WITHOUT_PRS

    assert main(["push", "--prs", "--json"], stack=stack) == 1

    line = json.loads(capsys.readouterr().out)
    assert (line["type"], line["pushed"], line["error"]) == ("result", ["pr1"], PUSHED_WITHOUT_PRS.error)


def test_clean_shows_the_stacks(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.clean.return_value = STACK

    main(["clean"], stack=stack)

    assert capsys.readouterr().out == STACK_TREE


def test_clean_json_prints_each_event_then_the_result(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    def clean(**kwargs: Any) -> list[BranchInfo]:
        stack.on_event(events.Fetching("origin"))
        return STACK

    stack.clean.side_effect = clean

    assert main(["clean", "--json"], stack=stack) == 0

    out, err = capsys.readouterr()
    fetching = {
        "type": "fetching",
        "message": "fetching origin, and pruning its deleted branches",
        "warning": False,
        "remote": "origin",
    }
    # The last line repeats every event, for consumers that only read it.
    assert [json.loads(line) for line in out.splitlines()] == [
        fetching,
        {"type": "result", "stacks": to_json(STACK), "events": [fetching]},
    ]
    assert err == ""
    assert stack.git.passthrough_stdout is sys.stderr


def test_clean_json_ends_with_the_error_when_it_fails(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    def clean(**kwargs: Any) -> list[BranchInfo]:
        stack.on_event(events.Fetching("origin"))
        raise StackError("fetching origin failed")

    stack.clean.side_effect = clean

    assert main(["clean", "--json"], stack=stack) == 1

    out, err = capsys.readouterr()
    lines = [json.loads(line) for line in out.splitlines()]
    assert [line["type"] for line in lines] == ["fetching", "error"]
    assert lines[-1] == {"type": "error", "message": "fetching origin failed", "events": [lines[0]]}
    assert err == "git stack: fetching origin failed\n"


@pytest.mark.parametrize(
    ("argv", "method", "returned", "result"),
    [
        (["ownership", "shared"], "set_ownership", ["pr1"], {"ownership": "shared", "branches": ["pr1"]}),
        (["sync"], "sync", SyncResult(["pr1"], STACK), {"stacks": to_json(STACK), "unpushed": ["pr1"]}),
        (["pull"], "sync", SyncResult(["pr1"], STACK), {"stacks": to_json(STACK), "unpushed": ["pr1"]}),
        (
            ["push"],
            "push",
            PushResult(["pr1"], STACK),
            {"stacks": to_json(STACK), "pushed": ["pr1"], "steps": None, "error": None},
        ),
        (
            ["push", "--prs"],
            "push",
            PushResult(["pr1"], STACK, [PullRequestStep("pr1", "main", PullRequestAction.EXISTS, number=12)]),
            {
                "stacks": to_json(STACK),
                "pushed": ["pr1"],
                "steps": [
                    {"branch": "pr1", "parent": "main", "action": "exists", "title": None, "number": 12, "url": None}
                ],
                "error": None,
            },
        ),
        (
            ["prs"],
            "prs",
            PrsResult([PullRequestStep("pr1", "main", PullRequestAction.OPEN, "Add pr1", 12, "https://x/12")], STACK),
            {
                "stacks": to_json(STACK),
                "steps": [
                    {
                        "branch": "pr1",
                        "parent": "main",
                        "action": "open",
                        "title": "Add pr1",
                        "number": 12,
                        "url": "https://x/12",
                    }
                ],
            },
        ),
        (["restack"], "restack", None, {}),
        (
            ["clean", "--dry-run", "-d", "both"],
            "preview_clean",
            CleanPreview("Plan", [CleanAction("pr1", "main", True, "origin/pr1")]),
            {
                "plan": "Plan",
                "actions": [{"branch": "pr1", "parent": "main", "delete_local": True, "delete_upstream": "origin/pr1"}],
                "stop_reason": None,
            },
        ),
        (
            ["integrate", "combined", "a", "b"],
            "integrate",
            Integrated("combined", "abc"),
            {"name": "combined", "tip": "abc"},
        ),
        (
            ["unrevert", "pr1-unrevert", "abc", "--stack", "pr2"],
            "unrevert",
            Unreverted("pr1-unrevert", "main", ("abc",), ("pr2",)),
            {"branch": "pr1-unrevert", "parent": "main", "reverts": ["abc"], "children": ["pr2"]},
        ),
        (
            ["track", "main"],
            "track",
            [Tracked("pr1", "main", "abc")],
            {"tracked": [{"branch": "pr1", "parent": "main", "base": "abc"}]},
        ),
        (["untrack"], "untrack", [Untracked("pr1", ("pr2",))], {"untracked": [{"branch": "pr1", "children": ["pr2"]}]}),
        (
            ["rename", "new"],
            "rename",
            Renamed("old", "new", ("pr2",), "origin/old"),
            {"old": "old", "new": "new", "children": ["pr2"], "upstream": "origin/old"},
        ),
        (["branch", "pr2", "--group", "g"], "branch", "pr1", {"branch": "pr2", "parent": "pr1", "group": "g"}),
        (["create", "pr2", "--group", "g"], "branch", "pr1", {"branch": "pr2", "parent": "pr1", "group": "g"}),
        (["group", "add", "g", "pr1"], "group_add", ["pr1"], {"group": "g", "bottoms": ["pr1"]}),
        (["group", "remove"], "group_remove", [("pr1", "g")], {"removed": [{"bottom": "pr1", "group": "g"}]}),
        (["ungroup"], "group_remove", [], {"removed": []}),
        (
            ["group", "rename", "new"],
            "group_rename",
            ("old", ["pr1"]),
            {"old": "old", "new": "new", "branches": ["pr1"]},
        ),
        (["parent"], "parent", "main", {"parent": "main"}),
        (["base"], "base", "abc", {"base": "abc"}),
        (["show-stack"], "show_stack", ["pr1", "pr2"], {"branches": ["pr1", "pr2"]}),
        (["next"], "next", "pr2", {"branch": "pr2"}),
        (["prev"], "prev", "main", {"branch": "main"}),
        (
            ["import"],
            "import_stacks",
            ImportResult(
                [ImportStep("pr1", "main", 12, ImportAction.TRACK, base="a" * 40)],
                STACK,
                [ImportStepWithoutPr("base", "main", ImportAction.CREATE, base="b" * 40)],
            ),
            {
                "stacks": to_json(STACK),
                "without_prs": [
                    {
                        "branch": "base",
                        "parent": "main",
                        "action": "create",
                        "base": "b" * 40,
                        "reason": None,
                        "other_authors": [],
                    }
                ],
                "steps": [
                    {
                        "branch": "pr1",
                        "parent": "main",
                        "number": 12,
                        "action": "track",
                        "base": "a" * 40,
                        "tracked_parent": None,
                        "reason": None,
                        "other_authors": [],
                    }
                ],
                "remote": "origin",
            },
        ),
    ],
)
@pytest.mark.parametrize("global_json", [False, True])
def test_json_prints_the_result_on_stdout(
    stack: Any,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    method: str,
    returned: Any,
    result: Any,
    global_json: bool,
) -> None:
    getattr(stack, method).return_value = returned

    assert main(["--json", *argv] if global_json else [*argv, "--json"], stack=stack) == 0

    assert json.loads(capsys.readouterr().out) == {"type": "result", **result, "events": []}


def test_json_works_before_a_nested_command(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.group_add.return_value = ["pr1"]

    assert main(["group", "--json", "add", "g", "pr1"], stack=stack) == 0

    output = capsys.readouterr()
    assert json.loads(output.out) == {"type": "result", "group": "g", "bottoms": ["pr1"], "events": []}
    assert output.err == ""


def test_push_says_when_everything_looks_merged(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.push.return_value = PushResult([], [])
    stack.git.current_branch.return_value = "pr1"

    main(["push"], stack=stack)

    assert capsys.readouterr().out == "nothing to push: every branch in pr1's stack looks merged\n"


def test_untrack_prints_branches_left_on_it(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.untrack.return_value = [Untracked("pr1", children=("pr2", "pr2b"))]

    main(["untrack", "pr1"], stack=stack)

    assert capsys.readouterr().out == (
        "stopped tracking pr1\n"
        "note: pr2, pr2b still stacked on pr1, which is now the bottom of their stack. "
        "Move them with `git stack restack --onto <parent>`\n"
    )


def test_info_draws_a_header_above_the_stacks_in_a_group(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo("b", "main", BranchStatus.UP_TO_DATE, current=False, group="a"),
        BranchInfo("b2", "b", BranchStatus.UP_TO_DATE, current=False),
        BranchInfo("c", "main", BranchStatus.UP_TO_DATE, current=True, group="a"),
        BranchInfo("solo", "main", BranchStatus.UP_TO_DATE, current=False),
    ]

    main(["info"], stack=stack)

    assert capsys.readouterr().out == ("main\n├─ group a\n│  ├─ b\n│  │  └─ b2\n│  └─ c *\n└─ solo\n")


def test_info_draws_a_group_header_on_each_root_it_has_stacks_on(
    stack: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo("b", "main", BranchStatus.UP_TO_DATE, current=False, group="a"),
        BranchInfo("release", None, None, current=False),
        BranchInfo("c", "release", BranchStatus.UP_TO_DATE, current=False, group="a"),
    ]

    main(["info"], stack=stack)

    assert capsys.readouterr().out == ("main\n└─ group a\n   └─ b\nrelease\n└─ group a\n   └─ c\n")


@pytest.mark.parametrize("argv", [["--json", "info", "--prs"], ["info", "--json", "--prs"]])
def test_info_json_lists_every_branch(stack: Any, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
    stack.info.return_value = [
        BranchInfo("main", None, None, current=False),
        BranchInfo(
            "pr1",
            "main",
            BranchStatus.NEEDS_RESTACK,
            current=True,
            pull_request=PullRequestLink(12, "https://github.com/acme/widgets/pull/12", PullRequestState.OPEN),
            group="pr0",
            additions=3,
            deletions=2,
        ),
    ]

    main(argv, stack=stack)

    assert json.loads(capsys.readouterr().out) == [
        {
            "name": "main",
            "parent": None,
            "status": None,
            "current": False,
            "group": None,
            "pr": None,
            "integration_sources": None,
            "integration_needs_restack": False,
            "additions": None,
            "deletions": None,
        },
        {
            "name": "pr1",
            "parent": "main",
            "status": "needs-restack",
            "current": True,
            "group": "pr0",
            "integration_sources": None,
            "integration_needs_restack": False,
            "additions": 3,
            "deletions": 2,
            "pr": {"number": 12, "url": "https://github.com/acme/widgets/pull/12", "state": "open"},
        },
    ]


@pytest.mark.parametrize(
    ("argv", "out"),
    [
        (["next"], "switched to pr2\n"),
        (["prev"], "switched to main\n"),
        (["parent"], "main\n"),
        (["base"], "a" * 40 + "\n"),
        (["show-stack"], "pr1\npr2\n"),
    ],
)
def test_command_prints_its_result(stack: Any, capsys: pytest.CaptureFixture[str], argv: list[str], out: str) -> None:
    assert main(argv, stack=stack) == 0

    assert capsys.readouterr().out == out


def test_show_stack_quiet_prints_nothing_for_a_stacked_branch(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["show-stack", "--quiet"], stack=stack) == 0

    assert capsys.readouterr() == ("", "")


def test_show_stack_quiet_fails_silently_outside_a_stack(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.show_stack.side_effect = StackError("main isn't in a stack")

    assert main(["show-stack", "--quiet"], stack=stack) == 1

    assert capsys.readouterr() == ("", "")


def test_show_stack_outside_a_stack_says_so(stack: Any, capsys: pytest.CaptureFixture[str]) -> None:
    stack.show_stack.side_effect = StackError("main isn't in a stack")

    assert main(["show-stack"], stack=stack) == 1

    assert capsys.readouterr() == ("", "git stack: main isn't in a stack\n")


@pytest.mark.parametrize("argv", [["show-stack", "--quiet", "--json"], ["--json", "show-stack", "--quiet"]])
def test_show_stack_takes_quiet_or_json_but_not_both(
    stack: Any, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    with pytest.raises(SystemExit) as error:
        main(argv, stack=stack)
    assert error.value.code == 2
    assert "argument -q/--quiet: not allowed with argument --json" in capsys.readouterr().err


def test_no_git_is_an_error_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(GIT_VARIABLE)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert main(["info"]) == 1
    assert capsys.readouterr().err == "git stack: git isn't in any directory on PATH; $GIT_STACK_GIT can name it\n"
    assert main(["parent", "--json"]) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["type"] == "error"
    assert "git isn't in any directory on PATH" in error["message"]
