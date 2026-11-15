"""Evict everything the machine's cache at `/cache` holds, as exec does at
the start of a step, with the cap at nothing and every store entry old
enough to free. Run in the image, with `/cache` mounted."""

import os
import sys


def main() -> None:
    sys.path.insert(0, "/usr/local/lib/unicon-exec")
    from exec.compile import evict

    os.environ[evict.CAP_VARIABLE] = "0"
    evict.STALE_SECONDS = -60
    evict.tidy()


if __name__ == "__main__":
    main()
