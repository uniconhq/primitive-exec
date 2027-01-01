"""Write `primitive.yaml`'s last key, `languages`, from exec's recipes:

PYTHONPATH=src uv run scripts/write_languages.py
"""

import tempfile
from pathlib import Path
from typing import Any

import yaml

from exec.compile import dotnet
from exec.compile.environment import Lock
from exec.compile.recipes import OUT, RECIPES, Compile, Launch, Recipe
from exec.compile.shared import Sources

DECLARATION = Path(__file__).resolve().parents[1] / "primitive.yaml"
FACTS = "name uses tool tool_name versions editions companion packages memory_mb"
"""What is copied of a recipe as it is, each left out where it has none."""
TOOLCHAIN = [
    *(f"bin/{name}" for name in "gcc g++ rustc java node python3 Rscript ruby".split()),
    "lib/dotnet/dotnet",
    "lib/dotnet/sdk/*/Roslyn/bincore/csc.dll",
    f"lib/dotnet/packs/{dotnet.FRAMEWORK}.Ref/*/ref/net*/*.dll",
]
"""What a recipe looks up in its toolchain, a `*` where the name follows the
version."""
STARTED = {
    "java": "Main",
    "kotlin": "MainKt",
    "typescript": "main.js",
    "csharp": dotnet.ASSEMBLY,
}
"""What a run starts, where that is not the source itself."""
MEMORY_MB = 99999
"""Stands for a run's memory limit, and is no other number of any command."""


def written(declaration: str) -> str:
    kept, _, _ = declaration.partition("\nlanguages:\n")
    languages = {language: facts(language, own) for language, own in RECIPES.items()}
    text = yaml.safe_dump(
        {"languages": languages}, default_flow_style=None, sort_keys=False, width=9999
    )
    return f"{kept}\n{text}"


def facts(language: str, own: Recipe) -> dict[str, Any]:
    copied = {fact: plain(getattr(own, fact)) for fact in FACTS.split()}
    start = {
        "endings": plain(own.extensions),
        "mark": own.mark,
        "needs_mark": own.needs_mark,
        "names": plain(own.start_names),
    }
    return given(copied | {"start": given(start)} | commands(language, own))


def plain(value: object) -> object:
    return list(value) if isinstance(value, tuple) else value


def given(values: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in values.items() if value}


def commands(language: str, own: Recipe) -> dict[str, str]:
    """The command lines for a program of one file and no packages of the
    task's own, as its recipe makes them."""
    file = own.start_file
    edition = own.editions[0] if own.editions else None
    lock = Lock("", "", {}, [], [], [], [], [], edition)
    with tempfile.TemporaryDirectory() as made:
        folder = Path(made).resolve()
        for name in TOOLCHAIN:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).touch()
        sources = Sources([file], [file], file)
        this = Compile(sources, folder, Path(OUT), folder, lock, own.memory_mb)
        launch = Launch(folder, STARTED.get(language, file), MEMORY_MB)
        return {
            "compile": shown(own.command(this) or []),
            "run": shown(own.run(launch)),
        }


def shown(command: list[str]) -> str:
    text = " ".join(command).removeprefix("/env/bin/")
    return text.replace(str(MEMORY_MB), "<memory_limit>")


if __name__ == "__main__":
    DECLARATION.write_text(written(DECLARATION.read_text()))
