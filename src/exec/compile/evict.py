"""Hold the machine's cache to its cap, at the start of each step.

The cache holds each program exec compiled, `programs/<key>/`, and each
environment it assembled, `envs/<fingerprint>-<toolchain>/`, made of hard
links into `store/`, where each package is unpacked once; an environment's
`ready.json` lists the store entries it links. A step holds a folder's lock,
`locks/<kind>-<name>.lock`, while it uses it, and `locks/store.lock` shared
while it assembles, so eviction skips what is in use.
"""

import contextlib
import functools
import json
import os
import re
import stat
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

from exec.compile import cache
from exec.shared import PrimitiveError

CAP_VARIABLE = "UNICON_CACHE_CAP_BYTES"
"""The machine's own cap in bytes, which its runner sets."""
DISK_FREE_SHARE = 0.1
"""The share of the cache's disk eviction keeps free. Other files may fill
the disk too, so eviction goes on while less than this is free, though the
cache is within its cap."""
STALE_SECONDS = 3600
"""How old something a killed step may have left must be before the sweep
takes it for left."""
NAMES = {
    "programs": re.compile(r"[0-9a-f]{64}"),
    "envs": re.compile(r"[0-9a-f]{64}-[0-9a-f]{64}"),
}
UV_ARCHIVES = "uv/archive-v0"
"""The folder of uv's cache each folder in which is a wheel it unpacked."""
STORE_ENTRIES = ("conda", UV_ARCHIVES, "wheels", "files")
"""The folders of the store each folder in which is one entry. Everything
else there is a tool's own bookkeeping, which eviction leaves alone but for
`UV_POINTERS`."""
UV_POINTERS = "uv/wheels-v7"
"""Where uv keeps a `.rev` file naming each entry it unpacked. uv trusts a
pointer without looking for its entry, so an entry goes with its pointers."""
UNFINISHED = {
    "files": re.compile(r"\.[0-9a-f]{64}\..+"),
    "uv": re.compile(r"\.tmp[A-Za-z0-9]+"),
}
"""What a step killed while it wrote the store leaves there, by folder:
exec's entry unpacked under a hidden name, and uv's unpacking folder. exec's
copy of a wheel, `.<file name>.<random>`, is inside its entry in `wheels/`."""

Evict = Callable[[], int]
"""Removes a folder or entry, giving back the bytes it freed."""


def tidy() -> None:
    """Lay the cache out, sweep it, and bring it within its cap."""
    for name in ("programs", "envs", "locks"):
        (cache.CACHE / name).mkdir(exist_ok=True)
    sweep()
    make_room()


def cap() -> int:
    text = os.environ.get(CAP_VARIABLE, "")
    if not re.fullmatch(r"[0-9]+", text):
        raise PrimitiveError(f"{CAP_VARIABLE} is not a number of bytes: {text!r}")
    return int(text)


def make_room() -> None:
    """Remove the least recently used programs and environments no step
    holds, with their locks, until the cache fits its cap and the disk has
    `DISK_FREE_SHARE` free. Store entries no folder lists go first, and an
    entry goes with the last folder that lists it."""
    limit = cap()
    locks = cache.CACHE / "locks"
    with cache.held(locks / "evict", "eviction", False, True), store_pass() as passing:
        store = Store(passing)
        found = stored(store)
        # An entry this call may not free is left out of the count, so the
        # call does not evict everything else chasing its bytes.
        used = store.total - store.kept() + sum(size for _, size, _ in found)
        ordered = sorted(found, key=lambda entry: entry[0])
        for _, _, evict in [*store.unlisted(), *ordered]:
            if used <= limit and not disk_short():
                break
            used -= evict()


def disk_short() -> bool:
    found = os.statvfs(cache.CACHE)
    return found.f_bavail < DISK_FREE_SHARE * found.f_blocks


@contextlib.contextmanager
def store_pass() -> Iterator[bool]:
    """Whether this call may free store entries: only while it holds
    `locks/store.lock` exclusive, taken without waiting."""
    with contextlib.ExitStack() as stack:
        try:
            lock = cache.CACHE / "locks" / "store.lock"
            stack.enter_context(cache.held(lock, "the store", False, False))
            passing = True
        except BlockingIOError:
            passing = False
        yield passing


class Store:
    """The store's entries as one call of `make_room` finds them: each
    one's size, counted once however many folders link it, when it came,
    its folder's ctime, and the environments that list it. An entry is freed
    only while the store's lock is held, never while a folder lists it, and
    never younger than `STALE_SECONDS`."""

    def __init__(self, passing: bool) -> None:
        self.root = cache.CACHE / "store"
        self.passing = passing
        self.sizes: dict[str, int] = {}
        self.came: dict[str, float] = {}
        self.listing: dict[str, set[Path]] = {}
        for parent in STORE_ENTRIES:
            folder = self.root / parent
            if not folder.is_dir():
                continue
            for path in folder.iterdir():
                if path.name.startswith(".") or ".evicting-" in path.name:
                    continue
                with contextlib.suppress(FileNotFoundError):
                    seen = path.lstat()
                    if stat.S_ISDIR(seen.st_mode):
                        name = f"{parent}/{path.name}"
                        self.sizes[name] = folder_size(path)
                        self.came[name] = seen.st_ctime
                        self.listing[name] = set()
        self.total = sum(self.sizes.values())

    def note(self, folder: Path, names: frozenset[str]) -> None:
        for name in names & self.listing.keys():
            self.listing[name].add(folder)

    def unlisted(self) -> list[tuple[float, int, Evict]]:
        """Each entry no folder lists, oldest first."""
        found = [
            (self.came[name], self.sizes[name], functools.partial(self.free, name))
            for name, folders in self.listing.items()
            if not folders
        ]
        return sorted(found, key=lambda entry: entry[0])

    def kept(self) -> int:
        """The bytes of the entries no folder lists that this call may not
        free."""
        return sum(
            self.sizes[name]
            for name, folders in self.listing.items()
            if not folders and not self.freeable(name)
        )

    def freeable(self, name: str) -> bool:
        return (
            self.passing
            and name in self.sizes
            and time.time() - self.came[name] >= STALE_SECONDS
        )

    def release(self, folder: Path) -> int:
        """Free each entry whose last listing was the evicted `folder`'s,
        giving back the bytes of each, freed now or not, as `kept` leaves
        an entry this call may not free out of the count."""
        last = []
        for name, folders in self.listing.items():
            if folder in folders:
                folders.discard(folder)
                if not folders:
                    last.append(name)
        return sum(
            self.free(name) if self.freeable(name) else self.sizes[name]
            for name in last
        )

    def free(self, name: str) -> int:
        """Remove the entry `name`, giving back its bytes, or 0 when this
        call may not free it. It is renamed aside first, so no tool takes a
        half-removed entry for whole."""
        if not self.freeable(name):
            return 0
        size = self.sizes.pop(name)
        path = self.root / name
        if name.startswith(f"{UV_ARCHIVES}/"):
            self.unpoint(path.name)
        aside = path.with_name(f"{path.name}.evicting-{uuid.uuid4().hex}")
        with contextlib.suppress(FileNotFoundError):
            path.rename(aside)
            cache.discard(aside)
        return size

    def unpoint(self, entry: str) -> None:
        """Remove each uv pointer naming `entry`, so uv unpacks the wheel
        again rather than trust an entry that is gone."""
        pointers = self.root / UV_POINTERS
        if not pointers.is_dir():
            return
        wanted = entry.encode()
        for pointer in pointers.rglob("*.rev"):
            with contextlib.suppress(OSError):
                if wanted in pointer.read_bytes():
                    pointer.unlink()


def stored(store: Store) -> list[tuple[float, int, Evict]]:
    """Each program and environment: when it was last used, its own size,
    and what evicts it. An environment's own size leaves out the files it
    links from the store, which `store` counts once."""
    found: list[tuple[float, int, Evict]] = []
    for kind, named in NAMES.items():
        for path in (cache.CACHE / kind).iterdir():
            if not named.fullmatch(path.name):
                continue
            with contextlib.suppress(FileNotFoundError):
                if kind == "programs":
                    size = folder_size(path)
                    evict = functools.partial(evict_program, path, size)
                    found.append((path.lstat().st_mtime, size, evict))
                    continue
                used, names = ready_of(path)
                store.note(path, names)
                size = folder_size(path, linked=False)
                evict = functools.partial(evict_environment, path, size, store)
                found.append((used, size, evict))
    return found


def ready_of(folder: Path) -> tuple[float, frozenset[str]]:
    """When the environment at `folder` was last used, its `ready.json`'s
    mtime, which exec touches each time it takes the folder, and the store
    entries it lists; the oldest time and none when it has no `ready.json`."""
    ready = folder / "ready.json"
    try:
        return ready.stat().st_mtime, frozenset(json.loads(ready.read_bytes())["store"])
    except OSError:
        return 0.0, frozenset()


def evict_program(path: Path, size: int) -> int:
    return size if removed(path) else 0


def evict_environment(path: Path, size: int, store: Store) -> int:
    """Remove the environment at `path`, and each store entry it held the
    last listing of."""
    return size + store.release(path) if removed(path) else 0


def removed(path: Path) -> bool:
    """Remove the folder at `path` and its lock unless a step holds it:
    whether it is gone. It is renamed aside first, so no step takes a
    half-removed folder for whole."""
    kind, name = path.parent.name, path.name
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(cache.locked(name, kind=kind, wait=False))
        except BlockingIOError:
            return False
        aside = path.with_name(f"{name}.evicting-{uuid.uuid4().hex}")
        try:
            path.rename(aside)
        except FileNotFoundError:
            return True
        cache.discard(aside)
        cache.lock_file(kind, name).unlink(missing_ok=True)
        return True


def folder_size(folder: Path, linked: bool = True) -> int:
    """The bytes of a folder's plain files, each inode counted once. With
    `linked` false, a file also linked from outside the folder is left out."""
    sizes: dict[tuple[int, int], tuple[int, int]] = {}
    inside: Counter[tuple[int, int]] = Counter()
    for parent, _, files in folder.walk():
        for name in files:
            with contextlib.suppress(FileNotFoundError):
                found = (parent / name).lstat()
                if stat.S_ISREG(found.st_mode):
                    key = found.st_dev, found.st_ino
                    sizes[key] = found.st_size, found.st_nlink
                    inside[key] += 1
    return sum(
        size for key, (size, links) in sizes.items() if linked or inside[key] >= links
    )


def sweep() -> None:
    """Remove what killed steps left: a folder a program was compiled or an
    environment assembled into, `<name>.<anything>`, once stale and its lock
    free, and anything else there not under a name of its kind once stale;
    each store entry being evicted, `<entry>.evicting-<anything>`; what was
    left half written in the store, once stale, while no step holds the
    store's lock; and every lock no step holds."""
    root = cache.CACHE
    now = time.time()
    for kind, named in NAMES.items():
        for path in (root / kind).iterdir():
            with contextlib.suppress(FileNotFoundError):
                if (
                    named.fullmatch(path.name)
                    or now - path.lstat().st_mtime < STALE_SECONDS
                ):
                    continue
                key = path.name.partition(".")[0]
                if not named.fullmatch(key):
                    cache.discard(path)
                    continue
                with (
                    contextlib.suppress(BlockingIOError),
                    cache.locked(key, kind=kind, wait=False),
                ):
                    cache.discard(path)
    for parent in STORE_ENTRIES:
        folder = root / "store" / parent
        if folder.is_dir():
            for path in folder.iterdir():
                if ".evicting-" in path.name and not path.name.startswith("."):
                    cache.discard(path)
    with store_pass() as passing:
        if passing:
            for path in unfinished(root / "store"):
                with contextlib.suppress(FileNotFoundError):
                    if now - path.lstat().st_mtime >= STALE_SECONDS:
                        cache.discard(path)
    for lock in (root / "locks").iterdir():
        if lock.name in ("evict", "store.lock"):
            continue
        with (
            contextlib.suppress(BlockingIOError),
            cache.held(lock, lock.name, False, False),
        ):
            lock.unlink(missing_ok=True)


def unfinished(store: Path) -> Iterator[Path]:
    """What a killed step left half written in the store (`UNFINISHED`), and
    exec's copies of wheels in theirs."""
    for parent, named in UNFINISHED.items():
        folder = store / parent
        if folder.is_dir():
            yield from (path for path in folder.iterdir() if named.fullmatch(path.name))
    wheels = store / "wheels"
    if wheels.is_dir():
        for entry in wheels.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                yield from (
                    path for path in entry.iterdir() if path.name.startswith(".")
                )
