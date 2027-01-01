"""The conda packages of a toolchain. rattler unpacks each archive and reads
the list of what it installs; exec places those files itself, since rattler
writes through a package's links, and out of the folder it installs in."""

import contextlib
import json
import mmap
import os
import re
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from rattler import PackageRecord, package_streaming
from rattler.package import PathsJson, PrefixPlaceholder

from exec.compile import cache, wheels
from exec.compile.placing import Placing, TakenError
from exec.shared import PrimitiveError

PREFIX = "/env"
"""The prefix every box sees a toolchain at, written into what is
installed."""
PACKAGES = "lib/python*/site-packages"
"""Where a folder holds its Python's packages."""
NO_PYTHON = "the locked packages for Python come with no Python"
LISTS = (
    "info",
    *("info/paths.json", "info/files", "info/has_prefix", "info/no_link"),
    "info/link.json",
)
"""The files of a package that say what it installs, and their folder."""
UNPACKERS = 4
"""How many archives are unpacked at once."""


def stored(
    links: dict[str, str], pieces: list[dict[str, Any]], fetched: Path
) -> list[Path]:
    """The store entry of each of the lock's conda `pieces`."""

    def entry(piece: dict[str, Any]) -> Path:
        name: str = piece["file_name"]
        suffix = ".conda" if name.endswith(".conda") else ".tar.bz2"

        def unpack(source: Path, folder: Path) -> None:
            with installing(name):
                # rattler tells the two kinds of archive apart by their names.
                package_streaming.extract(source.rename(f"{source}{suffix}"), folder)

        return cache.stored_file(links, piece, unpack, fetched, "conda")

    with ThreadPoolExecutor(UNPACKERS) as pool:
        return list(pool.map(entry, pieces))


@contextlib.contextmanager
def installing(name: str) -> Iterator[None]:
    """Name the package a fault in what it holds is of."""
    try:
        yield
    except PrimitiveError, OSError:
        raise
    except Exception as error:
        raise PrimitiveError(
            f"the locked package {name} could not be installed: "
            + (str(error) or repr(error))
        ) from error


def place(
    pieces: list[dict[str, Any]], entries: list[Path], placing: Placing
) -> PurePosixPath | None:
    """Place the lock's `pieces` from their store `entries`, and return where
    in the folder its Python has its packages, none without a Python. Of
    packages that hold one file, conda installs that of the one that needs the
    others, so it is placed first."""
    records = []
    named = {}
    for piece, entry in zip(pieces, entries, strict=True):
        with installing(piece["file_name"]):
            record = read_record(piece["record"])
        if record.name.normalized in named:
            raise PrimitiveError(f"two locked packages are {record.name.normalized}")
        named[record.name.normalized] = piece["file_name"], entry
        records.append(record)
    python = next((each for each in records if each.name.normalized == "python"), None)
    site = packages_folder(python) if python else None
    for record in reversed(PackageRecord.sort_topologically(records)):
        name, entry = named[record.name.normalized]
        with installing(name):
            place_package(name, entry, record, placing, site)
    return site


def read_record(record: dict[str, Any]) -> PackageRecord:
    """rattler reads a record only from a file."""
    with tempfile.NamedTemporaryFile("w", prefix="exec-", suffix=".json") as file:
        json.dump(record, file)
        file.flush()
        return PackageRecord.from_index_json(Path(file.name))


def packages_folder(python: PackageRecord) -> PurePosixPath:
    """Where the locked `python` has its packages, which a build without the
    global interpreter lock says itself."""
    release = ".".join(map(str, python.version.as_major_minor() or ()))
    said = python.python_site_packages_path or f"lib/python{release}/site-packages"
    if not PurePosixPath(said).full_match(PACKAGES):
        raise PrimitiveError(f"the locked Python has its packages at {said}")
    return PurePosixPath(said)


def place_package(
    name: str,
    entry: Path,
    record: PackageRecord,
    placing: Placing,
    site: PurePosixPath | None,
) -> None:
    """Place one package. `site` is where the folder's Python has its packages,
    and so where one for any Python goes."""
    moved: dict[str, PurePosixPath] = {}
    if record.noarch.python:
        if site is None:
            raise PrimitiveError(NO_PYTHON)
        moved = {"site-packages": site, "python-scripts": PurePosixPath("bin")}
    listing = read_list(name, entry)
    installed: list[str] = []
    # Links are not followed, so a file read is one the archive held.
    held = {folder / each for folder, _, names in entry.walk() for each in names}
    for listed in listing.paths:
        source = entry / listed.relative_path
        path = PurePosixPath(listed.relative_path)
        if path.parts[0] in moved:
            path = moved[path.parts[0]].joinpath(*path.parts[1:])
        if listed.path_type.directory:
            with contextlib.suppress(TakenError):
                placing.target(path / "_", name)
            continue
        if source not in held:
            raise PrimitiveError(
                f"the locked package {name} lists a file it does not hold, {path}"
            )
        installed.append(str(path))
        with contextlib.suppress(TakenError):
            if source.is_symlink():
                placing.link(str(source.readlink()), path, name)
            elif listed.prefix_placeholder is None:
                placing.file(source, path, name)
            else:
                with source.open("rb") as content:
                    parts = with_prefix(content, listed.prefix_placeholder)
                    made = placing.written(parts, path, name)
                made.chmod(source.stat().st_mode)
    if moved:
        installed += place_commands(name, entry, placing, moved["site-packages"])
    # Where conda has it: what a program is linked with is read from it.
    about = {
        "name": record.name.normalized,
        "version": str(record.version),
        "build": str(record.build),
        "files": installed,
    }
    package = f"{about['name']}-{about['version']}-{about['build']}"
    path = PurePosixPath("conda-meta", f"{package}.json")
    placing.written([json.dumps(about).encode()], path, name)


def read_list(name: str, entry: Path) -> PathsJson:
    """What the package in `entry` installs. Exec reads it as root, so none of
    its lists may be a link, which may lead anywhere."""
    for each in LISTS:
        if (entry / each).is_symlink():
            raise PrimitiveError(f"the locked package {name}'s {each} is a link")
    return PathsJson.from_package_directory_with_deprecated_fallback(entry)


def with_prefix(
    content: BinaryIO, placeholder: PrefixPlaceholder
) -> Iterator[bytes | memoryview]:
    """`content` with `/env` where it names the prefix it was built at. In a
    binary file each text keeps its length, what follows the name moved up."""
    named, binary = placeholder.placeholder.encode(), placeholder.file_mode.binary
    if not os.fstat(content.fileno()).st_size:
        return
    with mmap.mmap(content.fileno(), 0, access=mmap.ACCESS_READ) as held:
        at = 0
        for found in re.finditer(
            re.escape(named) + (rb"[^\0]*" if binary else b""), held
        ):
            yield held[at : found.start()]
            text = found[0].replace(named, PREFIX.encode())
            yield text.ljust(len(found[0]), b"\0") if binary else text
            at = found.end()
        yield held[at:]


def place_commands(
    name: str, entry: Path, placing: Placing, site: PurePosixPath
) -> list[str]:
    """Write the commands of a package for any Python, as a wheel's."""
    described = entry / "info/link.json"
    if not described.is_file():
        return []
    noarch = json.loads(described.read_bytes())["noarch"]
    commands = "\n".join(["[console_scripts]", *noarch.get("entry_points", [])])
    python = f"{PREFIX}/bin/{site.parent.name}"
    installed = []
    for command in wheels.described(commands):
        _, content = command.generate(python, "posix")
        path = PurePosixPath("bin", command.name)
        with contextlib.suppress(TakenError):
            placing.written([content], path, name).chmod(0o555)
        installed.append(str(path))
    return installed
