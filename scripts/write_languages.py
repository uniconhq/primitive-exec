"""Write `primitive.yaml`'s last key, `languages`, from exec's recipes:

PYTHONPATH=src uv run scripts/write_languages.py
"""

from pathlib import Path

import yaml

from exec.compile.recipes import RECIPES

DECLARATION = Path(__file__).resolve().parents[1] / "primitive.yaml"
FACTS = "name uses tool tool_name versions editions companion packages memory_mb"
"""What the backend reads of a recipe, each left out where it has none."""


def written(declaration: str) -> str:
    kept, key, _ = declaration.partition("\nlanguages:\n")
    lines = [kept + key.rstrip("\n")]
    for language, recipe in RECIPES.items():
        given = {
            fact: list(value) if isinstance(value, tuple) else value
            for fact in FACTS.split()
            if (value := getattr(recipe, fact))
        }
        line = yaml.safe_dump(
            given, default_flow_style=True, sort_keys=False, width=999
        )
        lines.append(f"  {language}: {line.strip()}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    DECLARATION.write_text(written(DECLARATION.read_text()))
