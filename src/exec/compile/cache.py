"""The machine's cache at `/cache`: compiled programs, assembled environments,
and the store of unpacked packages the environments link their files from.
A step holds all of it to its end, so nothing in it changes under a step.
Only exec, as root, writes here, and a box sees of it only its own `/env`.
"""

import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from exec.compile.shared import DIGEST, LOG_LIMIT, Sources, copy_plain
from exec.shared import PrimitiveError

CACHE = Path("/cache")
CAP_VARIABLE = "UNICON_CACHE_CAP_BYTES"
DISK_FREE_SHARE = 0.1
"""Other files may fill the disk too, so eviction goes on while less than
this share is free, though the cache is within its cap."""
MEASURED_EVERY = 50
"""Measuring the cache reads every file's size, seconds with many toolchains,
so new programs alone have it measured once in this many. They may take it
that many times 32 MB past its cap."""
FOLDERS = ("programs", "envs")
"""Where each folder is a compiled program or an environment, its mtime when
a step last used it."""
UV_ARCHIVES = "store/uv/archive-v0"
STORE = ("store/conda", UV_ARCHIVES, "store/wheels", "store/files")
"""Where each folder is one entry of the store. Everything else in the store
is a tool's own bookkeeping, which eviction leaves alone but for
`UV_POINTERS`."""
UV_POINTERS = "store/uv/wheels-v7"
"""Where uv keeps a `.rev` file naming each entry it unpacked. uv trusts a
pointer without looking for its entry, so an entry goes with its pointers."""
UNFINISHED = ".unfinished-"
"""How the name of a folder being made or removed starts."""
UV_UNFINISHED = "store/uv/.tmp*"
TOOLCHAIN = Path("/usr/local/lib/unicon-exec/toolchain")
"""One line written when the image is built, a SHA-256 of its toolchain.
Two images that compile or assemble differently never share a compiled
program or an environment."""
PROGRAM_MODE = 0o444
RESULT_LIMIT = 8 * LOG_LIMIT
"""The most of `result.json` read back: its log, each character escaped at
worst, and three short values."""
FETCH_SECONDS = 60
"""How long a piece's fetch waits on each read."""
WHEEL_NAME = re.compile(r"^[A-Za-z0-9_.+!-]+\.whl$")
STORED_JAR = "file.jar"
"""A Maven jar's one file in its store entry, `store/files/<sha256>/`."""
NPM_UNPACKED = 300 * 1024 * 1024
"""The most an npm package's files may take unpacked, which a tarball of
the environment lock's size and SHA-256 could still pass."""


@contextlib.contextmanager
def exclusive() -> Iterator[None]:
    """Give the block the whole cache, once no other step uses it. The kernel
    releases the lock of a step that died, so an unfinished folder found here
    was left by such a step, and is deleted. The cache is measured only after
    something was added to it, but for a few small programs (`MEASURED_EVERY`)."""
    limit = cap()
    try:
        lock = os.open(CACHE / "lock", os.O_RDONLY | os.O_CREAT, 0o444)
    except OSError as error:
        raise PrimitiveError(
            f"the machine's cache at {CACHE} could not be locked: {error.strerror}"
        ) from error
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                "exec: waiting for another step on this machine to end", file=sys.stderr
            )
            fcntl.flock(lock, fcntl.LOCK_EX)
        # Should exec die, the lock lasts until its child that writes to the
        # store ends too: the conda installer, a fork, keeps it as it is, and
        # uv inherits it (`install_wheel`).
        os.set_inheritable(lock, True)
        for left in unfinished():
            discard(left)
        if disk_short():
            make_room(limit)
        before = set(finished("envs", *STORE))
        held = len(finished("programs"))
        try:
            yield
        finally:
            try:
                now = len(finished("programs"))
                many = now // MEASURED_EVERY > held // MEASURED_EVERY
                if many or set(finished("envs", *STORE)) - before:
                    make_room(limit)
            except OSError as error:
                # The runs have ended, so their results stand.
                print(
                    f"exec: the machine's cache could not be cleaned up: {error}",
                    file=sys.stderr,
                )
    finally:
        os.close(lock)


def finished(*places: str) -> list[Path]:
    return [
        path
        for place in places
        for path in (CACHE / place).glob("[!.]*")
        if path.is_dir()
    ]


def unfinished() -> list[Path]:
    places = [f"{place}/{UNFINISHED}*" for place in (*FOLDERS, *STORE)]
    return [path for each in (*places, UV_UNFINISHED) for path in CACHE.glob(each)]


@contextlib.contextmanager
def making(place: Path) -> Iterator[Path]:
    """A new folder for the block to fill, then moved to `place`, so a folder
    there is always whole. One already there is replaced."""
    place.parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=UNFINISHED, dir=place.parent))
    try:
        folder.chmod(0o755)
        yield folder
        if place.exists():
            remove(place)
        folder.rename(place)
    except BaseException:
        discard(folder)
        raise


def remove(folder: Path) -> None:
    """Renamed first, so a step killed here leaves no half-removed folder
    under a name the next would take for whole."""
    aside = folder.with_name(UNFINISHED + uuid.uuid4().hex)
    folder.rename(aside)
    discard(aside)


def discard(path: Path) -> None:
    """Remove a file or folder of an unfinished name, its read-only folders
    too. One it cannot remove, the next step tries again."""
    with contextlib.suppress(OSError):
        if path.is_dir() and not path.is_symlink():
            for parent, _, _ in path.walk():
                with contextlib.suppress(OSError):
                    parent.chmod(0o700)
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink()


def make_room(limit: int) -> None:
    """Remove the store entries no environment links, then the least recently
    used programs and environments, until the cache fits `limit`. An entry
    goes with the last environment that links it."""
    folders = sorted(finished(*FOLDERS), key=lambda folder: folder.stat().st_mtime)
    last_to_link = {
        entry: folder for folder in folders for entry in linked_entries(folder)
    }
    sizes = {folder: folder_size(folder, linked=False) for folder in folders}
    together = {folder: [folder] for folder in folders}
    unlinked = []
    for entry in finished(*STORE):
        sizes[entry] = folder_size(entry)
        if entry in last_to_link:
            together[last_to_link[entry]].append(entry)
        else:
            unlinked.append([entry])
    used = sum(sizes.values())
    for group in (*unlinked, *together.values()):
        if used <= limit and not disk_short():
            break
        for path in group:
            if path.parent == CACHE / UV_ARCHIVES:
                forget_unpacked(path.name)
            remove(path)
            used -= sizes[path]


def drop_unsure() -> None:
    """Remove each store entry that may never have reached the disk whole, so
    it is fetched and unpacked again: one from before the machine started
    that no environment lists. An environment lists its entries only once
    they are on the disk, and a step that died can have left the rest."""
    listed = {entry for folder in finished("envs") for entry in linked_entries(folder)}
    unsure = [
        entry
        for entry in finished(*STORE)
        if entry not in listed and entry.stat().st_ctime < machine_started()
    ]
    if unsure:
        # uv fails on a pointer that is not whole, and makes each again.
        discard(CACHE / UV_POINTERS)
    for entry in unsure:
        remove(entry)


def machine_started() -> float:
    return time.time() - time.monotonic()


def cap() -> int:
    text = os.environ.get(CAP_VARIABLE, "")
    if not re.fullmatch(r"[0-9]+", text):
        raise PrimitiveError(f"{CAP_VARIABLE} is not a number of bytes: {text!r}")
    return int(text)


def disk_short() -> bool:
    found = os.statvfs(CACHE)
    return found.f_bavail < DISK_FREE_SHARE * found.f_blocks


def linked_entries(folder: Path) -> list[Path]:
    """The store entries an environment's `ready.json` lists; a program has
    none."""
    try:
        entries = json.loads((folder / "ready.json").read_bytes())["store"]
    except OSError, ValueError:
        return []
    return [CACHE / "store" / entry for entry in entries]


def folder_size(folder: Path, linked: bool = True) -> int:
    """The bytes of a folder's plain files, each inode counted once. With
    `linked` false, a file also linked from outside the folder is left out."""
    sizes: dict[int, tuple[int, int]] = {}
    inside: Counter[int] = Counter()
    for parent, _, files in folder.walk():
        for name in files:
            found = (parent / name).lstat()
            if stat.S_ISREG(found.st_mode):
                sizes[found.st_ino] = found.st_size, found.st_nlink
                inside[found.st_ino] += 1
    return sum(
        size
        for inode, (size, links) in sizes.items()
        if linked or inside[inode] == links
    )


def forget_unpacked(entry: str) -> None:
    """Remove each uv pointer naming `entry`, so uv unpacks the wheel again
    rather than trust an entry that is gone."""
    for pointer in (CACHE / UV_POINTERS).rglob("*.rev"):
        if entry.encode() in pointer.read_bytes():
            pointer.unlink()


@dataclass(frozen=True)
class Cached:
    outcome: str
    log: str
    program_sha256: str | None


def toolchain() -> str:
    try:
        return TOOLCHAIN.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise PrimitiveError(
            f"the image's toolchain file {TOOLCHAIN} could not be read, so no "
            "compiled program can be cached safely"
        ) from error


def key(
    tools: str,
    language: str,
    sources: Sources,
    source: Path,
    environment: str,
    packages: list[str],
    edition: str | None,
) -> str:
    """The key of a compile. The conda `packages` asked for by name and the
    Rust `edition` are in it because the environment's fingerprint holds
    neither."""
    files = [[path, file_sha256(source / path)] for path in sources.files]
    document = {
        "toolchain": tools,
        "language": language,
        "entry": sources.entry,
        "sources": sources.sources,
        "main_class": sources.main_class,
        "files": sorted(files),
        "environment": environment,
        "packages": sorted(packages),
        "edition": edition,
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def stored_program(key: str, program: Path) -> Cached | None:
    """The compile stored under `key`, its program copied to `program`. A
    folder that does not hold what it says is removed, so the program is
    compiled and stored again."""
    folder = CACHE / "programs" / key
    try:
        found = read_result(folder / "result.json")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        thrown_out(key, folder, program, error)
        return None
    try:
        if found.outcome == "finished":
            copied = copy_plain(folder / "program", program)
            if copied != found.program_sha256:
                raise ValueError("the program is not the one stored")
        os.utime(folder)
    except (OSError, ValueError) as error:
        thrown_out(key, folder, program, error)
        return None
    return found


def thrown_out(key: str, folder: Path, program: Path, error: Exception) -> None:
    print(
        f"exec: the cached compile {key} is not whole ({error}); compiling again",
        flush=True,
        file=sys.stderr,
    )
    program.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        remove(folder)


def read_result(path: Path) -> Cached:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("result.json is not a plain file")
        text = stream.read(RESULT_LIMIT + 1)
    if len(text) > RESULT_LIMIT:
        raise ValueError("result.json is too large")
    document = json.loads(text)
    if not isinstance(document, dict):
        raise ValueError("result.json is not an object")
    outcome, log = document.get("outcome"), document.get("log")
    sha256 = document.get("program_sha256")
    if not isinstance(log, str) or len(log) > 2 * LOG_LIMIT:
        raise ValueError("result.json has no log")
    if outcome == "finished" and isinstance(sha256, str) and len(sha256) == 64:
        return Cached(outcome, log, sha256)
    if outcome == "compile_error" and sha256 is None:
        return Cached(outcome, log, None)
    raise ValueError("result.json has no outcome exec gives")


def store_program(key: str, outcome: str, log: str, program: Path | None) -> None:
    """A store that fails leaves the step's compile as it was."""
    try:
        with making(CACHE / "programs" / key) as folder:
            sha256 = None
            if program is not None:
                sha256 = copy_plain(program, folder / "program")
                (folder / "program").chmod(PROGRAM_MODE)
            result = {
                "outcome": outcome,
                "log": log,
                "program_sha256": sha256,
                "created": int(time.time()),
            }
            (folder / "result.json").write_text(
                json.dumps(result, ensure_ascii=False), encoding="utf-8"
            )
    except (OSError, ValueError) as error:
        print(f"exec: the compile {key} could not be cached: {error}", file=sys.stderr)


def fetch(links: dict[str, str], piece: dict[str, Any], folder: Path) -> Path:
    """A `piece` of the environment lock fetched from its link into `folder`,
    and checked."""
    digest: str = piece["sha256"]
    path = folder / digest
    try:
        with (
            urllib.request.urlopen(links[digest], timeout=FETCH_SECONDS) as answer,
            path.open("wb") as copy,
        ):
            shutil.copyfileobj(answer, copy)
    except (OSError, http.client.HTTPException) as error:
        raise PrimitiveError(
            f"the environment piece {digest} could not be fetched: {error}"
        ) from error
    if not holds(path, piece):
        raise PrimitiveError("an environment piece does not match its SHA-256 and size")
    return path


def holds(path: Path, piece: dict[str, Any]) -> bool:
    return (
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_size == piece["size"]
        and file_sha256(path) == piece["sha256"]
    )


def stored_wheels(
    links: dict[str, str], wheels: list[dict[str, Any]], fetched: Path
) -> list[Path]:
    """Each of an environment lock's `wheels` at its path in the store, as uv
    is always handed it. uv keys a wheel it has unpacked by its file's path
    and inode change time, so a wheel is written there once and never touched
    after, not even its mode or times, or uv would unpack it again."""
    stored = []
    for wheel in wheels:
        digest, name = wheel["sha256"], wheel["file_name"]
        if not DIGEST.fullmatch(digest) or not WHEEL_NAME.fullmatch(name):
            raise PrimitiveError("the environment names an unsafe wheel piece")
        entry = CACHE / "store" / "wheels" / digest
        if not holds(entry / name, wheel):
            source = fetch(links, wheel, fetched)
            with making(entry) as folder:
                shutil.copyfile(source, folder / name)
                (folder / name).chmod(0o444)
        stored.append(entry / name)
    return stored


def stored_file(
    links: dict[str, str],
    piece: dict[str, Any],
    unpack: Callable[[Path, Path], None],
    fetched: Path,
) -> Path:
    """The store entry of a Maven or npm `piece`, unpacked by `unpack`."""
    digest = piece["sha256"]
    if not DIGEST.fullmatch(digest):
        raise PrimitiveError("the environment names an unsafe file piece")
    entry: Path = CACHE / "store" / "files" / digest
    if entry.is_dir():
        return entry
    source = fetch(links, piece, fetched)
    with making(entry) as folder:
        unpack(source, folder)
        for directory, _, names in folder.walk(top_down=False):
            for name in names:
                path = directory / name
                path.chmod(0o555 if path.stat().st_mode & 0o111 else 0o444)
            directory.chmod(0o555)
    return entry


def store_jar(source: Path, entry: Path) -> None:
    shutil.copyfile(source, entry / STORED_JAR)


def store_npm(source: Path, entry: Path) -> None:
    """An npm package's store entry: its tarball unpacked as npm unpacks
    one, its first folder dropped and every entry npm would not write
    passed over: a link, a device or a pipe, and a path that is absolute
    or climbs out with `..`."""
    total = 0
    try:
        with tarfile.open(source, "r:gz") as archive:
            for member in archive:
                parts = PurePosixPath(member.name).parts[1:]
                if (
                    not parts
                    or member.name.startswith("/")
                    or ".." in parts
                    or not (member.isfile() or member.isdir())
                ):
                    continue
                target = entry.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total += member.size
                if total > NPM_UNPACKED:
                    raise PrimitiveError("an npm package unpacks to more than 300 MB")
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                assert extracted is not None
                target.unlink(missing_ok=True)
                with extracted, target.open("xb") as copy:
                    shutil.copyfileobj(extracted, copy)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
    except (tarfile.TarError, EOFError, OSError) as error:
        if isinstance(error, OSError) and error.errno is not None:
            raise
        raise PrimitiveError("a locked npm package is not a tarball") from error
