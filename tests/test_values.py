"""What a step's job gives each port, read once as the step is laid out. The
JSON is what the backend writes (`tests/test_plan_values.py` there)."""

import pytest

from exec.shared import PrimitiveError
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
    WorkflowFile,
    read,
)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("null", None),
        ('"python"', Plain("python")),
        ('["a -> b"]', Plain(["a -> b"])),
        ("{}", NoFiles()),
        ('{"task": "/tests/1.in"}', TaskFile("/tests/1.in")),
        ('{"workflow": "/diff/"}', WorkflowFile("/diff/", None)),
        ('{"workflow": "/diff/", "pin": 0}', WorkflowFile("/diff/", 0)),
        ('{"contestant": "code"}', FromContestant("code", None)),
        ('{"contestant": "code", "part": 2}', FromContestant("code", 2)),
        ('{"step": "solution", "output": "log"}', FromStep("solution", "log")),
        ('{"runs": ["r1", "r2"]}', RunsFile(["r1", "r2"])),
        ('{"task": "/lock.json", "set": "task"}', TaskLock("/lock.json", "task")),
        ('{"value": ["1", "2.5"]}', PerRun([Plain("1"), Plain("2.5")])),
        (
            '{"task": ["/1.in", "/2.in"]}',
            PerRun([TaskFile("/1.in"), TaskFile("/2.in")]),
        ),
        (
            '{"contestant": "a", "part": [1, 2]}',
            PerRun([FromContestant("a", 1), FromContestant("a", 2)]),
        ),
        ('{"folder": null}', None),
        ('{"folder": {"contestant": "code"}}', InFolder(FromContestant("code", None))),
        (
            '{"folder": {"task": ["/1.in", "/2/"]}}',
            PerRun([InFolder(TaskFile("/1.in")), InFolder(TaskFile("/2/"))]),
        ),
    ],
)
def test_each_kind_of_value_is_read_from_its_json(text: str, value: object) -> None:
    assert read(text, "data") == value


def test_a_pointer_of_no_kind_fails_the_step_naming_its_port() -> None:
    with pytest.raises(PrimitiveError, match=r"^the port data is given a pointer"):
        read('{"seed": 3}', "data")
