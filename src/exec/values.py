"""What a step's job gives each port, one JSON text a port, as the backend
writes it (`unicon/domain/run_plan/values.py` there)."""

import json
from dataclasses import dataclass
from typing import Any

from exec.shared import PrimitiveError


@dataclass(frozen=True, slots=True)
class Plain:
    """Text, a number or true or false as its text, or the list of links."""

    value: Any


@dataclass(frozen=True, slots=True)
class NoFiles:
    """A port of named files given none."""


@dataclass(frozen=True, slots=True)
class TaskFile:
    path: str


@dataclass(frozen=True, slots=True)
class WorkflowFile:
    """`pin` is the checkout of `in/pins/` it is in, none for `in/workflow`."""

    path: str
    pin: int | None


@dataclass(frozen=True, slots=True)
class FromContestant:
    name: str
    part: int | None


@dataclass(frozen=True, slots=True)
class FromStep:
    step: str
    output: str


@dataclass(frozen=True, slots=True)
class RunsFile:
    runs: list[str]


@dataclass(frozen=True, slots=True)
class TaskLock:
    """A set of the task's lock."""

    path: str
    name: str


@dataclass(frozen=True, slots=True)
class InFolder:
    """The value of a workflow's `folder` input, which may be given a file:
    the port takes a folder holding that one file under its name."""

    value: Value


type Value = (
    Plain
    | NoFiles
    | TaskFile
    | WorkflowFile
    | FromContestant
    | FromStep
    | RunsFile
    | TaskLock
    | InFolder
)


@dataclass(frozen=True, slots=True)
class PerRun:
    """A value for each run, in the order of the runs."""

    values: list[Value]


def read(text: str, port: str) -> Value | PerRun | None:
    """None for an input the task leaves out."""
    return _read(json.loads(text), port)


def _read(given: Any, port: str) -> Value | PerRun | None:
    if not isinstance(given, dict):
        return None if given is None else Plain(given)
    if "folder" in given:
        value = _read(given["folder"], port)
        if isinstance(value, PerRun):
            return PerRun([InFolder(each) for each in value.values])
        return None if value is None else InFolder(value)
    for key in ("task", "value", "part"):
        if isinstance(given.get(key), list):
            return PerRun([_one({**given, key: each}, port) for each in given[key]])
    return _one(given, port) if given else NoFiles()


def _one(given: dict[str, Any], port: str) -> Value:
    match given:
        case {"value": value}:
            return Plain(value)
        case {"task": str(path), "set": str(name)}:
            return TaskLock(path, name)
        case {"task": str(path)}:
            return TaskFile(path)
        case {"workflow": str(path)}:
            return WorkflowFile(path, given.get("pin"))
        case {"contestant": str(name)}:
            return FromContestant(name, given.get("part"))
        case {"step": str(step), "output": str(output)}:
            return FromStep(step, output)
        case {"runs": list(runs)}:
            return RunsFile(runs)
        case _:
            raise PrimitiveError(f"the port {port} is given a pointer to nothing")
