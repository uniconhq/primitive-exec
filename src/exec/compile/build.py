"""Compiling one source into a program exec runs: looked up in the machine's
cache, and otherwise compiled in an isolate box of its own, then stored.
exec reads back only plain files, never through a link, since the box's
user owns everything in the box while the compiler runs.
"""

import errno
import os
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from exec.box import (
    Box,
    Command,
    Limits,
    Shown,
    fresh_box,
    held_memory_kb,
    room_kb,
)
from exec.compile import cache
from exec.compile.apart import ChildError, OutOfTimeError, apart
from exec.compile.environment import Toolchain, tool
from exec.compile.recipes import Compile, Recipe, build_memory_kb, recipe
from exec.compile.shared import (
    BINARY_LIMIT,
    LOG_LIMIT,
    TOO_LARGE,
    CompileError,
    Sources,
    plain_folder,
)
from exec.compile.source_folder import prepare
from exec.shared import RUN_PATH, PrimitiveError, no_room

COMPILE_BOX = 0
COMPILE_SECONDS = 30
PREPARE_SECONDS = 10
"""How long reading and copying the source folder may take, before any
compiler runs. It is linear in the size of the folder, so this is a backstop:
one that still takes that long is a compile error, never a step killed at its
time limit."""
COMPILE_BOX_KB = 2 * BINARY_LIMIT // 1024
"""The compile box's tmpfs: the program at its cap, and as much again for
the compiler's own files, its objects and Java's classes."""
SOURCE = "/source"


@dataclass(frozen=True)
class Tool:
    """The result of running one compiler. The exit code is None when the
    compiler was stopped for a limit.
    """

    returncode: int | None
    log: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True)
class Built:
    """A compile. `lasting` is false for a compile stopped at a limit, which
    a busy machine can reach where another would not, so it is not cached."""

    log: str
    program: Path | None
    lasting: bool = True

    @property
    def outcome(self) -> str:
        return "finished" if self.program is not None else "compile_error"


def check_room(memory_kb: int, compile_kb: int) -> None:
    """Refuse the batch, before anything compiles, when the step's memory
    holds no compile box of `compile_kb` beside `room_kb`."""
    held_kb = held_memory_kb(memory_kb)
    if compile_kb + room_kb() > held_kb:
        raise PrimitiveError(
            f"compiling needs {compile_kb // 1024} MB for its box, and "
            f"the step's {held_kb // 1024} MB leaves "
            f"{max(0, held_kb - room_kb()) // 1024} MB for it"
        )


def build(
    program: tuple[Path, ...],
    language: str,
    entry: str | None,
    work: Path,
    *,
    toolchain: Toolchain,
) -> Built:
    """Compile `program`, its items' files and folders put in one folder,
    into `work/program`. The program is read in a child process held to the
    compile box's memory, which the step has room for: a file of the
    contestant's may take many times its size to read."""
    work.mkdir()
    copy, made = work / "source", work / "program"
    memory_kb = build_memory_kb(language)
    try:
        sources = apart(
            lambda: prepare(program, copy, language, entry), memory_kb, PREPARE_SECONDS
        )
    except CompileError as error:
        return Built(f"{error}\n", None)
    except OutOfTimeError:
        return Built(
            f"reading the source folder took longer than {PREPARE_SECONDS} seconds"
            " and was stopped\n",
            None,
        )
    except MemoryError, ChildError:
        return Built(
            f"reading the program took more than {memory_kb // 1024} MB of memory"
            " and was stopped\n",
            None,
        )
    key = cache.key(
        cache.toolchain(),
        language,
        sources,
        copy,
        toolchain.fingerprint,
        toolchain.lock.packages,
        toolchain.lock.edition,
    )
    found = cache.stored_program(key, made)
    if found is not None:
        print(f"exec: took the compiled program {key} from the cache", file=sys.stderr)
        return Built(found.log, made if found.outcome == "finished" else None)
    built = compile_sources(sources, copy, language, work, toolchain)
    if built.lasting:
        cache.store_program(key, built.outcome, built.log, built.program)
    return built


def compile_sources(
    sources: Sources,
    copy: Path,
    language: str,
    work: Path,
    toolchain: Toolchain,
) -> Built:
    """Compile the prepared copy at `copy` in a fresh compile box."""
    started = time.monotonic()
    program = work / "program"
    own = recipe(language)
    memory_kb = build_memory_kb(language)
    environment = toolchain.folder()
    for name, pointed in own.links.items():
        (copy / name).symlink_to(pointed)
    with fresh_box(COMPILE_BOX, COMPILE_BOX_KB) as box:
        for name in ("out", *(f"out/{each}" for each in own.made)):
            (box.folder / name).mkdir()
            (box.folder / name).chmod(0o1777)
        this = Compile(
            sources,
            copy,
            box.folder / "out",
            environment,
            toolchain.lock,
            memory_kb // 1024,
        )
        command = own.command(this)
        result = Tool(0, "")
        if command is not None:
            compiler = installed(command[0], environment)
            print(f"exec: compiler {compiler}; network off", file=sys.stderr)
            result = run_tool(
                box, [compiler, *command[1:]], copy, environment, own, memory_kb
            )
        if result.ok:
            result = take_program(result, own, this, program)
    print(
        f"exec: compiled the {language} source in {time.monotonic() - started:.1f} s",
        file=sys.stderr,
    )
    if not result.ok:
        program.unlink(missing_ok=True)
        return Built(result.log, None, lasting=result.returncode is not None)
    return Built(result.log, program)


def installed(name: str, environment: Path) -> str:
    """A command the recipe gave by its full path, as a shell, is the
    image's own, or already found."""
    return name if name.startswith("/") else tool(environment, Path(name).name)


def take_program(tool: Tool, own: Recipe, this: Compile, program: Path) -> Tool:
    """Make the program from what the compiler wrote, by the recipe. A
    program exec fails to write is one over the limit, since the folder is
    the contestant's; a full disk is the step's error."""
    if not plain_folder(this.out):
        return Tool(1, tool.log + "the compiler's folder is not a folder\n")
    try:
        own.program(this, program)
    except CompileError as error:
        program.unlink(missing_ok=True)
        return Tool(1, f"{tool.log}{error}\n")
    except OSError as error:
        if full := no_room(error):
            raise full from error
        return Tool(1, tool.log + TOO_LARGE)
    if program.stat().st_size > BINARY_LIMIT:
        return Tool(1, tool.log + TOO_LARGE)
    return tool


def run_tool(
    box: Box,
    run: list[str],
    copy: Path,
    environment: Path,
    own: Recipe,
    memory_kb: int,
) -> Tool:
    """Run a compiler in the compile box. Its log is kept up to `LOG_LIMIT`
    bytes; the rest is read and counted, so the compiler never waits on a
    full pipe. No text the backend keeps may hold a NUL, which a compiler
    quoting the source may print.
    """
    env = {"PATH": RUN_PATH, "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    command = Command(
        run=run,
        env={**env, **own.compile_env},
        limits=Limits(
            cpu=COMPILE_SECONDS,
            wall=COMPILE_SECONDS,
            memory_kb=memory_kb,
            processes=own.processes,
            file_kb=BINARY_LIMIT // 1024,
        ),
        start_in=SOURCE,
        shown=(
            Shown("/env", environment, runs=True),
            *(Shown(each, Path(each), runs=True) for each in own.sees),
            Shown(SOURCE, copy),
        ),
        one_log=True,
    )
    try:
        compiler = box.start(command, "the compiler")
    except PrimitiveError as error:
        cause = error.__cause__
        if isinstance(cause, OSError) and cause.errno == errno.E2BIG:
            return Tool(1, "the source folder's paths are too long to compile\n")
        raise
    with compiler.stdout as printed:
        kept, dropped = drain(printed.fileno())
    done = compiler.wait()
    log = kept.decode("utf-8", errors="replace").replace(
        "\0", "\N{REPLACEMENT CHARACTER}"
    )
    if dropped:
        log += (
            f"\n[compile log cut at {LOG_LIMIT} bytes; {dropped} more bytes left out]\n"
        )
    if done.over_time is not None:
        log += (
            f"\ncompiling took longer than {COMPILE_SECONDS} seconds and was stopped\n"
        )
        return Tool(None, log)
    if done.out_of_memory:
        log += (
            f"\ncompiling took more than {memory_kb // 1024} MB of memory"
            " and was stopped\n"
        )
        return Tool(None, log)
    if done.returncode == -signal.SIGXFSZ:
        return Tool(None, log + TOO_LARGE)
    if done.returncode < 0:
        return Tool(
            None, log + f"\nthe compiler was killed by signal {-done.returncode}\n"
        )
    return Tool(done.returncode, log)


def drain(source: int) -> tuple[bytes, int]:
    kept = bytearray()
    dropped = 0
    while chunk := os.read(source, 1 << 16):
        room = LOG_LIMIT - len(kept)
        kept += chunk[:room]
        dropped += max(0, len(chunk) - room)
    return bytes(kept), dropped
