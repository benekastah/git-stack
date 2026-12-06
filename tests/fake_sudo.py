"""A sudo for the profiling tests: logs its arguments to $FAKE_SUDO_LOG, says yes to `-v`,
and runs the rest of the command line, without -n, as the user it is."""

import os
import subprocess
import sys


def main() -> None:
    args = sys.argv[1:]
    with open(os.environ["FAKE_SUDO_LOG"], "a", encoding="utf-8") as log:
        log.write(" ".join(args) + "\n")
    if args == ["-v"]:
        sys.exit(int(os.environ.get("FAKE_SUDO_REFUSE", "0")))
    if args[:1] == ["-n"]:
        args = args[1:]
    sys.exit(subprocess.run(args, check=False).returncode)


if __name__ == "__main__":
    main()
