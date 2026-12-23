"""Assemble a locked toolchain once, into a read-only folder of the
machine's cache made of hard links into its store of unpacked packages."""

import asyncio
import contextlib
import csv
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import rattler
from rattler.exceptions import (
    CacheDirError,
    ConvertSubdirError,
    ExtractError,
    InstallerError,
    IoError,
    LinkError,
    ParseSubdirError,
    TransactionError,
)

from exec.compile import cache
from exec.compile.apart import ChildError, apart
from exec.compile.shared import DIGEST
from exec.shared import PrimitiveError

PREFIX = "/env"
"""The prefix every box sees a toolchain at, written into what is
installed."""
ENV = Path(PREFIX)
"""Where a folder being assembled is reached for its build: a link, so both
installers write `/env` into what they install and still link from the
store, which a bind mount would turn into copies."""
UV = Path("/usr/local/lib/unicon-exec/bin/uv")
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
NPM_FOLDER = PurePosixPath("lib")
"""What a locked npm package's place in the lock, `node_modules/...`, is
under in a folder."""
UV_FILES = frozenset(
    {"INSTALLER", "REQUESTED", "direct_url.json", "uv_cache.json", "RECORD"}
)
"""What uv writes into each `dist-info` folder itself, rather than links."""
RATTLER_FILES = frozenset({"CACHEDIR.TAG"})
"""What rattler writes at the top of an environment itself, beside
`conda-meta/`."""
LINKS = rattler.Config.from_toml("allow-ref-links = false\nallow-hard-links = true\n")
"""rattler links each file from the store: a copy-on-write copy, which it
makes first where a filesystem has them, would be a file of the folder's
own."""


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
RATTLER_ERRORS = (
    InstallerError,
    LinkError,
    IoError,
    ExtractError,
    TransactionError,
    ConvertSubdirError,
    ParseSubdirError,
    CacheDirError,
)
"""What rattler raises for packages it cannot read or install, none of
them sharing a base but `Exception`."""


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
    entry = languages.get("python" if language == "ipynb" else language)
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
    try:
        cache.drop_unsure()
        with (
            tempfile.TemporaryDirectory(prefix="pieces-", dir=root) as pieces,
            cache.making(folder) as made,
        ):
            fetched = Path(pieces)
            install(fetched, lock, made)
            placed = place_files(fetched, lock, made)
            entries = sorted({*checked(made, lock), *placed})
            seal(made)
            # A power cut after this leaves nothing the file names half written.
            os.sync()
            (made / "ready.json").write_text(
                json.dumps(marker(lock.fingerprint, tools) | {"store": entries})
            )
    except OSError as error:
        raise PrimitiveError(
            f"the environment could not be assembled: {error.strerror or error}"
        ) from error


def install(fetched: Path, lock: Lock, folder: Path) -> None:
    """Install the lock's conda packages, then its wheels, into `folder`
    through `ENV`."""
    with through_env(folder):
        install_apart(fetched, lock)
        if lock.pypi:
            if len(list((folder / "lib").glob("python*/site-packages"))) != 1:
                raise PrimitiveError(
                    "the locked Python has no unique site-packages folder"
                )
            # One at a time: given several, uv installs first those its store
            # holds, so of two that share a file the one that lands last would
            # differ between machines.
            for wheel in cache.stored_wheels(lock.pieces, lock.pypi, fetched):
                install_wheel(ENV, wheel)


@contextlib.contextmanager
def through_env(folder: Path) -> Iterator[None]:
    try:
        ENV.symlink_to(folder, target_is_directory=True)
    except OSError as error:
        raise PrimitiveError(
            f"exec could not link {ENV} to the environment it assembles: "
            f"{error.strerror}"
        ) from None
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            ENV.unlink()


def install_apart(fetched: Path, lock: Lock) -> None:
    """Install the lock's conda packages at `ENV` in a child process, whose
    memory is free again before any box starts."""
    try:
        apart(
            lambda: asyncio.run(
                install_conda(fetched, lock.pieces, lock.conda, ENV, lock.platform)
            )
        )
    except ChildError as error:
        raise PrimitiveError(
            "the locked conda environment could not be installed: its "
            f"installer {error}"
        ) from None


def install_wheel(prefix: Path, wheel: Path) -> None:
    command = [str(UV), "pip", "install", "--offline", "--no-index", "--no-deps"]
    command += ["--no-config", "--no-progress", "--link-mode", "hardlink"]
    command += ["--cache-dir", str(cache.CACHE / "store" / "uv")]
    command += ["--python", str(prefix / "bin" / "python3")]
    try:
        done = subprocess.run(
            [*command, str(wheel)],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
            # uv takes the cache's lock with it, so should exec die first, no
            # step touches the store while uv still writes to it.
            close_fds=False,
        )
    except OSError as error:
        raise PrimitiveError(
            f"uv could not be started to install the locked wheels: {error.strerror}"
        ) from error
    if done.returncode != 0:
        said = [
            line.strip()
            for line in done.stderr.splitlines()
            if line.strip().startswith(("error:", "cause:"))
        ]
        raise PrimitiveError(
            "the locked wheels could not be installed: "
            + ("; ".join(said)[:500] or f"uv exited with code {done.returncode}")
        )


@dataclass
class Installed:
    """What one package put in an environment: its files, `own` those its
    installer writes itself rather than links, and the store entry the rest
    link, none when no entry matches."""

    package: str
    wheel: bool
    entry: str | None = None
    files: list[PurePosixPath] = field(default_factory=list)
    own: list[PurePosixPath] = field(default_factory=list)


def checked(folder: Path, lock: Lock) -> list[str]:
    """The store entries the assembled `folder` links, refusing a folder
    with a file of its own that neither tool writes itself. A link that
    cannot be made, as from one filesystem to another, makes both tools
    copy, rattler without a word, so this is what sees it. A file conda
    installs that another package installs too is refused, since the one
    installed last would win. Two wheels may share one, as with pip."""
    entries = {f"wheels/{wheel['sha256']}" for wheel in lock.pypi}
    own = {PurePosixPath(name) for name in RATTLER_FILES}
    installed_by: dict[PurePosixPath, Installed] = {}
    for each in (*installed_conda(folder), *installed_wheels(folder)):
        if each.entry is not None:
            entries.add(each.entry)
        own.update(each.own)
        for path in each.files:
            other = installed_by.setdefault(path, each)
            if other is not each and not (other.wheel and each.wheel):
                raise PrimitiveError(
                    f"two locked packages, {other.package} and {each.package}, "
                    f"install the same file {path}"
                )
    refuse_copies(folder, own)
    return sorted(entries)


def installed_conda(folder: Path) -> Iterator[Installed]:
    for record in sorted((folder / "conda-meta").glob("*.json")):
        document = json.loads(record.read_text(encoding="utf-8"))
        found = Installed(record.stem, wheel=False)
        unpacked = Path(document.get("extracted_package_dir", ""))
        if unpacked.parent == cache.CACHE / "store" / "conda":
            found.entry = f"conda/{unpacked.name}"
        for path in document.get("paths_data", {}).get("paths", []):
            found.files.append(PurePosixPath(os.path.normpath(path["_path"])))
            if (
                path.get("path_type") != "hardlink"
                or "prefix_placeholder" in path
                or path.get("no_link")
            ):
                found.own.append(PurePosixPath(path["_path"]))
        yield found


def installed_wheels(folder: Path) -> Iterator[Installed]:
    for dist in sorted((folder / "lib").glob("python*/site-packages/*.dist-info")):
        installer = dist / "INSTALLER"
        # A conda package may leave its own out.
        if not installer.is_file() or installer.read_text().strip() != "uv":
            continue
        found = Installed(dist.name, wheel=True, entry=unpacked_wheel(dist))
        found.own += [
            PurePosixPath(dist.relative_to(folder), name) for name in UV_FILES
        ]
        with (dist / "RECORD").open(encoding="utf-8", newline="") as record:
            rows = [row for row in csv.reader(record) if row]
        for row in rows:
            installed = Path(os.path.normpath(dist.parent / row[0]))
            if not installed.is_relative_to(folder):
                raise PrimitiveError(
                    f"the wheel {dist.name} installs a file outside its environment"
                )
            found.files.append(PurePosixPath(installed.relative_to(folder)))
            # uv writes the scripts, and copies any file named RECORD, those a
            # wheel carries for the packages it bundles among them.
            if installed.is_relative_to(folder / "bin") or installed.name == "RECORD":
                found.own.append(found.files[-1])
        yield found


def unpacked_wheel(dist: Path) -> str | None:
    """The store entry uv linked the installed wheel `dist` from."""
    for archive in (cache.CACHE / cache.UV_ARCHIVES).glob("*"):
        with contextlib.suppress(OSError):
            if (archive / dist.name / "METADATA").samefile(dist / "METADATA"):
                return f"uv/archive-v0/{archive.name}"
    return None


def refuse_copies(folder: Path, own: set[PurePosixPath]) -> None:
    for path in sorted(folder.rglob("*")):
        relative = PurePosixPath(path.relative_to(folder))
        if (
            path.is_symlink()
            or not path.is_file()
            or relative.parts[0] == "conda-meta"
            or relative in own
        ):
            continue
        if path.stat().st_nlink == 1:
            raise PrimitiveError(
                f"the environment's file {relative} was copied rather than linked "
                "from the machine's store, which must be on the cache's own "
                "filesystem"
            )


def seal(folder: Path) -> None:
    """Make `folder` read-only. A file linked from the store is left as the
    store has it, since a change to its mode would change it in every
    folder that links it; a box sees `/env` only through a read-only
    mount."""
    for path in folder.rglob("*"):
        if path.is_symlink():
            if not path.resolve().is_relative_to(folder.resolve()):
                raise PrimitiveError(
                    "an installed package links outside its environment"
                )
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


async def install_conda(
    fetched: Path,
    pieces: dict[str, str],
    records: list[dict[str, Any]],
    target: Path,
    platform: str,
) -> None:
    try:
        await install_records(fetched, pieces, records, target, platform)
    except (OSError, ValueError, TypeError, *RATTLER_ERRORS) as error:
        raise PrimitiveError(
            "the locked conda environment could not be installed"
        ) from error


async def install_records(
    fetched: Path,
    pieces: dict[str, str],
    records: list[dict[str, Any]],
    target: Path,
    platform: str,
) -> None:
    """Install the verified conda `records` at `target`, with no link script
    run. Each record's metadata goes in a folder of its own outside
    `/work`, since rattler reads it from a file."""
    with tempfile.TemporaryDirectory(prefix="conda-") as work:
        metadata_folder = Path(work)
        prepared = []
        for record in records:
            digest, filename = str(record["sha256"]), str(record["file_name"])
            if (
                not DIGEST.fullmatch(digest)
                or Path(filename).name != filename
                or "\\" in filename
            ):
                raise PrimitiveError("the environment names an unsafe conda piece")
            piece = cache.fetch(pieces, record, fetched)
            named = piece.with_name(filename)
            if named.exists() and cache.file_sha256(named) != digest:
                raise PrimitiveError("two conda pieces have the same file name")
            if not named.exists():
                os.link(piece, named)
            metadata = metadata_folder / (digest + ".json")
            metadata.write_text(json.dumps(record["record"]))
            package = rattler.PackageRecord.from_index_json(
                metadata, size=int(record["size"]), sha256=digest
            )
            prepared.append(
                rattler.RepoDataRecord(
                    package,
                    filename,
                    named.resolve().as_uri(),
                    "https://conda.anaconda.org/conda-forge",
                )
            )
        await rattler.install(
            prepared,
            target_prefix=target,
            platform=rattler.Subdir(platform),
            execute_link_scripts=False,
            show_progress=False,
            cache_dir=cache.CACHE / "store" / "conda",
            config=LINKS,
        )


def tool(folder: Path, name: str) -> str:
    found = folder / "bin" / name
    resolved = found.resolve()
    if not resolved.is_relative_to(folder.resolve()) or not resolved.is_file():
        raise PrimitiveError(f"the locked environment has no tool {name}")
    return "/env/" + str(found.relative_to(folder))


def place_files(fetched: Path, lock: Lock, folder: Path) -> list[str]:
    """Place the lock's Maven jars and npm packages in `folder`, each a hard
    link of its store entry's files; return those entries."""
    entries = []
    for jar in lock.maven:
        name = jar["file_name"]
        if not JAR_NAME.fullmatch(name):
            raise PrimitiveError(
                f"the locked jar name {name!r} is not a plain jar name"
            )
        entry = cache.stored_file(lock.pieces, jar, cache.store_jar, fetched)
        target = folder / JAVA_FOLDER
        target.mkdir(parents=True, exist_ok=True)
        link_into(entry / cache.STORED_JAR, target / name, name)
        entries.append(f"files/{jar['sha256']}")
    for package in sorted(lock.npm, key=lambda each: each["path"]):
        place = package["path"]
        if not NPM_PATH.fullmatch(place) or {".", ".."} & set(place.split("/")):
            raise PrimitiveError(
                f"the locked npm package's place {place!r} is not safe"
            )
        entry = cache.stored_file(lock.pieces, package, cache.store_npm, fetched)
        target = folder / NPM_FOLDER / place
        for directory, _, names in entry.walk():
            within = target / directory.relative_to(entry)
            within.mkdir(parents=True, exist_ok=True)
            for name in names:
                link_into(directory / name, within / name, place)
        entries.append(f"files/{package['sha256']}")
    return entries


def link_into(stored: Path, target: Path, package: str) -> None:
    try:
        os.link(stored, target)
    except FileExistsError:
        raise PrimitiveError(
            f"two locked packages, {package} among them, install the same file "
            f"{target.name}"
        ) from None
