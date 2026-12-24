# git-stack's own rules

What's true of git-stack alone. `AGENTS.md` has the rules it shares with every project
made from python-template; where the two disagree, this file wins. Keep this file current when
the shape of the code or a rule here changes. The README is the user documentation, and the
man page is generated from it.

## Versioning

`version.txt` holds git-stack's version and nothing else (`0.2.0`); setuptools reads it, and so does
`git_stack/_version.py` in a checkout. A pull request doesn't change it: a version is released by
changing it, in a pull request of its own, and when that lands on `main`,
`.github/workflows/release.yml` makes the GitHub release `v<version>` at that commit, with notes
generated from the pull requests since the last (`dev.py release`; a suffix, as PEP 440 spells it in
`0.3.0rc1`, makes it a pre-release, since setuptools reads the file as a Python version). Builds between releases report the last release and the commit they're built
from (see `build_version`), which is what tells them apart in performance logs.

## Command interaction

Commands must run without interactive user input. Do not prompt or read
stdin for user input. Use explicit arguments to authorize changes and
offer a preview or actionable diagnostic when a user needs to inspect them.
The one exception is `GIT_STACK_SAMPLE=1`, which a person sets to profile a
command, and whose `sudo` may ask for a password (see `git_stack/profiler.py`).

## GitHub access

GitHub-backed `push`, `sync`, and remote deletions by `clean` or `untrack`
consult live PR state before changing refs. Other commands access GitHub only with `--prs` or when they are
GitHub-specific. The Git adapter never starts `gh`. `--override` grants PR write
consent. Push and sync protect queued and merge-ready PRs using GitHub's live
merge state and review decision. Standalone `prs`, remote deletions, and draft
closures also protect individual approvals. Preserve the legacy `--force`
behavior. Tests must cover merge-ready and queued PRs, approvals on blocked
PRs, and unavailable checks.
Sync's paginated GitHub landing and ref-protection queries use the command Plan. Each batch has an error boundary so a failed repository
check does not poison later checks. Expanding Maps follow the adapter's pagination rules in the
same query checkpoint. The adapter checks the results before syncing writes or publishing.
Use bounded `GitHubQueries.select` batches for numbered PR fields and orphan checks.
Read the draft repository ID and default branch together with their typed query nodes.
A pull request's retarget or description change is py-git-client's `UpdatePullRequest`
(`GitHubAdapter.update_pull_requests`), given the pull request as read with `LIVE_PR_FIELDS`
beside the live protection check, in an error boundary as the push is; a batch's changes GitHub
confirmed are recorded even where another failed. GitHub's stacks of pull requests are py-git-client's
stack nodes (`CreateStack`, `AddToStack`, `Unstack`, `pull_request_stack`) through the adapter's REST
transport (`request_rest`, `gh api`); a repository without them answers creation with no stack, and
any other refusal fails the command. Drafts are `CreatePullRequest`s (`create_draft_pull_requests`),
which maintainers can modify, and closing orphaned drafts is `ClosePullRequest` (`close_orphans`).

## Shape of the code

- `git_stack/stack.py` (`StackClient`) and `git_stack/core.py` (`StackCore`) do
  the work. `git_stack/git.py` (`GitClient`) runs git; the adapters in
  `git_stack/adapters/` say which branches were merged, locally or by asking
  GitHub. The GitHub adapter validates PR changes before an atomic push and
  plans any retargets that must run before publication. PR protection uses
  live GitHub state before writes. The Git push leases still guard ref
  updates independently. Publish the whole selection with one leased atomic
  Git push. Use py-git-client's structured push report for multiple push URLs.
  `GitClient.push`, `push_report` and `delete_remote_branch` (so push, sync and clean) run it as
  `git_client.plan.Push` nodes in a Plan (`GitClient._push_updates`): one `git push`, and a rejection is
  `PushRejectedError`'s whole `PushResult`. The nodes run inside an `ErrorBoundary`, so a command's
  plan executed again later doesn't run a failed push again. A plan captures git's output, so it's shown when the push ends,
  not as it runs.
  Configured-remote fetches use one Plan Fetch per remote to preserve live output and FETCH_HEAD.
  Report the outcome of each push destination when publication fails. Leave
  partial updates in place and suggest a leased atomic rollback only for
  confirmed changes at an unambiguous, independently addressable destination
  after checking PR protection. Treat reports that could refer to more than one
  URL due to redaction as uncertain. Print the selected Git executable in
  rollback commands. Report PR edits left by a failed push.
  Recheck known GitHub stacks before unstacking them for retargets. Batch
  draft creation, eligible retargets and description updates in bounded GraphQL
  requests on stdin. Batch commit subject reads for the branches that need
  drafts. Before protection preflight and draft creation, enforce `stack.maxPrDepth` per
  root-to-leaf path, reserving capacity for existing open PRs. `prs`, `push --prs` and `sync --prs`
  open drafts through one selection (`StackCore.pull_request_scope`, kept in `StackClient.new_pr_scope`
  for the command): the current or named branches and every branch below them, or all with `--all` /
  `--all-prs` or a group, so a draft never waits on a parent's that was never opened. Check live PR protection
  before mutating existing PRs.
  Use the native GitHub display for linked PRs in a valid stack, including
  grouped branches. Render the group in the body of PRs outside a native stack.
  Record confirmed creations and retargets even if another mutation failed. The
  first draft uses the repository's default-branch template even on first push.
  Read the root tree once to locate its template directories.
  `--rebuild-pr-stack` authorizes a rebuild. `--close-blocking-drafts`
  separately authorizes eligible closures, after a fresh check of authorship,
  stack membership, PR protection and open dependents. Legacy `--force` with
  PR management authorizes both.
  Batch the orphan checks and do read-only rebuild preflight before the live
  push protection checks. Keep live protection ahead of writes.
  Push scopes PR discovery to the selection, including group members needed
  for full PR descriptions. An integration push checks the worktree is
  clean after the destination checks, before preparing the push.
  Push and sync can reuse the API's default for a single github.com repository
  reached over direct HTTPS. Other remotes, ssh ones included, use
  live HEAD probes for the fetch remote and any separate push destinations.
  Concurrent destination probes isolate Git launches and join before
  publication; push's and sync's are nodes of their plan, asked in one round (`destination_check`,
  `protected_destinations`). Push batches commit history reads and patch reads for replay
  comparisons before adopting upstream rebases. Adoption proceeds parent
  first, choosing the fork from the current refs and reusing the results for
  the exact commit ranges it verifies. A checkout update invalidates batched
  replay results. When Git reads attributes from a configured tree, verify each
  replay at adoption because a ref update can change that tree.
  Branch containment uses trees and ancestry when they prove a
  fast-forward result and a merge tree for the remaining checks.
- `GitClient` uses py-git-client for Git subprocesses and bulk ref and config
  operations. Each branch config write runs in a Plan execution of its own through `WriteConfig`,
  so callers control when each save or recovery record takes effect; `config_set_all` writes several
  in one, in order, stopping at the first that fails, for records that take effect together (push's
  pulled tips). A step that decides what to write (`evidence.stage`) writes nothing: inside
  `deferring_writes` the writes are kept, and read back as if made, for the `Map` acting on the
  decision to add as `config_writes` nodes. Info batches
  fallback line counts for all selected branches in one `git diff-tree --stdin` invocation.
  `git_stack/git_command.py` selects `$GIT_STACK_GIT` or Git on PATH
  for each invocation. Git-stack never uses libgit2 (pygit2) itself: every read and
  write goes through py-git-client, which answers in process where it can. Sync and
  pull run Git operations through Plan nodes, including reads outside the batched
  merge checks. The snapshot owns the library's cache for Git metadata queries. Per-command
  reference caches live in `GitClient`. git-stack starts no threads of its own for
  overlapping work: that's for nodes of the command's plan (docs/plan-port.md). The one execution of
  push's, sync's and clean's plan runs on a thread of its own (`GitClient.run_command`,
  `git_stack/handoff.py`), which never runs beside the command's: its code, in the thread it's called
  in (where a Ctrl-C lands), hands its nodes to the execution and waits for them.
  GitClient uses py-git-client's descriptor isolation for every launch, including
  branch-status workers, integration pushes, snapshots and temporary patch readers.
- Sync fast-forwards an upstream with unseen merges before restacking when
  it extends the local branch on the same parent history. A pending record
  settles the base and pulled upstream only once the exact upstream commit
  belongs to the local branch. Diverged merges still need manual integration.
- `git_stack/stacks.py` (`Stacks`) holds the tracked branches as trees, with
  the rules for groups and ownership, without touching the repository.
  `StackCore.stacks()` reads it, a command changes it in memory, and
  `StackCore.save()` writes only what changed. Walk and change the tree through
  it rather than with a `{branch: parent}` map of your own.
  Explicit local deletion by `untrack` requires selecting the children and
  applies the selection child-first. A merged removal can reparent children.
- `git_stack/integrations.py` keeps integration roots out of `Stacks`. Its branch config
  records exact tips, merge evidence, build inputs and pending publication. Group
  integrations also record the group selector and resolve its current leaves at refresh.
  The merge checkpoint stores only the step and HEAD so it can advance without rewriting those
  inputs. A build that cherry-picks pins its plan on disk. Fast-forward changes to
  independent, linear sources can extend a previous build, and successful builds
  reuse a detached worktree. Worktree creation and removal, cherry-picks, skips, and
  aborts each run in their own Plan through the GitClient for that operation.
  A conflict in an existing integration keeps the cache only if the failed step
  aborts and leaves a clean detached worktree. Existing stopped operations are recoverable.
  Sync records merged source tips and stack selectors before untracking
  them so a retry can recover the inputs, group scope and remote. A sync or pull that untracks a selected group's
  work above an integration keeps the group and remote in memory, and records them
  (`retry_groups`) only for the integrations it didn't publish: at its end, or as an error
  (or Ctrl-C) passes through, so a sync that publishes every integration it untracked work
  on writes nothing. A process killed outright
  records nothing (see `docs/issues.md`). Cleanup keeps
  newly verified landing proof in the retirement metadata until a rebuild records
  the new inputs. Queued remote deletions
  retain their dependent branches and leases. The checkout recovery marker
  survives worktree cleanup.
  The refresh commands order selected source stacks before the integration builds, then
  use the ordinary single-parent rebase path for the work above each integration.
  Local restack adds each integration's tracked sources and their ancestors to its selection.
  `StackCore.restack_all` rebases branches that follow one another (`chain_to_restack`) with one
  `git rebase --update-refs` of the last (`restack_chain`): git moves none of them until the rebase
  finishes, so an abort changes nothing and one rebase resolves every conflict. Where each branch
  was is recorded first, in one setting on the first branch, `stackPendingRestackBatch`, "<its
  parent> <the commit it's rebased onto> <branch>:<tip before> ...", and removed once the bases are
  written, so a rebase that stops, or a process that's interrupted or killed, is recorded by
  `settle`: `batch_settlements` records each base, once every branch has moved and has it in its
  history, as the tip its parent was rebased to, found in the parent's reflog, which is exact
  however far the parent has moved on since (a commit on it, an amend). A branch git-stack can't put in a chain (merge commits, another worktree, no commits of its
  own, another branch pointing into the range, which `--update-refs` would move) goes through
  `restack_branch` one at a time. That path uses `Rebase(rebase_merges=True)` for
  clean two-parent merges whose parents descend from the recorded base or are
  already reachable from the new base. It uses the same pending restack recovery.
  Restack consults GitHub merge evidence only with `--prs`. The initial PR lookup
  for restack, pull and sync, when enabled, is scoped to their selected work. Live push protection
  also checks PRs that target a ref being changed.
- Each command is a module in `git_stack/commands/` with `register`, `run` and
  `show`: `run` does the command and returns a dataclass result, and `show`
  prints it as text. With `--json`, the CLI prints the result as JSON instead
  (see below), so the result has to hold everything the command reports.
- Each git call is slow enough to add up, so `GitClient` reads branch config
  and refs in bulk and caches them. Refs are cached only within a command (see
  `GitClient.snapshot`): a command that changes anything is `@exclusive`, which
  takes the snapshot under the lock, and one that only reads is `@snapshot`.
  A `@snapshot` command writes only to record a restack or pull finished by
  hand (see `StackClient.settled_stacks`): it checks for one without the lock
  or a write, and takes the lock only while it records one, which forgets
  what the snapshot read before (see `StackCore.exclusive`). Nothing git-stack
  starts, git's hooks included, runs git-stack: a command that holds the lock
  makes a hook's `git stack` wait for it forever, and running git-stack from a
  hook is not supported. Run git through `GitClient` so the snapshot is forgotten when a git command
  may change refs, and only add a command to `READ_ONLY_COMMANDS` if it never
  does. The stale-trunk-base check reuses results from the check cache when
  its commit IDs describe an unmodified history graph. The check cache
  (`git_stack/check_cache.py`) is read once and written once, when a command
  ends (`StackCore.writing_checks`, which the `exclusive` and `snapshot`
  decorators hold, and so does a command that takes the lock itself, like
  `clean`): a check takes its remembered answer as an input and gives the
  new one back, so checks can become nodes of a command's plan
  (docs/plan-port.md).
- `info` uses the evidence Plan for branch details so merge and patch checks can batch
  across branches. Evidence belongs to the executing thread, leaving concurrent integration
  root reporting and GitHub lookup independent. Line counts are computed only when requested
  with `--line-counts`.
- `git_stack/evidence.py` puts checks that read git into a `GitClient.plan()` (a py-git-client `Plan`) as
  nodes, so their reads are answered together, with each other's and the plan's. A check is an
  ordinary function (`GitAdapter.merge_state`) that reads through `GitClient`; while
  `GitClient.evidence` is set, a read that takes a git process (a merge tree, patch ids, the files
  changed, a walk) looks for its answer in the `Evidence`, and if it isn't there, notes the read as a
  node and raises `NeedsEvidence`, which ends that run of the check. `add_checks` adds each check as an
  expanding `Map`: it runs the check, and where the check stopped returns the nodes it wanted (which
  join the plan, fresh nodes that the plan answers with one git where checks want the same read,
  as py-git-client groups equal nodes) and a `Map` of them that records their
  answers and runs the check again, till it finishes; one that raises has `Failed`, and its caller asks
  it itself when it's its turn. `ask` adds checks to a plan of its own and executes it; a read that
  fails fails only the checks waiting for it (a plan runs the rest), which run once more without the
  Evidence, so the error is the one they raise alone. A check is the
  same function of the same reads, so what it decides doesn't change, only the processes it starts.
  `stage` runs a step of a command the same way, a function that only reads, as a node of the
  command's plan, its result read by a `Map` that acts on it once; `GitClient.run_step` executes one
  (docs/plan-port.md, phase D), and `execute_plan` refuses to run the command's plan from inside one.
  `sync` (`StackClient.classify`) asks the adapter whether every branch has landed in its parent before
  the first is synced, using an error boundary on the Plan that holds fetch and publication.
  The boundary keeps batched read failures local so the existing fallback still runs; a branch is judged against the commits it has then: one whose parent took
  commits from its upstream (`SyncState.changed`) or was untracked is asked again when its turn comes.
  `restack` asks the same for the branches it selects, and so do `push`, `prs` and the integration
  refresh (`StackClient.skip_merged`, `classify_together`): the branches whose parent has moved since
  their recorded base are asked together, so a stack whose branches all changed starts the checks'
  processes once, not per branch. A `Map` is taken to read and write nothing, so checks are added to a
  plan before the writes that may change what they read. A read added to `GitClient` that starts a
  process asks `self.evidence` first. A conflict check and a containment check of the same two commits
  share one `merge-tree` read, keyed by their full ids (`GitClient._merge_tree_result`).
  `clean` uses one command Plan for fetch, trunk updates, merge evidence, PR
  protection, deletions and checkout. The evidence batch shares whole-commit
  patches across overlapping history walks with the same patch settings.
  For large literal path sets on bounded linear ranges, merge and revert
  checks use batched raw diffs to select commits before hashing whole patches.
  Keep the original walk order for revert detection. Use Git's path history
  for ranges with merges, where pruning depends on the selected paths.
  Its checkpoints apply removals parent first
  and recheck a changed parent or upstream. Independent leaf deletions share a
  leased, non-atomic push per remote and a local branch deletion. A partial
  failure leaves a branch tracked unless its required deletions succeeded.
  Cleanup verifies that the local branch and its parent still have the tips
  used for the merge check after the push and before removing the local branch.
  `clean --dry-run` uses the current refs and already-fetched upstream tips.
  It projects trunk fast-forwards into its command snapshot before checking
  removals and reports only the predicted branch changes.
`sync` restacks branches that follow one another, and have nothing in their upstream to take or pull
  (`SyncState.deferred`, `StackClient.flush_restacks`), with one rebase, as `restack` does
  (`StackCore.restack_all`); the first branch that has something to take or pull, or that isn't
  unmerged, flushes the ones before it, so each such branch still sees its parent restacked.
- Progress and warnings are events (`git_stack/events.py`), passed to the
  client's `on_event`. `git_stack/output.py` turns them into text, or into JSON
  lines.
- When `stack.perfLog` is set, `git_stack/performance.py` records one timeline at
  the library's `PerformanceRecorder` and both `gh` launch sites. CatFile work
  contributes active intervals to Git time. Reads the library answers in process
  start no launch, so they are part of the remaining wall time. Branch-status workers and
  linked-worktree clients share the command's recorder. Keep subprocess input,
  output and environment out of the timeline.
  The CLI writes the command line, version and timeline to `stack.perfLog`,
  capped by `stack.perfLogMaxBytes`. Tests configure their own log paths.
- `git_stack/profiler.py` profiles a command when `GIT_STACK_PROFILE` or
  `GIT_STACK_SAMPLE` is set: `cli.main` runs it under cProfile, or reruns it in a
  child process, without those variables, with the sampling profiler attached
  through `sudo`. It writes one pstats file per process, says where on stderr,
  never on stdout, and prunes the directory to `GIT_STACK_PROFILE_MAX_MB`. The
  tests' environment has no `GIT_*` variables, so it's off there unless a test
  sets it.
- `git_stack/_version.py` reads the package version from `version.txt` (or, installed, from the
  package's metadata) and adds the source commit to performance reports when it can identify it.
- A value from a fixed set (an option's, a setting's, GitHub's) is an enum,
  converted where it's read (e.g. `Delete`, `Ownership`, `GitHubState`), so
  the code compares members rather than strings, and adding a value happens in
  one place. Give it the values the outside world uses, so JSON output, which
  prints an enum as its value, doesn't change.
- The runtime dependency on py-git-client brings pygit2 with it, which git-stack never imports. Integration
  fixtures use the installed Git.

- `git_stack/skills/<name>/SKILL.md` are agent skills for people's agents, kept short and pointing at
  `git stack --help` and the README for detail. `tests/test_skills.py` checks that every
  `git stack ...` command they show parses with `cli.build_parser()`, so a renamed command or
  flag fails there. Change a skill with the behavior it describes. `git_stack/skills.py` and
  `install-skills` link them into each agent's skills directory; `AGENTS` there says which agents
  it knows, so another is one entry.

## Don't break output formats

Scripts, editors and other tools (e.g. move-forward) parse git-stack's output,
so these are interfaces:

- **`--json`**, which every command takes before or after its name: a JSON
  object per event, one per line, then a `result` or `error` line. An event's
  JSON `type` is its class's
  `event_type`, and its fields are its dataclass fields. A result's fields are
  its dataclass fields, under the names `git_stack/json_fields.py` gives them
  (e.g. `json_name("stacks")`). So renaming or removing a field of an event or
  result, or an `event_type`, breaks scripts, even when it's only a refactor.
- **`info --json`**, which prints a single list, for compatibility. Line counts
  compare each tracked tip's tree with its recorded base, counted together by
  one batched diff. Other commands that list stacks omit the counts
  in text and return `null` for them in JSON.
- **The scripting commands** (`parent`, `base`, `show-stack`), which print one
  thing per line, and `show-stack --quiet`'s exit status.
- **Exit statuses**: 0 on success, 1 when a command fails, and 2 (from
  argparse) for arguments it doesn't understand.

Adding an event type, a field or a result field is fine. Renaming, removing or
changing the meaning of one isn't, nor changing a value's type (e.g. a string
to a list). If a change seems to need it, add the new form alongside the old one
and ask first. The README's "JSON output" section documents each command's
result; keep it in step with the result types.

Text meant for people (messages, `info`'s tree) can change.

## Tests

- `tests/test_cli.py` checks how each command maps its arguments and prints its
  result, with a mock `StackClient` (made once, as `create_autospec` is slow,
  and reset for each test); the other tests run git-stack against real
  repositories (see `tests/helpers.py`), copied for each test from ones
  `repo_template` builds once per worker. `Repo.stack` runs the command line in
  the test process, which is much quicker than starting one; only
  `tests/test_end_to_end.py` runs it as a separate process (`Repo.stack_process`),
  for what only that checks, like the entry point. A new command or `--json`
  result needs a case in `test_json_prints_the_result_on_stdout`, unless it doesn't use
  the `StackClient` (`install-skills`), which tests its own. The `gh`
  fixture's fake GitHub (`tests/fake_gh.py`) answers git-stack's `gh`
  commands in the test's process too (`InProcessGh`), and as a command for
  `Repo.stack_process`.
- `tests/conftest.py` isolates Git and libgit2 from the developer's configuration.
  Each test gets its own global config and runs from a directory outside any
  repository. It unsets `NO_COLOR`, which spares every command that prints the stack a
  `git config --get-colorbool`, and so changes the processes it runs.
  `tests.stack_entry` installs that config for libgit2 in child processes.
  Code that names `ROOT` (`dev.py`, `dev_project.py`) still runs there.
  `git_calls` records git-stack's subprocesses. Fixture setup uses `Repo.git`.
- A test that hangs fails rather than hold up the run. A process a test starts and
  waits for goes through `tests/helpers.py`'s `run_process` (or `start_process` and
  `kill_tree`), which kills it with what it started, its process group or (on Windows)
  its tree, past its timeout. `tests/conftest.py`'s `fail_hung_test` prints every
  thread's traceback and ends the test's process past `HANG_TIMEOUT`, for what has no
  timeout of its own, like a thread waiting for git-stack's lock. Give a process or a
  wait that only a hang would keep from finishing `tests/helpers.py`'s `PROCESS_TIMEOUT`,
  which stays under `HANG_TIMEOUT`, and keep both short enough that a hang reports itself inside
  CI's job time limits.
- Performance tests declare how many git processes and `gh` commands they may run, with
  `tests/operations.py`'s `expect_operations(git=N, gh=M)`: as a decorator for the whole test
  body, or as a `with` target for a block (e.g. one stack size in a loop). It counts what git-stack
  starts (like `git_calls`) and what it runs against `tests/fake_gh.py`,
  in this process or in a `Repo.stack_process` one, which it counts from outside (git's own
  `GIT_TRACE2_EVENT`, and the calls fake gh keeps), so nothing cached in Python skews it; use that
  for performance tests, with the `separate_processes` fixture, which refuses `Repo.stack` (in this
  process). A test's setup goes in fixtures or before the `with`. Running more fails and lists the
  commands that ran; running fewer warns (`UnderBudget`) to lower the number to what ran, so an
  improvement is kept and the next is looked for.
- `tests/test_operations_*.py` allot the operations of each command at 1, 3 and 10 branches. `tests/large/`
  re-runs those scenarios, with their allotted counts, in a repository of 500,000 commits and 5,000
  branches (`tests/large_repo.py` builds it with `git fast-import`; pytest's cache keeps it, and each
  test gets a copy whose git objects are hard links, so it must be on the cache's filesystem, never a
  RAM-backed `/tmp`), and `test_distance.py` adds stacks forked 1, 7 and 30 days before a main that gets
  500 commits a day. They're marked `large`, collected only with `-m large` (`dev.py large-tests`) and
  never by `dev.py tests`; they report each block's time and never assert it. `tests/test_large_repo.py`
  builds a tiny one in the default run.
- The performance tests (`tests/test_operations_read_only.py`, `tests/test_operations_local_rewriting.py`
  and `tests/test_operations_github.py`) are left out of `dev.py tests` (pyproject.toml's `addopts`
  ignores them, even when named as a path: `dev.py tests PATH` for one of them runs nothing and
  fails), and run in CI as the Linux-only `performance-tests` job in `project.yml`. By hand, on any
  system: `python3 dev.py tests -o addopts="-n auto" <those three files>`. `tests/test_operations.py`,
  which tests the counter itself, is in the default run.
- The man page, `man/git-stack.1`, is generated from the README by
  `dev.py man` (the template's), and `dev.py static` fails if it's out of
  date: the pre-commit hook regenerates it (or run `python3 dev.py man`).

## Linux, macOS and Windows

On top of `AGENTS.md`'s rules:

- **Never detect the system to change which git or gh commands run**, or their arguments: they must
  work the same on Linux, macOS and Windows. What differs between systems is how Python runs them
  (paths, how a process is started, a lock, a link), not what is run, so a command starts the same
  processes everywhere. (This is why one system's
  count of the performance tests' processes holds for all three.)
- Compare paths as `Path`s, not as strings: git writes Windows paths with `/`.
  To tell whether two paths name the same file, use `git.same_file`, since
  resolving a path doesn't fix its case.
- Name a branch to git as `refs/heads/<name>` (or `refs/remotes/<remote>/<name>`),
  never by its bare name, which git takes for a tag of the same name first. Only
  `git switch` takes a bare name, through `GitClient.switch` (which turns off git's
  ambiguity warning, as a branch can't be meant by a tag's name).
  `tests/test_branch_names.py` runs commands with a tag named like every branch
  and fails on git's "ambiguous" warning; add a case there for a new command.
- Run git through `GitClient`.
- A feature that needs a Unix-only module or call keeps it behind a function
  with a Windows version too, as `git_stack/file_lock.py` does. `dev.py static`
  type-checks as if on Linux, and `dev.py types-other-platforms` (which CI runs)
  as if on Windows and macOS, so basedpyright sees each version, and reports a
  call one of them lacks.
- In tests, make a fake command with `install_command` (`tests/helpers.py`).

## Where git-stack differs from the template

Keep these when resolving a `copier update`'s conflicts:

- `dev_project.py` adds to `dev.py`: `types-other-platforms`, the man page's
  SYNOPSIS (`MAN_SYNOPSIS`), and install's `blame.ignoreRevsFile` and its running
  `git stack install-skills` (not an `install_links()` entry, since the links are
  directory links Windows needs a junction for, which that command makes).
- `pyproject.toml`: every setting the template doesn't have, and every value
  that differs from it, e.g. setuptools and its `data-files` (the man page;
  the package is at the root, not in `src/`), `distlib` in `dev`, Ruff's
  line length, extra rules, `force-exclude` and `dev.py`'s exclusions, and
  basedpyright's `include` and relaxed rules.
- CI: `.github/workflows/project.yml` runs the type checks as if on Windows
  and macOS. `ci.yml` has two edits of git-stack's, each commented: the tests
  job sets up the Windows Dev Drive (`.github/actions/fast-temp`), and the
  time limits. `tests/conftest.py`
  gives CI 8 test workers. `.github/workflows/measure.yml`, `large.yml` and `release.yml` are git-stack's own.
- The extra lines in `.gitattributes` and `.gitignore`.
