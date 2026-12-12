from git_stack.commands import (
    PRRebuildArgs,
    Subparsers,
    add_pr_override_argument,
    add_pr_rebuild_arguments,
    add_stack_arguments,
    named_stacks,
    pr_protection,
    pr_rebuild,
)
from git_stack.commands.info import print_tree
from git_stack.stack import MAX_PR_DEPTH_SETTING, BranchInfo, PrsResult, PullRequestAction, PullRequestStep, StackClient


class Args(PRRebuildArgs):
    """The arguments register's parser produces."""

    branches: list[str]
    groups: list[str]
    remote: str | None
    dry_run: bool
    all: bool


def register(subparsers: Subparsers) -> None:
    p = subparsers.add_parser(
        "prs",
        aliases=["pr"],
        help="open a draft pull request on GitHub for each branch from the bottom of the current "
        "stack through the current branch (or the named ones) that has none, into its stack parent",
    )
    add_stack_arguments(p, "open pull requests for", optional_group=True)
    p.add_argument("--remote")
    p.add_argument(
        "-n", "--dry-run", action="store_true", help="print the pull requests it would open, without opening them"
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="open pull requests for every branch of the stack, not only through the current one",
    )
    add_pr_override_argument(p)
    add_pr_rebuild_arguments(p)
    p.add_argument(
        "--force",
        action="store_true",
        help="allow protected PR updates, stack rebuilds, and eligible draft closures (legacy)",
    )
    p.set_defaults(run=run, show=show)


def run(stack: StackClient, args: Args) -> PrsResult:
    return stack.prs(
        args.branches,
        args.groups,
        remote=args.remote,
        dry_run=args.dry_run,
        all_branches=args.all,
        **pr_rebuild(args),
        **pr_protection(args),
    )


def show(stack: StackClient, args: Args, result: PrsResult) -> None:
    if not result.steps:
        print(f"nothing to open: every branch in {named_stacks(stack, args.branches, args.groups)} looks merged")
    show_steps(stack, result.steps, result.branches, args.dry_run)


def show_steps(stack: StackClient, steps: list[PullRequestStep], branches: list[BranchInfo], dry_run: bool) -> None:
    """Print what opening pull requests did (or would do), then the stacks,
    with the pull requests it opened in green."""
    new_links = {}
    for step in steps:
        if step.action is PullRequestAction.NO_COMMITS:
            print(f"skipping {step.branch}: it has no commits of its own")
        elif step.action is PullRequestAction.NOT_SELECTED:
            print(f"skipping {step.branch}: not selected (--all opens every branch's pull request)")
        elif step.action is PullRequestAction.DEPTH_LIMIT:
            print(f"skipping {step.branch}: {MAX_PR_DEPTH_SETTING} reached")
        elif step.action is PullRequestAction.OPEN:
            new_links[step.branch] = f"would open: {step.title}" if dry_run else step.url or ""
    if branches:
        print_tree(stack, branches, new_links)
