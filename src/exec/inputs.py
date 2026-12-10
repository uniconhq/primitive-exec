"""Checking the step's inputs, as `prepare.py` reads them from the job, and
making each run an item: its programs, their sources and limits, and the
values a program's manifest declares, all checked before any box is made.
"""

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml

from exec.compile.environment import LockedSet
from exec.compile.recipes import LANGUAGES
from exec.shared import FILE_NAME, PrimitiveError, form

RUN_ID = re.compile(r"[A-Za-z0-9_-]+")
"""A run's id, which only the forge knows the meaning of. An item's output
goes under its place in the batch, not its id."""
ALONE_RUN = "alone"
"""The run a step done once, not per run, is read as."""
VALUE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
"""A value a manifest declares, read from the file of that name at the top
of the outbox, and an output of that name."""
STDOUT = "stdout"
VALUE_KEYS = frozenset(
    {"type", "optional", "better", "at_least", "at_most", "outcomes"}
)
OUTCOME_WORD = re.compile(r"[a-z][a-z_]*")
BUILD_INPUTS = frozenset({"program", "language", "entry", "environment"})
"""What an item of the build form gives, and an item gives nothing else
only in that form: the one-program form also needs its limits."""

type Form = Literal["one", "programs", "build"]


def own_names(several: bool) -> frozenset[str]:
    """What no value may be named: the outputs `primitive.yaml` declares
    for the one-program form, or what the several-programs form gives of
    each program and of the item, and `stdout`, which what a program
    printed takes in its output."""
    if not several:
        return frozenset({*form("one")["outputs"], STDOUT})
    programs = form("programs")
    each = programs["inputs"]["programs"]["outputs"]
    return frozenset({*each, *programs["outputs"], STDOUT})


@dataclass(frozen=True)
class Declared:
    """One value a manifest declares: a `number`, with the bounds it lies
    within, both inclusive, a `text`, or an `outcome`, one of its listed
    words; and whether it may be left out. Which way is better and each
    word's colour are the forge's to check and carry, not exec's.
    """

    kind: str
    optional: bool = False
    at_least: Decimal | None = None
    at_most: Decimal | None = None
    outcomes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    """A program's source: its items under `in/`, each a file or a folder,
    put in one folder to compile, its language, the file it starts from
    when one was named, and its locked environment."""

    program: tuple[Path, ...]
    language: str
    entry: str | None
    environment: LockedSet


@dataclass(frozen=True)
class Entry:
    """One program of a run: the name the step gives it, its source, its
    limits, and `data`, the named files and folders it reads under `/data`.
    `manifest` is the values the program declares, when it was given one,
    and `stops_others` says its ending stops the run's other programs, the
    several-programs form's alone. `gpus` is the GPUs it uses, whose box
    then gets the machine's GPUs.
    """

    name: str
    source: Source
    memory_limit: float
    cpu_time_limit: float | None = None
    wall_time_limit: float | None = None
    data: dict[str, Path] = field(default_factory=dict)
    manifest: dict[str, Declared] | None = None
    stops_others: bool = False
    gpus: int = 0

    @property
    def cpu_limit(self) -> float | None:
        """The CPU seconds the program may use, over all its threads:
        `cpu_time_limit`, or the default `primitive.yaml` declares when no
        time limit is given, or none when only the wall clock is."""
        if self.cpu_time_limit is None and self.wall_time_limit is None:
            return float(form("one")["inputs"]["cpu_time_limit"]["default"])
        return self.cpu_time_limit

    @property
    def wall_limit(self) -> float:
        """The wall-clock seconds the program may take: `wall_time_limit`,
        or else what `primitive.yaml` makes of the CPU limit, twice it and
        one more, which stops a program that sleeps or waits, such as one
        waiting on another that waits on it."""
        if self.wall_time_limit is not None:
            return self.wall_time_limit
        assert self.cpu_limit is not None
        rule = form("one")["inputs"]["wall_time_limit"]["default_from"]
        return float(self.cpu_limit * rule["scale"] + rule["add"])

    @property
    def memory_limit_kb(self) -> int:
        """The memory limit in kilobytes, the unit peak memory is measured in."""
        return int(self.memory_limit * 1024)


@dataclass(frozen=True)
class Link:
    """One link: what `writer` writes, `reader` reads."""

    writer: str
    reader: str


@dataclass(frozen=True)
class Item:
    """One run: its id, its place in the batch from 1, its programs in the
    order given, the `n`th in box `n`, the links between them, and its
    form. An item of the one-program form is one program and no links; one
    of the build form runs nothing, and is the `source` it compiles alone."""

    run: str
    number: int
    programs: tuple[Entry, ...]
    links: tuple[Link, ...] = ()
    form: Form = "programs"
    source: Source | None = None
    alone: bool = False
    """Whether the item is a step done once, not per run, answered with
    `outputs` alone."""

    @property
    def sources(self) -> tuple[Source, ...]:
        """Every source the item compiles, in the order given."""
        if self.source is not None:
            return (self.source,)
        return tuple(entry.source for entry in self.programs)


def read_item(run: str, number: int, ports: dict[str, Any]) -> Item:
    """Check one run's inputs, `ports`, as `prepare.py` reads them, and
    return them as the `number`th item: of the build form, a source and
    nothing else (`BUILD_INPUTS`); of the one-program form, a source and
    its inputs, one program and no links; or of the several-programs form,
    `programs` and `links`."""
    if len(run) > 255 or not RUN_ID.fullmatch(run):
        raise PrimitiveError(f"the batch item run {run!r} is not a run id")
    if "programs" not in ports and set(ports) <= BUILD_INPUTS:
        source = read_source(ports, f"run {run}", alone=True)
        return Item(run=run, number=number, programs=(), form="build", source=source)
    if "programs" not in ports:
        program = read_program("program", ports, f"run {run}", several=False)
        return Item(run=run, number=number, programs=(program,), form="one")
    given = ports["programs"]
    if not 0 < len(given) <= MAX_PROGRAMS:
        raise PrimitiveError(
            f"the input named programs of run {run} does not hold one to "
            f"{MAX_PROGRAMS} programs"
        )
    programs = tuple(read_entry(name, each, run) for name, each in given.items())
    links = read_links(ports.get("links", []), {each.name for each in programs}, run)
    return Item(run=run, number=number, programs=programs, links=links)


def read_entry(name: str, inputs: dict[str, Any], run: str) -> Entry:
    """Check one program of run `run` of the several-programs form, `name`,
    and return it."""
    if not PROGRAM_NAME.fullmatch(name):
        raise PrimitiveError(f"the run {run} names a program {name!r}, not a name")
    if name == WALL_CLOCK:
        raise PrimitiveError(
            f"the run {run} names a program {WALL_CLOCK}, what stopped_by says "
            "of the wall clock"
        )
    return read_program(name, inputs, f"program {name} of run {run}", True)


def read_program(name: str, inputs: dict[str, Any], what: str, several: bool) -> Entry:
    """Check the inputs of one program, `what`, as the errors name it, and
    return it as the entry `name`: of the several-programs form, whose own
    outputs no value may be named for and which reads `stops_others`, or
    of the one-program form."""
    manifest = None
    if "manifest" in inputs:
        manifest = read_manifest(
            inputs["manifest"],
            f"the input named manifest of {what}",
            own_names(several),
        )
    entry = Entry(
        name=name,
        source=read_source(inputs, what),
        memory_limit=positive_number(inputs, "memory_limit", what),
        cpu_time_limit=seconds(inputs, "cpu_time_limit", what),
        wall_time_limit=seconds(inputs, "wall_time_limit", what),
        data=named_files(inputs, "data", what),
        manifest=manifest,
        stops_others=several and flag(inputs, "stops_others", what),
        gpus=count(inputs, "gpus", what),
    )
    # isolate reads a memory limit of 0 as none, and takes it in whole
    # kilobytes.
    if entry.memory_limit_kb == 0:
        raise PrimitiveError(
            f"the input named memory_limit of {what} is under a kilobyte, "
            "which isolate would read as no limit"
        )
    return entry


def seconds(inputs: dict[str, Any], name: str, what: str) -> float | None:
    """Read an optional time limit of `what`, a program, in seconds, none
    when left out. isolate reads a limit of 0 as none, and takes it in
    whole milliseconds, so one under a millisecond is refused."""
    if name not in inputs:
        return None
    value = positive_number(inputs, name, what)
    if value < 0.001:
        raise PrimitiveError(
            f"the input named {name} of {what} is under a millisecond, "
            "which isolate would read as no limit"
        )
    return value


def read_source(inputs: dict[str, Any], what: str, alone: bool = False) -> Source:
    """Read the source of `what`, a program: `program`, its files and
    folders under `in/`, `language`, one of `LANGUAGES`, `entry`, optional
    text, none when left out or blank, and `environment`. The build form,
    `alone`, may give no `program`, and then only makes the language's
    packages ready."""
    program = inputs["program"] if "program" in inputs or not alone else []
    language = inputs.get("language")
    if language not in LANGUAGES:
        raise PrimitiveError(
            f"the input named language of {what} is not one of {', '.join(LANGUAGES)}"
        )
    entry = inputs.get("entry", "").strip() or None
    return Source(tuple(program), str(language), entry, inputs["environment"])


class Core(yaml.SafeLoader):
    """YAML 1.2's core schema, as forge reads a manifest
    (`forge/domain/yaml_models.py`): no `yes` or `on`, no `1_000`, and
    `010` is ten. A number is read as the exact decimal it is written as."""

    yaml_implicit_resolvers: dict[Any, Any] = {}  # noqa: RUF012

    def construct_core_int(self, node: yaml.ScalarNode) -> Decimal:
        text = str(self.construct_scalar(node))
        if text.startswith(("0o", "0x")):
            return Decimal(int(text[2:], 8 if text[1] == "o" else 16))
        return Decimal(text)

    def construct_core_float(self, node: yaml.ScalarNode) -> Decimal:
        text = str(self.construct_scalar(node))
        special = text.lower().endswith(("inf", "nan"))
        return Decimal(text.replace(".", "", 1) if special else text)


_DIGITS = list("0123456789")
for _name, _pattern, _first in (
    ("null", r"^(?:~|null|Null|NULL|)$", ["~", "n", "N", ""]),
    ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", list("tTfF")),
    ("int", r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$", ["-", "+", *_DIGITS]),
    (
        "float",
        r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
        r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$",
        ["-", "+", ".", *_DIGITS],
    ),
):
    Core.add_implicit_resolver(  # type: ignore[no-untyped-call]
        f"tag:yaml.org,2002:{_name}", re.compile(_pattern), _first
    )
Core.add_constructor("tag:yaml.org,2002:int", Core.construct_core_int)
Core.add_constructor("tag:yaml.org,2002:float", Core.construct_core_float)


def read_manifest(path: Path, what: str, own: frozenset[str]) -> dict[str, Declared]:
    """Read a manifest, the values a program declares in its `program.yaml`,
    `values: {<name>: {type: number, optional: false, better: higher,
    at_least: 0, at_most: 1}}`, `type` `number` when left out, or for an
    outcome `{type: outcome, outcomes: {<word>: <colour>}}`, as forge reads
    YAML. The forge checks it at the save; exec checks again what it
    relies on, and no value may be named one of `own`.
    """
    try:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=Core)
    except yaml.YAMLError, ValueError, RecursionError:
        raise PrimitiveError(f"{what} is not valid YAML") from None
    except ArithmeticError:
        raise PrimitiveError(f"{what} holds a number too large to read") from None
    if not isinstance(document, dict) or set(document) != {"values"}:
        raise PrimitiveError(f"{what} is not an object holding values alone")
    values = document["values"]
    if not isinstance(values, dict):
        raise PrimitiveError(f"{what} has values that are not an object")
    return {str(name): declared(name, port, what, own) for name, port in values.items()}


def declared(name: object, port: object, what: str, own: frozenset[str]) -> Declared:
    """Check one value a manifest declares, `name`, and return it."""
    if not isinstance(name, str) or not VALUE_NAME.fullmatch(name):
        raise PrimitiveError(f"{what} declares {name!r}, not a value name")
    if name in own:
        raise PrimitiveError(f"{what} declares {name}, a name exec gives already")
    if not isinstance(port, dict) or not set(port) <= VALUE_KEYS:
        raise PrimitiveError(f"{what} declares {name} with keys it does not know")
    kind = port.get("type", "number")
    optional = port.get("optional", False)
    at_least, at_most = port.get("at_least"), port.get("at_most")
    if kind not in ("number", "text", "outcome") or not isinstance(optional, bool):
        raise PrimitiveError(
            f"{what} declares {name} as neither a number, a text nor an outcome"
        )
    if kind != "number" and set(port) & {"better", "at_least", "at_most"}:
        raise PrimitiveError(f"{what} gives the {kind} {name} a direction or a bound")
    if kind != "outcome" and "outcomes" in port:
        raise PrimitiveError(f"{what} gives the {kind} {name} outcomes")
    outcomes = port.get("outcomes", {})
    if kind == "outcome" and not (
        isinstance(outcomes, dict)
        and outcomes
        and all(
            isinstance(word, str) and OUTCOME_WORD.fullmatch(word) for word in outcomes
        )
    ):
        raise PrimitiveError(f"{what} lists the outcomes of {name} other than as words")
    if "better" in port and port["better"] not in ("higher", "lower"):
        raise PrimitiveError(f"{what} says {name} is better neither higher nor lower")
    for key in ("at_least", "at_most"):
        if key in port and not (
            isinstance(port[key], Decimal) and math.isfinite(float(port[key]))
        ):
            raise PrimitiveError(f"{what} bounds {name} by something not a number")
    if at_least is not None and at_most is not None and at_least > at_most:
        raise PrimitiveError(f"{what} bounds {name} at least above at most")
    return Declared(kind, optional, at_least, at_most, tuple(outcomes))


def named_files(inputs: dict[str, Any], name: str, what: str) -> dict[str, Path]:
    """Read a `named_files` input of `what`, a program, each name and its
    path under `in/`, refusing a name that is not a plain file name.
    Absent, there are none."""
    files: dict[str, Path] = inputs.get(name, {})
    for item_name in files:
        if len(item_name) > 255 or not FILE_NAME.fullmatch(item_name):
            raise PrimitiveError(
                f"the input named {name} of {what} names an item {item_name!r}, "
                "not a plain name"
            )
    return files


def positive_number(inputs: dict[str, Any], name: str, what: str) -> float:
    """Read a number input of `what`, a program, that must be above zero."""
    value = inputs.get(name)
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 0 < value < math.inf
    ):
        raise PrimitiveError(
            f"the input named {name} of {what} is not a positive number"
        )
    return float(value)


def count(inputs: dict[str, Any], name: str, what: str) -> int:
    """Read a whole number input of `what`, a program, 0 or more. Absent,
    it is 0."""
    value = inputs.get(name, 0)
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 0 <= value < math.inf
        or value != int(value)
    ):
        raise PrimitiveError(f"the input named {name} of {what} is not a whole number")
    return int(value)


def flag(inputs: dict[str, Any], name: str, what: str) -> bool:
    """Read a true-or-false input of `what`, a program. Absent, it is false."""
    value = inputs.get(name, False)
    if not isinstance(value, bool):
        raise PrimitiveError(f"the input named {name} of {what} is not true or false")
    return value


MAX_PROGRAMS = 8
PROGRAM_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
WALL_CLOCK = "wall_clock"
LINK = re.compile(r"([a-z][a-z0-9_]{0,63}) -> ([a-z][a-z0-9_]{0,63})")


def read_links(value: list[str], names: set[str], run: str) -> tuple[Link, ...]:
    """Read `links`, a list of `"<writer> -> <reader>"`, each between two
    programs of the run and given once. Absent, there are none."""
    what = f"the input named links of run {run}"
    links: list[Link] = []
    for text in value:
        matched = LINK.fullmatch(text)
        if matched is None:
            raise PrimitiveError(f"{what} holds {text!r}, not <from> -> <to>")
        link = Link(matched.group(1), matched.group(2))
        for name in (link.writer, link.reader):
            if name not in names:
                raise PrimitiveError(f"{what} links {name}, not one of its programs")
        if link.writer == link.reader:
            raise PrimitiveError(f"{what} links {link.writer} to itself")
        if link in links:
            raise PrimitiveError(f"{what} gives {text} twice")
        links.append(link)
    return tuple(links)
