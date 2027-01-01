"""The wheels of a toolchain, from PyPI. A wheel is only unpacked: no program
of the environment is asked where its files go."""

import io
import re
import zipfile
from collections.abc import Iterator
from configparser import ConfigParser
from pathlib import Path, PurePosixPath
from typing import IO, Any, BinaryIO, cast

from installer.destinations import SchemeDictionaryDestination
from installer.records import RecordEntry
from installer.scripts import Script
from installer.utils import (
    SCHEME_NAMES,
    Scheme,
    canonicalize_name,
    parse_metadata_file,
)

from exec.compile import cache
from exec.compile.apart import ChildError, apart
from exec.shared import PrimitiveError

WHEEL_NAME = re.compile(r"^[A-Za-z0-9_.+!-]+\.whl$")
UNPACK_KB = 256 * 1024
"""The most memory unpacking a wheel takes: it reads the list of its files,
and the files a piece at a time."""
PURELIB = Scheme("purelib")
COMMAND = re.compile(r"([\w.-]+)\s*:\s*([\w.-]+)\s*(?:\[.*\])?")
"""The module and the function of a command, and what it needs besides."""


def stored(
    links: dict[str, str], wheel: dict[str, Any], site: str, fetched: Path
) -> Path:
    """The store entry of a `wheel`, its files where they go under `/env` for a
    Python whose packages are in `site`."""
    name: str = wheel["file_name"]
    if not WHEEL_NAME.fullmatch(name):
        raise PrimitiveError("the environment names an unsafe wheel piece")

    def unpacked(source: Path, entry: Path) -> None:
        try:
            apart(lambda: store(source, entry, name, site), UNPACK_KB)
        except ChildError as error:
            raise PrimitiveError(
                f"the locked wheel {name} could not be installed: its installer {error}"
            ) from None

    python = PurePosixPath(site).parent.name
    return cache.stored_file(links, wheel, unpacked, fetched, python)


def store(source: Path, entry: Path, name: str, site: str) -> None:
    """A wheel's store entry. It depends on what the wheel holds alone, not on
    the `name` it is locked by, since the entry is every task's."""
    try:
        with zipfile.ZipFile(source) as archive:
            unpack(archive, entry, site)
    except Exception as error:
        raise PrimitiveError(
            f"the locked wheel {name} could not be installed: "
            + (str(error) or repr(error))
        ) from error


def unpack(archive: zipfile.ZipFile, entry: Path, site: str) -> None:
    """Write every file of a wheel, whatever its `RECORD` says of it, but its
    bytecode, which could say other than its source."""
    info = info_folder(archive)
    python = PurePosixPath(site).parent.name
    schemes = {
        "purelib": f"/{site}",
        "platlib": f"/{site}",
        "scripts": "/bin",
        "headers": f"/include/{python}/{project(info)}",
        "data": "/",
    }
    target = SchemeDictionaryDestination(
        schemes,
        interpreter="/env/bin/python3",
        script_kind="posix",
        destdir=str(entry),
        overwrite_existing=True,
    )
    records = []

    def write(scheme: Scheme, path: str, content: IO[bytes], runs: bool) -> None:
        written = target.write_file(scheme, path, cast("BinaryIO", content), runs)
        records.append((scheme, written))

    record, installer = f"{info}/RECORD", f"{info}/INSTALLER"
    for item in archive.infolist():
        scheme, path = place(item.filename, info)
        if "__pycache__" in path.split("/")[:-1] or path in (record, installer):
            continue
        if not item.is_dir():
            runs = scheme == "scripts" or bool(item.external_attr >> 16 & 0o111)
            with archive.open(item) as content:
                write(scheme, path, content, runs)
        elif ".." not in path.split("/"):
            folder = f"{schemes[scheme]}/{path}".lstrip("/")
            (entry / folder).mkdir(parents=True, exist_ok=True)
    for each in commands(archive, info):
        command = target.write_script(each.name, each.module, each.attr, each.section)
        records.append((Scheme("scripts"), command))
    write(PURELIB, installer, io.BytesIO(b"installer\n"), runs=False)
    records.append((PURELIB, RecordEntry(record, None, None)))
    target.finalize_installation(PURELIB, record, records)


def info_folder(archive: zipfile.ZipFile) -> str:
    """The folder that says what the wheel is."""
    parts = (name.partition("/") for name in archive.namelist())
    found = {top for top, inside, _ in parts if inside and top.endswith(".dist-info")}
    if len(found) != 1:
        raise ValueError(f"it has {len(found)} .dist-info folders, not one")
    (info,) = found
    archive.getinfo(f"{info}/RECORD")
    said = parse_metadata_file(archive.read(f"{info}/WHEEL").decode())
    if not str(said["Wheel-Version"]).startswith("1."):
        raise ValueError(f"its Wheel-Version is {said['Wheel-Version']}, not 1.x")
    return info


def project(folder: str) -> str:
    """The project a wheel's `.dist-info` or `.data` folder is named by, which
    may each spell it, and its version, their own way."""
    return canonicalize_name(folder.rsplit(".", 1)[0].rsplit("-", 1)[0])


def place(name: str, info: str) -> tuple[Scheme, str]:
    """Which of the places a wheel may have files in one goes to, and its path
    there."""
    top, _, rest = name.partition("/")
    if not top.endswith(".data") or project(top) != project(info):
        return PURELIB, name
    scheme, _, path = rest.partition("/")
    if rest and scheme not in SCHEME_NAMES:
        raise ValueError(f"{name} is in no folder a wheel's data may have")
    return Scheme(scheme or "data"), path


def commands(archive: zipfile.ZipFile, info: str) -> Iterator[Script]:
    listed = f"{info}/entry_points.txt"
    if listed in archive.namelist():
        yield from described(archive.read(listed).decode())


def described(entry_points: str) -> Iterator[Script]:
    """The commands an `entry_points.txt` describes."""
    config = ConfigParser(delimiters="=", interpolation=None)
    config.optionxform = str  # type: ignore[assignment,method-assign]
    config.read_string(entry_points)
    for section in ("console_scripts", "gui_scripts"):
        for name, value in config.items(section) if section in config else ():
            found = COMMAND.fullmatch(value)
            if found is None:
                raise ValueError(f"its command {name} is {value!r}")
            yield Script(name, found[1], found[2], "console")
