from git_stack.commands import (
    PRRebuildArgs,
    Subparsers,
    add_allow_shared_argument,
    add_pr_override_argument,
    add_pr_rebuild_arguments,
    add_stack_arguments,
    named_stacks,
    pr_rebuild,
)
from git_stack.commands.info import print_tree
from git_stack.commands.prs import show_steps
from git_stack.git import DEFAULT_REMOTE
from git_stack.stack import PushPreview, PushResult, StackClient


class Args(PRRebuildArgs):
    """The arguments register's parser produces."""

    branches: list[str]
    groups: list[str]
    remote: str | None
    prs: bool
    all_prs: bool
    allow_shared: bool
    no_verify: bool
    dry_run: bool


def register(subparsers: Subparsers) -> None:
    p = subparsers.add_parser(
        "push",
        help="force-push (with lease) every branch in the current stack (or the ones "
        "named), refusing if that would drop commits on the remote",
    )
    add_stack_arguments(p, "push", optional_group=True)
    p.add_argument("-n", "--dry-run", action="store_true", help="show which remote branches would change")
    p.add_argument("--remote", help="only push branches for this remote")
    p.add_argument("--no-verify", action="store_true", help="skip the pre-push hook")
    add_pr_override_argument(p)
    add_pr_rebuild_arguments(p)
    p.add_argument(
        "--force",
        action="store_true",
        help="allow protected updates and dropping commits from remote branches. Still checks leases",
    )
    p.add_argument(
        "-p",
        "--prs",
        "--pr",
        action="store_true",
        help="then open and update pull requests for them, from the bottom of the stack through the "
        "current branch (or the named ones)",
    )
    p.add_argument(
        "--all-prs",
        action="store_true",
        help="with --prs, open pull requests for every branch pushed, not only through the current branch",
    )
    add_allow_shared_argument(p)
    p.set_defaults(run=run, show=show, error=lambda result: result.error if isinstance(result, PushResult) else None)


def run(stack: StackClient, args: Args) -> PushResult | PushPreview:
    rebuild = pr_rebuild(args, enabled=args.prs)
    if args.dry_run:
        return stack.preview_push(
            args.branches,
            args.groups,
            remote=args.remote or DEFAULT_REMOTE,
            only_remote=args.remote is not None,
            force=args.force,
            allow_shared=args.allow_shared,
        )
    return stack.push(
        args.branches,
        args.groups,
        remote=args.remote or DEFAULT_REMOTE,
        only_remote=args.remote is not None,
        force=args.force,
        override=args.override,
        prs=args.prs,
        all_prs=args.all_prs,
        allow_shared=args.allow_shared,
        no_verify=args.no_verify,
        **rebuild,
    )


def show(stack: StackClient, args: Args, result: PushResult | PushPreview) -> None:
    if isinstance(result, PushPreview):
        for update in result.updates:
            destination = f" (push destination {update.destination})" if result.destinations > 1 else ""
            print(f"Would {update.action} {result.remote}/{update.branch}{destination}")
        if not result.updates:
            print("No remote branches would change.")
        return
    if result.steps is not None:
        show_steps(stack, result.steps, result.branches, dry_run=False)
    elif result.branches:
        print_tree(stack, result.branches)
    if not result.pushed:
        print(f"nothing to push: every branch in {named_stacks(stack, args.branches, args.groups)} looks merged")
