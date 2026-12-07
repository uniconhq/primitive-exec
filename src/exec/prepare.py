"""Laying out a step from the job's environment: the inputs of each run,
each made an item (`read_item`).

A step job checks out of the task, the submission and the workflow only the
files its ports name, into `in/task`, `in/submission` and `in/workflow` (a
build at the save, each workflow it reads into `in/pins/<n>`), and
downloads each earlier step it reads as `in/art/out-<step path>`. Then it
runs exec with the grading's runs in `RUNS`, each port's type in `TYPES`
and its value in `PORT_<port>`, one JSON text: a value as text, read as the
port's type, or a pointer to a file, an entrant's input, an earlier step's
output or a value per run. A port that takes several files or folders,
such as `program`, has one variable per item, `PORT_<port>/<n>` from 0,
read as a list in that order, even for one item.

A step is done per run, a batch in the task's order, when a port takes a
value per run or reads a step done per run. The runs the submission gave no
part for and those an earlier step stopped are left out, and with no run
left there is nothing to do.
"""

import functools
import json
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from exec.compile.environment import LockedSet
from exec.inputs import ALONE_RUN, Item, read_item
from exec.shared import SCHEMA_VERSION, PrimitiveError

SKIPPED = "skipped"
"""The file a step with no run left writes, so a later step reading it
leaves its runs out too."""
PORT = "PORT_"
ENVIRONMENT = "environment"
PACKAGES = "unicon/packages"
"""The platform's public repository whose large files are the pieces."""


class StoppedError(Exception):
    """A run an earlier step stopped, which the step leaves out."""


def prepare(root: Path, env: Mapping[str, str]) -> list[Item] | None:
    """The step's items, one per run left, or the one item of a step done
    once, or none when no run is left."""
    step = Step(root, env)
    if not step.batched():
        try:
            ports = step.item(None, None)
        except StoppedError:
            return None
        return [replace(read_item(ALONE_RUN, 1, ports), alone=True)]
    items: list[Item] = []
    for index, run in enumerate(step.runs):
        try:
            ports = step.item(index, run)
        except StoppedError:
            continue
        items.append(read_item(run, len(items) + 1, ports))
    return items or None


def as_text(value: Any) -> str:
    """A scalar's one spelling as text: a boolean as `true` or `false`, a
    number as its shortest decimal with no exponent."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        text = format(Decimal(str(value)), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text == "-0" else text
    return str(value)


def typed(text: Any, kind: str, port: str) -> Any:
    """A value forge passes as text, read as the port's type."""
    if kind == "links":
        if not isinstance(text, list) or not all(
            isinstance(each, str) for each in text
        ):
            raise PrimitiveError(f"the port {port} is not a list of links")
        return text
    if not isinstance(text, str):
        raise PrimitiveError(f"the port {port} is given no value as text")
    if kind == "number":
        try:
            number = json.loads(text)
        except ValueError:
            number = None
        if isinstance(number, bool) or not isinstance(number, int | float):
            raise PrimitiveError(f"the port {port} is not given a number")
        return number
    if kind == "boolean":
        if text not in ("true", "false"):
            raise PrimitiveError(f"the port {port} is not given true or false")
        return text == "true"
    if kind in ("file", "folder"):
        raise PrimitiveError(f"the port {port} is given a value, not a file")
    return text


def kind_of(types: dict[str, Any], path: list[str]) -> str:
    """The type of the port at `path`: a programs port's by each program's
    own input, a named file's `file`."""
    found = types.get(path[0])
    if isinstance(found, dict):
        found = found.get(path[2]) if len(path) > 2 else None
    if found is None:
        raise PrimitiveError(f"the primitive has no port {'/'.join(path)}")
    return "file" if found == "named_files" else str(found)


def shaped(kind: Any, port: Any) -> Any:
    """A port as exec reads it: a file or folder port given several items,
    keyed by their places, as a list."""
    if (
        kind in ("file", "folder")
        and isinstance(port, dict)
        and port
        and all(key.isdigit() for key in port)
    ):
        return [port[key] for key in sorted(port, key=int)]
    return port


def per_run(value: Any) -> bool:
    """Whether a port's value is a column, one value per run."""
    return isinstance(value, dict) and any(
        isinstance(value.get(key), list) for key in ("task", "value", "part")
    )


class Step:
    """One step job: the step folder, the grading's runs, and each port's
    type and value."""

    def __init__(self, root: Path, env: Mapping[str, str]) -> None:
        self.root = root
        self.env = env
        self.runs: list[str] = json.loads(env["RUNS"])
        self.types: dict[str, Any] = json.loads(env["TYPES"])
        self.ports: list[tuple[list[str], Any]] = []
        for name, text in sorted(env.items()):
            if name.startswith(PORT):
                value = json.loads(text)
                if value is not None:
                    self.ports.append((name.removeprefix(PORT).split("/"), value))
        self.outputs: dict[str, Any] = {}
        self.made: dict[tuple[str, str], Path] = {}

    def placed(self, folder: str, path: str, kind: str) -> Path:
        """`path` under `in/<folder>`: a folder for a path ending in `/`, or
        one that is a folder given to a folder port, else a file."""
        within = self.root / "in" / folder
        found = within / path.removeprefix("/")
        if ".." in found.parts or not found.is_relative_to(within):
            raise PrimitiveError(f"a path leaves in/{folder}")
        if path.endswith("/") or (kind == "folder" and found.is_dir()):
            if not found.is_dir():
                raise PrimitiveError(f"a folder is not in in/{folder}")
        elif not found.is_file():
            raise PrimitiveError(f"a file is not in in/{folder}")
        return found

    @functools.cached_property
    def given(self) -> dict[str, Any]:
        """The entrant's inputs, as the submission's `submission.json` names
        them."""
        path = self.root / "in" / "submission" / "submission.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("schema_version") != SCHEMA_VERSION:
            raise PrimitiveError("the submission is not written against version 6")
        found: dict[str, Any] = document["inputs"]
        return found

    def batched(self) -> bool:
        """Whether the step is done per run: a port takes a column, or reads
        a step done per run."""
        for _, value in self.ports:
            if per_run(value):
                return True
            if isinstance(value, dict) and "step" in value:
                document = self.outputs_of(value["step"])
                if document is not None and "batch" in document:
                    return True
        return False

    def item(self, index: int | None, run: str | None) -> dict[str, Any]:
        """The step's inputs for the run at `index`, none for a step done
        once, each port as `read_item` reads it: a file or folder as its
        path, named files by their names, a programs port's programs by
        theirs. `StoppedError` when an earlier step stopped the run, or the
        submission gave no part for it."""
        found: dict[str, Any] = {}
        for path, value in self.ports:
            kind = kind_of(self.types, path)
            # The step's own port, or one program's, not a key a value happens to hold.
            own = len(path) == (3 if self.programs(path) else 1)
            if path[-1] == ENVIRONMENT and own:
                leaf = self.environment(value)
            else:
                # An empty mapping is a port given no keys, such as no named files.
                leaf = {} if value == {} else self.leaf(value, kind, path, index, run)
            held = found
            for key in path[:-1]:
                held = held.setdefault(key, {})
            held[path[-1]] = leaf
        for name, port in found.items():
            inner = self.types.get(name)
            if isinstance(inner, dict):
                found[name] = {
                    program: {
                        key: shaped(inner.get(key), each) for key, each in given.items()
                    }
                    for program, given in port.items()
                }
            else:
                found[name] = shaped(inner, port)
        return found

    def programs(self, path: list[str]) -> bool:
        return isinstance(self.types.get(path[0]), dict)

    def leaf(
        self, value: Any, kind: str, path: list[str], index: int | None, run: str | None
    ) -> Any:
        """One port's value as exec reads it, for the run at `index`."""
        port = "/".join(path)
        if not isinstance(value, dict):
            return typed(value, kind, port)
        if "task" in value:
            return self.placed("task", self.at(value["task"], index), kind)
        if "value" in value:
            return typed(self.at(value["value"], index), kind, port)
        if "entrant" in value:
            part = self.at(value["part"], index) if "part" in value else None
            return self.entrant(value["entrant"], part, kind)
        if "step" in value:
            return self.output(value["step"], value["output"], kind, run)
        if "workflow" in value:
            folder = "workflow" if "pin" not in value else f"pins/{value['pin']}"
            return self.placed(folder, value["workflow"], kind)
        if "runs" in value:
            return self.runs_file(value["runs"])
        raise PrimitiveError(f"the port {port} is given a pointer to nothing")

    def at(self, value: Any, index: int | None) -> Any:
        """A column's value for the run at `index`, or a value for every
        run."""
        if not isinstance(value, list):
            return value
        if index is None:
            raise PrimitiveError("a step done once is given a value per run")
        return value[index]

    def entrant(self, name: str, part: int | None, kind: str) -> Any:
        """What the entrant gives `name`, or its part. `StoppedError` for a
        part the submission did not give."""
        found = self.given.get(name)
        if part is not None and found is not None:
            found = found.get("parts", {}).get(str(part))
            if found is None:
                raise StoppedError
        if found is None:
            raise PrimitiveError(f"the submission gives nothing for {name}")
        if "value" in found:
            return as_text(found["value"]) if kind == "text" else found["value"]
        if kind == "file":
            (only,) = found["files"]
            return self.placed("submission", only, kind)
        folder = f"files/{name}/" + (f"{part}/" if part is not None else "")
        return self.placed("submission", folder, kind)

    def output(self, step: str, name: str, kind: str, run: str | None) -> Any:
        """An earlier step's output for `run`, a folder output as a folder.
        `StoppedError` when that step left the run out, or its item did not
        finish, gave a `values_error` for any program or gave no such
        output, as forge stops a run."""
        document = self.outputs_of(step)
        if document is None:
            raise StoppedError
        if "outputs" in document:
            outputs = document["outputs"]
        else:
            items = [item for item in document["batch"] if item["run"] == run]
            if not items:
                raise StoppedError
            outputs = items[0]["outputs"]
        if (
            outputs.get("outcome") != "finished"
            or any(key.split(".")[-1] == "values_error" for key in outputs)
            or name not in outputs
        ):
            raise StoppedError
        value = outputs[name]
        folder = f"art/out-{step}"
        if isinstance(value, dict) and "file" in value:
            return self.placed(folder, value["file"], kind)
        if isinstance(value, dict) and "folder" in value:
            # The upload keeps files alone, so a folder with none never arrives.
            if not (self.root / "in" / folder / value["folder"]).exists():
                return self.empty_folder()
            return self.placed(folder, value["folder"].rstrip("/") + "/", kind)
        return as_text(value) if kind == "text" else value

    def outputs_of(self, step: str) -> Any:
        """The `outputs.json` of the earlier step `step`, none when it left
        every run out. `PrimitiveError` when it gave nothing, or failed."""
        if step not in self.outputs:
            folder = self.root / "in" / "art" / f"out-{step}"
            if (folder / SKIPPED).is_file():
                self.outputs[step] = None
            else:
                try:
                    text = (folder / "outputs.json").read_text(encoding="utf-8")
                except FileNotFoundError:
                    raise PrimitiveError(
                        f"the step {step} gave nothing (it crashed, or its machine "
                        "was lost)"
                    ) from None
                document = json.loads(text)
                if "error" in document:
                    raise PrimitiveError(
                        f"the step {step} failed, so this step reads nothing"
                    )
                self.outputs[step] = document
        return self.outputs[step]

    def environment(self, value: Any) -> LockedSet:
        """The environment of one program: the task's lock file and the set
        it names, whose pieces exec fetches from the platform's package
        store when its cache lacks one."""
        store = f"{self.env['GITHUB_SERVER_URL']}/{PACKAGES}.git/info/lfs/objects"
        return LockedSet(
            self.placed("task", value["task"], "file"), value["set"], store
        )

    def runs_file(self, ids: list[str]) -> Path:
        """The runs file a value's program reads: the entries of `ids`, in
        that order, from the runs file of the grading the run scores, which
        `score.yml`'s fetch uploaded as `out-fetch`."""
        path = self.root / "in" / "art" / "out-fetch" / "runs.json"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise PrimitiveError(
                "no results: the grading's runs file did not arrive"
            ) from None
        entries = {entry["id"]: entry for entry in json.loads(text)["runs"]}
        missing = [run for run in ids if run not in entries]
        if missing:
            raise PrimitiveError(f"the grading's runs file has no run {missing[0]}")
        return self.make("runs.json", {"runs": [entries[run] for run in ids]})

    def empty_folder(self) -> Path:
        """An empty folder under `in/made/`, made once however many runs
        read it."""
        path = self.root / "in" / "made" / "empty"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def make(self, name: str, document: Any) -> Path:
        """The file `name` holding `document`, written under `in/made/` once
        however many runs read it."""
        key = (name, json.dumps(document, ensure_ascii=False))
        if key not in self.made:
            path = self.root / "in" / "made" / str(len(self.made) + 1) / name
            path.parent.mkdir(parents=True)
            path.write_text(key[1], encoding="utf-8")
            self.made[key] = path
        return self.made[key]
