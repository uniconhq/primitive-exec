"""The image's command: lay out the step, run it, and write `outputs.json`."""

import contextlib
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from exec.compile import cache
from exec.compile.evict import tidy
from exec.inputs import Item
from exec.prepare import SKIPPED, prepare
from exec.programs import run_batch
from exec.report import write_json
from exec.shared import SCHEMA_VERSION, PrimitiveError, no_room


def main(argv: list[str]) -> int:
    """Run the step folder `argv[1]` from the job's environment (`step`)."""
    return step(Path(argv[1]).absolute(), os.environ)


def step(root: Path, env: Mapping[str, str]) -> int:
    """Lay out the step folder `root` from the job's environment `env`,
    then run it. With no run left, write `skipped` and run nothing.

    What keeps the step from starting is its error in `outputs.json`, never
    in the log, which may be read by anyone who can see the job.
    """
    # A step whose job fetched nothing has no folder yet.
    root.mkdir(exist_ok=True)
    try:
        items = prepare(root, env)
    except Exception as error:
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
    """Hold the machine's cache to its cap, then run every item and write
    `outputs.json`: a batch's outputs, or the outputs alone of a step done
    once.

    Exits 0 whenever `outputs.json` was written, error or not; the harness
    reads the outcomes and any error from that file. A write the step's
    disk had no room for, wherever it failed, is the step's error too, and
    what exec wrote for the runs is removed first, so `outputs.json` has
    room.
    """
    try:
        if cache.in_use():
            tidy()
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
    """Remove what exec wrote under `root` for the runs, every run's output
    under `out/`, any compile folder left and a partial `outputs.json`, so
    a disk that had no room has room for `outputs.json`, whose error voids
    the runs' outputs."""
    found = [*(root / "out").glob("*"), *root.glob("compile-*")]
    for path in [*found, root / "outputs.json.partial"]:
        with contextlib.suppress(OSError):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
