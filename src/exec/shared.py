"""What every part of exec shares: limits, names, the declaration, and the
error that ends the step."""

import errno
import functools
import re
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = 6
OUTPUT_LIMIT = 32 * 1024 * 1024
"""The most bytes a run's standard output and outbox hold together."""
KEPT_OVER_LIMIT = 1024 * 1024
"""What is kept of the standard output of a run over its output limit: enough
to see what it printed, so that every run of a step may go over and the
step's artifact stays within what forge reads."""
OUTBOX_FILES = 1000
"""The most files and folders the outboxes of a run hold together, shared
equally between its programs: forge reads at most 1024 files of a run."""
OUTBOX_PATH = 900
"""The longest path in an outbox, in bytes: forge reads one of 1024, with
`out/<item>/<program>/` before it."""
RUN_PATH = "/env/bin:/usr/local/bin:/usr/bin:/bin"
FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
"""A name a data item is placed under in `/data`: never `.` or `..`, never
a path, never hidden."""
UNSAFE_CHARACTERS = frozenset('\\?#%:*"<>|[')


def outbox_name_ok(name: str) -> bool:
    """The rule forge holds an upload's name to (`filename_problem`), for a
    name a folder lists: Linux has already kept it to one part of 1 to 255
    bytes, and never `.` or `..`."""
    return (
        not any(
            each in UNSAFE_CHARACTERS or ord(each) < 32 or each == "\x7f"
            for each in name
        )
        and name == name.strip()
        and name.lower().rstrip(".") != ".git"
        and name.lower() != "git~1"
        and name != ".gitattributes"
        # A byte that is not UTF-8 is listed as a surrogate.
        and not any("\udc80" <= each <= "\udcff" for each in name)
    )


DECLARATION = Path("/usr/local/lib/unicon-exec/primitive.yaml")


@functools.cache
def declared() -> dict[str, Any]:
    """exec's `primitive.yaml`, the one home of the figures and rules it
    declares and reads at run time."""
    document: dict[str, Any] = yaml.safe_load(DECLARATION.read_text())
    return document


def form(name: str) -> dict[str, Any]:
    found: dict[str, Any] = declared()["forms"][name]
    return found


class PrimitiveError(Exception):
    """The primitive could not do its work at all.

    The message is one sentence for a person and becomes `error` in
    `outputs.json`, which the harness turns into a `system_error`.
    """


def no_room(error: OSError) -> PrimitiveError | None:
    """The step's error for a write the step's disk had no room for. A full
    disk is the machine's to fix, never the entrant's however much they
    gave, so it ends the step as a `system_error` against the primitive."""
    if error.errno != errno.ENOSPC:
        return None
    return PrimitiveError(f"the step's disk is full: {error.strerror}")
