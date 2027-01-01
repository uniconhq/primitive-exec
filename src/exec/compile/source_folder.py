"""Reading the program before any compiler runs: its items' files, put in
one folder, and the entry named or found. Plain Python in exec, outside any
box, on exec's own copy.
"""

import os
import re
import shutil
from pathlib import Path, PurePosixPath

from exec.compile.recipes import Recipe, recipe
from exec.compile.shared import CompileError, Sources, read_text
from exec.shared import no_room

FOLDER_LIMIT = 1000
NAMES_SHOWN = 10
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def prepare(
    program: tuple[Path, ...],
    source: Path,
    language: str,
    entry: str | None,
) -> Sources:
    """Copy the program's items into the one folder `source` and work out
    what to compile. For C and C++ a source other than the entry that holds
    main is left out.
    """
    sources = prepare_folder(program, source, language, entry)
    prepared = recipe(language).prepared
    return sources if prepared is None else prepared(sources, source)


def prepare_folder(
    program: tuple[Path, ...],
    source: Path,
    language: str,
    entry: str | None,
) -> Sources:
    """As `prepare`, a notebook still as it was written."""
    own = recipe(language)
    origins = program_files(program)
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
        copy_file(origins[path], source / path)
    sources = [path for path in files if path.endswith(own.extensions)]
    if entry is None:
        entry = find_entry(source, sources, own, one_item=len(program) == 1)
    elif entry not in sources:
        raise CompileError(
            f"{entry}, the file to start from, is not a {own.name} source file"
            f" ({', '.join(own.extensions)})."
        )
    main_class = None
    if own.main_class is not None:
        main_class = own.main_class(read_text(source / entry), entry)
    elif own.alone:
        sources = without_other_mains(source, sources, entry, own)
    return Sources(files, sources, entry, main_class)


def without_other_mains(
    source: Path, sources: list[str], entry: str, own: Recipe
) -> list[str]:
    kept = []
    for path in sources:
        if path == entry or not holds_main(source / path, own):
            kept.append(path)
    return kept


def program_files(program: tuple[Path, ...]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for item in program:
        if item.is_dir():
            named = {path: item / path for path in folder_files(item)}
        else:
            named = {item.name: item}
        for path, origin in named.items():
            if path in found:
                raise CompileError(f"two items of the program hold {path}")
            found[path] = origin
    return found


def folder_files(folder: Path) -> list[str]:
    """Every regular file under `folder`. Links are neither followed nor
    listed."""
    found: list[str] = []
    entries = 0
    for directory, folders, names in folder.walk():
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
        raise CompileError(
            f"{entry}, the file to start from, is not a file of the program."
        )
    return relative


def find_entry(
    folder: Path,
    sources: list[str],
    own: Recipe,
    *,
    one_item: bool,
) -> str:
    """The entry when none was named: the one source, or the one that holds
    main, for a language whose recipe tells, or else the one named main.

    A program of several items, such as an organiser's harness and a
    contestant's code, names its entry, or a file of the contestant's that
    holds main starts when the harness holds none. A name starts nothing
    there, or one named main would too.
    """
    name = own.name
    if not sources:
        raise CompileError(
            f"the program holds no {name} source file ({', '.join(own.extensions)})"
        )
    if len(sources) == 1:
        return sources[0]
    holders = []
    if own.holds_main is not None:
        sure = {}
        for path in sources:
            sure[path] = holds_main(folder / path, own)
        most = max(sure.values())
        holders = [path for path in sources if most and sure[path] == most]
        if len(holders) == 1:
            return holders[0]
    named = named_main(sources, own) if one_item else None
    if named is not None and (named in holders or not own.needs_mark):
        return named
    raise CompileError(
        f"Unicon can't tell which file starts: {start_unclear(sources, holders, own)}."
        f" {start_advice(sources, bool(holders), own, one_item)}"
    )


def named_main(sources: list[str], own: Recipe) -> str | None:
    """The one source at the program's top of the first of the recipe's
    `start_names` that any has, in capitals or not."""
    for name in own.start_names:
        if found := all_named(name, sources):
            return found[0] if len(found) == 1 else None
    return None


def all_named(name: str, sources: list[str]) -> list[str]:
    return [
        path
        for path in sources
        if "/" not in path and PurePosixPath(path).stem.casefold() == name
    ]


def start_unclear(sources: list[str], holders: list[str], own: Recipe) -> str:
    if own.holds_main is None:
        return f"the program holds {len(sources)} {own.many}"
    if not holders:
        return f"no {own.name} source holds {own.mark}"
    shown = ", ".join(holders[:NAMES_SHOWN])
    if len(holders) > NAMES_SHOWN:
        shown += f" and {len(holders) - NAMES_SHOWN} more"
    return f"{shown} each hold {own.mark}"


def start_advice(sources: list[str], held: bool, own: Recipe, one_item: bool) -> str:
    """What a contestant can do about it, who may have nowhere to name a
    file to start from."""
    if own.needs_mark and not held:
        return "Put it in the file that starts."
    if one_item and (mains := all_named("main", sources)):
        return (
            "Name only one file main, the one that starts: now"
            f" {', '.join(mains)} {'has' if len(mains) == 1 else 'have'} that name."
        )
    if one_item:
        return (
            f"Name the starting file {own.start_file}, outside any folder, or send one"
            " file."
        )
    if not held:
        return "Ask the organisers to say which starts."
    return (
        "Take it out of the files that don't start, or ask the organisers to say"
        " which starts."
    )


def holds_main(path: Path, own: Recipe) -> int:
    assert own.holds_main is not None
    return own.holds_main(read_text(path))


def single_file(path: Path, own: Recipe) -> tuple[str, str | None]:
    """The name the only file of a folder is compiled under, and the class
    that starts, for a language that names one."""
    if own.main_class is None:
        return source_name(path, own.extensions), None
    text = read_text(path)
    name = own.named(text) if own.named else source_name(path, own.extensions)
    return name, own.main_class(text, name)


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
