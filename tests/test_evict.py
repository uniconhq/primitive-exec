"""The machine's cache held to its cap by exec at the start of a step:
compiled programs, environments and the store their files link into, under
a temporary folder in place of /cache."""

import fcntl
import hashlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from exec.compile import cache, evict
from exec.shared import PrimitiveError
from support import CACHE_CAP_BYTES, stepped, write_lock, write_step

DISK_SHORT = evict.disk_short
KEYS = {name: hashlib.sha256(name.encode()).hexdigest() for name in "abcdef"}
LINE = hashlib.sha256(b"toolchain").hexdigest()
ENVS = {name: f"{key}-{LINE}" for name, key in KEYS.items()}


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cache's disk with room to spare, whatever the tester's disk
    holds, but in the test of the disk's rule."""
    monkeypatch.setattr(evict, "disk_short", lambda: False)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The cache, laid out."""
    monkeypatch.setattr(cache, "CACHE", tmp_path / "cache")
    monkeypatch.setenv(evict.CAP_VARIABLE, CACHE_CAP_BYTES)
    cache.CACHE.mkdir()
    evict.tidy()
    return cache.CACHE


def cap(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    monkeypatch.setenv(evict.CAP_VARIABLE, str(size))


@pytest.fixture
def entries_age(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every store entry old enough to free, though each was just made."""
    monkeypatch.setattr(evict, "STALE_SECONDS", -60)


@pytest.fixture
def assembling(root: Path) -> Iterator[None]:
    """A step holding the store's lock shared, as exec does while it
    assembles."""
    held = os.open(root / "locks" / "store.lock", os.O_CREAT | os.O_RDONLY, 0o600)
    fcntl.flock(held, fcntl.LOCK_SH)
    try:
        yield
    finally:
        os.close(held)


def a_program(root: Path, name: str, age: int, size: int = 100) -> Path:
    """A compiled program's folder as exec stores one, last used `age`
    seconds after the epoch's thousandth."""
    folder = root / "programs" / KEYS[name]
    folder.mkdir(parents=True)
    (folder / "program").write_bytes(b"x" * (size - 2))
    (folder / "program").chmod(0o444)
    (folder / "result.json").write_bytes(b"{}")
    os.utime(folder, (1000 + age, 1000 + age))
    return folder


def an_entry(root: Path, name: str, size: int = 1000) -> Path:
    """A store entry, `conda/<name>`, one file of `size` bytes."""
    entry = root / "store" / "conda" / name
    entry.mkdir(parents=True)
    (entry / "file").write_bytes(b"x" * size)
    return entry


def an_environment(
    root: Path, name: str, age: int, entries: tuple[str, ...] = (), own: int = 0
) -> Path:
    """An environment's folder as exec assembles one: a hard link to the
    file of each store entry its `ready.json` lists, `own` bytes of its own
    besides that file, last used `age` seconds after the epoch's
    thousandth."""
    folder = root / "envs" / ENVS[name]
    (folder / "lib").mkdir(parents=True)
    for entry in entries:
        os.link(root / "store" / "conda" / entry / "file", folder / "lib" / entry)
    if own:
        (folder / "lib" / "own").write_bytes(b"y" * own)
    store = [f"conda/{entry}" for entry in entries]
    (folder / "ready.json").write_text(json.dumps({"store": store}))
    os.utime(folder / "ready.json", (1000 + age, 1000 + age))
    return folder


def own_bytes(folder: Path) -> int:
    return evict.folder_size(folder, linked=False)


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def a_step_of_no_set(work: Path) -> None:
    """A step that reads but cannot run: its one run names a set its lock
    does not hold."""
    environment = write_lock(work, "linux-64", {})
    environment["set"] = "none"
    write_step(work, [("main-1", {"language": "python", "environment": environment})])


def test_exec_holds_the_cache_to_its_cap_before_it_runs_the_step(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a_program(root, "a", age=0)
    a_program(root, "b", age=1)
    cap(monkeypatch, 150)
    a_step_of_no_set(tmp_path)
    stepped(tmp_path)
    assert names(root / "programs") == [KEYS["b"]]
    assert "error" in json.loads((tmp_path / "outputs.json").read_text())


def test_exec_lays_out_an_empty_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache, "CACHE", tmp_path / "cache")
    cache.CACHE.mkdir()
    a_step_of_no_set(tmp_path)
    stepped(tmp_path)
    assert names(cache.CACHE) == ["envs", "locks", "programs"]


def test_past_its_cap_compiled_programs_go_by_last_use(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The oldest goes first, a program a step holds stays, and eviction
    stops once the cache fits."""
    for age, name in enumerate("abcd"):
        a_program(root, name, age=age)
    cap(monkeypatch, 250)
    with cache.locked(KEYS["a"]):
        evict.make_room()
    assert names(root / "programs") == sorted([KEYS["a"], KEYS["d"]])
    assert not cache.lock_file("programs", KEYS["b"]).exists()


def test_a_cap_that_is_not_a_number_of_bytes_is_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(evict.CAP_VARIABLE, "10G")
    with pytest.raises(PrimitiveError, match="is not a number of bytes"):
        evict.make_room()


def test_eviction_goes_on_past_the_cap_while_the_shared_disk_is_short(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache within its cap still evicts, oldest first, while less than a
    tenth of the disk is free, and stops once it is."""
    for age, name in enumerate("abcd"):
        a_program(root, name, age=age)
    programs = root / "programs"

    def statvfs(path: Path) -> os.statvfs_result:
        free = 1000 - 520 - 100 * len(list(programs.iterdir()))
        return os.statvfs_result((1, 1, 1000, free, free, 0, 0, 0, 0, 255))

    monkeypatch.setattr(evict, "disk_short", DISK_SHORT)
    monkeypatch.setattr(os, "statvfs", statvfs)
    evict.make_room()
    assert names(programs) == sorted(KEYS[name] for name in "bcd")
    evict.make_room()
    assert len(names(programs)) == 3


def test_a_folder_a_killed_step_was_compiling_into_is_swept(root: Path) -> None:
    """`<key>.<anything>` is a compile in progress: swept once stale and its
    lock free, kept while young or held. A stored program stays, however
    old. Every lock no one holds goes but the store's and eviction's."""
    programs = root / "programs"
    for name in "abc":
        (programs / f"{KEYS[name]}.tmp1").mkdir()
        (programs / f"{KEYS[name]}.tmp1" / "program").write_bytes(b"half")
    (programs / "stray").write_bytes(b"?")
    stored = a_program(root, "d", age=0)
    old = time.time() - evict.STALE_SECONDS - 60
    for name in (f"{KEYS['a']}.tmp1", f"{KEYS['b']}.tmp1", "stray"):
        os.utime(programs / name, (old, old))
    for name in ("orphan", "evict", "store.lock"):
        (root / "locks" / name).touch()
    with cache.locked(KEYS["b"]):
        evict.sweep()
    assert names(programs) == sorted(
        [f"{KEYS['b']}.tmp1", f"{KEYS['c']}.tmp1", stored.name]
    )
    assert names(root / "locks") == sorted(
        ["evict", "store.lock", f"programs-{KEYS['b']}.lock"]
    )


def test_two_folders_listing_one_entry_count_it_once_and_keep_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    """A folder counts only its own files, so an entry two folders link is
    counted once, and evicting one of them leaves the entry to the other."""
    an_entry(root, "python")
    older = an_environment(root, "a", age=0, entries=("python",))
    newer = an_environment(root, "b", age=1, entries=("python",))
    assert own_bytes(older) == (older / "ready.json").stat().st_size
    total = 1000 + own_bytes(older) + own_bytes(newer)
    cap(monkeypatch, total)
    evict.make_room()
    assert older.exists() and newer.exists()

    cap(monkeypatch, total - 1)
    evict.make_room()
    assert not older.exists() and newer.exists()
    assert (root / "store/conda/python/file").stat().st_nlink == 2


def test_the_last_folder_listing_an_entry_frees_it_and_eviction_stops_once_it_fits(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    """Evicting a folder gives back its own bytes and those of each entry
    it held the last listing of, so eviction stops there and leaves the
    newest folder."""
    for name in ("python", "numpy", "gcc"):
        an_entry(root, name)
    oldest = an_environment(root, "a", age=0, entries=("python",), own=10)
    older = an_environment(root, "b", age=1, entries=("python", "numpy"), own=10)
    newest = an_environment(root, "c", age=2, entries=("gcc",), own=10)
    total = 3000 + sum(own_bytes(folder) for folder in (oldest, older, newest))
    cap(monkeypatch, total - own_bytes(oldest) - 1)
    evict.make_room()
    assert not oldest.exists() and not older.exists() and newest.exists()
    assert names(root / "store/conda") == ["gcc"]


def test_an_entry_no_folder_lists_goes_before_any_folder(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    an_entry(root, "python")
    an_entry(root, "left")
    folder = an_environment(root, "a", age=0, entries=("python",))
    cap(monkeypatch, 1000 + own_bytes(folder))
    evict.make_room()
    assert folder.exists()
    assert names(root / "store/conda") == ["python"]


def test_a_folder_a_step_holds_is_never_evicted_nor_the_entries_it_lists(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    an_entry(root, "python")
    folder = an_environment(root, "a", age=0, entries=("python",))
    cap(monkeypatch, 0)
    with cache.locked(folder.name, kind="envs", shared=True):
        evict.make_room()
        assert folder.exists() and (root / "store/conda/python").exists()
    evict.make_room()
    assert not folder.exists() and not (root / "store/conda/python").exists()


def test_no_entry_is_freed_while_an_assembly_holds_the_store(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    """While exec assembles, an entry it has just unpacked is listed nowhere
    yet: eviction then frees no entry and counts a folder's own bytes only,
    and a later call frees what the evicted folders left."""
    an_entry(root, "python")
    an_entry(root, "unpacking")
    folder = an_environment(root, "a", age=0, entries=("python",))
    cap(monkeypatch, 1000)
    with cache.store_locked():
        evict.make_room()
        assert not folder.exists()
        assert names(root / "store/conda") == ["python", "unpacking"]
    evict.make_room()
    assert len(names(root / "store/conda")) == 1


def test_a_call_that_cannot_free_the_store_does_not_chase_its_bytes(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    """While an assembly holds the store's lock, an entry no folder lists
    is left out of the count: the programs that fit beside it stay, and a
    later call frees the entry."""
    an_entry(root, "unpacked")
    a_program(root, "f", age=5)
    a_program(root, "a", age=0)
    cap(monkeypatch, 300)
    with cache.store_locked():
        evict.make_room()
    assert (root / "store/conda/unpacked").exists()
    assert names(root / "programs") == sorted([KEYS["a"], KEYS["f"]])
    evict.make_room()
    assert not (root / "store/conda/unpacked").exists()
    assert names(root / "programs") == sorted([KEYS["a"], KEYS["f"]])


def test_a_young_unlisted_entry_is_kept_and_not_chased_either(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    an_entry(root, "young")
    a_program(root, "f", age=5)
    cap(monkeypatch, 200)
    evict.make_room()
    assert (root / "store/conda/young").exists()
    assert (root / "programs" / KEYS["f"]).exists()

    cap(monkeypatch, 0)
    evict.make_room()
    assert (root / "store/conda/young").exists()


@pytest.mark.parametrize("kept_by", ["the store's lock", "its age"])
def test_an_entry_a_call_cannot_free_is_given_back_with_its_last_folder(
    root: Path, monkeypatch: pytest.MonkeyPatch, kept_by: str
) -> None:
    """Evicting the last folder that lists an entry gives back the entry's
    bytes even when this call may not free it, so the call stops at the
    oldest folder rather than evict every other folder chasing them."""
    stale = 3600 if kept_by == "its age" else -60
    monkeypatch.setattr(evict, "STALE_SECONDS", stale)
    an_entry(root, "python", size=5000)
    an_entry(root, "numpy", size=5000)
    oldest = an_environment(root, "a", age=0, entries=("python",))
    newer = an_environment(root, "b", age=1, entries=("numpy",))
    a_program(root, "f", age=5)
    cap(monkeypatch, 10100 + own_bytes(oldest) + own_bytes(newer) - 3000)
    if kept_by == "the store's lock":
        with cache.store_locked():
            evict.make_room()
    else:
        evict.make_room()
    assert not oldest.exists() and newer.exists()
    assert (root / "programs" / KEYS["f"]).exists()
    assert names(root / "store/conda") == ["numpy", "python"]


def test_only_entries_count_and_go_never_a_tools_bookkeeping(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    """An entry is a folder in rattler's cache, in uv's `archive-v0`, in
    `wheels/` or in `files/`; the tools' locks and pointers beside them
    stay."""
    store = root / "store"
    entries = ("conda/python", "uv/archive-v0/Xa9", "wheels/" + "a" * 64)
    for entry in (*entries, "files/" + "b" * 64):
        (store / entry).mkdir(parents=True)
        (store / entry / "file").write_bytes(b"x" * 100)
    (store / "files" / ("b" * 64) / "file").chmod(0o444)
    (store / "files" / ("b" * 64)).chmod(0o555)
    for bookkeeping in ("conda/python.lock", "conda/.cache.lock", "uv/.lock"):
        (store / bookkeeping).write_bytes(b"x" * 40)
    (store / "uv/wheels-v7/path").mkdir(parents=True)
    (store / "uv/wheels-v7/path/numpy.rev").write_bytes(b"x" * 40)
    cap(monkeypatch, 100)
    evict.make_room()
    left = sorted(
        str(path.relative_to(store)) for path in store.rglob("*") if path.is_file()
    )
    assert len([name for name in left if name.endswith("/file")]) == 1
    assert [name for name in left if not name.endswith("/file")] == [
        "conda/.cache.lock",
        "conda/python.lock",
        "uv/.lock",
        "uv/wheels-v7/path/numpy.rev",
    ]


def test_a_freed_uv_entry_takes_the_pointers_that_name_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, entries_age: None
) -> None:
    """uv trusts its pointer to an unpacked wheel and fails an install
    whose entry is gone, so freeing an entry removes each `.rev` pointer
    naming it, and no other."""
    store = root / "store"
    (store / "uv/archive-v0/Freed01").mkdir(parents=True)
    (store / "uv/archive-v0/Freed01/file").write_bytes(b"x" * 100)
    pointers = store / "uv/wheels-v7/url/f1d6"
    (pointers / "numpy").mkdir(parents=True)
    (pointers / "numpy/2.5.4-cp314.rev").write_bytes(b"\x93\xa7Freed01\x01")
    (pointers / "other.rev").write_bytes(b"\x93\xa7Kept002\x01")
    cap(monkeypatch, 50)
    evict.make_room()
    assert not (store / "uv/archive-v0/Freed01").exists()
    assert [path.name for path in pointers.rglob("*.rev")] == ["other.rev"]


def test_an_entry_a_killed_step_was_removing_is_swept(root: Path) -> None:
    aside = an_entry(root, "python.evicting-1f2e")
    kept = an_entry(root, "python")
    evict.sweep()
    assert not aside.exists() and kept.exists()


def test_what_a_killed_step_left_half_written_in_the_store_is_swept_once_old(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """exec's file entry under its hidden name, uv's unpacking folder and
    exec's copy of a wheel go once older than `STALE_SECONDS`, and never
    while a step holds the store's lock; the entries beside them stay."""
    store = root / "store"
    digest = "a" * 64
    left = [
        store / "files" / f".{digest}.k2j4x9",
        store / "uv" / ".tmpQ3zX9a",
        store / "wheels" / digest / ".numpy.whl.p0x1",
    ]
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.name == digest:
            path.write_bytes(b"x")
        else:
            (path / "lib").mkdir(parents=True)
            (path / "lib" / "file").write_bytes(b"x")
            (path / "lib").chmod(0o555)
    kept = [store / "files" / digest, store / "wheels" / digest / "numpy.whl"]
    kept[0].mkdir()
    kept[1].write_bytes(b"x")
    (store / "uv" / ".lock").write_bytes(b"")

    evict.sweep()
    assert all(path.exists() for path in left)

    monkeypatch.setattr(evict, "STALE_SECONDS", -60)
    with cache.store_locked():
        evict.sweep()
        assert all(path.exists() for path in left)
    evict.sweep()
    assert not any(path.exists() for path in left)
    assert all(path.exists() for path in kept)
    assert (store / "uv" / ".lock").exists()


def test_a_folder_not_under_a_name_of_its_kind_is_swept_and_not_counted(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An environment is named by its lock's fingerprint and exec's
    toolchain line: the sweep keeps it however old, and eviction counts it.
    A folder named by the fingerprint alone is neither counted nor kept."""
    folder = an_environment(root, "a", age=0, own=100)
    os.utime(folder, (0, 0))
    unnamed = root / "envs" / KEYS["b"]
    unnamed.mkdir()
    os.utime(unnamed, (0, 0))
    evict.sweep()
    assert folder.exists() and not unnamed.exists()
    found = evict.stored(evict.Store(True))
    assert [(age, size) for age, size, _ in found] == [(1000, own_bytes(folder))]

    cap(monkeypatch, 0)
    evict.make_room()
    assert not folder.exists()


def test_a_folder_a_killed_assembly_left_is_swept_only_under_its_lock(
    root: Path,
) -> None:
    """`<fingerprint>-<toolchain>.<anything>` is an assembly in progress, or
    a folder moved aside: swept once stale and its lock free, kept while
    young or held."""
    old = time.time() - evict.STALE_SECONDS - 60
    building = {}
    for name in "abc":
        building[name] = root / "envs" / f"{ENVS[name]}.x1y2"
        (building[name] / "lib").mkdir(parents=True)
        (building[name] / "lib").chmod(0o555)
        if name != "c":
            os.utime(building[name], (old, old))
    with cache.locked(ENVS["b"], kind="envs"):
        evict.sweep()
    assert not building["a"].exists()
    assert building["b"].exists() and building["c"].exists()


def test_environment_eviction_counts_nested_inodes_once(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = root / "envs" / ENVS["a"]
    (folder / "nested").mkdir(parents=True)
    (folder / "nested/file").write_bytes(b"ten bytes!")
    os.link(folder / "nested/file", folder / "same-inode")
    (folder / "link").symlink_to(folder / "nested")
    assert evict.folder_size(folder) == 10
    assert evict.folder_size(folder, linked=False) == 10
    (folder / "nested").chmod(0o555)
    cap(monkeypatch, 0)
    evict.make_room()
    assert names(root / "envs") == []


def test_an_evicted_environment_leaves_its_name_whole_before_it_is_removed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step killed while it removes an evicted folder leaves nothing under
    the folder's own name for exec to take for whole, and the sweep removes
    what it left."""
    folder = an_environment(root, "f", age=0, own=10)
    real = cache.discard

    def killed(path: Path) -> None:
        assert not folder.exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(cache, "discard", killed)
    cap(monkeypatch, 0)
    with pytest.raises(KeyboardInterrupt):
        evict.make_room()
    monkeypatch.setattr(cache, "discard", real)
    (left,) = (root / "envs").iterdir()
    assert left.name.startswith(f"{folder.name}.evicting-")
    os.utime(left, (0, 0))
    evict.sweep()
    assert names(root / "envs") == []
