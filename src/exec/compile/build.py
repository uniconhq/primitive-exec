"""Compiling one source into a program exec runs: looked up in the machine's
cache, and otherwise compiled in an isolate box of its own, then stored.
exec reads back only plain files, never through a link, since the box's
user owns everything in the box while the compiler runs.
"""

import errno
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from exec.box import (
    BOX_FOLDERS,
    Limits,
    box_command,
    check_isolate,
    exit_code,
    fresh_box,
    held_memory_kb,
    read_meta,
    room_kb,
)
from exec.compile import cache
from exec.compile.environment import BuildError, Toolchain, tool
from exec.compile.prepare import PREPARE_SECONDS, prepare
from exec.compile.recipes import Compile, Recipe, build_memory_kb, recipe
from exec.compile.shared import (
    BINARY_LIMIT,
    LOG_LIMIT,
    TOO_LARGE,
    CompileError,
    Sources,
    plain_folder,
)
from exec.shared import RUN_PATH, PrimitiveError, no_room

COMPILE_BOX = 0
COMPILE_SECONDS = 30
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
    a busy machine can reach where another would not, so it is not cached.
    A build with no program is `ready` when its packages are."""

    log: str
    program: Path | None
    lasting: bool = True
    ready: bool = False

    @property
    def outcome(self) -> str:
        return "finished" if self.program is not None or self.ready else "compile_error"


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
    into `work/program`. A step without the machine's cache compiles every
    time.
    """
    work.mkdir()
    copy, made = work / "source", work / "program"
    try:
        sources = prepare(
            program, copy, language, entry, time.monotonic() + PREPARE_SECONDS
        )
    except CompileError as error:
        return Built(f"{error}\n", None)
    if not cache.in_use():
        return compile_sources(sources, copy, language, work, toolchain)
    key = cache.key(
        cache.toolchain(),
        language,
        sources,
        copy,
        toolchain.fingerprint,
        toolchain.lock.packages,
        toolchain.lock.edition,
    )
    with cache.locked(key):
        found = cache.look_up(key, made)
        if found is not None:
            print(
                f"exec: took the compiled program {key} from the cache", file=sys.stderr
            )
            return Built(found.log, made if found.outcome == "finished" else None)
        built = compile_sources(sources, copy, language, work, toolchain)
        if built.lasting:
            cache.store(key, built.outcome, built.log, built.program)
    return built


def make_ready(toolchain: Toolchain) -> Built:
    """Assemble `toolchain` with no program, as a save does to check that
    its packages build on the machine."""
    try:
        toolchain.folder()
    except BuildError as error:
        return Built(error.log, None)
    return Built("", None, ready=True)


def compile_sources(
    sources: Sources,
    copy: Path,
    language: str,
    work: Path,
    toolchain: Toolchain,
) -> Built:
    """Compile the prepared copy at `copy` in a fresh compile box. A locked
    package that does not build is the step's error, never the program's."""
    started = time.monotonic()
    program = work / "program"
    own = recipe(language)
    memory_kb = build_memory_kb(language)
    environment = toolchain.folder()
    for name, pointed in own.links.items():
        (copy / name).symlink_to(pointed)
    with fresh_box(COMPILE_BOX, COMPILE_BOX_KB) as box:
        for name in (*BOX_FOLDERS, "out", *(f"out/{each}" for each in own.made)):
            (box / name).mkdir()
            (box / name).chmod(0o1777)
        this = Compile(
            sources,
            copy,
            box / "out",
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
                [compiler, *command[1:]], copy, work, environment, own, memory_kb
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
    the entrant's; a full disk is the step's error."""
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
    command: list[str],
    copy: Path,
    work: Path,
    environment: Path,
    own: Recipe,
    memory_kb: int,
) -> Tool:
    """Run a compiler in the compile box. Its log is kept up to `LOG_LIMIT`
    bytes; the rest is read and counted, so the compiler never waits on a
    full pipe.
    """
    meta, errors = work / "meta", work / "errors"
    limits = Limits(COMPILE_SECONDS, COMPILE_SECONDS, memory_kb, own.processes)
    env = {"PATH": RUN_PATH, "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    env |= own.compile_env
    options = [
        f"--dir=env={environment}",
        *own.box,
        f"--dir={SOURCE.lstrip('/')}={copy}:noexec",
        f"--chdir={SOURCE}",
        f"--fsize={BINARY_LIMIT // 1024}",
        "--stderr-to-stdout",
    ]
    isolate = box_command(COMPILE_BOX, meta, limits, env, options, command)
    try:
        with errors.open("wb") as stderr:
            keeper = subprocess.Popen(
                isolate, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr
            )
    except OSError as error:
        if error.errno == errno.E2BIG:
            return Tool(1, "the source folder's paths are too long to compile\n")
        raise PrimitiveError(
            f"isolate could not be started: {error.strerror}"
        ) from None
    with keeper:
        assert keeper.stdout is not None
        kept, dropped = drain(keeper.stdout.fileno())
        keeper.stdout.close()
        code = keeper.wait()
    found = read_meta(meta)
    status = found.get("status", "")
    check_isolate(code, found, errors, "the compiler")
    log = kept.decode("utf-8", errors="replace")
    if dropped:
        log += (
            f"\n[compile log cut at {LOG_LIMIT} bytes; {dropped} more bytes left out]\n"
        )
    returncode = exit_code(found, 0 if status == "" else -signal.SIGKILL)
    if status == "TO":
        log += (
            f"\ncompiling took longer than {COMPILE_SECONDS} seconds and was stopped\n"
        )
        return Tool(None, log)
    if found.get("cg-oom-killed") == "1":
        log += (
            f"\ncompiling took more than {memory_kb // 1024} MB of memory"
            " and was stopped\n"
        )
        return Tool(None, log)
    if returncode == -signal.SIGXFSZ:
        return Tool(None, log + TOO_LARGE)
    if returncode < 0:
        return Tool(None, log + f"\nthe compiler was killed by signal {-returncode}\n")
    return Tool(returncode, log)


def drain(source: int) -> tuple[bytes, int]:
    kept = bytearray()
    dropped = 0
    while chunk := os.read(source, 1 << 16):
        room = LOG_LIMIT - len(kept)
        kept += chunk[:room]
        dropped += max(0, len(chunk) - room)
    return bytes(kept), dropped
