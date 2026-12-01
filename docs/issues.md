# Issues

What's wrong with what's built: bugs, and gaps against the rules in `AGENTS.md` and
`PROJECT_AGENTS.md`, most severe first. New work is in [roadmap.md](roadmap.md). When a change
fixes one, remove it in the same change; when a change leaves something wrong, add it.

## A change undone some other way can look like a revert

Revert detection compares patch-ids without context lines, so a revert still
matches after later commits change the lines around it. The flip side is that
any later commit on the parent that undoes exactly one of the branch's
changes in the same file (say, setting a version number back), for whatever
reason, counts as reverting it. The branch is then left alone as
`(merged, then reverted)` instead of being untracked, and the branches that
were stacked on it are warned about. Nothing is lost, and
`clean --ignore-revert <branch>` (or `sync`'s) says it wasn't a revert, but
until then every command skips it.

## The config cache doesn't see other config files

`GitClient.branch_config` rereads the config only when the contents of the
common `.git/config` have changed or git-stack itself has written a setting,
so settings another process changes in another config file (`git config
--worktree` with `extensions.worktreeConfig`, an included file, the file
`GIT_CONFIG` names, or, for `GitClient.config_value`'s `stack.adapter`,
`stack.orientation` and remote URLs, the global config) aren't seen until
something writes `.git/config` or git-stack writes a setting. The command
line reads them afresh each time it runs; a script that keeps a `StackClient`
across such a change doesn't.

Not every write by git-stack forces a reread: an unset that git refuses
because the setting has several values keeps the cache. So if another process
added a second value to a setting in the file `GIT_CONFIG` names, git-stack
keeps reading the old one.

## Clean leaves an integration pointing at a removed source

With a stack `a -> b -> c` and an integration branch built from `c` and
`d`, merge `c` into `b` and push `b`. Running `git stack clean` removes
`c` from the stack but leaves the integration pointing at `c`. Clean
should replace `c` with `b` as a source and rebuild the integration from
the updated `b` and `d`.

## An integration branch doesn't show up unless something is stacked on it

An integration branch (see `git stack integrate`) isn't listed (e.g. by `git stack info`) until a branch is
stacked on it: made alone, it's tracked but not shown, which leaves a user to wonder whether it was made.
It should be listed with its sources whether or not anything is stacked on it.

## A killed group sync or pull can lose its integration selector

A group sync or pull records that the group should still select an integration
only when it ends or an error passes through without publishing it. If the
process is killed outright (e.g. SIGKILL, or a signal Python doesn't turn into
an exception) after untracking the group's last work on the integration, before
that point, nothing is recorded, and a later group sync leaves the integration
unpublished. Retry with `git stack sync <integration>`, naming it.

## Creating an integration with explicit sources needs two

`git stack integrate <name> <source> <source>...` refuses fewer than two distinct sources ("an
integration needs at least 2 distinct local sources"; the README documents the rule). An existing
integration can be reconfigured down to one source, and a group with one eligible leaf can be made
from one, so only creating one by naming its sources can't. It should be valid to make an integration
branch with a single source.

## A push URL that failed outright can look finished

When a remote has several push URLs and the push fails, git-stack reports each
destination from py-git-client's parse of `git push --porcelain`, which takes a
destination's report as finished when Git prints `Done` after it. Git ends a
destination that failed outright (e.g. with an unpacker error) without `Done`,
but a later destination that succeeds can print a bare `Done` that completes the
earlier one's report too. git-stack then takes that report as finished: the
error's partial-publication summary can list that destination's refs as
updated, rejected or up to date rather than uncertain, and it can offer a
rollback command for it. The command's leases still require the tips Git
reported, so it fails rather than overwrite anything else, but it suggests
undoing an update that may never have happened. This predates pinning
py-git-client e599be1, which only documents it. git-stack never passes
`--quiet` to `git push`, so the related problem the library also documents
(Git leaving successful destinations out of the report) doesn't apply.

## Commands start processes for every branch, many of them one at a time

The operation tests exercise stacks of 1, 3 and 10 branches. On the largest,
an up-to-date `restack` starts three Git processes, and replaying the branches
above a change takes 26 (one rebase for the chain, and a `git config` to record
each base), but `untrack` starts 32, one branch at a time.

## Syncing, importing and opening pull requests start many processes for a long stack

On a new 10-branch stack, `push` starts 26 Git processes and no `gh` processes.
`push --prs` starts 26 Git and seven `gh` processes. The Git work includes
two config writes per published branch. Complex local histories can still
require individual merge and title lookups. Native GitHub stack linking uses
a separate REST write per chain, with live protection before each write.
Syncing after the bottom PR merges takes 174 Git processes and five `gh`
calls. Importing 10 PRs takes 76 Git processes and two `gh` calls. With no
work to do, `sync` takes six Git processes and one `gh` call at all three
tested stack sizes.

## An older git-stack can't finish a restack this one stopped

A restack that stops on a conflict is recorded in one setting for a branch,
`stackPendingRestack`, or, for a chain of branches restacked in one rebase,
one setting on the chain's first, `stackPendingRestackBatch`, which versions
before them don't read. Finishing the rebase with an older git-stack leaves
that record behind, and the next run of a newer one may then apply it over
what the older one did since (e.g. a `track` onto another parent, which a
batch record would put back). Finish a stopped restack with the version
that started it, or a newer one.

## The operation-count tests allow more than commands run

After the move to py-git-client's typed calls, many commands run fewer git processes than the
`expect_operations` budgets allot (72 `UnderBudget` warnings at the time), so a regression that
adds a process, up to the slack, still passes the `performance-tests` job. The budgets should be
lowered to what runs (`UnderBudget` lists the numbers), once the commands moved to Plans settle.

## GitClient decides what to forget with git command lines it no longer has

`GitClient._ran` takes the arguments of a command that "just ran" (`("worktree", "add")`,
`("update-ref",)`), and `split_command`, `READ_ONLY_COMMANDS` and `changes_refs` read them as git
command lines, though every call is a typed function now; the typed methods also call `_ran` before
the command where `rebase`, `push` and `fetch` call it after. A typed `_forgets(refs=..., worktrees=...)`
called the same way everywhere would be simpler. `ProcessEnv` likewise has no production caller of
`adding`, so it adds nothing to what gh starts with.
