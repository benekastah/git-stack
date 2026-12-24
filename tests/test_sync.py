"""git stack sync."""

import json
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import pytest
from git_client.plan import ConfigList, ErrorBoundary, Fetch, ForEachRef, LsRemote, Merge, Node, Push, Rebase, UpdateRef

from git_stack import events
from git_stack.core import Delete
from git_stack.errors import StackError
from git_stack.git import GitClient
from git_stack.git_command import ProcessEnv
from git_stack.stack import BranchStatus, StackClient
from git_stack.stacks import Ownership
from tests.git_support import GitCall
from tests.helpers import FakeGitHub, Repo, count_executions, install_command, plan_ran, plan_rounds


@pytest.mark.parametrize("json_mode", [False, True])
def test_sync_dry_run_fetches_without_moving_refs(
    repo: Repo, client: StackClient, git_calls: list[GitCall], json_mode: bool
) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "upstream\n", "upstream moves")
    refs = repo.git("show-ref")
    checkout = repo.git("symbolic-ref", "HEAD")
    config = repo.git("config", "--local", "--list")
    fetch_head = repo.path / ".git" / "FETCH_HEAD"
    before = fetch_head.read_bytes() if fetch_head.exists() else None
    git_calls.clear()

    result = repo.stack("sync", "--dry-run", "--delete", "both", *(["--json"] if json_mode else []))

    if json_mode:
        preview = json.loads(result.stdout.splitlines()[-1])
        assert preview["type"] == "result"
        assert "Fetch origin" in preview["plan"]
        assert "fetch" in preview["stop_reason"]
        rendered = preview["plan"]
    else:
        assert "Fetch origin" in result.stdout
        assert "This preview covers fetches and trunk fast-forwards." in result.stdout
        rendered = result.stdout
    fetches = [call for call in git_calls if "fetch" in call]
    assert fetches and all("--dry-run" in call for call in fetches)
    major, minor, *_ = repo.git("--version").split()[2].split(".")
    if (int(major), int(minor)) >= (2, 41):
        assert "update refs/remotes/origin/main" in rendered
    assert not any(call[0] in {"push", "rebase", "switch", "update-ref"} for call in git_calls)
    assert repo.git("show-ref") == refs
    assert repo.git("symbolic-ref", "HEAD") == checkout
    assert repo.git("config", "--local", "--list") == config
    assert (fetch_head.read_bytes() if fetch_head.exists() else None) == before


@pytest.mark.parametrize("checked_out", [False, True])
def test_sync_dry_run_previews_the_trunk_fast_forward_without_updating_it(repo: Repo, checked_out: bool) -> None:
    major, minor, *_ = repo.git("--version").split()[2].split(".")
    if (int(major), int(minor)) < (2, 41):
        pytest.skip("post-fetch prediction needs Git's fetch --porcelain report")
    repo.make_stack()
    if checked_out:
        repo.git("switch", "main")
    repo.commit_on_forge("main", "d", "upstream\n", "upstream moves")
    before = repo.git("show-ref")

    result = repo.stack("sync", "--dry-run", "pr1")

    write = "Merge" if checked_out else "UpdateRef"
    assert any(write in line and "would run" in line for line in result.stdout.splitlines())
    assert repo.git("show-ref") == before
    assert not (repo.path / "d").exists()


@pytest.mark.usefixtures("gh")
def test_sync_dry_run_with_prs_puts_github_metadata_on_the_fetch_plan(repo: Repo) -> None:
    repo.make_stack()

    result = repo.stack("sync", "--dry-run", "--prs", "--json")

    preview = json.loads(result.stdout.splitlines()[-1])
    assert preview["type"] == "result"
    assert "Fetch origin" in preview["plan"]
    assert "GitHub acme/widgets defaultBranchRef" in preview["plan"]
    assert preview["github_default_branch"] == "main"


def test_sync_keeps_fetches_trunk_updates_classification_replay_and_publication_in_one_plan(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    repo.git("remote", "add", "mirror", str(repo.origin))
    repo.git("push", "--quiet", "--set-upstream", "mirror", "pr1", "pr2", "pr3")
    repo.commit("a", "local work\n", "local work")
    repo.commit_on_forge("main", "trunk-only", "upstream\n", "advance trunk")
    executed = count_executions(monkeypatch)

    client.sync(latest=True)

    [plan] = [plan for plan in dict.fromkeys(executed) if any(isinstance(node, Fetch) for node in plan_ran(plan))]
    assert [node.remote.get() for node in plan_ran(plan) if isinstance(node, Fetch)] == ["origin", "mirror"]

    ran = plan_ran(plan)
    # From the fetches on: the command's whole plan begins with its checks.
    ran = ran[next(i for i, node in enumerate(ran) if isinstance(node, Fetch)) :]
    [trunk_update] = [node for node in ran if isinstance(node, UpdateRef)]
    classification, *later = [node for node in ran if isinstance(node, ErrorBoundary)]
    assert ran.index(trunk_update) < ran.index(classification)
    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "origin/main")
    assert len(classification.body) == 3
    assert all(node in classification.get().ran for node in classification.body)
    assert any(isinstance(node, Rebase) for boundary in later for node in boundary.get().ran)
    # A push runs inside an ErrorBoundary of its own, so a later execution never pushes again.
    assert any(isinstance(node, Push) for boundary in later for node in boundary.get().ran)


@pytest.mark.parametrize(("command", "diverged"), [("sync", False), ("pull", False), ("sync", True)])
def test_sync_and_pull_fast_forward_upstream_merges(
    repo: Repo, client: StackClient, command: str, diverged: bool
) -> None:
    client.branch("pr1")
    repo.commit("a", "local\n", "local")
    client.push()
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "-C", "pr1", "origin/pr1", cwd=repo.forge)
    repo.git("switch", "--quiet", "-c", "side", cwd=repo.forge)
    (repo.forge / "b").write_text("side\n")
    repo.git("commit", "--quiet", "-am", "side", cwd=repo.forge)
    repo.git("switch", "--quiet", "pr1", cwd=repo.forge)
    (repo.forge / "c").write_text("other\n")
    repo.git("commit", "--quiet", "-am", "other", cwd=repo.forge)
    repo.git("merge", "--no-ff", "--no-commit", "side", cwd=repo.forge)
    (repo.forge / "a").write_text("merge resolution\n")
    repo.git("add", "a", cwd=repo.forge)
    repo.git("commit", "--quiet", "-m", "merge", cwd=repo.forge)
    base = repo.config("pr1", "stackBase")
    if command == "pull":
        repo.commit_on_forge("main", "d", "new trunk file\n", "advance main")
        repo.git("switch", "--quiet", "pr1", cwd=repo.forge)
        repo.git("merge", "--no-ff", "--no-edit", "main", cwd=repo.forge)
        base = repo.git("rev-parse", "main", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "pr1", cwd=repo.forge)
    upstream = repo.git("rev-parse", "pr1", cwd=repo.origin)
    if diverged:
        repo.commit("b", "local divergence\n", "local divergence")
        local = repo.git("rev-parse", "pr1")
        result = repo.stack(command, expect_success=False)
        assert "unseen merge commits" in result.stderr
        assert repo.git("rev-parse", "pr1") == local
    else:
        if command == "pull":
            repo.git("switch", "--quiet", "main")
        repo.stack(command, "pr1")
        assert repo.git("rev-parse", "pr1") == upstream
        assert repo.git("show", "pr1:a") == "merge resolution"
        assert repo.config("pr1", "stackPulled") == upstream
    assert repo.config("pr1", "stackBase") == base
    assert repo.git("rev-parse", "pr1", cwd=repo.origin) == upstream


@pytest.mark.parametrize(("local_change", "expected_checks"), [(False, 0), (True, 0)])
def test_sync_reads_each_branchs_unpulled_commits_once(
    repo: Repo, client: StackClient, git_calls: list[GitCall], local_change: bool, expected_checks: int
) -> None:
    """One history check before pulling and pushing when the tips differ."""
    repo.make_stack()
    client.push()
    if local_change:
        repo.commit("c", "local change\n", "advance pr3")
        repo.git("config", "--unset", "branch.pr3.stackPulled")
    git_calls.clear()

    client.sync()

    assert [call[:2] for call in git_calls].count(["rev-list", "--parents"]) == expected_checks


def test_sync_reuses_ref_snapshot_for_unchanged_trunk(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    repo.make_stack()
    client.push()
    git_calls.clear()

    client.sync()

    assert not any("main@{upstream}" in call and call[0] == "rev-parse" for call in git_calls)


@pytest.mark.parametrize("json_mode", [False, True])
def test_pull_updates_local_branch_without_pushing(repo: Repo, client: StackClient, json_mode: bool) -> None:
    client.branch("pr1")
    repo.commit("a", "initial\n", "initial")
    client.push()
    repo.commit("b", "local\n", "local")
    repo.commit_on_forge("pr1", "c", "remote\n", "upstream patch summary")
    remote = repo.git("rev-parse", "pr1", cwd=repo.origin)

    result = repo.stack("pull", *(["--json"] if json_mode else []))

    if json_mode:
        assert json.loads(result.stdout.splitlines()[-1])["type"] == "result"
        assert all(isinstance(json.loads(line), dict) for line in result.stdout.splitlines())
        assert "upstream patch summary" in result.stderr

    assert repo.git("show", "pr1:c") == "remote"
    assert repo.git("show", "pr1:b") == "local"
    assert repo.git("rev-parse", "pr1", cwd=repo.origin) == remote


def test_sync_latest_preserves_remote_changes_and_updates_root(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "initial\n", "initial")
    client.push()
    repo.commit("b", "local\n", "local")
    repo.commit_on_forge("pr1", "c", "remote\n", "remote")
    repo.commit_on_forge("main", "d", "root\n", "root")

    client.sync(latest=True)

    assert repo.git("show", "pr1:b", cwd=repo.origin) == "local"
    assert repo.git("show", "pr1:c", cwd=repo.origin) == "remote"
    assert repo.git("show", "pr1:d", cwd=repo.origin) == "root"
    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "origin/main")


@pytest.mark.parametrize("checked_out", [True, False])
def test_fast_forward_trunk_runs_the_write_in_a_plan(
    repo: Repo, client: StackClient, emitted: list[events.Event], monkeypatch: pytest.MonkeyPatch, checked_out: bool
) -> None:
    if not checked_out:
        client.branch("topic")
    repo.commit_on_forge("main", "a", "upstream\n", "main moved")
    repo.git("fetch", "--quiet", "origin")
    upstream = repo.git("rev-parse", "refs/remotes/origin/main")
    before = (repo.path / "a").read_text(encoding="utf-8")
    git = client.git
    plan = git.plan()
    monkeypatch.setattr(git, "plan", lambda: plan)

    with git.snapshot():
        assert git.tip("main") != upstream
        client.fast_forward_trunks(["main"])
        assert git.tip("main") == upstream

    ran = plan.state().ran
    assert any(isinstance(node, ConfigList) for node in ran)
    assert any(isinstance(node, ForEachRef) for node in ran)
    [write] = [node for node in ran if isinstance(node, Merge | UpdateRef)]
    assert isinstance(write, Merge if checked_out else UpdateRef)
    assert (repo.path / "a").read_text(encoding="utf-8") == ("upstream\n" if checked_out else before)
    assert emitted[-1] == events.FastForwarded("main", "origin/main")


def test_fast_forwarding_several_trunks_runs_one_update_ref(
    repo: Repo, client: StackClient, emitted: list[events.Event], git_calls: list[GitCall]
) -> None:
    client.branch("topic")
    repo.git("branch", "--track", "first", "origin/main")
    repo.commit_on_forge("main", "added", "upstream\n", "main moved")
    repo.git("fetch", "--quiet", "origin")
    upstream = repo.git("rev-parse", "refs/remotes/origin/main")
    git_calls.clear()

    with client.git.snapshot():
        client.fast_forward_trunks(["first", "main"])
        assert (client.git.tip("first"), client.git.tip("main")) == (upstream, upstream)

    assert [call[0] for call in git_calls].count("update-ref") == 1
    assert emitted == [events.FastForwarded("first", "origin/main"), events.FastForwarded("main", "origin/main")]


def test_failed_trunk_fast_forward_preserves_the_earlier_update(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.git("branch", "--track", "first", "origin/main")
    repo.commit_on_forge("main", "added", "upstream\n", "main moved")
    repo.git("fetch", "--quiet", "origin")
    repo.write("added", "untracked\n")
    local = repo.git("rev-parse", "main")
    upstream = repo.git("rev-parse", "refs/remotes/origin/main")

    with client.git.snapshot():
        with pytest.raises(StackError, match="would be overwritten by merge"):
            client.fast_forward_trunks(["first", "main"])
        assert client.git.tip("first") == upstream
        assert client.git.tip("main") == local

    assert (repo.path / "added").read_text(encoding="utf-8") == "untracked\n"
    assert emitted == [events.FastForwarded("first", "origin/main")]


def test_pull_accepts_a_fast_forward_without_a_recorded_upstream_tip(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "initial\n", "initial")
    client.push()
    repo.git("config", "--unset", "branch.pr1.stackPulled")
    repo.commit_on_forge("pr1", "b", "remote\n", "remote")

    repo.stack("pull")

    assert repo.git("show", "pr1:b") == "remote"


def test_pull_respects_a_differently_named_upstream(repo: Repo, client: StackClient) -> None:
    client.branch("local-feature")
    repo.commit("a", "local\n", "local")
    repo.git("switch", "--quiet", "-c", "remote-feature", "origin/main", cwd=repo.forge)
    (repo.forge / "b").write_text("remote\n")
    repo.git("commit", "--quiet", "-am", "remote", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "remote-feature", cwd=repo.forge)
    repo.git("fetch", "--quiet")
    repo.git("branch", "--set-upstream-to=origin/remote-feature", "local-feature")
    remote = repo.git("rev-parse", "remote-feature", cwd=repo.origin)

    repo.stack("pull", "--rewritten-upstream")

    assert repo.git("show", "local-feature:a") == "local"
    assert repo.git("show", "local-feature:b") == "remote"
    assert repo.git("rev-parse", "remote-feature", cwd=repo.origin) == remote


def test_changing_upstream_does_not_reuse_the_previous_upstream_tip(repo: Repo, client: StackClient) -> None:
    client.branch("local-feature")
    repo.commit("a", "local\n", "local")
    client.push()
    repo.git("switch", "--quiet", "-c", "remote-feature", "origin/main", cwd=repo.forge)
    (repo.forge / "b").write_text("remote\n")
    repo.git("commit", "--quiet", "-am", "remote", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "remote-feature", cwd=repo.forge)
    repo.git("fetch", "--quiet")
    repo.git("branch", "--set-upstream-to=origin/remote-feature", "local-feature")
    before = repo.git("rev-parse", "local-feature")

    refused = repo.stack("pull", expect_success=False)

    assert "--rewritten-upstream" in refused.stderr
    assert repo.git("rev-parse", "local-feature") == before
    repo.stack("pull", "--rewritten-upstream")
    assert repo.git("show", "local-feature:b") == "remote"


def test_sync_pushes_to_a_differently_named_upstream(repo: Repo, client: StackClient, git_calls: list[GitCall]) -> None:
    client.branch("local-feature")
    repo.commit("a", "local\n", "local")
    repo.git("switch", "--quiet", "-c", "remote-feature", "origin/main", cwd=repo.forge)
    (repo.forge / "b").write_text("remote\n")
    repo.git("commit", "--quiet", "-am", "remote", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "remote-feature", cwd=repo.forge)
    repo.git("fetch", "--quiet")
    repo.git("branch", "--set-upstream-to=origin/remote-feature", "local-feature")
    main = repo.git("rev-parse", "main", cwd=repo.origin)

    git_calls.clear()
    client.sync(rewritten_upstream=True)

    (push,) = [call for call in git_calls if call[0] == "push"]
    assert "--set-upstream" not in push
    assert repo.git("show", "remote-feature:a", cwd=repo.origin) == "local"
    assert repo.git("show", "remote-feature:b", cwd=repo.origin) == "remote"
    assert repo.git("rev-parse", "main", cwd=repo.origin) == main
    assert repo.git("rev-parse", "--abbrev-ref", "local-feature@{upstream}") == "origin/remote-feature"


@pytest.mark.usefixtures("gh")
@pytest.mark.parametrize(
    ("url", "probe"),
    [
        ("https://github.com/acme/widgets", False),
        ("https://github.com/acme/widgets.git", False),
        ("https://github.com/acme/another", True),
        ("git@github.com:acme/widgets.git", True),
    ],
)
def test_sync_reuses_the_github_default_only_over_direct_https(
    repo: Repo,
    client: StackClient,
    git_calls: list[GitCall],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    url: str,
    probe: bool,
) -> None:
    install_command(tmp_path / "bin", "ssh", "tests.fake_ssh")
    ssh_log = tmp_path / "ssh.log"
    monkeypatch.setenv("FAKE_SSH_LOG", str(ssh_log))
    repo.make_stack()
    client.push()
    monkeypatch.setattr(GitClient, "direct_remote_url", lambda _git, _remote: url)
    repo.commit("a", "local change\n", "local change")
    git_calls.clear()

    client.sync(latest=True)

    assert repo.remote_subject("pr3") == "local change"
    assert any(call[0] == "ls-remote" for call in git_calls) == probe
    # Which remotes are probed mustn't depend on the system's ssh.
    assert not ssh_log.exists()


def test_sync_keeps_github_landing_and_protection_on_the_command_plan(
    repo: Repo, client: StackClient, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    client.push()
    head = repo.git("rev-parse", "pr3")
    for number in range(1, 12):
        gh.add_pr(
            number=number, state="CLOSED", headRefName="pr3", baseRefName="pr2", headRefOid=head, mergeCommit=None
        )
    repo.commit("c", "updated\n", "update pr3")
    executed = count_executions(monkeypatch)

    client.sync()

    [plan] = [plan for plan in dict.fromkeys(executed) if any(isinstance(node, Fetch) for node in plan_ran(plan))]
    batches = [
        [query.describe() for query in node.get().ran if query.describe().startswith("GitHub ")]
        for node in plan_ran(plan)
        if isinstance(node, ErrorBoundary)
    ]
    assert any(sum("headRefName=pr3" in query for query in batch) == 2 for batch in batches)
    queries = [query for batch in batches for query in batch]
    assert any("baseRefName" in query for query in queries)
    assert any("qualifiedName" in query for query in queries)
    assert repo.remote_subject("pr3") == "update pr3"


def test_sync_checks_protected_destination_before_changing_group(repo: Repo, client: StackClient) -> None:
    repo.git("switch", "-qc", "release")
    repo.git("push", "-qu", "origin", "release")
    client.branch("first")
    repo.commit("a", "first\n", "first")
    repo.git("branch", "--set-upstream-to=origin/main", "first")
    client.branch("second", from_branch="release")
    repo.commit("b", "second\n", "second")
    repo.git("push", "-qu", "origin", "second")
    client.group_add("related", ["first", "second"])
    repo.git("switch", "release")
    repo.git("merge", "--ff-only", "second")
    repo.git("push", "-q", "origin", "release")
    first = repo.git("rev-parse", "first")
    second = repo.git("rev-parse", "second")

    result = repo.stack("sync", "--group", "related", "--latest", "--delete", "both", expect_success=False)

    assert "rerun `git stack sync --force`" in result.stderr
    assert repo.git("rev-parse", "first") == first
    assert repo.git("rev-parse", "second") == second
    assert repo.git("rev-parse", "second", cwd=repo.origin) == second


def test_sync_requires_force_to_push_to_default_branch(repo: Repo, client: StackClient) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/main", "feature")
    before = repo.git("rev-parse", "main", cwd=repo.origin)

    with pytest.raises(StackError, match="sync --force"):
        client.sync()
    refused = repo.stack("sync", "--override", expect_success=False)
    assert "sync --force" in refused.stderr
    assert repo.git("rev-parse", "main", cwd=repo.origin) == before

    client.sync(force=True)
    assert repo.git("show", "main:a", cwd=repo.origin) == "feature"


def test_sync_refuses_when_remote_default_branch_cannot_be_determined(repo: Repo, client: StackClient) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    other = repo.tmp / "other.git"
    repo.git("init", "--quiet", "--bare", str(other))
    repo.git("remote", "add", "other", str(other))
    repo.git("push", "--quiet", "--set-upstream", "other", "feature")
    repo.commit("a", "later\n", "later")
    before = repo.git("rev-parse", "feature", cwd=other)

    with pytest.raises(StackError, match="default branch isn't known"):
        client.sync()
    assert repo.git("rev-parse", "feature", cwd=other) == before


def test_sync_and_push_ask_the_server_for_its_default_branch(repo: Repo, client: StackClient) -> None:
    # The server's default branch is main, but the clone's origin/HEAD still
    # says old, which fetch doesn't change.
    repo.git("push", "--quiet", "origin", "main:old")
    repo.git("fetch", "--quiet", "origin")
    repo.git("remote", "set-head", "origin", "old")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/main", "feature")
    before = repo.git("rev-parse", "main", cwd=repo.origin)

    assert "rerun `git stack sync --force`" in repo.stack("sync", expect_success=False).stderr
    assert "rerun `git stack push --force`" in repo.stack("push", expect_success=False).stderr
    assert repo.git("rev-parse", "main", cwd=repo.origin) == before


def test_sync_requires_force_to_push_to_a_stack_roots_remote_branch(repo: Repo, client: StackClient) -> None:
    repo.git("push", "--quiet", "origin", "main:release")
    repo.git("fetch", "--quiet", "origin")
    repo.git("switch", "--quiet", "--create", "release", "--track", "origin/release")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/release", "feature")
    before = repo.git("rev-parse", "release", cwd=repo.origin)

    assert "rerun `git stack sync --force`" in repo.stack("sync", expect_success=False).stderr
    assert repo.git("rev-parse", "release", cwd=repo.origin) == before


def test_sync_keeps_a_branch_whose_merge_changed_more_than_its_commits(repo: Repo, client: StackClient) -> None:
    repo.git("switch", "--quiet", "--create", "side")
    repo.commit("c", "side\n", "side c1")
    repo.git("switch", "--quiet", "main")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature c1")
    repo.merge_with_an_edit("side", "d", "resolved\n")
    # main gets the same changes as each of feature's commits, but not the
    # change its merge made.
    repo.git("switch", "--quiet", "main")
    repo.commit("b", "main moved\n", "main moved")
    repo.git("cherry-pick", "feature^1", "side")
    repo.git("push", "--quiet", "origin", "main")
    repo.git("switch", "--quiet", "feature")

    repo.stack("sync", "-d", "local")

    assert repo.config("feature", "stackParent") == "main"
    assert repo.git("show", "feature:d") == "resolved"


def test_push_works_without_an_origin_remote(repo: Repo, client: StackClient) -> None:
    repo.git("remote", "rename", "origin", "upstream")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")

    # The first push goes to the remote main tracks, there being no other.
    repo.stack("push")

    assert repo.git("rev-parse", "feature", cwd=repo.origin) == repo.git("rev-parse", "feature")
    assert repo.git("rev-parse", "--abbrev-ref", "feature@{upstream}") == "upstream/feature"


def test_clean_works_without_an_origin_remote(repo: Repo, client: StackClient) -> None:
    repo.git("remote", "rename", "origin", "upstream")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("push", "--quiet", "--set-upstream", "upstream", "feature")
    repo.merge_on_forge("feature")
    repo.git("switch", "--quiet", "main")

    repo.stack("clean", "-d", "local")

    assert repo.git("branch", "--list", "feature") == ""


def test_pull_and_sync_work_without_an_origin_remote(repo: Repo, client: StackClient) -> None:
    repo.git("remote", "rename", "origin", "upstream")
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("push", "--quiet", "--set-upstream", "upstream", "feature")
    repo.commit_on_forge("feature", "b", "collaborator\n", "collaborator")

    repo.stack("pull")
    assert repo.git("show", "feature:b") == "collaborator"

    repo.commit("a", "later\n", "later")
    repo.stack("sync")
    assert repo.git("rev-parse", "feature", cwd=repo.origin) == repo.git("rev-parse", "feature")


def test_sync_refuses_multiple_upstream_remotes_before_changing_branches(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("remote", "add", "other", str(repo.origin))
    repo.git("fetch", "--quiet", "other")
    repo.git("branch", "--set-upstream-to=other/pr2", "pr2")
    local = {b: repo.git("rev-parse", b) for b in ("pr1", "pr2", "pr3")}
    upstream = {b: repo.git("rev-parse", b, cwd=repo.origin) for b in local}

    with pytest.raises(StackError, match="multiple remotes atomically"):
        client.sync()
    assert {b: repo.git("rev-parse", b) for b in local} == local
    assert {b: repo.git("rev-parse", b, cwd=repo.origin) for b in local} == upstream


def test_sync_remote_only_changes_branches_tracking_that_remote(repo: Repo, client: StackClient) -> None:
    client.branch("first")
    repo.commit("a", "first\n", "first")
    client.push()
    repo.git("switch", "--quiet", "main")
    client.branch("second")
    repo.commit("b", "second\n", "second")
    other = repo.tmp / "other.git"
    repo.git("init", "--quiet", "--bare", str(other))
    repo.git("remote", "add", "other", str(other))
    repo.git("push", "--quiet", "--set-upstream", "other", "second")
    client.group_add("feature", ["first", "second"])
    repo.commit("b", "second later\n", "second later")
    repo.git("switch", "--quiet", "first")
    repo.commit("a", "first later\n", "first later")
    before = repo.git("rev-parse", "second")
    other_tip = repo.git("rev-parse", "second", cwd=other)

    result = repo.stack("sync", "--remote", "origin")

    assert repo.git("rev-parse", "second") == before
    assert repo.git("rev-parse", "second", cwd=other) == other_tip
    assert repo.git("rev-parse", "first", cwd=repo.origin) == repo.git("rev-parse", "first")
    assert "second" not in result.stdout

    repo.commit("a", "first again\n", "first again")
    result = repo.stack("push", "--remote", "origin")
    assert repo.git("rev-parse", "second", cwd=other) == other_tip
    assert repo.git("rev-parse", "first", cwd=repo.origin) == repo.git("rev-parse", "first")
    assert "second" not in result.stdout


def test_sync_remote_wont_reparent_a_child_on_another_remote(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("remote", "add", "other", str(repo.origin))
    repo.git("fetch", "--quiet", "other")
    repo.git("branch", "--set-upstream-to=other/pr2", "pr2")
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--squash", "pr1")
    repo.git("commit", "--quiet", "-m", "merged pr1")
    repo.git("switch", "--quiet", "pr1")

    with pytest.raises(StackError, match="children outside the selected remote"):
        client.sync(remote="origin", only_remote=True)
    assert repo.config("pr2", "stackParent") == "pr1"


@pytest.mark.parametrize("command", ["pull", "sync"])
@pytest.mark.parametrize("known_tip", [True, False])
def test_rewritten_upstream_requires_explicit_choice(
    repo: Repo, client: StackClient, command: str, known_tip: bool
) -> None:
    client.branch("pr1")
    repo.commit("a", "local\n", "local")
    client.push()
    before = repo.git("rev-parse", "pr1")
    if not known_tip:
        repo.git("config", "--unset", "branch.pr1.stackPulled")
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "-C", "pr1", "origin/main", cwd=repo.forge)
    (repo.forge / "c").write_text("remote\n")
    repo.git("commit", "--quiet", "-am", "remote", cwd=repo.forge)
    repo.git("push", "--quiet", "--force", "origin", "pr1", cwd=repo.forge)
    upstream = repo.git("rev-parse", "pr1", cwd=repo.origin)

    refused = repo.stack(command, expect_success=False)
    assert f"rerun `git stack {command} --rewritten-upstream`" in refused.stderr
    if command == "pull":
        assert "git stack sync" not in refused.stderr
    assert repo.git("rev-parse", "pr1") == before
    assert repo.git("rev-parse", "pr1", cwd=repo.origin) == upstream
    if command == "sync":
        forced = repo.stack("sync", "--force", expect_success=False)
        assert "--rewritten-upstream" in forced.stderr
        assert repo.git("rev-parse", "pr1", cwd=repo.origin) == upstream

    repo.stack(command, "--rewritten-upstream")
    assert repo.git("show", "pr1:a") == "local"
    assert repo.git("show", "pr1:c") == "remote"
    if command == "pull":
        assert repo.git("rev-parse", "pr1", cwd=repo.origin) == upstream


def test_sync_after_parent_squash_merged(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("switch", "--quiet", "pr1")

    client.sync()

    repo.assert_untracked("pr1")
    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "origin/main")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])
    assert repo.git("branch", "--show-current") == "pr1"


def test_sync_returns_restacked_branches_to_push(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")

    assert client.sync(push=False).unpushed == ["pr2", "pr3"]


def test_sync_returns_the_stacks_it_synced(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "main")
    client.branch("solo")
    repo.git("switch", "--quiet", "pr3")
    repo.squash_merge_on_forge("pr1")

    branches = client.sync().branches

    assert [(b.name, b.parent) for b in branches] == [("main", None), ("pr2", "main"), ("pr3", "pr2")]


def test_sync_returns_nothing_to_push_when_up_to_date(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()

    assert client.sync().unpushed == []


def test_sync_delete_local_deletes_merged_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("switch", "--quiet", "pr1")

    client.sync(delete=Delete.LOCAL)

    assert repo.git("branch", "--list", "pr1") == ""
    repo.assert_stacked("pr2", "main", ["pr2 c1"])
    # We were on pr1, which no longer exists, so we land on its child.
    assert repo.git("branch", "--show-current") == "pr2"


@pytest.mark.parametrize("parent_in_other_worktree", [False, True])
def test_sync_delete_local_lands_on_parent_of_childless_branch(
    repo: Repo, client: StackClient, emitted: list[events.Event], parent_in_other_worktree: bool
) -> None:
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")
    client.push()
    repo.squash_merge_on_forge("pr1")
    deleted_tip = repo.git("rev-parse", "refs/heads/pr1")
    if parent_in_other_worktree:
        repo.git("fetch", "--quiet", "origin")
        repo.git("branch", "--force", "main", "refs/remotes/origin/main")
        repo.git("worktree", "add", "--quiet", str(repo.tmp / "main-worktree"), "main")

    client.sync(delete=Delete.LOCAL)

    assert repo.git("branch", "--list", "pr1") == ""
    assert repo.git("branch", "--show-current") == ("" if parent_in_other_worktree else "main")
    assert repo.git("rev-parse", "HEAD") == repo.git("rev-parse", "refs/heads/main")
    assert events.Untracked("pr1", "main", (), deleted_tip=deleted_tip) in emitted


@pytest.mark.parametrize("command", ["sync", "clean"])
@pytest.mark.parametrize("delete", [None, "local", "remote", "both"])
def test_a_branch_only_matched_by_changes_in_its_parent_is_untracked_but_not_deleted(
    repo: Repo, client: StackClient, command: str, delete: str | None
) -> None:
    # Squash-merging keeps none of pr1's commits, and with the remote branch
    # kept, nothing but main having the same changes says pr1 was merged:
    # they could be someone else's.
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1", delete_branch=False)
    pr1 = repo.git("rev-parse", "pr1")

    result = repo.stack(command, *(["-d", delete] if delete else []))

    repo.assert_untracked("pr1")
    assert repo.git("rev-parse", "pr1") == pr1
    assert repo.remote_subject("pr1") == "pr1 c2"
    assert ("didn't delete pr1" in result.stderr) == (delete is not None)
    assert "--delete remote" not in result.stdout + result.stderr
    assert repo.config("pr2", "stackParent") == "main"


@pytest.mark.parametrize("command", ["sync", "clean"])
def test_a_branch_whose_commits_are_in_its_parent_is_deleted(repo: Repo, client: StackClient, command: str) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)

    repo.stack(command, "-d", "both")

    assert repo.git("branch", "--list", "pr1") == ""
    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""


def test_sync_no_verify_also_skips_hook_when_deleting_merged_remote_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)
    repo.add_hook(repo.path, "pre-push", "#!/bin/sh\nexit 1\n")

    repo.stack("sync", "--delete", "remote", "--no-verify")

    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""


def test_sync_delete_remote_deletes_only_remote_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)

    client.sync(delete=Delete.REMOTE)

    repo.assert_untracked("pr1")
    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""
    assert repo.git("branch", "--remotes", "--list", "origin/pr1") == ""
    assert repo.config("pr2", "stackParent") == "main"


@pytest.mark.parametrize("delete", [None, Delete.REMOTE, Delete.BOTH])
def test_sync_never_deletes_or_suggests_deleting_a_different_upstream(
    repo: Repo, client: StackClient, emitted: list[events.Event], delete: Delete | None
) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    repo.git("branch", "--set-upstream-to=origin/main", "feature")
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--ff-only", "feature")
    repo.git("push", "--quiet")
    repo.git("switch", "--quiet", "feature")

    client.sync(delete=delete)

    assert repo.git("branch", "--list", "main", cwd=repo.origin) == "* main"
    assert not any(isinstance(e, (events.RemoteBranchKept, events.RemoteBranchDeleted)) for e in emitted)


def test_sync_delete_both_deletes_local_and_remote_branches(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)

    client.sync(delete=Delete.BOTH)

    assert repo.git("branch", "--list", "pr1") == ""
    assert repo.git("branch", "--list", "pr1", cwd=repo.origin) == ""
    assert repo.config("pr2", "stackParent") == "main"


def test_sync_after_local_squash_merge_pushed(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--squash", "pr1")
    repo.git("commit", "--quiet", "-m", "pr1 (squashed)")
    repo.git("push", "--quiet")
    repo.git("switch", "--quiet", "pr2")

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_sync_after_local_fast_forward_merge_of_unpushed_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    repo.git("merge", "--quiet", "--ff-only", "pr1")
    repo.git("push", "--quiet")
    repo.git("switch", "--quiet", "pr2")

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])


@pytest.mark.parametrize("delete_branch", [True, False], ids=["remote branch deleted", "remote branch kept"])
def test_sync_after_squash_merge_followed_by_edit_to_same_lines(
    repo: Repo, delete_branch: bool, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1", delete_branch=delete_branch)
    repo.commit_on_forge("main", "a", "later\n", "main edits a again")

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_sync_after_rebase_merge_followed_by_edit_to_same_lines(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "main\n", "main moves on")
    # Rebase-merge pr1, so main gets copies of its commits, then edit
    # the same line again.
    repo.git("switch", "--quiet", "-C", "pr1", "origin/pr1", cwd=repo.forge)
    repo.git("rebase", "--quiet", "main", cwd=repo.forge)
    repo.git("switch", "--quiet", "main", cwd=repo.forge)
    repo.git("merge", "--quiet", "--ff-only", "pr1", cwd=repo.forge)
    (repo.forge / "a").write_text("later\n")
    repo.git("commit", "--quiet", "-am", "main edits a again", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "main", ":pr1", cwd=repo.forge)

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])


def test_sync_skips_merged_branch_with_commits_pushed_after_merge(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1", delete_branch=False)
    repo.commit_on_forge("pr1", "d", "late\n", "pushed after merge")

    client.sync()

    assert events.MergedWithNewCommits("pr1", "main") in emitted
    assert events.ParentSkipped("pr2", "pr1") in emitted
    assert repo.config("pr2", "stackParent") == "pr1"


def test_sync_keeps_new_branch_without_commits(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    client.push()

    client.sync()

    assert repo.git("branch", "--list", "pr1") == "* pr1"
    assert repo.config("pr1", "stackParent") == "main"


def test_sync_after_two_levels_squash_merged(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.git("pull", "--quiet", cwd=repo.forge)
    # GitHub retargets pr2 onto main; merging it then squashes pr1's
    # original commits and pr2's together.
    repo.git("merge", "--quiet", "--squash", "origin/pr2", cwd=repo.forge)
    repo.git("commit", "--quiet", "-m", "pr2 (squashed)", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "main", ":pr2", cwd=repo.forge)
    repo.git("switch", "--quiet", "pr3")

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_untracked("pr2")
    repo.assert_stacked("pr3", "main", ["pr3 c1"])
    assert repo.git("branch", "--show-current") == "pr3"


def test_sync_keeps_branch_deleted_without_merging(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.git("push", "--quiet", "origin", ":pr1", cwd=repo.forge)

    client.sync()

    assert events.UpstreamGone("pr1", "main") in emitted
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])


def test_sync_after_child_squash_merged_into_parent(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "-c", "pr1", "origin/pr1", cwd=repo.forge)
    repo.git("merge", "--quiet", "--squash", "origin/pr2", cwd=repo.forge)
    repo.git("commit", "--quiet", "-m", "pr2 (squashed)", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "pr1", ":pr2", cwd=repo.forge)

    client.sync()

    repo.assert_untracked("pr2")
    assert repo.git("rev-parse", "pr1") == repo.git("rev-parse", "origin/pr1")
    repo.assert_stacked("pr3", "pr1", ["pr3 c1"])


def test_sync_fast_forwards_branch_to_commits_pushed_by_others(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")

    client.sync()

    assert repo.git("rev-parse", "pr1") == repo.git("rev-parse", "origin/pr1")
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_sync_records_pull_despite_info_run_before_it(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")
    # As an editor showing `git stack info` would, while sync has written the
    # pending pull but hasn't started cherry-picking yet.
    editor = StackClient(GitClient(repo.path, process_env=ProcessEnv()))
    switch = client.git.switch

    def run_editor_first(branch: str) -> None:
        editor.info()
        switch(branch)

    monkeypatch.setattr(client.git, "switch", run_editor_first)

    client.sync()

    assert repo.config("pr1", "stackPulled") == repo.git("rev-parse", "origin/pr1")


def test_sync_pulls_commits_pushed_by_others_into_diverged_branch(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")

    client.sync()
    client.sync()

    assert repo.own_commits("pr1", "main") == ["collab", "pr1 c3", "pr1 c2", "pr1 c1"]
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])
    client.push()
    assert repo.remote_subject("pr1") == "collab"


def test_sync_takes_a_rebase_of_the_stack_from_the_remote(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "main\n", "main c1")
    repo.rebase_stack_on_forge("pr1", "pr2", "pr3")
    rebased = {b: repo.git("rev-parse", b, cwd=repo.origin) for b in ("pr1", "pr2", "pr3")}

    client.sync()

    assert [e for e in repo.emitted if isinstance(e, events.TookUpstreamRebase)] == [
        events.TookUpstreamRebase(b, f"origin/{b}") for b in ("pr1", "pr2", "pr3")
    ]
    # Nothing pushed over it.
    assert {b: repo.git("rev-parse", b, cwd=repo.origin) for b in rebased} == rebased
    assert {b: repo.git("rev-parse", b) for b in rebased} == rebased
    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_sync_latest_includes_root_upstream_of_another_name(repo: Repo, client: StackClient) -> None:
    # As `git switch -c pr2 origin/main` would set it.
    repo.make_stack()
    repo.commit_on_forge("main", "d", "main\n", "main c1")
    repo.git("fetch", "--quiet")
    repo.git("branch", "--quiet", "--set-upstream-to=origin/main", "pr2")

    client.sync(push=False, latest=True)

    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])
    assert repo.git("show", "pr2:d") == "main"


def test_sync_requires_a_choice_before_pulling_commits_seen_when_retracked(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "local\n", "local")
    client.push()
    repo.commit_on_forge("pr1", "b", "remote\n", "remote")
    repo.git("fetch", "--quiet")
    client.track("main", base=repo.git("rev-parse", "refs/heads/main"))
    before = repo.git("rev-parse", "refs/heads/pr1")

    with pytest.raises(StackError, match="sync --pull-tracked-upstream"):
        client.sync()

    assert repo.git("rev-parse", "refs/heads/pr1") == before
    client.sync(pull_tracked_upstream=True)
    assert "remote" in repo.own_commits("pr1", "main")


def make_shared_stack(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "local\n", "local")
    client.push()
    client.set_ownership(Ownership.SHARED)


def make_retracked_branch_with_unseen_commits(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "local\n", "local")
    client.push()
    repo.commit_on_forge("pr1", "b", "remote\n", "remote")
    repo.git("fetch", "--quiet")
    client.track("main", base=repo.git("rev-parse", "refs/heads/main"))


def make_conflicting_upstream_commit(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "local\n", "local")
    client.push()
    repo.commit_on_forge("pr1", "a", "collab\n", "collab")
    repo.commit("a", "local again\n", "local again")


@pytest.mark.parametrize("command", ["pull", "sync"])
@pytest.mark.parametrize(
    ("setup", "suggestion"),
    [
        (make_shared_stack, "rerun `git stack {command} --allow-shared`"),
        (make_retracked_branch_with_unseen_commits, "rerun `git stack {command} --pull-tracked-upstream`"),
        (make_conflicting_upstream_commit, "then rerun `git stack {command}`"),
    ],
)
def test_pull_and_sync_suggest_rerunning_themselves(
    repo: Repo, client: StackClient, command: str, setup: Callable[[Repo, StackClient], None], suggestion: str
) -> None:
    # Suggesting sync after pull would push, which pull was chosen not to do.
    setup(repo, client)

    result = repo.stack(command, expect_success=False)

    assert suggestion.format(command=command) in result.stderr
    if command == "pull":
        assert "git stack sync" not in result.stderr


@pytest.mark.parametrize("command", ["sync", "push"])
@pytest.mark.parametrize("remote_content", ["different work\n", "my work \n"])
def test_remote_commit_with_same_identity_but_changed_content_is_not_taken(
    repo: Repo, client: StackClient, command: str, remote_content: str
) -> None:
    client.branch("pr1")
    repo.commit("a", "my work\n", "work")
    client.push()
    original = repo.git("rev-parse", "refs/heads/pr1")
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "-C", "pr1", "origin/pr1", cwd=repo.forge)
    (repo.forge / "a").write_text(remote_content)
    repo.git("add", "a", cwd=repo.forge)
    repo.git("commit", "--quiet", "--amend", "--no-edit", cwd=repo.forge)
    repo.git("push", "--quiet", "--force-with-lease", "origin", "pr1", cwd=repo.forge)
    repo.git("fetch", "--quiet")
    remote_tip = repo.git("rev-parse", "refs/remotes/origin/pr1")

    with pytest.raises(StackError, match="different changes"):
        getattr(client, command)()

    assert repo.git("rev-parse", "refs/heads/pr1") == original
    assert repo.git("rev-parse", "refs/heads/pr1", cwd=repo.origin) == remote_tip


def test_sync_does_not_replay_old_history_after_retracking_a_rewritten_branch(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "old\n", "old work")
    client.push()
    repo.git("switch", "--quiet", "main")
    repo.git("switch", "--quiet", "-c", "rewritten")
    repo.commit("a", "new\n", "rewritten work")
    repo.git("branch", "--force", "pr1", "rewritten")
    repo.git("switch", "--quiet", "pr1")
    repo.git("reflog", "expire", "--expire=all", "refs/heads/pr1")
    repo.git("config", "branch.pr1.stackPulled", repo.git("rev-parse", "refs/heads/pr1"))
    client.track("main", base=repo.git("rev-parse", "refs/heads/main"))
    before = repo.git("rev-parse", "refs/heads/pr1")

    with pytest.raises(StackError, match="upstream has unseen commits"):
        client.sync()

    assert repo.git("rev-parse", "refs/heads/pr1") == before
    client.push(force=True)
    client.sync()
    assert repo.own_commits("pr1", "main") == ["rewritten work"]


def test_sync_pull_conflict_resolved_with_cherry_pick_continue(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "a", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")

    with pytest.raises(StackError, match="pulling upstream commits into pr1 stopped on a conflict") as failure:
        client.sync()
    assert "git cherry-pick --abort" in str(failure.value)
    assert "inspect the remote history" in str(failure.value)
    repo.write("a", "resolved\n")
    repo.git("add", "a")
    repo.git("cherry-pick", "--continue")
    client.sync()

    assert repo.own_commits("pr1", "main") == ["collab", "pr1 c3", "pr1 c2", "pr1 c1"]
    assert (repo.path / "a").read_text() == "resolved\n"
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])


def test_sync_pull_stopped_by_untracked_file_is_retried_after_cherry_pick_abort(
    repo: Repo, client: StackClient
) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "d", "collab\n", "collab")
    repo.commit_on_forge("pr1", "e", "collab 2\n", "collab 2")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")
    repo.write("d", "untracked\n")

    with pytest.raises(StackError, match="pulling upstream commits into pr1 stopped without a conflict") as failure:
        client.sync()
    assert "git cherry-pick --abort" in str(failure.value)
    with pytest.raises(StackError, match="in progress"):
        client.sync()

    (repo.path / "d").unlink()
    repo.git("cherry-pick", "--abort")
    client.sync()
    assert repo.own_commits("pr1", "main") == ["collab 2", "collab", "pr1 c3", "pr1 c2", "pr1 c1"]
    assert repo.config("pr1", "stackPulled") == repo.git("rev-parse", "origin/pr1")


def test_sync_pull_aborted_then_committed_over_is_not_pulled(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("pr1", "a", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")
    with pytest.raises(StackError, match="pulling upstream commits into pr1 stopped on a conflict"):
        client.sync()
    repo.git("cherry-pick", "--abort")
    repo.commit("b", "more\n", "pr1 c4")

    with pytest.raises(StackError, match="origin/pr1 has commits that pr1 doesn't"):
        client.push()

    assert repo.remote_subject("pr1") == "collab"


def test_sync_pull_aborted_then_committed_over_in_same_second_by_same_author_is_not_pulled(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.make_stack()
    client.push()
    monkeypatch.setenv("GIT_AUTHOR_DATE", "1700000000 +0000")
    repo.commit_on_forge("pr1", "a", "other machine\n", "from my other machine", author="Test <test@example.com>")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")
    with pytest.raises(StackError, match="pulling upstream commits into pr1 stopped on a conflict"):
        client.sync()
    repo.git("cherry-pick", "--abort")
    repo.commit("b", "more\n", "pr1 c4")

    with pytest.raises(StackError, match="origin/pr1 has commits that pr1 doesn't"):
        client.push()

    assert repo.remote_subject("pr1") == "from my other machine"


def test_sync_skips_branches_above_a_missing_parent(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    repo.git("branch", "--quiet", "-D", "pr1")
    repo.git("switch", "--quiet", "pr3")

    client.sync()

    assert any(
        isinstance(event, events.BrokenBranch)
        and event.branch == "pr2"
        and "pr2's parent pr1 doesn't exist" in event.reason
        for event in emitted
    )
    assert events.ParentSkipped("pr3", "pr2") in emitted


def test_sync_leaves_other_stacks_alone(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    client.branch("solo")
    repo.commit("c", "solo\n", "solo c1")
    client.push()
    repo.git("switch", "--quiet", "pr1")
    client.push()
    repo.squash_merge_on_forge("pr1")
    pr2 = repo.git("rev-parse", "pr2")
    repo.git("switch", "--quiet", "solo")

    client.sync()

    assert repo.own_commits("solo", "main") == ["solo c1"]
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.git("rev-parse", "pr2") == pr2


def test_sync_refuses_outside_a_stack(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    repo.commit_on_forge("main", "d", "upstream\n", "main moved")

    with pytest.raises(StackError, match="main isn't in a stack"):
        client.sync()

    assert repo.git("rev-parse", "main") != repo.git("rev-parse", "main", cwd=repo.origin)


def test_sync_leaves_diverged_trunk_alone(repo: Repo, client: StackClient, emitted: list[events.Event]) -> None:
    repo.commit_on_forge("main", "d", "upstream\n", "upstream change")
    repo.commit("a", "local\n", "local change")
    client.branch("pr1")
    local_main = repo.git("rev-parse", "main")

    client.sync()

    assert events.TrunkDiverged("main", "origin/main") in emitted
    assert repo.git("rev-parse", "main") == local_main


def test_sync_leaves_trunk_checked_out_in_another_worktree_alone(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    worktree = repo.tmp / "main-worktree"
    repo.git("worktree", "add", "--quiet", str(worktree), "main")
    repo.commit_on_forge("main", "d", "upstream\n", "main moved")
    local_main = repo.git("rev-parse", "main")

    client.sync()

    assert any(isinstance(e, events.TrunkInOtherWorktree) and e.branch == "main" for e in emitted)
    assert repo.git("rev-parse", "main") == local_main
    assert repo.git("status", "--porcelain", cwd=worktree) == ""


def test_sync_ignores_old_copies_of_rebased_commits_missing_from_reflog(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr1")
    repo.git("reset", "--quiet", "--hard", "pr1~")
    repo.commit("a", "pr1 second, reworked\n", "pr1 c2")
    repo.git("reflog", "expire", "--expire=now", "--all")

    client.sync()

    assert repo.own_commits("pr1", "main") == ["pr1 c2", "pr1 c1"]
    assert (repo.path / "a").read_text() == "pr1 second, reworked\n"


def test_sync_leaves_branch_on_main_alone_when_main_moves_without_conflict(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    tips = {branch: repo.git("rev-parse", branch) for branch in ("pr1", "pr2", "pr3")}
    repo.commit_on_forge("main", "d", "upstream\n", "main moved")

    unpushed = client.sync().unpushed

    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "origin/main")
    assert {branch: repo.git("rev-parse", branch) for branch in tips} == tips
    assert unpushed == []
    assert all(branch.status in (None, BranchStatus.UP_TO_DATE) for branch in client.info())


def test_sync_rebases_branch_on_main_that_conflicts_with_it(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "a", "upstream\n", "main touches a")
    repo.git("fetch", "--quiet")
    repo.git("branch", "--force", "main", "origin/main")
    assert repo.branch_info("pr1").status is BranchStatus.NEEDS_RESTACK

    with pytest.raises(StackError, match="restacking pr1 stopped on a conflict"):
        client.sync()


def test_sync_latest_moves_branch_on_main_onto_its_tip(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "upstream\n", "main moved")

    client.sync(latest=True)

    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])


def test_sync_does_not_record_a_skipped_commit_with_a_duplicate_identity(repo: Repo, client: StackClient) -> None:
    client.branch("pr1")
    repo.commit("a", "initial\n", "initial")
    client.push()
    repo.git("fetch", "--quiet", cwd=repo.forge)
    repo.git("switch", "--quiet", "-C", "pr1", "origin/pr1", cwd=repo.forge)
    for name, content in (("a", "remote\n"), ("b", "other\n")):
        (repo.forge / name).write_text(content)
        repo.git("add", name, cwd=repo.forge)
        repo.git("commit", "--quiet", "--date=2020-01-01T00:00:00Z", "-m", "same subject", cwd=repo.forge)
    repo.git("push", "--quiet", "origin", "pr1", cwd=repo.forge)
    remote_tip = repo.git("rev-parse", "HEAD", cwd=repo.forge)
    repo.commit("a", "local\n", "local")

    with pytest.raises(StackError, match="stopped on a conflict"):
        client.sync()
    repo.git("cherry-pick", "--skip")
    with pytest.raises(StackError, match="stopped on a conflict"):
        client.sync()

    assert repo.git("rev-parse", "refs/heads/pr1", cwd=repo.origin) == remote_tip


def test_sync_pushes_the_branches_it_restacked(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")

    assert client.sync().unpushed == []

    assert repo.git("rev-parse", "origin/pr2") == repo.git("rev-parse", "pr2")
    assert repo.git("rev-parse", "origin/pr3") == repo.git("rev-parse", "pr3")


def test_sync_does_not_push_a_branch_without_an_upstream(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.git("switch", "--quiet", "pr3")
    client.branch("pr4")
    repo.commit("a", "pr4\n", "pr4 c1")
    repo.squash_merge_on_forge("pr1")

    client.sync()

    assert repo.git("rev-parse", "origin/pr3") == repo.git("rev-parse", "pr3")
    assert repo.git("branch", "--remotes", "--list", "origin/pr4") == ""


def test_sync_stopped_on_a_conflict_pushes_nothing_until_rerun(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    pushed = repo.git("rev-parse", "origin/pr2")
    repo.commit_on_forge("pr1", "a", "collab\n", "collab")
    repo.git("switch", "--quiet", "pr1")
    repo.commit("a", "pr1 third\n", "pr1 c3")

    with pytest.raises(StackError, match="stopped on a conflict"):
        client.sync()
    assert repo.git("rev-parse", "origin/pr2") == pushed
    repo.write("a", "resolved\n")
    repo.git("add", "a")
    repo.git("cherry-pick", "--continue")
    client.sync()

    assert repo.git("rev-parse", "origin/pr1") == repo.git("rev-parse", "pr1")
    assert repo.git("rev-parse", "origin/pr2") == repo.git("rev-parse", "pr2")


def test_sync_leaves_reverted_squash_merge_and_its_children_alone(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.revert_on_forge("HEAD")
    pr2 = repo.git("rev-parse", "pr2")

    client.sync()

    assert events.Reverted("pr1", "main", (repo.git("rev-parse", "main"),), ("pr2",)) in emitted
    assert events.ParentSkipped("pr2", "pr1") in emitted
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.config("pr2", "stackParent") == "pr1"
    assert repo.git("rev-parse", "pr2") == pr2


def test_sync_leaves_reverted_merge_commit_alone(repo: Repo, client: StackClient, emitted: list[events.Event]) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1")
    repo.revert_on_forge("-m", "1", "HEAD")

    client.sync()

    assert events.Reverted("pr1", "main", (repo.git("rev-parse", "main"),), ("pr2",)) in emitted
    assert repo.config("pr1", "stackParent") == "main"


def test_sync_leaves_branch_alone_when_one_of_its_commits_was_reverted(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    client.branch("pr1")
    repo.commit("a", "pr1\n", "pr1 c1")
    repo.commit("b", "pr1\n", "pr1 c2")
    client.push()
    repo.merge_on_forge("pr1")
    # The other commit changes neither the lines it changed nor the lines around them.
    repo.revert_on_forge(repo.git("rev-parse", "pr1~1"))

    client.sync()

    assert events.Reverted("pr1", "main", (repo.git("rev-parse", "main"),), ()) in emitted
    assert repo.config("pr1", "stackParent") == "main"


def test_sync_untracks_branch_whose_revert_was_reverted(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.revert_on_forge("HEAD")
    repo.revert_on_forge("HEAD")

    client.sync()

    repo.assert_untracked("pr1")
    repo.assert_stacked("pr2", "main", ["pr2 c1"])


def test_sync_ignore_revert_untracks_reverted_branch_as_merged(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.squash_merge_on_forge("pr1")
    repo.revert_on_forge("HEAD")
    repo.git("switch", "--quiet", "pr2")

    client.sync(ignore_reverts=["pr1"])

    assert not any(isinstance(e, events.Reverted) for e in emitted)
    repo.assert_untracked("pr1")
    assert repo.config("pr2", "stackParent") == "main"


def test_sync_ignore_revert_refuses_branch_outside_the_stacks_it_syncs(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    repo.git("switch", "--quiet", "main")
    client.branch("solo")
    repo.commit("c", "solo\n", "solo c1")

    # pr1 is tracked, but in another stack, so this sync would never see it.
    with pytest.raises(StackError, match="there's no revert of pr1 to ignore in the stacks being synced"):
        client.sync(ignore_reverts=["pr1"])


def test_sync_keeps_tracking_a_merged_branch_it_failed_to_delete(
    repo: Repo, client: StackClient, emitted: list[events.Event]
) -> None:
    repo.make_stack()
    client.push()
    repo.merge_on_forge("pr1", delete_branch=False)

    lock = repo.path / ".git" / "refs" / "heads" / "pr1.lock"
    lock.touch()
    try:
        with pytest.raises(StackError, match="cannot lock ref 'refs/heads/pr1'"):
            client.sync(delete=Delete.LOCAL)
    finally:
        lock.unlink()

    assert "pr1" in client.git.local_branches()
    assert repo.config("pr1", "stackParent") == "main"
    assert repo.config("pr2", "stackParent") == "pr1"
    assert not any(isinstance(event, events.Untracked) for event in emitted)

    client.sync(delete=Delete.LOCAL)

    assert "pr1" not in client.git.local_branches()
    assert repo.config("pr2", "stackParent") == "main"


def rebases(git_calls: list[GitCall]) -> list[GitCall]:
    return [call for call in git_calls if call[:1] == ["rebase"]]


def test_sync_restacks_branches_that_follow_one_another_with_one_rebase(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "main moves\n", "main c1")
    git_calls.clear()

    client.sync(latest=True)

    assert len(rebases(git_calls)) == 1
    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])
    repo.assert_stacked("pr2", "pr1", ["pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])
    assert repo.git("rev-parse", "main") == repo.git("rev-parse", "origin/main")


def test_sync_restacks_one_at_a_time_around_a_branch_with_commits_to_pull(
    repo: Repo, client: StackClient, git_calls: list[GitCall]
) -> None:
    """pr2's upstream has a commit of someone else's, which is pulled into pr2 before pr3, which is
    stacked on it, is restacked: so the chain is split where the pull is."""
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "main moves\n", "main c1")
    repo.commit_on_forge("pr2", "e", "collab\n", "collab")
    git_calls.clear()

    client.sync(latest=True)

    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])
    repo.assert_stacked("pr2", "pr1", ["collab", "pr2 c1"])
    repo.assert_stacked("pr3", "pr2", ["pr3 c1"])
    assert len(rebases(git_calls)) >= 2


def test_sync_leaves_a_branch_blocked_by_another_worktree_and_what_is_on_it(repo: Repo, client: StackClient) -> None:
    repo.make_stack()
    client.push()
    repo.commit_on_forge("main", "d", "main moves\n", "main c1")
    repo.git("worktree", "add", "--quiet", str(repo.tmp / "elsewhere"), "pr2")

    with pytest.raises(StackError, match="didn't push pr2, pr3"):
        client.sync(latest=True)

    repo.assert_stacked("pr1", "main", ["pr1 c2", "pr1 c1"])
    assert repo.config("pr2", "stackParent") == "pr1"
    assert repo.config("pr2", "stackBase") != repo.git("rev-parse", "pr1")


def test_sync_probes_every_push_destination_in_one_round(
    repo: Repo, client: StackClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.branch("feature")
    repo.commit("a", "feature\n", "feature")
    client.push()
    for name in ("mirror-one.git", "mirror-two.git"):
        mirror = repo.origin.with_name(name)
        repo.git("clone", "--bare", "--quiet", str(repo.origin), str(mirror))
        repo.git("config", "--add", "remote.origin.pushurl", str(mirror))
    repo.commit("a", "local advance\n", "advance")
    executed = count_executions(monkeypatch)

    client.sync()

    def within(nodes: Iterable[Node[object]]) -> Iterator[Node[object]]:
        # A stage asks its reads in boundaries of its own, inside the round's.
        for node in nodes:
            yield node
            if isinstance(node, ErrorBoundary):
                yield from within(node.get().ran)

    [plan] = dict.fromkeys(executed)
    probes = [[node for node in within(round_) if isinstance(node, LsRemote)] for round_ in plan_rounds(plan)]
    # The fetch remote's default branch and each push destination's, asked together.
    assert [len(round_) for round_ in probes if round_] == [3]
