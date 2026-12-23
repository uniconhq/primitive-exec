"""The image's command: lay out the step, run it, and write `outputs.json`."""

import contextlib
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from exec import leftovers
from exec.box import box_users, set_up_step, step_memory_kb
from exec.compile import cache
from exec.inputs import Item
from exec.prepare import SKIPPED, prepare
from exec.programs import run_batch
from exec.report import write_json
from exec.shared import SCHEMA_VERSION, PrimitiveError, no_room


def main(argv: list[str]) -> int:
    if argv[1] == "--self-test":
        return self_test()
    return step(Path(argv[1]).absolute(), os.environ)


def self_test() -> int:
    """Make one box as a step does. A machine that runs its jobs in one
    container asks this before it takes any."""
    try:
        leftovers.clear()
        set_up_step(box_users(), step_memory_kb())
    except PrimitiveError as error:
        print(f"The sandbox cannot start: {error}.", file=sys.stderr)
        return 1
    return 0


def step(root: Path, env: Mapping[str, str]) -> int:
    """What keeps the step from starting is its error in `outputs.json`,
    never in the log, which may be read by anyone who can see the job.
    """
    # A step whose job fetched nothing has no folder yet.
    root.mkdir(exist_ok=True)
    try:
        items = prepare(root, env)
    except Exception as error:  # noqa: BLE001 a job's malformed input fails here in any way
        reason = str(error) if isinstance(error, PrimitiveError) else repr(error)
        write_json(
            root / "outputs.json", {"schema_version": SCHEMA_VERSION, "error": reason}
        )
        print("exec: the step could not start; outputs.json says why", file=sys.stderr)
        return 0
    if items is None:
        (root / SKIPPED).touch()
        return 0
    return run(root, items)


def run(root: Path, items: list[Item]) -> int:
    """Run every item and write `outputs.json`. Exits 0 whenever it was
    written, error or not; the harness reads the outcomes and any error
    from that file. On a full disk, what exec wrote for the runs is removed
    first, so `outputs.json` has room.
    """
    try:
        # Before the cache, whose lock a step cut off may still hold.
        leftovers.clear()
        with cache.exclusive():
            batch = run_batch(root, items)
        written: dict[str, object] = (
            {"schema_version": SCHEMA_VERSION, "outputs": batch[0]["outputs"]}
            if items[0].alone
            else {"schema_version": SCHEMA_VERSION, "batch": batch}
        )
    except (PrimitiveError, OSError) as error:
        failed = error if isinstance(error, PrimitiveError) else no_room(error)
        if failed is None:
            raise
        print(f"exec: {failed}", file=sys.stderr)
        written = {"schema_version": SCHEMA_VERSION, "error": str(failed)}
        cause = error if isinstance(error, OSError) else error.__cause__
        if isinstance(cause, OSError) and no_room(cause):
            emptied(root)
    write_json(root / "outputs.json", written)
    return 0


def emptied(root: Path) -> None:
    """Remove what exec wrote for the runs, so a full disk has room for
    `outputs.json`, whose error voids the runs' outputs."""
    found = [*(root / "out").glob("*"), *root.glob("compile-*")]
    for path in [*found, root / "outputs.json.partial"]:
        with contextlib.suppress(OSError):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
