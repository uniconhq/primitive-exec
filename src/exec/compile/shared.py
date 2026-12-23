"""What every part of compiling shares: the caps, the compile error, the
sources as prepared, and reading and writing the files a compile takes and
makes."""

import hashlib
import os
import re
import stat
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

LOG_LIMIT = 64 * 1024
BINARY_LIMIT = 32 * 1024 * 1024
TOO_LARGE = "the program would be larger than 32 MB\n"
"""A zip application, a jar or a folder program is written by exec, which
the compiler's file-size limit does not hold, so its size is checked once
it is written, and a write that fails is taken as one over it."""
DIGEST = re.compile(r"^[0-9a-f]{64}$")
PLAIN_START = re.compile(r"[A-Za-z0-9_]")
C_LITERAL = (
    r'"[^"\\\n]*+(?:\\.[^"\\\n]*+)*+"?'
    r"|'[^'\\\n]*+(?:\\.[^'\\\n]*+)*+'?"
)
JAVA_TEXT_BLOCK = r'"""[^"\\]*+(?:(?:\\.|"(?!""))[^"\\]*+)*+(?:""")?'
NOISE = {
    "c": re.compile(rf"{C_LITERAL}|/", re.DOTALL),
    "java": re.compile(rf"{JAVA_TEXT_BLOCK}|{C_LITERAL}|/", re.DOTALL),
}
"""A whole literal, or a `/` that may open a comment. Every part is
possessive, so a literal is read once."""


class CompileError(Exception):
    """The entrant's folder cannot be compiled as it is. The message is one
    line of the compile log."""


@dataclass(frozen=True)
class Sources:
    """The source folder as copied for compiling, by paths relative to the
    copy. `sources` are those the compiler is given; `main_class` is, for
    Java, the class the jar runs, with its package.
    """

    files: list[str]
    sources: list[str]
    entry: str
    main_class: str | None = None


def read_text(path: Path) -> str:
    """A file over `BINARY_LIMIT`, which could make no program, is a compile
    error before it is read, since exec reads it whole, outside any box."""
    if path.stat().st_size > BINARY_LIMIT:
        raise CompileError(f"the source file {path.name} is larger than 32 MB")
    return path.read_bytes().decode("utf-8", errors="replace")


def argument(path: str) -> str:
    """A relative path as a compiler argument, never read as an option or an
    argument file."""
    return path if PLAIN_START.match(path) else f"./{path}"


def code_only(text: str, language: str) -> str:
    """The text with each comment and string or character literal replaced by
    one space. Nothing is read twice, so the time is linear in the length
    of the text whatever it holds.
    """
    noise = NOISE[language]
    kept: list[str] = []
    position = looked = 0
    while found := noise.search(text, looked):
        start, end = found.span()
        if text[start] == "/":
            follower = text[start + 1 : start + 2]
            if follower == "/":
                end = text.find("\n", start + 2)
            elif follower == "*":
                end = text.find("*/", start + 2)
                end = -1 if end < 0 else end + 2
            else:
                looked = end
                continue
        kept += (text[position:start], " ")
        if end < 0:
            return "".join(kept)
        position = looked = end
    kept.append(text[position:])
    return "".join(kept)


def copy_plain(origin: Path, target: Path) -> str:
    """Copy the plain file at `origin`, never through a link, and return its
    SHA-256."""
    descriptor = os.open(origin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as source:
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode) or found.st_size > BINARY_LIMIT:
            raise ValueError(f"{origin.name} is not a plain file of at most 32 MB")
        with target.open("xb") as copy:
            while chunk := source.read(1 << 20):
                digest.update(chunk)
                copy.write(chunk)
                if copy.tell() > BINARY_LIMIT:
                    raise ValueError(f"{origin.name} grew past 32 MB")
    return digest.hexdigest()


def plain_folder(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def plain_files(folder: Path) -> list[tuple[str, Path]]:
    """Every plain file under `folder`; links are passed over. No process of
    the box is left to change the tree as it is read."""
    found: list[tuple[str, Path]] = []
    if not plain_folder(folder):
        return found
    for directory, _, names in folder.walk():
        for name in names:
            path = directory / name
            if stat.S_ISREG(path.lstat().st_mode):
                found.append((path.relative_to(folder).as_posix(), path))
    return sorted(found)


def write_folder(
    files: list[tuple[str, Path]],
    target: Path,
    start: str,
    written: Mapping[str, bytes] | None = None,
) -> None:
    """Write a folder program to `target`, its files stored uncompressed, so
    the folder's size in a box is what they hold, and the file the run
    starts from as the archive's comment."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as archive:
        archive.comment = start.encode("utf-8")
        for name, path in files:
            archive.write(path, name)
        for name, content in (written or {}).items():
            archive.writestr(name, content)
