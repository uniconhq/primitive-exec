"""What a step that was cut off left in its container. A container made for one
job goes with it; on a machine that runs every job in one container, nothing
one grading left may reach the next."""

import tempfile
import time
from pathlib import Path

from exec.box import BOX_ROOT, LOCK_ROOT, STEP_CGROUP, unmount
from exec.compile.cache import discard
from exec.compile.environment import ENV
from exec.shared import PrimitiveError

OWN_CGROUP = Path("/proc/self/cgroup")
KILL_SECONDS = 10


def clear() -> None:
    """Kill what an earlier step left running, its exec included, and remove
    its boxes, its temporary files and its `/env`. A container started again
    has the files alone. A step that finds itself in the step's cgroup is an
    exec started again beside the first, in the one job, and leaves them."""
    if "::/step/" in OWN_CGROUP.read_text():
        return
    try:
        if STEP_CGROUP.is_dir():
            kill()
            for cgroup, _, _ in STEP_CGROUP.walk(top_down=False):
                cgroup.rmdir()
        for box in BOX_ROOT.glob("*/box"):
            if box.is_mount():
                unmount(box)
        left = Path(tempfile.gettempdir()).glob("exec-*")
        for path in (BOX_ROOT, LOCK_ROOT, ENV, *left):
            discard(path)
    except OSError as error:
        raise PrimitiveError(
            f"what an earlier step left could not be removed, {error.filename}: "
            f"{error.strerror}"
        ) from error


def kill() -> None:
    (STEP_CGROUP / "cgroup.kill").write_text("1")
    deadline = time.monotonic() + KILL_SECONDS
    while "populated 1" in (STEP_CGROUP / "cgroup.events").read_text():
        if time.monotonic() > deadline:
            raise PrimitiveError("an earlier step's programs could not be stopped")
        time.sleep(0.01)
