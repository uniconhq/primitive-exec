"""exec laying out a step from the job's environment, in this process, in a
job's workspace. Each step's variables are its job's in `contract/jobs/`, with
each `${{ }}` filled as Forgejo fills it.
"""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from exec import main as entry
from exec.compile.environment import PLATFORMS, LockedSet, read_lock
from exec.inputs import Declared, Entry, Item, Source
from exec.main import main
from exec.prepare import PORT, Step, StoppedError, prepare
from exec.shared import PrimitiveError

JOBS = Path(__file__).parents[1] / "contract" / "jobs"
RUN = "1704e1d77872"
"""The classic task's one run."""
MB = 1024 * 1024
GIVEN = re.compile(r"\$\{\{ (inputs|needs)\.([A-Za-z0-9_.-]+) \}\}")


def write(path: Path | str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


def jobs(case: str, file: str) -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load((JOBS / case / file).read_text())["jobs"]
    return found


def filled(text: str, inputs: Mapping[str, str], needs: Mapping[str, str]) -> str:
    """`text` as Forgejo gives it: each input and nested output by its value,
    `null` for an input not passed, and the prefix written in."""
    text = text.replace("${{ inputs.prefix }}", inputs.get("prefix", ""))
    return GIVEN.sub(
        lambda found: (
            inputs.get(found[2], "null") if found[1] == "inputs" else needs[found[2]]
        ),
        text,
    )


def called(case: str, file: str, job: str, outer: Mapping[str, str]) -> dict[str, str]:
    """What the call `job` passes the workflow it calls."""
    given = jobs(case, file)[job]["with"]
    return {name: filled(value, outer, {}) for name, value in given.items()}


def exec_step(case: str, file: str, job: str) -> dict[str, Any]:
    steps = jobs(case, file)[job]["steps"]
    found: dict[str, Any] = next(
        each for each in steps if "TYPES" in each.get("env", {})
    )
    return found


def variables(
    job: str,
    inputs: Mapping[str, str],
    case: str = "classic-workflow",
    file: str = "main.yml",
    needs: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The types and ports the job `job` of `case`'s `file` gives exec."""
    env = exec_step(case, file, job)["env"]
    return {
        name: filled(value, inputs, needs or {})
        for name, value in env.items()
        if name == "TYPES" or name.startswith(PORT)
    }


OWN_SET = hashlib.sha256(b"{}").hexdigest()
"""The set of a workflow that names no packages of its own."""
GRADE = called("classic-task", "grade.yml", "grade", {})
"""The classic task's call of the classic workflow."""
SEAL = jobs("classic-workflow", "main.yml")["solution"]["steps"][-1]["run"]
"""The line a step job runs after exec, before its upload."""


def submitted(inputs: dict[str, Any]) -> None:
    document = {"schema_version": 6, "inputs": inputs}
    write("step/in/submission/submission.json", json.dumps(document))


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A grading job's workspace: the classic task's test and its lock of
    nothing, the classic workflow's diff script, and a submission of one
    Python file."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_SERVER_URL", "http://forge.test:3000")
    nothing: dict[str, dict[str, Any]] = {p: {} for p in ("linux-64", "linux-aarch64")}
    sets = {"task": nothing, OWN_SET: nothing}
    write(
        "step/in/task/lock.json",
        json.dumps({"version": 5, "prefix": "/env", "sets": sets}),
    )
    write("step/in/task/1.in", "1 1\n")
    write("step/in/task/1.ans", "2\n")
    write("step/in/workflow/diff/diff.py", "print('diff')\n")
    write("step/in/workflow/diff/program.yaml", "values: {score: {}}\n")
    write("step/in/submission/files/code/main.py", "print(2)\n")
    submitted(
        {"code": {"files": ["files/code/main.py"]}, "language": {"value": "python"}}
    )
    return tmp_path


def prepared(
    monkeypatch: pytest.MonkeyPatch,
    job: str,
    inputs: Mapping[str, str] = GRADE,
    *,
    case: str = "classic-workflow",
    file: str = "main.yml",
    runs: list[str] | None = None,
    needs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run exec as the job `job` of `case`'s `file` given `inputs`, in a
    step folder holding only `in/`, and what it would run and wrote."""
    for name in ("outputs.json", "skipped"):
        Path("step", name).unlink(missing_ok=True)
    shutil.rmtree("step/out", ignore_errors=True)
    shutil.rmtree("step/in/made", ignore_errors=True)
    for name in list(os.environ):
        if name.startswith(PORT):
            monkeypatch.delenv(name)
    for name, value in variables(job, inputs, case, file, needs).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("RUNS", json.dumps(runs or [RUN]))
    caught: list[list[Item]] = []

    def run(root: Path, items: list[Item]) -> int:
        caught.append(items)
        return 0

    monkeypatch.setattr(entry, "run", run)
    assert main(["exec", "step"]) == 0
    found: dict[str, Any] = {"skipped": Path("step/skipped").exists()}
    if caught:
        found["items"] = caught[0]
    if Path("step/outputs.json").exists():
        found["outputs"] = json.loads(Path("step/outputs.json").read_text())
    return found


def ran(step: str, outputs: dict[str, Any], files: dict[str, str]) -> None:
    """Stand in for an earlier step: the artifact the next job downloads."""
    artifact = Path("step/in/art", f"out-{step}")
    write(artifact / "outputs.json", json.dumps({"schema_version": 6} | outputs))
    for path, text in files.items():
        write(artifact / path, text)


def solved(step: str, outcomes: dict[str, str]) -> None:
    """`step` done per run, each run's outcome and its output folder."""
    batch = [
        {
            "run": run,
            "outputs": {"outcome": outcome, "output": {"folder": f"out/{n}/output"}},
        }
        for n, (run, outcome) in enumerate(outcomes.items(), start=1)
    ]
    files = {f"out/{n}/output/stdout": f"{n}\n" for n in range(1, len(outcomes) + 1)}
    ran(step, {"batch": batch}, files)


THREE = ["r1", "r2", "r3"]


def three_runs() -> dict[str, str]:
    """The classic task's call with three runs, each with its test."""
    for n in (1, 2, 3):
        write(f"step/in/task/{n}.in", f"{n} {n}\n")
        write(f"step/in/task/{n}.ans", f"{2 * n}\n")
    return GRADE | {
        "input": json.dumps({"task": [f"/{n}.in" for n in (1, 2, 3)]}),
        "answer": json.dumps({"task": [f"/{n}.ans" for n in (1, 2, 3)]}),
    }


def runs_of(found: dict[str, Any]) -> list[str]:
    return [each.run for each in found["items"]]


def at(path: Path) -> str:
    return str(path.relative_to(Path("step").absolute()))


def shown(item: Item) -> dict[str, Any]:
    """The inputs of an item's one program as a test reads them: what was
    given, each path under the step folder, the environment as its lock
    and set."""
    source = item.source if item.source is not None else item.programs[0].source
    found: dict[str, Any] = {
        "program": [at(path) for path in source.program],
        "language": source.language,
        "environment": [at(source.environment.lock), source.environment.set],
    }
    if source.entry is not None:
        found["entry"] = source.entry
    if item.source is not None:
        return found
    (program,) = item.programs
    found |= {"data": {name: at(path) for name, path in program.data.items()}}
    found |= {"memory_limit": program.memory_limit}
    for name in ("cpu_time_limit", "wall_time_limit", "manifest"):
        if getattr(program, name) is not None:
            found[name] = getattr(program, name)
    return found


def first(found: dict[str, Any]) -> dict[str, Any]:
    return shown(found["items"][0])


# the job


def test_a_step_job_runs_exec_on_its_step_folder_with_only_its_runs() -> None:
    """exec is a `run:` step of the job, given the grading's runs alone, not
    the whole `run` input with the grading's token."""
    step = exec_step("classic-workflow", "main.yml", "solution")

    assert step["run"] == "/usr/local/bin/exec step"
    assert step["env"]["RUNS"] == "${{ toJSON(fromJSON(inputs.run).runs) }}"
    assert not any("inputs.run }}" in value for value in step["env"].values())


@pytest.mark.parametrize("runs", [[], [RUN]])
def test_a_job_that_fetched_nothing_still_gets_its_step_folders_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: list[str]
) -> None:
    """With no `step/` yet, exec makes it: no run left is `skipped`, and a
    step missing what it reads is its error in `outputs.json`."""
    monkeypatch.chdir(tmp_path)
    for name, value in variables("solution", GRADE).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("RUNS", json.dumps(runs))

    assert main(["exec", "step"]) == 0

    if runs:
        assert "error" in json.loads(Path("step/outputs.json").read_text())
    else:
        assert Path("step/skipped").exists()


# a grading


def test_a_step_done_per_run_names_its_files_where_they_are(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = prepared(monkeypatch, "solution")

    assert runs_of(found) == [RUN]
    assert first(found) == {
        "cpu_time_limit": 2,
        "data": {"input": "in/task/1.in"},
        "environment": ["in/task/lock.json", "task"],
        "language": "python",
        "memory_limit": 256,
        "program": ["in/submission/files/code"],
    }
    assert not found["skipped"] and "outputs" not in found
    assert not Path("step/in/made").exists()


def test_a_later_step_takes_its_typed_values_files_and_manifest(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    solved("solution", {RUN: "finished"})

    found = prepared(monkeypatch, "compare")

    assert first(found) == {
        "cpu_time_limit": 3,
        "data": {
            "answer": "in/task/1.ans",
            "output": "in/art/out-solution/out/1/output",
        },
        "environment": ["in/task/lock.json", OWN_SET],
        "language": "python",
        "manifest": {"score": Declared("number")},
        "memory_limit": 256,
        "program": ["in/workflow/diff"],
    }


def test_a_manifest_is_read_as_the_backend_reads_it(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(
        "step/in/workflow/diff/program.yaml",
        "values: {no: {}, score: {at_least: 010}}\n",
    )
    solved("solution", {RUN: "finished"})

    found = prepared(monkeypatch, "compare")

    assert first(found)["manifest"] == {
        "no": Declared("number"),
        "score": Declared("number", at_least=Decimal(10)),
    }


def test_no_named_files_reach_exec_as_none(work: Path) -> None:
    step = Step(
        Path("step").absolute(),
        {
            "RUNS": json.dumps([RUN]),
            "TYPES": json.dumps({"data": "named_files"}),
            "PORT_data": "{}",
        },
    )

    assert step.item(None, None) == {"data": {}}


def test_a_data_file_named_environment_is_a_file_not_the_lock(work: Path) -> None:
    step = Step(
        Path("step").absolute(),
        {
            "RUNS": json.dumps([RUN]),
            "TYPES": json.dumps({"data": "named_files"}),
            "PORT_data/environment": json.dumps({"task": "/1.in"}),
        },
    )

    assert step.item(None, None) == {
        "data": {"environment": Path("step/in/task/1.in").absolute()}
    }


def test_a_port_of_several_items_is_a_list_in_their_order(tmp_path: Path) -> None:
    """`PORT_<port>/<n>` are read as one list in the order of `n` as a
    number, a folder given to a folder port as a folder and a file as a
    file."""
    write(tmp_path / "in/workflow/harness/grader.py", "")
    for n in range(1, 11):
        write(tmp_path / f"in/workflow/{n}.py", "")
    ports = {"PORT_program/0": json.dumps({"workflow": "/harness"})}
    for n in range(1, 11):
        ports[f"PORT_program/{n}"] = json.dumps({"workflow": f"/{n}.py"})
    env = {"RUNS": json.dumps([RUN]), "TYPES": json.dumps({"program": "folder"})}
    step = Step(tmp_path, env | ports)
    workflow = tmp_path / "in/workflow"
    assert step.item(None, None) == {
        "program": [
            workflow / "harness",
            *(workflow / f"{n}.py" for n in range(1, 11)),
        ]
    }


def test_a_port_of_one_item_is_a_list_of_one(tmp_path: Path) -> None:
    write(tmp_path / "in/workflow/harness/grader.py", "")
    env = {
        "RUNS": json.dumps([RUN]),
        "TYPES": json.dumps({"program": "folder"}),
        "PORT_program/0": json.dumps({"workflow": "/harness"}),
    }
    step = Step(tmp_path, env)
    assert step.item(None, None) == {"program": [tmp_path / "in/workflow/harness"]}


def test_a_manifest_that_does_not_read_fails_the_step_and_is_never_logged(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write("step/in/workflow/diff/program.yaml", "values: [secret\n")
    solved("solution", {RUN: "finished"})

    found = prepared(monkeypatch, "compare")

    assert "error" in found["outputs"] and "items" not in found
    logged = capsys.readouterr()
    assert "secret" not in logged.out + logged.err


@pytest.mark.parametrize(
    ("outcome", "compared"),
    [("finished", True), ("unfinished", False)],
    ids=["finished", "unfinished"],
)
def test_compare_reads_a_solution_only_when_it_finished(
    work: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, compared: bool
) -> None:
    """A run whose solution finished is compared, a wrong answer too; one
    that did not finish stops the run at solution."""
    solved("solution", {RUN: outcome})

    found = prepared(monkeypatch, "compare")

    assert found["skipped"] is not compared
    assert ("items" in found) is compared
    assert "outputs" not in found


@pytest.mark.parametrize("name", ["values_error", "judge.values_error"])
def test_a_run_whose_earlier_step_gave_a_values_error_is_left_out(
    work: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A run goes on only past an item that finished with no
    `values_error`, a program's in the `programs` form too, as the
    backend stops it."""
    outputs = {
        "outcome": "finished",
        name: "its score is missing",
        "output": {"folder": "out/1/output"},
    }
    ran("solution", {"batch": [{"run": RUN, "outputs": outputs}]}, {})

    found = prepared(monkeypatch, "compare")

    assert found["skipped"] and "items" not in found


@pytest.mark.parametrize(
    ("port", "goes_on"),
    [
        ("entry", True),
        ("data/sweet", True),
        ("programs/diff/entry", True),
        ("language", False),
        ("program/0", False),
        ("programs/diff/language", False),
    ],
)
def test_an_output_left_out_is_left_out_of_an_optional_port_and_stops_a_required_one(
    work: Path, port: str, goes_on: bool
) -> None:
    ran("plan", {"outputs": {"outcome": "finished"}}, {})
    ports = {"language": '"python"', "program/0": '{"task": "/1.in"}'}
    types = {
        "language": "enum",
        "entry": "text",
        "program": "folder",
        "data": "named_files",
    }
    within = "programs/diff/" if port.startswith("programs") else ""
    env = {
        "RUNS": f'["{RUN}"]',
        "TYPES": json.dumps(types | {"programs": types}),
        **{f"{PORT}{within}{name}": text for name, text in ports.items()},
        f"{PORT}{port}": '{"step": "plan", "output": "sweet"}',
    }
    step = Step(Path("step").absolute(), env)

    if not goes_on:
        with pytest.raises(StoppedError):
            step.item(None, None)
        return
    found = step.item(None, None)
    given = found["programs"]["diff"] if within else found
    assert given == {
        "language": "python",
        "program": [Path("step/in/task/1.in").absolute()],
    }


def test_a_folder_output_that_never_arrived_is_an_empty_folder(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload keeps no empty folder, so an output folder that held
    nothing is not in the artifact; the next step reads an empty one."""
    outputs = {"outcome": "finished", "output": {"folder": "out/1/output"}}
    ran("solution", {"batch": [{"run": RUN, "outputs": outputs}]}, {})

    found = prepared(monkeypatch, "compare")

    assert first(found)["data"]["output"] == "in/made/empty"
    assert list(Path("step/in/made/empty").iterdir()) == []


def test_the_runs_go_in_the_tasks_order_each_with_its_own_files(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = prepared(monkeypatch, "solution", three_runs(), runs=THREE)

    assert runs_of(found) == THREE
    given = [shown(each)["data"]["input"] for each in found["items"]]
    assert given == [f"in/task/{n}.in" for n in (1, 2, 3)]


def test_a_run_an_earlier_step_stopped_is_left_out(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = three_runs()
    solved("solution", {"r1": "finished", "r3": "unfinished", "r2": "finished"})

    found = prepared(monkeypatch, "compare", inputs, runs=THREE)

    assert runs_of(found) == ["r1", "r2"]
    assert shown(found["items"][1])["data"] == {
        "answer": "in/task/2.ans",
        "output": "in/art/out-solution/out/3/output",
    }


def test_a_compile_error_stops_every_run(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = three_runs()
    log = {"outcome": "compile_error", "log": "main.py:1: SyntaxError"}
    ran("solution", {"batch": [{"run": r, "outputs": log} for r in THREE]}, {})

    found = prepared(monkeypatch, "compare", inputs, runs=THREE)

    assert found["skipped"]
    assert "items" not in found and "outputs" not in found


def test_a_step_after_a_left_out_step_is_left_out_too(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write("step/in/art/out-solution/skipped", "")

    found = prepared(monkeypatch, "compare")

    assert found["skipped"] and "items" not in found


@pytest.mark.parametrize(
    ("artifact", "error"),
    [
        ({}, "the step solution gave nothing (it crashed, or its machine was lost)"),
        (
            {"outputs.json": '{"schema_version": 6, "error": "boom"}'},
            "the step solution failed, so this step reads nothing",
        ),
    ],
)
def test_a_step_whose_earlier_step_gave_nothing_or_failed_is_its_error(
    work: Path, monkeypatch: pytest.MonkeyPatch, artifact: dict[str, str], error: str
) -> None:
    Path("step/in/art/out-solution").mkdir(parents=True)
    for name, text in artifact.items():
        write(Path("step/in/art/out-solution", name), text)

    found = prepared(monkeypatch, "compare")

    assert "items" not in found and not found["skipped"]
    assert found["outputs"] == {"schema_version": 6, "error": error}


def test_a_run_whose_part_the_submission_did_not_give_is_left_out(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = GRADE | {
        "code": json.dumps({"contestant": "code", "part": [1, 2]}),
        "input": json.dumps({"task": ["/1.in", "/1.in"]}),
    }
    write("step/in/submission/files/code/1/main.py", "print(1)\n")
    submitted(
        {
            "code": {"parts": {"1": {"files": ["files/code/1/main.py"]}}},
            "language": {"value": "python"},
        }
    )

    found = prepared(monkeypatch, "solution", inputs, runs=["part-1", "part-2"])

    assert runs_of(found) == ["part-1"]
    assert found["items"][0].runs == 2
    assert first(found)["program"] == ["in/submission/files/code/1"]


@pytest.mark.parametrize(
    ("runs", "programs", "most"),
    [(48, 1, 32 * MB), (6, 8, 32 * MB), (96, 1, 16 * MB), (96, 2, 8 * MB)],
)
def test_a_steps_programs_share_its_output(runs: int, programs: int, most: int) -> None:
    """Up to 32 MB each."""
    source = Source((), "python", None, LockedSet(Path("lock.json"), "task", ""))
    each = tuple(Entry(str(n), source, 64) for n in range(programs))
    assert Item("main", 1, each, runs=runs).output_limit == most


def test_a_task_path_leaving_the_task_is_refused_and_never_logged(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = GRADE | {"input": json.dumps({"task": ["/../submission/submission.json"]})}

    found = prepared(monkeypatch, "solution", inputs)

    assert found["outputs"]["error"] == "a path leaves in/task"
    logged = capsys.readouterr()
    assert "submission.json" not in logged.out + logged.err


@pytest.mark.parametrize(
    ("given", "read"),
    [
        ({"time_limit": '"2.5"'}, {"cpu_time_limit": 2.5}),
        ({"language": '"python"'}, {"language": "python"}),
        ({"memory_limit": '"1e3"'}, {"memory_limit": 1000.0}),
    ],
)
def test_a_value_passed_as_text_is_read_as_its_ports_type(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    given: dict[str, str],
    read: dict[str, Any],
) -> None:
    found = prepared(monkeypatch, "solution", GRADE | given)

    inputs = first(found)
    assert {name: inputs[name] for name in read} == read


@pytest.mark.parametrize(
    ("given", "error"),
    [
        ({"time_limit": '"two"'}, "the port cpu_time_limit is not given a number"),
        ({"time_limit": '"true"'}, "the port cpu_time_limit is not given a number"),
        ({"input": '"1.in"'}, "the port data/input is given a value, not a file"),
    ],
)
def test_a_value_not_of_its_ports_type_is_the_steps_error(
    work: Path, monkeypatch: pytest.MonkeyPatch, given: dict[str, str], error: str
) -> None:
    found = prepared(monkeypatch, "solution", GRADE | given)

    assert found["outputs"]["error"] == error


def test_the_environment_names_its_set_of_the_tasks_lock_and_its_store(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The program's set, of the sets the task's lock holds, gives each
    language it locks for this machine, and each piece is named by its
    SHA-256 at the job's Forgejo, as a large file of the platform's public
    package store; none of another set's or another machine's."""
    here = PLATFORMS[platform.machine().lower()]
    conda, wheel, jar, npm, other = (character * 64 for character in "abcde")

    def piece(digest: str) -> dict[str, Any]:
        named = {"file_name": "x", "name": "x", "version": "1", "record": {}}
        return {"sha256": digest, "size": 1, "path": "node_modules/x"} | named

    python: dict[str, Any] = {
        "fingerprint": "f" * 64,
        "conda": [piece(conda)],
        "pypi": [piece(wheel)],
        "maven": [],
        "npm": [],
        "asked": {},
    }
    java = python | {"pypi": [], "maven": [piece(jar)], "npm": [piece(npm)]}
    lock = {
        "version": 5,
        "prefix": "/env",
        "sets": {
            "task": {
                here: {"python": python, "java": java},
                "other": {"python": python | {"conda": [piece(other)]}},
            },
            "workflow": {here: {"python": python | {"conda": [piece(other)]}}},
        },
    }
    write("step/in/task/lock.json", json.dumps(lock))

    # The contestant's code reads the task's set.
    found = prepared(monkeypatch, "solution", GRADE)

    environment = found["items"][0].programs[0].source.environment
    store = "http://forge.test:3000/unicon/packages.git/info/lfs/objects"
    path = Path("step/in/task/lock.json").absolute()
    assert environment == LockedSet(path, "task", store)
    assert read_lock(environment, "python").pieces == {
        each: f"{store}/{each}" for each in (conda, wheel)
    }
    assert read_lock(environment, "java").pieces == {
        each: f"{store}/{each}" for each in (conda, jar, npm)
    }


def test_a_set_the_lock_does_not_hold_is_refused_when_read(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = {"version": 5, "prefix": "/env", "sets": {"workflow": {}}}
    write("step/in/task/lock.json", json.dumps(lock))

    found = prepared(monkeypatch, "solution", GRADE)

    environment = found["items"][0].programs[0].source.environment
    with pytest.raises(PrimitiveError, match=r"^the environment locks no set task$"):
        read_lock(environment, "python")


# a nested workflow


def test_a_nested_workflow_takes_its_inputs_and_gives_its_output_through_forgejo(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The box workflow, called by a task, calls a workflow as its step
    `box`, here the classic one taking `box`'s `source` as its `code`: the
    step inside reads what `box` passes it, under the prefix `box.`, and
    `count` reads the output Forgejo hands up."""
    outer = {"prefix": "", "code": '{"contestant": "code"}', "name": '"you"'}
    inner = called("box-workflow", "main.yml", "box", outer)
    assert inner["prefix"] == "box."
    assert inner["n"] == '"3"'
    write("step/in/workflow/count/count.py", "print('count')\n")

    given = GRADE | {"prefix": inner["prefix"], "code": inner["source"]}
    solution = prepared(monkeypatch, "solution", given)
    solved("box.solution", {RUN: "finished"})
    result = '{"step": "box.solution", "output": "output"}'
    count = prepared(
        monkeypatch,
        "count",
        outer,
        case="box-workflow",
        needs={"box.outputs.result": result},
    )

    assert first(solution)["program"] == ["in/submission/files/code"]
    assert runs_of(count) == [RUN]
    assert first(count) == {
        "data": {"text": "in/art/out-box.solution/out/1/output"},
        "environment": ["in/task/lock.json", OWN_SET],
        "language": "python",
        "memory_limit": 256,
        "program": ["in/workflow/count"],
    }


# a file given to an input that takes a folder


def judged(
    monkeypatch: pytest.MonkeyPatch, given: str, runs: list[str] | None = None
) -> list[dict[str, list[str]]]:
    """What each run's `data` holds in a workflow whose `output` input is a
    folder and is `given`: a folder's files, or a file's own name alone."""
    for name in list(os.environ):
        if name.startswith(PORT):
            monkeypatch.delenv(name)
    env = variables("compare", GRADE if runs is None else three_runs())
    env["PORT_data/output"] = f'{{"folder": {given}}}'
    env["RUNS"] = json.dumps(runs or [RUN])
    shutil.rmtree("step/in/made", ignore_errors=True)
    items = prepare(Path("step").absolute(), env | {"GITHUB_SERVER_URL": "http://f"})
    return [
        {
            name: sorted(
                str(file.relative_to(path))
                for file in path.rglob("*")
                if file.is_file()
            )
            for name, path in item.programs[0].data.items()
            if name == "output"
        }
        for item in items or []
    ]


@pytest.mark.parametrize(
    ("given", "files"),
    [
        ('{"contestant": "page"}', ["page.txt"]),
        ('{"contestant": "pages", "part": 2}', ["two.txt"]),
        ('{"contestant": "site"}', ["a.txt", "deep/b.txt"]),
        ('{"task": "/1.in"}', ["1.in"]),
        ('{"task": "/checks/"}', ["1.in", "2.in"]),
        ('{"workflow": "/diff/diff.py"}', ["diff.py"]),
        ('{"workflow": "/diff/"}', ["diff.py", "program.yaml"]),
        ('{"step": "draw", "output": "picture"}', ["cat.png"]),
        ('{"step": "draw", "output": "output"}', ["cat.png", "stdout"]),
    ],
)
def test_a_file_given_to_a_folder_input_is_a_folder_holding_it(
    work: Path, monkeypatch: pytest.MonkeyPatch, given: str, files: list[str]
) -> None:
    held = {
        "page": ["files/page/page.txt"],
        "pages/2": ["files/pages/2/two.txt"],
        "site": ["files/site/a.txt", "files/site/deep/b.txt"],
    }
    for file in (each for some in held.values() for each in some):
        write(f"step/in/submission/{file}", "given\n")
    submitted(
        {
            "page": {"files": held["page"]},
            "pages": {"parts": {"2": {"files": held["pages/2"]}}},
            "site": {"files": held["site"]},
        }
    )
    for name in ("1.in", "2.in"):
        write(f"step/in/task/checks/{name}", "1\n")
    ran(
        "draw",
        {
            "outputs": {
                "outcome": "finished",
                "output": {"folder": "out/output"},
                "picture": {"file": "out/output/cat.png"},
            }
        },
        {"out/output/cat.png": "cat\n", "out/output/stdout": "\n"},
    )

    assert judged(monkeypatch, given) == [{"output": files}]


def test_a_folder_input_given_a_file_or_a_folder_per_run_gives_each_run_its_own(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write("step/in/task/checks/3.in", "3\n")
    write("step/in/task/2.in", "2\n")
    given = '{"task": ["/1.in", "/2.in", "/checks/"]}'

    assert judged(monkeypatch, given, THREE) == [
        {"output": ["1.in"]},
        {"output": ["2.in"]},
        {"output": ["3.in"]},
    ]


def test_a_folder_input_given_an_earlier_steps_file_takes_each_runs_own(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = [
        {
            "run": run,
            "outputs": {"outcome": "finished", "picture": {"file": f"out/{n}/{n}.png"}},
        }
        for n, run in enumerate(THREE)
    ]
    ran("draw", {"batch": batch}, {f"out/{n}/{n}.png": "x" for n in range(3)})

    assert judged(monkeypatch, '{"step": "draw", "output": "picture"}', THREE) == [
        {"output": ["0.png"]},
        {"output": ["1.png"]},
        {"output": ["2.png"]},
    ]


def test_an_optional_folder_input_left_out_stays_left_out(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    solved("solution", {RUN: "finished"})

    assert judged(monkeypatch, "null") == [{}]


# a save


@pytest.fixture
def save(work: Path) -> Path:
    """A save's workspace: the task's check, its workflow pinned as pin 0
    for the builds, and no submission."""
    shutil.rmtree("step/in/submission")
    write("step/in/task/checks/good/main.py", "print(2)\n")
    shutil.copytree("step/in/workflow", "step/in/pins/0")
    return work


def test_a_build_reads_its_pinned_workflow(
    save: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = prepared(
        monkeypatch,
        "build-compare",
        {},
        case="check-task",
        file="save.yml",
    )

    (item,) = found["items"]
    assert (item.form, item.alone) == ("build", True)
    assert shown(item) == {
        "language": "python",
        "program": ["in/pins/0/diff"],
        "environment": ["in/task/lock.json", OWN_SET],
    }


def test_a_check_takes_its_submission_from_the_task(
    save: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = called("check-task", "save.yml", "c1", {})
    assert inputs["prefix"] == "c1-"

    solution = prepared(monkeypatch, "solution", inputs)
    solved("c1-solution", {RUN: "finished"})
    compare = prepared(monkeypatch, "compare", inputs)

    assert first(solution) == {
        "cpu_time_limit": 2,
        "data": {"input": "in/task/1.in"},
        "environment": ["in/task/lock.json", "task"],
        "language": "python",
        "memory_limit": 256,
        "program": ["in/task/checks/good"],
    }
    assert first(compare)["data"]["output"] == "in/art/out-c1-solution/out/1/output"


# a value program


@pytest.fixture
def scoring(work: Path) -> Path:
    """`score.yml`'s `exec-mean` job: the task with a value program, and no
    workflow or submission."""
    shutil.rmtree("step/in/workflow")
    shutil.rmtree("step/in/submission")
    write("step/in/task/programs/mean/mean.py", "print('mean')\n")
    write(
        "step/in/task/programs/mean/program.yaml",
        "values: {mean: {better: higher, at_least: 5e-1}}\n",
    )
    return work


def scored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return prepared(
        monkeypatch,
        "exec-mean",
        {},
        case="value-task",
        file="score.yml",
    )


def test_a_value_program_reads_its_runs_from_the_fetched_runs_file(
    scoring: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [
        {"id": "other", "score": 0},
        {"id": RUN, "score": 1},
    ]
    write("step/in/art/out-fetch/runs.json", json.dumps({"runs": entries}))

    found = scored(monkeypatch)

    assert found["items"][0].alone
    inputs = first(found)
    assert inputs["program"] == ["in/task/programs/mean"]
    assert "cpu_time_limit" not in inputs
    assert inputs["memory_limit"] == 256
    runs = inputs["data"]["runs.json"]
    assert json.loads(Path("step", runs).read_text()) == {"runs": [entries[1]]}
    assert inputs["manifest"] == {"mean": Declared("number", at_least=Decimal("0.5"))}


def test_a_value_program_with_no_results_is_its_error(
    scoring: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = scored(monkeypatch)

    assert found["outputs"]["error"] == (
        "no results: the grading's runs file did not arrive"
    )


# the seal


@pytest.fixture
def sealed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A step folder after exec: plain outputs, and a link inside `in/`,
    which the upload never takes."""
    monkeypatch.chdir(tmp_path)
    write("step/in/task/1.ans", "2\n")
    Path("step/in/task/link").symlink_to("/etc")
    write("step/outputs.json", "{}")
    write("step/out/1/output/stdout", "2\n")
    return tmp_path


def seal() -> int:
    return subprocess.run(["sh", "-c", SEAL], capture_output=True).returncode


def test_the_seal_passes_plain_files_and_folders(sealed: Path) -> None:
    assert seal() == 0


def test_the_seal_passes_a_step_left_out(sealed: Path) -> None:
    shutil.rmtree("step/out")
    Path("step/outputs.json").unlink()
    Path("step/skipped").touch()

    assert seal() == 0


@pytest.mark.parametrize(
    "made",
    [
        lambda: Path("step/out/1/host").symlink_to("/etc/hostname"),
        lambda: Path("step/out/1/folder").symlink_to("/etc"),
        lambda: os.mkfifo("step/out/1/fifo"),
        lambda: os.link("step/in/task/1.ans", "step/out/1/answer"),
        lambda: os.link("step/out/1/output/stdout", "step/out/1/twice"),
    ],
    ids=["link", "folder-link", "fifo", "hard-link", "hard-link-inside"],
)
def test_the_seal_fails_on_a_link_a_fifo_or_a_hard_link(
    sealed: Path, made: Any
) -> None:
    made()

    assert seal() == 1


def test_the_seal_fails_when_outputs_json_is_a_link(sealed: Path) -> None:
    Path("step/outputs.json").unlink()
    Path("step/outputs.json").symlink_to("/proc/self/environ")

    assert seal() == 1
