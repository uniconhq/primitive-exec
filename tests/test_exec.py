"""The program's own logic, in-process.

The tests that run programs need root and isolate, so they run in the test
container `tests/Dockerfile` builds on the image.
"""

import contextlib
import ctypes
import errno
import json
import mmap
import os
import re
import resource
import stat
import subprocess
import sys
import time
import traceback
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from exec import box, inputs, programs, report, shared
from exec.compile import cache, recipes
from exec.compile.build import Built
from exec.compile.environment import LockedSet, Toolchain
from exec.excerpt import Excerpt
from support import (
    BOX_USERS,
    CACHE_CAP_BYTES,
    PROGRAM,
    SCORE,
    STEP_MEMORY_MB,
    TASK,
    UNPRIVILEGED,
    Task,
    batch_inputs,
    batch_ports,
    by_run,
    declaration,
    filters_with,
    outbox_of,
    peek_input,
    peeked,
    prepared,
    printed,
    returned_outcomes,
    stepped,
    write_step,
)
from toolchains import FIXTURE, folder_for

IN_BOXES = os.environ.get("UNICON_TESTS_IN_BOXES") == "1"
"""Set in the test container, where a test that runs programs must run:
there a missing isolate or root fails it rather than skipping it."""


@pytest.fixture
def boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give exec the tests' box users and step memory, or skip a test that
    runs programs where exec cannot make boxes."""
    able = sys.platform == "linux" and os.geteuid() == 0
    if not (able and Path(box.ISOLATE).is_file()):
        if IN_BOXES:
            pytest.fail("the test container has no root with isolate")
        pytest.skip("runs programs in isolate boxes: run in the test container")
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, BOX_USERS)
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, STEP_MEMORY_MB)


@pytest.fixture
def run(boxes: None, tmp_path: Path) -> Any:
    binary = PROGRAM

    def batch(items: list[tuple[str, str]], **options: Any) -> dict[str, Any]:
        work = tmp_path / "work"
        batch_inputs(work, binary, items, **options)
        assert stepped(work) == 0
        document: dict[str, Any] = json.loads(
            (work / "outputs.json").read_text(encoding="utf-8")
        )
        return document

    return batch


def make_run(**changes: Any) -> box.Run:
    """A run that exited cleanly well inside every limit, with some fields changed."""
    fields: dict[str, Any] = {
        "returncode": 0,
        "cpu_seconds": 0.1,
        "memory_kb": 1000,
    }
    return box.Run(**(fields | changes))


SOURCE = inputs.Source(
    (Path("b"),), "python", None, LockedSet(Path("lock.json"), "task", "")
)


@pytest.mark.parametrize(
    ("cpu", "wall", "limits"),
    [
        (None, None, (2.0, 5.0)),
        (1.0, None, (1.0, 3.0)),
        (None, 4.0, (None, 4.0)),
        (2.0, 1.5, (2.0, 1.5)),
    ],
    ids=["neither", "cpu", "wall", "both"],
)
def test_the_time_limits_each_given_alone_both_or_neither(
    cpu: float | None, wall: float | None, limits: tuple[float | None, float]
) -> None:
    """No time limit is the default CPU limit; a CPU limit alone gets a wall
    limit worked out from it; a wall limit alone has no CPU limit."""
    entry = inputs.Entry(
        "program", SOURCE, 64, cpu_time_limit=cpu, wall_time_limit=wall
    )
    assert (entry.cpu_limit, entry.wall_limit) == limits


def program_ports(form: str) -> dict[str, Any]:
    ports: dict[str, Any] = declaration(form)["inputs"]
    return ports["programs"]["inputs"] if form == "programs" else ports


def test_a_program_of_either_form_has_the_same_default_limits() -> None:
    """exec reads the default limits and the wall rule from the one-program
    form, so the several-programs form declares the same."""
    for name in ("cpu_time_limit", "wall_time_limit", "memory_limit"):
        one, several = program_ports("one")[name], program_ports("programs")[name]
        assert one.get("default") == several.get("default")
        assert one.get("default_from") == several.get("default_from")


@pytest.mark.parametrize("form", ["one", "programs"])
def test_the_base_time_limits_are_those_of_the_default_cpu_limit(form: str) -> None:
    """A form's base time is what its CPU limit raises it to at the
    declared default."""
    document = declaration(form)
    default = program_ports(form)["cpu_time_limit"]["default"]
    [rule] = [
        rule
        for rule in document["limits_from"]["time_ms"]
        if rule.get("input", rule.get("max", "")).endswith("cpu_time_limit")
    ]
    assert document["limits"]["time_ms"] == default * rule["scale"] + rule["add"]


@pytest.mark.parametrize("form", ["one", "programs", "build"])
def test_each_languages_build_memory_is_declared_beside_the_room(form: str) -> None:
    """A form's step takes, for its language, the memory that language's
    build needs, the same in every form for every language, and exec's own
    room beside it; with nothing to raise it, the room alone."""
    document = declaration(form)
    [rule] = [rule for rule in document["limits_from"]["memory_mb"] if "values" in rule]
    assert rule["values"] == "languages"
    assert rule["add"] == document["limits"]["memory_mb"] == box.room_kb() // 1024


JUDGED: list[tuple[dict[str, Any], int | None, str]] = [
    ({}, None, "finished"),
    (
        {"returncode": -9, "out_of_memory": True},
        None,
        "memory_limit",
    ),
    ({"returncode": 1, "no_inodes": True}, None, "memory_limit"),
    ({"no_inodes": True}, None, "memory_limit"),
    ({"over_time": "cpu", "returncode": -9}, None, "time_limit"),
    (
        {"returncode": -13, "over_output": True},
        None,
        "output_limit",
    ),
    ({"over_output": True}, None, "output_limit"),
    ({"returncode": 3}, 3, "memory_limit"),
    ({"returncode": 3}, None, "crashed"),
    ({"returncode": -6}, -6, "memory_limit"),
    ({"returncode": -6}, None, "crashed"),
    ({"returncode": -11}, None, "crashed"),
    ({"returncode": 127}, None, "crashed"),
    ({"over_time": "cpu", "out_of_memory": True}, None, "memory_limit"),
    ({"over_time": "cpu", "over_output": True}, None, "time_limit"),
]
"""Runs and how `judge` ends each, one of every way it decides, and the order
between them."""


@pytest.mark.parametrize(("changes", "out_of_memory", "outcome"), JUDGED)
def test_judge(
    changes: dict[str, Any], out_of_memory: int | None, outcome: str
) -> None:
    """Memory first, then time, then output, then how the program ended, a
    runtime's own out-of-memory exit code among them."""
    assert report.judge(make_run(**changes), out_of_memory) == outcome


def test_the_declaration_gives_each_word_of_ended_and_outcome_a_colour() -> None:
    """`ended` is an outcome port of exactly the words `judge` gives; the
    step's `outcome` is `finished`, `unfinished` or `compile_error`, and
    the other forms' `finished` or `compile_error`. Each word has a colour,
    one the primitive schema lists."""
    ended = {report.judge(make_run(**changes), code) for changes, code, _ in JUDGED}
    outputs = declaration()["outputs"]
    assert outputs["ended"]["type"] == "outcome"
    assert outputs["ended"]["outcomes"] == {
        "finished": "green",
        "time_limit": "amber",
        "memory_limit": "amber",
        "output_limit": "amber",
        "crashed": "red",
    }
    assert set(outputs["ended"]["outcomes"]) == ended
    assert outputs["outcome"]["outcomes"] == {
        "finished": "green",
        "unfinished": "amber",
        "compile_error": "purple",
    }
    for form in ("programs", "build"):
        assert declaration(form)["outputs"]["outcome"]["outcomes"] == {
            "finished": "green",
            "compile_error": "purple",
        }


def test_the_declaration_says_every_word_judge_can_give() -> None:
    """The declared words of `ended` are every one `judge` gives, and those
    of `outcome` every one a batch that did not compile gives and
    `unfinished`, read from their source rather than from the runs
    `JUDGED` picks, so a new way to one needs its word too.
    """
    outputs = declaration()["outputs"]
    assert set(outputs["ended"]["outcomes"]) == returned_outcomes(report.judge)
    assert set(outputs["outcome"]["outcomes"]) == (
        returned_outcomes(programs.not_compiled) | {"unfinished"}
    )


def test_values_error_names_every_way_a_run_does_not_finish() -> None:
    """Each outcome a run can end in but `finished` has its words for
    `values_error`."""
    ended = {report.judge(make_run(**changes), code) for changes, code, _ in JUDGED}
    assert set(report.ENDED) == ended - {"finished"}


def test_the_start_a_program_names_is_read_from_it(tmp_path: Path) -> None:
    native = tmp_path / "native"
    native.write_bytes(b"\x7fELF" + bytes(60))
    java = tmp_path / "java"
    with zipfile.ZipFile(java, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Main-Class: app.Main\r\n")
    folder = tmp_path / "folder"
    with zipfile.ZipFile(folder, "w") as archive:
        archive.comment = b"lib/main.rb"
        archive.writestr("lib/main.rb", "puts 1\n")
    assert recipes.start_of("rust", native) is None
    assert recipes.start_of("kotlin", java) == "app.Main"
    assert recipes.start_of("ruby", folder) == "lib/main.rb"


def written(work: Path, **changed: Any) -> list[tuple[str, dict[str, Any]]]:
    """Write one run of the test program, its ports `changed`, and return
    the runs."""
    runs = batch_ports(work, "", [("main-1", "")])
    runs[0][1].update(changed)
    write_step(work, runs)
    return runs


def step_error(work: Path) -> str:
    assert stepped(work) == 0
    result = json.loads((work / "outputs.json").read_text())
    assert set(result) == {"schema_version", "error"}
    error: str = result["error"]
    return error


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"cpu_time_limit": 0}, "cpu_time_limit of run main-1 is not a positive"),
        ({"cpu_time_limit": float("nan")}, "cpu_time_limit of run main-1 is not a"),
        ({"wall_time_limit": -1}, "wall_time_limit of run main-1 is not a positive"),
        ({"memory_limit": "1e999"}, "memory_limit of run main-1 is not a positive"),
        ({"language": "go"}, "language of run main-1 is not one of c, cpp,"),
        ({"cpu_time_limit": 0.0009}, "cpu_time_limit of run main-1 is under a milli"),
        ({"wall_time_limit": 0.0009}, "wall_time_limit of run main-1 is under a mill"),
        ({"memory_limit": 0.0005}, "memory_limit of run main-1 is under a kilobyte"),
    ],
)
def test_inputs_it_cannot_use_are_an_error(
    tmp_path: Path, inputs: dict[str, Any], message: str
) -> None:
    """Anything that stops the primitive working is `error` alone, in one
    sentence; `1e999` is a number Python reads as infinity."""
    written(tmp_path, **inputs)
    assert message in step_error(tmp_path)


def test_an_input_that_does_not_hold_is_named_with_its_run(tmp_path: Path) -> None:
    written(tmp_path, data={"a b": Task("2/data/input")})
    assert step_error(tmp_path) == (
        "the input named data of run main-1 names an item 'a b', not a plain name"
    )


def test_a_program_alone_needs_only_its_source_and_language(tmp_path: Path) -> None:
    batch_inputs(tmp_path, "", [("main-1", "")], None, None)
    (read,) = prepared(tmp_path)
    (program,) = read.programs
    assert read.form == "one"
    assert (program.memory_limit, program.cpu_limit) == (256, 2)


def test_every_input_is_read(tmp_path: Path) -> None:
    """A run's program, one item or several, files and folders, its language,
    entry, data, manifest and limits are read as given."""
    runs = batch_ports(tmp_path, "", [("main-1", "")], cpu_time_limit=2, manifest=SCORE)
    (tmp_path / TASK / "harness.py").write_text("")
    runs[0][1]["program"] = [Task("harness.py"), Task("1/source/")]
    runs[0][1].update(entry=" harness.py ", wall_time_limit=3)
    write_step(tmp_path, runs)
    (read,) = prepared(tmp_path)
    (program,) = read.programs
    task = tmp_path / TASK
    assert program.source.program == (task / "harness.py", task / "1" / "source")
    assert (program.source.language, program.source.entry) == ("python", "harness.py")
    assert program.data == {"input": task / "2/data/input"}
    assert program.manifest is not None and set(program.manifest) == {"score"}
    assert (program.cpu_time_limit, program.wall_time_limit) == (2, 3)
    assert program.memory_limit == 64


def test_a_data_item_may_be_a_folder(tmp_path: Path) -> None:
    """Under any name, `stdin` too."""
    written(tmp_path, data={"input": Task("2/data/input"), "stdin": Task("1/source/")})
    (read,) = prepared(tmp_path)
    assert read.programs[0].data == {
        "input": tmp_path / TASK / "2/data/input",
        "stdin": tmp_path / TASK / "1/source",
    }


def test_one_program_item_is_read_as_a_list_of_one(tmp_path: Path) -> None:
    written(tmp_path)
    (read,) = prepared(tmp_path)
    assert read.programs[0].source.program == (tmp_path / TASK / "1/source",)


def test_inputs_given_alone_are_one_item(tmp_path: Path) -> None:
    """A step the backend does once gives its inputs alone, not per run:
    they are read as one item, marked to be answered alone."""
    write_step(tmp_path, batch_ports(tmp_path, "", [("main-1", "")]), batched=False)
    (read,) = prepared(tmp_path)
    assert (read.run, read.number, read.form, read.alone) == (
        inputs.ALONE_RUN,
        1,
        "one",
        True,
    )


@pytest.mark.parametrize("run", ["main/1", "main.1", "", "x" * 256])
def test_a_run_is_named_by_a_run_id(tmp_path: Path, run: str) -> None:
    """Each item names one run, by an id of letters, digits, `_` and `-`."""
    write_step(tmp_path, [(run, ports) for _, ports in written(tmp_path)])
    assert "is not a run id" in step_error(tmp_path)


@pytest.mark.parametrize("name", [".", ".hidden", "", "a b"])
def test_data_it_cannot_use_is_an_error(tmp_path: Path, name: str) -> None:
    written(tmp_path, data={name: Task("2/data/input")})
    assert f"an item {name!r}, not a plain name" in step_error(tmp_path)


@pytest.mark.parametrize(
    ("given", "users"),
    [("60000-60009", range(60000, 60010)), ("10000-10000", range(10000, 10001))],
)
def test_the_box_users_are_the_steps_range(
    monkeypatch: pytest.MonkeyPatch, given: str, users: range
) -> None:
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, given)
    assert box.box_users() == users


@pytest.mark.parametrize(
    ("given", "message"),
    [
        (None, "UNICON_BOX_USERS is not set"),
        ("60000", "is not <first>-<last>"),
        ("60000-", "is not <first>-<last>"),
        (" 60000-60009", "is not <first>-<last>"),
        ("-1-5", "is not <first>-<last>"),
        ("9999-10005", "not a range within 10000 to 65000"),
        ("64999-65001", "not a range within 10000 to 65000"),
        ("60009-60000", "not a range within 10000 to 65000"),
    ],
)
def test_box_users_it_cannot_use_are_an_error(
    monkeypatch: pytest.MonkeyPatch, given: str | None, message: str
) -> None:
    if given is None:
        monkeypatch.delenv(box.BOX_USERS_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(box.BOX_USERS_VARIABLE, given)
    with pytest.raises(shared.PrimitiveError, match=re.escape(message)):
        box.box_users()


@pytest.mark.parametrize("first", ["0 0 4294967295", "  0   0 4294967295  ", ""])
def test_root_dockers_identity_map_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """The step's root is the machine's own where every user ID maps to
    itself, and exec does not start; nor where it cannot read the map."""
    uid_map = tmp_path / "uid_map"
    uid_map.write_text(f"{first}\n" if first else "")
    monkeypatch.setattr(box, "UID_MAP", uid_map)
    with pytest.raises(shared.PrimitiveError, match="machine's own root"):
        box.check_shape()


def test_root_docker_passes_with_the_development_switch_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A development stack lets root Docker through, and exec says so; any
    other value of the switch, or no map to read, is still refused."""
    uid_map = tmp_path / "uid_map"
    uid_map.write_text("0 0 4294967295\n")
    monkeypatch.setattr(box, "UID_MAP", uid_map)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv(box.DEV_ROOT_DOCKER_VARIABLE, "1")
    box.check_shape()
    assert "WARNING" in capsys.readouterr().err
    monkeypatch.setattr(os, "geteuid", lambda: 65532)
    with pytest.raises(shared.PrimitiveError, match="runs as root"):
        box.check_shape()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv(box.DEV_ROOT_DOCKER_VARIABLE, "yes")
    with pytest.raises(shared.PrimitiveError, match="machine's own root"):
        box.check_shape()
    monkeypatch.setenv(box.DEV_ROOT_DOCKER_VARIABLE, "1")
    uid_map.write_text("")
    with pytest.raises(shared.PrimitiveError, match="machine's own root"):
        box.check_shape()


def test_a_rootless_map_passes_as_root_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid_map = tmp_path / "uid_map"
    uid_map.write_text(
        "         0       1000          1\n         1     100000      65536\n"
    )
    monkeypatch.setattr(box, "UID_MAP", uid_map)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    box.check_shape()
    monkeypatch.setattr(os, "geteuid", lambda: 65532)
    with pytest.raises(shared.PrimitiveError, match="runs as root"):
        box.check_shape()


def test_on_root_docker_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole batch is an error, before any of the step is touched."""
    uid_map = tmp_path / "uid_map"
    uid_map.write_text("0 0 4294967295\n")
    monkeypatch.setattr(box, "UID_MAP", uid_map)
    monkeypatch.setenv("UNICON_TEST_LOCK", str(FIXTURE))
    monkeypatch.setattr(cache, "CACHE", tmp_path)
    monkeypatch.setenv(cache.CAP_VARIABLE, CACHE_CAP_BYTES)
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, BOX_USERS)
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, STEP_MEMORY_MB)

    def touched() -> None:
        raise AssertionError("the cgroup was set up")

    monkeypatch.setattr(box, "set_up_cgroup", touched)
    work = tmp_path / "work"
    binary = "print(1)\n"
    batch_inputs(work, binary, [("main-1", "")])
    stepped(work)
    result = json.loads((work / "outputs.json").read_text())
    assert set(result) == {"schema_version", "error"}
    assert "machine's own root" in result["error"]
    assert not (work / "out").exists()


def box_user_processes() -> list[int]:
    """The processes of the tests' box users that are left, from /proc."""
    first, last = (int(user) for user in BOX_USERS.split("-"))
    found = []
    for entry in Path("/proc").iterdir():
        try:
            status = (entry / "status").read_text()
        except OSError:
            continue
        uids = next(line for line in status.splitlines() if line.startswith("Uid:"))
        if first <= int(uids.split()[1]) <= last:
            found.append(int(entry.name))
    return found


def test_standard_input_is_empty(run: Any, tmp_path: Path) -> None:
    """Standard input is `/dev/null`, even beside a data file named `stdin`."""
    data = {"main-1": {"stdin": b"hidden\n"}}
    outputs = by_run(run([("main-1", "stdin\n")], data=data))["main-1"]
    assert outputs["ended"] == "finished"
    assert printed(tmp_path / "work", outputs) == "'' True\n"


def test_data_is_under_data_by_name_and_cannot_be_written(
    run: Any, tmp_path: Path
) -> None:
    """The program sees exactly its data files under `/data`, by their names,
    `input` among them, readable and not writable, and each run only its
    own."""
    data = {
        "main-1": {"answer": b"42\n", "grid.txt": b"..#\n"},
        "main-2": {"answer": b"7\n", "grid.txt": b"#\n"},
    }
    items = [("main-1", "named\nanswer\n"), ("main-2", "named\n")]
    outputs = by_run(run(items, data=data))
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        "answer 0o444 3 42",
        "grid.txt 0o444 4 ..#",
        "input 0o444 13 named",
        "answer",
        "ro True",
        f"refused answer {errno.EROFS}",
    ]
    assert printed(tmp_path / "work", outputs["main-2"]).splitlines() == [
        "answer 0o444 2 7",
        "grid.txt 0o444 2 #",
        "input 0o444 6 named",
        "ro True",
    ]


def test_a_program_of_two_items_imports_one_from_the_other(
    boxes: None, tmp_path: Path
) -> None:
    """A harness and the code it imports, given as two items, are put in one
    folder and run from the one start."""
    work = tmp_path / "work"
    harness = (
        'import solution\nif __name__ == "__main__":\n    print(solution.answer())\n'
    )
    runs = batch_ports(work, {"grader.py": harness}, [("main-1", "")])
    (work / TASK / "contestant").mkdir()
    (work / TASK / "contestant" / "solution.py").write_text(
        "def answer():\n    return 7\n"
    )
    runs[0][1]["program"] = [Task("1/source/"), Task("contestant/solution.py")]
    write_step(work, runs)
    stepped(work)
    outputs = by_run(json.loads((work / "outputs.json").read_text()))["main-1"]
    assert outputs["ended"] == "finished"
    assert printed(work, outputs) == "7\n"


SQUARED = """
def square(value):
    return value * value


if __name__ == "__main__":
    with {pool} as pool:
        print(list(pool.map(square, [1, 2, 3])))
"""
FROM_ITS_FOLDER = {
    "pool": (
        "main.py",
        "from multiprocessing import Pool\n" + SQUARED.format(pool="Pool(2)"),
        "[1, 4, 9]\n",
    ),
    "executor": (
        "app/main.py",
        "from concurrent.futures import ProcessPoolExecutor\n"
        + SQUARED.format(pool="ProcessPoolExecutor(2)"),
        "[1, 4, 9]\n",
    ),
    "file": (
        "app/main.py",
        "from pathlib import Path\n"
        'print(Path(__file__).with_name("beside.txt").read_text())\n',
        "read\n",
    ),
    "import": (
        "app/main.py",
        "import sys\nimport beside\nprint(beside.WORD, sys.path[0])\n"
        'print([path for path in sys.path[1:] if not path.startswith("/env/lib/")])\n',
        "imported /box/program/app\n[]\n",
    ),
    "traceback": (
        "app/main.py",
        "import traceback\ntry:\n    1 / 0\nexcept ZeroDivisionError:\n"
        '    print(traceback.format_exc().split("\\n")[1:3])\n',
        "['  File \"/box/program/app/main.py\", line 3, in <module>', '    1 / 0']\n",
    ),
}
"""A Python program's entry, its code, and what it prints when it runs as
`python3 <entry>` runs it, with `beside.py` and `beside.txt` beside it."""


@pytest.mark.parametrize("language", ["python", "ipynb"])
@pytest.mark.parametrize("case", sorted(FROM_ITS_FOLDER))
def test_python_runs_from_its_own_folder(
    boxes: None, tmp_path: Path, case: str, language: str
) -> None:
    """A program or notebook may start processes that run its file again,
    open a file beside it and import a module beside it. It imports from
    nowhere else but its toolchain."""
    entry, code, expected = FROM_ITS_FOLDER[case]
    if language == "ipynb":
        entry = entry.replace(".py", ".ipynb")
        expected = expected.replace(".py", ".ipynb").replace("line 3", "line 5")
        cell = {"cell_type": "code", "source": code}
        code = json.dumps({"nbformat": 4, "cells": [cell]})
    folder = PurePosixPath(entry).parent
    source = {
        entry: code,
        str(folder / "beside.py"): 'WORD = "imported"\n',
        str(folder / "beside.txt"): "read",
    }
    runs = batch_ports(tmp_path, source, [("main-1", "")], language=language)
    runs[0][1]["entry"] = entry
    write_step(tmp_path, runs)
    assert stepped(tmp_path) == 0
    outputs = by_run(json.loads((tmp_path / "outputs.json").read_text()))["main-1"]
    assert (outputs["ended"], printed(tmp_path, outputs)) == ("finished", expected)


def test_a_run_cannot_change_its_data_for_a_later_run(
    boxes: None, tmp_path: Path
) -> None:
    """Data is bound read-only, so a run can neither make it writable nor
    remove it; the next run that names the same file under `in/` gets it
    whole."""
    work = tmp_path / "work"
    items = [("main-1", "spoil\n"), ("main-2", "named\n")]
    runs = batch_ports(work, PROGRAM, items)
    (work / TASK / "shared").mkdir()
    (work / TASK / "shared" / "answer").write_text("42\n")
    for _, ports in runs:
        ports["data"]["answer"] = Task("shared/answer")
    write_step(work, runs)
    stepped(work)
    outputs = by_run(json.loads((work / "outputs.json").read_text()))
    assert printed(work, outputs["main-1"]).splitlines() == [
        f"refused {errno.EROFS}",
        f"refused {errno.EROFS}",
        f"refused {errno.EROFS}",
        "spoiled",
    ]
    assert printed(work, outputs["main-2"]).splitlines() == [
        "answer 0o444 3 42",
        "input 0o444 6 named",
        "ro True",
    ]
    assert (work / TASK / "shared" / "answer").read_text() == "42\n"


def built_as(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    """Have every source compile to a program holding `content`, as no
    compiler of exec's writes, to see what exec makes of it."""

    def build(
        program: tuple[Path, ...],
        language: str,
        entry: str | None,
        work: Path,
        *,
        toolchain: Toolchain,
    ) -> Built:
        work.mkdir()
        (work / "program").write_bytes(content)
        return Built("", work / "program")

    monkeypatch.setattr(programs, "build", build)


def test_every_outcome(run: Any, tmp_path: Path) -> None:
    """One batch reaches each outcome, keeps each output and measures each run,
    answering in the batch's order under each item's run, with each output
    under the item's place in the batch, and leaves no box behind.
    """
    runs = ["samples-ok", "main-spin", "main-sleep", "main-grow", "main-fail"]
    cases = ["double\n21\n", "spin\n", "sleep\n", "grow\n", "fail\n"]
    items = list(zip(runs, cases, strict=True))
    result = run(items, cpu_time_limit=0.5, memory_limit=64)
    outputs = by_run(result)
    assert [entry["run"] for entry in result["batch"]] == runs
    assert {run: entry["ended"] for run, entry in outputs.items()} == {
        "samples-ok": "finished",
        "main-spin": "time_limit",
        "main-sleep": "time_limit",
        "main-grow": "memory_limit",
        "main-fail": "crashed",
    }
    assert {run: entry["outcome"] for run, entry in outputs.items()} == {
        "samples-ok": "finished",
        "main-spin": "unfinished",
        "main-sleep": "unfinished",
        "main-grow": "unfinished",
        "main-fail": "unfinished",
    }
    work = tmp_path / "work"
    assert [entry["output"]["folder"] for entry in outputs.values()] == [
        f"out/{number}/output" for number in range(1, 6)
    ]
    assert printed(work, outputs["samples-ok"]) == "42\n"
    assert printed(work, outputs["main-fail"]) == "partial\n"
    for entry in outputs.values():
        assert set(entry) == {
            "log",
            "output",
            "time_ms",
            "wall_time_ms",
            "memory_kb",
            "ended",
            "outcome",
        }
        assert isinstance(entry["time_ms"], int)
        assert isinstance(entry["wall_time_ms"], int)
        assert isinstance(entry["memory_kb"], int)
        assert entry["memory_kb"] > 0
    assert outputs["main-grow"]["memory_kb"] >= 64 * 1024
    assert outputs["samples-ok"]["memory_kb"] < 64 * 1024
    assert not os.path.ismount(box.BOX_ROOT / str(programs.BOX) / "box")
    assert not (box.BOX_ROOT / str(programs.BOX)).exists()


def test_a_run_stopped_at_its_time_limit_reports_the_cpu_it_used(
    run: Any,
) -> None:
    """Stopped by the CPU limit or by the wall clock, a run reports the CPU
    it used, at least the limit when that stopped it and next to none when
    it slept, and the wall time it took.
    """
    items = [("main-spin", "spin\n"), ("main-sleep", "sleep\n")]
    outputs = by_run(run(items, cpu_time_limit=0.3))
    assert outputs["main-spin"]["ended"] == "time_limit"
    assert outputs["main-sleep"]["ended"] == "time_limit"
    assert 300 <= outputs["main-spin"]["time_ms"] < 1300
    assert outputs["main-sleep"]["time_ms"] < 300
    assert 1600 <= outputs["main-sleep"]["wall_time_ms"] < 3000


def test_a_wall_limit_alone_stops_a_run_and_leaves_its_cpu_uncapped(
    run: Any,
) -> None:
    """With only a wall limit, a run that sleeps past it is stopped there,
    and one that spins is stopped by it too, though no CPU limit holds it."""
    items = [("main-sleep", "sleep\n"), ("main-spin", "spin\n")]
    outputs = by_run(run(items, cpu_time_limit=None, wall_time_limit=3))
    for entry in outputs.values():
        assert entry["ended"] == "time_limit"
        assert 3000 <= entry["wall_time_ms"] < 4000
    assert outputs["main-sleep"]["time_ms"] < 500
    default = declaration()["inputs"]["cpu_time_limit"]["default"]
    assert outputs["main-spin"]["time_ms"] > default * 1000


def test_no_time_limit_is_a_cpu_limit_of_two_seconds(run: Any) -> None:
    outputs = by_run(run([("main-spin", "spin\n")], cpu_time_limit=None))
    assert outputs["main-spin"]["ended"] == "time_limit"
    assert 2000 <= outputs["main-spin"]["time_ms"] < 3000


def test_a_cpu_limit_above_the_wall_limit_is_stopped_by_the_wall(run: Any) -> None:
    outputs = by_run(
        run([("main-spin", "spin\n")], cpu_time_limit=5, wall_time_limit=0.5)
    )
    assert outputs["main-spin"]["ended"] == "time_limit"
    assert 500 <= outputs["main-spin"]["wall_time_ms"] < 1500


def test_output_over_the_limit(run: Any, tmp_path: Path) -> None:
    """Printing too much is an output limit, and only the first 1 MB is kept,
    so a step whose every run does it still uploads little. The output goes to
    exec through a pipe, so 32 MB of it costs a 64 MB box nothing of its
    memory."""
    result = run([("main-flood", "flood\n")], cpu_time_limit=10, memory_limit=64)
    outputs = by_run(result)["main-flood"]
    assert outputs["ended"] == "output_limit"
    assert outputs["memory_kb"] < 32 * 1024
    output = tmp_path / "work" / "out" / "1" / "output"
    assert (output / "stdout").stat().st_size == shared.KEPT_OVER_LIMIT


def test_processes_left_behind_are_killed(run: Any) -> None:
    """A process a run leaves behind, even in its own session, goes with the
    box's PID namespace when the program ends."""
    started = time.monotonic()
    result = run([("main-linger", "linger\n")])
    assert by_run(result)["main-linger"]["ended"] == "finished"
    assert time.monotonic() - started < 10
    assert box_user_processes() == []


def test_runs_write_only_their_own_box(run: Any, tmp_path: Path) -> None:
    """A run cannot name the working directory; its `/tmp` is its box's own,
    not the container's."""
    work = tmp_path / "work"
    outputs = by_run(run([("main-escape", f"escape\n{work}\n")]))
    assert printed(work, outputs["main-escape"]).splitlines() == [
        f"refused {work}/escaped 2",
        f"refused {work}/env.json 2",
        "wrote /tmp/escaped",
        "cwd ['here']",
    ]
    assert not Path("/tmp/escaped").exists()


def test_a_run_that_signals_the_box_keeper_is_refused(run: Any, tmp_path: Path) -> None:
    """The program's parent is isolate's, outside its user, so killing it is
    refused, and the run crashes, never an error of the step.
    """
    result = run([("main-parricide", "parricide\n"), ("main-ok", "double\n21\n")])
    outputs = by_run(result)
    assert outputs["main-parricide"]["ended"] == "crashed"
    assert outputs["main-ok"]["ended"] == "finished"
    said = printed(tmp_path / "work", outputs["main-parricide"]).splitlines()
    assert said == [f"refused {errno.EPERM}"]


def test_a_run_that_tries_to_stop_its_parent_is_still_ended_on_time(run: Any) -> None:
    started = time.monotonic()
    result = run([("main-freeze", "freeze\n")], cpu_time_limit=0.5)
    elapsed = time.monotonic() - started
    assert by_run(result)["main-freeze"]["ended"] == "time_limit"
    assert elapsed < 4


def test_work_in_a_child_counts_against_the_time_limit(run: Any) -> None:
    """A child the binary never waits for still spends the run's time."""
    result = run([("main-hidden-work", "hidden-work\n")], cpu_time_limit=0.5)
    outputs = by_run(result)
    assert outputs["main-hidden-work"]["ended"] == "time_limit"
    assert outputs["main-hidden-work"]["time_ms"] >= 500


def test_memory_in_a_child_counts_against_the_memory_limit(run: Any) -> None:
    result = run([("main-hidden-memory", "hidden-memory\n")], memory_limit=64)
    outputs = by_run(result)
    assert outputs["main-hidden-memory"]["ended"] == "memory_limit"
    assert outputs["main-hidden-memory"]["memory_kb"] >= 64 * 1024


def test_memory_spread_over_processes_is_added_up(run: Any) -> None:
    """Two processes that each hold 40 MB of their own at the same moment are
    over a 64 MB limit together, though each alone is under it.
    """
    result = run([("main-split", "split-memory\n")], cpu_time_limit=3, memory_limit=64)
    outputs = by_run(result)
    assert outputs["main-split"]["ended"] == "memory_limit"
    assert outputs["main-split"]["memory_kb"] >= 64 * 1024


def test_a_forked_child_is_not_charged_again_for_what_it_shares(run: Any) -> None:
    """A child forked from a binary holding 40 MB, which touches nothing of its
    own, costs the run almost nothing: the pages it shares with its parent
    count once, not once in each process.
    """
    items = [("main-alone", "hold-memory\n"), ("main-shared", "shared-memory\n")]
    outputs = by_run(run(items, cpu_time_limit=3, memory_limit=64))
    alone, shared = outputs["main-alone"], outputs["main-shared"]
    assert alone["ended"] == "finished"
    assert shared["ended"] == "finished"
    assert alone["memory_kb"] > 40 * 1024
    assert shared["memory_kb"] < alone["memory_kb"] + 16 * 1024


def test_memory_held_and_memory_in_a_child_read_as_held(run: Any) -> None:
    """A program holding 40 MB reads within 10% of 40 MB over one holding
    nothing, its interpreter's own; a child holding 40 MB counts the same.
    """
    items = [
        ("main-base", "double\n21\n"),
        ("main-alone", "hold-memory\n"),
        ("main-child", "child-memory\n"),
    ]
    outputs = by_run(run(items, cpu_time_limit=3, memory_limit=128))
    base = outputs["main-base"]["memory_kb"]
    for test in ("main-alone", "main-child"):
        assert outputs[test]["ended"] == "finished"
        held = outputs[test]["memory_kb"] - base
        assert abs(held - 40 * 1024) <= 4 * 1024, (test, held)


def read_outside_the_step(path: Path) -> None:
    """Read `path` into the page cache from a process in a cgroup of its own
    beside the step's, removed after; the pages stay charged above it."""
    reader = box.CGROUP / "reader"
    reader.mkdir()
    try:
        subprocess.run(
            ["sh", "-c", f'echo $$ > {reader / "cgroup.procs"} && cat "$0"', path],
            stdout=subprocess.DEVNULL,
            check=True,
        )
    finally:
        reader.rmdir()


def pages_reclaimed() -> int:
    """How many pages `kswapd` has taken back since boot. The kernel runs it
    when the whole machine is short of free memory; a cgroup at its limit,
    such as the step's, loses its pages without it."""
    text = Path("/proc/vmstat").read_text()
    return int(dict(line.split() for line in text.splitlines())["pgsteal_kswapd"])


@pytest.fixture
def counts_lines(boxes: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have every program be `wc`, which reads its whole input and runs from
    files too small to matter. A Python program's box is also charged for the
    interpreter's own files when the kernel has dropped them, 8 MB and more,
    which would read here as its data."""
    given = programs.Compiled.command
    counts = ["/usr/bin/wc", "-l", f"{box.DATA}/input"]

    def command(*arguments: Any) -> box.Command:
        return replace(given(*arguments), run=counts)

    monkeypatch.setattr(programs.Compiled, "command", command)


def write_large_input(path: Path, megabytes: int) -> int:
    """Write `megabytes` of random bytes to `path` and to disk, out of the
    page cache, and return how many lines they are."""
    lines = 0
    with path.open("wb") as stream:
        for _ in range(megabytes):
            block = os.urandom(2**20)
            lines += block.count(b"\n")
            stream.write(block)
        stream.flush()
        os.fsync(stream.fileno())
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return lines


def check_data_not_charged(work: Path, lines: dict[str, int], reclaimed: int) -> None:
    """Each run in `lines` read its whole input and was charged no more than
    `main-base`, but for 8 MB. `reclaimed` is `pages_reclaimed()` from before
    the step: exec cannot keep data in the cache of a machine short of memory,
    so there a run charged for it is a skip."""
    outputs = by_run(json.loads((work / "outputs.json").read_text()))
    base = outputs["main-base"]["memory_kb"]
    for run, count in lines.items():
        assert outputs[run]["ended"] == "finished"
        assert printed(work, outputs[run]) == f"{count} {box.DATA}/input\n"
        memory = outputs[run]["memory_kb"]
        over = memory >= base + 8 * 1024
        if over and (taken := pages_reclaimed() - reclaimed):
            pytest.skip(
                "the machine ran short of free memory during the step: the kernel "
                f"took {taken} pages back, and {run} took {memory} KB, not {base}"
            )
        assert not over, (run, memory, base)


@pytest.mark.parametrize("cached", [False, True], ids=["cold", "cached"])
def test_reading_a_large_input_is_not_charged_to_the_box(
    counts_lines: None, tmp_path: Path, cached: bool
) -> None:
    """A program that reads a 200 MB input and holds little is not charged
    the file's page cache, whether the file was on disk only or in memory
    already: exec reads each data file just before its box starts, so the
    box finds it in the cache. In memory already means read by another process
    in a cgroup of its own beside the step's, as a job's checkout is."""
    work = tmp_path / "work"
    items = [("main-base", "double\n21\n"), ("main-read", "")]
    batch_inputs(work, PROGRAM, items, cpu_time_limit=5, memory_limit=64)
    large = work / TASK / "3" / "data" / "input"
    lines = write_large_input(large, 200)
    if cached:
        read_outside_the_step(large)
    reclaimed = pages_reclaimed()
    stepped(work)
    check_data_not_charged(work, {"main-read": lines}, reclaimed)


@pytest.mark.parametrize(
    "sizes", [(160, 160, 160), (400,)], ids=["together", "one-item"]
)
def test_the_data_of_each_item_is_read_just_before_its_box(
    counts_lines: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sizes: tuple[int, ...],
) -> None:
    """Items whose data pass the step's memory, together or one item's alone:
    each item's data is read just before its own box, outside the step's
    cgroup, so the step's cap never drops one item's pages before its box
    reads them, and no box is charged its data."""
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, "384")
    work = tmp_path / "work"
    reads = [f"main-read-{n}" for n in range(len(sizes))]
    items = [("main-base", "double\n21\n"), *((run, "") for run in reads)]
    batch_inputs(work, PROGRAM, items, cpu_time_limit=5, memory_limit=64)
    lines = {
        run: write_large_input(work / TASK / str(number) / "data" / "input", size)
        for number, (run, size) in enumerate(zip(reads, sizes, strict=True), start=3)
    }
    reclaimed = pages_reclaimed()
    stepped(work)
    check_data_not_charged(work, lines, reclaimed)


def test_a_native_binary_the_kernel_will_not_run_crashes(
    boxes: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built_as(monkeypatch, b"\x7fELF" + bytes(60))
    batch_inputs(tmp_path, "", [("main-1", "")], language="c")
    stepped(tmp_path)
    result = json.loads((tmp_path / "outputs.json").read_text())
    outputs = by_run(result)["main-1"]
    assert outputs["ended"] == "crashed"
    assert outputs["time_ms"] < 100


def test_a_json_file_is_written_whole_past_a_planted_link(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("untouched")
    (tmp_path / "outputs.json.partial").symlink_to(target)
    report.write_json(tmp_path / "outputs.json", {"schema_version": 5})
    assert target.read_text() == "untouched"
    assert not (tmp_path / "outputs.json").is_symlink()
    assert json.loads((tmp_path / "outputs.json").read_text()) == {"schema_version": 5}


def test_a_run_reads_neither_another_runs_files_nor_the_steps(
    run: Any, tmp_path: Path
) -> None:
    """A later run cannot name an earlier run's output or input, the step's
    own files, or the working directory, so nothing one test leaves reaches
    the next; the system's files it can read.
    """
    work = str(tmp_path / "work")
    result = run([("main-first", "double\n21\n"), ("main-peek", peek_input(work))])
    outputs = by_run(result)
    assert outputs["main-peek"]["ended"] == "finished"
    assert printed(tmp_path / "work", outputs["main-first"]) == "42\n"
    lines = printed(tmp_path / "work", outputs["main-peek"]).splitlines()
    assert lines == peeked(work)


def test_a_connection_out_fails(run: Any, tmp_path: Path) -> None:
    """A box has a network namespace of its own with no way out, so a
    connection out fails though the container has a network;
    a Unix socket, which Java and Python use, works. io_uring and the
    kernel's keyrings are refused, io_uring and `keyctl` by isolate's
    filter and the keyrings by the box launcher's."""
    outputs = by_run(run([("main-1", "sockets\n")]))
    assert outputs["main-1"]["ended"] == "finished"
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        f"connect AF_INET {errno.ENETUNREACH}",
        f"connect AF_INET6 {errno.ENETUNREACH}",
        "socketpair AF_UNIX True",
        f"io_uring_setup {errno.ENOSYS}",
        f"add_key {errno.ENOSYS}",
        f"request_key {errno.ENOSYS}",
        f"keyctl {errno.ENOSYS}",
    ]


def test_a_key_one_run_adds_is_not_there_for_the_next(run: Any, tmp_path: Path) -> None:
    """The keyrings are not namespaced: a key added to the box user's own
    keyring would outlive the box. A run can add none, and the next finds
    none, nor lists one in /proc/keys."""
    outputs = by_run(run([("main-add", "sockets\n"), ("main-find", "find-key\n")]))
    assert printed(tmp_path / "work", outputs["main-find"]).splitlines() == [
        f"request_key {errno.ENOSYS}",
        "listed False",
    ]


def test_a_run_can_watch_no_file(run: Any, tmp_path: Path) -> None:
    """A file boxes share, such as an environment's, is one inode in every
    box that binds it, so a watch on it would see another grading open it:
    the box launcher's filter refuses inotify and fanotify, as isolate
    refuses F_NOTIFY."""
    outputs = by_run(run([("main-1", "notify\n")]))
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        "inotify_init ENOSYS",
        "inotify_init1 ENOSYS",
        "fanotify_init ENOSYS",
    ]


def test_a_run_can_neither_drop_nor_ask_for_a_files_pages(
    run: Any, tmp_path: Path
) -> None:
    """A file boxes share is one set of pages in the machine's memory, and
    its names one set too: the box launcher's filter refuses the calls that
    drop them, move them, or say which are there."""
    outputs = by_run(run([("main-1", "shared-pages\n")]))
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        "fadvise64 ENOSYS",
        "cachestat ENOSYS",
        "preadv2 ENOSYS",
        "io_setup ENOSYS",
        "openat2 ENOSYS",
        "mbind ENOSYS",
        "move_pages ENOSYS",
        "migrate_pages ENOSYS",
    ]


def test_a_run_can_load_nothing_into_the_kernel(run: Any, tmp_path: Path) -> None:
    """A machine whose kernel allows bpf to any user would let a run hand it
    code: the box launcher's filter refuses the call whatever the machine
    allows."""
    outputs = by_run(run([("main-1", "bpf\n")]))
    assert printed(tmp_path / "work", outputs["main-1"]) == "bpf ENOSYS\n"


def test_a_run_can_neither_lock_a_shared_file_nor_open_a_socket_out_of_its_box(
    run: Any, tmp_path: Path
) -> None:
    """Every box sees the locks on a file boxes share, and no box has vsock
    sockets of its own: both are refused also where the argument has bits set
    that the kernel does not read."""
    outputs = by_run(run([("main-1", "shared-calls\n")]))
    commands = ("F_SETLK", "F_SETLKW", "F_OFD_SETLK", "F_OFD_SETLKW")
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        line
        for high in (0, 1 << 32)
        for line in (
            f"AF_VSOCK {high} EAFNOSUPPORT",
            *(f"{name} {high} EPERM" for name in (*commands, "F_SETLEASE", "F_NOTIFY")),
        )
    ]


def test_what_a_run_brings_into_memory_goes_with_its_box(
    run: Any, unread: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run reads pages of a file nothing had read, and looks up names no
    folder holds. The kernel would keep both, for a later box to find."""
    monkeypatch.setattr(programs, "read_ahead", lambda _: None)
    names = [f"/usr/lib/absent-{os.urandom(8).hex()}" for _ in range(64)]
    marks = "\n".join(["leave-marks", str(unread), *names])
    outputs = by_run(run([("main-1", marks)]))
    lines = printed(tmp_path / "work", outputs["main-1"]).split()
    assert int(lines[1]) > 100
    kept = pages_in_memory(unread), sum(map(remembered, names))
    assert kept == (0, 0)


def test_every_system_file_is_in_memory_before_the_first_box(
    run: Any, unread: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So no run is the first to read one, and the reads change nothing a
    later run could tell."""
    in_memory = []
    execute = programs.execute

    def looked(*given: Any) -> box.Run:
        in_memory.append(pages_in_memory(unread))
        return execute(*given)

    monkeypatch.setattr(programs, "execute", looked)
    run([("main-1", "double\n21\n")])
    assert in_memory == [unread.stat().st_size // mmap.PAGESIZE]


def test_the_toolchain_is_in_memory_before_the_first_box(
    run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a restart nothing of `/env` is in memory. The first run finds it
    there all the same, so it is measured as the next one is."""
    toolchain = [path for path in folder_for("python").rglob("*") if is_plain(path)]
    for path in toolchain:
        drop_from_memory(path)
    left_out = []
    execute = programs.execute

    def looked(*given: Any) -> box.Run:
        left_out.append(sum(pages_in_memory(path) == 0 for path in toolchain))
        return execute(*given)

    monkeypatch.setattr(programs, "execute", looked)
    outputs = by_run(run([("main-1", "double\n21\n"), ("main-2", "double\n21\n")]))
    assert left_out == [0, 0]
    first, second = (outputs[name]["memory_kb"] for name in ("main-1", "main-2"))
    assert abs(first - second) < 1024


def is_plain(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and path.stat().st_size > 0


@pytest.fixture
def unread(boxes: None) -> Iterator[Path]:
    """A system file of 32 MB that nothing has read, so it is on disk only."""
    path = Path("/usr/lib/unread/file")
    try:
        write_large_input(path, 32)
        yield path
    finally:
        path.unlink(missing_ok=True)


def drop_from_memory(path: Path) -> None:
    with path.open("rb") as stream:
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def pages_in_memory(path: Path) -> int:
    """How many of a file's pages the kernel holds, which it tells root."""
    libc = ctypes.CDLL(None, use_errno=True)
    size = path.stat().st_size
    found = (ctypes.c_ubyte * -(-size // mmap.PAGESIZE))()
    with path.open("rb") as stream:
        # A private mapping may be written, which ctypes needs for its address.
        with mmap.mmap(stream.fileno(), size, mmap.MAP_PRIVATE) as mapped:
            start = ctypes.addressof(ctypes.c_char.from_buffer(mapped))
            assert (
                libc.mincore(ctypes.c_void_p(start), ctypes.c_size_t(size), found) == 0
            )
    return sum(each & 1 for each in found)


def remembered(name: str) -> bool:
    """Whether the kernel holds what it found when `name`, which is absent,
    was looked up: openat2 with RESOLVE_CACHED looks no further."""
    libc = ctypes.CDLL(None, use_errno=True)
    how = (ctypes.c_uint64 * 3)(os.O_RDONLY, 0, 0x20)
    assert libc.syscall(437, -100, name.encode(), how, ctypes.c_size_t(24)) < 0
    return ctypes.get_errno() != errno.EAGAIN


def test_a_run_cannot_take_the_launchers_filter_off(run: Any, tmp_path: Path) -> None:
    """The box launcher's filter is on beside isolate's, under
    `no_new_privs`, with no capability. A run cannot clear `no_new_privs`,
    and a filter it loads allowing every call is one more filter, so the
    keyring and inotify calls stay refused, for it and for a process it
    starts."""
    outputs = by_run(run([("main-1", "filter\n")]))
    assert outputs["main-1"]["ended"] == "finished"
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        "clear no_new_privs EINVAL",
        "allow all done",
        "add_key ENOSYS",
        "inotify_init1 ENOSYS",
        "child inotify_init1 ENOSYS",
        "NoNewPrivs 1",
        "Seccomp 2",
        f"Seccomp_filters {filters_with(3)}",
        "CapPrm 0000000000000000",
        "CapEff 0000000000000000",
    ]


def test_a_run_that_crashes_leaves_no_core_file(run: Any, tmp_path: Path) -> None:
    """A limit of 1 byte is the only one the kernel holds to where the machine
    hands core files to a program, which a crash would wait for. A run
    cannot set 0, which would turn them on there."""
    outputs = by_run(run([("main-1", "core-limit\n")]))
    assert printed(tmp_path / "work", outputs["main-1"]).splitlines() == [
        "setrlimit EPERM",
        "prlimit64 EPERM",
        "1 1",
    ]


def test_nothing_one_run_leaves_is_there_for_the_next(run: Any, tmp_path: Path) -> None:
    """Files a run leaves in its working directory, its `/tmp` and
    `/dev/shm`, and a mark or a time it sets on its copy of the program, are
    gone for the next run, which finds a box of only its own program and
    working directory."""
    items = [
        ("main-leave", "leave-files\n"),
        ("main-mark", "mark\n"),
        ("main-find", "find-files\n"),
        ("main-read", "read-mark\n"),
    ]
    outputs = by_run(run(items))
    work = tmp_path / "work"
    assert printed(work, outputs["main-leave"]) == "left\n"
    assert printed(work, outputs["main-mark"]) == "marked\n"
    assert printed(work, outputs["main-find"]).splitlines() == [
        "left False",
        "/tmp/left False",
        "/dev/shm/left False",
        "box ['out', 'program', 'run', 'shm', 'tmp']",
    ]
    assert printed(work, outputs["main-read"]) == "no attribute\ntime fresh\n"


def test_a_fork_bomb_stops_at_the_process_limit(run: Any, tmp_path: Path) -> None:
    """A run stops at 128 processes of its box user, and the next run starts
    with none of them left."""
    items = [("main-bomb", "fork-bomb\n"), ("main-next", "double\n21\n")]
    outputs = by_run(run(items))
    assert printed(tmp_path / "work", outputs["main-bomb"]) == "stopped 11 True\n"
    assert printed(tmp_path / "work", outputs["main-next"]) == "42\n"
    assert box_user_processes() == []


@pytest.mark.parametrize("kind", ["shm", "msg", "sem"])
def test_a_run_finds_no_system_v_object_an_earlier_run_left(
    run: Any, tmp_path: Path, kind: str
) -> None:
    """Each box has an IPC namespace of its own, gone with it."""
    items = [
        ("main-leave", f"leave-sysv\n{kind} 3\n"),
        ("main-find", f"find-sysv\n{kind}\n"),
    ]
    outputs = by_run(run(items))
    assert printed(tmp_path / "work", outputs["main-leave"]) == f"made {kind} 3\n"
    assert printed(tmp_path / "work", outputs["main-find"]) == f"found {kind} 0\n"


def test_a_run_finds_no_posix_message_queue_an_earlier_run_left(
    run: Any, tmp_path: Path
) -> None:
    """A POSIX queue belongs to the IPC namespace too: a run may make one,
    and the next finds none."""
    outputs = by_run(run([("main-leave", "leave-mq\n"), ("main-find", "find-mq\n")]))
    assert printed(tmp_path / "work", outputs["main-leave"]) == "made 0\n"
    assert printed(tmp_path / "work", outputs["main-find"]) == f"none {errno.ENOENT}\n"


def test_a_box_cannot_open_a_block_device(run: Any, tmp_path: Path) -> None:
    """A privileged container's /dev holds the machine's devices; a box's
    /dev holds four devices and the standard links, so the machine's disks
    cannot even be named. One that is not privileged holds none."""
    devices = sorted(
        str(path)
        for path in Path("/dev").iterdir()
        if stat.S_ISBLK(path.stat().st_mode)
    )
    assert devices or UNPRIVILEGED, "a privileged container shows some"
    paths = " ".join([*devices[:4], "/dev/mem", "/dev/kmsg"])
    outputs = by_run(run([("main-1", f"devices\n{paths}\n")]))
    lines = printed(tmp_path / "work", outputs["main-1"]).splitlines()
    assert lines[0] == (
        "dev ['fd', 'null', 'random', 'shm', 'stderr', 'stdin', 'stdout', "
        "'urandom', 'zero']"
    )
    assert lines[1:] == [f"refused {path} {errno.ENOENT}" for path in paths.split()]


COMPLAINER = r"""
import ctypes, os, signal, subprocess, sys, threading, time
case = open("/data/input").read().strip()
sys.stdout.write("printed\n")
sys.stdout.flush()
if case == "input":
    input()
elif case == "warn":
    print("a warning", file=sys.stderr)
elif case == "flood":
    block = b"x" * (1 << 20)
    for _ in range(1024):
        os.write(2, block)
    os.write(2, b"\nthe last line\n")
elif case == "endless":
    while True:
        os.write(2, b"again and again\n")
elif case == "close":
    os.close(2)
    time.sleep(0.05)
elif case == "close-and-go-on":
    os.write(2, b"before\n")
    os.close(2)
    os.write(1, b"x" * 200_000)
elif case == "threads":
    def shout(name):
        for _ in range(2000):
            os.write(2, b"%d\n" % name)
    several = [threading.Thread(target=shout, args=(each,)) for each in range(8)]
    for each in several:
        each.start()
    for each in several:
        each.join()
    os.write(2, b"all done\n")
elif case == "children":
    for name in range(4):
        subprocess.run(["/bin/sh", "-c", f"echo child {name} >&2"])
elif case == "left-behind":
    if os.fork() == 0:
        while True:
            os.write(2, b"still here\n")
            time.sleep(0.01)
    time.sleep(0.05)
elif case == "segfault":
    os.write(2, b"about to\n")
    ctypes.string_at(0)
elif case == "bytes":
    os.write(2, b"\xff\x00\x1b[2J ok\n")
elif case == "reopen":
    with open("/dev/stderr", "w") as again:
        print("by its path", file=again)
elif case == "both":
    os.write(2, b"x" * 100_000)
    while True:
        os.write(1, b"y" * 65536)
"""


@pytest.fixture
def complain(boxes: None, tmp_path: Path) -> Any:
    def batch(*cases: str, **options: Any) -> dict[str, dict[str, Any]]:
        work = tmp_path / "work"
        batch_inputs(work, COMPLAINER, [(each, each) for each in cases], **options)
        assert stepped(work) == 0
        document = json.loads((work / "outputs.json").read_text(encoding="utf-8"))
        assert "error" not in document, document
        for outputs in by_run(document).values():
            assert printed(work, outputs).startswith("printed\n")
        return by_run(document)

    return batch


def test_what_a_program_wrote_to_standard_error_is_an_output(complain: Any) -> None:
    """Whether it crashed or not, and none when it wrote nothing. Only what
    the program itself wrote is there, and none of it in the compile log."""
    outputs = complain("input", "warn", "close")
    crashed = outputs["input"]
    assert crashed["ended"] == "crashed"
    assert crashed["stderr"] == (
        "Traceback (most recent call last):\n"
        '  File "/box/program/main.py", line 7, in <module>\n'
        "    input()\n"
        "    ~~~~~^^\n"
        "EOFError: EOF when reading a line\n"
    )
    assert (outputs["warn"]["ended"], outputs["warn"]["stderr"]) == (
        "finished",
        "a warning\n",
    )
    assert outputs["close"]["ended"] == "finished"
    assert "stderr" not in outputs["close"]
    assert {each["log"] for each in outputs.values()} == {""}


def test_a_flood_of_standard_error_costs_a_program_nothing_but_its_time(
    complain: Any,
) -> None:
    """1 GB is read as it comes: it fills no pipe, disk or memory, counts
    toward no output limit, and ends as the program does."""
    outputs = complain("warn", "flood")
    quiet, flood = outputs["warn"], outputs["flood"]
    assert flood["ended"] == "finished"
    assert re.search(r"^x+\n\[\d{10} bytes left out\]\nx+$", flood["stderr"], re.M)
    assert flood["stderr"].endswith("x\nthe last line\n")
    assert len(flood["stderr"]) < 4200
    # What is in the pipe, 64 KB and what the kernel is yet to count as freed,
    # is charged to the program.
    assert flood["memory_kb"] - quiet["memory_kb"] < 8192


def test_the_time_limit_holds_while_a_program_writes(complain: Any) -> None:
    outputs = complain("endless", cpu_time_limit=0.5)["endless"]
    assert outputs["ended"] == "time_limit"
    assert 500 <= outputs["time_ms"] < 900
    assert outputs["stderr"].endswith("n\n")


def test_the_output_limit_holds_whatever_went_to_standard_error(complain: Any) -> None:
    outputs = complain("both", cpu_time_limit=5)["both"]
    assert outputs["ended"] == "output_limit"
    assert " bytes left out]\n" in outputs["stderr"]
    assert outputs["stderr"].endswith("BrokenPipeError: [Errno 32] Broken pipe\n")


def test_standard_error_from_threads_children_and_what_is_left_behind(
    complain: Any,
) -> None:
    """A child still writing when the program ends does not keep the run."""
    outputs = complain("threads", "children", "left-behind", "close-and-go-on")
    assert {each["ended"] for each in outputs.values()} == {"finished"}
    assert outputs["threads"]["stderr"].endswith("\nall done\n")
    assert outputs["children"]["stderr"] == "".join(f"child {n}\n" for n in range(4))
    assert outputs["left-behind"]["stderr"].startswith("still here\n")
    assert outputs["left-behind"]["wall_time_ms"] < 2000
    assert outputs["close-and-go-on"]["stderr"] == "before\n"


def test_standard_error_of_a_signal_and_of_bytes_that_are_no_text(
    complain: Any,
) -> None:
    outputs = complain("segfault", "bytes", "reopen")
    assert outputs["segfault"]["ended"] == "crashed"
    assert outputs["segfault"]["stderr"] == "about to\n"
    assert outputs["bytes"]["stderr"] == "\ufffd\ufffd\ufffd[2J ok\n"
    assert outputs["reopen"]["stderr"] == "by its path\n"


def test_a_program_that_cannot_start_says_nothing_of_the_launchers(
    boxes: None,
) -> None:
    """The launcher starts every program, so its words would read as the
    program's own; the compiler's go in the log, where they help."""
    box.set_up_step(box.box_users(), box.step_memory_kb())
    limits = box.Limits(cpu=5, wall=5, memory_kb=64 * 1024, processes=4)
    for one_log, said in ((False, b""), (True, b"box-launch: /none: No such file")):
        command = box.Command(["/none"], {}, limits, "/box", one_log=one_log)
        with box.fresh_box(0, 64 * 1024) as made:
            program = made.start(command, "nothing")
            assert program.stdout.read().startswith(said)
            assert program.wait().returncode == 127
            assert made.stderr() == ""


def test_isolates_own_error_is_the_steps_and_never_a_programs_words(
    boxes: None, tmp_path: Path
) -> None:
    """isolate shares its standard error with the program, so what is there is
    taken for isolate's only when no program can have run."""
    reading, writing = os.pipe()
    os.write(writing, b"the hidden answer")
    os.close(writing)
    keeper: Any = subprocess.Popen(["sleep", "60"], stdout=subprocess.PIPE)
    program = box.Program(keeper, -1, Excerpt(reading), tmp_path, "the program")
    keeper.kill()
    with pytest.raises(shared.PrimitiveError) as raised:
        program.wait()
    assert str(raised.value) == (
        "isolate could not run the program: it was killed by signal 9 and said nothing"
    )


@pytest.mark.parametrize("folder", [".", "/tmp", "/dev/shm"])
def test_a_run_writing_past_its_memory_is_over_the_memory_limit(
    run: Any, folder: str
) -> None:
    """Every page a run writes to its box's tmpfs, its `/tmp` or `/dev/shm`
    is charged to its memory, so filling one ends at the memory limit, never
    the container's disk or memory."""
    outputs = by_run(run([("main-fill", f"fill\n{folder}\n")], memory_limit=64))
    assert outputs["main-fill"]["ended"] == "memory_limit"


@pytest.mark.parametrize("folder", [".", "/tmp", "/dev/shm"])
def test_a_run_making_too_many_files_is_over_the_memory_limit(
    run: Any, tmp_path: Path, folder: str
) -> None:
    """The box's tmpfs holds 60,000 files and folders, its `/tmp` and
    `/dev/shm` among them: a run making more is told `ENOSPC`, and exec,
    which finds none free after it, gives `memory_limit`; one that makes
    fewer is judged as ever."""
    items = [("main-many", f"files\n{folder}\n"), ("main-few", "folders\n1000\n")]
    outputs = by_run(run(items, cpu_time_limit=4, memory_limit=512))
    assert printed(tmp_path / "work", outputs["main-many"]) == "stopped 28 True\n"
    assert outputs["main-many"]["ended"] == "memory_limit"
    assert outputs["main-few"]["ended"] == "finished"


def test_a_tree_as_deep_as_the_box_holds_is_given_back(
    run: Any, tmp_path: Path
) -> None:
    """isolate gives the box's tree back to root after a run with a folder
    open at each level, so exec raises the stack and open-files limits it
    inherits: a run nesting folders until the box has no inode left ends
    `memory_limit`, and the batch goes on. The image test runs it under a
    low soft limit on open files."""
    items = [("main-deep", "nest\n"), ("main-next", "folders\n10\n")]
    outputs = by_run(run(items, cpu_time_limit=20, memory_limit=512))
    assert printed(tmp_path / "work", outputs["main-deep"]) == "nested 28 True\n"
    assert outputs["main-deep"]["ended"] == "memory_limit"
    assert outputs["main-next"]["ended"] == "finished"


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (resource.RLIMIT_STACK, "stack"),
        (resource.RLIMIT_NOFILE, "open files"),
    ],
)
def test_a_hard_limit_below_what_isolate_needs_stops_the_step(
    monkeypatch: pytest.MonkeyPatch, kind: int, name: str
) -> None:
    real = resource.getrlimit

    def low(asked: int) -> tuple[int, int]:
        return (1024, 1024) if asked == kind else real(asked)

    monkeypatch.setattr(resource, "getrlimit", low)
    monkeypatch.setattr(resource, "setrlimit", lambda *_: None)
    with pytest.raises(shared.PrimitiveError, match=f"hard limit on {name}, 1024"):
        box.raise_limits()


def test_the_soft_limits_isolate_inherits_are_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limits = {
        resource.RLIMIT_STACK: (8 << 20, resource.RLIM_INFINITY),
        resource.RLIMIT_NOFILE: (1024, 524288),
    }
    made: dict[int, tuple[int, int]] = {}
    monkeypatch.setattr(resource, "getrlimit", limits.__getitem__)
    monkeypatch.setattr(resource, "setrlimit", made.__setitem__)
    box.raise_limits()
    assert made == {
        resource.RLIMIT_STACK: (
            box.ISOLATE_STACK,
            resource.RLIM_INFINITY,
        ),
        resource.RLIMIT_NOFILE: (box.ISOLATE_OPEN_FILES, 524288),
    }


@pytest.mark.parametrize(
    ("code", "said", "told"),
    [
        (2, b"Cannot open directory d: Too many open files\n", "Cannot open directory"),
        (-11, b"", "killed by signal 11"),
        (2, b"  \n", "exited with code 2"),
    ],
)
def test_what_isolate_said_when_it_failed(code: int, said: bytes, told: str) -> None:
    assert told in box.isolate_said(code, said)


def exec_apart(work: Path, users: str, group: str) -> int:
    """Start exec over `work` in a child that is a step container of its own
    as far as exec can tell, in the tests' user namespace, as every step of
    a rootless Docker is: a cgroup namespace rooted at `group`, and its own
    mounts for the cgroup, `/run`, the box root and isolate's
    configuration. Return the child's process ID."""
    cgroup = box.CGROUP / group
    cgroup.mkdir(exist_ok=True)
    child = os.fork()
    if child:
        return child
    ended = 1
    try:
        (cgroup / "cgroup.procs").write_text(str(os.getpid()))
        os.unshare(os.CLONE_NEWNS | os.CLONE_NEWCGROUP)
        box.mount("none", Path("/"), None, (1 << 14) | (1 << 18), None)
        # The container's cgroup mount came from a more privileged mount
        # namespace and cannot be unmounted here, so a tmpfs goes over it
        # first, and the namespace's own cgroup over that.
        box.mount("tmpfs", box.CGROUP, "tmpfs", 0, None)
        box.mount("cgroup2", box.CGROUP, "cgroup2", 0, None)
        for folder in ("/run", "/var/local/lib", "/usr/local/etc"):
            box.mount("tmpfs", Path(folder), "tmpfs", 0, "mode=0755")
        os.environ[box.BOX_USERS_VARIABLE] = users
        stepped(work)
        ended = 0
    except BaseException:
        traceback.print_exc()
        raise
    finally:
        os._exit(ended)


def run_at_once(works: list[Path], users: tuple[str, str]) -> None:
    children = [
        exec_apart(work, given, f"apart-{number}")
        for number, (work, given) in enumerate(zip(works, users, strict=True))
    ]
    for child in children:
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
    for number in range(len(works)):
        cgroup = box.CGROUP / f"apart-{number}"
        for inner in ("step/isolate", "step/main", "step", "wipe", "data"):
            (cgroup / inner).rmdir()
        cgroup.rmdir()


def test_two_steps_of_one_machine_take_turns(boxes: None, tmp_path: Path) -> None:
    """A step has the machine's cache until its last program has ended, so no
    other changes the environment the program runs on."""
    box.set_up_step(box.box_users(), box.step_memory_kb())
    text = "import time\nprint(time.time())\ntime.sleep(1)\nprint(time.time())\n"
    works = [tmp_path / f"work-{number}" for number in range(2)]
    for work in works:
        batch_inputs(work, text, [("main-1", "")])
    run_at_once(works, ("60000-60000", "60100-60100"))
    spans = []
    for work in works:
        outputs = by_run(json.loads((work / "outputs.json").read_text()))["main-1"]
        started, ended = map(float, printed(work, outputs).split())
        spans.append((started, ended))
    first, second = sorted(spans)
    assert first[1] <= second[0]


@pytest.mark.parametrize(
    ("users", "apart"),
    [(("60000-60000", "60100-60100"), True), (("60000-60000", "60000-60000"), False)],
    ids=["distinct", "shared"],
)
def test_two_steps_at_once_share_a_process_count_only_on_the_same_users(
    boxes: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    users: tuple[str, str],
    apart: bool,
) -> None:
    """`RLIMIT_NPROC` counts each user's processes across the user
    namespace, every step of one rootless Docker, so two steps given
    distinct box users each fork up to their limit at once, and two given
    the same one share it."""
    # Steps of one machine take turns with its cache.
    monkeypatch.setattr(cache, "exclusive", contextlib.nullcontext)
    box.set_up_step(box.box_users(), box.step_memory_kb())
    binary = PROGRAM
    works = []
    for number in range(2):
        work = tmp_path / f"work-{number}"
        batch_inputs(work, binary, [("main-1", "fork-hold\n")], cpu_time_limit=2)
        works.append(work)
    run_at_once(works, users)
    forked = []
    for work in works:
        outputs = by_run(json.loads((work / "outputs.json").read_text()))["main-1"]
        forked.append(int(printed(work, outputs).split()[1]))
    if apart:
        assert min(forked) >= recipes.PROCESSES - 8, forked
    else:
        assert sum(forked) <= recipes.PROCESSES + 8, forked


def test_a_box_a_dead_step_left_mounted_does_not_stop_the_next(
    run: Any, tmp_path: Path
) -> None:
    """A step killed in the middle of an item leaves its box initialised and
    its tmpfs mounted; the next item unmounts it and starts afresh."""
    box.set_up_step(box.box_users(), box.step_memory_kb())
    box.isolate_box(programs.BOX, "--init")
    folder = box.BOX_ROOT / str(programs.BOX) / "box"
    box.mount("box-0", folder, "tmpfs", 0, "size=1m")
    (folder / "left").write_text("hidden answer")
    outputs = by_run(run([("main-find", "find-files\n")]))
    assert outputs["main-find"]["ended"] == "finished"
    assert "box ['out', 'program', 'run', 'shm', 'tmp']" in printed(
        tmp_path / "work", outputs["main-find"]
    )


def test_the_step_is_capped_at_the_memory_it_was_given(
    run: Any, tmp_path: Path
) -> None:
    """The step's cgroup, which holds exec's own processes and every box,
    is capped at the memory the planner gave the step, whatever its runs
    and their copies need within it: steps side by side in one slot stay
    within what the planner gave each."""
    files = {"main-1": {"data": b""}, "main-2": {"data": b"x" * (8 * 2**20)}}
    outputs = by_run(
        run([("main-1", "double\n21\n"), ("main-2", "double\n21\n")], data=files)
    )
    assert {each["ended"] for each in outputs.values()} == {"finished"}
    capped = (box.STEP_CGROUP / "memory.max").read_text()
    assert int(capped) == int(STEP_MEMORY_MB) * 2**20
    assert box.BOX_CGROUPS.parent == box.STEP_CGROUP
    assert str(os.getpid()) in (box.MAIN_CGROUP / "cgroup.procs").read_text()


def test_the_steps_memory_is_what_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, "640")
    assert box.step_memory_kb() == 640 * 1024


@pytest.mark.parametrize(
    ("given", "message"),
    [
        (None, "UNICON_STEP_MEMORY_MB is not set"),
        ("0", "is not a whole number of MB"),
        ("-512", "is not a whole number of MB"),
        ("512.5", "is not a whole number of MB"),
        (" 512", "is not a whole number of MB"),
        ("0512", "is not a whole number of MB"),
    ],
)
def test_a_steps_memory_it_cannot_use_is_an_error(
    monkeypatch: pytest.MonkeyPatch, given: str | None, message: str
) -> None:
    if given is None:
        monkeypatch.delenv(box.STEP_MEMORY_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, given)
    with pytest.raises(shared.PrimitiveError, match=re.escape(message)):
        box.step_memory_kb()


def test_a_step_that_cannot_be_set_up_runs_nothing(
    run: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(box, "STEP_CGROUP", Path("/proc/no-such/step"))
    result = run([("main-ok", "double\n21\n")])
    assert set(result) == {"schema_version", "error"}
    assert "could not be set up for its boxes" in result["error"]
    assert not (tmp_path / "work" / "out").exists()


def test_the_box_launchers_self_test_passes_in_a_box(boxes: None) -> None:
    box.set_up_step(box.box_users(), box.step_memory_kb())
    box.check_launcher()


@pytest.mark.parametrize(
    ("launcher", "told"),
    [
        ("/bin/false", "it exited with code 1"),
        ("/usr/bin/env", "--self-test"),
    ],
)
def test_a_box_launcher_that_fails_its_self_test_stops_the_step(
    run: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    launcher: str,
    told: str,
) -> None:
    """A launcher that cannot set its filter up would end every run as a
    crash, its message gone with the box's standard error: the
    step fails instead, saying what the launcher said, and no run starts."""
    monkeypatch.setattr(box, "LAUNCHER", launcher)
    result = run([("main-ok", "double\n21\n")])
    assert set(result) == {"schema_version", "error"}
    assert result["error"].startswith("the box launcher's self-test failed")
    assert told in result["error"]
    assert not (tmp_path / "work" / "out").exists()


def test_cleanup_that_fails_after_an_error_does_not_hide_it(
    boxes: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ran: list[bool] = []
    close_box = box.close_box

    def fail(*_: object) -> None:
        ran.append(True)
        raise shared.PrimitiveError("the first error")

    def fail_cleanup(number: int, folder: Path) -> None:
        if not ran:
            return close_box(number, folder)
        raise shared.PrimitiveError("the cleanup error")

    batch_inputs(
        tmp_path,
        "print(1)\n",
        [("main-1", "")],
    )
    monkeypatch.setattr(box, "check_launcher", lambda: None)
    monkeypatch.setattr(programs, "execute", fail)
    monkeypatch.setattr(box, "close_box", fail_cleanup)
    assert stepped(tmp_path) == 0
    result = json.loads((tmp_path / "outputs.json").read_text())
    assert result["error"] == "the first error"
    assert "the cleanup error" in capsys.readouterr().err
    monkeypatch.undo()
    box.close_box(programs.BOX, box.BOX_ROOT / "0" / "box")


def write_manifest(tmp_path: Path, document: object) -> Path:
    """A manifest file holding `document` as JSON, which is YAML, or as
    written when text."""
    path = tmp_path / "program.yaml"
    text = document if isinstance(document, str) else json.dumps(document)
    path.write_text(text)
    return path


def test_a_manifest_reads_as_its_values(tmp_path: Path) -> None:
    """A number is the default, with its bounds as decimals; a text has
    none; an outcome lists its words; any may be optional. `verdict` is a
    value like any other."""
    path = write_manifest(
        tmp_path,
        {
            "values": {
                "score": {"better": "higher", "at_least": 0, "at_most": 1},
                "error": {"type": "number", "at_least": 0.5},
                "feedback": {"type": "text", "optional": True},
                "verdict": {
                    "type": "outcome",
                    "outcomes": {"accepted": "green", "wrong_answer": "red"},
                },
                "stage": {
                    "type": "outcome",
                    "outcomes": {"late": "grey"},
                    "optional": True,
                },
            }
        },
    )
    manifest = inputs.read_manifest(path, "the manifest", inputs.own_names(False))
    assert manifest == {
        "score": inputs.Declared("number", False, Decimal(0), Decimal(1)),
        "error": inputs.Declared("number", False, Decimal("0.5"), None),
        "feedback": inputs.Declared("text", True),
        "verdict": inputs.Declared("outcome", outcomes=("accepted", "wrong_answer")),
        "stage": inputs.Declared("outcome", True, outcomes=("late",)),
    }


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ("values: [secret", "is not valid YAML"),
        ("values: {score: {at_least: .nan}}", "by something not a number"),
        ("values: {score: {at_most: .inf}}", "by something not a number"),
        ("values: {score: {at_most: NaN}}", "by something not a number"),
        ([], "holding values alone"),
        ({"values": {}, "title": "x"}, "holding values alone"),
        ({"values": []}, "values that are not an object"),
        ({"values": {"Score": {}}}, "declares 'Score', not a value name"),
        ({"values": {"a" * 65: {}}}, "not a value name"),
        ({"values": {"values_error": {}}}, "declares values_error, a name exec"),
        ({"values": {"time_ms": {}}}, "declares time_ms, a name exec gives"),
        ({"values": {"output": {"type": "text"}}}, "declares output, a name"),
        ({"values": {"stdout": {"type": "text"}}}, "declares stdout, a name"),
        ({"values": {"score": "number"}}, "with keys it does not know"),
        ({"values": {"score": {"unit": "%"}}}, "with keys it does not know"),
        (
            {"values": {"score": {"type": "file"}}},
            "neither a number, a text nor an outcome",
        ),
        (
            {"values": {"score": {"optional": 1}}},
            "neither a number, a text nor an outcome",
        ),
        ({"values": {"note": {"type": "text", "at_most": 1}}}, "a direction or a"),
        (
            {"values": {"verdict": {"type": "outcome", "better": "higher"}}},
            "gives the outcome verdict a direction or a bound",
        ),
        (
            {"values": {"note": {"type": "text", "outcomes": {"a": "red"}}}},
            "gives the text note outcomes",
        ),
        (
            {"values": {"score": {"outcomes": {"a": "red"}}}},
            "gives the number score outcomes",
        ),
        (
            {"values": {"verdict": {"type": "outcome"}}},
            "lists the outcomes of verdict other than as words",
        ),
        (
            {"values": {"verdict": {"type": "outcome", "outcomes": {}}}},
            "lists the outcomes of verdict other than as words",
        ),
        (
            {"values": {"verdict": {"type": "outcome", "outcomes": ["accepted"]}}},
            "lists the outcomes of verdict other than as words",
        ),
        (
            {"values": {"verdict": {"type": "outcome", "outcomes": {"OK": "red"}}}},
            "lists the outcomes of verdict other than as words",
        ),
        (
            {"values": {"verdict": {"type": "outcome", "outcomes": {"no way": "red"}}}},
            "lists the outcomes of verdict other than as words",
        ),
        ({"values": {"score": {"better": "up"}}}, "neither higher nor lower"),
        ({"values": {"score": {"at_least": True}}}, "by something not a number"),
        ({"values": {"score": {"at_least": "0"}}}, "by something not a number"),
        ('{"values": {"score": {"at_most": 1e999}}}', "by something not a number"),
        ({"values": {"score": {"at_least": 2, "at_most": 1}}}, "at least above"),
        ({"values": {"score": {"better": None}}}, "neither higher nor lower"),
        ({"values": {"score": {"at_least": None}}}, "by something not a number"),
        (
            '{"values": {"score": {"at_most": 1e99999999999999999999}}}',
            "holds a number too large to read",
        ),
    ],
)
def test_a_manifest_it_cannot_use_is_an_error(
    tmp_path: Path, document: object, message: str
) -> None:
    path = write_manifest(tmp_path, document)
    with pytest.raises(shared.PrimitiveError, match=re.escape(message)):
        inputs.read_manifest(path, "the manifest", inputs.own_names(False))


def write_outbox(folder: Path, files: dict[str, bytes]) -> Path:
    folder.mkdir(exist_ok=True)
    for name, content in files.items():
        (folder / name).write_bytes(content)
    return folder


DIFF = {"score": inputs.Declared("number", False, Decimal(0), Decimal(1))}
NOTED = DIFF | {"feedback": inputs.Declared("text", optional=True)}
VERDICT = {"verdict": inputs.Declared("outcome", outcomes=("accepted", "wrong_answer"))}


def test_values_are_read_from_the_outbox(tmp_path: Path) -> None:
    """Each declared value is read from the file of its name; any other
    file is no value."""
    folder = write_outbox(
        tmp_path / "out",
        {
            "score": b"0.5\n",
            "feedback": "line 3 differs, é\n\n".encode(),
            "notes": b"anything\n",
        },
    )
    assert report.read_values(folder, NOTED) == {
        "score": 0.5,
        "feedback": "line 3 differs, é",
    }


@pytest.mark.parametrize("word", ["accepted", "wrong_answer"])
def test_an_outcome_value_is_one_word_it_lists(tmp_path: Path, word: str) -> None:
    folder = write_outbox(tmp_path / "out", {"verdict": f"{word}\n".encode()})
    assert report.read_values(folder, VERDICT) == {"verdict": word}


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        (b"time_limit\n", "'time_limit'"),
        (b"Accepted", "'Accepted'"),
        (b"accepted wrong_answer", "'accepted wrong_answer'"),
        (b" accepted", "' accepted'"),
        (b"", "''"),
    ],
)
def test_an_outcome_value_it_does_not_list_is_a_fault(
    tmp_path: Path, written: bytes, shown: str
) -> None:
    folder = write_outbox(tmp_path / "out", {"verdict": written})
    message = f"its verdict is {shown}, not one of accepted, wrong_answer"
    with pytest.raises(report.ValuesError, match=re.escape(message)):
        report.read_values(folder, VERDICT)


def test_an_optional_value_may_be_left_out(tmp_path: Path) -> None:
    folder = write_outbox(tmp_path / "out", {"score": b"1"})
    assert report.read_values(folder, NOTED) == {"score": 1}


@pytest.mark.parametrize(
    ("written", "value"),
    [
        (b"1", 1),
        (b"0", 0),
        (b"-0", 0),
        (b" 0.25 \n", 0.25),
        (b"1e-05\n", 1e-05),
        (b"5E-1", 0.5),
        (b"1.0", 1.0),
    ],
)
def test_a_number_is_a_decimal_as_json_writes_one(
    tmp_path: Path, written: bytes, value: float
) -> None:
    folder = write_outbox(tmp_path / "out", {"score": written})
    read = report.read_values(folder, DIFF)["score"]
    assert read == value
    assert type(read) is type(value)


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({}, "its score is missing"),
        ({"score": b"nan"}, "its score is 'nan', not a decimal number"),
        ({"score": b"inf"}, "its score is 'inf', not a decimal number"),
        ({"score": b"0x1"}, "its score is '0x1', not a decimal number"),
        ({"score": b"01"}, "its score is '01', not a decimal number"),
        ({"score": b"+1"}, "its score is '+1', not a decimal number"),
        ({"score": b"0,5"}, "its score is '0,5', not a decimal number"),
        ({"score": b"1 1"}, "its score is '1 1', not a decimal number"),
        ({"score": b""}, "its score is '', not a decimal number"),
        ({"score": b"1e999"}, "its score is '1e999', not a finite number"),
        ({"score": b"-1e999"}, "its score is '-1e999', not a finite number"),
        ({"score": b"1e99999999999999999999"}, "not a finite number"),
        ({"score": b"1e-99999999999999999999"}, "not a finite number"),
        ({"score": b"-0.1"}, "its score is -0.1, below its least, 0"),
        ({"score": b"1.5"}, "its score is 1.5, above its most, 1"),
        ({"score": b"1.0000000000000000001"}, "above its most, 1"),
        ({"score": b"1", "feedback": b"\xff"}, "its feedback is not UTF-8 text"),
        ({"score": b"1", "feedback": b"a\0b"}, "its feedback holds a NUL character"),
        (
            {"score": b"1", "feedback": b"x" * (64 * 1024 + 1)},
            "its feedback is over 64 KB",
        ),
    ],
)
def test_a_value_that_does_not_hold_is_a_fault(
    tmp_path: Path, files: dict[str, bytes], message: str
) -> None:
    folder = write_outbox(tmp_path / "out", files)
    with pytest.raises(report.ValuesError, match=re.escape(message)):
        report.read_values(folder, NOTED)


def test_a_text_of_64_kb_is_kept_whole(tmp_path: Path) -> None:
    text = b"x" * (64 * 1024)
    folder = write_outbox(tmp_path / "out", {"score": b"1", "feedback": text})
    assert report.read_values(folder, NOTED)["feedback"] == text.decode()


@pytest.mark.parametrize("kind", ["link", "fifo", "folder"])
def test_a_value_that_is_not_a_plain_file_is_a_fault(tmp_path: Path, kind: str) -> None:
    """A link is not followed, so a run cannot have exec read for it a file
    it may not read itself; a FIFO is not waited on."""
    secret = tmp_path / "secret"
    secret.write_text("1")
    folder = write_outbox(tmp_path / "out", {})
    if kind == "link":
        (folder / "score").symlink_to(secret)
    elif kind == "fifo":
        os.mkfifo(folder / "score")
    else:
        (folder / "score").mkdir()
    with pytest.raises(report.ValuesError, match="its score is not a plain file"):
        report.read_values(folder, DIFF)


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ("time_limit", "it did not finish but ran out of time"),
        ("memory_limit", "it did not finish but used more memory than allowed"),
        ("output_limit", "it did not finish but printed or left more than allowed"),
        ("crashed", "it did not finish but crashed or exited with an error"),
    ],
)
def test_a_run_that_did_not_finish_gives_no_values(
    tmp_path: Path, outcome: str, said: str
) -> None:
    """Values that would hold are not read when the run did not finish."""
    folder = write_outbox(tmp_path / "out", {"score": b"1"})
    assert report.values(outcome, folder, DIFF) == {"values_error": said}


def test_a_run_another_stopped_gives_no_values_and_names_it(tmp_path: Path) -> None:
    folder = write_outbox(tmp_path / "out", {"score": b"1"})
    assert report.values("crashed", folder, DIFF, "contestant") == {
        "values_error": "it did not finish but was stopped when contestant ended"
    }


def test_a_finished_run_gives_its_values_or_why_not(tmp_path: Path) -> None:
    folder = write_outbox(tmp_path / "out", {"score": b"1"})
    assert report.values("finished", folder, DIFF) == {"score": 1}
    (folder / "score").write_bytes(b"2")
    assert report.values("finished", folder, DIFF) == {
        "values_error": "its score is 2, above its most, 1"
    }


def test_an_outbox_is_copied_without_links_or_special_files(tmp_path: Path) -> None:
    """Plain files and folders under the names an upload takes are copied,
    as files of their own; a link, a FIFO and a top `stdout` are not."""
    outbox = write_outbox(
        tmp_path / "box", {"notes": b"kept", ".hidden": b"x", "my out.txt": b"y"}
    )
    (outbox / "plots" / "inner").mkdir(parents=True)
    (outbox / "plots" / "inner" / "two").write_text("2")
    (outbox / "plots" / "stdout").write_text("deep")
    (outbox / "stdout").write_text("forged")
    os.link(outbox / "notes", outbox / "again")
    (outbox / "link").symlink_to(outbox / "notes")
    (outbox / "plots" / "up").symlink_to(tmp_path)
    os.mkfifo(outbox / "fifo")
    target = tmp_path / "output"
    target.mkdir()
    (target / "stdout").write_text("printed")
    assert report.copy_outbox(outbox, target, 100, shared.OUTBOX_FILES)
    found = {
        str(path.relative_to(target)): path.read_text() if path.is_file() else None
        for path in target.rglob("*")
    }
    assert found == {
        ".hidden": "x",
        "again": "kept",
        "my out.txt": "y",
        "notes": "kept",
        "plots": None,
        "plots/inner": None,
        "plots/inner/two": "2",
        "plots/stdout": "deep",
        "stdout": "printed",
    }
    assert all(
        path.lstat().st_nlink == 1 for path in target.rglob("*") if path.is_file()
    )


@pytest.mark.parametrize(
    ("room", "fits"), [(10, True), (9, False)], ids=["fits", "over"]
)
def test_an_outbox_over_its_room_leaves_only_stdout(
    tmp_path: Path, room: int, fits: bool
) -> None:
    outbox = write_outbox(tmp_path / "box", {"a": b"12345"})
    (outbox / "deep").mkdir()
    (outbox / "deep" / "b").write_bytes(b"12345")
    target = tmp_path / "output"
    target.mkdir()
    (target / "stdout").write_text("printed")
    assert report.copy_outbox(outbox, target, room, 10) is fits
    left = sorted(str(path.relative_to(target)) for path in target.rglob("*"))
    assert left == (["a", "deep", "deep/b", "stdout"] if fits else ["stdout"])


@pytest.mark.parametrize(
    ("files", "fits"),
    [(shared.OUTBOX_FILES - 1, True), (shared.OUTBOX_FILES, False)],
    ids=["fits", "over"],
)
def test_an_outbox_over_its_entries_leaves_only_stdout(
    tmp_path: Path, files: int, fits: bool
) -> None:
    """Its folders count as entries too."""
    outbox = write_outbox(tmp_path / "box", {f"f{n}": b"" for n in range(files)})
    (outbox / "deep").mkdir()
    target = tmp_path / "output"
    target.mkdir()
    (target / "stdout").write_text("")
    assert report.copy_outbox(outbox, target, 0, shared.OUTBOX_FILES) is fits
    assert len(list(target.iterdir())) == (files + 2 if fits else 1)


@pytest.mark.parametrize(
    "name", ["a:b", "tab\there", "a\x7fb", " lead", ".git", ".gitattributes"]
)
def test_an_outbox_holding_a_name_an_upload_refuses_is_over_its_cap(
    tmp_path: Path, name: str
) -> None:
    """Never dropped without a word: the program ends `output_limit`, as
    an outbox past its cap does."""
    outbox = write_outbox(tmp_path / "box", {"kept": b"1"})
    (outbox / "deep").mkdir()
    (outbox / "deep" / name).write_bytes(b"x")
    target = tmp_path / "output"
    target.mkdir()
    (target / "stdout").write_text("printed")
    assert not report.copy_outbox(outbox, target, 100, shared.OUTBOX_FILES)
    assert [path.name for path in target.iterdir()] == ["stdout"]


@pytest.mark.parametrize(
    ("paths", "fits"),
    [
        (["Plot.svg", "plot.svg"], False),
        (["stra\u00dfe", "STRASSE"], False),
        (["Deep/one", "deep/one"], False),
        (["STDOUT"], False),
        (["Deep/one", "deep/two"], True),
    ],
    ids=["case", "folded", "folder", "stdout", "apart"],
)
def test_an_outbox_holding_two_files_the_backend_takes_for_one_is_over_its_cap(
    tmp_path: Path, paths: list[str], fits: bool
) -> None:
    """The backend takes two paths that differ only in case for one file."""
    assert copies_whole(tmp_path, paths) is fits


@pytest.mark.parametrize(("longer", "fits"), [(0, True), (1, False)])
@pytest.mark.parametrize("letter", ["f", "\u00e9"], ids=["ascii", "accented"])
def test_a_path_too_long_for_an_upload_is_over_the_outboxs_cap(
    tmp_path: Path, letter: str, longer: int, fits: bool
) -> None:
    """A path is measured in bytes, not letters."""
    folder = "/".join(["d" * 199] * 4) + "/"
    name = letter * ((shared.OUTBOX_PATH - len(folder)) // len(letter.encode()))
    assert copies_whole(tmp_path, [folder + name + "x" * longer]) is fits


def copies_whole(tmp_path: Path, paths: list[str]) -> bool:
    """Whether an outbox of files at `paths` is copied, all of it or none."""
    outbox = tmp_path / "box"
    for path in paths:
        (outbox / path).parent.mkdir(parents=True, exist_ok=True)
        (outbox / path).write_bytes(b"x")
    target = tmp_path / "output"
    target.mkdir()
    (target / "stdout").write_text("printed")
    fits = report.copy_outbox(outbox, target, 100, shared.OUTBOX_FILES)
    left = {str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()}
    assert left == {"stdout"} | (set(paths) if fits else set())
    return fits


def test_an_outbox_that_is_a_link_is_copied_as_empty(tmp_path: Path) -> None:
    hidden = write_outbox(tmp_path / "hidden", {"token": b"secret"})
    (tmp_path / "box").symlink_to(hidden)
    target = tmp_path / "output"
    target.mkdir()
    assert report.copy_outbox(tmp_path / "box", target, 100, 10)
    assert list(target.iterdir()) == []


def test_the_outbox_comes_back_beside_what_was_printed(
    run: Any, tmp_path: Path
) -> None:
    """Its plain files and folders come back as files of their own, under
    any name an upload takes, its links and FIFOs do not, and a `stdout` it
    wrote is replaced by what it printed."""
    work = tmp_path / "work"
    outputs = by_run(run([("main-1", "outbox\n")]))["main-1"]
    assert outputs["ended"] == "finished"
    assert outputs["output"] == {"folder": "out/1/output"}
    assert printed(work, outputs) == "printed\n"
    assert outbox_of(work, outputs["output"]) == {
        ".hidden": "x",
        "my out.txt": "x",
        "again.txt": "kept\n",
        "notes.txt": "kept\n",
        "plots/inner/two": "2",
        "plots/one.svg": "<svg/>",
    }
    folder = work / "out" / "1" / "output"
    assert sorted(str(path.relative_to(folder)) for path in folder.rglob("*")) == [
        ".hidden",
        "again.txt",
        "my out.txt",
        "notes.txt",
        "plots",
        "plots/inner",
        "plots/inner/two",
        "plots/one.svg",
        "stdout",
    ]
    assert all(path.lstat().st_nlink == 1 for path in folder.rglob("*.txt"))


MB = 1024 * 1024


@pytest.mark.parametrize(
    ("left", "outcome"),
    [
        (16 * MB - 4, "finished"),
        (16 * MB - 3, "output_limit"),
    ],
    ids=["fits", "over"],
)
def test_what_is_printed_and_left_share_the_output_limit(
    run: Any, tmp_path: Path, left: int, outcome: str
) -> None:
    """Over the limit, the start of what it printed is kept and nothing else."""
    work = tmp_path / "work"
    item = ("main-1", f"outbox-size\n{16 * MB} {left}\n")
    outputs = by_run(run([item], cpu_time_limit=4, memory_limit=128))["main-1"]
    assert outputs["ended"] == outcome
    folder = work / "out" / "1" / "output"
    kept = 16 * MB if outcome == "finished" else shared.KEPT_OVER_LIMIT
    assert (folder / "stdout").stat().st_size == kept
    names = sorted(path.name for path in folder.iterdir())
    if outcome == "finished":
        assert names == ["kept", "left", "stdout"]
        assert (folder / "left").stat().st_size == left
    else:
        assert names == ["stdout"]


def test_the_runs_of_a_step_share_its_output(run: Any) -> None:
    """Each of 96 runs may print and leave 16 MB of its 1,536."""
    items = [(f"main-{n}", "double\n1\n") for n in range(3, 97)]
    items += [("main-1", f"outbox-size\n{16 * MB - 4} 0\n")]
    items += [("main-2", f"outbox-size\n{16 * MB - 3} 0\n")]
    outputs = by_run(run(items, cpu_time_limit=4, memory_limit=128))
    assert outputs["main-1"]["ended"] == "finished"
    assert outputs["main-2"]["ended"] == "output_limit"


@pytest.mark.parametrize(
    ("files", "outcome"),
    [(shared.OUTBOX_FILES - 10, "finished"), (shared.OUTBOX_FILES - 9, "output_limit")],
    ids=["fits", "over"],
)
def test_an_outbox_of_too_many_entries_is_over_the_output_limit(
    run: Any, tmp_path: Path, files: int, outcome: str
) -> None:
    """Ten folders and the files beside them count together."""
    work = tmp_path / "work"
    outputs = by_run(run([("main-1", f"outbox-files\n{files} 10\n")]))["main-1"]
    assert outputs["ended"] == outcome
    assert printed(work, outputs) == "made them\n"
    folder = work / "out" / "1" / "output"
    kept = 1 + (files + 10 if outcome == "finished" else 0)
    assert len(list(folder.iterdir())) == kept


def test_an_outbox_deeper_than_a_path_may_be_is_over_the_output_limit(
    run: Any, tmp_path: Path
) -> None:
    """Thirty folders of 250 letters, one in the other: no path that long
    can be opened, and the step goes on."""
    outputs = by_run(
        run([("main-1", "outbox-deep\n30\n"), ("main-2", "outbox-where\n")])
    )
    assert outputs["main-1"]["ended"] == "output_limit"
    assert printed(tmp_path / "work", outputs["main-1"]) == "made them\n"
    assert outputs["main-2"]["ended"] == "finished"


def test_each_run_gets_a_fresh_empty_outbox(run: Any, tmp_path: Path) -> None:
    """What one run left in its outbox is not there for the next, and a
    program given no manifest has one too."""
    work = tmp_path / "work"
    outputs = by_run(
        run([("main-1", "values\nnotes left"), ("main-2", "outbox-where\n")])
    )
    assert outbox_of(work, outputs["main-1"]["output"]) == {"notes": "left\n"}
    assert printed(work, outputs["main-2"]) == "outbox [] True\n"


def test_a_program_given_no_manifest_has_no_values_error(run: Any) -> None:
    outputs = by_run(run([("main-1", "values-then-fail\n")]))["main-1"]
    assert outputs["ended"] == "crashed"
    assert set(outputs) == {
        "log",
        "output",
        "time_ms",
        "wall_time_ms",
        "memory_kb",
        "ended",
        "outcome",
    }


NOTED_MANIFEST = {
    "values": SCORE["values"] | {"feedback": {"type": "text", "optional": True}}
}


def test_a_program_given_a_manifest_gives_its_values(run: Any, tmp_path: Path) -> None:
    """Its values are outputs, and stay in its outbox with the rest."""
    work = tmp_path / "work"
    result = run(
        [
            ("main-1", "values\nscore 1\nfeedback fine\nnotes kept"),
            ("main-2", "values\nscore 0.5"),
        ],
        manifest=NOTED_MANIFEST,
    )
    outputs = by_run(result)
    assert outputs["main-1"]["ended"] == "finished"
    assert outputs["main-1"]["score"] == 1
    assert outputs["main-1"]["feedback"] == "fine"
    assert outbox_of(work, outputs["main-1"]["output"]) == {
        "feedback": "fine\n",
        "notes": "kept\n",
        "score": "1\n",
    }
    assert outputs["main-2"]["score"] == 0.5
    assert "feedback" not in outputs["main-2"]
    assert "values_error" not in outputs["main-1"]
    assert "values_error" not in outputs["main-2"]


@pytest.mark.parametrize(
    ("given", "ended", "values_error"),
    [
        ("values\nfeedback fine", "finished", "its score is missing"),
        ("values\nscore 2", "finished", "its score is 2, above its most, 1"),
        (
            "values\nscore 1e99999999999999999999",
            "finished",
            "its score is '1e99999999999999999999', not a finite number",
        ),
        (
            "values-then-fail\n",
            "crashed",
            "it did not finish but crashed or exited with an error",
        ),
        ("spin\n", "time_limit", "it did not finish but ran out of time"),
        (
            "grow\n",
            "memory_limit",
            "it did not finish but used more memory than allowed",
        ),
        (
            f"outbox-files\n{shared.OUTBOX_FILES + 1} 0\n",
            "output_limit",
            "it did not finish but printed or left more than allowed",
        ),
    ],
)
def test_a_program_whose_values_are_not_read_says_why(
    run: Any, given: str, ended: str, values_error: str
) -> None:
    """It ended as it did, its values are none, and `values_error` says why
    in one sentence. The rest of the batch is read."""
    result = run(
        [("main-1", "values\nscore 1"), ("main-2", given)],
        manifest=NOTED_MANIFEST,
        cpu_time_limit=0.5,
    )
    outputs = by_run(result)
    assert outputs["main-1"]["ended"] == "finished"
    assert outputs["main-1"]["score"] == 1
    assert "values_error" not in outputs["main-1"]
    assert outputs["main-2"]["ended"] == ended
    assert outputs["main-2"]["values_error"] == values_error
    assert "score" not in outputs["main-2"]


def test_an_outcome_value_is_given_as_its_word(run: Any) -> None:
    """A run that wrote a word it lists gives it; one that wrote another
    gives `values_error`, and the step goes on."""
    manifest = {
        "values": {
            "verdict": {
                "type": "outcome",
                "outcomes": {"accepted": "green", "wrong_answer": "red"},
            }
        }
    }
    items = [("main-1", "values\nverdict accepted"), ("main-2", "values\nverdict ok")]
    outputs = by_run(run(items, manifest=manifest))
    assert outputs["main-1"]["verdict"] == "accepted"
    assert outputs["main-1"]["outcome"] == "finished"
    assert "verdict" not in outputs["main-2"]
    assert outputs["main-2"]["values_error"] == (
        "its verdict is 'ok', not one of accepted, wrong_answer"
    )
    assert outputs["main-2"]["outcome"] == "finished"


def test_a_link_in_the_outbox_reads_nothing_for_the_run(
    run: Any, tmp_path: Path
) -> None:
    """A link to the next run's input, a path the box cannot name, is kept
    in the outbox, as exec always passes `--special-files`; it is neither
    read as a value nor copied."""
    work = tmp_path / "work"
    manifest = {"values": SCORE["values"] | {"message": {"type": "text"}}}
    result = run(
        [
            ("main-1", f"outbox-link\n{work}/in/task/3/data/input\n"),
            ("main-2", "hidden answer"),
        ],
        manifest=manifest,
    )
    outputs = by_run(result)["main-1"]
    assert outputs["values_error"] == "its message is not a plain file"
    assert outbox_of(work, outputs["output"]) == {"score": "1"}
    assert "hidden" not in json.dumps(result)


def test_an_outbox_swapped_for_a_link_reads_nothing_for_the_run(
    run: Any, tmp_path: Path
) -> None:
    """The box's user owns `/box`, so a run can put a link where its outbox
    was, to a folder of root's the box cannot name; exec opens the outbox
    without following it, so nothing of root's is read or copied."""
    work = tmp_path / "work"
    hidden = tmp_path / "hidden"
    hidden.mkdir(mode=0o700)
    (hidden / "score").write_text("1\n")
    (hidden / "token").write_text("root-only-secret\n")
    (hidden / "token").chmod(0o600)
    result = run([("main-1", f"outbox-swap\n{hidden}\n")], manifest=SCORE)
    outputs = by_run(result)["main-1"]
    assert outputs["values_error"].startswith("its outbox could not be opened")
    assert outbox_of(work, outputs["output"]) == {}
    assert "root-only" not in json.dumps(result)


def test_a_manifest_input_it_cannot_use_is_an_error(tmp_path: Path) -> None:
    runs = batch_ports(tmp_path, "", [("main-1", "not a manifest")])
    runs[0][1]["manifest"] = Task("2/data/input")
    write_step(tmp_path, runs)
    assert step_error(tmp_path) == (
        "the input named manifest of run main-1 is not an object holding values alone"
    )


def test_a_hard_link_into_the_outbox_is_refused(run: Any, tmp_path: Path) -> None:
    """The next run's input is not in the box to link to, so a run cannot
    hand exec the next run's input to copy for it."""
    work = tmp_path / "work"
    result = run(
        [
            ("main-1", f"outbox-hardlink\n{work}/in/task/3/data/input\n"),
            ("main-2", "hidden answer"),
        ]
    )
    outputs = by_run(result)["main-1"]
    assert printed(work, outputs).startswith("refused ")
    assert outputs["ended"] == "finished"
    assert outbox_of(work, outputs["output"]) == {}


def test_a_data_folder_is_under_data_whole_and_read_only(
    boxes: None, tmp_path: Path
) -> None:
    """A folder item is placed under its name with its folders, each file
    and folder readable and not writable; a link in it is left out."""
    work = tmp_path / "work"
    runs = batch_ports(work, PROGRAM, [("main-1", "data-tree\n")])
    tests = work / TASK / "tests"
    (tests / "deep").mkdir(parents=True)
    (tests / "one").write_text("1\n")
    (tests / "deep" / "two").write_text("2\n")
    (tests / "link").symlink_to(work / TASK / "2" / "data" / "input")
    runs[0][1]["data"]["tests"] = Task("tests/")
    write_step(work, runs)
    assert stepped(work) == 0
    outputs = by_run(json.loads((work / "outputs.json").read_text()))["main-1"]
    assert outputs["ended"] == "finished"
    assert printed(work, outputs).splitlines() == [
        "/data 0o555 ['input']",
        "  input 0o444 data-tree",
        "/data/tests 0o555 ['one']",
        "  one 0o444 1",
        "/data/tests/deep 0o555 ['two']",
        "  two 0o444 2",
        f"refused {errno.EROFS}",
    ]


@pytest.mark.parametrize(
    ("held", "given_mb", "needed_mb"),
    [
        (None, 384, 320),
        ("max\n", 384, 320),
        (f"{384 * MB}\n", 10**6, 320),
        (f"{10**6 * MB}\n", 384, 320),
    ],
)
def test_a_run_the_step_holds_is_let_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    held: str | None,
    given_mb: int,
    needed_mb: int,
) -> None:
    """With room in the step's memory, and in the container's when it has
    a limit, for the run's memory limit, its copies and the step's own, the
    run goes ahead."""
    memory = tmp_path / "memory.max"
    if held is not None:
        memory.write_text(held)
    monkeypatch.setattr(box, "CONTAINER_MEMORY", memory)
    box.check_memory(needed_mb * 1024, given_mb * 1024, "main-1")


@pytest.mark.parametrize(
    ("held", "given_mb"), [("max\n", 384), (f"{384 * MB}\n", 10**6)]
)
def test_a_run_the_step_cannot_hold_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str, given_mb: int
) -> None:
    """The step's memory, or the container's when that is less, holds too
    little for the run."""
    memory = tmp_path / "memory.max"
    memory.write_text(held)
    monkeypatch.setattr(box, "CONTAINER_MEMORY", memory)
    with pytest.raises(shared.PrimitiveError) as raised:
        box.check_memory(320 * 1024 + 1, given_mb * 1024, "main-1")
    assert str(raised.value) == (
        "the run main-1 needs 321 MB for its memory limits and the programs "
        "copied in beside them, and the step's 384 MB leaves 320 MB for them"
    )


def test_a_batch_with_a_run_the_step_cannot_hold_runs_nothing(
    boxes: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose memory limit and program do not fit in the step's memory
    is refused before any program runs, an error of the step, not a run the
    step's limit kills."""
    monkeypatch.setattr(box, "CONTAINER_MEMORY", tmp_path / "none")
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, BOX_USERS)
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, "1088")
    work = tmp_path / "work"
    items = [("main-1", "double\n21\n"), ("main-2", "double\n21\n")]
    batch_inputs(work, PROGRAM, items, memory_limit=1100)
    assert stepped(work) == 0
    result = json.loads((work / "outputs.json").read_text())
    assert result["error"].startswith("the run main-1 needs ")
    assert "batch" not in result
    assert not (work / "out").exists()


def test_data_is_not_counted_against_the_steps_memory(
    boxes: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Data is bound, not copied into the box's tmpfs, so a run whose limit
    fits runs whatever its data weighs."""
    monkeypatch.setattr(box, "CONTAINER_MEMORY", tmp_path / "none")
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, BOX_USERS)
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, "1088")
    work = tmp_path / "work"
    data = {"main-1": {"big": b""}, "main-2": {"big": b"x" * (80 * MB)}}
    items = [("main-1", "double\n21\n"), ("main-2", "double\n21\n")]
    batch_inputs(work, PROGRAM, items, memory_limit=960, data=data)
    assert stepped(work) == 0
    outputs = by_run(json.loads((work / "outputs.json").read_text()))
    assert {each["ended"] for each in outputs.values()} == {"finished"}
