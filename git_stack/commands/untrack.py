from dataclasses import dataclass

from git_stack.commands import (
    PRProtectionArgs,
    Subparsers,
    add_allow_shared_argument,
    add_delete_argument,
    add_pr_access_arguments,
    add_pr_protection_arguments,
    pr_protection,
)
from git_stack.core import Delete
from git_stack.stack import StackClient, Untracked


class Args(PRProtectionArgs):
    """The arguments register's parser produces."""

    branches: list[str]
    delete: str | None
    allow_shared: bool
    no_verify: bool


def register(subparsers: Subparsers) -> None:
    p = subparsers.add_parser("untrack", help="stop tracking branches, optionally deleting them")
    p.add_argument(
        "branches",
        nargs="*",
        metavar="branch|glob",
        help="branches to untrack, or globs of them (quote them, so the shell doesn't expand them); "
        "default: the current branch",
    )
    add_delete_argument(
        p, help_text="delete the selected local branches, their remote branches, or both", default_to_local=True
    )
    p.add_argument("--no-verify", action="store_true", help="skip the pre-push hook")
    add_allow_shared_argument(p)
    add_pr_protection_arguments(p)
    add_pr_access_arguments(p)
    p.set_defaults(run=run, show=show)


@dataclass(frozen=True)
class UntrackResult:
    untracked: list[Untracked]


def run(stack: StackClient, args: Args) -> UntrackResult:
    if args.delete is None:
        return UntrackResult(stack.untrack(args.branches))
    return UntrackResult(
        stack.untrack(
            args.branches,
            delete=Delete(args.delete),
            allow_shared=args.allow_shared,
            no_verify=args.no_verify,
            **pr_protection(args),
        )
    )


def show(stack: StackClient, args: Args, result: UntrackResult) -> None:
    for untracked in result.untracked:
        print(f"stopped tracking {untracked.branch}")
        if untracked.children:
            print(
                f"note: {', '.join(untracked.children)} still stacked on {untracked.branch}, which is now "
                f"the bottom of their stack. Move them with `git stack restack --onto <parent>`"
            )
