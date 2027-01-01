"""Assemble a locked toolchain once, into a read-only folder of the
machine's cache made of hard links into its store of unpacked packages.

Nothing a package holds runs here, nor is a program of the folder asked
anything: a package may replace any part of the toolchain. Packages are only
unpacked and linked, and what has to run, does so in a box (`bytecode`)."""

import json
import os
import platform
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from exec.compile import cache, conda, wheels
from exec.compile.apart import ChildError, apart
from exec.compile.bytecode import write_bytecode
from exec.compile.conda import PREFIX
from exec.compile.placing import Placing
from exec.compile.shared import DIGEST
from exec.shared import PrimitiveError

PLATFORMS = {
    "x86_64": "linux-64",
    "amd64": "linux-64",
    "aarch64": "linux-aarch64",
    "arm64": "linux-aarch64",
}
PIECES = ("conda", "pypi", "maven", "npm")
JAR_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*\.jar$")
NPM_NAME = r"(?:@[A-Za-z0-9_~-][A-Za-z0-9_.~-]*/)?[A-Za-z0-9_~-][A-Za-z0-9_.~-]*"
NPM_PATH = re.compile(rf"^node_modules/{NPM_NAME}(?:/node_modules/{NPM_NAME})*$")
"""Where npm's lock places a package: under `node_modules/`, or under
another package's own `node_modules/`, a name never `.` or `..`."""
CONDA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
JAVA_FOLDER = PurePosixPath("lib/java")
"""Where a folder holds the locked Maven jars, which every JVM's class path
names."""
JAVA_LIBRARIES = f"{PREFIX}/{JAVA_FOLDER}"
SECONDS = 25
"""How long after a toolchain's assembly began its packages' bytecode may still
be written, of the 40 seconds a step has for its toolchains and compiles."""
NPM_FOLDER = PurePosixPath("lib")
"""What a locked npm package's place in the lock, `node_modules/...`, is
under in a folder."""


@dataclass(frozen=True)
class Lock:
    """One language's part of the step's environment lock, its shape
    checked. `pieces` maps each piece's SHA-256 to its link."""

    fingerprint: str
    platform: str
    pieces: dict[str, str]
    conda: list[dict[str, Any]]
    pypi: list[dict[str, Any]]
    maven: list[dict[str, Any]]
    npm: list[dict[str, Any]]
    packages: list[str]
    """The conda packages the task asked for by name beside the
    toolchain, which a C or C++ program is linked against."""
    edition: str | None
    """The Rust edition the task asked for, which only Rust's lock holds."""


CONDA_FIELDS = {"sha256": str, "file_name": str, "size": int, "record": dict}
PYPI_FIELDS = {"sha256": str, "file_name": str, "size": int}
MAVEN_FIELDS = {"sha256": str, "file_name": str, "size": int}
NPM_FIELDS = {"sha256": str, "path": str, "size": int}


@dataclass(frozen=True)
class LockedSet:
    """A program's `environment` input. Its pieces are fetched by their
    SHA-256 under `store`."""

    lock: Path
    set: str
    store: str


def read_lock(environment: LockedSet, language: str) -> Lock:
    unreadable = PrimitiveError("the environment lock could not be read")
    try:
        document = json.loads(environment.lock.read_bytes())
    except (OSError, ValueError) as error:
        raise unreadable from error
    if not (
        isinstance(document, dict)
        and document.get("version") == 5
        and document.get("prefix") == "/env"
        and isinstance(document.get("sets"), dict)
    ):
        raise unreadable
    held = document["sets"].get(environment.set)
    if not isinstance(held, dict):
        raise PrimitiveError(f"the environment locks no set {environment.set}")
    machine = PLATFORMS.get(platform.machine().lower())
    languages = held.get(machine)
    if not isinstance(languages, dict):
        raise PrimitiveError(
            f"the environment locks nothing for this machine, {machine}"
        )
    entry = languages.get(language)
    if entry is None:
        raise PrimitiveError(f"the environment does not lock {language}")
    if not (
        isinstance(entry, dict)
        and isinstance(entry.get("fingerprint"), str)
        and DIGEST.fullmatch(entry["fingerprint"])
        and shaped(entry.get("conda"), CONDA_FIELDS)
        and shaped(entry.get("pypi"), PYPI_FIELDS)
        and shaped(entry.get("maven"), MAVEN_FIELDS)
        and shaped(entry.get("npm"), NPM_FIELDS)
        and isinstance(entry.get("asked"), dict)
        # A lock leaves out the conda packages asked by name when there are none.
        and isinstance(asked := entry["asked"].get("conda", []), list)
        and all(isinstance(name, str) for name in asked)
        and isinstance(edition := entry["asked"].get("edition"), str)
        == (language == "rust")
    ):
        raise unreadable
    pieces = {
        piece["sha256"]: f"{environment.store}/{piece['sha256']}"
        for source in PIECES
        for piece in entry[source]
    }
    return Lock(
        entry["fingerprint"],
        str(machine),
        pieces,
        entry["conda"],
        entry["pypi"],
        entry["maven"],
        entry["npm"],
        [found[0] for name in asked if (found := CONDA_NAME.match(name))],
        edition,
    )


def shaped(value: object, fields: dict[str, type]) -> bool:
    """Whether `value` is a list of objects each holding `fields`, each of
    its type, a size never a boolean."""
    return isinstance(value, list) and all(
        isinstance(record, dict)
        and all(
            isinstance(record.get(name), kind)
            and not isinstance(record.get(name), bool)
            for name, kind in fields.items()
        )
        for record in value
    )


class Toolchain:
    """A language's locked toolchain for the batch, its environment assembled
    the first time a compile or a run needs it. A compile the machine's cache
    holds, of a program whose box needs no `/env`, never assembles it."""

    def __init__(self, root: Path, lock: Lock) -> None:
        self.root = root
        self.lock = lock
        self.environment: Path | None = None

    @property
    def fingerprint(self) -> str:
        return self.lock.fingerprint

    def folder(self) -> Path:
        if self.environment is None:
            self.environment = assembled(self.root, self.lock)
        return self.environment


def assembled(root: Path, lock: Lock) -> Path:
    """The folder of `lock`'s toolchain. It is named by the lock's fingerprint
    and the image's toolchain line together, so each exec has folders of its
    own."""
    tools = cache.toolchain()
    if not DIGEST.fullmatch(tools):
        raise PrimitiveError(
            f"the image's toolchain line {tools!r} is not a SHA-256, so it "
            "cannot name an environment's folder"
        )
    folder = cache.CACHE / "envs" / f"{lock.fingerprint}-{tools}"
    verb = "reused"
    if not ready(folder, lock.fingerprint, tools):
        construct(root, lock, folder, tools)
        verb = "assembled"
    os.utime(folder)
    print(f"exec: {verb} environment {lock.fingerprint} at /env", file=sys.stderr)
    return folder


def construct(root: Path, lock: Lock, folder: Path, tools: str) -> None:
    """Assemble `lock`'s toolchain as `folder`, out of hard links into the
    machine's store, `/cache/store`, where each package is unpacked once."""
    if not lock.conda:
        raise PrimitiveError("the environment has no locked toolchain")
    started = time.monotonic()
    try:
        cache.drop_unsure()
        with (
            tempfile.TemporaryDirectory(prefix="pieces-", dir=root) as pieces,
            cache.making(folder) as made,
        ):
            placing = Placing(made)
            entries, site = place_packages(lock, Path(pieces), placing)
            placing.make_links()
            if site is not None:
                write_bytecode(made, site, started + SECONDS)
            seal(made)
            # A power cut after this leaves nothing the file names half written.
            os.sync()
            # A file a package brought by this name is linked from the store.
            (made / "ready.json").unlink(missing_ok=True)
            (made / "ready.json").write_text(
                json.dumps(marker(lock.fingerprint, tools) | {"store": sorted(entries)})
            )
    except OSError as error:
        raise PrimitiveError(
            f"the environment could not be assembled: {error.strerror or error}"
        ) from error


def seal(folder: Path) -> None:
    """Make `folder` read-only. A file linked from the store is left as the
    store has it, since a change to its mode would change it in every
    folder that links it; a box sees `/env` only through a read-only
    mount."""
    for path in folder.rglob("*"):
        if path.is_symlink():
            continue
        if path.is_file():
            if path.stat().st_nlink == 1:
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
        elif path.is_dir():
            path.chmod(0o555)


def marker(fingerprint: str, tools: str) -> dict[str, str]:
    return {"fingerprint": fingerprint, "prefix": PREFIX, "toolchain": tools}


def ready(folder: Path, fingerprint: str, tools: str) -> bool:
    wanted = marker(fingerprint, tools)
    try:
        document = json.loads((folder / "ready.json").read_text())
    except OSError, ValueError:
        return False
    return isinstance(document, dict) and all(
        document.get(key) == value for key, value in wanted.items()
    )


def tool(folder: Path, name: str) -> str:
    found = folder / "bin" / name
    resolved = found.resolve()
    if not resolved.is_relative_to(folder.resolve()) or not resolved.is_file():
        raise PrimitiveError(f"the locked environment has no tool {name}")
    return "/env/" + str(found.relative_to(folder))


def place_packages(
    lock: Lock, fetched: Path, placing: Placing
) -> tuple[set[str], PurePosixPath | None]:
    """Place the lock's packages, and return the store entries they are linked
    from, and where the folder's Python has its packages."""

    def placed() -> tuple[list[Path], PurePosixPath | None, dict[PurePosixPath, str]]:
        entries = conda.stored(lock.pieces, lock.conda, fetched)
        return entries, conda.place(lock.conda, entries, placing), placing.links

    try:
        # In a child process, whose memory is free again before any box starts.
        entries, site, placing.links = apart(placed)
    except ChildError as error:
        raise PrimitiveError(
            f"the locked conda packages could not be installed: their installer {error}"
        ) from None
    if lock.pypi and site is None:
        raise PrimitiveError(conda.NO_PYTHON)
    shared: set[PurePosixPath] = set()
    for wheel in lock.pypi:
        entry = wheels.stored(lock.pieces, wheel, str(site), fetched)
        placing.tree(entry, wheel["file_name"], PurePosixPath(), shared)
        entries.append(entry)
    for jar in lock.maven:
        name = jar["file_name"]
        if not JAR_NAME.fullmatch(name):
            raise PrimitiveError(
                f"the locked jar name {name!r} is not a plain jar name"
            )
        entry = cache.stored_file(lock.pieces, jar, cache.store_jar, fetched, "jar")
        placing.file(entry / cache.STORED_JAR, JAVA_FOLDER / name, name)
        entries.append(entry)
    for package in sorted(lock.npm, key=lambda each: each["path"]):
        place = package["path"]
        if not NPM_PATH.fullmatch(place) or {".", ".."} & set(place.split("/")):
            raise PrimitiveError(
                f"the locked npm package's place {place!r} is not safe"
            )
        entry = cache.stored_file(lock.pieces, package, cache.store_npm, fetched, "npm")
        placing.tree(entry, place, NPM_FOLDER / place)
        entries.append(entry)
    store = cache.CACHE / "store"
    return {str(entry.relative_to(store)) for entry in entries}, site
