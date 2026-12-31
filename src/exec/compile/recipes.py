"""Every language exec compiles and runs, one recipe each, in `RECIPES`, the
one place a language is written: its name, its toolchain and what a task may
ask of it, its sources, the compile, the program's format, the run command,
and the environment and box limits of both. `scripts/write_languages.py`
copies what the backend reads of each into `primitive.yaml`."""

import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from exec.compile import dotnet, java, native, node, notebook, python
from exec.compile.environment import JAVA_LIBRARIES, Lock, tool
from exec.compile.shared import (
    CompileError,
    Sources,
    argument,
    code_only,
    copy_plain,
    write_folder,
)
from exec.shared import PrimitiveError, no_room

PROCESSES = 128
"""A box user's processes and threads, compile or run, which isolate counts
together: twice the most measured, and at least 128. Each recipe bounds the
threads of a runtime that grows them with the CPUs it sees."""
OUT = "/box/out"
"""Where a compiler writes, in the compile box's tmpfs."""
PROGRAM = "/box/program"
NODE_MODULES = "/env/lib/node_modules"
KOTLIN_LIBRARY = "/env/libexec/kotlin/lib/kotlin-stdlib.jar"
"""Kotlin's standard library, as the locked compiler ships it."""
THREADS = {
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "KMP_AFFINITY": "disabled",
}
"""One BLAS thread, where it would start one for each CPU the box sees. LLVM's
OpenMP, which PyTorch brings, ties its threads to no CPU: to do so it reads the
CPUs from `/sys`, which a box does not have, and aborts."""
JAVA = {"JAVA_HOME": "/env/lib/jvm"}
"""What conda's activation of the locked JDK would set."""
JVM_HEADROOM_KB = 40 * 1024
NODE_OUTPUT = "/usr/local/lib/unicon-node-output.js"
"""`src/node-output.js` in the image, which every box sees."""
NODE_HEADROOM_KB = 64 * 1024
"""The memory a box gets beside the run's limit, for a runtime whose own
start takes it."""
DOTNET = {
    "DOTNET_ROOT": "/env/lib/dotnet",
    "PATH": "/env/lib/dotnet:/env/bin:/usr/local/bin:/usr/bin:/bin",
    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
    "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
    "DOTNET_NOLOGO": "1",
    "HOME": "/tmp",
}
"""What conda's activation of the locked dotnet would set, with every
first-run and telemetry step off and a writable home in the box's `/tmp`,
or dotnet looks for the network."""


@dataclass(frozen=True)
class Compile:
    """A compile as a recipe sees it: `copy` is exec's copy of the sources,
    `out` the compile box's `OUT` as exec reaches it."""

    sources: Sources
    copy: Path
    out: Path
    folder: Path
    lock: Lock
    memory_mb: int


@dataclass(frozen=True)
class Launch:
    """A run's program as its recipe starts it: `folder` is None where the
    run needs no toolchain, `start` is read from the program
    (`Format.start`)."""

    folder: Path | None
    start: str | None
    memory_mb: int


@dataclass(frozen=True)
class Format:
    """A format a program is in: `start` reads the file or class the run
    starts from, and `unpacked` means a box holds it as a folder at
    `PROGRAM` rather than as the one file."""

    start: Callable[[Path], str | None] = lambda _: None
    unpacked: bool = False
    executable: bool = False


@dataclass(frozen=True)
class Recipe:
    """One language. `holds_main` tells the file that starts by what it
    holds, None where nothing does, and `starts_unmarked` says a file may
    start without it. Of files it does not tell apart, the one named by
    `start_names` starts. `named` gives a one-file folder the name it is
    compiled under, else a plain name of its first extension; `links` are
    placed beside the program, in exec's copy for the compile and in each
    run's box; `sees` are the image's folders a box shows it beside `/usr`;
    `out_of_memory` is the exit code its runtime ends with when
    the program ran out of its memory.

    `tool` is its toolchain's conda-forge package, or `uses` the language
    whose toolchain it takes; `tool_name` is the tool as people know it, where
    `name` does not already say it; `versions` and `editions` are those a task
    may name, newest first; `companion` is the language whose toolchain it
    needs beside its own; `packages` is where a task's packages for it come
    from, none when it takes none. `memory_mb` is its compile box's limit: the
    most of its compile and of its environment's install into an empty cache,
    each twice what it was measured to take, rounded up to 64 MB and at least
    128 MB."""

    name: str
    extensions: tuple[str, ...]
    command: Callable[[Compile], list[str] | None]
    program: Callable[[Compile, Path], None]
    format: Format
    run: Callable[[Launch], list[str]]
    memory_mb: int = field(kw_only=True)
    tool: str | None = None
    uses: str | None = None
    tool_name: str | None = None
    versions: tuple[str, ...] = ()
    editions: tuple[str, ...] = ()
    companion: str | None = None
    packages: Literal["pypi", "r", "maven", "npm"] | None = None
    holds_main: Callable[[str], bool] | None = None
    mains: tuple[str, str] = ("", "")
    starts_unmarked: bool = False
    start_names: tuple[str, ...] = ("main",)
    named: Callable[[Path], tuple[str, str | None]] | None = None
    main_class: Callable[[str, str], str | None] | None = None
    alone: bool = False
    prepared: Callable[[Sources, Path], Sources] | None = None
    made: tuple[str, ...] = ()
    compile_env: Mapping[str, str] = field(default_factory=dict)
    links: Mapping[str, str] = field(default_factory=dict)
    run_env: Mapping[str, str] = field(default_factory=dict)
    headroom_kb: int = 0
    processes: int = PROCESSES
    sees: tuple[str, ...] = ()
    out_of_memory: int | None = None
    uses_folder: Callable[[Lock], bool] = lambda _: True
    """Whether a run needs the toolchain at `/env`: not a program linked
    whole, which a compile the cache held then never assembles."""

    @property
    def many(self) -> str:
        """How the log names several of the language's sources."""
        return "notebooks" if self.uses else f"{self.name} files"

    @property
    def needs_mark(self) -> bool:
        """Whether only a file that `holds_main` finds may start."""
        return self.holds_main is not None and not self.starts_unmarked

    @property
    def start_file(self) -> str:
        """What the log says to name the file that starts, in capitals where
        a class gives its file its name."""
        return ("Main" if self.main_class else "main") + self.extensions[0]


def folder_start(path: Path) -> str:
    """A folder program is a zip archive whose comment names the file the
    run starts from."""
    with zipfile.ZipFile(path) as archive:
        return archive.comment.decode("utf-8", "replace")


NATIVE = Format(executable=True)
JAR = Format(java.jar_main_class)
FOLDER = Format(folder_start, unpacked=True)


def copied_folder(c: Compile, target: Path) -> None:
    write_folder(
        [(path, c.copy / path) for path in c.sources.files], target, c.sources.entry
    )


def taken(c: Compile, target: Path, name: str = "program") -> None:
    try:
        copy_plain(c.out / name, target)
    except (OSError, ValueError) as error:
        if isinstance(error, OSError) and (full := no_room(error)):
            raise full from error
        raise CompileError("the compiler wrote no program") from None


def nothing(_: Compile) -> None:
    return None


def every_source(tool_name: str, *options: str) -> Callable[[Compile], list[str]]:
    """For a checker that takes one file: run it over each source in turn,
    stopping at the first that fails."""

    def command(c: Compile) -> list[str]:
        loop = f'for f; do {tool_name} {" ".join(options)} "$f" || exit; done'
        return ["/bin/sh", "-c", loop, "sh", *map(argument, c.sources.sources)]

    return command


def packages(lock: Lock) -> bool:
    """Whether the lock lists conda packages of the task's own, which a C or
    C++ program links."""
    return bool(lock.packages)


def native_run(_: Launch) -> list[str]:
    return [PROGRAM]


def jvm_run(launch: Launch, *libraries: str) -> list[str]:
    """Runs the manifest's main class with `-cp`: `-jar` would take the
    manifest's class path alone."""
    assert launch.folder is not None and launch.start is not None
    path = ":".join([PROGRAM, f"{JAVA_LIBRARIES}/*", *libraries])
    return [
        tool(launch.folder, "java"),
        f"-Xmx{max(16, launch.memory_mb)}m",
        "-Xss64m",
        "-XX:+UseSerialGC",
        # New objects get a sixth of the heap, not the JVM's third, so a
        # program can hold most of its memory limit.
        "-XX:NewRatio=5",
        "-XX:-UsePerfData",
        "-XX:+ExitOnOutOfMemoryError",
        java.JVM_THREADS,
        "-Djava.io.tmpdir=.",
        "-cp",
        path,
        launch.start,
    ]


def unpacked_run(name: str, *options: str) -> Callable[[Launch], list[str]]:
    def run(launch: Launch) -> list[str]:
        assert launch.folder is not None and launch.start is not None
        return [tool(launch.folder, name), *options, f"{PROGRAM}/{launch.start}"]

    return run


python_run = unpacked_run("python3", "-s", "-E", "-B")
"""`-I` would keep the entry's own folder off the import path too."""


def node_run(launch: Launch) -> list[str]:
    # V8 collects old garbage only as its heap nears its own limit. With
    # that limit past the box's, a loop dropping 8 MB arrays beside live
    # data of half the memory limit was killed by the box as memory_limit
    # at 128, 256 and 512 MB; with the heap at the limit it ran to the end,
    # its peak within the box's headroom for Node.
    heap = f"--max-old-space-size={max(16, launch.memory_mb)}"
    return unpacked_run("node", heap, f"--require={NODE_OUTPUT}")(launch)


def dotnet_run(launch: Launch) -> list[str]:
    assert launch.folder is not None and launch.start is not None
    return [dotnet.host(launch.folder), f"{PROGRAM}/{launch.start}"]


def held_jar(c: Compile, target: Path) -> None:
    """Take the jar kotlinc wrote, adding a manifest naming the entry's
    class."""
    taken(c, target, "main.jar")
    try:
        java.kotlin_packed(target, c.sources)
    except (CompileError, zipfile.BadZipFile, OSError) as error:
        target.unlink(missing_ok=True)
        if isinstance(error, CompileError):
            raise
        if isinstance(error, OSError) and (full := no_room(error)):
            raise full from error
        raise CompileError("the compiler wrote no program") from None


def checked_main(java_text: str) -> bool:
    return java.java_holds_main(code_only(java_text, "java"))


RECIPES: dict[str, Recipe] = {
    "c": Recipe(
        "C",
        (".c",),
        lambda c: native.command(c.sources, "c", f"{OUT}/program", c.folder, c.lock),
        taken,
        NATIVE,
        native_run,
        tool="gcc",
        tool_name="gcc",
        versions=("16",),
        memory_mb=192,
        holds_main=lambda text: native.c_holds_main(code_only(text, "c")),
        mains=("defines main", "define main"),
        alone=True,
        uses_folder=packages,
    ),
    "cpp": Recipe(
        "C++",
        (".cpp", ".cc", ".cxx"),
        lambda c: native.command(c.sources, "cpp", f"{OUT}/program", c.folder, c.lock),
        taken,
        NATIVE,
        native_run,
        tool="gxx",
        tool_name="gcc",
        versions=("16",),
        memory_mb=704,
        holds_main=lambda text: native.c_holds_main(code_only(text, "c")),
        mains=("defines main", "define main"),
        alone=True,
        uses_folder=packages,
    ),
    "java": Recipe(
        "Java",
        (".java",),
        lambda c: java.command(c.sources, f"{OUT}/classes", c.lock, c.memory_mb),
        lambda c, target: java.packed(c.out, c.sources, target),
        JAR,
        jvm_run,
        tool="openjdk",
        tool_name="OpenJDK",
        versions=("25",),
        packages="maven",
        memory_mb=256,
        holds_main=checked_main,
        mains=("declares static void main", "declare static void main"),
        named=java.single_name,
        main_class=java.entry_class,
        made=("classes",),
        compile_env=JAVA,
        run_env=JAVA,
        headroom_kb=JVM_HEADROOM_KB,
        out_of_memory=java.OUT_OF_MEMORY,
    ),
    "kotlin": Recipe(
        "Kotlin",
        (".kt",),
        lambda c: java.kotlin_command(
            c.sources, f"{OUT}/main.jar", c.lock, c.memory_mb
        ),
        held_jar,
        JAR,
        lambda launch: jvm_run(launch, KOTLIN_LIBRARY),
        tool="kotlin",
        versions=("2.4",),
        companion="java",  # a JVM runs what it compiles
        packages="maven",
        memory_mb=1600,
        holds_main=lambda text: java.kotlin_holds_main(code_only(text, "java")),
        mains=("declares fun main", "declare fun main"),
        main_class=java.kotlin_class,
        compile_env={**JAVA, "CONDA_PREFIX": "/env"},
        run_env=JAVA,
        headroom_kb=JVM_HEADROOM_KB,
        out_of_memory=java.OUT_OF_MEMORY,
    ),
    "python": Recipe(
        "Python",
        (".py",),
        lambda c: python.command(c.sources, "python3"),
        copied_folder,
        FOLDER,
        python_run,
        tool="python",
        versions=("3.15",),
        packages="pypi",
        memory_mb=128,
        holds_main=lambda text: python.PYTHON_MAIN.search(text) is not None,
        mains=('checks __name__ == "__main__"', 'check __name__ == "__main__"'),
        starts_unmarked=True,
        run_env=THREADS,
    ),
    "ipynb": Recipe(
        "Jupyter notebook",
        (".ipynb",),
        lambda c: python.command(c.sources, "python3"),
        copied_folder,
        FOLDER,
        python_run,
        uses="python",
        memory_mb=128,
        prepared=notebook.joined,
        run_env=THREADS,
    ),
    "javascript": Recipe(
        "JavaScript",
        (".js", ".mjs", ".cjs"),
        every_source("node", "--check"),
        copied_folder,
        FOLDER,
        node_run,
        tool="nodejs",
        tool_name="Node.js",
        versions=("26", "24"),  # its LTS beside its current release
        packages="npm",
        start_names=("main", "index"),
        memory_mb=128,
        links={"node_modules": NODE_MODULES},
        headroom_kb=NODE_HEADROOM_KB,
        out_of_memory=node.OUT_OF_MEMORY,
    ),
    "typescript": Recipe(
        "TypeScript",
        (".ts", ".mts", ".cts"),
        lambda c: node.tsc_command(c.sources, f"{OUT}/{node.EMITTED}", c.lock),
        lambda c, target: node.emitted(c.out, c.copy, c.sources, target),
        FOLDER,
        node_run,
        tool="typescript",
        versions=("6.0",),
        companion="javascript",  # Node runs what it compiles
        packages="npm",
        start_names=("main", "index"),
        memory_mb=704,
        compile_env={"CONDA_PREFIX": "/env"},
        links={"node_modules": NODE_MODULES},
        headroom_kb=NODE_HEADROOM_KB,
        out_of_memory=node.OUT_OF_MEMORY,
    ),
    "csharp": Recipe(
        "C#",
        (".cs",),
        lambda c: dotnet.csc_command(c.sources, f"{OUT}/{dotnet.ASSEMBLY}", c.folder),
        lambda c, target: dotnet.packed(c.out, c.folder, target),
        FOLDER,
        dotnet_run,
        tool="dotnet",
        tool_name=".NET",
        versions=("10.0",),
        memory_mb=128,
        holds_main=lambda text: dotnet.holds_main(code_only(text, "java")),
        mains=("declares static Main", "declare static Main"),
        starts_unmarked=True,  # by its top-level statements
        main_class=lambda text, _: dotnet.main_type(code_only(text, "java")),
        compile_env=DOTNET,
        run_env=DOTNET,
        headroom_kb=32 * 1024,
    ),
    "rust": Recipe(
        "Rust",
        (".rs",),
        lambda c: native.rust_command(c.sources, f"{OUT}/program", c.folder, c.lock),
        taken,
        NATIVE,
        native_run,
        tool="rust",
        versions=("1.99",),
        editions=("2024", "2021", "2018", "2015"),
        companion="c",  # gcc links it, since the image has no linker
        memory_mb=256,
        holds_main=lambda text: native.rust_holds_main(code_only(text, "c")),
        mains=("defines fn main", "define fn main"),
    ),
    "r": Recipe(
        "R",
        (".R", ".r"),
        nothing,
        copied_folder,
        FOLDER,
        unpacked_run("Rscript"),
        tool="r-base",
        # R packages such as `r-testthat` may not be built for the newest R yet.
        versions=("4.6", "4.5"),
        packages="r",
        memory_mb=512,
        run_env=THREADS,
        headroom_kb=72 * 1024,
        sees=("/etc/alternatives",),
    ),
    "ruby": Recipe(
        "Ruby",
        (".rb",),
        every_source("ruby", "-c"),
        copied_folder,
        FOLDER,
        unpacked_run("ruby"),
        tool="ruby",
        versions=("4.0",),
        memory_mb=128,
        headroom_kb=16 * 1024,
    ),
}
LANGUAGES = tuple(RECIPES)


def recipe(language: str) -> Recipe:
    return RECIPES[language]


def build_memory_kb(language: str) -> int:
    return RECIPES[language].memory_mb * 1024


def start_of(language: str, program: Path) -> str | None:
    return RECIPES[language].format.start(program)


def unpack(program: Path, folder: Path, links: Mapping[str, str]) -> None:
    """Unpack the folder program into `folder`, readable by the run."""
    folder.mkdir(mode=0o755)
    with zipfile.ZipFile(program) as archive:
        for member in archive.infolist():
            path = PurePosixPath(member.filename)
            if path.is_absolute() or ".." in path.parts or member.is_dir():
                raise PrimitiveError("the folder program holds an unsafe path")
            target = folder.joinpath(*path.parts)
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("xb") as copy:
                while chunk := source.read(1 << 20):
                    copy.write(chunk)
            target.chmod(0o644)
    for name, pointed in links.items():
        (folder / name).symlink_to(pointed)


def unpacked_kb(program: Path) -> int:
    """What the folder program takes in a box's tmpfs once unpacked: each
    file to whole 4 KB pages, and a page for each folder."""
    with zipfile.ZipFile(program) as archive:
        members = archive.infolist()
    folders = {PurePosixPath(member.filename).parent for member in members}
    pages = sum(-(-member.file_size // 4096) for member in members) + len(folders)
    return 4 * pages
