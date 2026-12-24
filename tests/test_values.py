"""What a step's job gives each port, read once as the step is laid out. The
JSON is what forge writes (`tests/test_plan_values.py` in forge)."""

import pytest

from exec.shared import PrimitiveError
from exec.values import (
    FromEntrant,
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
        ('{"entrant": "code"}', FromEntrant("code", None)),
        ('{"entrant": "code", "part": 2}', FromEntrant("code", 2)),
        ('{"step": "solution", "output": "log"}', FromStep("solution", "log")),
        ('{"runs": ["r1", "r2"]}', RunsFile(["r1", "r2"])),
        ('{"task": "/lock.json", "set": "task"}', TaskLock("/lock.json", "task")),
        ('{"value": ["1", "2.5"]}', PerRun([Plain("1"), Plain("2.5")])),
        (
            '{"task": ["/1.in", "/2.in"]}',
            PerRun([TaskFile("/1.in"), TaskFile("/2.in")]),
        ),
        (
            '{"entrant": "a", "part": [1, 2]}',
            PerRun([FromEntrant("a", 1), FromEntrant("a", 2)]),
        ),
        ('{"folder": null}', None),
        ('{"folder": {"entrant": "code"}}', InFolder(FromEntrant("code", None))),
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
