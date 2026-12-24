"""The machine's cache as steps use it: one at a time, whatever one left
unfinished deleted by the next, and held to its cap by each that adds to it.
A temporary folder stands in place of /cache."""

import hashlib
import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from exec.compile import cache
from exec.shared import SCHEMA_VERSION
from support import CACHE_CAP_BYTES, ROOT

DISK_SHORT = cache.disk_short
KEYS = {name: hashlib.sha256(name.encode()).hexdigest() for name in "abcdef"}
LINE = hashlib.sha256(b"toolchain").hexdigest()

STEP = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
from exec import main
from exec.compile import cache, environment

cache.CACHE, root = Path(sys.argv[1]), Path(sys.argv[2])
cache.disk_short = lambda: False
cache.MEASURED_EVERY = 1

def say(word):
    print(word, flush=True)

def run_batch(root, items):
{batch}
    return []

main.run_batch = run_batch
main.leftovers.clear = lambda: None
main.run(root, [SimpleNamespace(alone=False)])
"""
"""A step in a process of its own, whose batch is the test's."""

StartStep = Callable[[str], subprocess.Popen[str]]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty cache on a disk with room to spare, whatever the tester's
    disk holds, but in the test of the disk's rule."""
    monkeypatch.setattr(cache, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(cache, "disk_short", lambda: False)
    monkeypatch.setenv(cache.CAP_VARIABLE, CACHE_CAP_BYTES)
    cache.CACHE.mkdir()
    return cache.CACHE


@pytest.fixture
def start_step(root: Path, tmp_path: Path) -> Iterator[StartStep]:
    started: list[subprocess.Popen[str]] = []

    def start(batch: str) -> subprocess.Popen[str]:
        work = tmp_path / f"step-{len(started)}"
        work.mkdir()
        code = STEP.format(batch=textwrap.indent(textwrap.dedent(batch), "    "))
        step = subprocess.Popen(
            [sys.executable, "-c", code, str(root), str(work)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=os.environ | {"PYTHONPATH": str(ROOT / "src")},
        )
        started.append(step)
        return step

    yield start
    for step in started:
        step.kill()
        step.communicate()


def heard(step: subprocess.Popen[str]) -> str:
    """The next line the step prints; empty once it has ended."""
    assert step.stdout is not None
    line: str = step.stdout.readline()
    return line.strip()


def ran(step: subprocess.Popen[str]) -> None:
    step.communicate(timeout=20)
    assert step.returncode == 0


def cap(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    monkeypatch.setenv(cache.CAP_VARIABLE, str(size))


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
    folder = root / "envs" / f"{KEYS[name]}-{LINE}"
    (folder / "lib").mkdir(parents=True)
    for entry in entries:
        os.link(root / "store" / "conda" / entry / "file", folder / "lib" / entry)
    if own:
        (folder / "lib" / "own").write_bytes(b"y" * own)
    store = [f"conda/{entry}" for entry in entries]
    (folder / "ready.json").write_text(json.dumps({"store": store}))
    os.utime(folder, (1000 + age, 1000 + age))
    return folder


def own_bytes(folder: Path) -> int:
    return cache.folder_size(folder, linked=False)


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def test_two_steps_at_once_take_turns(start_step: StartStep) -> None:
    """The second has the cache only once the first has ended its runs, which
    may use an environment of the cache to their end, and says it waits."""
    first = start_step("say('first in'); sys.stdin.readline(); say('first out')")
    assert heard(first) == "first in"
    second = start_step("say('second in')")
    assert second.stderr is not None
    said = second.stderr.readline()
    assert said == "exec: waiting for another step on this machine to end\n"
    with pytest.raises(subprocess.TimeoutExpired):
        second.wait(timeout=1)
    assert first.stdin is not None
    first.stdin.write("\n")
    first.stdin.flush()
    assert heard(first) == "first out"
    assert heard(second) == "second in"
    _, said = first.communicate(timeout=20)
    assert said == ""
    _, said = second.communicate(timeout=20)
    assert said == ""


def test_what_a_killed_step_left_unfinished_is_deleted_by_the_next(
    root: Path, start_step: StartStep
) -> None:
    """The kernel lets go of a killed step's lock, however short a time ago
    it was killed. What it had finished stays."""
    finished = a_program(root, "a", age=0)
    killed = start_step(
        f"""
        def half_copied(origin, target):
            target.write_bytes(b"half")
            say("half stored")
            time.sleep(60)
        cache.copy_plain = half_copied
        cache.store_program("{KEYS["b"]}", "finished", "", Path("program"))
        """
    )
    assert heard(killed) == "half stored"
    assert len(names(root / "programs")) == 2
    waiting = start_step("say('in')")
    killed.kill()
    assert heard(waiting) == "in"
    ran(waiting)
    assert names(root / "programs") == [finished.name]


def test_a_step_measures_the_cache_only_when_it_added_to_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, start_step: StartStep
) -> None:
    """A cache past its cap, as after the cap was lowered, is left as it is by
    a step that adds nothing, though it uses what is there, and is within it
    after one that adds, which keeps what it added."""
    for name in "ab":
        cache.store_program(KEYS[name], "compile_error", "", None)
    cap(monkeypatch, 150)
    use = f"say(cache.stored_program('{KEYS['a']}', root / 'copy').outcome)"
    using = start_step(use)
    assert heard(using) == "compile_error"
    ran(using)
    assert names(root / "programs") == sorted([KEYS["a"], KEYS["b"]])
    ran(start_step(f"cache.store_program('{KEYS['c']}', 'compile_error', '', None)"))
    assert names(root / "programs") == [KEYS["c"]]


def test_a_step_that_fails_still_holds_the_cache_to_its_cap(
    root: Path, monkeypatch: pytest.MonkeyPatch, start_step: StartStep
) -> None:
    a_program(root, "a", age=0)
    cap(monkeypatch, 150)
    failed = start_step(
        f"""
        cache.store_program('{KEYS["c"]}', 'compile_error', '', None)
        raise main.PrimitiveError("the batch failed")
        """
    )
    ran(failed)
    assert names(root / "programs") == [KEYS["c"]]


def test_a_bad_cap_refuses_a_step_before_any_program_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_step: StartStep
) -> None:
    monkeypatch.setenv(cache.CAP_VARIABLE, "10G")
    refused = start_step("say('a program ran')")
    assert heard(refused) == ""
    ran(refused)
    assert json.loads((tmp_path / "step-0/outputs.json").read_text()) == {
        "schema_version": SCHEMA_VERSION,
        "error": f"{cache.CAP_VARIABLE} is not a number of bytes: '10G'",
    }


@pytest.mark.parametrize(
    ("ending", "written"),
    [
        ("pass", {"batch": []}),
        (
            "raise main.PrimitiveError('the batch failed')",
            {"error": "the batch failed"},
        ),
    ],
)
def test_a_clean_up_that_fails_changes_nothing_of_what_the_step_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start_step: StartStep,
    ending: str,
    written: dict[str, object],
) -> None:
    cap(monkeypatch, 0)
    step = start_step(
        f"""
        def failed(folder):
            say("cleaning up")
            raise OSError(5, "Input/output error")
        cache.remove = failed
        cache.store_program('{KEYS["a"]}', 'compile_error', '', None)
        {ending}
        """
    )
    assert heard(step) == "cleaning up"
    ran(step)
    outputs = json.loads((tmp_path / "step-0/outputs.json").read_text())
    assert outputs == {"schema_version": SCHEMA_VERSION} | written


def test_a_cached_compile_that_is_not_whole_and_cannot_be_removed_is_a_miss(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The step compiles again, and says it could not cache that."""
    a_program(root, "a", age=0)

    def failed(folder: Path) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(cache, "remove", failed)
    assert cache.stored_program(KEYS["a"], tmp_path / "copy") is None
    cache.store_program(KEYS["a"], "compile_error", "", None)
    assert "could not be cached: [Errno 5]" in capsys.readouterr().err


@pytest.mark.parametrize(
    "install",
    [
        "environment.install_wheel(root, root)",
        "environment.install_apart(root, SimpleNamespace(pieces={}, conda=[],"
        " platform=''))",
    ],
    ids=["uv", "conda"],
)
def test_a_step_waits_for_a_dead_steps_installer_to_stop_writing(
    root: Path, tmp_path: Path, start_step: StartStep, install: str
) -> None:
    """An installer may outlive the exec that started it, still writing to the
    store, so the lock is its too."""
    uv, stop = tmp_path / "uv", tmp_path / "stop"
    uv.write_text(f"#!/bin/sh\ntouch {tmp_path}/on\nuntil [ -e {stop} ]; do :; done\n")
    uv.chmod(0o755)
    killed = start_step(
        f"""
        async def install_conda(*_):
            import subprocess
            subprocess.run([environment.UV])
        environment.UV = Path("{uv}")
        environment.install_conda = install_conda
        {install}
        """
    )
    while not (tmp_path / "on").exists():
        time.sleep(0.01)
    killed.kill()
    killed.wait()
    waiting = start_step("say('in')")
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            waiting.wait(timeout=1)
    finally:
        stop.touch()
    assert heard(waiting) == "in"
    ran(waiting)


def test_a_step_makes_room_first_when_the_disk_is_short(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk could fail a step before it adds anything, and so every
    step after it. A cache within its cap goes on being evicted, oldest
    first, while less than a tenth of the disk is free, and stops once it
    is."""
    for age, name in enumerate("abcd"):
        a_program(root, name, age=age)
    programs = root / "programs"

    def statvfs(path: Path) -> os.statvfs_result:
        free = 1000 - 520 - 100 * len(list(programs.iterdir()))
        return os.statvfs_result((1, 1, 1000, free, free, 0, 0, 0, 0, 255))

    monkeypatch.setattr(cache, "disk_short", DISK_SHORT)
    monkeypatch.setattr(os, "statvfs", statvfs)
    for _ in range(2):
        with cache.exclusive():
            assert names(programs) == sorted(KEYS[name] for name in "bcd")


def test_new_programs_alone_have_the_cache_measured_once_in_many(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    measured: list[int] = []
    monkeypatch.setattr(cache, "MEASURED_EVERY", 3)
    monkeypatch.setattr(cache, "disk_short", lambda: False)
    monkeypatch.setattr(cache, "make_room", measured.append)
    seen = []
    for age, name in enumerate("abcd"):
        with cache.exclusive():
            a_program(root, name, age=age)
        seen.append(len(measured))
    with cache.exclusive():
        an_entry(root, "python")
    assert [*seen, len(measured)] == [0, 0, 1, 1, 2]


def test_past_its_cap_compiled_programs_go_by_last_use(root: Path) -> None:
    for age, name in enumerate("abcd"):
        a_program(root, name, age=age)
    os.utime(root / "programs" / KEYS["a"], (2000, 2000))
    cache.make_room(250)
    assert names(root / "programs") == sorted([KEYS["a"], KEYS["d"]])


def test_two_folders_listing_one_entry_count_it_once_and_keep_it(root: Path) -> None:
    """A folder counts only its own files, so an entry two folders link is
    counted once, and evicting one of them leaves the entry to the other."""
    an_entry(root, "python")
    older = an_environment(root, "a", age=0, entries=("python",))
    newer = an_environment(root, "b", age=1, entries=("python",))
    assert own_bytes(older) == (older / "ready.json").stat().st_size
    total = 1000 + own_bytes(older) + own_bytes(newer)
    cache.make_room(total)
    assert older.exists() and newer.exists()

    cache.make_room(total - 1)
    assert not older.exists() and newer.exists()
    assert (root / "store/conda/python/file").stat().st_nlink == 2


def test_the_last_folder_listing_an_entry_frees_it_and_eviction_stops_once_it_fits(
    root: Path,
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
    cache.make_room(total - own_bytes(oldest) - 1)
    assert not oldest.exists() and not older.exists() and newest.exists()
    assert names(root / "store/conda") == ["gcc"]


def test_an_entry_no_folder_lists_goes_before_any_folder(root: Path) -> None:
    an_entry(root, "python")
    an_entry(root, "left")
    folder = an_environment(root, "a", age=0, entries=("python",))
    cache.make_room(1000 + own_bytes(folder))
    assert folder.exists()
    assert names(root / "store/conda") == ["python"]


def test_only_entries_count_and_go_never_a_tools_bookkeeping(root: Path) -> None:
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
    cache.make_room(100)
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


def test_a_freed_uv_entry_takes_the_pointers_that_name_it(root: Path) -> None:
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
    cache.make_room(50)
    assert not (store / "uv/archive-v0/Freed01").exists()
    assert [path.name for path in pointers.rglob("*.rev")] == ["other.rev"]


@pytest.mark.parametrize("since_the_start", [True, False])
def test_an_entry_from_before_the_machine_started_goes_unless_an_environment_lists_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, since_the_start: bool
) -> None:
    """The machine may have lost power before the entry was on its disk,
    where an environment lists only what is. One left by a step that died
    since is whole."""
    an_entry(root, "listed")
    an_environment(root, "a", age=0, entries=("listed",))
    an_entry(root, "left")
    pointer = root / "store/uv/wheels-v7/url/f1d6/numpy.rev"
    pointer.parent.mkdir(parents=True)
    pointer.write_bytes(b"")
    started = time.time() + (-3600 if since_the_start else 3600)
    monkeypatch.setattr(cache, "machine_started", lambda: started)
    cache.drop_unsure()
    left = ["left", "listed"] if since_the_start else ["listed"]
    assert names(root / "store/conda") == left
    assert pointer.exists() == since_the_start


def test_the_machine_started_before_now(root: Path) -> None:
    assert an_entry(root, "new").stat().st_ctime > cache.machine_started()


def test_what_uv_left_unpacking_is_deleted_and_its_own_files_stay(root: Path) -> None:
    unpacking = root / "store/uv/.tmpQ3zX9a"
    (unpacking / "lib").mkdir(parents=True)
    (unpacking / "lib/file").write_bytes(b"x")
    (unpacking / "lib").chmod(0o555)
    (root / "store/uv/.lock").touch()
    with cache.exclusive():
        assert names(root / "store/uv") == [".lock"]


def test_a_folder_counts_each_inode_once(root: Path) -> None:
    folder = an_environment(root, "a", age=0)
    ready = (folder / "ready.json").stat().st_size
    (folder / "lib/file").write_bytes(b"ten bytes!")
    os.link(folder / "lib/file", folder / "same-inode")
    (folder / "link").symlink_to(folder / "lib")
    (folder / "lib").chmod(0o555)
    assert cache.folder_size(folder) == own_bytes(folder) == ready + 10
    cache.make_room(0)
    assert names(root / "envs") == []


def test_what_exec_did_not_put_beside_its_cache_is_left_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grading machine that is one container keeps its own file there."""
    (root / "machine.json").write_text("its token")
    (root / "programs" / KEYS["a"]).mkdir(parents=True)
    cache.drop_unsure()
    monkeypatch.setenv(cache.CAP_VARIABLE, "1")
    monkeypatch.setattr(cache, "disk_short", lambda: True)
    cache.make_room(0)
    assert cache.finished("programs") == []
    assert (root / "machine.json").read_text() == "its token"


def test_a_step_killed_while_it_evicts_leaves_no_half_removed_folder(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What was being removed is no longer under its own name, so no step
    takes it for whole, and the next deletes it."""
    an_entry(root, "python")
    an_environment(root, "a", age=0, entries=("python",))

    def killed(path: Path) -> None:
        raise KeyboardInterrupt

    for place in ("envs", "store/conda"):
        with monkeypatch.context() as patched:
            patched.setattr(cache, "discard", killed)
            with pytest.raises(KeyboardInterrupt):
                cache.make_room(0)
        assert len(names(root / place)) == 1
        with cache.exclusive():
            assert names(root / place) == []
