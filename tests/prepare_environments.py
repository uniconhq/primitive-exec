"""Assemble the test lock with the real offline installer inside the slim image."""

import json
import sys
from pathlib import Path


def main() -> None:
    sys.path.insert(0, "/usr/local/lib/unicon-exec")
    from exec.box import box_users, set_up_step, step_memory_kb
    from exec.compile import cache
    from exec.compile.environment import LockedSet, assembled, read_lock

    root = Path("/work")
    lock = json.loads(Path("/fixture.json").read_bytes())
    (languages,) = lock["sets"]["task"].values()
    root.mkdir(parents=True, exist_ok=True)
    file = root / "lock.json"
    file.write_text(json.dumps(lock))
    locked = LockedSet(file, "task", "file:///archives")
    set_up_step(box_users(), step_memory_kb())
    for language in languages:
        assembled(root, read_lock(locked, language))
    (cache.CACHE / "test-lock.json").write_text(file.read_text())


if __name__ == "__main__":
    main()
