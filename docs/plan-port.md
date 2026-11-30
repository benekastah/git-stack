# Running every command as a py-git-client Plan

Stage 2 of the py-git-client 0.1.0 move. Stage 1 (PR #147, the stack below this one) replaced each
raw git call with its typed function, one for one. This stage has each command collect its git
operations into a `git_client.plan.Plan` and run them with `execute()`, so a command starts as few
git processes as git's batch forms allow, and a dry run can show what it would do.

Like #147's stack, this one is not merged into `main` until py-git-client 0.1.0 is released and the
work is tested.

## What the maintainer asked for

- Port **all** the commands to Plan execution, one at a time: **sync**, then **restack**, then
  **push**, then the rest (below).
- Wherever a dry-run option exists today, it **prints the plan and runs nothing**.
- A separate stack, above #147's, one PR per command.

## How a command becomes a plan

A command today is a procedure that interleaves git reads, GitHub calls, decisions and writes. A plan
runs git operations whose inputs it can see, so each command is split where a decision needs a result:

1. **Read plan.** Everything the command can know up front, added as nodes and run together: one
   `ConfigValue` per setting, `RevParse` for every tip, `ForEachRef` for the refs and upstreams,
   `IsAncestor`/`MergeBases`/`ForkPoint` for the ancestry questions, `RevList`/`PatchId`/`MergeTree` for
   the landed-or-not checks, `Reflog`, `WorktreeList`, `Status`, `InProgress`. A round's nodes of one kind
   are one git process, or none (libgit2, in-process, under `Backend.SMART`).
2. **Decide**, in Python, from the nodes' `get()`s, with GitHub (`gh`) queried between the plans, since
   the Plan has only git's nodes.
3. **Write plan.** The decisions' effects as nodes: `Fetch` (several remotes in one `fetch`), `Rebase`
   chains, `UpdateRef`s (one transaction), `BranchCreate`/`BranchMove`/`BranchDelete`/`BranchSetUpstream`,
   `WriteConfig`, `Switch`, `WorktreeAdd`/`WorktreeRemove`, `Merge`/`CherryPick`, `VerifyRefs`, `Push`.
   Ordering that isn't a data dependency is `after=` or `plan.sequence`.

A command that needs a result before it can decide the next write (a merged branch decides what to
restack) runs a plan, decides, and runs another; the plan accumulates (`execute()` runs what hasn't run).
Each command's own analysis, in the PR that ports it, lists its plans and why each is a separate one.

### Rules that carry over

- The lock (`StackCore.exclusive`) and `StackCore.save` stay: the Plan assumes nobody else writes
  meanwhile, which the lock gives.
- A conflict (`OperationStopped`) is the stop `restack_branch` reports now; the user resolves it, runs
  `git rebase --continue`, and reruns the command, as today. A plan's own resume is for a failed
  node within one run.
- Errors: `ExecutionException` becomes the `StackError` git-stack raises now, with git's message.
- Events (`events.py`) and `--json` output are unchanged: they're produced from the results, and
  `info --json`'s, and every result type's, fields don't change (`PROJECT_AGENTS.md`).
- `GitClient`'s snapshot (`GitClient.snapshot`, its ref cache, `_ran` invalidation) is kept while any
  command still uses it, and removed with the last one: a plan's read round makes it redundant, but the
  two must not both be in use by one command.
- Each command's tests pass unchanged except where they pin process counts (`expect_operations`), which
  go down; the pins are lowered with the PR (`remeasure_pins.py`'s job).

### Showing the plan, and testing both modes

- `str(plan)` is the plan's schedule: what it would run, then what it ran. A **dry-run** prints it
  (before the run, for the plan that would run, without calling `execute()`): `prs -n` and `import -n`
  are the dry runs that exist today. A plan stops where a decision needs a result, so a dry run shows
  the plans up to the first such decision (see the questions below).
- The e2e and command tests run **twice**: with the default optimizer, and with `Plan(git,
  reorder=False)` (every node alone, in program order), selected by an environment variable the tests
  set. A command whose results differ between them has a missing dependency; this is the check that
  the declared reads and writes are right.

## Order, and what each command is

Sizes are the `stack.py` lines of the method and its helpers (approximate).

| # | Command | What it does with git | Size | Notes |
|---|---|---|---|---|
| 1 | `sync` (and `pull`, which is `sync(push=False)`) | fetches several remotes; finds each branch merged or not (ancestry, patch ids, merge trees, reflogs, reverts); untracks and deletes; restacks; pulls others' commits; pushes | ~800 | the largest; decisions use GitHub; its plans: preflight reads, fetch, per-branch classification reads, restack/pull writes, push |
| 2 | `restack` | decides what needs restacking (bases, ancestry), rebases a chain with one `rebase --update-refs`, writes bases | ~250 | the chain code (`restack_all`, `restack_chain`) is reused by sync; may land with 1 |
| 3 | `push` | refspecs, leases, protection checks (GitHub), one atomic `push`, then records tips | ~700 | `Push` nodes; partial-push reporting (`describe_partial_push`) uses `PushRejectedError.result` |
| 5 | `clean` | finds merged branches, untracks and deletes locally and remotely | ~70 + sync's helpers | mostly sync's classification |
| 5 | `unrevert` | builds a branch of reverts, cherry-picks/reverts | ~90 | `Revert`/`CherryPick`/`Switch` |
| 6 | `integrate` | builds an integration branch in a worktree: merges/cherry-picks, ref transaction | ~460 + `integrations.py` | `WorktreeAdd`, `Merge`, `CherryPick`, `VerifyRefs`, `UpdateRef` |
| 7 | `import` | reads PRs (GitHub), classifies local branches, creates tracking branches | ~200 + `ImportPlanner` | has `-n`: prints the plan |
| 8 | `prs` | opens pull requests and updates their stack sections | ~150 | mostly GitHub; has `-n`: see the question |
| 9 | `branch` (`create`), `track`, `untrack`, `rename`, `group …`, `ownership` | small writers: branch create/move, config writes, a few reads | ~30–80 each | each is one read plan and one write plan |
| 10 | `info`, `next`, `prev`, `parent`, `base`, `show-stack` | read-only | `info` ~170, the rest ~10 | one read plan each; `info`'s per-branch workers (threads) are what the plan's own parallel rounds replace |
| — | `install-skills` | none | — | no git; unchanged |

Order within 1–3: `sync` first (it contains every kind of write), `restack` and `push` after, which
reuse its plans.

## Library gaps to expect

The Plan has git's operations only, and custom node classes aren't supported. So:

- **GitHub stays outside**: `gh` calls happen between plans, and a dry run can't show them in the plan.
- Anything git-stack does that has no node (the integration build's journal, `git apply` into a
  temporary index, `commit_tree`) is found in the command's PR and reported to py-git-client (kept as a
  list in the PR, sent to its session as found), not worked around by running raw git.

## Decisions

1. **Dry-run content (decided).** `prs -n` and `import -n` print the existing preview of what they would
   do on GitHub, and under it the Plan's schedule (`str(plan)`) for the git steps.
2. **A dry run past a decision (proposed, not yet confirmed).** A plan stops where a decision needs a
   result, so a dry run prints the plans before the first such decision, and ends with a line saying
   what follows depending on what they find. It runs nothing, and starts no fetch, so it changes nothing.
3. **PRs (decided).** CI is a bottleneck, so few PRs: the complex commands each get one, and the small
   ones are bundled.
   - `sync` (with `pull`), `restack`, `push` and `info`: one PR each.
   - `clean` and `unrevert`: one PR (both use sync's classification and a few cherry-picks/reverts).
   - `integrate`: one PR (the largest of the rest, with `integrations.py`).
   - `import` and `prs`: one PR (both have a dry run and mostly talk to GitHub).
   - The small writers (`branch`, `track`, `untrack`, `rename`, `group …`, `ownership`) and the one-line
     readers (`next`, `prev`, `parent`, `base`, `show-stack`): one PR.
   Eight PRs, stacked in that order; each passes its tests with its process-count pins lowered.
4. **The `reorder=False` pass (proposed, not yet confirmed).** Running the whole suite with
   `Plan(git, reorder=False)` (each node alone, in program order) checks the commands' declared reads
   and writes. To save CI, run it locally (a `dev.py` option) for each PR and once more over the finished
   stack, not as a CI job.
