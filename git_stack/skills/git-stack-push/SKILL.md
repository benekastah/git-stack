---
name: git-stack-push
description: Publish local stacked branches and their pull requests with git stack push. Use to publish a new stack, update remotes after a local restack, or diagnose a refused push.
---

# Publish a stack

Read `git-stack` first for selection, ownership and timing. Check
`git stack info --all` and publish only the intended stack. Push
uses leases, sets upstreams and updates pull request bases.

Follow the open-PR checks in `git-stack` before pushing or running
`git stack prs`. Preserve queued PRs and warn before updates that could
invalidate approvals.

Before pushing a rearranged stack or updating its PRs, verify the bases and
merge queue status of all affected PRs and confirm that the user's approval
covers publication and any retargeting. Follow the approval rules in
`git-stack`, including for drafts.

- Use `git stack push` for the current stack or `git stack push <branch>` for a
  named stack. Pass `-g` to include its group. Use `--remote <name>` to
  select one remote when tracked branches use several.
- Use `git stack push --prs` to publish and open missing draft pull requests,
  from the bottom of the stack through the current branch (or the branches
  named); `--all-prs` opens them for every branch. `git stack prs` and
  `git stack sync --prs` select the same way (`prs --all`, `sync --all-prs`).
  Both `git stack push --prs` and `git stack prs` can also retarget existing
  PRs, edit their descriptions, and update their GitHub stack links. Compare
  existing PR bases with the intended remote parents before running either.
- With work stacked on an integration root, start from a clean worktree.
  Push rebuilds the integration from local tips, restacks the selected work,
  and publishes both. Use `git-stack-integrate` for a stopped merge and
  `git-stack-restack` for a stopped rebase. Recheck the affected PRs after
  resolving the operation and before retrying the push.

If a lease fails or the upstream has commits the stack hasn't pulled,
inspect what changed. Use `git-stack-pull` to take upstream work locally or
`git-stack-sync` to update and publish. A remote branch with the same name
that isn't your branch's upstream may belong to someone else. Verify its
ownership before setting it as the upstream.

Ask before using `--force` to replace commits or write to a protected
destination, and before `--allow-shared` to publish shared work. Use
`--override` with explicit approval for protected PR updates.
To rebuild GitHub stack membership, use `--prs --rebuild-pr-stack` after
inspecting the full stack, checking every affected PR, and getting approval.
Show the user eligible draft closures and get approval before adding
`--close-blocking-drafts`. Legacy `--prs --force` combines all of those
permissions. Git still checks leases.
