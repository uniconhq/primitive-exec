"""Running the batch: each item's programs in their boxes, one alone, or
several side by side joined by pipes."""

import contextlib
import os
import select
import shutil
import signal
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO

from exec.box import (
    BOX_USERS_VARIABLE,
    DATA,
    OUTBOX,
    USR,
    Box,
    Command,
    Limits,
    Program,
    Run,
    Shown,
    box_users,
    check_memory,
    fresh_box,
    read_ahead,
    set_up_step,
    stage_data,
    step_memory_kb,
    wipe_gpus,
)
from exec.compile.build import Built, build, check_room
from exec.compile.environment import Toolchain, read_lock
from exec.compile.recipes import (
    Launch,
    build_memory_kb,
    recipe,
    start_of,
    unpack,
    unpacked_kb,
)
from exec.inputs import WALL_CLOCK, Entry, Item, Source
from exec.report import STDOUT, gather, judge, values, write_json
from exec.shared import OUTBOX_FILES, RUN_PATH, PrimitiveError

BOX = 0
"""The box every item of the one-program form runs in, made afresh each
time."""


@dataclass(frozen=True)
class Compiled:
    """A source's program as exec holds it; each run's box gets a copy of
    its file."""

    language: str
    path: Path
    toolchain: Toolchain
    start: str | None

    @property
    def uses_folder(self) -> bool:
        return recipe(self.language).uses_folder(self.toolchain.lock)

    def box_kb(self) -> int:
        if recipe(self.language).format.unpacked:
            return unpacked_kb(self.path)
        return 4 * -(-self.path.stat().st_size // 4096)

    def command(
        self, entry: Entry, *shown: Shown, pipes: tuple[int, ...] = ()
    ) -> Command:
        """How to run it under the entry's limits, seeing `shown`; its memory
        adds the recipe's headroom, for the runtime's own."""
        own = recipe(self.language)
        folder = self.toolchain.folder() if self.uses_folder else None
        env = {"PATH": RUN_PATH, "HOME": "/box/run", "TMPDIR": "/box/run"}
        env["LANG"] = "C.UTF-8"
        return Command(
            run=own.run(Launch(folder, self.start, int(entry.memory_limit))),
            env={**env, **own.run_env},
            limits=Limits(
                cpu=entry.cpu_limit,
                wall=entry.wall_limit,
                memory_kb=entry.memory_limit_kb + own.headroom_kb,
                processes=own.processes,
            ),
            start_in="/box/run",
            shown=(
                *shown,
                *([] if folder is None else [Shown("/env", folder, runs=True)]),
                *(Shown(each, Path(each), runs=True) for each in own.sees),
            ),
            pipes=pipes,
            gpus=bool(entry.gpus),
        )


def box_size_kb(entry: Entry, program_kb: int) -> int:
    """The size of a program's box tmpfs: its box's memory, which holds what
    the program writes there before the size does, as every page it writes
    is charged to the box's memory, plus the program, which is charged to
    exec's. Its data is bound, not copied, so takes none."""
    headroom_kb = recipe(entry.source.language).headroom_kb
    return entry.memory_limit_kb + headroom_kb + program_kb


def run_batch(root: Path, items: list[Item]) -> list[dict[str, object]]:
    """Compile each source of the batch once, then run the items one after
    another, each in a fresh set of boxes, and return one outputs entry per
    item. When a source does not compile no program runs.

    The links to the pipes go in the container's `/tmp`, which no box sees
    but for its own folder of them. The compiles
    go under the working directory, which holds a program up to 32 MB for
    each source.
    """
    users = box_users()
    most = max((len(item.programs) for item in items), default=0)
    if most > len(users):
        raise PrimitiveError(
            f"a run has {most} programs, and {BOX_USERS_VARIABLE} gives "
            f"{len(users)} box users, one for each"
        )
    memory_kb = step_memory_kb()
    sources = sorted(
        {source for item in items for source in item.sources},
        key=lambda source: (str(source.environment), source.language),
    )
    locks = {
        source: read_lock(
            source.environment, recipe(source.language).uses or source.language
        )
        for source in sources
    }
    check_room(memory_kb, max(build_memory_kb(source.language) for source in sources))
    set_up_step(users, memory_kb)
    scratch = Path(tempfile.mkdtemp(prefix="exec-"))
    work = Path(tempfile.mkdtemp(prefix="compile-", dir=root))
    stage = Path(tempfile.mkdtemp(prefix="data-", dir=root))
    toolchains: dict[Source, Toolchain] = {}
    shared: dict[str, Toolchain] = {}
    try:
        for source, lock in locks.items():
            if lock.fingerprint not in shared:
                shared[lock.fingerprint] = Toolchain(root, lock)
            toolchains[source] = shared[lock.fingerprint]
        built = build_each(items, toolchains, work)
        compiled = {
            source: Compiled(
                source.language,
                each.program,
                toolchains[source],
                start_of(source.language, each.program),
            )
            for source, each in built.items()
            if each.program is not None
        }
        if items[0].form == "build" or any(
            each.outcome != "finished" for each in built.values()
        ):
            return [
                {"run": item.run, "outputs": not_compiled(item, built)}
                for item in items
            ]
        # A program that runs on its toolchain at /env needs it assembled,
        # which a compile the cache held did not do; one linked whole needs
        # none.
        folders = {
            each.toolchain.folder() for each in compiled.values() if each.uses_folder
        }
        for item in items:
            needed = sum(
                box_size_kb(entry, compiled[entry.source].box_kb())
                for entry in item.programs
            )
            check_memory(needed, memory_kb, item.run)
        read_ahead([USR, *folders])
        results: list[dict[str, object]] = []
        for item in items:
            data = stage / str(item.number)
            if item.form == "programs":
                outputs = run_programs(root, item, compiled, scratch, data)
            else:
                outputs = run_item(root, item, compiled, data)
            results.append({"run": item.run, "outputs": outputs | logs(item, built)})
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(stage, ignore_errors=True)
    return results


def build_each(
    items: list[Item], toolchains: dict[Source, Toolchain], work: Path
) -> dict[Source, Built]:
    built: dict[Source, Built] = {}
    for item in items:
        for source in item.sources:
            if source not in built:
                built[source] = build(
                    source.program,
                    source.language,
                    source.entry,
                    work / str(len(built)),
                    toolchain=toolchains[source],
                )
    return built


def logs(item: Item, built: dict[Source, Built]) -> dict[str, object]:
    if item.form != "programs":
        return {"log": built[item.sources[0]].log}
    return {f"{entry.name}.log": built[entry.source].log for entry in item.programs}


def not_compiled(item: Item, built: dict[Source, Built]) -> dict[str, object]:
    """The outputs of an item when the batch ran nothing. Every item gives
    the same outcome, even a build item whose own source compiled, as the
    declaration's `once` says, so the backend reads the right one from
    any of them."""
    failed = any(each.outcome != "finished" for each in built.values())
    return logs(item, built) | {"outcome": "compile_error" if failed else "finished"}


def run_item(
    root: Path,
    item: Item,
    compiled: dict[Source, Compiled],
    data: Path,
) -> dict[str, object]:
    """Run an item of the one-program form in a fresh box and return its
    outputs, all of them whatever the outcome.

    The box's folder is a tmpfs of its own; the run sees `/box/tmp` and
    `/box/shm` as `/tmp` and `/dev/shm` too, so the tmpfs's size and inode
    cap hold them. A program that uses a GPU has the GPUs' memory wiped
    first (`wipe_gpus`). The time is the CPU time the box measured; a run the
    wall clock stopped, one that slept or waited, may have used little.
    """
    (entry,) = item.programs
    own = compiled[entry.source]
    output = root / "out" / str(item.number) / "output"
    output.mkdir(parents=True)
    stage_data(data, entry.data)
    read_ahead(entry.data.values())
    if entry.gpus:
        wipe_gpus()
    with fresh_box(BOX, box_size_kb(entry, own.box_kb())) as box:
        fill_box(item, entry, own, box.folder)
        run = execute(entry, own, box, output / STDOUT, item.output_limit, data)
        fits = gather(box.folder / OUTBOX, output, item.output_limit, OUTBOX_FILES)
        run = replace(run, no_inodes=box.full(), over_output=not fits)
        ended = judge(run, recipe(own.language).out_of_memory)
        outputs: dict[str, object] = {
            "output": {"folder": f"out/{item.number}/output"},
            "time_ms": round(run.cpu_seconds * 1000),
            "wall_time_ms": round(run.wall_seconds * 1000),
            "memory_kb": run.memory_kb,
            "ended": ended,
            "outcome": "finished" if ended == "finished" else "unfinished",
        }
        if stderr := box.stderr():
            outputs["stderr"] = stderr
        if entry.manifest is not None:
            outputs |= values(ended, box.folder / OUTBOX, entry.manifest)
    return outputs


def fill_box(item: Item, entry: Entry, own: Compiled, box: Path) -> None:
    """Copy a program into its box before its clock starts, beside the empty
    folders it starts in and leaves its outputs in. A native
    executable is made executable, since the file under `in/` may not be.
    The program owns the copy while it runs, so it may change its mode,
    times or attributes; the copy goes with the box.
    """
    own_recipe = recipe(own.language)
    copy = box / "program"
    try:
        if own_recipe.format.unpacked:
            unpack(own.path, copy, own_recipe.links)
        else:
            shutil.copyfile(own.path, copy)
            copy.chmod(0o755 if own_recipe.format.executable else 0o644)
    except OSError as error:
        which = entry.name if item.form == "programs" else f"of run {item.run}"
        raise PrimitiveError(
            f"the program {which} could not be copied: {error.strerror}"
        ) from error
    (box / "run").mkdir(mode=0o755)
    (box / OUTBOX).mkdir()


def execute(
    entry: Entry,
    program: Compiled,
    box: Box,
    output: Path,
    limit: int,
    data: Path,
) -> Run:
    """Run the program of the one-program form in `box` and return what it
    did. Standard output is a pipe exec reads up to `limit` bytes and one byte
    more, then closes, so output costs the box no memory and a run printing on
    past the limit dies of `SIGPIPE`.
    """
    started = box.start(program.command(entry, Shown(DATA, data)), "the program")
    keep(started.stdout, output, limit)
    return started.wait()


FACTS = (
    "time_ms",
    "wall_time_ms",
    "memory_kb",
    "ended",
    "values_error",
    "signal",
    "ended_at",
    "stopped_by",
)
OVER_LIMIT = frozenset({"time_limit", "memory_limit", "output_limit"})
PIPES = "/pipes"
PIPE_MODE = 0o042


@dataclass
class Running:
    """One program while the item runs. `limit` is the most bytes it may print
    and leave, `files` the most files and folders its outbox may hold,
    `ended_at` is in milliseconds from just before the first program started,
    and `run` is set once it has ended.
    """

    entry: Entry
    out_of_memory: int | None
    box: Box
    output: Path
    limit: int
    files: int
    ends: list[int] = field(default_factory=list)
    program: Program | None = None
    reader: threading.Thread | None = None
    ended_at: int | None = None
    stopped_by: str | None = None
    run: Run | None = None


def run_programs(
    root: Path,
    item: Item,
    compiled: dict[Source, Compiled],
    scratch: Path,
    data: Path,
) -> dict[str, object]:
    """Run an item of the several-programs form, its programs side by side,
    each in a fresh box, and return its outputs. Every box is made and
    filled before the first program starts, after one wipe of the GPUs'
    memory when any program uses a GPU (`wipe_gpus`).
    """
    out = root / "out" / str(item.number)
    out.mkdir(parents=True, exist_ok=True)
    pipes = scratch / "pipes" / str(item.number)
    read_ahead(path for entry in item.programs for path in entry.data.values())
    if any(entry.gpus for entry in item.programs):
        wipe_gpus()
    with contextlib.ExitStack() as stack:
        running: list[Running] = []
        programs: list[Compiled] = []
        for number, entry in enumerate(item.programs):
            own = compiled[entry.source]
            box = stack.enter_context(
                fresh_box(number, box_size_kb(entry, own.box_kb()))
            )
            each = Running(
                entry=entry,
                out_of_memory=recipe(own.language).out_of_memory,
                box=box,
                output=out / entry.name,
                limit=item.output_limit,
                files=OUTBOX_FILES // len(item.programs),
            )
            fill_box(item, entry, own, box.folder)
            programs.append(own)
            stage_data(data / entry.name, entry.data)
            each.output.mkdir()
            running.append(each)
        stack.callback(shutil.rmtree, pipes, True)
        make_links(item, running, pipes, stack)
        started = time.monotonic()
        for each, program in zip(running, programs, strict=True):
            each.program = start(each, program, pipes, data)
        watch(running, started)
        facts = {each.entry.name: program_facts(each) for each in running}
    outputs: dict[str, object] = {}
    for name, found in facts.items():
        write_json(out / f"{name}.json", found)
        outputs[f"{name}.output"] = {"folder": f"out/{item.number}/{name}"}
        outputs[f"{name}.facts"] = {"file": f"out/{item.number}/{name}.json"}
        outputs |= {f"{name}.{fact}": found[fact] for fact in FACTS if fact in found}
        written = found.get("values", {})
        assert isinstance(written, dict)
        outputs |= {f"{name}.{value}": each for value, each in written.items()}
    for ran in running:
        # Never among its facts, which a workflow may show where this must not be.
        if stderr := ran.box.stderr():
            outputs[f"{ran.entry.name}.stderr"] = stderr
    outputs["outcome"] = "finished"
    return outputs


def make_links(
    item: Item,
    running: list[Running],
    pipes: Path,
    stack: contextlib.ExitStack,
) -> None:
    """Make each link before any box starts, an anonymous pipe each, and
    give each program its ends.

    A link `a -> b` is a pipe whose ends `a` and `b` inherit, each under the
    number exec holds it by, reached through `to_b` and `from_a` links to
    `/proc/self/fd`. A pipe opened again by its path never waits for the
    other end, there or gone, and reads what is left in it. The pipe is
    root's and in the reading program's group, which may only read it, and
    only the writing program is left of everyone else, who may only write
    (`PIPE_MODE`): neither can open it the other way or change its mode.

    exec keeps every end as the program's stand-in, until it has seen the
    program end. The program at the other end then sees no end of input
    or `SIGPIPE` before exec has read how this one ended and stopped it
    where that stops the others, so a judge stopped for the contestant's limit
    is stopped before it can read the contestant gone and judge that.
    """
    by_name = {each.entry.name: each for each in running}
    for each in running:
        (pipes / each.entry.name).mkdir(mode=0o755, parents=True)
    for link in item.links:
        writer, reader = by_name[link.writer], by_name[link.reader]
        reading, writing = os.pipe()
        stack.callback(close_quietly, reading)
        stack.callback(close_quietly, writing)
        os.fchown(writing, 0, reader.box.user)
        os.fchmod(writing, PIPE_MODE)
        (pipes / link.writer / f"to_{link.reader}").symlink_to(
            f"/proc/self/fd/{writing}"
        )
        (pipes / link.reader / f"from_{link.writer}").symlink_to(
            f"/proc/self/fd/{reading}"
        )
        writer.ends.append(writing)
        reader.ends.append(reading)


def close_quietly(descriptor: int) -> None:
    with contextlib.suppress(OSError):
        os.close(descriptor)


def start(
    each: Running,
    program: Compiled,
    pipes: Path,
    data: Path,
) -> Program:
    """Start one program in its box, seeing its data and its pipes' links."""
    entry = each.entry
    command = program.command(
        entry,
        Shown(PIPES, pipes / entry.name),
        Shown(DATA, data / entry.name),
        pipes=tuple(each.ends),
    )
    started = each.box.start(command, f"the program {entry.name}")
    each.reader = threading.Thread(
        target=keep,
        args=(started.stdout, each.output / STDOUT, each.limit),
        daemon=True,
    )
    each.reader.start()
    return started


def keep(source: IO[bytes], target: Path, limit: int) -> None:
    """Copy what `source` gives into `target`, up to one byte past `limit`,
    which says it gave more: a reader that went on would let a run print
    without end."""
    room = limit + 1
    with source, target.open("wb") as stream:
        while chunk := os.read(source.fileno(), min(1 << 16, room)):
            stream.write(chunk)
            room -= len(chunk)


def watch(running: list[Running], started: float) -> None:
    """Wait for every program to end.

    Each program's ending time is when its box's cgroup empties after it
    was seen holding a process, or failing that when its isolate exits.
    Each wake gets a time at least 1 ms after the one before, so a program
    that ended because another's end was let go, which is always at a later
    wake, is always later, though both fell in one millisecond. A stopper's
    stand-ins are held until every program has ended, so none it stopped sees
    it gone first.
    """
    poller = select.poll()
    owners: dict[int, Running] = {}
    for each in running:
        assert each.program is not None
        poller.register(each.program.exited, select.POLLIN)
        poller.register(each.program.events, select.POLLPRI)
        owners[each.program.exited] = owners[each.program.events] = each
    stopper = None
    held: list[int] = []
    now = -1
    while owners:
        ready = poller.poll()
        now = max(round((time.monotonic() - started) * 1000), now + 1)
        for descriptor, _ in ready:
            owner = owners.get(descriptor)
            if owner is None:
                continue
            each, program = owner, owner.program
            assert program is not None
            if descriptor == program.events:
                if program.emptied() and each.ended_at is None:
                    each.ended_at = now
                continue
            for done in (program.exited, program.events):
                poller.unregister(done)
                del owners[done]
            reap(each)
            if each.ended_at is None:
                each.ended_at = now
            stopper = let_go(each, running, stopper, held)
    for stand_in in held:
        close_quietly(stand_in)


def let_go(
    each: Running, running: list[Running], stopper: str | None, held: list[int]
) -> str | None:
    """Once a program has ended, stop the others if it is the first whose
    ending stops them, then close its stand-ins, or hold them when it
    stopped the others."""
    if stopper is None and stops(each):
        stopper = stop_others(each, running)
        held.extend(each.ends)
    else:
        for stand_in in each.ends:
            close_quietly(stand_in)
    return stopper


def stops(each: Running) -> bool:
    assert each.run is not None
    if each.run.interrupted:
        return False
    over = judge(each.run, each.out_of_memory) in OVER_LIMIT
    return over or each.entry.stops_others


def stop_others(each: Running, running: list[Running]) -> str:
    """Stop every program still running."""
    for other in running:
        if other.run is None and other.program is not None:
            other.stopped_by = each.entry.name
            other.program.stop()
    return each.entry.name


def reap(each: Running) -> None:
    """Read what one program did once it has ended, its box still there, and
    copy its outbox out."""
    assert each.program is not None and each.reader is not None
    run = each.program.wait()
    each.reader.join()
    fits = gather(each.box.folder / OUTBOX, each.output, each.limit, each.files)
    each.run = replace(run, no_inodes=each.box.full(), over_output=not fits)
    if not each.run.interrupted:
        each.stopped_by = WALL_CLOCK if each.run.over_time == "wall" else None


def program_facts(each: Running) -> dict[str, object]:
    assert each.run is not None and each.ended_at is not None
    run, entry = each.run, each.entry
    ended = judge(run, each.out_of_memory)
    facts: dict[str, object] = {
        "time_ms": round(run.cpu_seconds * 1000),
        "wall_time_ms": round(run.wall_seconds * 1000),
        "memory_kb": run.memory_kb,
        "ended": ended,
    }
    written: dict[str, object] = {}
    if entry.manifest is not None:
        stopper = each.stopped_by if run.interrupted else None
        written = values(ended, each.box.folder / OUTBOX, entry.manifest, stopper)
        if "values_error" in written:
            facts["values_error"] = written.pop("values_error")
    if run.returncode < 0:
        facts["signal"] = signal_name(-run.returncode)
    facts["ended_at"] = each.ended_at
    if each.stopped_by is not None:
        facts["stopped_by"] = each.stopped_by
    if written:
        facts["values"] = written
    return facts


def signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"
