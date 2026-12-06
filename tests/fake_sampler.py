"""Python's sampling profiler, for the profiling tests, which can't attach to a process: given
`attach ... -o <file> <pid>`, it writes <file> as the real one would (a pstats file, here of
nothing) and logs its arguments to $FAKE_SAMPLER_LOG."""

import cProfile
import os
import sys


def main() -> None:
    args = sys.argv[1:]
    with open(os.environ["FAKE_SAMPLER_LOG"], "a", encoding="utf-8") as log:
        log.write(" ".join(args) + "\n")
    cProfile.Profile().dump_stats(args[args.index("-o") + 1])


if __name__ == "__main__":
    main()
