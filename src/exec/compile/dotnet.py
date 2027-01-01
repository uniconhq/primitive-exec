"""C#: whether a source declares `Main`, the compiler's command line, and
the folder program of the assembly it writes."""

import json
from pathlib import Path

from exec.compile.mains import CSHARP, declared, outermost
from exec.compile.shared import (
    CompileError,
    Sources,
    argument,
    plain_files,
    write_folder,
)
from exec.shared import PrimitiveError

ASSEMBLY = "main.dll"
CONFIG = "main.runtimeconfig.json"
"""What `dotnet main.dll` reads the runtime to start from."""
FRAMEWORK = "Microsoft.NETCore.App"


def main_type(text: str) -> str | None:
    """The type whose `static Main` the program starts at, named as `-main:`
    takes it."""
    source = declared(text, CSHARP)
    within = outermost([main for main in source.mains if main.words])
    return source.named(within.path(".")) if within else None


def holds_main(text: str) -> bool:
    return any(main.words for main in declared(text, CSHARP).mains)


def dotnet_folder(folder: Path) -> Path:
    return folder / "lib" / "dotnet"


def host(folder: Path) -> str:
    """The locked dotnet's own `dotnet`: conda puts none in `bin/`."""
    found = dotnet_folder(folder) / "dotnet"
    if found.is_symlink() or not found.is_file():
        raise PrimitiveError("the locked environment has no tool dotnet")
    return env_path(folder, found)


def env_path(folder: Path, path: Path) -> str:
    return "/env/" + path.relative_to(folder).as_posix()


def csc_command(sources: Sources, out: str, folder: Path) -> list[str]:
    """The command line that runs the locked SDK's compiler, `csc.dll`,
    directly: `dotnet build` cannot run in a box, which refuses `flock`."""
    root = dotnet_folder(folder)
    compilers = sorted(root.glob("sdk/*/Roslyn/bincore/csc.dll"))
    references = sorted(root.glob(f"packs/{FRAMEWORK}.Ref/*/ref/net*/*.dll"))
    if len(compilers) != 1 or not references:
        raise PrimitiveError(
            "the locked dotnet has no one C# compiler and its references"
        )
    return [
        host(folder),
        "exec",
        env_path(folder, compilers[0]),
        "-nologo",
        "-noconfig",
        "-optimize+",
        "-target:exe",
        f"-out:{out}",
        *([f"-main:{sources.main_class}"] if sources.main_class else []),
        *(f"-r:{env_path(folder, each)}" for each in references),
        *map(argument, sources.sources),
    ]


def runtime_config(folder: Path) -> bytes:
    root = dotnet_folder(folder)
    runtimes = sorted(path.name for path in (root / "shared" / FRAMEWORK).iterdir())
    frameworks = sorted(
        {path.name for path in root.glob(f"packs/{FRAMEWORK}.Ref/*/ref/net*")}
    )
    if len(runtimes) != 1 or len(frameworks) != 1:
        raise PrimitiveError("the locked dotnet has no one runtime")
    options = {
        "tfm": frameworks[0],
        "framework": {"name": FRAMEWORK, "version": runtimes[0]},
    }
    return json.dumps({"runtimeOptions": options}, indent=2).encode()


def packed(out: Path, folder: Path, target: Path) -> None:
    """The folder program of a C# compile: the assembly and its runtime
    configuration."""
    files = dict(plain_files(out))
    if ASSEMBLY not in files:
        raise CompileError("the compiler wrote no program")
    config = runtime_config(folder)
    write_folder([(ASSEMBLY, files[ASSEMBLY])], target, ASSEMBLY, {CONFIG: config})
