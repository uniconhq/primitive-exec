"""Laying out a step from the job's environment: the inputs of each run,
each made an item. The job passes each port's value in `PORT_<port>`
(`exec.values`); a port that takes several files or folders has one variable
per item, `PORT_<port>/<n>` from 0, read as a list even for one item.
"""

import functools
import json
import os
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from exec.compile.environment import LockedSet
from exec.inputs import ALONE_RUN, Item, read_item
from exec.shared import SCHEMA_VERSION, PrimitiveError, form
from exec.values import (
    FromContestant,
    FromStep,
    InFolder,
    NoFiles,
    PerRun,
    Plain,
    RunsFile,
    TaskFile,
    TaskLock,
    Value,
    WorkflowFile,
    read,
)

SKIPPED = "skipped"
"""The file a step with no run left writes, so a later step reading it
leaves its runs out too."""
PORT = "PORT_"
PACKAGES = "unicon/packages"


class StoppedError(Exception):
    """A run an earlier step stopped, which the step leaves out."""


def prepare(root: Path, env: Mapping[str, str]) -> list[Item] | None:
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
        item = read_item(run, len(items) + 1, ports)
        items.append(replace(item, runs=len(step.runs)))
    return items or None


def as_text(value: Any) -> str:
    """A scalar's one spelling as text: a number as its shortest decimal
    with no exponent."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        text = format(Decimal(str(value)), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text == "-0" else text
    return str(value)


def typed(text: Any, kind: str, port: str) -> Any:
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
    found = types.get(path[0])
    if isinstance(found, dict):
        found = found.get(path[2]) if len(path) > 2 else None
    if found is None:
        raise PrimitiveError(f"the primitive has no port {'/'.join(path)}")
    return "file" if found == "named_files" else str(found)


def optional(path: list[str]) -> bool:
    ports = form("one")["inputs"]
    if path[0] == "programs":
        ports, path = form("programs")["inputs"]["programs"]["inputs"], path[2:]
    return bool(ports[path[0]].get("optional", False))


def shaped(kind: Any, port: Any) -> Any:
    """A file or folder port given several items, keyed by their places, as
    a list."""
    if (
        kind in ("file", "folder")
        and isinstance(port, dict)
        and port
        and all(key.isdigit() for key in port)
    ):
        return [port[key] for key in sorted(port, key=int)]
    return port


class Step:
    def __init__(self, root: Path, env: Mapping[str, str]) -> None:
        self.root = root
        self.env = env
        self.runs: list[str] = json.loads(env["RUNS"])
        self.types: dict[str, Any] = json.loads(env["TYPES"])
        self.ports: list[tuple[list[str], Value | PerRun]] = []
        for name, text in sorted(env.items()):
            if name.startswith(PORT):
                port = name.removeprefix(PORT)
                value = read(text, port)
                if value is not None:
                    self.ports.append((port.split("/"), value))
        self.outputs: dict[str, Any] = {}
        self.made: dict[tuple[str, str], Path] = {}

    def placed(self, folder: str, path: str, kind: str) -> Path:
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
    def submission(self) -> dict[str, Any]:
        path = self.root / "in" / "submission" / "submission.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("schema_version") != SCHEMA_VERSION:
            raise PrimitiveError("the submission is not written against version 6")
        found: dict[str, Any] = document["inputs"]
        return found

    def batched(self) -> bool:
        for _, value in self.ports:
            if isinstance(value, PerRun):
                return True
            if isinstance(value, InFolder):
                value = value.value
            if isinstance(value, FromStep):
                document = self.outputs_of(value.step)
                if document is not None and "batch" in document:
                    return True
        return False

    def item(self, index: int | None, run: str | None) -> dict[str, Any]:
        """The step's inputs for the run at `index`, none for a step done
        once. `StoppedError` when an earlier step stopped the run or left out
        what a required port takes, or the submission gave no part for it."""
        found: dict[str, Any] = {}
        for path, value in self.ports:
            if isinstance(value, PerRun):
                assert index is not None
                value = value.values[index]
            given = self.given(value, path, run)
            if given is None:
                if not optional(path):
                    raise StoppedError
                continue
            held = found
            for key in path[:-1]:
                held = held.setdefault(key, {})
            held[path[-1]] = given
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

    def given(
        self, value: Value, path: list[str], run: str | None, kind: str = ""
    ) -> Any:
        """`value` as the port at `path` takes it, none for an output its step
        left out."""
        kind = kind or kind_of(self.types, path)
        match value:
            case InFolder(inner):
                found = self.given(inner, path, run, "folder")
                return None if found is None else self.holding(found)
            case Plain(text):
                return typed(text, kind, "/".join(path))
            case NoFiles():
                return {}
            case TaskFile(file):
                return self.placed("task", file, kind)
            case WorkflowFile(file, pin):
                folder = "workflow" if pin is None else f"pins/{pin}"
                return self.placed(folder, file, kind)
            case FromContestant(name, part):
                return self.contestant(name, part, kind)
            case FromStep(step, output):
                return self.output(step, output, kind, run)
            case RunsFile(runs):
                return self.runs_file(runs)
            case TaskLock(file, name):
                server = self.env["GITHUB_SERVER_URL"]
                store = f"{server}/{PACKAGES}.git/info/lfs/objects"
                return LockedSet(self.placed("task", file, "file"), name, store)

    def contestant(self, name: str, part: int | None, kind: str) -> Any:
        """`StoppedError` for a part the submission did not give."""
        found = self.submission.get(name)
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
        """An earlier step's output for `run`, none when that step finished
        without it. `StoppedError` when that step left the run out, or its
        item did not finish or gave a `values_error` for any program, as the
        backend stops a run."""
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
        if outputs.get("outcome") != "finished" or any(
            key.split(".")[-1] == "values_error" for key in outputs
        ):
            raise StoppedError
        value = outputs.get(name)
        if value is None:
            return None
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
        every run out."""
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

    def runs_file(self, ids: list[str]) -> Path:
        """The entries of `ids`, in that order, from the runs file of the
        grading the run scores, which `score.yml`'s fetch uploaded as
        `out-fetch`."""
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
        path = self.root / "in" / "made" / "empty"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def holding(self, path: Path) -> Path:
        """`path` when it is a folder, else a folder holding that one file."""
        if path.is_dir():
            return path
        key = (path.name, str(path))
        if key not in self.made:
            folder = self.root / "in" / "made" / str(len(self.made) + 1)
            folder.mkdir(parents=True)
            self.made[key] = folder / path.name
            os.link(path, self.made[key])
        return self.made[key].parent

    def make(self, name: str, document: Any) -> Path:
        key = (name, json.dumps(document, ensure_ascii=False))
        if key not in self.made:
            path = self.root / "in" / "made" / str(len(self.made) + 1) / name
            path.parent.mkdir(parents=True)
            path.write_text(key[1], encoding="utf-8")
            self.made[key] = path
        return self.made[key]
