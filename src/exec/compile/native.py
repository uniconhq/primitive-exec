"""C, C++ and Rust: whether a source defines `main`, and the gcc and rustc
command lines."""

import json
import re
from pathlib import Path, PurePosixPath

from exec.compile.environment import Lock, tool
from exec.compile.shared import Sources, argument, code_only

RUST_MAIN = re.compile(r"(?<![\w.:])fn\s++main\s*+\(")
"""A function named `main`: `fn main(`, not a method reached through `.`
or a path."""
PKG_CONFIG_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")
PKG_CONFIG_FOLDERS = (PurePosixPath("lib/pkgconfig"), PurePosixPath("share/pkgconfig"))
"""Where pkg-config, its prefix `/env`, looks for a package's `.pc` file."""
LINKED = ["-I/env/include", "-L/env/lib", "-Wl,-rpath,/env/lib"]
"""What a program linked against the task's conda packages compiles with;
its run then sees `/env` too."""
WITH_FLAGS = 'flags=$(pkg-config --cflags --libs {names}) || exit; exec "$@" $flags'
"""The shell line that runs the compiler with pkg-config's flags after its
arguments, split as pkg-config prints them."""

C_MAIN_NAME = re.compile(r"(?<![\w.:>])main\s*+\(")
C_STOP = re.compile(r"[;{}]")
C_PARAMETERS_LIMIT = 2000
C_AFTER_PARAMETERS_LIMIT = 200
"""How far a C or C++ `main(` may be from the `)` that closes its parameters,
and that `)` from the `{` of its body, for the file to count as defining main."""


def c_holds_main(text: str) -> bool:
    """Whether a C or C++ source defines `main`.

    Each `main(` is checked against the first `;` or brace after it, found
    once for every `main(` before it, so the code is read in one pass.
    """
    code = code_only(text, "c")
    stop = closing = -1
    for match in C_MAIN_NAME.finditer(code):
        opened = match.end()
        if stop < opened:
            found = C_STOP.search(code, opened)
            if found is None:
                return False
            stop = found.start()
            start = max(0, stop - C_AFTER_PARAMETERS_LIMIT - 1)
            closing = max(code.rfind("(", start, stop), code.rfind(")", start, stop))
        if (
            code[stop] == "{"
            and closing >= opened
            and code[closing] == ")"
            and closing - opened <= C_PARAMETERS_LIMIT
        ):
            return True
    return False


def command(
    sources: Sources, language: str, binary: str, folder: Path, lock: Lock
) -> list[str]:
    """gcc's command line for C or C++. It is linked statically, but where
    the lock lists conda packages of the task's own: then it is linked
    against them in `/env`, with the flags pkg-config gives for each `.pc`
    file they install, read in the box, header-only ones too."""
    others = [path for path in sources.sources if path != sources.entry]
    if language == "c":
        compiler = [tool(folder, "gcc"), "-x", "c", "-std=gnu17"]
    else:
        compiler = [tool(folder, "g++"), "-x", "c++", "-std=gnu++20"]
    line = [
        *compiler,
        # The same answers on ARM as on x86-64, where a plain char is signed
        # and a multiply and an add are rounded one by one.
        "-fsigned-char",
        "-ffp-contract=off",
        "-O2",
        "-pipe",
        # The toolchain's glibc keeps threads in a libpthread of their own,
        # which a static link leaves out without it.
        "-pthread",
        *(LINKED if lock.packages else ["-static"]),
        "-DONLINE_JUDGE",
        "-iquote",
        ".",
        "-o",
        binary,
        *map(argument, [sources.entry, *others]),
        "-lm",
    ]
    names = pkg_config_names(folder, lock.packages)
    if not names:
        return line
    script = WITH_FLAGS.format(names=" ".join(names))
    return ["/bin/sh", "-c", script, "sh", *line]


def pkg_config_names(folder: Path, packages: list[str]) -> list[str]:
    """The pkg-config names of the `.pc` files the conda `packages` install,
    from each one's record in its `conda-meta/`."""
    names = set()
    for record in sorted((folder / "conda-meta").glob("*.json")):
        document = json.loads(record.read_text(encoding="utf-8"))
        if document.get("name") not in packages:
            continue
        for each in document.get("files", []):
            path = PurePosixPath(each)
            if path.suffix == ".pc" and path.parent in PKG_CONFIG_FOLDERS:
                names.add(path.stem)
    return sorted(name for name in names if PKG_CONFIG_NAME.fullmatch(name))


def rust_holds_main(text: str) -> bool:
    return RUST_MAIN.search(code_only(text, "c")) is not None


def rust_command(sources: Sources, binary: str, folder: Path, lock: Lock) -> list[str]:
    """rustc's command line, from the entry, the crate's root, which names
    its other files as modules."""
    assert lock.edition is not None  # read_lock gives Rust's lock its edition
    return [
        tool(folder, "rustc"),
        "--edition",
        lock.edition,
        "-O",
        "-o",
        binary,
        argument(sources.entry),
    ]
