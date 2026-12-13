from dataclasses import dataclass

from git_stack.commands import (
    PRProtectionArgs,
    Subparsers,
    add_allow_shared_argument,
    add_delete_argument,
    add_ignore_revert_argument,
    add_pr_access_arguments,
    add_pr_protection_arguments,
    pr_protection,
)
from git_stack.commands.info import print_tree
from git_stack.core import Delete
from git_stack.stack import BranchInfo, CleanPreview, StackClient


class Args(PRProtectionArgs):
    """The arguments register's parser produces."""

    remote: str | None
    delete: str | None
    ignore_reverts: list[str]
    allow_shared: bool
    prs: bool
    no_verify: bool
    dry_run: bool


def register(subparsers: Subparsers) -> None:
    p = subparsers.add_parser("clean", help="fetch and untrack merged branches in every stack, without restacking")
    p.add_argument("--remote")
    p.add_argument(
        "-n", "--dry-run", action="store_true", help="preview trunk fast-forwards and removals from local refs"
    )
    p.add_argument("--no-verify", action="store_true", help="skip the pre-push hook")
    add_delete_argument(p, default_to_local=True)
    add_ignore_revert_argument(p)
    add_allow_shared_argument(p)
    add_pr_protection_arguments(p)
    add_pr_access_arguments(p)
    p.set_defaults(run=run, show=show)


@dataclass(frozen=True)
class Cleaned:
    """Every stack, as info() lists them."""

    stacks: list[BranchInfo]


def run(stack: StackClient, args: Args) -> Cleaned | CleanPreview:
    delete = Delete(args.delete) if args.delete else None
    if args.dry_run:
        return stack.preview_clean(args.remote, delete, args.ignore_reverts, args.allow_shared, **pr_protection(args))
    return Cleaned(
        stack.clean(
            remote=args.remote,
            delete=delete,
            ignore_reverts=args.ignore_reverts,
            allow_shared=args.allow_shared,
            no_verify=args.no_verify,
            prs=args.prs,
            **pr_protection(args),
        )
    )


def show(stack: StackClient, args: Args, result: Cleaned | CleanPreview) -> None:
    if isinstance(result, CleanPreview):
        print(result.plan)
        for action in result.actions:
            print(f"Would untrack {action.branch} (merged into {action.parent})")
            if action.delete_local:
                print(f"  Would delete local branch {action.branch}")
            if action.delete_upstream is not None:
                print(f"  Would delete remote branch {action.delete_upstream}")
        if result.stop_reason is not None:
            print(result.stop_reason)
        elif not result.actions:
            print("No merged branches to remove.")
        return
    if result.stacks:
        print_tree(stack, result.stacks)
