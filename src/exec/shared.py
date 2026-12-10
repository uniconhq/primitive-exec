"""What every part of exec shares: the contract version, the most a
program may leave in its outbox, the `PATH` every box gets, a plain file
name, its declaration, and the error that
ends the step, a full disk's among them.
"""

import errno
import functools
import re
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = 6
OUTPUT_LIMIT = 32 * 1024 * 1024
"""The most bytes a run's standard output and outbox hold together."""
OUTBOX_FILES = 1000
"""The most files and folders a program's outbox may hold."""
RUN_PATH = "/env/bin:/usr/local/bin:/usr/bin:/bin"
FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
"""A name a data item is placed under in `/data`: never `.` or `..`, never
a path, never hidden."""
UNSAFE_CHARACTERS = frozenset('\\?#%:*"<>|[')


def outbox_name_ok(name: str) -> bool:
    """Whether an outbox entry may be copied under `name`: the rule forge
    holds an upload's name to (`filename_problem`)."""
    return (
        0 < len(name) <= 255
        and name not in (".", "..")
        and not any(
            each in UNSAFE_CHARACTERS or ord(each) < 32 or each == "\x7f"
            for each in name
        )
        and "/" not in name
        and name == name.strip()
        and name.lower().rstrip(".") != ".git"
        and name.lower() != "git~1"
        and name != ".gitattributes"
        # A byte that is not UTF-8 is listed as a surrogate.
        and not any("\udc80" <= each <= "\udcff" for each in name)
    )


DECLARATION = Path("/usr/local/lib/unicon-exec/primitive.yaml")
"""exec's `primitive.yaml`, which the image keeps beside exec's package."""


@functools.cache
def declared() -> dict[str, Any]:
    """exec's `primitive.yaml`, the one home of the figures and rules it
    declares and reads at run time."""
    document: dict[str, Any] = yaml.safe_load(DECLARATION.read_text())
    return document


def form(name: str) -> dict[str, Any]:
    """One form of the declaration."""
    found: dict[str, Any] = declared()["forms"][name]
    return found


def source_builds() -> dict[str, int]:
    """What the declaration says of building a locked package from its
    source: `time_ms`, the most one build may take, `memory_mb`, the box
    of one with no C code, and `c_memory_mb`, the box of one holding C
    code."""
    builds: dict[str, int] = declared()["source_builds"]
    return builds


class PrimitiveError(Exception):
    """The primitive could not do its work at all.

    The message is one sentence for a person and becomes `error` in
    `outputs.json`, which the harness turns into a `system_error`.
    """


def no_room(error: OSError) -> PrimitiveError | None:
    """The step's error for `error` when it is a write the step's disk had
    no room for (`ENOSPC`), or `None` for any other. A full disk is the
    machine's to fix, never the entrant's however much they gave, so it
    ends the step as a `system_error` against the primitive."""
    if error.errno != errno.ENOSPC:
        return None
    return PrimitiveError(f"the step's disk is full: {error.strerror}")
