"""Evict everything the machine's cache at `/cache` holds, as a step does
past the cap. Run in the image, with `/cache` mounted."""

import sys


def main() -> None:
    sys.path.insert(0, "/usr/local/lib/unicon-exec")
    from exec.compile import cache

    cache.make_room(0)


if __name__ == "__main__":
    main()
