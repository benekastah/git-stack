# git-stack

Stacked pull requests on GitHub (or any git host) without the conflicts that
squash merges cause. It's a command-line tool with nothing to sign up for: it
keeps what it knows in your repository's git config.

## Quick start

```sh
pipx install git+https://github.com/benekastah/git-stack   # see Install for uv and requirements

git switch main
git stack create add-api        # a branch for PR 1
# ...commit...
git stack create use-api        # a branch for PR 2, built on PR 1
# ...commit...
git stack push --prs            # push both, and open draft PRs for them, each into the branch it's built on
```

Already have pull requests open, e.g. in a fresh clone or from before you used
git-stack? Track them as stacks instead:

```sh
git stack import                # track your open PRs, each on the branch it merges into
```

After that, day to day:

```sh
git stack sync --prs         # catch up: drop merged PRs, rebase what's left, push
```

## Cheat sheet

| I want to... | Run |
| --- | --- |
| start a PR | `git stack create <name>`, from `main` or from the PR it builds on |
| see my stacks and what needs doing | `git stack info --all` |
| update the PRs above one I just changed | `git stack restack`, then `git stack push --prs` |
| catch up after a PR merged, or `main` changed | `git stack sync --prs` |
| also delete merged branches | `git stack sync --prs -d local` |
| put the stack on the latest `main` | `git stack sync --prs --latest` |
| move to the next or previous branch in the stack | `git stack next` / `git stack prev` |
| build a PR on a different parent | `git stack restack --onto <parent>` |
| use git-stack with branches I already have | `git stack track main <branch>...` |
| set up stacks from my open PRs (e.g. in a new clone) | `git stack import` |
| build on a coworker's stack | `git stack import -n --author <login>`, then `git stack import --include-shared --author <login> <branch>` |
| open draft PRs for my stack | `git stack push --prs` |
| rename a branch in a stack | `git stack rename <new>` |
| sync several stacks at once | `git stack group add <name> <branch-or-glob>...`, then `git stack sync --prs -g <name>` |
| clean up merged branches in every stack | `git stack clean --prs` |
| bring back a PR whose merge was reverted | `git stack unrevert <new branch> <revert> --stack <branch>` |
| teach my coding agents git-stack | `git stack install-skills` |
| read all of this in the terminal | `git stack --help` |

## Words used here

- **stack**: branches built on each other, e.g. `use-api` built on `add-api`,
  built on `main`. It can branch out, with several PRs built on the same one.
- **parent**: the branch a branch is built on. `add-api` is `use-api`'s parent.
- **root**: the branch at the bottom of a stack, usually `main`. git-stack
  doesn't manage it, but `sync` keeps it up to date.
- **tracked**: a branch git-stack knows about, because you made it with
  `git stack create`, or added it with `git stack track` or
  `git stack import`.
- **restack**: rebase a branch onto its parent's latest commit, replaying only
  the branch's own commits.
- **the current stack**: the whole stack the branch you're on is part of,
  including branches beside yours, not just the ones above it.
- **group**: stacks that were one stack until the branch at their bottom
  merged (see [Groups](#groups)).

## The problem

PR 2 is built on PR 1's branch. PR 1 is squash-merged into `main`. Now
`git rebase main` on PR 2 conflicts, because it replays PR 1's individual
commits on top of a `main` that already has them, squashed into one commit.
git-stack remembers where each branch's own commits start, so it only
replays those.

## Example workflow

Carrying on from the [Quick start](#quick-start), with `add-api` (PR 1) and
`use-api` (PR 2, built on PR 1).

Address review feedback on PR 1, then bring PR 2 up to date with it:

```sh
git switch add-api
# ...commit...
git stack info
# main
# └─ add-api *                  +42/-7
#    └─ use-api (needs restack) +18/-3
git stack restack               # rebase use-api onto the new add-api
git stack push --prs
```

Once PR 1 is merged:

```sh
git stack sync --prs -d local # delete add-api, rebase use-api onto main, switch to it, push
```

`sync` only touches the current stack. To untrack (or delete) merged branches
in every stack without restacking anything, run `git stack clean`.

## Commands

Several commands act on the current stack: the whole stack the branch you're on
is part of, including branches beside yours. In this stack, running `restack`
from `pr2b` restacks `pr1`, `pr2a`, `pr2b` and `pr3`:

```
main
└─ pr1
   ├─ pr2a
   │  └─ pr3
   └─ pr2b *
```

Commands that take `--remote` work with the remote it names. Without it, they
use the remote the branches they act on track, if there's one, or else the one
their stacks' roots (e.g. `main`) track, if there's one, or else `origin`, or
the repository's only remote if it has no `origin`. So a clone whose remote
has another name (e.g. `upstream`) needs no `--remote`.

### Performance log

Set `stack.perfLog` to record each command line, the git-stack version, and its
Git and `gh` timeline in that file. Source checkouts and Git-based installs
also report their commit when available. An unset or empty path disables
reporting. To enable it across repositories, add this to `~/.gitconfig`:

```gitconfig
[stack]
    perfLog = ~/.local/git-stack/perf.log
    perfLogMaxBytes = 1000000
```

The size setting is optional and defaults to 1,000,000 bytes. It accepts
Git's integer suffixes, such as `1k`. Relative paths use the command directory
selected by `-C`. Use a regular file dedicated to performance reports.

The timeline lists Git and `gh` launches in start order with their offsets and
elapsed times. A persistent `git cat-file` launch has a zero-duration entry. Its
active work appears separately and contributes to Git time. The timeline also shows typed
Git reads, Plan execution, and evidence callbacks. Those entries are inclusive. The totals
attribute each interval once, in order of subprocess work, reads, callbacks, and Plan
execution. The Plan total is execution time outside the recorded Git reads, subprocesses,
and callbacks. Reports show any overlap between Git and `gh`. Inline GraphQL query bodies
are abbreviated.

### Profiling

The performance log times Git and `gh`; a profile shows where git-stack's own Python code
spends its time. Set `GIT_STACK_PROFILE=1` to profile every command into
`~/.local/git-stack/profiles`, or set it to another directory. Each command writes
`<directory>/YYYY-MM-DD/<command>-HHMMSS-<pid>.prof` and says where on stderr. A git-stack that
one of git's hooks starts writes its own. Profiles past `GIT_STACK_PROFILE_MAX_MB` megabytes
(100 by default) are deleted oldest first, so it can stay set, in your shell's startup file, and
a slow command's profile is there afterwards:

```sh
export GIT_STACK_PROFILE=1
python3 -m pstats ~/.local/git-stack/profiles/2026-12-05/sync-142233-87004.prof   # then: sort cumtime, stats 30
uvx snakeviz <file>    # or pipx run snakeviz <file>: the same, as a chart in a browser
```

This profiles with Python's `cProfile`, which adds a few percent. It counts each function's own
time in every thread, but its cumulative times for code in worker threads (the branch checks,
and probes of remotes) are unreliable. `GIT_STACK_SAMPLE=1` profiles with Python's sampling
profiler instead, which sees each thread as it is, into the same place. It runs the command in
a process of its own and attaches the profiler to it, as root on macOS, where only root may: so
it asks `sudo` for your password first, the one time git-stack ever asks. The command itself
doesn't run as root. The profiler attaches just after the command starts, so its first moment
isn't in the profile.

### Groups

When a branch on `main` merges, the branches stacked on it each become the
bottom of a stack of their own. `sync` and `clean` put them in a group, named
after the merged branch. Here, `restack -g` from `pr2b` restacks `pr2a`,
`pr2b` and `pr3` after `pr1` merges:

```
main
└─ group pr1
   ├─ pr2a
   │  └─ pr3
   └─ pr2b *
```

- A group's stacks stay in it however many of their branches merge later;
  their children join it too.
- If the automatic group name is already in use by an unrelated group, the
  command stops; rename that group before continuing.
- A group can span roots, e.g. if you `restack --onto release` one of its
  stacks. Selecting that group covers every root it's on, and `sync`
  fast-forwards each. The description of each pull request that `prs`
  updates shows the full group across its roots, including the merged
  pull requests its stacks last branched from. This also applies when
  GitHub shows a linked stack.
- Commands with stack selectors use only the current or named stacks. Pass
  `-g` for the current stack's group, or `-g <name>` for a named group.
  `show-stack` includes the selected stack's group.
- `info` displays `group <name>` above any displayed stacks in that group.
  Use `info -g` to see the current stack's entire group.
- A branch leaves its group when it's untracked, so a group ends once its last
  branch is untracked. It also leaves when it's moved onto another tracked
  branch (e.g. with `restack --onto`), since it's then part of that branch's
  stack, and isn't put back in the group if it's at the bottom of a stack
  again later. A branch moved from higher up a stack onto a root (e.g. with
  `restack --onto main`) joins its old stack's group, if it was in one, so
  the two stay together.
- [`git stack group`](#git-stack-group-add-name-branchglob--g-group---move)
  puts stacks in a group by hand, takes them out, or renames a group.

`restack`, `sync`, `push` and `prs` act on other stacks instead of the current
one when you name them, from any branch, and `info` shows only the stacks you
name: each argument can be a branch (its stack) or a glob of branch names,
matched like `git branch --list` does (the stacks of the branches it matches),
and `-g`/`--group <group>`, which can be given more than once, names a group's
stacks. `untrack` takes globs too, but untracks the branches themselves, not
their stacks, and doesn't take `-g`. Quote a glob, so the shell doesn't
expand it:

```sh
git stack sync --prs pr2b                     # pr2b's stack
git stack restack -g search 'fix-*'     # the search group, and every fix-* branch's stack
```

Like git, every command accepts `-C <path>` before it to run as if started in
`<path>`, e.g. `git stack -C ~/src/app info`, and `git -C <path> stack ...`
works too.

### `git stack create <name> [--group <group>] [--from <branch>]`

Create `<name>` on top of the current branch (or `--from <branch>`), switch to
it, and track it.
`git stack branch` remains available as an alias.

**When would I use it?** Whenever you start a new branch for a pull request,
use this instead of `git switch -c`, so git-stack knows what it's built on. Run
it from `main` for a change that stands on its own, or from another PR's branch
for a change that depends on that PR before it's merged.

```sh
git switch main
git stack create add-api        # stacked on main
git stack create use-api        # stacked on add-api
git switch main
git stack create search-ui --group search   # a new stack, in group search
git stack create add-api-fix --from add-api # on add-api, wherever you are
```

- Uncommitted changes come along to the new branch, as with `git switch -c`.
- Refuses a name a remote already has a branch of (as of your last fetch),
  since that's most likely someone else's branch, and pushing yours would
  overwrite it. In a shared repository, prefixing branch names with your
  username (e.g. `jane/add-api`) avoids picking a name that's taken.
- Refuses on a branch with no commits yet (e.g. in a new repository), since
  there's nothing to build on; commit to it first.
- The new branch has no upstream until you `git stack push` it, even if
  `branch.autoSetupMerge` would normally give it its parent's.
- Whatever untracked branch is at the bottom of a stack (usually `main`) is its
  root, and `sync` and `clean` fast-forward it to its upstream. If you branch
  off a branch that isn't tracked, that branch becomes the root.
- `--from` takes a local branch, and works from any branch, since it's what
  the new branch is made from. It switches to the new branch, as without it.
- `--group` puts the new branch's stack in `<group>` (see [Groups](#groups)),
  as `git stack group add` would. If the stack is in another group already,
  it refuses without creating the branch.

### `git stack track <parent> [<branch>...] [--base <sha>]`

Track existing branches (default: the current branch) as a stack on `<parent>`,
each stacked on the one before it.

**When would I use it?** When you have branches that git-stack doesn't know
about yet: made with plain `git switch -c`, or from before you installed
git-stack. Also to record a different parent or base for a branch that's
already tracked without rebasing it, e.g. after rebasing it by hand. To move a
branch onto another parent and rebase it in one go, use
`git stack restack --onto` instead.

```sh
git stack track main            # stack the current branch on main
git stack track main pr1 pr2 pr3
git stack track pr1             # move the current branch onto pr1
```

Each branch's base, the commit it was built on, is where it forked from the
branch before it (or from `<parent>`). Like `git rebase`, this is found from
that branch's reflog, so a parent rewritten since is handled. Without a reflog
entry, it's their merge-base.

- `--base` sets the first branch's base. Pass it if the parent was already
  squash-merged, since the fork point can't be worked out then: use the old
  parent tip the branch was built on, e.g. `git stack track main pr2 --base <old pr1 tip>`.
- `<parent>` must be a local branch (`main`, not `origin/main`).
- Tracking a branch that's already tracked changes its parent and base. It
  doesn't rebase anything; run `git stack restack` for that.
- Nothing is written unless every branch can be tracked, so a bad argument
  doesn't leave the stack half-tracked.

### `git stack integrate <name> <source> <source>... [--root <branch>] [--adopt] [--prs]`

Build a local integration branch by merging source tips in the given order,
starting from `main` or the ordinary untracked branch named by `--root`.
Name at least two distinct local sources when creating an integration. To register an existing snapshot, use `--adopt`. Its tip stays
where it is until the next refresh. To change the sources, run `integrate`
again with the new list. An existing integration can have a single source.
The new list takes effect when the build succeeds.

Create a **group integration** with `git stack integrate <name> -g` (or
`--group`) from a stack in the group. It uses every leaf in the group's stacks
rooted at the remote's default branch. Git-stack reads the default from the local remote HEAD when creating
or reconfiguring the integration. For a group with one eligible leaf, a
single source is enough. The integration follows the group on the chosen
root. On each refresh it keeps the order of the remaining leaves and appends
new leaves. If no leaves remain, it can refresh to the root alone.
Pass explicit sources to replace group selection with a fixed list.

Switch to the integration branch and use `git stack create <work>` to start
a stack on it. `git stack info` lists the root's configured sources in application
order, for example `(of branch-a, branch-b)`. Integration branches and work
stacked above them cannot supply inputs to an integration.
In color, sources proven to have landed on the configured root are cyan.
An integration whose inputs or root have changed is marked as needing a
restack. By default, `info` uses locally available landing evidence.

`restack`, `pull`, and `sync` refresh the integration roots needed by the
selected stacks. From an integration branch, they select its dependent
stacks. An explicitly named integration selects the same scope.
`restack` uses local refs and automatically restacks tracked sources and
their ancestors before rebuilding the integration. It skips sources whose
exact tips are already proven to have landed. Untracked sources contribute
their local tips. For `pull` and `sync`, include the source
stacks in the selection, for example with a group selector, to update
them before rebuilding. Before deleting a local source of a fixed-source
integration, git-stack requires proof that its exact tip landed. Pass
`--prs` to check for that proof in a squash-merged PR. Pull and sync
also fetch and fast-forward the configured root when possible.
`push` refreshes the integration from local source tips and restacks the
selected work on it. It publishes the integration and work in the same
atomic push with leases. `sync` also publishes the integration atomically
with eligible selected work. The first publication sets the integration's
upstream.
When the root is unchanged and each source only adds commits to its linear
history, refresh can cherry-pick the new commits if the sources touch
separate top-level paths and Git does not require merge signature checks. Other changes rebuild the integration from the source tips. A successful build keeps a
detached worktree under Git's directory for reuse. To release it, run
`git stack integrate --abort <name>`.
If sync also deletes merged remote branches, those deletions wait for the
same push. If the push fails, sync reports the remote branches it kept.
Rerun sync with the same integration and any surviving child stacks selected
to retry those deletions with the original leases. Sync updates their work
and PR bases before removing the old remote branches. When retrying a group
sync limited by `--remote`, use the same remote to resume its integration
publication.
Sync keeps the remote integration and its work at their existing tips
if selected work cannot be restacked, for example if another worktree has
it checked out.
`clean --delete remote` preserves the configured integration branches and
their configured roots on the remote.
Use `git stack push --prs` to publish both the integration and the work,
then open or retarget the work PRs. To review the rebase before publishing,
run `git stack restack <name>` first. Standalone `git stack prs` requires
the integration to be on the remote already.

A source drops out of the generated history when its tip is already on the
configured root or when a merged GitHub PR proves that exact tip landed
there. Unchanged tips can reuse a recent GitHub check for up to five minutes.
For integrations with a fixed list of sources, a deleted source requires proof for its last included tip and is checked
again if that tip has no recorded proof. If there's no proof, replace the source list with `git stack integrate
<name> <source>...`. When all sources land, the integration follows the
configured root. To promote the work, switch to the bottom work branch,
run `git stack restack --onto main`, then `git stack push --prs` to update open
PRs. Once no stack or PR uses the integration, delete its local and remote
branches with Git.
`git stack rename` updates the names of local sources and configured roots
in integration metadata.

If the integration tip was edited directly, refresh reports the extra
commits. To discard those commits, run `git stack restack <name> --force`
with the integration named explicitly. Move an integration out of any other
worktree before refreshing it.

If a merge or cherry-pick conflicts, git-stack aborts the build and keeps
the previous integration tip. An existing integration retains its detached
worktree when the failed step aborts cleanly. Restack the conflicting source onto the
branch it depends on, resolve the conflict in that source, and rerun the
original command. Use `git stack integrate --abort <name>` to discard a build
interrupted for another reason. Release the cached worktree before deleting
the integration branch.
Sync records a selected source's tip and stack before removing the merged
branch. Rerun the original command with the same selectors.
If a group sync or pull removes the group's work on an integration without
publishing the integration (a pull, or a sync that stops first), the group
keeps selecting it until a sync publishes it. Sync keeps the
surviving work selected and can reuse recorded squash-merge proof without
GitHub, including when the source branch still exists locally.

### `git stack import [<branch>...] [--pr <number|url>]... [--author <login>] [--remote <name>] [-n | --include-shared]`

Track open pull requests on GitHub, drafts included, as stacks: each pull
request's branch on the branch it merges into. They're your own, or with
`--author`, another GitHub user's. `autocreate` is another name for it.

**When would I use it?** When you have pull requests open but git-stack doesn't
know about their branches yet: in a fresh clone, on another machine, or for
pull requests you opened before you started using git-stack. Or to build on a
coworker's stack.

```sh
git stack import -n             # see what it would do
git stack import
# main
# └─ add-api    https://github.com/acme/widgets/pull/12
#    └─ use-api https://github.com/acme/widgets/pull/13

git stack import -n --author alice        # alice's stacks
git stack import --include-shared --author alice search # the one with her search branch
git stack import --include-shared --pr 31               # the one with pull request #31, whoever's
git stack import --include-shared --pr https://github.com/acme/widgets/pull/31
```

- It ends by showing the stacks it tracked, as `info` does, with the links of
  the pull requests whose branches it just tracked in green.
- Branches, and pull requests by `--pr` with their number or URL, narrow it to
  the stack trees they're in: everything stacked on the bottom pull request of
  each, wherever in it the one you named is. Naming someone else's pull
  request looks up their pull requests too; with only `--pr`, yours aren't.
- It only looks at the open pull requests of the people it imports, from
  branches in the repository: GitHub finds them with a search by author, so
  other people's are never fetched, however many there are. Pull requests from
  forks don't count. It needs the [GitHub adapter](#github).
- `--include-shared` imports other people's pull requests and branches without a
  pull request that contain another person's commits. `-f` and `--force` remain
  aliases. Imported stacks with other contributors are marked shared and require
  `--allow-shared` for `sync`, `push`, and `restack`.
- `-n`/`--dry-run` previews what `--include-shared` would import. It fetches and
  shows which branches need the flag. Choose either preview or import.
- A pull request without a local branch gets one, created from its remote
  branch, with that as its upstream. A local branch without an upstream gets
  its remote branch as its upstream.
- Already tracked branches keep their parent and base; import also classifies
  their ownership unless it was explicitly set. If one is tracked on a
  different parent than its pull request merges into, it says so; run
  `git stack track <parent> <branch>` if GitHub is right.
- If a pull request merges into a branch you don't have locally and that has no
  pull request (or none it looked up), that branch is created from its remote
  branch. If merged pull requests targeted it, it is a shared root and isn't
  tracked in a stack. Otherwise it is tracked on the branch it's built on: of the remote's
  branches it contains that the default branch doesn't, the closest, or else
  the default branch. If it's unclear which branch that is, the pull request
  is skipped, along with the pull requests built on it; `git switch` to that
  branch and rerun to track them on it. A branch built on an old version of
  its parent (one rewritten since) looks built on what's below the parent; fix
  it with `git stack track <parent> <branch>`.
- Each branch's base is found as for `git stack track`, against where the
  untracked branches they go on (e.g. `main`) are once fast-forwarded to their
  upstreams, as `sync` does. It fast-forwards only those of the branches it
  creates or tracks, and none in a dry run. If such a branch can't be
  fast-forwarded (it's checked out in another worktree, or has diverged), a
  branch built on upstream commits it lacks is skipped, saying what to do
  first, rather than tracked with those commits counted as its own. If a
  parent's commits were rewritten after its child was built on them (e.g. the
  parent was rebased and force-pushed from another machine), the child's base
  can come out too old, and its next restack replays the parent's old commits;
  set it with `git stack track <parent> <branch> --base <sha>`.

### `git stack untrack [<branch|glob>...] [-d [local|remote|both]] [--allow-shared] [--no-verify] [--override] [--force] [--prs]`

Stop tracking branches (default: the current one). By default, their local and
remote refs are kept.

**When would I use it?** When you want git-stack to stop managing a branch but
keep it around: a long-lived branch you don't want `sync` to rebase, or a pull
request you abandoned but might come back to. You don't need it for merged
branches, since `sync` and `clean` untrack those for you.

```sh
git stack untrack experiment
git stack untrack old-poc old-poc-2
git stack untrack 'spike-*'             # every tracked spike-* branch
git stack untrack experiment -d
git stack untrack --delete both experiment
```

- Branches stacked on it stay on it, so it becomes the root of their stack,
  like `main`, and `sync` and `clean` fast-forward it to its upstream. To move
  them elsewhere, switch to each and run `git stack restack --onto <parent>`.
- To stop tracking a branch that was merged, use `sync` or `clean`, which also
  move its children down.
- Nothing is untracked unless every selected branch is tracked.
- `-d` / `--delete` deletes the selected local branches, their remote branches,
  or both, even when they haven't merged. A bare `-d` or `--delete` means
  `local`. Put branch names before the bare option, or after `--` as in
  `git stack untrack -d -- experiment`. Local deletion requires selecting any
  tracked children too. Deleting the current branch requires a clean working
  tree and switches to the nearest surviving parent available in this worktree,
  or detaches at the deleted branch's tip.
- Remote deletion uses the branch's same-named configured upstream and a lease
  based on the local remote-tracking tip. Default branches and stack or
  integration roots are protected. If the push fails, the branch stays tracked.
- Use `--allow-shared` to delete a branch in a shared stack, `--no-verify` to skip
  the pre-push hook, or `--override` to override [PR protection](#protecting-open-pull-requests).
  `--prs` also enables GitHub landing evidence for local deletion of a fixed
  integration source.

### `git stack rename [<old>] <new>`

Rename a branch (default: the current one) and keep the branches stacked on it
on it.

**When would I use it?** When you want to rename a branch in a stack. A plain
`git branch -m` leaves the branches stacked on it pointing at the old name, so
they'd show up with a missing parent.

```sh
git stack rename api-v2                 # rename the current branch
git stack rename add-api api-v2
```

- Like `create`, refuses a new name a remote already has a branch of.
- Its remote branch isn't renamed, and its pull request stays with the old
  name. The renamed branch's upstream is unset, so the next `git stack push`
  pushes it under the new name, and you have to open its pull request again.
  Delete the old remote branch yourself (`git push origin :add-api`) if you
  no longer want it.

### `git stack info [<branch|glob>...] [-g [<group>]] [-a] [--json] [-p] [-l]`

Show the current stack (or the ones named, see [Groups](#groups)) as a tree,
with its root (e.g. `main`) on top and the branches built on it below.
Each level of indentation uses three columns.
Use `--all` (or `-a`) to show every tracked stack, including in JSON output.
It cannot be combined with branch or group selectors. Without selectors,
`info` shows every stack from an ordinary untracked branch such as `main`.
From a tracked branch or an integration root, it shows the current stack.
`-g` without a name also selects the current stack and its group, and can be
combined with other selectors. Put it after positional branches, since the
following word is read as a group name. `ownership` also accepts `-g` without
a name.

**When would I use it?** When you want to see your stacks and what needs doing:
which branches depend on which, which need a restack, and which were merged.
It's a good first step before `restack`, `sync` or `push`.
`info` checks local history by default. Add `--prs` (or `-p`) to look up pull request
links and merge status with the [GitHub adapter](#github).

```sh
git stack info --prs --line-counts
# main
# └─ add-api *                  +42/-7  https://github.com/acme/widgets/pull/12
#    ├─ use-api (needs restack) +18/-3  https://github.com/acme/widgets/pull/13
#    └─ docs (merged)            +9/-2  https://github.com/acme/widgets/pull/14
```

- `*` marks the current branch.
- With `--line-counts` (or `-l`), `+N/-N` counts text lines added and deleted between the branch's recorded
  base and its committed tip. The slashes align across branches. The counts
  exclude binary diffs and changes to existing submodules. For detected file
  renames, only edits within the file count.
  When a file changes type to or from a submodule, Git may count the gitlink as one line.
  Roots and branches without a usable recorded base have no counts.
- To draw each stack upside down, with its root at the bottom (as
  `git log --graph` and other stacking tools do), run
  `git config --global stack.orientation root-at-bottom`. The default is
  `root-at-top`.

  ```
     ┌─ docs (merged)            +9/-2
     ├─ use-api (needs restack) +18/-3
  ┌─ add-api *                  +42/-7
  main
  ```
- `(needs restack)`: it's missing its parent's latest commits (or, for a
  branch on `main`, it conflicts with `main`). Run `git stack sync` or
  `git stack restack`. With color on, the branch is yellow and marked `!`
  instead; the marker makes its status visible without relying on color.
- `(stale recorded base)`: the recorded base includes trunk merges in the branch's
  replay range. Run `git stack restack` to see the suggested repair command.
- `(merged)`: its changes landed in its parent. `sync` and `clean` use their own
  [merge check](#when-does-sync-consider-a-branch-merged) before untracking a
  branch, including its PR status when using the GitHub adapter.
- `(merged, with new commits)`: it was merged, but its remote branch got
  commits after the merge. `sync` skips it, and the branches stacked on it,
  until you sort it out.
- `(merged, then reverted)`: it was merged, then its parent reverted some or
  all of its changes. `sync`, `clean`, `restack`, `push` and `prs` leave it,
  and the branches stacked on it, alone (see
  [A merged branch was reverted](#a-merged-branch-was-reverted)).
- `(parent <name> missing)`: its parent branch was deleted outside
  git-stack. If the parent was merged, `sync` and `clean` usually move it (see
  `sync`); otherwise they say the `git stack track <parent> <branch> --base
  <sha>` that moves it onto the branch the parent was merged into.
- `group <name>`: the stacks below it are in the group `<name>` (see
  [Groups](#groups)).
- With `--prs` and the GitHub adapter, each branch's pull request (open or
  merged) is linked in a column at the end of its line: blue if it's open,
  grey if it's a draft, and magenta if it was merged. Rows with links
  determine the column position. On a narrow terminal, each link sits directly
  below its branch name at the same indent. If the URL is too wide for that
  line, the tree shows the pull request number instead.
- On a terminal, `info` and commands that show stacks use these colors:
  yellow branches marked `!` need restacking; the current branch is bold and
  green unless it needs restacking; cyan notes mark merged branches, yellow
  notes need attention, and red notes mark a missing parent or stale base. Pull request links
  are blue for open, grey for draft, magenta for merged, and green when just
  opened or imported. The `*`, `!`, and status text identify branch states
  without relying on color. When color is off, `(needs restack)` replaces `!`.
  Like git, it follows `color.stack` (or `color.ui`): set it to `never` to turn
  colors off, or `always` to keep them when piping. `NO_COLOR` also turns them off.
- `info` doesn't fetch, and compares each branch with its local parent, so a
  merge on the remote only shows up once the local parent has it. `git fetch`
  alone isn't enough, since it doesn't update `main`; run `git stack clean`
  first, which fetches and fast-forwards `main` (and stops tracking merged
  branches, but doesn't restack anything).
- `--json` prints the same information for scripts: a list with an object for
  each branch, each stack's root first, parent before child. `parent` and
  `status` are `null` for a root, and `status` is one of `up-to-date`,
  `needs-restack`, `stale-base`, `merged`, `merged-with-new-commits`, `reverted` or
  `parent-missing`.
  `group` is the group name on the bottom branch of each grouped stack, or `null`.
  `integration_sources` lists each configured source name and whether its
  included tip landed on the root, or is `null` for other branches.
  `integration_needs_restack` says whether the integration needs refreshing.
  `additions` and `deletions` are the branch's line counts, or `null` when
  `--line-counts` was omitted or the counts are unavailable.
  `pr` is the branch's pull request's `number`, `url` and `state` (`open`,
  `draft` or `merged`) when requested with `--prs`. It is `null` for roots and
  when no pull request information is available.

  ```sh
  git stack info --json --prs
  # [
  #   {
  #     "name": "main",
  #     "parent": null,
  #     "status": null,
  #     "current": false,
  #     "pr": null
  #   },
  #   {
  #     "name": "add-api",
  #     "parent": "main",
  #     "status": "up-to-date",
  #     "current": true,
  #     "pr": {
  #       "number": 12,
  #       "url": "https://github.com/acme/widgets/pull/12",
  #       "state": "open"
  #     }
  #   },
  #   ...
  # ]
  ```

- For a shell prompt or an editor, the [scripting commands](#scripting)
  below are quicker: each starts two Git processes, however long the stack.

### `git stack next`

Switch to the branch stacked on the current one.

**When would I use it?** To move to the next PR in the stack, e.g. from PR 1
to PR 2 after committing to PR 1, without remembering the branch's name.

```sh
git switch main
git stack next                  # to add-api
git stack next                  # to use-api
```

- If several branches are stacked on the current one, it lists them and
  leaves you where you are; pick one with `git switch`.
- Works from a stack's root (e.g. `main`), as long as only one branch is
  stacked on it.

### `git stack prev`

Switch to the branch the current one is stacked on.

**When would I use it?** To move to the previous PR in the stack, e.g. back to
PR 1 to address review feedback while you're working on PR 2.

```sh
git stack prev                  # from use-api to add-api
git stack prev                  # to main
```

- From the bottom of a stack, it switches to the stack's root (e.g. `main`).

### `git stack ownership [show|owned|shared] [<branch|glob>...] [-g [<group>]]`

Show the ownership of the current stack, or mark it or the named stacks as
owned or shared. With multiple stacks, `show` reports shared if any is shared.
A shared stack
is protected against `restack`, `sync`, `push`, `unrevert --stack`, and
`clean --delete` unless the command includes `--allow-shared`. The override
is explicit on every invocation; it does not
change ownership. Newly created branches inherit shared ownership from their
parent, and ownership follows branches when stacks split.

Import marks a stack shared when its imported commits include another author's
email, have no commits by your configured Git author, or its pull requests
include another GitHub author. Unknown identity is treated as shared. An
interrupted import leaves newly tracked branches shared; inspect and set their
ownership if import fails. An
explicit `ownership owned` or `ownership shared` choice can change the default.
Existing stacks default to owned. Ownership is local to this clone, not a
permission or a substitute for coordinating with contributors.

### `git stack restack [<branch|glob>...] [-g [<group>]] [--onto <parent>] [-l] [--prs] [--allow-shared] [--force]`

Rebase every branch in the current stack (or the ones named, see
[Groups](#groups)) onto its parent, bottom-up, except
that a branch on the stack's root (e.g. `main`) only moves if it conflicts
with the root's latest commit. With one exact tracked branch name and no
`--group`, restack starts at that branch, using its recorded parent, and
continues through its descendants.

**When would I use it?** After you commit to a branch that has other branches
stacked on it, e.g. to address review feedback on PR 1, so the branches above
it include the change. By default it uses local Git history. Add `--prs`
to also check GitHub merge evidence for the selected stacks and any
integration sources needed to restack them. This can recognize a squash
merge whose changes differ from the PR. Restack never fetches or pushes.
With `--onto`, when a branch should be stacked somewhere else, e.g. PR 2 turns out
not to need PR 1. With `--latest`, when you want the stack on
the latest `main` anyway, e.g. because the repository requires pull requests
to be up to date before they're merged.

```sh
git stack restack
git stack restack pr2                   # start at pr2, using its recorded parent
git stack restack --onto main           # move the current branch onto main, then restack
git stack restack pr2 --onto main       # move pr2 onto main, from wherever you are
git stack restack --latest              # also move the stack onto main's latest commit
```

- Only the branches' own commits are replayed (from their recorded base), so a
  parent that was squash-merged doesn't cause conflicts. See
  [How it works](#how-it-works).
- Restack and sync recreate clean two-parent merges with `git rebase --rebase-merges`.
  Each merge parent must descend from the recorded base or already be in the new
  base's history. Restack manually if a merge required conflict resolution, contains
  edits made during the merge, has more than two parents, or includes side history
  outside those bounds.
- `--onto` retargets one branch, onto another local branch: the one branch
  you name, or the current branch if you name none. It can't be combined with
  `--group` or several branches. The branches stacked on it come along, and you
  stay on the branch you were on.
- `-l`/`--latest` moves the branches on the stack's root onto its latest commit
  even if they don't conflict with it (and the rest of the stack with them).
- Merged branches are skipped and their children restacked onto their parent;
  `sync` or `clean` removes them from the stack.
- Doesn't fetch or push. Needs a clean worktree, and refuses to run outside a
  stack.
- If a rebase stops on a conflict, see [Conflicts](#conflicts).
- A branch checked out in another worktree is skipped, with a warning; see
  [Branches checked out in other worktrees](#branches-checked-out-in-other-worktrees).

### `git stack sync [<branch|glob>...] [-g [<group>]] [--remote <name>] [-d local|remote|both] [-l] [--force] [--no-verify] [--ignore-revert <branch>] [--allow-shared] [--pull-tracked-upstream] [--rewritten-upstream] [--prs] [--all-prs] [--override] [--rebuild-pr-stack] [--close-blocking-drafts] [-n]`

Bring the current stack (or the ones named, see [Groups](#groups)) up to date
with the remote:

1. Fetch with `--prune`.
2. Fast-forward the stack's root (e.g. `main`) to its upstream.
3. Go through the stack's branches, each before the branches stacked on it:
   - stop tracking a merged one, moving its children onto its parent;
   - restack the rest, like `restack` does: a branch on the root only moves
     if it conflicts with the root's new commits, or with `-l`/`--latest`;
   - and pull in commits others pushed to it (see
     [Pulling commits others pushed](#pulling-commits-others-pushed)).
4. Push the branches that differ from the remote branch they already have,
   like `push` does.

Use `git stack sync -n` (or `--dry-run`) to preview fetched ref changes and predictable
trunk fast-forwards. The preview contacts
the Git remotes and can download objects. It leaves refs, FETCH_HEAD, the checkout, and
GitHub unchanged. Add `--prs` to also show the GitHub repository's default branch. With `--prs`, sync also opens draft pull requests for the branches it pushes, from the bottom of the stack through the current branch (or each one named), as `git stack prs` does; `--all-prs` opens them for every branch.
Trunk predictions use Git 2.41's fetch report and currently require a locally known upstream ref.

Pass `--no-verify` to skip the local pre-push hook.

**When would I use it?** Your everyday command for catching up: after a pull
request in the stack was merged, when `main` changed in a way that conflicts
with your stack, or when someone else pushed to one of your branches. It
pushes at the end, so there's nothing to follow it with. To catch up locally
without touching the remote, use `restack` or `pull`.

```sh
git stack sync --prs
git stack sync --prs -d local # also delete merged branches locally
git stack sync --prs -d both  # ...and their remote branches
```

- Only the current stack is synced; to untrack merged branches in every stack,
  use `clean`. If its branches track multiple remotes, sync refuses before
  changing anything; use `--remote <name>` to sync only that remote's branches.
  Without `--remote`, it fetches only the remotes its branches and their roots
  track. It refuses to untrack a merged branch if that would reparent a child
  outside the selected remote.
- After tracking a branch with `--base`, `sync` refuses to pull unseen commits
  that were already on its upstream at that point: they could be old copies of
  rewritten commits. Inspect them, then use `--pull-tracked-upstream` if you
  want them, or `git stack push --prs --force` if they are obsolete and should be
  replaced. The usual force-push lease still applies.
- It ends by showing the stacks it synced, as `info` does. Add `--prs` to
  include pull request details.
- Merged branches are kept unless `-d`/`--delete` says to delete their local
  branches, their remote branches, or both. A branch is untracked by the first
  `sync` or `clean` that sees it merged, so pass `-d` on that run if you want
  it deleted. Deleting a remote branch is leased to the fetched tip, so it
  fails rather than deleting commits pushed since. Stack roots and the
  remote's default branch (as the remote reports it) are never deleted as a
  branch's upstream, and nothing is deleted if the remote can't say what its
  default branch is. A branch is only deleted if something besides its parent
  having the same changes (which could be someone else's) shows it was
  merged: its commits are in the parent, its remote branch was deleted, or
  (with the GitHub adapter) its pull request was merged. Otherwise it's
  untracked and left for you to delete.
  Deleting the branch you're
  on switches to its first child, or to its parent if it has none.
- Only branches that already have a configured remote upstream are pushed,
  including when its name differs. A branch that was never pushed isn't,
  and no pull requests are opened: use `git stack push` and `git stack prs`
  for those. The usual upstream checks apply to work branches, including with
  `--force`. Integrations with unexpected remote commits require `--force` to
  replace them. As with `push`, the branches are pushed in one atomic push.
  Pushing to a stack root's
  remote branch requires `--force`. Sync shares push's default-branch guard,
  including its per-remote cache, pins, and opt-out. When discovery is needed,
  sync can reuse the PR lookup for direct github.com HTTPS destinations.
  Otherwise it asks the remote for its HEAD. With the guard enabled, sync
  refuses if it cannot determine the default unless you pass `--force`.
- Nothing is pushed if a restack or pull stops on a conflict; rerun `sync`
  once it's resolved.
- A branch whose remote branch was deleted without being merged (e.g. a
  closed pull request) is kept, with a warning, rather than dropping its
  commits.
- A merged branch whose remote branch got new commits after the merge is
  skipped with a warning, along with the branches stacked on it, since
  restacking it would replay its merged commits.
- A merged branch its parent has since reverted is skipped with a warning too,
  along with the branches stacked on it, which gives the `unrevert` command
  that brings it back (see
  [A merged branch was reverted](#a-merged-branch-was-reverted)).
  `--ignore-revert <branch>` (which can be given more than once) says that
  wasn't really a revert: the branch counts as merged, and is untracked as
  usual. The branch has to be in the stacks being synced;
  `clean --ignore-revert` works from anywhere, and doesn't restack or push.
- A branch on a stack's root that was deleted outside git-stack, locally and
  on the remote (as `gh pr merge --delete-branch` deletes a merged branch), is
  moved onto the branch its pull request merges into now, if the deleted
  branch's pull request into it was merged and it's a local branch (or a
  local branch tracks it): GitHub retargets the pull requests on a merged
  branch when it's deleted. It keeps its base, so only its own commits are
  restacked. `clean` does this too.
- A branch with broken metadata (e.g. its parent was deleted by hand, and
  there's no pull request to say where it belongs) is skipped with a warning,
  along with everything stacked on it; the rest of the stack is still synced.
  For a deleted parent, the warning gives the `git stack track` that moves it
  onto the branch its parent was merged into.
- The root isn't fast-forwarded if it has diverged from its upstream; `sync`
  warns instead.
- Branches checked out in another worktree are left alone, with a warning;
  see [Branches checked out in other worktrees](#branches-checked-out-in-other-worktrees).
  `sync` pushes the rest, then fails, listing the branches it couldn't push
  for that reason.
- Needs a clean worktree, and refuses to run outside a stack.

### `git stack pull [<branch|glob>...] [-g [<group>]] [--remote <name>] [-d local] [-l] [--ignore-revert <branch>] [--allow-shared] [--pull-tracked-upstream] [--rewritten-upstream] [--prs]`

Fetch and update the selected stacks locally. It can
fast-forward local roots, untrack merged branches, and restack or pull into
local branches; `-d local` also deletes merged local branches, and `-l`/`--latest` works as for `sync`. It does not push or delete remote branches. Add `--prs` to include pull request details in the branch listing. Unseen upstream
merge commits are taken as-is when the upstream can fast-forward the branch
on its recorded parent history. A diverged upstream with unseen merges needs
manual integration.
For stacks whose branches track different remotes, select one with `--remote`.
When the upstream has unseen commits and its history was rewritten (or its
previous tip is unknown), `pull` and `sync` refuse to guess whether those
commits are new work or old copies. Inspect the histories, then pass
`--rewritten-upstream` to replay the unseen commits, or use
`git stack push --prs --force` to explicitly replace the remote with local history.

### `git stack clean [--remote <name>] [-n] [-d [local|remote|both]] [--no-verify] [--ignore-revert <branch>] [--allow-shared] [--prs] [--override] [--force]`

Fetch with `--prune`, fast-forward every stack's root, and stop tracking merged
branches in every stack, moving their children onto their parent.

**When would I use it?** For housekeeping across every stack at once, e.g.
after pull requests in several stacks were merged, without having to resolve
conflicts in stacks you're not working on right now. For the stack you're
working on, use `sync`.

```sh
git stack clean
git stack clean -d
git stack clean --dry-run -d both
```

- Nothing is restacked, so there are no conflicts. The children are rebased
  the next time you `sync` or `restack` their stack.
- `-d` / `--delete` selects `local`, `remote`, or `both` as in `sync`. A bare
  `-d` or `--delete` means `local`. `--no-verify` and `--ignore-revert` work as
  for `sync`.
- `-n` / `--dry-run` lists planned untracks and deletions, and any local
  trunks that can fast-forward to their recorded upstreams. The preview uses
  current local and remote-tracking refs, including those predicted trunk
  tips. A fresh fetch can change what a real cleanup does.
- Independent eligible remote deletions on the same remote can share a
  non-atomic push. Git runs the pre-push hook once for that push. A rejected
  remote deletion leaves its local branch tracked. If a local branch or its
  parent moves during the push, `clean` reports the change and leaves that
  branch alone locally.
- It ends by showing every stack, as `info` does. Add `--prs` to include
  pull request details.
- Runs from any branch, even one that isn't in a stack. Uncommitted changes
  are fine, unless you're on a stack's root, which `clean` fast-forwards, or,
  with `-d local` or `-d both`, on a tracked branch, which it could delete.

#### Protecting open pull requests

When using the GitHub adapter, `push`, `sync`, and remote deletions by `clean`
or `untrack` check PRs before updating or deleting their head or base branches.
The error identifies any protected PRs. `--override` authorizes protected PR
updates on `push`, `sync`, and `prs`, and remote deletions affecting protected
PRs on `clean` and `untrack`.
For `push` and `sync`, a PR requires `--override` when it is queued or
GitHub reports it is ready to merge. You can publish updates to an unqueued PR
while it has conflicts, failing checks, or still needs review, even with earlier
approvals. Standalone `prs` and remote deletions also protect individual
approvals. Git leases protect against concurrent branch updates.

`--force` retains its previous behavior for scripts. On `clean` and `untrack`
it grants PR consent. On `prs` (and on `push` and `sync` with `--prs`) it also
authorizes a stack rebuild and eligible draft closures. On `push` and `sync`
it additionally relaxes the remote publication checks described by those commands.

The checks cover pushes and deletions of PR base and head branches, as well as
PR edits made by git-stack, including changes to GitHub stack membership. Review
the affected branches and PRs before publishing a stack. A remote PR's status
can change between a check and the update.

### `git stack push [<branch|glob>...] [-g [<group>]] [-n] [--remote <name>] [--override] [--force] [--no-verify] [--prs] [--all-prs] [--rebuild-pr-stack] [--close-blocking-drafts] [--allow-shared]`

Force-push (with lease) every branch in the current stack (or the ones named,
see [Groups](#groups)), and set each one's upstream.

With `--prs` it then opens draft pull requests for the branches from the bottom
of the stack through the current branch (or through each one named), as
`git stack prs` does; `--all-prs` opens them for every branch.

Use `git stack push -n` (or `--dry-run`) to list the remote branches Git would
create, advance, or force-update for an ordinary stack. It contacts the push
destination and checks leases. Checking GitHub merge evidence may download
missing PR objects. The preview skips local hooks, remote writes, upstream
configuration, and pull request updates. Integration builds, GitHub PR
protection, and server-side push checks are outside this preview.

For real pushes and sync, git-stack protects the remote default branch by default.
It caches the discovered defaults in this repository's Git config and looks
them up again when the fetch or push URLs change. If a server changes its default
branch at the same URL, clear the cached answer with
`git config --local --unset remote.origin.stackDefaultBranchCache`.

To pin the branch name yourself, run
`git config --local remote.origin.stackDefaultBranch main`. Use `git config --add`
for each additional default if the remote pushes to multiple repositories.
The pin is an explicit override, so update it if the destination or its default changes.
To rely on the server's default-branch protections for updates, run
`git config --local stack.protectDefaultBranch false`. Stack root protection and
remote-deletion checks still apply. Push previews skip default-branch discovery.

**When would I use it?** Whenever the remote should match your local branches:
after committing, after a `restack`, and for a branch `sync` doesn't push
because it was never pushed. Use it instead of `git push`, since restacking
rewrites the branches' history. It also keeps pull
requests pointed at the right base, and records what it pushed, so `sync` won't
pull the old copies of your rebased commits back in.

```sh
git stack push --prs
git stack push --prs use-api          # push use-api's stack from anywhere
git stack push --prs 'search-*'       # the stacks of every search-* branch
git stack push --override            # allow updates to protected pull requests
git stack push --prs --force          # drop commits on the remote you didn't pull
git stack push --prs --no-verify # skip the local pre-push hook
git stack push --prs            # then open pull requests, as `git stack prs` does
```

- For selected work on an integration, `push` needs a clean worktree. It
  rebuilds the integration from local tips, restacks the selected work, and
  publishes both together. Source branches are pushed when they belong to
  the selected stacks. `--prs` opens pull requests for the work branches.
- Each branch is pushed to its configured upstream, or to a new branch of the
  same name if it has no upstream. Pushing to a stack root's remote branch
  requires `--force`. The default-branch guard also requires `--force` for
  pushes to protected defaults when enabled.
  A branch whose upstream config names the remote but no branch on it (which
  git ignores) is refused, even with `--force`, rather than pushed to the
  remote branch of the same name.
- A stack tracking multiple remotes is refused; use `--remote <name>` to select
  one remote and branches without an upstream, in one atomic push. Without
  `--remote`, branches without an upstream go to the remote the stack's other
  branches track, or else the one its root tracks, or else `origin`.
- If a pull request's parent tracks another remote, git-stack refuses to
  retarget it instead of guessing its base on the selected remote.
- It ends by showing the stacks it pushed, as `info` does. Add `--prs` to
  include pull request details in that listing.
- Refuses, even with `--force`, if that remote branch exists but isn't the
  branch's upstream, since it's probably someone else's branch that happens to
  have the same name. Rename yours with `git stack rename`, or, if the remote
  branch is yours (say you pushed it with a plain `git push`), set it as the
  upstream with `git branch --set-upstream-to`.
- Merged branches are skipped.
- `--override` authorizes updates to [protected PRs](#protecting-open-pull-requests).
  Remote history and destination checks still apply.
- Refuses if a remote branch has commits the local one doesn't, so you don't
  overwrite a collaborator's work: run `git stack sync` to pull them in first,
  or pass `--force` to drop them. Either way, each lease is pinned to the
  remote-tracking ref that was checked, so if someone pushes after your last
  fetch, the push fails instead of overwriting their work.
- Default-branch protection can reuse GitHub's response for a single
  direct HTTPS remote on github.com. Otherwise, ssh remotes included, push
  checks the live HEAD of the fetch remote and any separate destinations.
  Independent destination probes can run concurrently.
- A remote branch whose commits were rebased there, e.g. by GitHub's
  "Rebase stack" button, isn't pushed over: the local branch is moved to it
  instead, as `sync` does (see
  [Rebased on the remote](#rebased-on-the-remote)). `--force` pushes over it.
- One `git push` covers all selected branches. Git checks leases and applies
  the updates atomically at each destination. When a remote has several push
  URLs, a failure at one destination can leave others updated. The error
  lists confirmed ref updates, rejections, up-to-date refs and uncertain
  outcomes by destination. You can inspect the destinations in the order shown
  by `git remote get-url --push --all <remote>`.
- Git-stack leaves any partial updates in place. Where Git confirms what
  changed and the destination can be addressed safely, the error includes a
  manual rollback command that uses the same Git executable as the push.
  Each command applies atomically at one destination.
  The leases require the exact tips Git published or require a deleted ref
  to still be absent. Verify the destination and any affected pull requests
  before running a command.
- If Git’s list of push URLs is ambiguous, the default branch check refuses
  the push.
- Refuses to push a branch whose remote branch was deleted, since that's
  usually a merged pull request `sync` hasn't seen yet. If it wasn't, run
  `git branch --unset-upstream <branch>` to push it again.
- With the [GitHub adapter](#github), points each open pull request at its
  stack parent (e.g. at `main` once the parent PR was merged), and lists the
  branches that have none, which `git stack prs` opens. Where the parent is
  already on the remote, that's done before pushing, so the pull request
  never shows the new parent's commits as its own. Git checks leases and
  runs the pre-push hook after those PR edits. If Git rejects a lease, the
  atomic push leaves all refs at that destination as they were. If the push
  fails after making PR edits, the error lists the GitHub changes and how to
  undo them.
- `--prs` (or `--pr`) then does what
  [`git stack prs`](#git-stack-prs-branchglob--g-group---remote-name--n---override---rebuild-pr-stack---close-blocking-drafts---force) does
  for the stacks it pushed, so it's `git stack push` and `git stack prs` in
  one. Add `--rebuild-pr-stack` with `--prs` to authorize a rebuild.
  Without the GitHub adapter, it still pushes and shows the stacks,
  but then fails, saying it didn't open or update any pull requests.

### `git stack group add <name> [<branch|glob>...] [-g [<group>]] [--move]`

Put stacks (default: the current one) in group `<name>`, so you can select
them all at once (see [Groups](#groups)). `git stack group remove` takes stacks out of
their groups (`git stack ungroup` for short), and
`git stack group rename [<old>] <new>` renames a group (default: the current
stack's).

**When would I use it?** When you work on several stacks together, e.g. a
feature split across stacks that don't depend on each other, or to rename a
group `sync` made after a merge.

```sh
git stack group add search 'search-*'   # the stacks of every search-* branch
git stack sync --prs -g search                # from anywhere
git stack group rename search find      # or, from one of its stacks, `group rename find`
git stack ungroup search-ui             # take search-ui's stack back out
```

- The arguments name stacks as for `sync` (branches, globs, and groups with
  `-g`), and each stack goes in by its bottom branch, the one on its root.
- A stack can only be in one group. If any of them is in another group
  already, `add` refuses, listing them, since a glob can easily match a stack
  you didn't mean to take out of its group. `--move` moves them out of it.
- A group name can't be empty or have spaces in it. It can be the same as a
  branch's name, since groups are only ever named with `-g`.
- `rename` refuses a name another group has, so two groups aren't merged by
  mistake. To merge them, run `git stack group add --move <name> -g <other group>`.
- `info` shows a group once it has two or more stacks.

### `git stack prs [<branch|glob>...] [-g [<group>]] [--all] [--remote <name>] [-n] [--override] [--rebuild-pr-stack] [--close-blocking-drafts] [--force]`

Open a draft pull request on GitHub for each branch that has none, into its
stack parent, from the bottom of the stack **through the current branch**, or
through each branch you name (see [Groups](#groups)): a branch's pull request
never waits on a parent's that was never opened, and the branches above are
left for later (the output says `not selected`). `--all` opens them for every
branch of the stack, and `-g` for every branch of the group's stacks. Drafts
open bottom-up within the configured depth limit, stopping early where a path
reaches it. Pull requests that already exist, above the selection too, are
kept up to date.

**When would I use it?** After pushing a new stack, or new branches in one,
to open their pull requests with the right bases. `git stack push --prs`
pushes and opens them in one go.

```sh
git stack push --prs
git stack prs -n                # see what it would open
git stack prs
# main
# └─ add-api *      https://github.com/acme/widgets/pull/12
#    └─ use-api     https://github.com/acme/widgets/pull/13
```

Use Git config to limit how many open pull requests a path through a stack can
have. Drafts count toward the limit.

```sh
git config --local stack.maxPrDepth 9
```

`prs`, `push --prs`, and `sync --prs` (which take the same selection; they
spell `--all` as `--all-prs`) open drafts from the bottom up,
deferring any that would exceed the limit. Each parallel stack in a group
has its own allowance. Existing open PRs count toward the limit, and existing
PRs are kept. As PRs merge, rerun the command to open more. Set the limit to
`0` to open no drafts, or unset it for unlimited depth. `push --prs` still
publishes all selected branches. Use `prs --dry-run` to see which drafts the
limit would defer. A setting that isn't a whole number of plain digits is
ignored, as if unset.

- It ends by showing the stacks, as `info` does, with the links of the pull
  requests it just opened in green.

- Each pull request's title is its branch's oldest commit's subject, and its
  body the repository's pull request template, `pull_request_template.md`
  (in any case) in `.github/`, the repository's root or `docs/`, as on the
  remote's default branch. Templates in a `PULL_REQUEST_TEMPLATE/` directory
  aren't used, as GitHub only uses them when asked for by name.
- Branches that already have a pull request (open or merged), merged branches,
  and branches with no commits of their own are skipped. An open pull request
  that isn't into its branch's stack parent (say it was opened from the link
  GitHub prints on push, which targets `main`) is pointed at it, as `push`
  does.
- Then it adds the stack to the end of each open pull request's description,
  as a tree from the stack's root, with that pull request marked, and keeps
  it up to date each time it runs, showing each open one on what it's stacked
  on now. Merged pull requests are left out, except the one each pull request
  on the stack's root was last stacked on (whose branch its base was changed
  from after it merged), marked as merged. That one's description still has
  the stack as it was when it merged, with the one it was stacked on, so the
  links lead back through the earlier pull requests. A stack with only one
  pull request, counting that one, gets none unless it belongs to a group
  with other stacks. For a PR in a group with other stacks, the section shows the full group. Text
  you add outside the stack is kept, but edits to the stack itself are overwritten.
- If the repository has GitHub's
  [stacked pull requests](https://docs.github.com/en/pull-requests/reference/stacked-pull-requests),
  and a stack's open pull requests are a chain, each on the one before, it
  first links them into a stack on GitHub, or adds the new ones to the top
  of the one they're in. GitHub shows its stack on each pull request in it,
  so those in a stack on GitHub that still fits use the native display.
  Git-stack removes any existing generated section from those PRs, including
  when the local stack belongs to a group. PRs outside the native stack
  can still show their local stack or group in the description. GitHub can
  link each of a group's linear stacks separately. A stack on GitHub
  is kept while its open pull requests are still a path through the local
  stack, from its root, each on the one before (e.g. once a branch is
  added beside one in it): new pull requests, each the only one on the one
  before, join its top, and the others keep their descriptions, showing the
  whole stack. Merged pull requests can't
  be taken out of a stack on GitHub, so if some are in one that doesn't match
  (e.g. in another order, or ending with a merged pull request that a new
  one isn't based on), it reports the required rebuild and suggests `--rebuild-pr-stack`,
  which can't relink a stack that branches out. GitHub doesn't change
  the base of a pull request in a stack either. When a stack is reshaped
  (e.g. a branch is put in its middle), `push`, `sync`, and `prs` refuse to
  unstack it to change those bases unless given `--rebuild-pr-stack`.
  On `push` and `sync`, pass it with `--prs`.
  Open PRs outside the selected local stacks can block rebuilding.

  A rebuild can close a blocking PR if it's your own untracked draft from
  the same repository, without approval, a merge queue entry, or open PRs
  targeting its head. The rebuild diagnostic lists the changes and links to
  eligible drafts. Add `--close-blocking-drafts` to `--rebuild-pr-stack` to
  authorize those closures. Git-stack rechecks eligibility before each closure
  and keeps the branches. To preview changes to existing PRs, use
  `git stack prs --dry-run --rebuild-pr-stack --close-blocking-drafts`.
  A rebuild can discover blockers after opening new PRs or publishing branches.

  Run `prs` to link them again, or use `push --prs --rebuild-pr-stack` to do both
  together.
  Only a stack that's a chain is linked again: one that branches out is left
  unlinked, with description sections, since nothing says yet which path
  through it to link.
  `sync` may already have changed local branches before it reaches this check.
  To stop it linking them, run
  `git config stack.githubStacks false`. git-stack links them through
  GitHub's API, with `gh`, so it doesn't need GitHub's own extension for
  stacks, [gh-stack](https://github.com/github/gh-stack)
  (`gh extension install github/gh-stack`).

  Use `git stack prs --rebuild-pr-stack` to unstack the selected pull requests on
  GitHub and create a new stack when the existing stack doesn't match (for a
  stack that's a chain; one that branches out is only unstacked). Merged
  pull requests remain in the old stack. An open pull request outside the
  selected stack blocks unstacking unless it qualifies for closure under
  `--close-blocking-drafts`. A closed PR outside the selection is taken out of
  the stack with the rest, and isn't linked again unless
  it's reopened and a later `prs` links it with its stack. If creating the
  new stack fails, the pull requests remain unstacked; rerun `prs` to retry.
  A stack that matches is never unstacked: new pull requests are added to its
  top, so it keeps its number.
  Add `--dry-run` to see the planned unstack and creation, or additions,
  without changing them.

  ```
  <!-- git-stack -->
  <!-- Kept up to date by `git stack prs`, which overwrites any edits to this section. -->
  ---
  **Stack**
  - `main`
    - #12 (merged)
      - #13 👈
        - #14
  <!-- /git-stack -->
  ```

- Refuses unless every branch in the stack has been pushed with
  `git stack push` and matches its remote branch, so each pull request shows
  what you have locally, as of your last fetch. Also refuses if the stack's
  root (e.g. `main`) isn't on the remote, since the pull requests at the
  bottom of the stack merge into it.
- If opening one fails, it says which it had opened already; rerun it once the
  problem is fixed to open the rest.
- Needs the [GitHub adapter](#github).
- `git stack pr` is an alias.
- `-n`/`--dry-run` shows the stacks with the pull requests it would open, with
  their titles, in place of their links, without opening them.

### `git stack unrevert <name> <revert>... [--from <branch>] [--stack <branch>...] [--remote <name>] [--allow-shared] [--prs]`

Create `<name>` on `--from`, with commits that revert the given reverts, to
bring back the changes of a merged branch they reverted, and move the
branches given with `--stack` onto it.

**When would I use it?** When a pull request was merged and then reverted, and
you want to bring its changes back, e.g. to fix whatever got it reverted and
merge it again, with the pull requests built on it on top. While the reverted
branch is still tracked, `sync`, `clean`, `restack`, `push` and `prs` warn
about it with the command to run; see
[A merged branch was reverted](#a-merged-branch-was-reverted) for when it
isn't.

```sh
git stack unrevert add-api-unrevert 1a2b3c4d5e6f --stack use-api
# created add-api-unrevert on main, reverting 1 revert
# moved use-api onto it
# note: run `git stack push --prs` to open a pull request for add-api-unrevert
```

- `<name>` must be a new branch, and like `create`, it refuses a name a remote
  already has a branch of. It's tracked on `--from`, which defaults to the
  root of the first `--stack` branch's stack (e.g. `main`), or without
  `--stack`, to the remote's default branch.
- The reverts are reverted newest first, whatever order you give them in, so
  one that undid what a later one redid doesn't conflict. Each must be in
  `--from`'s history. The new commits get git's usual messages for reverting
  a revert; amend them as you like.
- Each `--stack` branch moves onto `<name>` with the branches stacked on it,
  keeping its own commits, and is restacked onto it. That changes its pull
  request's base the next time you push. A merged, reverted branch they
  leave with nothing else stacked on it is untracked, but not deleted.
- If a revert stops on a conflict, resolve it, run `git revert --continue`,
  then `git stack restack` to move the `--stack` branches onto `<name>`. They
  were moved before the reverts, so `git revert --abort` instead leaves them
  on `<name>` with none of the reverted changes.
- Works on the local `--from`, without fetching, so run `git stack sync`
  first if the revert only happened on the remote. Needs a clean worktree.

### `git stack install-skills [--claude] [--codex] [--replace] [--json]`

Link git-stack's [Agent Skills](https://agentskills.io) into the directories
your coding agents read skills from, so they know how to use git-stack (for
example, to use `git stack` rather than plain git on a tracked branch).
`git-stack` covers the model, rules and everyday commands. The command
skills are `git-stack-sync`, `git-stack-restack`, `git-stack-pull`, and
`git-stack-push`. The other skills are `git-stack-rearrange`,
`git-stack-troubleshoot`, `git-stack-split`, and `git-stack-integrate`.
Install the skills from any directory.

**When would I use it?** Once after installing git-stack, and again after
moving or reinstalling it, which can leave the links dangling. (`dev.py
install` runs it for a clone.)

```sh
git stack install-skills            # for each agent it finds
git stack install-skills --codex    # for Codex, even if it isn't found
```

- `--claude` installs into `$CLAUDE_CONFIG_DIR/skills` (default
  `~/.claude/skills`), and `--codex` into `~/.agents/skills`. Without either, it
  installs for each agent it finds in use (a `~/.claude` or `~/.codex`
  directory, or `$CLAUDE_CONFIG_DIR` or `$CODEX_HOME` existing). If it finds
  none it says so and changes nothing, which isn't a failure. If two agents'
  skills directories are the same one (one is a link to the other), each skill
  is linked there once.
- Each skill is a link to the one in the installed package, so a git-stack
  upgrade updates the skills too. On Windows, where making a symlink usually
  needs a privilege, it makes a directory junction instead.
- It leaves a link that's already right, and a link to somewhere else (say,
  another clone's skills) unless you pass `--replace`, which replaces it. A
  link whose target is gone is replaced either way. It refuses to replace a
  real file or directory, even with `--replace`, so a skill of your own with
  the same name is safe, and it changes nothing if it refuses any link.

## Scripting

The commands below print one thing per line, for use in scripts, aliases,
shell prompts and editors. On a typical repository each starts two Git
processes, to read the branches and git config, however long the stack is.
They fail with exit status 1 for a branch that isn't in a stack.

They don't change any branch, and they usually only read, so they're safe to
run while another git-stack command is running. The exception, as for every
command, is a restack or pull you finished by hand after a conflict (see
[Conflicts](#conflicts)), whose result the next git-stack command records.
When one of these finds such a result waiting, it takes git-stack's lock to
record it, so it waits for another git-stack command that has the lock to
finish first (see [How it works](#how-it-works)), and starts a few more Git
processes.

Every command can also print JSON; see [JSON output](#json-output).

### `git stack parent [<branch>]`

Print the branch that `<branch>` (default: the current branch) is stacked on.

**When would I use it?** To compare a branch with what it's built on, the way
its pull request does:

```sh
git diff $(git stack parent)...         # what this branch's pull request changes
git log --oneline $(git stack parent)..
```

### `git stack base [<branch>]`

Print the commit `<branch>` (default: the current branch) was last rebased
onto: where its own commits start.

**When would I use it?** To act on just a branch's own commits. Unlike
`git stack parent`, this still works after the parent was squash-merged or
rewritten, since it doesn't depend on the parent's current history:

```sh
git log --oneline $(git stack base)..   # this branch's own commits
git rebase -i $(git stack base)         # reword or reorder them
```

- It's the commit `restack` replays the branch's commits from, so it's only
  out of date while a restack is stopped on a conflict.

### `git stack show-stack [-q] [<branch>]`

Print the branches in `<branch>`'s (default: the current branch's) stack,
bottom first, one per line. The stack's root (e.g. `main`) isn't included.

**When would I use it?** To run something on every branch in a stack, or, with
`-q`, to check whether a branch is in a stack at all:

```sh
for branch in $(git stack show-stack); do
    git switch --quiet "$branch" && make test || break
done

if git stack show-stack -q; then
    echo "in a stack"
fi
```

- `-q`/`--quiet` prints nothing, not even an error: it only exits with status
  0 if the branch is in a stack, and 1 if it isn't.
- As with the other commands, the stack includes branches beside the current
  one, not just those above and below it.

### JSON output

Pass `--json` before or after any command, including nested commands such as
`git stack group --json add my-group`. In place of
its usual output, it prints a JSON object per line
([JSON Lines](https://jsonlines.org)) as it goes: one for each thing that
happens, then one with the result. git's own output, e.g. from fetching or
rebasing, goes to stderr. (`info --json` is older, and prints a single list;
see [`info`](#git-stack-info-branchglob--g-group--a---json---prs).)

```sh
git stack clean -d local --json
# {"type": "fetching", "message": "fetching origin, and pruning its deleted branches", "warning": false, "remote": "origin"}
# {"type": "untracked", "message": "pr1 was merged into main; deleted it (was 0123456789ab) and moved pr2 onto main", "warning": false, "branch": "pr1", "parent": "main", "children": ["pr2"], "deleted_tip": "0123456789abcdef0123456789abcdef01234567"}
# {"type": "result", "stacks": [...], "events": [...]}

git stack parent --json
# {"type": "result", "parent": "main", "events": []}
```

- Each thing that happens has a `type`, the `message` the command would print,
  whether it's a `warning`, and fields that depend on its type. For example,
  `untracked` (a merged branch was untracked) has the merged `branch`, the
  `parent` its `children` were moved onto, and `deleted_tip`, the commit the
  branch pointed at if it was deleted, or `null`. An explicit local deletion by
  `untrack` emits `local-branch-deleted` with the `branch` and its former `tip`.
- The last line's `type` is `result`, with what the command did (see below),
  and `events`: everything that happened again, so a script that only reads
  the last line has all of it. If the command fails, the last line is
  `{"type": "error", "message": ..., "events": [...]}` instead, and it exits
  with status 1. The exception is `push --prs` that pushed, but couldn't open
  pull requests: its last line is still its result, with an `error`, and it
  exits with status 1. Arguments it doesn't understand print no JSON: just
  usage, on stderr, with exit status 2.
- Types and field names don't change, though new ones may be added.

What each command's result has, besides `type` and `events`:

| Command | Result |
| --- | --- |
| `create`, `branch` | `branch`, the `parent` it was created on, and its `group` (or `null`) |
| `track` | `tracked`: each branch's `branch`, `parent` and `base` |
| `import` | `stacks`, and `steps`, one for each pull request: its `branch`, the `parent` it merges into, its `number`, and the `action`: `create`, `track`, `already-tracked`, `parent-differs` or `skip`. `base` is the commit a branch it creates or tracks is built on, `tracked_parent` the parent a `parent-differs` branch is tracked on instead, and `reason` why it skipped one; each is `null` otherwise. `other_authors` has the pull request's author if it isn't you (so it needs `-f`), and is empty otherwise. `without_prs` has the same for the branches without a pull request that the pull requests are built on, without `number` or `tracked_parent`, and `create`, `create-root` or `skip`; their `other_authors` are email addresses, and `parent` is `null` for a root or if it couldn't tell which branch one is built on. `remote` is the remote it imported from |
| `untrack` | `untracked`: each `branch`, and the `children` still stacked on it |
| `rename` | `old`, `new`, the `children` moved onto it, and the `upstream` it no longer tracks (or `null`) |
| `group add` | the `group`, and the `bottoms` of the stacks put in it |
| `group remove`, `ungroup` | `removed`: each stack's `bottom`, and the `group` it was in |
| `group rename` | `old`, `new`, and the `branches` in it |
| `ownership` | `ownership` and the `branches` marked |
| `next`, `prev` | the `branch` it switched to |
| `integrate` | `name` and `tip` (null after abort) |
| `restack` | nothing; what it did is in its events |
| `sync --dry-run` | `plan`, `stop_reason`, and `github_default_branch` (if queried) |
| `sync`, `pull` | `stacks`, and `unpushed`, the branches whose remote branch is out of date because they weren't pushed |
| `clean` | `stacks`: every stack |
| `clean --dry-run` | `plan` summarizes predicted local trunk moves. `actions` lists each merged `branch`, its `parent`, whether to `delete_local`, and the remote branch to `delete_upstream` (or `null`). `stop_reason` explains when removals could not be planned, or is `null` |
| `push` | `stacks`, `pushed`, the branches it pushed, and with `--prs`, `steps`, as for `prs` (`null` without it, or if it couldn't open pull requests). `error` is why it couldn't, when it pushed but failed, or `null` |
| `push --dry-run` | `remote`, `destinations` (number of push destinations checked), and `updates` (changed destination branches with `branch`, `action`, and 1-based `destination`) |
| `prs` | `stacks`, and `steps`, one for each branch: the `branch`, its `parent`, and the `action`: `open`, `exists` (it already has a pull request), `no-commits` (it has no commits of its own), `depth-limit` (deferred by `stack.maxPrDepth`), or `not-selected` (above the branches the command opens pull requests through, with none yet). `title` is an opened pull request's title, and `number` and `url` an opened or existing one's (an existing one has no `url`, and a dry run opens none); each is `null` otherwise |
| `unrevert` | the `branch` it created, the `parent` it created it on, the `reverts` it reverted, newest first, and the `children` it moved onto it |
| `parent`, `base` | the `parent` or `base` |
| `install-skills` | `installed`: each skill's `agent`, `skill`, link `path`, and `action`: `linked`, `replaced` or `unchanged` |
| `show-stack` | `branches`, bottom first (`--quiet` can't be combined with `--json`) |

`stacks` is the stacks the command covered, as `info --json` lists them, with
`additions` and `deletions` set to `null`.

## Conflicts

If a rebase, cherry-pick or revert stops on a conflict, resolve it and run
`git rebase --continue` / `git cherry-pick --continue` /
`git revert --continue` (or `--abort`) as usual,
then rerun the git-stack command to finish the rest of the stack. The new
parent and base (and the pulled upstream commits) are recorded only if the
operation actually completed. To recognize a manually completed restack,
git-stack uses the branch's reflog. If that entry is unavailable, inspect the
branch and re-track it with `git stack track <parent> --base <sha>`.
If a branch's recorded base puts trunk merges in its replay range,
`info` marks it as having a stale recorded base. Restack and sync check for
this before replaying the stack. Verify the suggested fork and use the printed
`git stack track` command to record it before retrying.
For a pull, each upstream commit must be accounted for, even when commits share
an author, date, and subject; a skipped commit is not counted as pulled.

`restack` and `sync` refuse to start with uncommitted changes, but not
with untracked files. If one is in the way of a commit being replayed, git
stops without a conflict and says which file. Move or delete it, then run
`git rebase --continue`, or for a pull, `git cherry-pick --abort` (git's
`--continue` would skip the commit that couldn't be applied) and rerun
`git stack sync`.

## Branches checked out in other worktrees

git won't rebase, check out or delete a branch that's checked out in another
worktree, or that a rebase stopped partway through there, and doing it anyway
would change files under whatever is using that worktree. So git-stack leaves
such a branch alone, with a warning, and carries on with the rest:

- A branch that needs restacking is skipped, along with the branches stacked
  on it. A branch that's already up to date isn't a problem.
- `sync` doesn't push a branch it skipped for this reason, and fails once it
  has pushed the rest.
- `sync` and `pull` don't pull new commits from its upstream into it.
- `sync -d local` and `clean -d local` stop tracking it once it's merged, but
  don't delete it.
- A stack's root (e.g. `main`) isn't fast-forwarded.
- A restack or pull of it that stopped on a conflict there stays pending, so
  rerunning git-stack there after `git rebase --continue` (or
  `git cherry-pick --continue`) still records it.

Once that worktree is on another branch, rerun the command to restack or pull
what it skipped. A merged branch it didn't delete is no longer tracked, so
delete it yourself with `git branch -D`.

## Common issues

### A git hook runs `git stack` and nothing happens

Don't run git-stack from a git hook. git runs a repository's hooks while a git-stack
command is using git (e.g. a restack's `post-checkout` or `post-commit`), and that command
holds [git-stack's lock](#how-it-works), so a `git stack` command in the hook waits for
the lock, which is released only once the command that started it finishes, which waits for
the hook. Do what the hook does from the command that triggers it, or after it.

### The same line conflicts on every commit during a restack

If a parent branch and several of its child's commits all edit the same line
(say, a function's argument list), restacking replays the child one commit at a
time, so you resolve a conflict on that line for every commit. Git merges whole
lines, so it can't tell that the edits touch different arguments.

[Mergiraf](https://mergiraf.org) is a merge driver that merges by syntax tree
instead of by line, so edits to different parts of the same line often merge
cleanly. It can be enabled just for yourself (globally or for one repository)
without committing anything, and git-stack's rebases pick it up automatically.

### A merged branch was reverted

If `pr1` is merged and then reverted on `main` (all of it, or some of its
commits), `info` shows it as `(merged, then reverted)`, and `sync`, `clean`,
`restack`, `push` and `prs` leave it, and the branches stacked on it, alone.
Their warning gives the [`unrevert`](#git-stack-unrevert-name-revert---from-branch---stack-branch---remote-name---allow-shared)
command that brings it back as a new branch, with `pr2` moved onto it:

```sh
git stack unrevert pr1-unrevert 1a2b3c4d5e6f --from main --stack pr2
git stack push --prs               # push, and open a pull request for pr1-unrevert
```

A revert is only noticed while `pr1` is still tracked. Once `sync` or `clean`
has stopped tracking it (and moved `pr2` onto `main`), a later revert of it
isn't, so `pr2`'s pull request is missing `pr1`'s changes without a warning.
You may notice when `pr2` stops building, or a restack of it conflicts with
`main`. To bring them back, find the revert (GitHub's "Revert" button titles
it `Revert "<pr1's title>"`), and run `unrevert` the same way:

```sh
git log --oneline --grep='Revert "Add the API"' main
git stack unrevert pr1-unrevert 1a2b3c4d5e6f --stack pr2
```

If it wasn't really reverted (git-stack only compares changes, so a later
commit that happens to undo one of them, say setting a version number back,
looks like a revert too), run `git stack clean --ignore-revert pr1`: `pr1`
counts as merged, and `clean` stops tracking it as usual, moving `pr2` onto
`main`, without restacking or pushing anything. `sync` takes
`--ignore-revert` too, if you're syncing that stack anyway.

## How it works

When a branch is created (or tracked), git-stack records its parent branch and
the exact parent commit it was built on:

```
branch.<name>.stackParent   e.g. pr1
branch.<name>.stackBase     the pr1 commit pr2 was last rebased onto
```

Restacking runs `git rebase --onto <parent> <stackBase> <branch>`, which
replays only the branch's own commits, so PR 1's original commits never
collide with the squashed version in `main`.

Branches that follow one another, each stacked on the one before and based on
its tip, are restacked with one `git rebase --update-refs --onto <parent>
<stackBase of the first> <the last>`, which moves each of them as it passes
(so a stack of ten is one rebase, not ten). Git moves them only when the rebase
finishes, so aborting it leaves every branch as it was, and one rebase resolves
every conflict. If you were on one of them but the last, a stopped rebase leaves
you on the last, where git has to start it. Where several branches are stacked
on one, the chain follows the first, and the others are restacked after it, on
the branch once it has moved. A branch checked out in another worktree, with
merge commits, with no commits of its own, whose base isn't where the one before
it was, or that another branch points into the range of (a backup of one of
them, say, which `--update-refs` would move too), isn't part of a chain and is
restacked on its own, one at a time.

A branch stacked directly on a stack's root (e.g. `main`) is only restacked
when it conflicts with the root's latest commit (or with `--latest`), not
every time the root moves. A pull request only shows the branch's own
changes either way, and leaving it alone means its CI doesn't rerun and its
reviews aren't dismissed just because `main` moved on. Branches stacked on
other branches are restacked whenever their parent changes, since they need
its new commits.

When a merged branch on a stack's root stops being tracked, each branch that
was stacked on it gets its group (or its name) in `branch.<name>.stackGroup`.

Checking whether a branch conflicts with its parent, whether its changes
already landed there, and whether they were reverted since, can take a second
or more for a branch far behind `main` in a big repository. Since the answers
only depend on the commits involved, git-stack remembers the last ones, with
those commits, in `.git/git-stack-cache.json`, and only checks again once one
of them changes. They're kept out of git config, so that `info`, which an
editor or status bar may run every few seconds, never writes to it: git
doesn't wait for another process's lock on it (before git's recent
`core.configLockTimeout`), so any other write at that moment would fail.
git-stack itself retries a config write that finds the file locked, for up
to 5 seconds.

Commands that change stack metadata hold `.git/git-stack.lock` while they
run, so two of them never interleave their writes: one started while another
is running (in any worktree of the repository) says on stderr that it's
waiting, or as a `--json` event, and waits for it to finish. Read-only commands like `info` take it only to record a
restack or pull you finished by hand (see [Scripting](#scripting)), and only
while they record it. Don't run git-stack from a git hook: git runs hooks
while a git-stack command holds the lock, so a `git stack` command there waits for the
lock until the command that started it finishes, which waits for the hook. The lock is
released when a command exits, including when a rebase stops on a conflict,
so resolving it never waits on anything.

## GitHub

The CLI uses Git evidence by default for local and read-only commands. Use
`--prs` for GitHub evidence, or invoke a GitHub-specific command such as `prs`
or `import`. With the GitHub adapter, `push`, `sync`, and remote `clean` also
consult [`gh`](https://cli.github.com) to protect affected PRs.

When GitHub is requested, git-stack chooses a merge adapter through the `stack.adapter`
setting:

- `git`: looks only at the repository.
- `github`: asks GitHub, through `gh`, about each branch's pull request, and
  falls back to the `git` adapter for branches merged without one (for
  example, merged into their parent locally). It doesn't fall back for a
  branch whose parent is the repository's default branch (e.g. `main`) and
  whose pull request isn't merged, since it assumes nobody merges into the
  default branch locally.

If `stack.adapter` isn't set, git-stack uses `github` when the remote's URL is
on github.com (including through a `Host` alias in `~/.ssh/config`, e.g.
`git@github-work:org/repo.git`) and `gh` is installed, and `git` otherwise.
Set it to `github` for a GitHub Enterprise host, or to `git` to turn the
GitHub integration off:

```sh
git config stack.adapter git
```

With the GitHub adapter:

- A branch's pull request is the one whose head is its configured upstream
  branch in the same repository, however it was opened. A pull request from
  someone else's fork that happens to have the same head name doesn't count.
  An open one wins; otherwise the newest merged one counts, if its head
  descends from the commit the branch is stacked on (so one merged from an
  earlier branch of the same name doesn't). Closed pull requests are ignored.
  If a merged pull request's last commit was never fetched (say GitHub's
  "Update branch" made it right before the merge, and the branch was deleted
  on merge), `sync`, `clean` and `push` fetch it from the pull request. Until
  then, `info --prs` and `restack --prs`, which don't fetch, can't tell that
  pull request is the branch's, and check the branch like the `git` adapter does.
- `git stack push` changes the base of the stack's open pull requests to match
  their stack parents, e.g. to `main` once the parent PR was merged. It does
  that before pushing, so a pull request is never compared with its old base
  after its branch was rebased onto the new one, which would show every commit
  the new base gained since. (A pull request whose parent isn't on GitHub
  yet is pointed at it after the push instead.)
- `git stack prs` opens draft pull requests, into each branch's stack parent,
  points the existing open ones at their stack parents too, and keeps the
  stack in each open one's description. (The link GitHub prints when a branch
  is first pushed targets the default branch instead; the next `prs` or
  `push` retargets a pull request opened from it.) Where the repository has
  stacked pull requests, `prs` also links each stack that's a chain into a
  stack on GitHub, and keeps one that's still a path through a stack that
  branches out.
- Draft creation uses batches. If GitHub rejects part of a batch, git-stack
  reports the drafts it confirmed and stops before starting the next batch.
  Run the command again to open the remaining drafts.
- A pull request that GitHub says was merged counts as merged once its merge
  commit is in the local parent branch (`sync` fetches it), even if the parent
  changed the merged lines since, or the merge changed them.
- If pull requests can't be looked up (e.g. `gh` isn't logged in, its token
  isn't authorized for your organization's SSO, or GitHub can't be reached),
  `sync`, `clean`, `push` and `prs` stop before changing anything, since
  checking for merges locally could untrack a branch whose pull request is
  still open, or restack one that was merged. `info --prs` and `restack --prs`
  warn and check for merges like the `git` adapter does. To run a command with
  the `git` adapter just this once, use `git -c stack.adapter=git stack <command>`.

## When does `sync` consider a branch merged?

`sync`, `clean`, `restack`, `push`, `prs` and `info` check whether a branch's
changes landed. They use the local checks below unless the command or an
option opts into GitHub.

With the [GitHub adapter](#github), a branch with an open pull request whose
stack parent corresponds to the remote's default branch still counts as
unmerged, even if the local parent contains its changes. A branch whose pull
request GitHub says was merged counts as merged once the merge is in its local
parent, unless the branch or its remote branch has commits that weren't merged.
That includes a merge commit with changes of its own (e.g. a resolved conflict)
whose changes the parent doesn't have.

For the local check, a branch's changes must already be in its parent
(`main`, or the parent PR's branch if it was merged into that). Either merging
it into the parent would change
nothing, or the parent has a commit with the same changes as the whole branch
(a squash merge) or commits with the same changes as each of its commits (a
rebase merge), even if the parent edited the same lines again afterwards. Each
of its commits only counts if it has no merge commits with changes of their own
(e.g. a resolved conflict), which no commit of the parent can match. This
holds however it was merged: squash, rebase or merge commit, on GitHub or
locally. In addition, either:

- its upstream branch is gone after `git fetch --prune` (e.g. GitHub's
  "Automatically delete head branches" deleted it), or
- it has no upstream, or everything on its upstream is in the parent too, and
  it changes something relative to the commit it was built on (so a new branch
  with no commits isn't mistaken for a merged one).

A branch whose remote branch was deleted without merging (a closed PR) fails
the first check, so it's not considered merged.

A merged branch counts as reverted instead if, since it was merged, its parent
got a commit that undoes the whole branch, one of its commits, or (with the
GitHub adapter) its pull request's merge commit, the way `git revert` does, and
no later commit redid it. Changes undone by hand, or a revert that was edited
(e.g. to resolve a conflict), aren't recognized, so the branch still counts as
merged.

## Pulling commits others pushed

After restacking a branch, `sync` cherry-picks onto it any commits on its
upstream that it doesn't already have (fast-forwarding when it can). Commits
that are older versions of your own rebased commits and changes already in the
parent are skipped. When an upstream merge extends the branch and its
recorded base still belongs to the parent history, `sync` and `pull`
fast-forward before restacking. They retain the merge's exact tree and record
the newer parent tip as the base if the upstream already contains it.
Diverged upstream merges require manual integration.

The configured remote-tracking upstream is used even when it has a different
name. Changes already in the stack parent aren't replayed.

If a pull stops on a conflict and you abort it (or skip some of the commits),
the commits you didn't take aren't counted as pulled: the next `sync` offers
them again, and `push` refuses to drop them. To drop them anyway, run
`git stack push --prs --force`.

### Known limitation: old copies of your own commits

When you rebase a branch, its old commits stay on its remote branch until you
push it again. `sync` and `pull` recognize them as old copies, not commits
someone else pushed, by the tip `git stack push` last pushed, the branch's
reflog, and their changes matching your new commits. If none of those apply,
they look like commits someone else pushed: for example, if the rebase changed
them (say, while resolving a conflict) and they were pushed from another clone,
or with a plain `git push` whose reflog entry has expired.

`sync` and `pull` refuse to pull them in if the remote branch was rewritten
(it doesn't contain the tip they last saw), or if that tip isn't known and the
two branches have diverged, until you rerun them with `--rewritten-upstream`.
But if the old copies were added on top of a remote branch that still has
that tip, nothing in git's history tells them apart from commits someone else
pushed, so they're pulled in. If that happens, drop them (e.g. with
`git rebase -i $(git stack base)`), then `git stack push --prs --force`.

### Rebased on the remote

GitHub's "Rebase stack" button (or `gh stack rebase` on another machine)
rebases a stack's remote branches and force-pushes them, so they have your
commits as new commits, which `sync` would otherwise try to pull in again.
Instead, before restacking a branch, `sync` moves it to its remote branch
if that has the same commits, in order, by author, date and subject, rebased
onto its parent (or its parent's upstream, e.g. `origin/main`), and nothing
else. It checks the result of replaying each change in a temporary index; if
the replay conflicts or differs, or either history contains merge commits,
it stops for you to inspect both histories.
`push` also adopts a verified upstream rebase. This only happens if the branch
hasn't changed since you last pushed it, so no local commit is dropped; if
it has, pull the remote branch's commits in by hand, or push over them with
`git stack push --prs --force`.

## Which git it runs

git-stack runs the `git` on your `PATH`, including a wrapper there (such as
git-ai). To run another git, set `GIT_STACK_GIT` to its path. For example, to
run git itself, skipping wrappers, which starts it noticeably quicker on macOS
and Windows:

```sh
export GIT_STACK_GIT="$(git --exec-path)/git"
```

A wrapper that needs to see what git-stack does (e.g. the commits a restack
rewrites) then won't. git-stack closes extra file descriptors when launching Git.
On Windows, `GIT_STACK_GIT` has to name an `.exe`:
git-stack refuses a batch file (`.bat` or `.cmd`), which would run in cmd.exe,
where characters a branch name can have (`&`, `|`, `%`) mean something else.

## Install

Runs on Linux, macOS and Windows. Requires Python 3.15+ and git 2.38+. The
GitHub integration also needs [`gh`](https://cli.github.com), logged in with
`gh auth login`.

Install it with [pipx](https://pipx.pypa.io) or
[uv](https://docs.astral.sh/uv/):

```sh
pipx install git+https://github.com/benekastah/git-stack
# or
uv tool install git+https://github.com/benekastah/git-stack
```

Either one puts `git-stack` on your `PATH` (run `pipx ensurepath` or
`uv tool update-shell` if it isn't), so git runs it as `git stack`. To install
a specific branch, tag or commit, add `@<ref>` to the URL. To update to the
latest version, run `pipx upgrade git-stack` or `uv tool upgrade git-stack`.

pipx installs with its own default Python, so if that's older, name a 3.15
(`pipx install --python python3.15 git+https://github.com/benekastah/git-stack`).
An install made with an older Python, by either one, fails to upgrade: move it
to 3.15 once with `pipx reinstall --python python3.15 git-stack` or
`uv tool upgrade --python 3.15 git-stack`.

### The man page

`git stack --help` opens git-stack's man page (git runs `man git-stack` for
it); `git stack -h` and `git stack <command> --help` print git-stack's own
shorter help. pipx installs the page into `~/.local/share/man`, which `man`
searches when `~/.local/bin` is on your `PATH`. uv doesn't install man pages,
so link it there yourself:

```sh
mkdir -p ~/.local/share/man/man1
ln -s "$(uv tool dir)/git-stack/share/man/man1/git-stack.1" ~/.local/share/man/man1/
```

### From a local clone

To run git-stack from a clone of this repository, e.g. to use changes before
they're merged, see [Development](#development).

## Development

### Setting up

Clone the repository, then run its `dev.py install` (on Windows, `py dev.py
install`):

```sh
git clone https://github.com/benekastah/git-stack ~/src/git-stack
cd ~/src/git-stack
python3 dev.py install
```

`dev.py install` sets up the clone's virtualenv, `.venv`, with git-stack in
editable mode, so changes to the clone take effect without reinstalling, and
the dev dependencies (e.g. Ruff and basedpyright) that the [checks](#checks)
and the hooks use. It uses [uv](https://docs.astral.sh/uv/) and `uv.lock`
when uv is installed, and venv and pip (25.1+) otherwise. It links the
`git-stack` command into `~/.local/bin` (on Windows, writes a `git-stack.cmd`
there and adds it to your `PATH`) and, except on Windows, the man page into
`~/.local/share/man/man1` (an editable install doesn't install it). It makes
the clone use the [git hooks](#git-hooks) in `git_hooks/`, makes
`git blame` skip [reformatting commits](#skipping-reformatting-in-git-blame),
and links the clone's [agent skills](#git-stack-install-skills---claude---codex---replace---json)
into the coding agents it finds (`git stack install-skills`, which stops the
install if a skill is linked to another clone's or install's copy, unless you
pass `--replace`; finding no agent isn't a failure).
It's safe to rerun, e.g. when `pyproject.toml` changes, to pick up a new
command-line entry point.

If `~/.local/bin` already has `git-stack` from another clone (or installed
another way), or the man page's link is another clone's or install's,
`dev.py install` stops and says so, changing nothing:
`dev.py install --replace` takes them over (except, on Windows, another
install's `git-stack.exe`, which you uninstall). A link to a clone that's
since been deleted it just replaces. It won't install a clone in a temporary
directory (the system's, `/tmp` or `/var/tmp`), which would leave the command
broken once it's deleted: there, run `python3 dev.py venv` and
`git config core.hooksPath git_hooks`, and use `.venv/bin/git-stack` (on
Windows, `.venv\Scripts\git-stack.exe`).

To check the install worked, `git stack -h` should print git-stack's usage,
and `git stack --help` should open the man page. `dev.py install` warns if
either won't work:

- If `git stack` isn't found, `~/.local/bin` isn't on your `PATH`; add it in
  your shell's startup file.
- If `git stack --help` says "No manual entry for git-stack", `man` isn't
  searching `~/.local/share/man`. Most systems search it because `~/.local/bin`
  is on your `PATH`; otherwise, add `export MANPATH="$HOME/.local/share/man:"`
  to your shell's startup file (the trailing `:` keeps the system's manual
  directories too).

### Checks

Run every check (that the Python code is formatted with
[Ruff](https://docs.astral.sh/ruff/), Ruff's linter with the rules
`pyproject.toml` adds to its defaults (e.g. a limit on functions' cyclomatic
complexity), basedpyright in strict mode, that the man page is current, then
the tests) with:

```sh
python3 dev.py check
```

If the formatting check fails, format the code with:

```sh
.venv/bin/ruff format
```

If the linter fails, `.venv/bin/ruff check --fix` fixes what it can.
`python3 dev.py static` runs all but the tests (formatting, lint, types and
the man page),
`python3 dev.py tests` only the tests, and `python3 dev.py coverage` the tests
under coverage.py, then what they don't run. `python3 dev.py types-other-platforms` type-checks
the code as if on Windows and macOS, as `check` does as if on Linux; CI runs
both.

Each brings `.venv` up to date first, reinstalling whenever `pyproject.toml` or
`uv.lock` has changed since. With [uv](https://docs.astral.sh/uv/), it installs
git-stack and the `dev` dependency group at the versions locked in `uv.lock`;
if you change the dependencies in `pyproject.toml`, it updates `uv.lock` too;
commit both. CI installs from `uv.lock` and fails if it's out of date.
Dependabot proposes new versions weekly. Arguments are passed to pytest, so
`python3 dev.py check -k sync` runs only the tests whose names contain `sync`.
git-stack uses [py-git-client](https://github.com/benekastah/py-git-client)
to run the installed Git for repository changes, network operations, and reads
that depend on Git's configuration or revision syntax. It never uses libgit2 itself:
py-git-client answers reads in process where it can.

The tests run in parallel, with one worker per CPU (pytest-xdist's
`--numprocesses auto`; in CI, 8). Set `PYTEST_XDIST_AUTO_NUM_WORKERS` to use another
number of workers, e.g. `PYTEST_XDIST_AUTO_NUM_WORKERS=4 python3 dev.py tests`,
or pass `-n 0` to run them one at a time, e.g. to debug a failing test.

`python3 dev.py large-tests` runs the performance tests of a large repository
(500,000 commits, 5,000 branches, and a main that gets 500 commits a day), which
the other commands and CI never do. Its first run builds the repository in about
a minute, and pytest's cache (`.pytest_cache`, a few hundred MB) keeps it for the
next; the tests take a few minutes. Each runs a `git stack` command as a process of
its own and checks how many git and `gh` operations it ran, which has to be what
the same scenario in the small repository declares. How long each took is printed,
and never checked. `.github/workflows/large.yml` runs it weekly, by hand, and on pull requests that change what it
runs. Run one at a time in a clone: a second would remove the copies the first is using.

CI (`.github/workflows/ci.yml`, with git-stack's own jobs in `project.yml`)
runs `dev.py static`, `dev.py types-other-platforms` and `dev.py coverage`
once, on Linux, and `dev.py tests` on Linux, macOS and Windows with the oldest
and newest Python git-stack supports (and on Linux, every Python between), for
every push to `main` and every pull request into `main` (a stacked pull
request, into another's branch, gets CI once it targets `main` and is pushed).
On macOS and Windows, the tests are split over several jobs
(`dev.py tests --shard I/N`), so each finishes within CI's 5-minute limit. A new push to a pull request, or
to `main`, cancels the run on the older commit, and so does merging or closing
a pull request. A pull request that changes only docs skips the tests, but
if it changes this README, it still runs the static checks, which check that
the man page is up to date with it (`dev.py man --check`).

### Git hooks

`dev.py install` makes the clone use the hooks in `git_hooks/`. To turn them
on without it, run `git config core.hooksPath git_hooks`. They bring `.venv`
up to date when they need it, so a new dev dependency (say, after pulling a
change that adds one) is installed by the next commit or push that uses it.

- `pre-commit` formats the staged Python files with Ruff and applies its safe
  lint fixes, then regenerates the man page, `man/git-stack.1`, and adds it to
  any commit that changes this README. It works on what's staged, so a partly
  staged file commits just its staged part, formatted. A commit that names its
  files (`git commit README.md`) can't have the page added, so the hook stops
  it if the page changes: run `python3 dev.py man`, `git add` the page, then
  commit without naming files.
- `pre-push` runs `dev.py static` (formatting, lint, types and the man page)
  before every push; CI runs the tests. Skip it with `git push --no-verify` (or
  `git stack push --no-verify`).

### Skipping reformatting in `git blame`

`.git-blame-ignore-revs` lists commits that only reformat code, so `git blame`
attributes their lines to the commits before them. GitHub's blame view reads
it by itself; `dev.py install` sets `blame.ignoreRevsFile` so git does too. To
set it without `dev.py install`, run:

```sh
git config blame.ignoreRevsFile ':(optional).git-blame-ignore-revs'
```

(Leave out `:(optional)` if your git doesn't support it. Then `git blame` fails
with a commit from before the file existed checked out.) A commit listed there
only matches if it keeps its hash when merged, so merge a reformatting pull
request with a merge commit rather than squashing it.

### Generating the man page

`man/git-stack.1` is generated from this README by `dev.py man` (the
template's), with pandoc (`dev.py` downloads the pinned version and checks its checksum), leaving
out the Install and Development sections; its SYNOPSIS is in
`dev_project.py`. The pre-commit hook keeps it up to date; without the hook,
regenerate it with `python3 dev.py man`. `dev.py static` (so the pre-push hook
and CI) fails if it's out of date.

### Releasing

`version.txt` holds the version and nothing else, and a pull request doesn't
change it. To release, open a pull request that changes `version.txt` (for
example to `0.3.0`, or `0.3.0rc1` for a pre-release) and nothing else. When
it lands on `main`, the Release workflow makes the GitHub release `v0.3.0` at
that commit, with notes generated from the pull requests since the last
release (`python3 dev.py release` does it, and leaves a version that's
already released alone). A clone you run from, as a developer does, reports
the last release it has and the commit it's at in the performance log (`stack.perfLog`).

### The project template

The tooling (`dev.py`, the git hooks, CI's `ci.yml`, `cancel.yml` and
`.github/actions/setup`, Dependabot's config, `.gitignore`, `.gitattributes`,
`AGENTS.md`, `CLAUDE.md` and much of `pyproject.toml`) comes from the
[python-template](https://github.com/benekastah/python-template) Copier
template, whose answers `.copier-answers.yml` records. Take in its later
changes with:

```sh
uvx copier update --defaults
```

and resolve any conflicts it marks, keeping what's git-stack's own (see
`PROJECT_AGENTS.md`'s "Where git-stack differs from the template"). `dev.py`
and `AGENTS.md` stay the template's: git-stack's own command
(`types-other-platforms`), install step (`git blame`) and the man page's
SYNOPSIS are in `dev_project.py`, and its own rules
for agents (and people) changing it are in `PROJECT_AGENTS.md`. It never
changes this README, `PROJECT_AGENTS.md`, `docs/` or
`.github/workflows/project.yml`.

## License

git-stack is released under the MIT License; see `LICENSE`.
