"""Reading the program before any compiler runs: its items' files, put in
one folder, and the entry named or found. Plain Python in exec, outside any
box, on exec's own copy.
"""

import math
import os
import re
import shutil
import time
from pathlib import Path, PurePosixPath

from exec.compile.recipes import Recipe, recipe
from exec.compile.shared import CompileError, Sources, read_text
from exec.shared import no_room

FOLDER_LIMIT = 1000
NAMES_SHOWN = 10
PREPARE_SECONDS = 10
"""How long reading and copying the source folder may take, before any
compiler runs."""
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def prepare(
    program: tuple[Path, ...],
    source: Path,
    language: str,
    entry: str | None,
    deadline: float = math.inf,
) -> Sources:
    """Copy the program's items into the one folder `source` and work out
    what to compile. For C and C++ a source other than the entry that holds
    main is left out.

    Everything here is linear in the size of the folder, so the deadline is
    a backstop, checked between files: a folder that still takes that long
    ends as `compile_error` with a line in the log, never as the step
    killed at its time limit.
    """
    sources = prepare_folder(program, source, language, entry, deadline)
    prepared = recipe(language).prepared
    return sources if prepared is None else prepared(sources, source)


def in_time(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise CompileError(
            f"reading the source folder took longer than {PREPARE_SECONDS} seconds"
            " and was stopped"
        )


def prepare_folder(
    program: tuple[Path, ...],
    source: Path,
    language: str,
    entry: str | None,
    deadline: float = math.inf,
) -> Sources:
    """As `prepare`, a notebook still as it was written."""
    own = recipe(language)
    origins = program_files(program, deadline)
    files = sorted(origins)
    for path in files:
        if PurePosixPath(path).parts[0] in own.links:
            raise CompileError(
                f"the program holds {path}, where {own.name} programs have "
                f"their locked {PurePosixPath(path).parts[0]}"
            )
    if entry is not None:
        entry = entry_path(entry, files)
    if len(files) == 1:
        name, main_class = single_file(origins[files[0]], own)
        copy_file(origins[files[0]], source / name)
        return Sources([name], [name], name, main_class)
    for path in files:
        in_time(deadline)
        copy_file(origins[path], source / path)
    sources = [path for path in files if path.endswith(own.extensions)]
    if entry is None:
        entry = find_entry(source, sources, own, deadline)
    elif entry not in sources:
        raise CompileError(
            f"the entry {entry} is not a {own.name} source file"
            f" ({', '.join(own.extensions)})"
        )
    main_class = None
    if own.main_class is not None:
        main_class = own.main_class(read_text(source / entry), entry)
    elif own.alone:
        sources = without_other_mains(source, sources, entry, own, deadline)
    return Sources(files, sources, entry, main_class)


def without_other_mains(
    source: Path, sources: list[str], entry: str, own: Recipe, deadline: float
) -> list[str]:
    kept = []
    for path in sources:
        in_time(deadline)
        if path == entry or not holds_main(source / path, own):
            kept.append(path)
    return kept


def program_files(
    program: tuple[Path, ...], deadline: float = math.inf
) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for item in program:
        if item.is_dir():
            named = {path: item / path for path in folder_files(item, deadline)}
        else:
            named = {item.name: item}
        for path, origin in named.items():
            if path in found:
                raise CompileError(f"two items of the program hold {path}")
            found[path] = origin
    return found


def folder_files(folder: Path, deadline: float = math.inf) -> list[str]:
    """Every regular file under `folder`. Links are neither followed nor
    listed."""
    found: list[str] = []
    entries = 0
    for directory, folders, names in folder.walk():
        in_time(deadline)
        entries += len(folders) + len(names)
        if entries > FOLDER_LIMIT:
            raise CompileError(
                f"the source folder holds more than {FOLDER_LIMIT} files and folders"
            )
        for name in names:
            path = directory / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(folder).as_posix()
            try:
                relative.encode("utf-8")
            except UnicodeEncodeError:
                shown = os.fsencode(relative).decode("utf-8", errors="replace")
                raise CompileError(
                    f"the file name {shown} in the source folder is not UTF-8"
                ) from None
            found.append(relative)
    if not found:
        raise CompileError("the source folder holds no files")
    return sorted(found)


def entry_path(entry: str, files: list[str]) -> str:
    path = PurePosixPath(entry)
    relative = path.as_posix()
    if path.is_absolute() or ".." in path.parts or relative not in files:
        raise CompileError(f"the entry {entry} is not a file of the program")
    return relative


def find_entry(
    folder: Path, sources: list[str], own: Recipe, deadline: float = math.inf
) -> str:
    """The entry when none was named: the one source, or the one that holds
    main, for a language whose recipe tells.
    """
    name = own.name
    if not sources:
        raise CompileError(
            f"the program holds no {name} source file ({', '.join(own.extensions)})"
        )
    if len(sources) == 1:
        return sources[0]
    if own.holds_main is None:
        raise CompileError(
            f"the entry is not clear: the program holds {len(sources)}"
            f" {own.many}; name the one to run as the entry"
        )
    holders = []
    for path in sources:
        in_time(deadline)
        if holds_main(folder / path, own):
            holders.append(path)
    if len(holders) == 1:
        return holders[0]
    one, many = own.mains
    if holders:
        shown = ", ".join(holders[:NAMES_SHOWN])
        if len(holders) > NAMES_SHOWN:
            shown += f" and {len(holders) - NAMES_SHOWN} more"
        found = f"{shown} each {many}"
    else:
        found = f"no {name} source {one}"
    raise CompileError(
        f"the entry is not clear: {found}; name the file to start from as the entry"
    )


def holds_main(path: Path, own: Recipe) -> bool:
    assert own.holds_main is not None
    return own.holds_main(read_text(path))


def single_file(path: Path, own: Recipe) -> tuple[str, str | None]:
    """The name the only file of a folder is compiled under, and for Java the
    class the jar runs. Java is named after the public top-level type, as
    javac requires.
    """
    if own.named is not None:
        return own.named(path)
    name = source_name(path, own.extensions)
    if own.main_class is None:
        return name, None
    return name, own.main_class(read_text(path), name)


def source_name(source: Path, suffixes: tuple[str, ...]) -> str:
    """The name the source is compiled under: its own, so the log names the
    contestant's file, unless it could be read as an option or a path.
    """
    name = source.name
    if SAFE_NAME.fullmatch(name) and name.endswith(suffixes):
        return name
    return "main" + suffixes[0]


def copy_file(origin: Path, target: Path) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
    except OSError as error:
        if full := no_room(error):
            raise full from error
        raise CompileError(
            f"the program could not be copied to compile it: {error.strerror}"
        ) from None
