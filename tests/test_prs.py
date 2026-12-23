"""git stack prs, with tests/fake_gh.py standing in for gh."""

import json
import re
from collections.abc import Callable
from typing import Any

import pytest

from git_stack import events, stack_section
from git_stack.adapters import github
from git_stack.adapters.github import PRProtection
from git_stack.errors import StackError
from git_stack.stack import BranchStatus, PullRequestAction, PullRequestStep, StackClient
from tests import fake_gh
from tests.git_support import GitCall
from tests.helpers import FakeGitHub, Repo

# Without a trailing newline, which git-stack strips like the rest of git's output.
TEMPLATE = "## What\n\n## Why"


def add_template(repo: Repo, path: str, content: str = TEMPLATE) -> None:
    """Commit a pull request template at path to main, and push it."""
    (repo.path / path).parent.mkdir(parents=True, exist_ok=True)
    repo.write(path, f"{content}\n")
    repo.git("add", path)
    repo.git("commit", "--quiet", "-m", f"add {path}")
    repo.git("push", "--quiet")


def stack(*lines: str) -> str:
    """The stack section showing lines, each a list item."""
    return "\n".join(["<!-- git-stack -->", stack_section.NOTE, "---", "**Stack**", *lines, "<!-- /git-stack -->"])


def body(gh: FakeGitHub, number: int) -> str:
    return str(next(pr for pr in gh.load()["prs"] if pr["number"] == number)["body"])


def opened(gh: FakeGitHub) -> list[tuple[str, str, str, str, bool]]:
    """(head, base, title, body, draft) of each pull request gh opened."""
    return [
        (pr["headRefName"], pr["baseRefName"], pr["title"], pr["body"], pr["isDraft"])
        for pr in gh.load()["prs"]
        if "title" in pr
    ]


def live_pull_request(number: int) -> bytes:
    """Pull request number of make_stack's stack, as GitHub answers a change to it."""
    base = "main" if number == 1 else f"pr{number - 1}"
    fields = {"number": number, "state": "OPEN", "headRefName": f"pr{number}", "baseRefName": base}
    author = {
        "isCrossRepository": False,
        "author": {"login": "me"},
        "id": f"PR_{number}",
        "url": f"https://github.com/acme/widgets/pull/{number}",
    }
    return json.dumps(fields | author).encode()


def record_mutations(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Each batch of pull request mutations the fake gh is sent, as ("create", the heads it opens)
    or ("update", the pull requests it changes), in order."""
    mutations: list[tuple[str, list[str]]] = []
    create, update = fake_gh.create_pull_requests, fake_gh.update_pull_requests

    def creating(request: dict[str, Any], state: dict[str, Any]) -> str:
        mutations.append(("create", [value["headRefName"] for value in request["variables"].values()]))
        return create(request, state)

    def updating(request: dict[str, Any], state: dict[str, Any]) -> str:
        mutations.append(("update", [value["pullRequestId"] for value in request["variables"].values()]))
        return update(request, state)

    monkeypatch.setattr(fake_gh, "create_pull_requests", creating)
    monkeypatch.setattr(fake_gh, "update_pull_requests", updating)
    return mutations


def test_prs_opens_drafts_for_the_whole_stack_into_stack_parents(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    add_template(repo, ".github/PULL_REQUEST_TEMPLATE.md")
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr2")

    result = client.prs(all_branches=True)

    assert result.steps == [
        PullRequestStep("pr1", "main", PullRequestAction.OPEN, "pr1 c1", 1, "https://github.com/acme/widgets/pull/1"),
        PullRequestStep("pr2", "pr1", PullRequestAction.OPEN, "pr2 c1", 2, "https://github.com/acme/widgets/pull/2"),
        PullRequestStep("pr3", "pr2", PullRequestAction.OPEN, "pr3 c1", 3, "https://github.com/acme/widgets/pull/3"),
    ]
    # The pull requests it just opened, without looking them up again.
    assert [(b.name, b.pull_request and b.pull_request.number) for b in result.branches] == [
        ("main", None),
        ("pr1", 1),
        ("pr2", 2),
        ("pr3", 3),
    ]
    assert [pr[:3] + pr[4:] for pr in opened(gh)] == [
        ("pr1", "main", "pr1 c1", True),
        ("pr2", "pr1", "pr2 c1", True),
        ("pr3", "pr2", "pr3 c1", True),
    ]
    assert body(gh, 2) == f"{TEMPLATE}\n\n" + stack("- `main`", "  - #1", "    - #2 👈", "      - #3")
    assert [body(gh, n).count("👈") for n in (1, 3)] == [1, 1]
    assert "- #1 👈" in body(gh, 1) and "- #3 👈" in body(gh, 3)


def test_prs_works_without_an_origin_remote(repo: Repo, gh: FakeGitHub) -> None:
    repo.git("remote", "rename", "origin", "upstream")
    repo.make_stack()

    repo.stack("push")
    repo.stack("prs")

    assert [pr[:2] for pr in opened(gh)] == [("pr1", "main"), ("pr2", "pr1"), ("pr3", "pr2")]


def test_prs_skips_branches_with_a_pull_request(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="pr1",
        mergeCommit=None,
    )

    steps = client.prs().steps

    assert [(s.branch, s.action, s.number) for s in steps] == [
        ("pr1", PullRequestAction.OPEN, 8),
        ("pr2", PullRequestAction.EXISTS, 7),
        ("pr3", PullRequestAction.OPEN, 9),
    ]
    assert [head for head, *_ in opened(gh)] == ["pr1", "pr3"]


def test_prs_retargets_existing_pull_requests(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    # Opened from the link GitHub prints on push, which targets the default branch.
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="main",
        mergeCommit=None,
    )

    client.prs()

    assert events.PullRequestRetargeted("pr2", 7, "pr1") in emitted
    assert gh.load()["prs"][0]["baseRefName"] == "pr1"


def heads(gh: FakeGitHub) -> list[str]:
    return [pr["headRefName"] for pr in gh.load()["prs"]]


@pytest.mark.parametrize("command", ["prs", "push", "sync"])
def test_pull_requests_open_through_the_current_branch_by_default(
    repo: Repo, gh: FakeGitHub, client: StackClient, command: str
) -> None:
    repo.make_stack()
    client.push()
    if command == "sync":
        # So that it has something to push.
        repo.git("switch", "--quiet", "pr1")
        repo.commit("a", "more\n", "pr1 c3")
    repo.git("switch", "--quiet", "pr2")

    repo.stack(*{"prs": ["prs"], "push": ["push", "--prs"], "sync": ["sync", "--prs"]}[command])

    assert heads(gh) == ["pr1", "pr2"]


@pytest.mark.parametrize("command", ["prs", "push", "sync"])
def test_pull_requests_open_through_the_named_branch_and_all_opens_every_branch(
    repo: Repo, gh: FakeGitHub, client: StackClient, command: str
) -> None:
    repo.make_stack()
    client.push()
    if command == "sync":
        # So that it has something to push.
        repo.git("switch", "--quiet", "pr1")
        repo.commit("a", "more\n", "pr1 c3")
    repo.git("switch", "--quiet", "pr3")
    named = {"prs": ["prs"], "push": ["push", "--prs"], "sync": ["sync", "--prs"]}[command]
    everything = {"prs": ["--all"], "push": ["--all-prs"], "sync": ["--all-prs"]}[command]

    repo.stack(*named, "pr1")
    assert heads(gh) == ["pr1"]

    if command == "sync":
        # It opens pull requests for the branches it pushes, so give it something to push again.
        repo.git("switch", "--quiet", "pr1")
        repo.commit("a", "again\n", "pr1 c4")
        repo.git("switch", "--quiet", "pr3")
    repo.stack(*named, *everything)
    assert heads(gh) == ["pr1", "pr2", "pr3"]


def test_prs_reports_the_branches_it_left_for_later(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr1")

    result = repo.stack("prs")

    assert "skipping pr2: not selected" in result.stdout
    assert "skipping pr3: not selected" in result.stdout
    assert "--all" in result.stdout
    assert heads(gh) == ["pr1"]


def test_prs_links_a_github_stack_through_the_selection_while_later_branches_wait(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()

    client.prs(["pr1"])
    client.prs(["pr2"])

    assert gh.stacks() == [[1, 2]]
    assert heads(gh) == ["pr1", "pr2"]


def test_prs_dry_run_says_which_branches_are_not_selected(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr2")

    result = repo.stack("prs", "-n")

    assert "would open: pr2 c1" in result.stdout
    assert "skipping pr3: not selected" in result.stdout
    assert heads(gh) == []


def test_prs_selects_the_stacked_names_when_another_name_is_an_integration_root(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr3")

    scope = client.pull_request_scope(
        ["pr1", "pr2", "pr3"], ["pr1", "not-a-branch"], [], client.stacks(), everything=False
    )

    assert scope == {"pr1"}


def test_prs_through_a_branch_stops_early_at_the_depth_limit(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("config", "stack.maxPrDepth", "1")

    steps = client.prs(["pr3"]).steps

    assert [(step.branch, step.action.value) for step in steps] == [
        ("pr1", "open"),
        ("pr2", "depth-limit"),
        ("pr3", "depth-limit"),
    ]
    assert heads(gh) == ["pr1"]


def test_prs_through_a_branch_opens_only_its_ancestors_in_a_branching_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr1")
    client.branch("sibling")
    repo.commit("a", "sibling\n", "sibling c1")
    client.push()

    client.prs(["pr2"])

    assert heads(gh) == ["pr1", "pr2"]


def test_prs_keeps_the_pull_requests_above_the_selection_up_to_date(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr3",
        headRefOid=repo.git("rev-parse", "pr3"),
        baseRefName="main",
        mergeCommit=None,
    )

    steps = {step.branch: step for step in client.prs(["pr1"]).steps}

    assert steps["pr3"].action is PullRequestAction.EXISTS
    assert {pr["headRefName"]: pr["baseRefName"] for pr in gh.load()["prs"]} == {"pr3": "pr2", "pr1": "main"}


def test_prs_for_a_group_opens_every_branch_of_its_stacks(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.group_add("work", ["pr1"])
    client.push()
    repo.git("switch", "--quiet", "main")

    client.prs(groups=["work"])

    assert heads(gh) == ["pr1", "pr2", "pr3"]


@pytest.mark.parametrize("push", [False, True], ids=["prs", "push"])
@pytest.mark.parametrize("limit", [0, 2])
def test_pr_depth_limit_defers_drafts_but_publishes_all_branches(
    repo: Repo, gh: FakeGitHub, client: StackClient, push: bool, limit: int
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    repo.git("config", "stack.maxPrDepth", str(limit))
    if not push:
        client.push()
    command = ("push", "--prs") if push else ("prs",)

    result = repo.stack(*command)
    repo.stack(*command)

    assert "skipping pr3: stack.maxPrDepth reached" in result.stdout
    assert [pr["headRefName"] for pr in gh.load()["prs"]] == ["pr1", "pr2"][:limit]
    assert gh.stacks() == ([[1, 2]] if limit else [])
    assert repo.git("rev-parse", "pr3", cwd=repo.origin) == repo.git("rev-parse", "pr3")


def test_pr_depth_limit_is_per_path_in_a_group(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.group_add("work", ["pr1"])
    repo.git("switch", "--quiet", "pr1")
    client.branch("sibling")
    repo.commit("c", "sibling\n", "sibling work")
    client.branch("parallel", from_branch="main", group="work")
    repo.commit("a", "parallel\n", "parallel work")
    client.branch("parallel-top")
    repo.commit("b", "parallel top\n", "parallel top work")
    repo.git("config", "stack.maxPrDepth", "2")

    client.push(groups=["work"], prs=True)

    # pr3 is the third on its path, so it's left out; the parallel path has room for both of its branches.
    assert {pr["headRefName"] for pr in gh.load()["prs"]} == {"pr1", "pr2", "sibling", "parallel", "parallel-top"}


def test_pr_depth_limit_reserves_space_for_open_descendants(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr3",
        headRefOid=repo.git("rev-parse", "pr3"),
        baseRefName="pr2",
        isDraft=True,
    )
    repo.git("config", "stack.maxPrDepth", "2")

    preview = client.prs(dry_run=True)
    assert [(step.branch, step.action.value) for step in preview.steps] == [
        ("pr1", "open"),
        ("pr2", "depth-limit"),
        ("pr3", "exists"),
    ]
    assert [pr["headRefName"] for pr in gh.load()["prs"]] == ["pr3"]

    client.prs()

    assert [pr["headRefName"] for pr in gh.load()["prs"]] == ["pr3", "pr1"]


def test_pr_depth_limit_defers_the_children_of_a_deferred_branch(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "pr1")
    client.branch("child")
    repo.commit("c", "child\n", "child work")
    client.push()
    for number, branch, base in ((7, "pr2", "pr1"), (8, "pr3", "pr2")):
        gh.add_pr(
            number=number,
            state="OPEN",
            headRefName=branch,
            headRefOid=repo.git("rev-parse", branch),
            baseRefName=base,
            isDraft=True,
        )
    repo.git("config", "stack.maxPrDepth", "2")

    preview = client.prs(dry_run=True)

    # pr1 would put the pr1 -> pr2 -> pr3 path past the limit, so a draft for child, which would be
    # based on pr1 with no pull request, waits for it too.
    assert {step.branch: step.action.value for step in preview.steps} == {
        "pr1": "depth-limit",
        "pr2": "exists",
        "pr3": "exists",
        "child": "depth-limit",
    }


def test_pr_depth_limit_ignores_branches_without_commits(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("empty")
    client.branch("work")
    repo.commit("a", "work\n", "first change")
    repo.git("config", "stack.maxPrDepth", "1")

    client.push(prs=True)

    assert [pr["headRefName"] for pr in gh.load()["prs"]] == ["work"]


def test_pr_depth_limit_opens_more_drafts_after_a_merge(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    repo.git("config", "stack.maxPrDepth", "2")
    client.push(prs=True)

    merge(repo, gh, client, "pr1", 1)
    client.prs()

    assert [pr["headRefName"] for pr in gh.load()["prs"] if pr["state"] == "OPEN"] == ["pr2", "pr3"]


def test_depth_limited_push_can_publish_above_a_merge_ready_pr(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("lower")
    repo.commit("a", "lower\n", "lower work")
    repo.git("config", "stack.maxPrDepth", "1")
    client.push(prs=True)
    state = gh.load()
    state["prs"][0].update(isDraft=False, reviewDecision="APPROVED", mergeStateStatus="CLEAN")
    gh.save(state)
    client.branch("upper")
    repo.commit("b", "upper\n", "upper work")

    client.push(prs=True)

    assert [pr["headRefName"] for pr in gh.load()["prs"]] == ["lower"]
    assert repo.git("rev-parse", "upper", cwd=repo.origin) == repo.git("rev-parse", "upper")


@pytest.mark.parametrize("setting", ["-1", "+3", " 3 ", "1_0", "two", "", "٣", "9" * 5000])
def test_an_invalid_pr_depth_limit_is_the_same_as_none(repo: Repo, gh: FakeGitHub, setting: str) -> None:
    repo.make_stack()
    repo.git("config", "stack.maxPrDepth", setting)

    result = repo.stack("push", "--prs")

    assert "stack.maxPrDepth" not in result.stdout + result.stderr
    assert [pr["headRefName"] for pr in gh.load()["prs"]] == ["pr1", "pr2", "pr3"]


def test_prs_skips_branches_without_commits(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("empty")
    client.push()

    assert client.prs().steps == [PullRequestStep("empty", "main", PullRequestAction.NO_COMMITS)]
    assert opened(gh) == []


@pytest.mark.parametrize("path", ["pull_request_template.md", "docs/Pull_Request_Template.md"])
def test_prs_finds_the_template_where_github_does(repo: Repo, gh: FakeGitHub, client: StackClient, path: str) -> None:
    add_template(repo, path)
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")
    client.push()

    client.prs()

    assert [body for *_, body, _ in opened(gh)] == [TEMPLATE]


def test_prs_ignores_named_templates(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    add_template(repo, ".github/PULL_REQUEST_TEMPLATE/team.md")
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")
    client.push()

    client.prs()

    assert [body for *_, body, _ in opened(gh)] == [""]


def test_prs_takes_the_template_from_the_remote_default_branch(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    add_template(repo, ".github/pull_request_template.md")
    client.branch("pr1")
    repo.commit(".github/pull_request_template.md", "changed on pr1\n", "pr1 c1")
    client.push()

    client.prs()

    assert [body for *_, body, _ in opened(gh)] == [TEMPLATE]


def test_prs_refuses_unless_every_branch_matches_its_remote_branch(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    repo.commit("c", "pr3 again\n", "pr3 c2")
    repo.git("switch", "--quiet", "pr1")
    client.branch("unpushed")
    repo.commit("b", "unpushed\n", "unpushed c1")

    with pytest.raises(StackError, match="differ from their remote branches: pr3, unpushed; run `git stack push`"):
        client.prs()
    assert opened(gh) == []


def test_prs_dry_run_opens_nothing(repo: Repo, gh: FakeGitHub, client: StackClient, git_calls: list[GitCall]) -> None:
    repo.make_stack()
    client.push()

    steps = client.prs(dry_run=True).steps

    assert [(s.branch, s.action, s.title, s.number) for s in steps] == [
        ("pr1", PullRequestAction.OPEN, "pr1 c1", None),
        ("pr2", PullRequestAction.OPEN, "pr2 c1", None),
        ("pr3", PullRequestAction.OPEN, "pr3 c1", None),
    ]
    assert gh.calls("pr") == []
    assert not any(call[0] == "ls-tree" for call in git_calls)


def test_prs_skips_template_lookup_when_all_pull_requests_exist(
    repo: Repo, gh: FakeGitHub, client: StackClient, git_calls: list[GitCall]
) -> None:
    repo.make_stack()
    client.push(prs=True)
    created = opened(gh)
    gh.clear_calls()
    git_calls.clear()

    assert all(step.action is PullRequestAction.EXISTS for step in client.prs().steps)
    assert opened(gh) == created
    assert not any(call[0] == "ls-tree" for call in git_calls)


def test_prs_dry_run_retargets_nothing(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.add_pr(
        number=7,
        state="OPEN",
        headRefName="pr2",
        headRefOid=repo.git("rev-parse", "pr2"),
        baseRefName="main",
        mergeCommit=None,
    )

    client.prs(dry_run=True)

    assert gh.load()["prs"][0]["baseRefName"] == "main"


def test_prs_says_which_it_opened_when_one_fails(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    gh.fail_opening("pr2")

    with pytest.raises(StackError, match=r"opening a pull request for pr2 failed \(opened #1 for pr1, #2 for pr3\): "):
        client.prs()
    assert [head for head, *_ in opened(gh)] == ["pr1", "pr3"]

    gh.fail_opening()
    client.prs()

    assert sorted(head for head, *_ in opened(gh)) == ["pr1", "pr2", "pr3"]


def test_push_prs_takes_template_on_first_publication(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    add_template(repo, ".github/PULL_REQUEST_TEMPLATE.md")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")

    client.push(prs=True)

    assert opened(gh) == [("feature", "main", "feature", TEMPLATE, True)]


def test_pr_title_uses_gits_first_subject_when_it_spans_lines(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("feature")
    repo.commit("a", "first\n", "first line\nsecond line\n\nDetails.")
    repo.commit("a", "second\n", "Later commit")

    client.push(prs=True)

    assert opened(gh) == [("feature", "main", "first line second line", "", True)]


def test_prs_adds_new_pull_requests_to_the_stack_of_existing_ones(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")
    client.push()
    client.prs()
    assert body(gh, 1) == ""  # a stack of one pull request gets no section
    client.branch("pr2")
    repo.commit("b", "pr2\n", "pr2 c1")
    client.push()

    client.prs()

    assert body(gh, 1) == stack("- `main`", "  - #1 👈", "    - #2")


def merge(
    repo: Repo,
    gh: FakeGitHub,
    client: StackClient,
    branch: str,
    number: int,
    delete_branch: bool = True,
    *,
    sync: bool = True,
) -> None:
    """Squash-merge branch, pull request number, on the forge, and optionally sync.
    Deleting the branch, GitHub points the pull requests on it at main
    itself; otherwise sync's push does."""
    repo.squash_merge_on_forge(branch, delete_branch)
    state = gh.load()
    for pr in state["prs"]:
        if pr["number"] == number:
            pr |= {
                "state": "MERGED",
                "headRefOid": repo.git("rev-parse", branch),
                "mergeCommit": {"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
            }
        elif delete_branch and pr["baseRefName"] == branch:
            pr["baseRefName"] = "main"
            pr.setdefault("baseChanges", []).append({"oldBase": branch, "createdAt": ""})
    gh.save(state)
    if sync:
        client.sync()


def test_prs_shows_the_stack_on_the_merged_pull_request_it_was_on(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    merge(repo, gh, client, "pr1", 1)
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")
    client.push()

    client.prs()

    assert body(gh, 2) == stack("- `main`", "  - #1 (merged)", "    - #2 👈", "      - #3", "        - #4")
    assert "#4" not in body(gh, 1)  # merged pull requests are left alone


def test_prs_shows_only_the_last_merged_pull_request(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    merge(repo, gh, client, "pr1", 1)
    client.prs()
    merge(repo, gh, client, "pr2", 2, delete_branch=False)

    client.prs()

    # #2's own description still shows it on #1.
    assert body(gh, 3) == stack("- `main`", "  - #2 (merged)", "    - #3 👈")


def test_prs_shows_a_merged_pull_request_that_merged_before_the_base_changed(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    merge(repo, gh, client, "pr1", 1)
    # A later pull request from a new branch named pr1, merged after #2 moved
    # off pr1, isn't the one #2 was on.
    gh.add_pr(number=9, state="MERGED", headRefName="pr1", baseRefName="main", mergedAt="2026-12-31T00:00:00Z")

    client.prs()

    assert body(gh, 2) == stack("- `main`", "  - #1 (merged)", "    - #2 👈", "      - #3")


@pytest.mark.parametrize(("push", "merged_at"), [(False, ""), (True, ""), (True, "2099-01-01T00:00:00Z")])
def test_prs_shows_no_merged_pull_request_for_a_branch_moved_off_an_open_one(
    repo: Repo, gh: FakeGitHub, client: StackClient, push: bool, merged_at: str
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    # An earlier pull request from a branch named pr1, merged before.
    gh.add_pr(
        number=9,
        state="MERGED",
        headRefName="pr1",
        headRefOid=repo.git("rev-parse", "main"),
        baseRefName="main",
        mergeCommit=None,
        mergedAt=merged_at,
    )
    repo.git("switch", "--quiet", "pr2")
    client.restack(onto="main")
    client.push()

    if push:
        gh.clear_calls()
        client.push(prs=True)
        lookups = [call for call in gh.calls("api", "graphql") if any("headRefName: $" in arg for arg in call)]
        assert any(re.fullmatch(r"q\d+=pr1", arg) for call in lookups for arg in call) == (not merged_at)
    else:
        client.prs()

    assert body(gh, 2) == stack("- `main`", "  - #2 👈", "    - #3")


def test_prs_shows_a_merged_branch_it_skipped(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    repo.squash_merge_on_forge("pr1")
    state = gh.load()
    state["prs"][0] |= {
        "state": "MERGED",
        "headRefOid": repo.git("rev-parse", "pr1"),
        "mergeCommit": {"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    }
    gh.save(state)
    repo.git("fetch", "--quiet")
    repo.git("branch", "--quiet", "--force", "main", "origin/main")

    branches = client.prs().branches

    assert [(b.name, b.status) for b in branches] == [
        ("main", None),
        ("pr1", BranchStatus.MERGED),
        ("pr2", BranchStatus.UP_TO_DATE),
        ("pr3", BranchStatus.UP_TO_DATE),
    ]


def test_prs_batches_changed_descriptions(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    client.push()
    mutations = record_mutations(monkeypatch)

    client.prs()

    # One request opens the drafts, and one more gives them the stack's descriptions, which need
    # the numbers the first assigned.
    assert mutations == [("create", ["pr1", "pr2", "pr3"]), ("update", ["PR_1", "PR_2", "PR_3"])]
    assert len(gh.mutations()) == 2
    assert body(gh, 2) == stack("- `main`", "  - #1", "    - #2 👈", "      - #3")


def test_prs_rechecks_protection_for_later_description_batches(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    client.push(prs=True)
    state = gh.load()
    for pr in state["prs"]:
        pr["body"] = "new description"
    gh.save(state)
    update_pull_requests = fake_gh.update_pull_requests

    def approve_after_first_update(request: dict[str, Any], state: dict[str, Any]) -> str:
        response = update_pull_requests(request, state)
        if any(value["pullRequestId"] == "PR_1" for value in request["variables"].values()):
            state["prs"][1]["reviewDecision"] = "APPROVED"
        return response

    monkeypatch.setattr(github, "PR_UPDATE_BATCH_SIZE", 1)
    monkeypatch.setattr(fake_gh, "update_pull_requests", approve_after_first_update)

    with pytest.raises(StackError, match=r"can't edit the description of PR #2: it is approved"):
        client.prs(protection=PRProtection(protect=True))

    assert stack_section.START in body(gh, 1)
    assert body(gh, 2) == "new description"


def test_prs_reports_the_failed_description_from_a_partial_batch(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push(prs=True)
    state = gh.load()
    for pr in state["prs"]:
        pr["body"] = "new description"
    state["fail_edits"] = [2]
    gh.save(state)

    with pytest.raises(StackError, match=r"couldn't update descriptions for #2(?s:.*)fake gh: failing as asked"):
        client.prs()

    assert stack_section.START in body(gh, 1)
    assert body(gh, 2) == "new description"
    assert stack_section.START in body(gh, 3)


def test_prs_requires_the_response_to_confirm_the_requested_pr(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    client.push(prs=True)
    state = gh.load()
    for pr in state["prs"]:
        pr["body"] = "new description"
    state["fail_edits"] = [2]
    gh.save(state)
    update = fake_gh.update_pull_requests

    def return_wrong_pr(request: dict[str, Any], state: dict[str, Any]) -> str:
        response = json.loads(update(request, state))
        response["data"]["m1"] = response["data"]["m0"]
        return json.dumps(response)

    monkeypatch.setattr(fake_gh, "update_pull_requests", return_wrong_pr)

    with pytest.raises(StackError, match="couldn't update descriptions for #2;"):
        client.prs()

    assert stack_section.START in body(gh, 1)
    assert body(gh, 2) == "new description"
    assert stack_section.START in body(gh, 3)


@pytest.mark.parametrize(
    "payload",
    [
        b"caf\xe9",
        b"[]",
        # GitHub's answers to the first and last stand; the second it didn't answer.
        b'{"data":{"m0":{"pullRequest":%s},"m2":{"pullRequest":%s}},"errors":[null]}'
        % (live_pull_request(1), live_pull_request(3)),
        # And one it answered null, as GraphQL nulls a field whose resolver failed.
        b'{"data":{"m0":{"pullRequest":%s},"m1":null,"m2":{"pullRequest":%s}},"errors":[null]}'
        % (live_pull_request(1), live_pull_request(3)),
    ],
)
def test_description_batch_keeps_gh_error_with_an_invalid_response(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    repo.make_stack()
    client.push(prs=True)
    state = gh.load()
    for pr in state["prs"]:
        pr["body"] = "new description"
    gh.save(state)
    run_gh = fake_gh.run

    def gh_response(args: list[str], read_input: Callable[[], bytes]) -> tuple[int, bytes, bytes]:
        if args[:2] == ["api", "graphql"] and "--input" in args:
            request = read_input()
            if json.loads(request)["query"].startswith("mutation"):
                return 1, payload, b"gh: upstream proxy failed"
            return run_gh(args, lambda: request)
        return run_gh(args, read_input)

    monkeypatch.setattr(fake_gh, "run", gh_response)

    with pytest.raises(StackError, match="gh: upstream proxy failed") as failure:
        client.prs()
    if b'"m0"' in payload:
        assert "couldn't update descriptions for #2;" in str(failure.value)


def test_prs_moves_the_stack_to_the_end_keeping_the_rest(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    state["prs"][0]["body"] = f"{body(gh, 1)}\n\nadded later"
    gh.save(state)
    gh.clear_calls()

    client.prs()

    assert body(gh, 1) == "added later\n\n" + stack("- `main`", "  - #1 👈", "    - #2", "      - #3")
    assert gh.edited() == [1]  # the rest were up to date


def test_push_with_prs_pushes_then_opens_pull_requests(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()

    result = client.push(prs=True)

    assert result.pushed == ["pr1", "pr2", "pr3"]
    assert [(s.branch, s.action, s.number) for s in result.steps or []] == [
        ("pr1", PullRequestAction.OPEN, 1),
        ("pr2", PullRequestAction.OPEN, 2),
        ("pr3", PullRequestAction.OPEN, 3),
    ]
    assert [(head, base) for head, base, *_ in opened(gh)] == [("pr1", "main"), ("pr2", "pr1"), ("pr3", "pr2")]
    assert [b.pull_request and b.pull_request.number for b in result.branches] == [None, 1, 2, 3]
    # It doesn't say to open them with `git stack prs`.
    assert not any(isinstance(e, events.NoPullRequests) for e in emitted)


def test_push_with_prs_pushes_without_github(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")

    result = client.push(prs=True)

    assert result.pushed == ["pr1"]
    assert repo.git("ls-remote", "origin", "pr1")
    assert result.steps is None
    assert result.error is not None and result.error.startswith(
        "pushed, but didn't open or update any pull requests: origin isn't a GitHub repository"
    )


def test_prs_needs_github(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")

    with pytest.raises(StackError, match="prs opens pull requests on GitHub"):
        client.prs()


def test_prs_opens_pull_requests_for_the_stacks_named(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "main")
    client.branch("solo")
    repo.commit("c", "solo\n", "solo c1")
    client.push()
    repo.git("switch", "--quiet", "main")

    client.prs(["pr2"], all_branches=True)

    assert [head for head, *_ in opened(gh)] == ["pr1", "pr2", "pr3"]


def test_prs_links_a_linear_stack_on_github(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()

    client.prs()

    assert gh.stacks() == [[1, 2, 3]]
    assert events.GitHubStackLinked((1, 2, 3)) in emitted
    # GitHub shows the stack on each pull request itself.
    assert [body(gh, n) for n in (1, 2, 3)] == ["", "", ""]


def test_prs_adds_new_pull_requests_to_the_top_of_the_stack_on_github(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")
    client.push()

    client.prs()

    assert gh.stacks() == [[1, 2, 3, 4]]


def test_prs_fails_to_add_to_a_github_stack_that_has_gone(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")
    client.push()
    link_stack = fake_gh.link_stack

    def unstack_first(path: str, numbers: list[int], state: dict[str, Any]) -> str:
        state["stacks"] = []  # someone unstacked it since git-stack read it
        return link_stack(path, numbers, state)

    monkeypatch.setattr(fake_gh, "link_stack", unstack_first)

    with pytest.raises(StackError, match=r"linking #4 into a stack on GitHub failed:\n.*HTTP 404"):
        client.prs()


@pytest.mark.parametrize("beside", [False, True], ids=["chain", "tree"])
def test_rebuild_stack_adds_to_the_top_of_a_github_stack_that_fits(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event], beside: bool
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True)
    if beside:
        repo.git("switch", "--quiet", "pr2")
        client.branch("pr3b")
        repo.commit("b", "pr3b\n", "pr3b c1")
    repo.git("switch", "--quiet", "pr3")
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")

    client.push(prs=True, rebuild_stack=True)

    # The same stack, not a new one in its place.
    assert gh.load()["stacks"] == [{"number": 1000, "prs": [1, 2, 3, 4]}]
    assert not any(isinstance(e, events.GitHubStackUnstacked) for e in emitted)


def test_prs_adds_to_a_stack_on_github_whose_bottom_merged(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    repo.squash_merge_on_forge("pr1")
    state = gh.load()
    state["prs"][0] |= {
        "state": "MERGED",
        "headRefOid": repo.git("rev-parse", "pr1"),
        "mergeCommit": {"oid": repo.git("rev-parse", "HEAD", cwd=repo.forge)},
    }
    state["prs"][1]["baseRefName"] = "main"  # as GitHub does for the next pull request in a stack
    gh.save(state)
    client.sync()
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")
    client.push()

    client.prs()

    assert gh.stacks() == [[1, 2, 3, 4]]


def test_prs_removes_the_stack_section_once_the_stack_is_on_github(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    client.prs()  # without stacks on GitHub, so with sections
    assert stack_section.START in body(gh, 1)
    gh.enable_stacks()

    client.prs()

    assert [body(gh, n) for n in (1, 2, 3)] == ["", "", ""]


def test_prs_falls_back_when_github_stack_ends_in_a_merged_pr(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    gh.enable_stacks([1, 2])
    state = gh.load()
    state["prs"][1]["state"] = "MERGED"
    gh.save(state)
    client.untrack(["pr2"])
    repo.git("config", "branch.pr3.stackParent", "pr1")

    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.prs()
    assert gh.stacks() == [[1, 2]]

    before = gh.load()
    client.prs(rebuild_stack=True, dry_run=True)
    after = gh.load()
    assert after["prs"] == before["prs"]
    assert after["stacks"] == before["stacks"]
    assert events.GitHubStackRebuildPlanned((1000,), (1, 3)) in emitted

    client.prs(rebuild_stack=True)

    assert gh.stacks() == [[2], [1, 3]]
    assert stack_section.START not in body(gh, 3)


@pytest.mark.parametrize("dry_run", [False, True])
def test_prs_rebuild_refuses_to_unstack_unrelated_pull_requests(
    repo: Repo, gh: FakeGitHub, client: StackClient, dry_run: bool
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    gh.enable_stacks([1, 2, 3])
    state = gh.load()
    state["prs"][2]["baseRefName"] = "pr1"
    gh.save(state)
    client.untrack(["pr2"])
    repo.git("config", "branch.pr3.stackParent", "pr1")

    with pytest.raises(StackError, match="other open pull requests: #2"):
        client.prs(rebuild_stack=True, dry_run=dry_run)

    assert gh.stacks() == [[1, 2, 3]]


@pytest.mark.parametrize("dry_run", [False, True])
def test_prs_rebuild_allows_unrelated_closed_pull_requests(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event], dry_run: bool
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    gh.enable_stacks([1, 2])
    state = gh.load()
    other = dict(state["prs"][0])
    other.update(number=99, state="CLOSED", headRefName="unrelated")
    state["prs"].append(other)
    state["stacks"][0]["prs"].append(99)
    gh.save(state)

    client.prs(rebuild_stack=True, dry_run=dry_run)

    assert gh.stacks() == ([[1, 2, 99]] if dry_run else [[1, 2, 3]])
    if dry_run:
        assert events.GitHubStackRebuildPlanned((1000,), (1, 2, 3)) in emitted


def test_prs_rebuild_dry_run_does_not_create_a_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    gh.enable_stacks()

    client.prs(rebuild_stack=True, dry_run=True)

    assert gh.stacks() == []
    assert events.GitHubStackRebuildPlanned((), (1, 2, 3)) in emitted


def test_prs_doesnt_link_a_branching_stack_on_github(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    gh.enable_stacks()
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")
    client.branch("pr2a")
    repo.commit("b", "pr2a\n", "pr2a c1")
    repo.git("switch", "--quiet", "pr1")
    client.branch("pr2b")
    repo.commit("c", "pr2b\n", "pr2b c1")
    client.push()

    client.prs(all_branches=True)

    assert gh.stacks() == []
    assert body(gh, 1) == stack("- `main`", "  - #1 👈", "    - #2", "    - #3")


def test_push_keeps_a_github_stack_that_is_still_a_path_through_a_branching_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True)
    repo.git("switch", "--quiet", "pr2")
    client.branch("pr3b")
    repo.commit("b", "pr3b\n", "pr3b c1")

    client.push(prs=True, rebuild_stack=True)

    assert gh.stacks() == [[1, 2, 3]]
    # GitHub shows the stack on the pull requests in it; the others show the
    # whole tree.
    assert [body(gh, n) for n in (1, 2, 3)] == ["", "", ""]
    assert body(gh, 4) == stack("- `main`", "  - #1", "    - #2", "      - #3", "      - #4 👈")


def test_prs_adds_only_children_to_the_top_of_a_github_stack_in_a_branching_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True, all_prs=True)
    repo.git("switch", "--quiet", "pr1")
    client.branch("pr2b")  # #7, off the GitHub stack
    repo.commit("b", "pr2b\n", "pr2b c1")
    repo.git("switch", "--quiet", "pr3")
    client.branch("pr4")  # #4, pr3's only child
    repo.commit("c", "pr4\n", "pr4 c1")
    client.branch("pr5a")  # #5 and #6, a fork
    repo.commit("c", "pr5a\n", "pr5a c1")
    repo.git("switch", "--quiet", "pr4")
    client.branch("pr5b")
    repo.commit("c", "pr5b\n", "pr5b c1")
    client.push()

    client.prs(all_branches=True)

    assert gh.stacks() == [[1, 2, 3, 4]]
    assert [body(gh, n) for n in (1, 2, 3, 4)] == ["", "", "", ""]
    assert all(stack_section.START in body(gh, n) for n in (5, 6, 7))


def test_prs_keeps_a_github_stack_when_linking_is_turned_off(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True)
    repo.git("config", "stack.githubStacks", "false")
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")

    client.push(prs=True)

    assert gh.stacks() == [[1, 2, 3]]
    # GitHub still shows its stack on those in it.
    assert [body(gh, n) for n in (1, 2, 3)] == ["", "", ""]
    assert body(gh, 4) == stack("- `main`", "  - #1", "    - #2", "      - #3", "        - #4 👈")


def test_prs_keeps_a_github_stack_in_a_branching_stack_when_linking_is_turned_off(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True, all_prs=True)
    repo.git("config", "stack.githubStacks", "false")
    client.branch("pr4")  # #4, which would join the stack's top
    repo.commit("c", "pr4\n", "pr4 c1")
    repo.git("switch", "--quiet", "pr2")
    client.branch("pr3b")  # #5
    repo.commit("b", "pr3b\n", "pr3b c1")

    client.push(prs=True, all_prs=True)

    assert gh.stacks() == [[1, 2, 3]]
    # GitHub still shows its stack on those in it.
    assert [body(gh, n) for n in (1, 2, 3)] == ["", "", ""]
    assert all(stack_section.START in body(gh, n) for n in (4, 5))


def test_prs_keeps_a_github_stack_whose_bottom_merged_in_a_branching_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True)
    merge(repo, gh, client, "pr1", 1)
    repo.git("switch", "--quiet", "pr2")
    client.branch("pr3b")
    repo.commit("b", "pr3b\n", "pr3b c1")
    client.push()

    client.prs()

    assert gh.stacks() == [[1, 2, 3]]
    assert [body(gh, n) for n in (2, 3)] == ["", ""]
    assert stack_section.START in body(gh, 4)


def test_prs_removes_sections_for_native_stacks_in_a_group(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    client.branch("x1", group="g")
    repo.commit("a", "x1\n", "x1 c1")
    client.branch("x2")
    repo.commit("a", "x2\n", "x2 c1")
    repo.git("switch", "--quiet", "main")
    client.branch("y1", group="g")
    repo.commit("b", "y1\n", "y1 c1")
    client.branch("y2")
    repo.commit("b", "y2\n", "y2 c1")
    repo.git("branch", "release", "main")
    repo.git("push", "--quiet", "--set-upstream", "origin", "release")
    client.branch("z", group="g", from_branch="release")
    repo.commit("c", "z\n", "z c1")
    client.push(groups=["g"], prs=True)
    assert all(stack_section.START in body(gh, n) for n in (1, 2, 3, 4))
    state = gh.load()
    state["prs"][0]["body"] = "Authored description\n\n" + body(gh, 1)
    gh.save(state)
    gh.enable_stacks([1, 2], [3, 4])

    client.prs(groups=["g"])

    assert gh.stacks() == [[1, 2], [3, 4]]
    assert [body(gh, n) for n in (1, 2, 3, 4)] == ["Authored description", "", "", ""]
    assert body(gh, 5) == stack("- `main`", "  - #1", "    - #2", "  - #3", "    - #4", "- `release`", "  - #5 👈")

    # Repeating changes nothing; and once GitHub no longer has the native stacks (and git-stack isn't
    # to link them), the sections come back.
    client.prs(groups=["g"])
    assert [body(gh, n) for n in (1, 2, 3, 4)] == ["Authored description", "", "", ""]
    gh.enable_stacks()
    repo.git("config", "stack.githubStacks", "false")

    client.prs(groups=["g"])

    assert all(stack_section.START in body(gh, n) for n in (1, 2, 3, 4, 5))
    assert body(gh, 1).startswith("Authored description")


@pytest.mark.parametrize("push", [False, True])
def test_prs_shows_the_group_across_roots_in_the_selected_pr(
    repo: Repo, gh: FakeGitHub, client: StackClient, push: bool
) -> None:
    repo.git("branch", "release", "main")
    repo.git("push", "--quiet", "--set-upstream", "origin", "release")
    client.branch("a", group="g")
    repo.commit("a", "a\n", "a c1")
    client.push(prs=True)
    client.branch("b", group="g", from_branch="release")
    repo.commit("b", "b\n", "b c1")
    client.push(prs=True)
    assert body(gh, 1) == ""
    assert body(gh, 2) == stack("- `main`", "  - #1", "- `release`", "  - #2 👈")

    gh.clear_calls()
    if push:
        client.push(["a"], prs=True)
    else:
        client.prs(["a"])

    assert body(gh, 1) == stack("- `main`", "  - #1 👈", "- `release`", "  - #2")
    assert gh.edited() == [1]


def test_prs_batches_descriptions_across_roots(
    repo: Repo, gh: FakeGitHub, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.git("branch", "release", "main")
    repo.git("push", "--quiet", "--set-upstream", "origin", "release")
    client.branch("a", group="g")
    repo.commit("a", "a\n", "a")
    client.branch("b", group="g", from_branch="release")
    repo.commit("b", "b\n", "b")
    client.push(groups=["g"])
    mutations = record_mutations(monkeypatch)

    client.prs(groups=["g"])

    assert mutations == [("create", ["a", "b"]), ("update", ["PR_1", "PR_2"])]
    assert body(gh, 1) == stack("- `main`", "  - #1 👈", "- `release`", "  - #2")
    assert body(gh, 2) == stack("- `main`", "  - #1", "- `release`", "  - #2 👈")


@pytest.mark.parametrize("sync", [False, True])
def test_prs_keeps_group_and_merge_history_when_a_grouped_bottom_merges(
    repo: Repo, gh: FakeGitHub, client: StackClient, sync: bool
) -> None:
    repo.git("branch", "release", "main")
    repo.git("push", "--quiet", "--set-upstream", "origin", "release")
    client.branch("a", group="g")
    repo.commit("a", "a\n", "a")
    client.branch("b")
    repo.commit("b", "b\n", "b")
    client.branch("other", group="g", from_branch="release")
    repo.commit("c", "c\n", "c")
    client.push(groups=["g"], prs=True)
    repo.git("switch", "--quiet", "b")
    merge(repo, gh, client, "a", 1, sync=sync)
    if not sync:
        repo.git("fetch", "--quiet", "origin", "main:main")

    if sync:
        client.prs(["other"])
        assert body(gh, 3) == stack("- `main`", "  - #1 (merged)", "    - #2", "- `release`", "  - #3 👈")
    else:
        client.prs(["b"])
        assert body(gh, 2) == stack("- `main`", "  - #1 (merged)", "    - #2 👈", "- `release`", "  - #3")


def test_prs_shows_a_merged_parent_on_each_root_where_it_had_children(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    repo.git("branch", "release", "main")
    repo.git("push", "--quiet", "--set-upstream", "origin", "release")
    client.branch("a", group="g")
    repo.commit("a", "a\n", "a")
    client.branch("b")
    repo.commit("b", "b\n", "b")
    client.branch("c", from_branch="a")
    repo.commit("c", "c\n", "c")
    client.push(prs=True, all_prs=True)
    merge(repo, gh, client, "a", 1)
    client.restack(onto="release")
    client.push()

    client.prs(["b"], all_branches=True)

    assert body(gh, 2) == stack(
        "- `main`", "  - #1 (merged)", "    - #2 👈", "- `release`", "  - #1 (merged)", "    - #3"
    )


def test_push_unstacks_a_github_stack_that_no_longer_fits_a_branching_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True, all_prs=True)
    repo.git("switch", "--quiet", "pr2")
    client.branch("pr3b")
    repo.commit("b", "pr3b\n", "pr3b c1")
    repo.git("switch", "--quiet", "pr2")
    client.branch("pr2b")  # put in the middle of the GitHub stack, under pr3
    repo.commit("b", "pr2b\n", "pr2b c1")
    repo.git("switch", "--quiet", "pr3")
    client.restack(onto="pr2b")

    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.push(prs=True, all_prs=True)
    assert gh.stacks() == [[1, 2, 3]]

    client.push(prs=True, all_prs=True, rebuild_stack=True)

    # Which path of the tree to link is up to the user (see docs/roadmap.md).
    assert gh.stacks() == []
    assert all(stack_section.START in body(gh, n) for n in (1, 2, 3, 4, 5))


def test_prs_rebuild_dry_run_changes_nothing_in_a_branching_stack(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push(prs=True)
    repo.git("switch", "--quiet", "pr2")
    client.branch("pr3b")
    repo.commit("b", "pr3b\n", "pr3b c1")
    repo.git("switch", "--quiet", "pr3")
    client.branch("pr4")
    repo.commit("c", "pr4\n", "pr4 c1")
    repo.git("config", "stack.githubStacks", "false")
    client.push(prs=True)
    repo.git("config", "--unset", "stack.githubStacks")
    before = gh.load()

    client.prs(rebuild_stack=True, dry_run=True)

    after = gh.load()
    assert (after["prs"], after["stacks"]) == (before["prs"], before["stacks"])
    assert events.GitHubStackAddPlanned(1000, (4,)) in emitted


def test_prs_doesnt_link_on_github_when_turned_off(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    gh.enable_stacks()
    repo.git("config", "stack.githubStacks", "false")
    repo.make_stack()
    client.push()

    client.prs()

    assert gh.stacks() == []
    assert stack_section.START in body(gh, 1)


def test_prs_warns_when_a_stack_on_github_doesnt_match(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    gh.enable_stacks([2, 1])  # linked by hand, in the wrong order

    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.prs()
    assert gh.stacks() == [[2, 1]]


def test_prs_warns_when_a_stack_on_github_is_in_another_order(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    client.prs()
    gh.enable_stacks([1, 3, 2])

    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.prs()
    assert gh.stacks() == [[1, 3, 2]]


def test_prs_works_where_github_has_no_stacked_pull_requests(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    state = gh.load()
    state["no_stack_field"] = True
    gh.save(state)
    repo.make_stack()
    client.push()

    client.prs()

    assert stack_section.START in body(gh, 1)


def test_push_requires_rebuild_stack_to_retarget_a_stacked_pull_request(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    repo.git("switch", "--quiet", "pr1")
    client.branch("pr1b")
    repo.write("d", "pr1b\n")
    repo.git("add", "d")
    repo.git("commit", "--quiet", "-m", "pr1b c1")
    repo.git("switch", "--quiet", "pr2")
    client.restack(onto="pr1b")

    before = repo.git("rev-parse", "refs/remotes/origin/pr2")
    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.push(prs=True)

    assert gh.stacks() == [[1, 2, 3]]
    assert repo.git("rev-parse", "refs/remotes/origin/pr2") == before
    client.push(prs=True, rebuild_stack=True)

    # GitHub doesn't change the base of a pull request in a stack.
    assert events.GitHubStackUnstacked(1000, 2) in emitted
    assert gh.stacks() == [[1, 4, 2, 3]]
    assert next(pr for pr in gh.load()["prs"] if pr["number"] == 2)["baseRefName"] == "pr1b"

    client.prs(rebuild_stack=True)

    assert gh.stacks() == [[1, 4, 2, 3]]


def test_prs_requires_rebuild_stack_to_retarget_a_stacked_pull_request(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    state["prs"][1]["baseRefName"] = "main"
    gh.save(state)

    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.prs()
    assert gh.stacks() == [[1, 2, 3]]
    assert gh.load()["prs"][1]["baseRefName"] == "main"

    before = gh.load()
    emitted.clear()
    client.prs(rebuild_stack=True, dry_run=True)
    after = gh.load()
    assert after["prs"] == before["prs"]
    assert after["stacks"] == before["stacks"]
    assert events.GitHubStackRebuildPlanned((1000,), (1, 2, 3)) in emitted

    client.prs(rebuild_stack=True)
    assert gh.stacks() == [[1, 2, 3]]
    assert gh.load()["prs"][1]["baseRefName"] == "pr1"


@pytest.mark.parametrize("dry_run", [False, True])
def test_prs_refuses_to_unstack_unrelated_prs_during_retarget(
    repo: Repo, gh: FakeGitHub, client: StackClient, dry_run: bool
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    other = dict(state["prs"][0])
    other.update(number=99, headRefName="unrelated", baseRefName="pr3")
    state["prs"].append(other)
    state["stacks"][0]["prs"].append(99)
    state["prs"][1]["baseRefName"] = "main"
    gh.save(state)

    with pytest.raises(StackError, match="other open pull requests: #99"):
        client.prs(rebuild_stack=True, dry_run=dry_run)

    assert gh.stacks() == [[1, 2, 3, 99]]
    assert gh.load()["prs"][1]["baseRefName"] == "main"


def test_prs_dry_run_reports_unstack_when_linking_is_disabled(
    repo: Repo, gh: FakeGitHub, client: StackClient, emitted: list[events.Event]
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    state["prs"][1]["baseRefName"] = "main"
    gh.save(state)
    repo.git("config", "stack.githubStacks", "false")
    emitted.clear()

    client.prs(rebuild_stack=True, dry_run=True)

    assert events.GitHubStackUnstackPlanned((1000,), (2,)) in emitted
    assert gh.stacks() == [[1, 2, 3]]


def test_sync_requires_rebuild_stack_before_pushing_a_retargeted_pull_request(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    state["prs"][1]["baseRefName"] = "main"
    gh.save(state)
    repo.git("switch", "--quiet", "pr2")
    repo.commit("b", "updated\n", "pr2 update")
    before = repo.git("rev-parse", "refs/remotes/origin/pr2")

    with pytest.raises(StackError, match="--rebuild-pr-stack"):
        client.sync(prs=True)
    assert gh.stacks() == [[1, 2, 3]]
    assert repo.git("rev-parse", "refs/remotes/origin/pr2") == before

    repo.stack("sync", "--prs", "--rebuild-pr-stack")
    assert gh.stacks() == []
    assert gh.load()["prs"][1]["baseRefName"] == "pr1"


def test_push_checks_unrelated_prs_before_pushing_a_new_parent(repo: Repo, gh: FakeGitHub, client: StackClient) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    other = dict(state["prs"][0])
    other.update(number=99, headRefName="unrelated", baseRefName="pr3")
    state["prs"].append(other)
    state["stacks"][0]["prs"].append(99)
    gh.save(state)
    repo.git("switch", "--quiet", "pr1")
    client.branch("pr1b")
    repo.commit("a", "new parent\n", "new parent")
    repo.git("switch", "--quiet", "pr2")
    client.restack(onto="pr1b")
    before = repo.git("rev-parse", "refs/remotes/origin/pr2")

    with pytest.raises(StackError, match="other open pull requests: #99"):
        client.push(prs=True, rebuild_stack=True)

    assert gh.stacks() == [[1, 2, 3, 99]]
    assert repo.git("rev-parse", "refs/remotes/origin/pr2") == before
    assert not repo.git("branch", "--list", "pr1b", cwd=repo.origin)


def test_push_rebuild_allows_unrelated_closed_pr_before_pushing_new_parent(
    repo: Repo, gh: FakeGitHub, client: StackClient
) -> None:
    gh.enable_stacks()
    repo.make_stack()
    client.push()
    client.prs()
    state = gh.load()
    other = dict(state["prs"][0])
    other.update(number=99, state="CLOSED", headRefName="unrelated", baseRefName="pr3")
    state["prs"].append(other)
    state["stacks"][0]["prs"].append(99)
    gh.save(state)
    repo.git("switch", "--quiet", "pr1")
    client.branch("pr1b")
    repo.commit("a", "new parent\n", "new parent")
    repo.git("switch", "--quiet", "pr2")
    client.restack(onto="pr1b")

    client.push(prs=True, rebuild_stack=True)

    assert repo.git("rev-parse", "refs/remotes/origin/pr2") == repo.git("rev-parse", "pr2")
    assert gh.load()["prs"][1]["baseRefName"] == "pr1b"


def test_push_checks_protected_stack_member_before_publishing_new_parent(repo: Repo, gh: FakeGitHub) -> None:
    gh.enable_stacks()
    repo.make_stack()
    repo.stack("push", "--prs")
    state = gh.load()
    state["prs"][0]["isInMergeQueue"] = True
    gh.save(state)
    repo.git("switch", "--quiet", "pr1")
    repo.client.branch("pr1b")
    repo.commit("a", "new parent\n", "new parent")
    repo.git("switch", "--quiet", "pr2")
    repo.client.restack(onto="pr1b")

    result = repo.stack("push", "--prs", expect_success=False)

    assert "--rebuild-pr-stack" in result.stderr
    blocked = repo.stack("push", "--prs", "--rebuild-pr-stack", expect_success=False)
    assert "in the merge queue" in blocked.stderr
    assert "--override" in blocked.stderr
    assert gh.stacks() == [[1, 2, 3]]
    assert not repo.git("branch", "--list", "pr1b", cwd=repo.origin)
