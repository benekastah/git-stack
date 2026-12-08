class StackError(Exception):
    pass


class BrokenStackError(StackError):
    """A branch's metadata doesn't match the repository, so it can't be restacked."""


class UnseenUpstreamMerges(StackError):
    """The upstream has merge commits that a cherry-pick cannot preserve."""

    def __init__(self, branch: str, commits: tuple[str, ...]) -> None:
        super().__init__(
            f"{branch}'s upstream contains unseen merge commits; inspect and integrate them manually "
            "before syncing or pushing"
        )
        self.commits = commits
