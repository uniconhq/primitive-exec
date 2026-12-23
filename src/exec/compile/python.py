"""Python and notebooks: the check every source passes, and how a source
shows it is the entry."""

import re

from exec.compile.shared import Sources, argument

PYTHON_MAIN = re.compile(
    r"^if\s+(?:__name__\s*==\s*(['\"])__main__\1|(['\"])__main__\2\s*==\s*__name__)"
    r"\s*:",
    re.M,
)
BYTECODE = "/tmp/pycache"
"""The box's `/tmp`, since the sources are read-only in the box."""


def command(sources: Sources, interpreter: str) -> list[str]:
    return [
        interpreter,
        "-I",
        "-X",
        f"pycache_prefix={BYTECODE}",
        "-m",
        "py_compile",
        *map(argument, sources.sources),
    ]
