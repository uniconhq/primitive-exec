"""Running the batch: each item's programs in their boxes, one alone, or
several side by side joined by pipes."""

import contextlib
import os
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, BinaryIO

from exec.box import (
    BOX_CGROUPS,
    BOX_FOLDERS,
    BOX_USERS_VARIABLE,
    OUTBOX,
    Run,
    box_size_kb,
    box_users,
    check_isolate,
    check_memory,
    data_binding,
    exit_code,
    fresh_box,
    isolate_command,
    read_ahead,
    read_meta,
    set_up_step,
    stage_data,
    step_memory_kb,
    wipe_gpus,
)
from exec.compile.build import Built, build, check_room, make_ready
from exec.compile.environment import Toolchain, read_lock
from exec.compile.recipes import (
    Launch,
    build_room_kb,
    recipe,
    start_of,
    unpack,
    unpacked_kb,
)
from exec.inputs import WALL_CLOCK, Entry, Item, Source
from exec.report import STDOUT, copy_outbox, judge, values, write_json
from exec.shared import OUTBOX_FILES, OUTPUT_LIMIT, PrimitiveError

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

    def command(self, entry: Entry) -> list[str]:
        folder = self.toolchain.folder() if self.uses_folder else None
        launch = Launch(folder, self.start, int(entry.memory_limit))
        return recipe(self.language).run(launch)


def run_batch(root: Path, items: list[Item]) -> list[dict[str, object]]:
    """Compile each source of the batch once, then run the items one after
    another, each in a fresh set of boxes, and return one outputs entry per
    item. When a source does not compile no program runs.

    isolate's meta files and the links to the pipes go in the container's
    `/tmp`, which no box sees but for its own folder of pipes. The compiles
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
        source: read_lock(source.environment, source.language) for source in sources
    }
    check_room(
        memory_kb,
        max(build_room_kb(source.language, locks[source]) for source in sources),
    )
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
        for each in compiled.values():
            if each.uses_folder:
                each.toolchain.folder()
        for item in items:
            needed = sum(
                box_size_kb(
                    entry,
                    compiled[entry.source].box_kb(),
                    recipe(entry.source.language),
                )
                for entry in item.programs
            )
            check_memory(needed, memory_kb, item.run)
        results: list[dict[str, object]] = []
        for item in items:
            data = stage / str(item.number)
            if item.form == "programs":
                outputs = run_programs(root, item, compiled, scratch, data, users)
            else:
                outputs = run_item(root, item, compiled, scratch, data)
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
            if source not in built and not source.program:
                built[source] = make_ready(toolchains[source])
            elif source not in built:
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
    declaration's `once` says, so a forge reading items one by one reads
    the right one."""
    failed = any(each.outcome != "finished" for each in built.values())
    return logs(item, built) | {"outcome": "compile_error" if failed else "finished"}


def run_item(
    root: Path,
    item: Item,
    compiled: dict[Source, Compiled],
    scratch: Path,
    data: Path,
) -> dict[str, object]:
    """Run an item of the one-program form in a fresh box and return its
    outputs, all of them whatever the outcome.

    The box's folder is a tmpfs of its own; the run sees `/box/tmp` and
    `/box/shm` as `/tmp` and `/dev/shm` too, so the tmpfs's size and inode
    cap hold them. A program that uses a GPU has the GPUs' memory wiped
    first (`wipe_gpus`). The time is the CPU time isolate measured; a run the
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
    with fresh_box(BOX, box_size_kb(entry, own.box_kb(), recipe(own.language))) as box:
        fill_box(item, entry, own, box)
        (box / "run").mkdir(mode=0o755)
        (box / OUTBOX).mkdir()
        for name in BOX_FOLDERS:
            (box / name).mkdir()
            (box / name).chmod(0o1777)
        run = execute(entry, own, output / STDOUT, scratch, data)
        printed = (output / STDOUT).stat().st_size
        fits = not run.over_output and copy_outbox(
            box / OUTBOX, output, OUTPUT_LIMIT - printed, OUTBOX_FILES
        )
        run = replace(run, no_inodes=os.statvfs(box).f_ffree == 0, over_output=not fits)
        ended = judge(run, recipe(own.language).out_of_memory)
        outputs: dict[str, object] = {
            "output": {"folder": f"out/{item.number}/output"},
            "time_ms": round(run.cpu_seconds * 1000),
            "wall_time_ms": round(run.wall_seconds * 1000),
            "memory_kb": run.memory_kb,
            "ended": ended,
            "outcome": "finished" if ended == "finished" else "unfinished",
        }
        if entry.manifest is not None:
            outputs |= values(ended, box / OUTBOX, entry.manifest)
    return outputs


def fill_box(item: Item, entry: Entry, own: Compiled, box: Path) -> None:
    """Copy a program into its box before its clock starts. A native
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


def execute(
    entry: Entry, program: Compiled, output: Path, scratch: Path, data: Path
) -> Run:
    """Run the program of the one-program form in box `BOX` and return what
    it did. Standard output is a pipe exec reads up to `OUTPUT_LIMIT` and
    one byte more, then closes, so output costs the box no memory and a run
    printing on past the limit dies of `SIGPIPE`.
    """
    meta = scratch / "meta"
    errors = scratch / "errors"
    meta.unlink(missing_ok=True)
    more = [
        data_binding(data),
        *environment_binding(program),
        "--special-files",
    ]
    command = isolate_command(
        BOX,
        meta,
        entry,
        more,
        program.command(entry),
        recipe(program.language),
    )
    with errors.open("wb") as stderr, output.open("wb") as stdout:
        try:
            keeper = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
        except OSError as error:
            raise PrimitiveError(
                f"isolate could not be started: {error.strerror}"
            ) from None
        with keeper:
            assert keeper.stdout is not None
            printed = pump(keeper.stdout.fileno(), stdout, OUTPUT_LIMIT)
            keeper.stdout.close()
            code = keeper.wait()
    found = read_meta(meta)
    status = found.get("status", "")
    check_isolate(code, found, errors, "the program")
    return Run(
        status=status,
        returncode=exit_code(found, 0 if status == "" else -9),
        cpu_seconds=float(found.get("time", "0")),
        memory_kb=int(found.get("cg-mem", "0")),
        over_output=printed > OUTPUT_LIMIT,
        out_of_memory=found.get("cg-oom-killed") == "1",
        wall_seconds=float(found.get("time-wall", "0")),
    )


def pump(source: int, target: BinaryIO, limit: int) -> int:
    """Copy what `source` gives into `target`, up to `limit` bytes, and
    return how many bytes it gave, reading at most one past `limit`: a
    reader that went on would let a run print without end."""
    given = 0
    while given <= limit:
        chunk = os.read(source, min(1 << 16, limit + 1 - given))
        if not chunk:
            break
        target.write(chunk[: max(0, limit - given)])
        given += len(chunk)
    return given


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
PIPE_MODE = 0o240
INTERRUPTED = "Interrupted"
WALL_CLOCK_MESSAGE = "Time limit exceeded (wall clock)"


@dataclass
class Running:
    """One program while the item runs. `seen` says the box's cgroup has
    been seen holding a process, `ended_at` is in milliseconds from just
    before the first program started, and `run` is set once its isolate
    has exited.
    """

    entry: Entry
    number: int
    out_of_memory: int | None
    box: Path
    output: Path
    meta: Path
    errors: Path
    ends: list[int] = field(default_factory=list)
    keeper: subprocess.Popen[bytes] | None = None
    keeper_fd: int | None = None
    events_fd: int | None = None
    reader: threading.Thread | None = None
    printed: list[int] = field(default_factory=lambda: [0])
    seen: bool = False
    ended_at: int | None = None
    stopped_by: str | None = None
    run: Run | None = None


def run_programs(
    root: Path,
    item: Item,
    compiled: dict[Source, Compiled],
    scratch: Path,
    data: Path,
    users: range,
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
                fresh_box(
                    number, box_size_kb(entry, own.box_kb(), recipe(own.language))
                )
            )
            each = Running(
                entry=entry,
                number=number,
                out_of_memory=recipe(own.language).out_of_memory,
                box=box,
                output=out / entry.name,
                meta=scratch / f"meta-{number}",
                errors=scratch / f"errors-{number}",
            )
            fill_box(item, entry, own, box)
            programs.append(own)
            stage_data(data / entry.name, entry.data)
            each.output.mkdir()
            (box / "run").mkdir(mode=0o755)
            (box / OUTBOX).mkdir()
            for name in BOX_FOLDERS:
                (box / name).mkdir()
                (box / name).chmod(0o1777)
            each.events_fd = os.open(
                BOX_CGROUPS / f"box-{number}" / "cgroup.events", os.O_RDONLY
            )
            stack.callback(os.close, each.events_fd)
            populated(each.events_fd)
            each.meta.unlink(missing_ok=True)
            running.append(each)
        stack.callback(shutil.rmtree, pipes, True)
        make_links(item, running, pipes, users, stack)
        started = time.monotonic()
        for each, program in zip(running, programs, strict=True):
            each.keeper = start(each, program, pipes, data, stack)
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
    outputs["outcome"] = "finished"
    return outputs


def make_links(
    item: Item,
    running: list[Running],
    pipes: Path,
    users: range,
    stack: contextlib.ExitStack,
) -> None:
    """Make each link before any box starts, an anonymous pipe each, and
    give each program its ends.

    A link `a -> b` is a pipe whose ends `a` and `b` inherit, each under the
    number exec holds it by, reached through `to_b` and `from_a` links to
    `/proc/self/fd`. A pipe opened again by its path never waits for the
    other end, there or gone, and reads what is left in it. The pipe is
    owned by the writing program's box user and in the reading program's
    group (`PIPE_MODE`), so neither box can open it the other way.

    exec keeps every end as the program's stand-in, until it has seen the
    program end. The program at the other end then sees no end of input
    or `SIGPIPE` before exec has read how this one ended and stopped it
    where that stops the others, so a judge stopped for the entrant's limit
    is stopped before it can read the entrant gone and judge that.
    """
    by_name = {each.entry.name: each for each in running}
    for each in running:
        (pipes / each.entry.name).mkdir(mode=0o755, parents=True)
    for link in item.links:
        writer, reader = by_name[link.writer], by_name[link.reader]
        reading, writing = os.pipe()
        stack.callback(close_quietly, reading)
        stack.callback(close_quietly, writing)
        os.fchown(writing, users[writer.number], users[reader.number])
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
    stack: contextlib.ExitStack,
) -> subprocess.Popen[bytes]:
    """Start one program in its box and return the isolate that keeps it.

    The folder of pipe links is in the container's `/tmp`, which a step may
    mount `noexec`, as Docker mounts a tmpfs; in a user namespace that flag
    cannot be taken away, so the folder is bound `noexec` too, or isolate
    could not bind it.
    """
    entry = each.entry
    bound = f"--dir={PIPES.lstrip('/')}={pipes / entry.name}:noexec"
    command = isolate_command(
        each.number,
        each.meta,
        entry,
        [
            bound,
            data_binding(data / entry.name),
            *environment_binding(program),
            "--special-files",
            "--inherit-fds",
        ],
        program.command(entry),
        recipe(program.language),
    )
    try:
        with each.errors.open("wb") as stderr:
            keeper = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr,
                pass_fds=each.ends,
            )
    except OSError as error:
        raise PrimitiveError(
            f"isolate could not be started: {error.strerror}"
        ) from None
    stack.callback(stop_quietly, keeper)
    assert keeper.stdout is not None
    each.reader = threading.Thread(
        target=keep,
        args=(keeper.stdout, each.output / STDOUT, OUTPUT_LIMIT, each.printed),
        daemon=True,
    )
    each.reader.start()
    return keeper


def keep(source: IO[bytes], target: Path, limit: int, printed: list[int]) -> None:
    with source, target.open("wb") as stream:
        printed[0] = pump(source.fileno(), stream, limit)


def stop_quietly(keeper: subprocess.Popen[bytes]) -> None:
    """Kill an isolate still running while an error ends the batch; the
    box's clean-up kills what it kept."""
    if keeper.poll() is None:
        keeper.kill()
        keeper.wait()


def watch(running: list[Running], started: float) -> None:
    """Wait for every program to end.

    Each program's ending time is when its box's cgroup empties after it
    was seen holding a process, or failing that when its isolate exits.
    Each wake gets a time at least 1 ms after the one before, so a program
    that ended because another's end was let go, which is always at a later
    wake, is always later, though both fell in one millisecond. Each
    `cgroup.events` was read once as it was opened, so it wakes a poll only
    on a change. A stopper's stand-ins are held until every program has
    ended, so none it stopped sees it gone first.
    """
    poller = select.poll()
    owners: dict[int, Running] = {}
    for each in running:
        assert each.keeper is not None
        each.keeper_fd = os.pidfd_open(each.keeper.pid)
        assert each.events_fd is not None
        poller.register(each.keeper_fd, select.POLLIN)
        poller.register(each.events_fd, select.POLLPRI)
        owners[each.keeper_fd] = owners[each.events_fd] = each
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
            each = owner
            if descriptor == each.events_fd:
                note_change(each, descriptor, now)
                continue
            reap(each)
            for done in (each.keeper_fd, each.events_fd):
                assert done is not None
                poller.unregister(done)
                del owners[done]
            os.close(descriptor)
            if each.ended_at is None:
                each.ended_at = now
            stopper = let_go(each, running, stopper, held)
    for stand_in in held:
        close_quietly(stand_in)


def note_change(each: Running, events: int, now: int) -> None:
    if populated(events):
        each.seen = True
    elif each.seen and each.ended_at is None:
        each.ended_at = now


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


def populated(descriptor: int) -> bool:
    """Whether a box's cgroup holds a process. Reading `cgroup.events` again
    also readies it to wake the next poll."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    lines = os.read(descriptor, 4096).decode().splitlines()
    return "populated 1" in lines


def stops(each: Running) -> bool:
    assert each.run is not None
    if each.run.interrupted:
        return False
    over = judge(each.run, each.out_of_memory) in OVER_LIMIT
    return over or each.entry.stops_others


def stop_others(each: Running, running: list[Running]) -> str:
    """Stop every program still running by asking its isolate, which stops
    the box and says so in its meta file."""
    for other in running:
        if other.run is None and other.keeper is not None:
            other.stopped_by = each.entry.name
            other.keeper.send_signal(signal.SIGTERM)
    return each.entry.name


def reap(each: Running) -> None:
    """Read what one program did once its isolate has exited, its box still
    there, and copy its outbox out."""
    assert each.keeper is not None
    code = each.keeper.wait()
    assert each.reader is not None
    each.reader.join()
    run = finish(each, code)
    fits = not run.over_output and copy_outbox(
        each.box / OUTBOX, each.output, OUTPUT_LIMIT - each.printed[0], OUTBOX_FILES
    )
    each.run = replace(
        run, no_inodes=os.statvfs(each.box).f_ffree == 0, over_output=not fits
    )
    if not each.run.interrupted:
        each.stopped_by = WALL_CLOCK if each.run.wall_clock else None


def finish(each: Running, code: int) -> Run:
    """What a program did, from its isolate's exit `code` and meta file. An
    isolate stopped before it could take a stop as one, which kills it
    before its box is made, is a program stopped before it ran.
    """
    found = read_meta(each.meta)
    status = found.get("status", "")
    asked = each.stopped_by is not None
    if asked and code == -signal.SIGTERM and not found:
        return Run("SG", -signal.SIGKILL, 0.0, 0, interrupted=True)
    check_isolate(code, found, each.errors, f"the program {each.entry.name}")
    interrupted = asked and found.get("message") == INTERRUPTED
    if interrupted:
        returncode = -signal.SIGKILL
    else:
        returncode = exit_code(found, 0 if status == "" else -9)
    return Run(
        status=status,
        returncode=returncode,
        cpu_seconds=float(found.get("time", "0")),
        memory_kb=int(found.get("cg-mem", "0")),
        over_output=each.printed[0] > OUTPUT_LIMIT,
        out_of_memory=found.get("cg-oom-killed") == "1",
        interrupted=interrupted,
        wall_clock=status == "TO" and found.get("message") == WALL_CLOCK_MESSAGE,
        wall_seconds=float(found.get("time-wall", "0")),
    )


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
        written = values(ended, each.box / OUTBOX, entry.manifest, stopper)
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


def environment_binding(program: Compiled) -> list[str]:
    if not program.uses_folder:
        return []
    return [f"--dir=env={program.toolchain.folder()}"]
