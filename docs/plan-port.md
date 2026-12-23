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

### Showing the plan

- `str(plan)` is the plan's schedule: what it would run, then what it ran. A **dry-run** prints it
  (before the run, for the plan that would run, without calling `execute()`): `prs -n` and `import -n`
  are the dry runs that exist today. A plan stops where a decision needs a result, so a dry run shows
  the plans up to the first such decision (see the questions below).

## Order, and what each command is

Sizes are the `stack.py` lines of the method and its helpers (approximate).

| # | Command | What it does with git | Size | Notes |
|---|---|---|---|---|
| 1 | `sync` (and `pull`, which is `sync(push=False)`) | fetches several remotes; finds each branch merged or not (ancestry, patch ids, merge trees, reflogs, reverts); untracks and deletes; restacks; pulls others' commits; pushes | ~800 | the largest; decisions use GitHub; its plans: preflight reads, fetch, per-branch classification reads, restack/pull writes, push |
| 2 | `restack` | decides what needs restacking (bases, ancestry), rebases a chain with one `rebase --update-refs`, writes bases | ~250 | the chain code (`restack_all`, `restack_chain`) is reused by sync; may land with 1 |
| 3 | `push` | refspecs, leases, protection checks (GitHub), one atomic `push`, then records tips | ~700 | `Push` nodes; partial-push reporting (`describe_partial_push`) uses `PushRejectedError.result` |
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
2. **A dry run prints the plan (decided).** A plan stops where a decision needs a result, so a dry run
   prints the plans before the first such decision, and runs nothing. Reading what's needed to say what
   *would* happen (without a fetch, which changes the remote-tracking refs, so isn't repeatable) is a
   follow-up, with a way to execute a plan partially (`docs/roadmap.md`).
3. **PRs (decided).** CI is a bottleneck, so few PRs: the complex commands each get one, and the small
   ones are bundled.
   - `sync` (with `pull`), `restack`, `push` and `info`: one PR each.
   - `unrevert`: use sync's classification where applicable and plan the cherry-picks.
   - `integrate`: one PR (the largest of the rest, with `integrations.py`).
   - `import` and `prs`: one PR (both have a dry run and mostly talk to GitHub).
   - The small writers (`branch`, `track`, `untrack`, `rename`, `group …`, `ownership`) and the one-line
     readers (`next`, `prev`, `parent`, `base`, `show-stack`): one PR.
   Eight PRs, stacked in that order; each passes its tests with its process-count pins lowered.
4. **Tests (decided).** Only with the default optimizer (`Plan(git)`, which reorders and batches). There is
   no `reorder=False` pass.

## `sync`: what it runs today, and the plans it would be

Measured with the operation-count test of a 10-branch stack whose bottom pull request merged
(`tests/test_operations_github.py`, `sync --prs`): **152 git processes** (its pin is 174 and 13 `gh`
commands: the pin predates stage 1's in-process reads). By command:

| git command | processes | why |
|---|---|---|
| `config` | 43 | one write per setting: git writes one key a process, and `sync` records each branch's parent, base, pending restack, pulled tip, group (and unsets the merged branch's four) |
| `for-each-ref` | 14 | the ref snapshot, re-read after each write that may move a ref |
| `rev-list` | 12 | the "has merges" check per branch, and commits |
| `worktree list` | 9 | whether a branch is checked out elsewhere, once per branch |
| `patch-id`, `log -p`, `diff-tree`, `cat-file` | ~22 | the landed-as-patches and revert checks, per branch |
| `merge-tree` | 8 | whether the branch's changes are already in its parent, per branch |
| `rebase` | 9 | one per remaining branch, each onto the one before |
| `update-ref`, `status`, `rev-parse`, `merge-base`, `ls-remote`, `fetch` | 6 | once each |

Almost all of it is **per-branch work in a loop** (`sync_branch`, `sync_merged`, `sync_unmerged`, and
`restack_branch` for each), where each iteration reads, decides and writes before the next starts.
The Plan batches a *round of reads*, so the loop has to be split:

1. **Preflight read plan** (before any write): `Status`, `InProgress`, `WorktreeList`, `ForEachRef`
   (refs, upstreams, `track`), `ConfigValue`s for every setting and remote, `SymbolicRef` for each
   remote's HEAD. One `config_list`, one `for-each-ref`, one `worktree list`; the rest in-process.
2. **Fetch plan**: one `Fetch` of every remote involved (several remotes in one `fetch --multiple`)
   with `prune`. `ls-remote` for default branches runs in the read plan, since it changes nothing.
3. **Classification read plan**, for *all* branches at once: for each branch in the stack its
   `IsAncestor`/`MergeBases`/`ForkPoint`, `RevCount(merges)`, `MergeTree`, `PatchId` specs and `Reflog`.
   Today each branch's checks run after the previous branch was restacked, against the parent's *new*
   tip; the batch runs them against the *current* tips, which is what the parent's tip is until the
   restack moves it. Where a branch's answer depends on its parent's moved tip, the plan has that read
   after the parent's `Rebase` (a data dependency), and runs in a later round; the Plan orders it.
4. **Decide** in Python (merged, reverted, blocked, unmerged), with GitHub (`gh`) asked first for
   merged pull requests, as today.
5. **Write plan**: the untracks and deletes (`BranchDelete`), one `Rebase` of the chain that survives
   (`restack_chain`'s single `--update-refs` rebase, instead of one rebase per branch), the pulls
   (`CherryPick`, `UpdateRef`), `WriteConfig`s ordered after the writes they follow, and the `Push`
   (one atomic push, with its leases from the read plans).

After fetching, trunk fast-forwards use `Merge(ff="only")` for the current checkout and `UpdateRef`
with the old tip for a trunk with no checkout. Each trunk's write plan runs before checking the next
trunk, so a failure stops there and earlier successes have already been reported.

Local retirement runs one `BranchDelete` per plan, after a `Switch` when the branch is checked out
here. Save the stack changes and report the untrack only after Git confirms the deletion.

Expected: the read rounds replace ~60 processes with ~5; the single chain `Rebase` replaces 9; the 43
`config` writes **stay 43** (the Plan can't merge config writes), which is the floor until git-stack
writes branch config another way (a separate follow-up, see "Consider storing stack state in refs" in `roadmap.md`, not part of this port).

Two things this changes that the maintainer should know:

- `sync` restacks the surviving branches **as one chain** (as `restack` does), where it rebases each
  one now. The results are the same commits; a conflict stops at the branch it stops at in both, but
  the recorded bases of branches above it are written when the chain finishes (the batch record,
  `stackPendingRestackBatch`) rather than one at a time.
- A failed or stopped write leaves the repository as the plan got to; `settle` already recovers a
  restack finished by hand, and the batch record is what it reads.

Before writing code, the first commit of the `sync` PR is the test harness: the operation-count
tests for `sync` (with the pins left where they are) and a test that runs `sync` through every
branch of the classification (merged, reverted, landed as patches, blocked by a worktree, pulled,
pushed), so the port is checked against what it does today.

The ordinary rebase and cherry-pick writes use live-output Plan nodes. git-stack retains
the recovery records and checks the repository for an operation in progress after failure.
In JSON mode, subprocess stdout goes to stderr so each stdout line stays machine-readable.

Integration worktree writes follow the existing recovery checkpoints. The final
`RefTransaction` holds source verification locks through the leased destination update.
`CompareReplayedTrees` stops on a mismatched tree before reading the next patch.
Sync reads config, refs, worktree status, history, objects, and remote metadata through Plan
nodes. Sync appends its remote fetches and final push to one Plan and executes them at
separate stages. Live GitHub checks and any required retargets run before the push is
added. PR updates after a successful push run after that stage. Local reads and writes
still use their own Plans. Before sharing the command's Plan with local recovery, it must
be possible to retain a handled failure for reporting and advance without retrying it.
Integration worktrees and remote probes with temporary Git config also need to keep
their own Git context inside the shared Plan.

`sync --dry-run` executes the fetch nodes in dry-run mode. Git may download objects and
reports the ref updates it would make. The preview resolves known trunk upstream refs after
the fetch and adds the predicted fast-forward writes as expanding Maps. With `--prs`, it also reads the repository's
default branch through a `GitHubQueries` node on the same Plan.

## `sync` as one Plan, with a full dry run

Target (the maintainer's): `Plan(*reads, Map(decide), *writes)`, and `sync --dry-run` runs that plan
with `plan.execute(dry_run=True)`, which runs every pure node (the reads, the `Map`s, the push
probes) and skips the writes, so it can say what sync *would* do, not only what it would fetch. Today
`sync` runs about 110 Plans of its own, nearly all of one or two nodes, because every `GitClient` method
builds and runs its own; almost no git process starts outside a Plan (the 383 `git switch -c` of
`switch_create` are the largest exception, with a few single `diff-tree`, `log`, `patch-id` and
`check-ref-format` calls). So what's left is joining the Plans, not turning calls into nodes.

**The shape.** Each stage is nodes in the one plan, ordered by what they read and write:

1. *Reads*: status, operations in progress, worktrees, refs, config, remote HEADs (`ls-remote`).
2. *Fetch* of every remote (one `Fetch` each; the library runs them as one `fetch --multiple`).
3. *Checks*: for every branch, the reads of its merge state (what `evidence.add_checks` already adds as
   expanding `Map`s), after the fetch where they read refs it moves. Live sync adds trunk fast-forwards and
   landing checks to the fetch and publication Plan. Landing checks run inside an error boundary
   after trunk updates, and after refreshing integrations for their dependents.
   A failed batched read is retried individually before moving on. Rebase and cherry-pick
   use the same Plan, each within a boundary that leaves stopped operations to sync's recovery.
4. *`Map(decide)`*: Python that reads the checks' results and returns the writes: untracks and deletes,
   the chain `Rebase`, the pulls, the `WriteConfig`s, the trunk fast-forwards, the `Push`.
5. *Writes*, added by the `Map` after the reads they depend on.

`decide` is a pure function of its inputs, and returns nodes; it makes no git call of its own, so
everything `GitClient` does that sync reaches (the `switch_create` of a pulled branch, `valid_branch_name`,
the line counts) becomes a node the decision adds or a read it takes as input.

**What stops it today, in the order to take it:**

- *`GitClient` methods that run their own Plan.* A method that decides something by reading needs a
  form that returns nodes (`fetch_plan` and `use_sync_plan` are the first). Each is converted
  where sync reaches it, with the old method kept as `run(form())` for the commands not converted.
- *GitHub.* Merge state asks GitHub (`gh`) for each branch's pull request before the decision, and
  protection and retargets run before the push. The sync Plan batches typed GitHub page nodes
  for landing candidates and ref protection. Expanding Maps follow each connection's cursor
  inside its query checkpoint, so additional pages need no separate Plan execution.
  Git-stack applies the existing PR selection and protection policies to the node results.
  If a merged PR's head object is missing, an optional fetch on the same Plan retrieves it.
  The full dry run should run these reads while leaving retargets and descriptions untouched.
- *The full dry run's fetch.* `fetch --dry-run --porcelain` can download the objects without
  moving remote-tracking refs. The pinned library exposes the proposed tips to supported
  post-fetch reads when they use fully qualified ref names. Take the ref inventory before
  fetching and carry it into the checks: a broad ref listing or reflog read after a simulated
  fetch can still be unknown. Trunk fast-forwards and later ref writes also need to expose their
  predicted tips before subsequent checks can use them.
- *Stops on conflicts.* In a dry run no write is made, so no rebase stops and no recovery record is
  written. It reports which branches would conflict instead, from the `MergeTree` reads, which are
  pure: git-stack's existing "would this branch conflict on its new parent" check (the one `info`
  shows), added to the plan for each branch the dry run would restack, and listed in the dry run's
  output as "would conflict". That is a merge of the branch's tip onto the new parent, so it can
  miss a conflict that only an intermediate commit of the rebase has, or flag one the rebase's
  commit-by-commit replay wouldn't; the output says it's a prediction. In a real run, a `Rebase` or
  `CherryPick` that stops ends the write stage (`OperationStopped`); the recovery records are
  written by the nodes before it, as today (`settle` reads them), so a rerun continues. The plan's
  later writes (the `Push`) don't run, as now.
- *The checkout.* Not `Plan(git, restore_checkout=True)`: it returns the caller to the branch the plan
  started on, but a sync that stops on a conflict is finished by a later run, which starts where the
  stopped one left the checkout (the branch being rebased), and the checkout to return to may be the
  one a setting recorded. (Today `sync` ends on the conflicted branch after a resumed run.) So a
  real run records its starting checkout (branch, or commit if detached, and the worktree) in a
  setting in the plan before its first write, and the plan ends with an explicit switch, decided by
  a `Map` that reads the setting: to the recorded checkout if there is one and its branch still
  exists (else its commit), otherwise to the checkout the run started on, then the setting is
  removed, only after the switch succeeded. A killed process leaves the setting, as it does
  `stackPendingRestack`; the next run takes it. A dry run leaves the checkout alone and records
  nothing. git-stack's `restore_pending_checkout`, for an integration's recorded checkout, is the
  same idea and stays. In a dry run py-git-client doesn't run a `Switch`, but `CurrentBranch()` and
  `Head()` answer as if it had, so the reads and decisions after a switch (which branch a deleted
  branch's children are left on, what `sync` would end on) are predicted, and the plan lists the switch.

**Order of work** (each its own commit, process-count pins lowered as they drop): (1) one Plan for the
reads and the fetch, with `--dry-run` printing it (the first two commits of `sync-plan-preview`);
(2) the checks added to it as `Map`s; (3) `Map(decide)` for the classification (merged, reverted,
blocked, unmerged), returning the untrack, rebase and pull writes; (4) the writes and the push in the
same plan, with the checkout restored last; (5) the full dry run, carrying predicted ref updates through the subsequent reads and decisions.

## One plan, passed in

(The maintainer's rule, for every command, not only the ported ones.) A command has one Plan,
which the CLI makes and passes down, and executes once. Every internal function that runs git takes
that plan and adds its nodes to it; none makes a Plan of its own or executes one, and none branches on
whether it was given one. Decisions that need a result are `Map`s inside that one execution, not a
second `execute()`: so nothing is ever retried (a plan executed again resumes, re-running what
failed, and a node a dry run left pending would be made). git-stack starts no threads of its own
either: work that should overlap (a branch's status checks, remote probes, the colour query, GitHub
reads beside git's) is nodes in the plan, whose rounds run them in parallel. Today 86 of `GitClient`'s
methods make or join a plan and execute it, reached from 218 call sites; `GitClient.plan()`, `_read`,
`_write_configs`, `use_sync_plan` and `Evidence` bridge the two ways (with `run_command`, for the
commands handed off), each with an
`if a command plan … else Plan(...)` fork.

**How: one command at a time, straight to one execution.** (Not one shared plan executed in
checkpoints first: that would execute it dozens of times, so it would retry failures and make
previewed writes, and it would all be replaced anyway.)

1. A command being converted gets its plan from the CLI. Its git work becomes nodes added to it, from
   `GitClient` methods that take the plan and return nodes; its decisions become `Map`s (with
   `adds_writes` where a decision adds writes); its errors are raised from those `Map`s; and the CLI
   executes the plan once. A preview executes it once with `dry_run=True`. Its tests pass unchanged,
   but for process-count pins, which go down.
2. A command not converted yet keeps today's value-returning methods, each running a one-off plan.
   They're separate methods from the node-returning ones, not one method branching on whether it was
   given a plan, and each goes when its last caller is converted. The forks named above go as the
   commands that need them are converted.
3. What still forces a second execution is a library gap or a stop, recorded per command: GitHub
   writes until they're nodes (below), and a rebase that stops on a conflict, which ends the command.
4. Order: `push` first (a 10-branch push executed 91 plans, nearly all one node, which phases A and
   B below brought to 17), then `sync`, `clean` and
   `restack`, then the rest. Done when no command calls a value-returning method: they, `Evidence`,
   and the snapshot's invalidation (`_ran`) go, and only the CLI executes.

**Push, in phases.** A push does GitHub writes on both sides of the git push (`retarget_before_push`
before it; `open_pull_requests` and `adapter.after_push` after), which have no nodes yet, so until
py-git-client has them a push with pull requests executes at least three times. Each phase lowers
the count and is a commit of its own:

- A (done). Its classification, shared with `clean` and `sync`: one method, `merge_states`, asks the
  merge states of a set of (branch, parent) pairs together, through `Evidence` (below), and
  `clean_merge_states`, `classify_together` and push's caller of `skip_merged` all use it. Then the
  rest of its per-branch reads together: the remote tips `ensure_remote_branches_ours` and
  `push_refspecs` check, and the commits `unpulled_commits` checks exist (`GitClient.revs`).
- B (done). `record_pulled_tips`'s config writes in one execution (`GitClient.config_set_all`), after
  the push.
- C. In py-git-client: GitHub write nodes through the transport `GitHubQueries` uses. Landed:
  `UpdatePullRequest`, which retargets and descriptions use (`GitHubAdapter.update_pull_requests`),
  and the stack nodes, which linking and unstacking use (`stacks_api`, `unstack`), each still a plan
  execution per step, in an `ErrorBoundary`, and so do draft creation, through `CreatePullRequest`
  (`create_draft_pull_requests`), and closing orphaned drafts, through `ClosePullRequest`
  (`close_orphans`). Also landed, for git-stack's own reads: `GitHubQueries.select`.
- D. One execution, its decisions `Map`s. An integration push's builds (`refresh_integrations`) are
  their own step after it. The steps are below ("Phase D, step by step").

**Where push stands.** Push, and its preview (`push --dry-run`), execute their plan once (phase D,
below), and so do sync, pull and clean: the command's code runs handed off (`git_stack/handoff.py`), its checkpoints the rounds of
that one execution, and its first steps are stages whose reads are asked a round at a time. Before
that, what it executed no longer grew with the stack: a first push of 10 branches executed 17 plans,
from 91, and one after a local rewrite 18, from 33. What that took:

- `Evidence` makes a fresh node for each read a check wants: py-git-client groups equal nodes
  whatever their identity, so two checks wanting one read still start one git. A node belongs to one
  plan (py-git-client refuses one another plan has taken), so none is carried into another.
- Writes and batched reads run inside an `ErrorBoundary` (`_push_updates`, `_write_configs`,
  `_read_all`): a plan executed again resumes, running again what failed, so a rejected push left in
  the command's plan was pushed a second time by the next execution. A boundary is done whether its
  body failed or not. This stays until push executes once (phase D), when there's no next execution.
- `branch_infos` is given the command's plan, so its branch-status workers don't run beside it:
  threads sharing one plan executed each other's nodes.

Asked of py-git-client and done: equal nodes grouped whatever their identity; a node belonging to one
plan; no retries but an explicit `Retry(body, on=...)` for the errors its caller names (git-stack
retries nothing of its own yet); `UpdatePullRequest`; the stack nodes; the rest of the GitHub writes
and a selection read (phase C); a plan that executes once. Still to come: `Push`'s own dry run with
per-destination results.

The pin stops at py-git-client's `4489abd` (with `7c86c90`, `rebase_merges`, on top): the next commit
there (`ec98edc`) refuses a plan's second real execution. Push, sync and clean now execute theirs once,
so it can move on, once the other commands are found to as well.

**Phase D, step by step.** (The maintainer chose this over running the whole command in one replayed
`Map`, as `Evidence` runs a check: replaying writes and Python side effects such as events and
`self.changes` is too subtle.) A second push with pull requests, after amending a branch, executes
18 plans (measured by patching `Plan.execute` and recording its callers; an error boundary's body counts
as one of its own):

| Executions | Where |
| --- | --- |
| 3 | `ensure_no_operation_in_progress`, the ref snapshot (`stacks`), a branch config read |
| 3 | the destination check: the remote's default branch, and its cache write (`_write_configs`, 2) |
| 2 | the classification, `merge_states` through `Evidence.ask` |
| 2 | the push (`_push_updates`) |
| 4 | `record_pulled_tips`: a config read, a ref read, then its config writes (2) |
| 4 | after the push: `retarget_edits`' config read, `open_pull_requests`' checks, the stack link (2) |

and about a dozen GitHub reads still run `gh` directly, outside any plan (`repository_query`,
`pull_request_fields`, the paginated lookups). Each step is a commit of its own, its tests unchanged
but for process-count pins, which go down; a new test counts push's executions (patching
`Plan.execute`), its number lowered with each step, ending at one
(`test_push_executes_its_plan_once`). It counts the executions a plan of push's own starts, not the
plans of the error boundaries' bodies, each of which runs once within the execution around it (which
py-git-client allows): 19 after step 1, whose GitHub reads were checkpoints of their own, 18 after
step 2, 16 after step 3, and one after step 5.

1. **GitHub reads as nodes.** The numbered PR field reads, draft-creation repository metadata,
   and orphan rebuild checks now use typed nodes. The viewer and dependent-PR selections share a
   batch with the numbered fields where all inputs are known. Requests batch at most 20 selections.
   Push's adapter takes the command plan, so its pull request lookup and the live protection pages
   are nodes too (`look_up_pull_request_pages`, `protect_ref_pages`), and push runs no `gh` outside
   its plan. Still to convert, for the commands that use them: the paginated reads in
   `open_pull_requests` (import), `merged_heads` (sync) and `source_landings` (integrations),
   following `protect_ref_pages`. A refused selection fails the request, so the current
   `update_stack_sections` retry without `STACK_FIELDS` runs in a separate error boundary. It becomes
   an expanding `Map` when that checkpoint is folded into the single execution.
2. **The command's first reads in one round.** Done for push (`StackClient.push_start`): a
   *stage* (`evidence.stage`) is a function that only reads, run through an `Evidence` as a check
   is, again after each round of the reads it wants, as a node of the command's plan. The
   operation check, the snapshot and the branch config, and the selection, ownership and
   settlement decisions, are one; settling writes config, which it defers (`deferring_writes`), so
   a `Map` (`adds_writes`) adds the writes as nodes (`config_writes`), and a second stage after them
   reads the selection again. Each later step is stages and the `Map`s acting on them, the same way.
3. **Destination checks.** Done for push (`StackClient.destination_check`): `ensure_sync_destination`
   is a stage, its probes of the default branches (`LsRemote`, each push destination's too) asked in
   one round (`GitClient.read_together`), and the cache of what they found an optional write the
   `Map` after it adds (`DeferredWrites.optional`: a cache's failed write leaves the command to go
   on). A command plan never took the probes' thread; sync's and clean's conversions remove it.
4. **Classification.** Done for push (`StackClient.push_classification`): a stage runs every
   branch's merge-state check with their reads asked together, a round at a time
   (`merge_states_together`, as `Evidence.ask` does), then `skip_merged` on a copy of the stacks,
   its events held (`holding_events`), and the upstream-rebase reads (`upstream_rebase_checks`,
   through `read_each`); the `Map` after it emits the events and drops the merged branches. A
   check's error is raised there, after the events before it, as it was. Adopting an upstream
   rebase (`take_upstream_rebase`) writes, so it waits for the push's step. `ask(plan=...)` stays
   for sync's classification.
5. **One execution: the push and what follows it** (`git_stack/handoff.py`, replacing what were
   steps 5 to 7, the rest of push's code as stages and `Map`s; the maintainer chose this). The one
   execution of push's plan runs on a thread of its own, in strict hand-off with push's code, which
   stays in the thread it's called in: where it executed its plan, the plan it's given (`HandedOffPlan`) hands the nodes added since to the
   execution, which runs them, in an `ErrorBoundary`, as the result of a `Map`, and the code goes
   on once a `Map` after them gives it what they did (raising as `Plan.execute` would). Only one of
   the two threads runs at a time, so push's code is what it was, and the checkpoints are rounds of
   one execution. The code keeps the main thread, where Python delivers a Ctrl-C, so one reaches it
   where it is, as before: in a plan of another client's it runs itself (an integration build in its
   worktree), or as it waits for a round, where it waits for the round to end (its git gets the
   Ctrl-C too) through another, so nothing of the execution runs beside it as it unwinds, and what
   it runs then runs in plans of its own. A dry run (a
   preview's fetch of missing heads, the push preview) is a plan of its own, dry-run once before the
   execution's real run, since a boundary, an `Effect`, doesn't run in a dry run. Stages (steps 2 to
   4) still batch what's asked together; what follows the push could too (record_pulled_tips' reads,
   `retarget_edits`, `open_pull_requests`' checks), as rounds of fewer processes, not executions.
   `tests/conftest.py`'s `commands_run_each_plan_once` fails any test in which a push or its preview
   executes a plan a second time, or dry-runs it after a real run, as py-git-client does after
   `ec98edc`.

6. **Sync (and pull) and clean** the same way: their code runs handed off too (`GitClient.run_command`),
   `clean` and `clean --dry-run` with the plan they're given, sync's network plan the handed one,
   and its final branch statuses read on it rather than in worker threads. `sync --dry-run` was
   already one execution: it dry-runs one plan of fetches and trunk updates, its reads plans of
   their own. `commands_run_each_plan_once` covers them all. Sync after a bottom PR merged starts
   fewer git processes (22 for one branch, from 25; 30 for ten, from 32), its reads in the rounds of
   one execution.

Next, the pin moves past py-git-client's `ec98edc` (to `main`, where `rebase_merges`, which the pin's
branch commit `7c86c90` added, has landed as #133), finding what other commands still execute a plan
twice. The `ErrorBoundary`s that only keep a failed node from running again (`_read_all`,
`_write_configs`', `execute_github`'s) go then, with the checkpoints of the other commands.

**Checks, and `Evidence`.** A check that decides which read comes next from the last one (the
landed check: trees, ancestry, a merge tree, the base, changed files, patch IDs, merges) joins a
command's plan through `Evidence` (`git_stack/evidence.py`), not rewritten as `Map`s by hand.
`evidence.add_checks(plan, ...)` adds each check to the plan as a `Map`; run, it calls the ordinary
check function with its reads answered from the plan's results, and where a read isn't answered yet,
the read joins the plan as a node and the check runs again once it is, so a round's reads are asked
for every check at once. That's what stays; what goes is `ask()` making and executing plans of its
own. The check cache, which a check reads and writes, is read once and written when the command
ends (`StackCore.writing_checks`), so a check inside a `Map` writes nothing but memory. Simple checks
and reads (a conflict check, a ref resolve) are written as nodes directly, where a converted command
needs them.

Done already: `info`'s colour query and an integration push's clean-worktree check no longer run in
threads beside other work (overlapping them again is for their commands' conversions, as
`ConfigColorbool` and a status node beside the `GitHubQueries` nodes). The two threads left,
`info`'s branch-status workers (`StackClient.info`) and the push destination probes (`GitClient`'s
default-branch checks), go with their commands' conversions (`LsRemote` nodes for the probes).

**What py-git-client needs, as we find it.** We work on py-git-client too: each gap becomes a change
there (its own PR, then a pin update here), not a workaround in git-stack. Known so far, to confirm
as each conversion reaches it:

1. *GitHub writes and reads as nodes* (done, at the pin). Every GitHub write git-stack makes has a
   node, and about ten of its GraphQL reads select what `GitHubQueries` doesn't decode (live
   protection fields, `stack`, `baseChanges`, `body`, the viewer's open pull requests,
   `merged_heads`, `source_landings`), which `GitHubQueries.select` reads, batched as the other
   reads are. With those, push's and sync's GitHub work joins the plan, ordered after the live
   protection reads it depends on.
2. *Reading a stopped rebase's state.* `rebasing_in` reads `rebase-merge/head-name` and
   `update-refs` from the git directory in Python. `RebaseInProgress` may cover it; if it doesn't
   give the branches `--update-refs` will move, that's a node to add (a `Map` must stay pure, so it
   can't read the files itself).
3. Anything else a conversion finds git-stack doing outside a node, listed here as it's found.

Already in the library, so git-stack's own work: `Switch` and `BranchCreate` (for `switch_create`'s
direct `switch(create=...)`), `Revert`, `CheckRefFormat`, `ConfigColorbool`, `LsRemote`, `WithGit`,
`InProgress`, and the plan's own threads for parallel groups.

## Push preview

`push --dry-run` puts Git's atomic dry-run porcelain report on the Plan, using the
same destinations and leases as a push. The preview skips hooks and publication
side effects. Once py-git-client's `Push` supports executing its own dry run and
returning per-destination results, the preview can use that node directly.

## After the port: less performance testing

(The maintainer, after the first three ports.) Once every command runs its git through Plan nodes,
py-git-client is responsible for how many processes a plan starts, so git-stack can drop most of its own
performance testing, as long as it uses the API correctly:

- Remove the operation-count tests (`tests/test_operations_*.py`, their pins, and `tests/large/`'s re-run
  of them), `tests/operations.py`'s `expect_operations`, and the `performance-tests` job in `project.yml`.
- Keep what tests *using the API correctly*, which no library test can: that a command asks for a
  branch's reads in one round rather than one branch at a time (the `Evidence` tests in
  `tests/test_evidence.py` are of this kind), and the tests of what falls back when a plan fails.
- Keep the performance log (`stack.perfLog`): it reports a real run, which is how a regression in the library
  or in how a command uses it gets found.

The tags `before-py-git-client-0.1.0` and one after the port are for comparing real runs, not tests.
