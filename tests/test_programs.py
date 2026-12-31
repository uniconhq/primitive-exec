"""The program run in-process: its inputs, and every program it runs, each in
an isolate box of its own.

The tests that run programs need root and isolate, so they run in the
privileged test container, where `UNICON_TESTS_IN_BOXES` makes a skip a failure.
"""

import io
import itertools
import json
import os
import re
import resource
import signal
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from exec import box, inputs, programs, report, shared
from exec.compile import cache
from exec.compile.environment import LockedSet
from exec.excerpt import Excerpt
from support import (
    BOX_USERS,
    CACHE_CAP_BYTES,
    CONTESTANT,
    GAME_LINKS,
    NOTES,
    SECRET,
    STEP_MEMORY_MB,
    TASK,
    Programs,
    Spec,
    Task,
    TestItem,
    by_run,
    declaration,
    facts_of,
    filters_with,
    game,
    prepared,
    stepped,
    write_lock,
    write_step,
)
from support import (
    PROGRAMS_PROGRAM as PROGRAM,
)
from support import (
    programs_batch_inputs as batch_inputs,
)

IN_BOXES = os.environ.get("UNICON_TESTS_IN_BOXES") == "1"
EXEC_OUTCOMES = ("time_limit", "memory_limit", "output_limit", "crashed")


@pytest.fixture
def boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give interact the tests' box users and step memory, or skip a test
    that runs programs where interact cannot make boxes."""
    able = sys.platform == "linux" and os.geteuid() == 0
    if not (able and Path(box.ISOLATE).is_file()):
        if IN_BOXES:
            pytest.fail("the test container has no root with isolate")
        pytest.skip("runs programs in isolate boxes: run in the test container")
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, BOX_USERS)
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, STEP_MEMORY_MB)


class Batch:
    """One run of interact over a batch: its `outputs.json`, and the facts of
    each item by run."""

    def __init__(self, work: Path, document: dict[str, Any]) -> None:
        self.work = work
        self.document = document

    @property
    def outputs(self) -> dict[str, dict[str, Any]]:
        return by_run(self.document)

    def facts(self, run: str) -> dict[str, dict[str, Any]]:
        return facts_of(self.work, self.outputs[run])


@pytest.fixture
def run(boxes: None, tmp_path: Path) -> Any:
    """Run interact in-process over a batch of test items, each call in a
    working directory of its own."""
    count = itertools.count()

    def batch(items: list[TestItem]) -> Batch:
        work = tmp_path / f"work-{next(count)}"
        batch_inputs(work, items)
        assert stepped(work) == 0
        document: dict[str, Any] = json.loads(
            (work / "outputs.json").read_text(encoding="utf-8")
        )
        return Batch(work, document)

    return batch


def one(run: Any, programs: Programs, links: list[str]) -> dict[str, dict[str, Any]]:
    """Run one item and return its facts, checking its outcome."""
    done = run([("main-1", programs, links)])
    assert "error" not in done.document, done.document
    assert done.outputs["main-1"]["outcome"] == "finished"
    facts: dict[str, dict[str, Any]] = done.facts("main-1")
    return facts


def program(args: str, **options: Any) -> Spec:
    """A program playing `PROGRAM`'s case `args`."""
    return Spec(PROGRAM, args, **options)


# The game.


def test_the_guessing_game_correct_wrong_and_too_slow(run: Any) -> None:
    """A slow contestant over its time limit stops the judge before it reads the
    contestant gone, so the judge gives no values, only why."""
    done = run(
        [
            ("main-guess", game("guess"), GAME_LINKS),
            ("main-wrong", game("wrong"), GAME_LINKS),
            ("main-slow", game("slow"), GAME_LINKS),
        ]
    )
    outputs = done.outputs
    right = done.facts("main-guess")
    assert right["judge"]["values"] == {
        "verdict": "accepted",
        "message": "found",
        "guesses": 10,
    }
    assert right["contestant"]["ended"] == "finished"
    assert outputs["main-guess"]["judge.guesses"] == 10
    assert outputs["main-guess"]["judge.verdict"] == "accepted"
    assert outputs["main-guess"]["contestant.ended"] == "finished"
    assert outputs["main-guess"]["contestant.facts"] == {
        "file": "out/1/contestant.json"
    }

    wrong = done.facts("main-wrong")
    assert wrong["judge"]["values"] == {
        "verdict": "wrong_answer",
        "message": "too many guesses",
    }
    assert "judge.guesses" not in outputs["main-wrong"]

    slow = done.facts("main-slow")
    assert slow["contestant"]["ended"] == "time_limit"
    assert slow["contestant"]["time_ms"] >= 1000
    assert "stopped_by" not in slow["contestant"]
    assert slow["judge"]["stopped_by"] == "contestant"
    assert slow["judge"]["ended"] == "crashed"
    assert slow["judge"]["signal"] == "SIGKILL"
    assert "values" not in slow["judge"]
    stopped = "it did not finish but was stopped when contestant ended"
    assert slow["judge"]["values_error"] == stopped
    assert outputs["main-slow"]["judge.values_error"] == stopped
    assert outputs["main-slow"]["outcome"] == "finished"
    assert slow["judge"]["ended_at"] >= slow["contestant"]["ended_at"]


def test_a_contestant_that_leaves_early_is_judged_by_the_judge(run: Any) -> None:
    facts = one(run, game("leave"), GAME_LINKS)
    assert facts["contestant"]["ended"] == "finished"
    assert facts["judge"]["values"]["verdict"] == "wrong_answer"
    assert facts["judge"]["values"]["message"] == "the program stopped guessing"
    assert facts["judge"]["ended_at"] >= facts["contestant"]["ended_at"]


def test_a_judge_that_crashes_judges_nothing(run: Any) -> None:
    facts = one(run, game("guess", "crash"), GAME_LINKS)
    judge = facts["judge"]
    assert judge["ended"] == "crashed"
    assert "values" not in judge and "stopped_by" not in judge
    assert (
        judge["values_error"] == "it did not finish but crashed or exited with an error"
    )
    assert "signal" not in judge
    assert facts["contestant"]["ended"] == "finished"
    assert judge["ended_at"] < facts["contestant"]["ended_at"]


def test_a_judge_that_crashes_always_ends_before_the_contestant_it_let_go(
    run: Any,
) -> None:
    """The contestant waiting on a judge that crashed ends only once interact
    lets it see the judge gone, often in the same millisecond: 6 of 40 ended
    at the judge's time when each wake's time was the clock's alone, which
    the verdict script reads as a judge that ended after the contestant."""
    items = [(f"main-{n}", game("guess", "crash"), GAME_LINKS) for n in range(40)]
    done = run(items)
    assert "error" not in done.document, done.document
    for name, _, _ in items:
        facts = done.facts(name)
        assert facts["judge"]["ended"] == "crashed"
        assert facts["contestant"]["ended"] == "finished"
        assert facts["judge"]["ended_at"] < facts["contestant"]["ended_at"], name


def test_a_judge_over_its_own_memory_stops_the_contestant(run: Any) -> None:
    facts = one(run, game("guess", "grow", judge_memory_limit=64), GAME_LINKS)
    assert facts["judge"]["ended"] == "memory_limit"
    assert facts["judge"]["memory_kb"] >= 48 * 1024
    assert "stopped_by" not in facts["judge"]
    assert facts["contestant"]["stopped_by"] == "judge"
    assert facts["contestant"]["memory_kb"] < 48 * 1024


def test_a_judge_over_its_own_time_stops_the_contestant(run: Any) -> None:
    programs = game("sleep")
    programs["judge"] = Spec(PROGRAM, "spin", cpu_time_limit=0.5, manifest=NOTES)
    facts = one(run, programs, GAME_LINKS)
    assert facts["judge"]["ended"] == "time_limit"
    assert facts["judge"]["time_ms"] >= 500
    assert facts["contestant"]["stopped_by"] == "judge"


@pytest.mark.parametrize(
    ("contestant", "judge"),
    [
        ("hang-up", "pipe"),
        ("hang-up-fail", "pipe"),
        ("hang-up-fail", "judge-pipe"),
    ],
)
def test_a_judge_killed_by_the_closed_pipe_ends_after_the_contestant(
    run: Any, contestant: str, judge: str
) -> None:
    """A native judge writing to a contestant that has ended dies of `SIGPIPE`,
    and only once interact has seen the contestant end: the fact that tells it
    from a judge that crashed on its own. A verdict written first is not
    read, as the judge did not finish."""
    facts = one(run, game(contestant, judge), GAME_LINKS)
    assert facts["judge"]["ended"] == "crashed"
    assert facts["judge"]["signal"] == "SIGPIPE"
    assert facts["judge"]["ended_at"] >= facts["contestant"]["ended_at"]
    assert "values" not in facts["judge"]
    assert (
        facts["judge"]["values_error"]
        == "it did not finish but crashed or exited with an error"
    )
    assert facts["contestant"]["ended"] == (
        "finished" if contestant == "hang-up" else "crashed"
    )


@pytest.mark.parametrize(
    ("contestant", "judge", "said"),
    [
        ("hang-up", "pipe-python", None),
        ("guess", "farewell", None),
        ("guess", "farewell-native", "SIGPIPE"),
    ],
)
def test_a_judge_that_writes_to_a_contestant_that_left_ends_after_it(
    run: Any, contestant: str, judge: str, said: str | None
) -> None:
    """A Python judge writing to a contestant that has ended raises and exits
    1, with no signal, and a native one dies of `SIGPIPE`; either ends after
    the contestant and gives no values, though it wrote a verdict first."""
    facts = one(run, game(contestant, judge), GAME_LINKS)
    assert facts["judge"]["ended"] == "crashed"
    assert facts["judge"].get("signal") == said
    assert facts["judge"]["ended_at"] >= facts["contestant"]["ended_at"]
    assert "values" not in facts["judge"]
    assert (
        facts["judge"]["values_error"]
        == "it did not finish but crashed or exited with an error"
    )
    assert facts["contestant"]["ended"] == "finished"


@pytest.mark.parametrize("stops_others", [False, True])
def test_a_program_stopped_gives_no_values(run: Any, stops_others: bool) -> None:
    """A judge that wrote a `wrong_answer` and waits is stopped for the
    contestant's limit, whether or not it stops the others: it did not finish,
    so none of its values are read and `judge.values_error` says why, and
    the step still succeeds."""
    programs = game("sleep", "judge-wait", contestant_time_limit=0.5)
    programs["judge"] = replace(programs["judge"], stops_others=stops_others)
    done = run([("main-1", programs, GAME_LINKS)])
    facts = done.facts("main-1")
    outputs = done.outputs["main-1"]
    assert facts["contestant"]["ended"] == "time_limit"
    assert facts["contestant"]["stopped_by"] == "wall_clock"
    assert facts["judge"]["stopped_by"] == "contestant"
    assert "values" not in facts["judge"]
    stopped = "it did not finish but was stopped when contestant ended"
    assert facts["judge"]["values_error"] == stopped
    assert outputs["judge.values_error"] == stopped
    assert "judge.verdict" not in outputs
    assert outputs["outcome"] == "finished"


def test_a_program_that_never_flushes_ends_at_its_wall_clock(run: Any) -> None:
    """Two programs each waiting on the other use no CPU: the first wall
    clock to run out, the contestant's, twice its time limit and a second,
    ends it as a `time_limit`, stopped by the wall clock, and it stops the
    judge."""
    facts = one(run, game("unflushed", contestant_time_limit=0.5), GAME_LINKS)
    contestant = facts["contestant"]
    assert contestant["ended"] == "time_limit"
    assert contestant["stopped_by"] == "wall_clock"
    assert contestant["time_ms"] < 500
    assert 2000 <= contestant["ended_at"] < 4000
    assert facts["judge"]["stopped_by"] == "contestant"
    assert "values" not in facts["judge"]


def test_an_outcome_value_it_does_not_list_is_a_values_error(run: Any) -> None:
    """The judge's verdict is an outcome of `accepted` or `wrong_answer`;
    a judge that finished writing `time_limit` gives no values, and the
    step still succeeds."""
    done = run([("main-1", game("guess", "word"), GAME_LINKS)])
    facts = done.facts("main-1")
    outputs = done.outputs["main-1"]
    error = "its verdict is 'time_limit', not one of accepted, wrong_answer"
    assert facts["judge"]["ended"] == "finished"
    assert facts["judge"]["values_error"] == error
    assert "values" not in facts["judge"]
    assert outputs["judge.values_error"] == error
    assert outputs["outcome"] == "finished"


# Stopping.


@pytest.mark.parametrize(
    ("case", "limits", "ended"),
    [
        ("grow", {"memory_limit": 32}, "memory_limit"),
        ("spin", {"cpu_time_limit": 0.3}, "time_limit"),
        ("flood", {}, "output_limit"),
    ],
)
def test_a_program_over_its_limit_stops_the_others(
    run: Any, case: str, limits: dict[str, float], ended: str
) -> None:
    programs = {
        "a": program("sleep"),
        "over": program(case, **limits),
        "c": program("sleep", cpu_time_limit=5),
    }
    facts = one(run, programs, [])
    assert facts["over"]["ended"] == ended
    assert "stopped_by" not in facts["over"]
    for name in ("a", "c"):
        assert facts[name]["stopped_by"] == "over"
        assert facts[name]["ended"] == "crashed"
        assert facts[name]["signal"] == "SIGKILL"
        assert facts[name]["ended_at"] >= facts["over"]["ended_at"]
        assert facts[name]["ended_at"] < 2500


def test_stops_others_stops_them_however_it_ends(run: Any) -> None:
    programs = {
        "a": program("leave", stops_others=True),
        "b": program("sleep", cpu_time_limit=5),
    }
    facts = one(run, programs, [])
    assert facts["a"]["ended"] == "finished"
    assert facts["b"]["stopped_by"] == "a"
    assert facts["b"]["ended_at"] < 2000


COMPLAINING = """
import sys, time
words = open("/data/args").read().split()
if words[0] == "flood":
    while True:
        sys.stderr.write("flood " * 10_000)
for link in words[1:]:
    print(words[0], file=open(f"/pipes/to_{link}", "w"))
    open(f"/pipes/from_{link}").readline()
print("this is", words[0], file=sys.stderr)
sys.exit(words[0] == "bad")
"""


def test_each_linked_program_has_its_own_standard_error(run: Any) -> None:
    """Each program's is an output of its own, and never among its facts,
    which a verdict script reads and a workflow may show."""
    programs = {
        "good": Spec(COMPLAINING, "good bad"),
        "bad": Spec(COMPLAINING, "bad good"),
        "still": program("leave"),
    }
    done = run([("main-1", programs, ["good -> bad", "bad -> good"])])
    outputs = done.outputs["main-1"]
    assert outputs["good.stderr"] == "this is good\n"
    assert outputs["bad.stderr"] == "this is bad\n"
    assert "still.stderr" not in outputs
    assert (outputs["good.ended"], outputs["bad.ended"]) == ("finished", "crashed")
    assert all("stderr" not in facts for facts in done.facts("main-1").values())


def test_a_linked_program_that_floods_its_standard_error_stops_at_its_time(
    run: Any,
) -> None:
    programs = {
        "loud": Spec(COMPLAINING, "flood", cpu_time_limit=0.5),
        "other": program("sleep", cpu_time_limit=5),
    }
    outputs = run([("main-1", programs, [])]).outputs["main-1"]
    assert outputs["loud.ended"] == "time_limit"
    assert outputs["loud.stderr"].endswith(
        ("flood ", "flood", "f", "fl", "flo", "floo")
    )
    assert outputs["other.stopped_by"] == "loud"
    assert "other.stderr" not in outputs


def test_a_program_stopped_while_its_box_starts_is_stopped(tmp_path: Path) -> None:
    """isolate 2.7 says this when a stop reaches it as it waits for its box."""
    (tmp_path / "meta").write_text(
        "status:XX\n"
        "message:Proxy failed before it passed box_pid: Interrupted system call\n"
        "killed:1\n"
    )

    def stopping() -> box.Program:
        keeper = SimpleNamespace(
            stdout=io.BytesIO(),
            pid=os.getpid(),
            send_signal=lambda _: None,
            wait=lambda: 2,
        )
        reading, writing = os.pipe()
        os.close(writing)
        errors = Excerpt(reading)
        return box.Program(keeper, -1, errors, tmp_path, "the program b")  # type: ignore[arg-type]

    with pytest.raises(shared.PrimitiveError, match="could not run the program b"):
        stopping().wait()
    program = stopping()
    program.stop()
    assert program.wait().interrupted


def test_a_program_ending_without_stops_others_leaves_the_others(run: Any) -> None:
    programs = {
        "a": program("leave"),
        "b": program("end", manifest=NOTES),
    }
    facts = one(run, programs, ["a -> b"])
    assert "stopped_by" not in facts["b"]
    assert facts["b"]["ended"] == "finished"
    assert facts["b"]["values"]["message"] == ""


# Links.


def test_a_pair(run: Any) -> None:
    programs = {"a": program("say hello"), "b": program("end", manifest=NOTES)}
    assert one(run, programs, ["a -> b"])["b"]["values"]["message"] == "hello"


def test_a_chain_of_three(run: Any) -> None:
    programs = {
        "a": program("say 1"),
        "b": program("add 2"),
        "c": program("end", manifest=NOTES),
    }
    assert one(run, programs, ["a -> b", "b -> c"])["c"]["values"]["message"] == "1 2"


def test_a_ring(run: Any) -> None:
    programs = {
        "a": program("ring x", manifest=NOTES),
        "b": program("add y"),
        "c": program("add z"),
    }
    facts = one(run, programs, ["a -> b", "b -> c", "c -> a"])
    assert facts["a"]["values"]["message"] == "x y z"


def test_each_link_is_a_pipe_file_each_way(run: Any) -> None:
    """Every link is a pipe under `/pipes`, `to_<reader>` for its writer and
    `from_<writer>` for its reader, however many a program has; its working
    directory holds none."""
    programs = {
        "x": program("hub", manifest=NOTES),
        "y": program("add d"),
        "z": program("add c"),
    }
    links = ["x -> z", "x -> y", "z -> x", "y -> x"]
    facts = one(run, programs, links)
    pipes = "['from_y', 'from_z', 'to_y', 'to_z']"
    assert facts["x"]["values"]["message"] == f"[] {pipes} ['a c', 'b d']"
    for name in ("y", "z"):
        assert facts[name]["ended"] == "finished"


def test_a_pipe_opened_after_the_other_program_left_does_not_wait(run: Any) -> None:
    """A program opening its pipes once the program at the other end has
    ended reads what was left and then the end, and its write fails, rather
    than waiting until its wall clock."""
    programs = {"a": program("say hi"), "b": program("late 1", manifest=NOTES)}
    facts = one(run, programs, ["a -> b", "b -> a"])
    assert facts["b"]["ended"] == "finished"
    assert facts["b"]["values"]["message"] == "['hi\\n'] ['EPIPE']"
    assert facts["b"]["ended_at"] < 2500


def test_a_box_holds_only_its_own_ends_of_its_pipes(run: Any) -> None:
    programs = {
        "a": program("fds", manifest=NOTES, stops_others=True),
        "b": program("sleep"),
        "c": program("sleep"),
    }
    facts = one(run, programs, ["a -> b", "b -> a", "b -> c", "c -> b"])
    assert json.loads(facts["a"]["values"]["message"]) == ["pipe:", "pipe:"]


def test_standard_input_is_empty(run: Any) -> None:
    """A program's standard input is empty, even beside data named `stdin`."""
    programs = {
        "a": program("stdin", manifest=NOTES, data={"stdin": b"hidden\n"}),
        "b": program("say hi"),
    }
    facts = one(run, programs, ["b -> a"])
    assert facts["a"]["values"]["message"] == "'' True"


@pytest.fixture(params=["bare", "one file covered"])
def proc(run: Any, request: pytest.FixtureRequest) -> Iterator[None]:
    """The container's /proc, and that with a file mounted over one of its own,
    as NVIDIA's toolkit does in every container given a GPU."""
    if request.param == "bare":
        yield
        return
    subprocess.run(["mount", "--bind", "/etc/hostname", "/proc/version"], check=True)
    yield
    subprocess.run(["umount", "/proc/version"], check=True)


def test_a_program_reads_no_other_programs_files(run: Any, proc: None) -> None:
    """The other box's folder is not in this one, no process of the other
    box is to be seen, and neither its pipe nor its standard output can be
    opened the other way through `/proc/self/fd`, so it cannot write what
    it reads or read what it writes."""
    programs = {
        "secret": program("secret", data=SECRET),
        "pry": program("pry 0", manifest=NOTES, stops_others=True),
    }
    facts = one(run, programs, ["secret -> pry", "pry -> secret"])
    seen = json.loads(facts["pry"]["values"]["message"])
    assert seen["found"] == ["ENOENT", "EACCES", "EACCES"], seen
    assert seen["seen"] <= 1, seen
    assert "done" not in seen["tried"], seen
    assert facts["secret"]["stopped_by"] == "pry"


def test_a_program_can_neither_turn_a_link_round_nor_change_it(run: Any) -> None:
    """Each end opens only the way the link runs, and neither program can
    change who may open it or how much it holds, so the other can always
    open its end and write what fits in a pipe."""
    programs = {
        "a": program("pipe-ways", manifest=NOTES, stops_others=True),
        "b": program("sleep"),
        "c": program("sleep"),
    }
    facts = one(run, programs, ["a -> c", "a -> b", "c -> a", "b -> a"])
    kept = ["EACCES", "EPERM", "EPERM", "EPERM", "EPERM"]
    assert json.loads(facts["a"]["values"]["message"]) == {"to": kept, "from": kept}


def test_standard_output_cannot_be_reopened(run: Any) -> None:
    """Standard output is an anonymous pipe, root's, so a program cannot
    change its mode or reopen it for reading through `/proc/self/fd`."""
    programs = {
        "a": program("streams", manifest=NOTES, stops_others=True),
        "b": program("sleep"),
    }
    facts = one(run, programs, ["a -> b", "b -> a"])
    assert json.loads(facts["a"]["values"]["message"]) == ["EPERM", "EACCES"]


# Boxes.


def test_each_box_has_its_own_tmpfs(run: Any) -> None:
    """One program filling its `/tmp` leaves the other's free: each box's
    tmpfs is its own, as large as its memory limit."""
    programs = {
        "a": program("fill 40"),
        "b": program("free 40", manifest=NOTES, stops_others=True),
    }
    facts = one(run, programs, ["a -> b"])
    message = facts["b"]["values"]["message"]
    assert facts["b"]["ended"] == "finished", facts
    free = int(message.split()[1])
    assert free >= 50, message
    assert facts["a"]["memory_kb"] >= 40 * 1024
    assert facts["a"]["stopped_by"] == "b"


def test_memory_is_charged_only_to_its_own_box(run: Any) -> None:
    programs = {
        "big": program("hold 100", memory_limit=160),
        "small": program("small", manifest=NOTES, stops_others=True),
    }
    facts = one(run, programs, ["big -> small"])
    assert facts["big"]["memory_kb"] >= 100 * 1024
    assert facts["small"]["memory_kb"] < 32 * 1024
    assert facts["small"]["values"]["message"] == "small"


def test_a_program_over_its_own_memory_is_charged_only_its_own(run: Any) -> None:
    programs = {
        "hold": program("hold 30", memory_limit=64),
        "grow": program("grow once held", memory_limit=48),
    }
    facts = one(run, programs, ["hold -> grow"])
    assert facts["grow"]["ended"] == "memory_limit"
    assert facts["grow"]["memory_kb"] <= 49 * 1024
    assert facts["hold"]["ended"] == "crashed"
    assert facts["hold"]["stopped_by"] == "grow"
    assert 30 * 1024 <= facts["hold"]["memory_kb"] < 48 * 1024


def test_each_item_has_fresh_boxes(run: Any) -> None:
    done = run(
        [
            ("main-1", {"a": program("leave-tmp", manifest=NOTES)}, []),
            ("main-2", {"a": program("find-tmp", manifest=NOTES)}, []),
        ]
    )
    assert done.facts("main-2")["a"]["values"]["message"] == "[] []"
    assert done.outputs["main-2"]["a.facts"] == {"file": "out/2/a.json"}


def test_eight_programs_run_side_by_side(run: Any) -> None:
    names = [f"p{number}" for number in range(8)]
    programs = {name: program("say 1") for name in names[:-1]}
    programs[names[-1]] = program("end", manifest=NOTES)
    links = [f"{writer} -> {names[-1]}" for writer in names[:-1]]
    facts = one(run, programs, links)
    assert len(facts) == 8
    assert facts[names[-1]]["values"]["message"] == "1"


# The box's walls, copied from exec.


@pytest.mark.parametrize("folder", [".", "/tmp", "/dev/shm"])
def test_filling_a_tmpfs_is_over_the_memory_limit(run: Any, folder: str) -> None:
    """Every page a program writes to its box's tmpfs, `/tmp` or `/dev/shm`
    is its box's memory: filling one ends `memory_limit`, never the
    container's disk."""
    facts = one(run, {"a": program(f"fill-at {folder}", memory_limit=48)}, [])
    assert facts["a"]["ended"] == "memory_limit"


@pytest.mark.parametrize("folder", [".", "/tmp", "/dev/shm"])
def test_too_many_files_in_a_tmpfs_is_over_the_memory_limit(
    run: Any, folder: str
) -> None:
    """A box's tmpfs holds 60,000 files and folders across `.`, `/tmp` and
    `/dev/shm`: a program making more is told `ENOSPC`, and interact gives
    `memory_limit`."""
    # Reach the inode cap before the CPU cap, as the single-program case does.
    facts = one(
        run, {"a": program(f"many-at {folder}", cpu_time_limit=4, memory_limit=256)}, []
    )
    assert facts["a"]["ended"] == "memory_limit"


def test_a_tree_as_deep_as_the_box_holds_ends_only_its_own_program(run: Any) -> None:
    """isolate gives a box's tree back with a folder open at each level, so
    interact raises its own stack and open-files limits; a program nesting
    folders until the box has no inode left ends `memory_limit`, and the
    others go on."""
    programs = {
        "deep": program("nest", cpu_time_limit=20, memory_limit=256),
        "other": program("sleep", cpu_time_limit=20),
    }
    facts = one(run, programs, [])
    assert facts["deep"]["ended"] == "memory_limit"
    assert facts["other"]["stopped_by"] == "deep"


def test_a_fork_bomb_stops_at_the_process_limit(run: Any) -> None:
    programs = {"a": program("fork-bomb", manifest=NOTES)}
    facts = one(run, programs, [])
    assert facts["a"]["values"]["message"] == "stopped True"


def test_a_box_dev_holds_only_its_devices(run: Any) -> None:
    """A box's `/dev` holds four devices and the standard links, and the
    machine's block devices cannot even be named."""
    paths = "/dev/mem /dev/kmsg /dev/sda"
    programs = {"a": program(f"dev {paths}", manifest=NOTES)}
    seen = json.loads(one(run, programs, [])["a"]["values"]["message"])
    assert seen["dev"] == [
        "fd",
        "null",
        "random",
        "shm",
        "stderr",
        "stdin",
        "stdout",
        "urandom",
        "zero",
    ]
    assert seen["blocked"] == ["ENOENT", "ENOENT", "ENOENT"]


def test_a_box_has_no_image_jdk_configuration(run: Any) -> None:
    programs = {"a": program("etc", manifest=NOTES)}
    assert json.loads(one(run, programs, [])["a"]["values"]["message"]) == []


def test_a_box_reaches_no_network(run: Any) -> None:
    programs = {"a": program("net", manifest=NOTES)}
    message = one(run, programs, [])["a"]["values"]["message"]
    assert message != "done", message


def test_a_key_a_program_adds_is_refused(run: Any) -> None:
    """The box user's keyring is not namespaced, so a key would outlive the
    box; the box launcher's filter refuses the keyring calls, and isolate's
    `keyctl` too."""
    programs = {"a": program("keyring", manifest=NOTES)}
    assert json.loads(one(run, programs, [])["a"]["values"]["message"]) == {
        "add_key": "ENOSYS",
        "request_key": "ENOSYS",
        "keyctl": "ENOSYS",
    }


def test_a_program_can_watch_no_file(run: Any) -> None:
    """A file boxes share, such as an environment's, is one inode in every
    box that binds it, so a watch on it would see another grading open it:
    the box launcher's filter refuses inotify and fanotify, as isolate
    refuses F_NOTIFY."""
    programs = {"a": program("notify", manifest=NOTES)}
    assert json.loads(one(run, programs, [])["a"]["values"]["message"]) == {
        "inotify_init": "ENOSYS",
        "inotify_init1": "ENOSYS",
        "fanotify_init": "ENOSYS",
    }


def test_a_program_cannot_take_the_launchers_filter_off(run: Any) -> None:
    """The box launcher's filter is on beside isolate's, under
    `no_new_privs`, with no capability. A program cannot clear
    `no_new_privs`, and a filter it loads allowing every call is one more
    filter, so the keyring and inotify calls stay refused."""
    programs = {"a": program("filter", manifest=NOTES)}
    assert json.loads(one(run, programs, [])["a"]["values"]["message"]) == {
        "clear no_new_privs": "EINVAL",
        "allow all": "done",
        "add_key": "ENOSYS",
        "inotify_init1": "ENOSYS",
        "NoNewPrivs": "1",
        "Seccomp": "2",
        "Seccomp_filters": filters_with(3),
        "CapPrm": "0000000000000000",
        "CapEff": "0000000000000000",
    }


def test_the_step_is_capped_at_the_memory_it_was_given(run: Any) -> None:
    """The step's cgroup, which holds interact's own processes and every
    box, is capped at the memory the planner gave the step, whatever its
    items need within it: steps side by side in one slot stay within what
    the planner gave each."""
    one = {name: Spec(CONTESTANT, "leave") for name in ("a", "b")}
    two = {name: Spec(CONTESTANT, "leave", memory_limit=96) for name in ("a", "b")}
    done = run([("main-1", one, []), ("main-2", two, [])])
    assert "error" not in done.document, done.document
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
    run: Any, monkeypatch: pytest.MonkeyPatch, launcher: str, told: str
) -> None:
    """A launcher that cannot set its filter up would end every program as
    a crash, its message gone with the box's standard error: the
    step fails instead, saying what the launcher said, and nothing runs."""
    monkeypatch.setattr(box, "LAUNCHER", launcher)
    done = run([("main-1", game("guess"), GAME_LINKS)])
    assert set(done.document) == {"schema_version", "error"}
    assert done.document["error"].startswith("the box launcher's self-test failed")
    assert told in done.document["error"]
    assert not (done.work / "out").exists()


def test_a_hard_limit_below_what_isolate_needs_stops_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = resource.getrlimit

    def low(asked: int) -> tuple[int, int]:
        return (1024, 1024) if asked == resource.RLIMIT_NOFILE else real(asked)

    monkeypatch.setattr(resource, "getrlimit", low)
    monkeypatch.setattr(resource, "setrlimit", lambda *_: None)
    with pytest.raises(shared.PrimitiveError, match="hard limit on open files"):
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
        resource.RLIMIT_STACK: (box.ISOLATE_STACK, resource.RLIM_INFINITY),
        resource.RLIMIT_NOFILE: (box.ISOLATE_OPEN_FILES, 524288),
    }


# Outboxes and values.


def test_each_program_gives_back_its_outbox(run: Any) -> None:
    """Each program's outbox comes back as its `output`, with what it
    printed as `stdout`, linked or not."""
    programs = {
        "a": program("keep hello"),
        "b": program("end", manifest=NOTES),
        "c": program("say hi"),
    }
    done = run([("main-1", programs, ["a -> b"])])
    outputs = done.outputs["main-1"]
    assert outputs["outcome"] == "finished"
    folders = {}
    for name in programs:
        assert outputs[f"{name}.output"] == {"folder": f"out/1/{name}"}
        folder = done.work / "out" / "1" / name
        folders[name] = {path.name: path.read_text() for path in folder.iterdir()}
    assert folders == {
        "a": {"kept.txt": "kept", "stdout": ""},
        "b": {"message": "hello", "stdout": ""},
        "c": {"stdout": "hi\n"},
    }
    assert outputs["b.message"] == "hello"


@pytest.mark.parametrize(
    ("megabytes", "ended"), [(31, "finished"), (33, "output_limit")]
)
def test_each_program_has_the_whole_output_limit_of_its_own(
    run: Any, megabytes: int, ended: str
) -> None:
    """Each of two programs may give back 32 MB, as one alone may; one over
    it keeps only what it printed and stops the other. What it leaves is in
    its box's memory, so it is given room for it."""
    programs = {
        "a": program("sleep", cpu_time_limit=5),
        "big": program(f"leave-out {megabytes}", stops_others=True, memory_limit=128),
    }
    done = run([("main-1", programs, [])])
    facts = done.facts("main-1")
    assert facts["big"]["ended"] == ended
    assert facts["a"]["stopped_by"] == "big"
    left = sorted(path.name for path in (done.work / "out/1/big").iterdir())
    assert left == (["big", "stdout"] if ended == "finished" else ["stdout"])


def test_a_program_printing_over_the_limit_keeps_the_first_mb(run: Any) -> None:
    done = run([("main-1", {"over": program("flood")}, [])])
    assert done.facts("main-1")["over"]["ended"] == "output_limit"
    printed = done.work / "out/1/over/stdout"
    assert printed.stat().st_size == shared.KEPT_OVER_LIMIT


@pytest.mark.parametrize(
    ("files", "ended"),
    [
        (shared.OUTBOX_FILES // 2, "finished"),
        (shared.OUTBOX_FILES // 2 + 1, "output_limit"),
    ],
)
def test_each_program_has_an_equal_share_of_a_runs_outbox_entries(
    run: Any, files: int, ended: str
) -> None:
    """Each of two programs may give back half as many entries as one alone
    may; one over it keeps only what it printed and stops the other."""
    programs = {
        "a": program("sleep", cpu_time_limit=5),
        "big": program(f"leave-files {files}", stops_others=True),
    }
    done = run([("main-1", programs, [])])
    facts = done.facts("main-1")
    assert facts["big"]["ended"] == ended
    assert facts["a"]["stopped_by"] == "big"
    left = list((done.work / "out/1/big").iterdir())
    assert len(left) == (files + 1 if ended == "finished" else 1)


@pytest.mark.parametrize(
    ("judge", "fault"),
    [
        ("no-verdict", "its verdict is missing"),
        ("bad-number", "its guesses is 0, below its least, 1"),
    ],
)
def test_values_that_do_not_hold_are_that_programs_values_error(
    run: Any, judge: str, fault: str
) -> None:
    """A program that finished with values that do not hold gives none of
    them and `<name>.values_error` says why; the step still succeeds."""
    done = run([("main-1", game("leave", judge), GAME_LINKS)])
    outputs = done.outputs["main-1"]
    facts = done.facts("main-1")
    assert facts["judge"]["ended"] == "finished"
    assert facts["judge"]["values_error"] == fault
    assert "values" not in facts["judge"]
    assert outputs["judge.values_error"] == fault
    assert "judge.message" not in outputs
    assert "contestant.values_error" not in outputs
    assert outputs["outcome"] == "finished"


def test_a_link_left_in_an_outbox_is_not_copied(run: Any) -> None:
    done = run([("main-1", {"a": program("link-outbox", manifest=NOTES)}, [])])
    assert done.facts("main-1")["a"]["values"] == {"message": "linked"}
    left = sorted(path.name for path in (done.work / "out/1/a").iterdir())
    assert left == ["message", "stdout"]


def test_an_outbox_swapped_for_a_link_reads_nothing_for_the_program(
    run: Any, tmp_path: Path
) -> None:
    """The box's user owns `/box`, so a program can put a link where its
    outbox was, to a folder of root's the box cannot name; exec opens the
    outbox without following it, so its values do not hold and nothing of
    root's is read."""
    hidden = tmp_path / "hidden"
    hidden.mkdir(mode=0o700)
    (hidden / "message").write_text("found\n")
    (hidden / "token").write_text("root-only-secret\n")
    (hidden / "token").chmod(0o600)
    programs = {"a": program(f"swap-outbox {hidden}", manifest=NOTES)}
    done = run([("main-1", programs, [])])
    facts = done.facts("main-1")
    assert facts["a"]["values_error"].startswith("its outbox could not be opened")
    assert done.outputs["main-1"]["outcome"] == "finished"
    assert "root-only" not in json.dumps(done.document) + json.dumps(facts)


def test_a_program_that_did_not_finish_gives_why_not_its_values(run: Any) -> None:
    programs = {
        "a": program("grow", memory_limit=32, manifest={"values": {"n": {}}}),
    }
    facts = one(run, programs, [])
    assert facts["a"]["ended"] == "memory_limit"
    assert "values" not in facts["a"]
    assert facts["a"]["values_error"] == (
        "it did not finish but used more memory than allowed"
    )


# Inputs.


def test_the_declaration_names_every_fact() -> None:
    port = declaration("programs")["inputs"]["programs"]
    assert tuple(port["outputs"]) == (
        "output",
        *programs.FACTS,
        "log",
        "stderr",
        "facts",
    )
    assert port["outputs"]["log"]["once"] is True
    ended = port["outputs"]["ended"]
    assert ended["type"] == "outcome"
    assert list(ended["outcomes"]) == ["finished", *EXEC_OUTCOMES]
    assert set(programs.FACTS) <= inputs.own_names(several=True)
    assert set(report.ENDED) == set(EXEC_OUTCOMES)
    assert len(port["inputs"]) == 12


LOCKED = LockedSet(Path("in/task/lock.json"), "task", "file:///store")


def item(programs: dict[str, Any], links: list[str] | None = None) -> dict[str, Any]:
    """A run's ports as `read_item` takes them."""
    ports: dict[str, Any] = {"programs": programs}
    if links is not None:
        ports["links"] = links
    return ports


def entry(**more: Any) -> dict[str, Any]:
    source = {"program": [Path("in/p")], "language": "python", "environment": LOCKED}
    return source | {"cpu_time_limit": 1, "memory_limit": 64} | more


@pytest.mark.parametrize(
    ("given", "fault"),
    [
        (item({}), "does not hold one to 8 programs"),
        (
            item({f"p{n}": entry() for n in range(9)}),
            "does not hold one to 8 programs",
        ),
        (item({"Judge": entry()}), "names a program 'Judge', not a name"),
        (item({"a" * 65: entry()}), "not a name"),
        (item({"wall_clock": entry()}), "names a program wall_clock"),
        (item({"a": entry(), "b": entry()}, ["a->b"]), "not <from> -> <to>"),
        (item({"a": entry()}, ["a -> b"]), "links b, not one of its programs"),
        (item({"a": entry()}, ["a -> a"]), "links a to itself"),
        (
            item({"a": entry(), "b": entry()}, ["a -> b", "a -> b"]),
            "gives a -> b twice",
        ),
        (item({"a": entry(stops_others="yes")}), "stops_others of program a"),
        (item({"a": entry(cpu_time_limit=0.0001)}), "under a millisecond"),
        (item({"a": entry(wall_time_limit=0.0001)}), "under a millisecond"),
        (item({"a": entry(memory_limit=0.0001)}), "under a kilobyte"),
        (item({"a": entry(cpu_time_limit=True)}), "is not a positive number"),
        (item({"a": entry(language="go")}), "language of program a of run main-1"),
        (
            item({"a": entry(manifest=Path("in/m"))}),
            "declares ended, a name exec gives already",
        ),
    ],
)
def test_inputs_that_do_not_hold_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: dict[str, Any], fault: str
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "m").write_text("values: {ended: {}}\n")
    with pytest.raises(shared.PrimitiveError) as raised:
        inputs.read_item("main-1", 1, given)
    assert fault in str(raised.value)


@pytest.mark.parametrize(
    ("more", "message"),
    [
        (
            {"wall_time_limit": True},
            "the input named wall_time_limit of program a of run main-1 is not a "
            "positive number",
        ),
        (
            {"stops_others": "yes"},
            "the input named stops_others of program a of run main-1 is not true "
            "or false",
        ),
        (
            {"data": {"a b": Path("in/p")}},
            "the input named data of program a of run main-1 names an item "
            "'a b', not a plain name",
        ),
    ],
)
def test_an_input_that_does_not_hold_is_named_with_its_program(
    more: dict[str, Any], message: str
) -> None:
    with pytest.raises(shared.PrimitiveError) as raised:
        inputs.read_item("main-1", 1, item({"a": entry(**more)}))
    assert str(raised.value) == message


def test_each_program_takes_the_one_program_forms_inputs(tmp_path: Path) -> None:
    """A program of this form takes the inputs a program of the one-program
    form takes: several items, an entry, data and both time limits."""
    task = tmp_path / TASK
    (task / "p").mkdir(parents=True)
    (task / "f").write_text("")
    given = entry(
        program=[Task("p/"), Task("f")],
        entry="f",
        data={"input": Task("f")},
        wall_time_limit=2,
        environment=write_lock(tmp_path, "linux-64", {}),
    )
    write_step(tmp_path, [("main-1", item({"a": given}))])
    (read,) = prepared(tmp_path)
    (program,) = read.programs
    assert read.form == "programs"
    assert program.source.program == (task / "p", task / "f")
    assert program.source.entry == "f"
    assert program.data == {"input": task / "f"}
    assert (program.cpu_time_limit, program.wall_time_limit) == (1, 2)


def test_a_batch_of_more_programs_than_box_users_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache, "CACHE", tmp_path)
    monkeypatch.setenv(cache.CAP_VARIABLE, CACHE_CAP_BYTES)
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, "60000-60001")
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, STEP_MEMORY_MB)
    programs = {name: Spec(CONTESTANT, "leave") for name in ("a", "b", "c")}
    batch_inputs(tmp_path / "work", [("main-1", programs, [])])
    assert stepped(tmp_path / "work") == 0
    result = json.loads((tmp_path / "work" / "outputs.json").read_text())
    assert "a run has 3 programs" in result["error"]


def test_a_signal_has_its_name() -> None:
    assert programs.signal_name(signal.SIGPIPE) == "SIGPIPE"
    assert programs.signal_name(200) == "signal 200"


MB = 1024 * 1024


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
    a limit, for the run's memory limits, its copies and the step's own, the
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


def test_a_run_whose_programs_together_do_not_fit_runs_nothing(
    boxes: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The programs run side by side, so their memory limits and copies are
    added up: two of 512 MB, each of which fits alone, do not fit together
    in what a step of 1088 MB leaves, and the batch is refused before any
    program runs, an error of the step, not a program the step's limit
    kills."""
    monkeypatch.setattr(box, "CONTAINER_MEMORY", tmp_path / "none")
    monkeypatch.setenv(box.BOX_USERS_VARIABLE, BOX_USERS)
    monkeypatch.setenv(box.STEP_MEMORY_VARIABLE, "1088")
    work = tmp_path / "work"
    played = game("guess", contestant_memory_limit=512, judge_memory_limit=512)
    batch_inputs(work, [("main-1", played, GAME_LINKS)])
    assert stepped(work) == 0
    result = json.loads((work / "outputs.json").read_text())
    assert result["error"].startswith("the run main-1 needs 1025 MB")
    assert not (work / "out").exists()
