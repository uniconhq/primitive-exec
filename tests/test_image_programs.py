"""The image, run on Docker as an interact step container is: privileged, as
root, through `userns.py`.
"""

from pathlib import Path

import pytest

from support import (
    GAME_LINKS,
    GUESSES,
    SECRET,
    Check,
    RunImage,
    Spec,
    TestItem,
    by_run,
    facts_of,
    game,
)
from support import (
    programs_batch_inputs as batch_inputs,
)
from support import (
    programs_container_limits as container_limits,
)

pytestmark = pytest.mark.image

CONTESTANT_CPP = """
#include <bits/stdc++.h>
int main() {
    std::string c;
    std::ifstream("/data/args") >> c;
    std::ofstream out("/pipes/to_judge");
    std::ifstream in("/pipes/from_judge");
    if (c == "hang-up") { in.get(); return 0; }
    int low = 1, high = 1000;
    for (;;) {
        int guess = (low + high) / 2;
        out << guess << std::endl;
        std::string answer;
        if (!(in >> answer)) return 0;
        if (answer == "higher") low = guess + 1;
        else if (answer == "lower") high = guess - 1;
        else return 0;
    }
}
"""

JUDGE_CPP = """
#include <bits/stdc++.h>
static void put(const char* name, const std::string& value) {
    std::ofstream(std::string("/box/out/") + name) << value << "\\n";
}
int main() {
    std::string c;
    std::ifstream("/data/args") >> c;
    std::ofstream out("/pipes/to_contestant");
    std::ifstream in("/pipes/from_contestant");
    if (c == "greet") {
        std::string y(1 << 20, 'y');
        out << y << std::flush;
    }
    int secret;
    std::ifstream("/data/secret") >> secret;
    for (int guesses = 1; guesses <= 20; guesses++) {
        int guess;
        if (!(in >> guess)) {
            put("message", "the program stopped guessing");
            put("verdict", "wrong_answer");
            return 0;
        }
        if (guess == secret) {
            put("message", "found");
            put("guesses", std::to_string(guesses));
            put("verdict", "accepted");
            out << "correct" << std::endl;
            return 0;
        }
        out << (guess < secret ? "higher" : "lower") << std::endl;
    }
    put("message", "too many guesses");
    put("verdict", "wrong_answer");
    return 0;
}
"""
"""A native judge, which `SIGPIPE` kills as it kills most: `greet` writes
1 MB before it reads, and `plain` reads first. The native contestant
`hang-up` reads one byte and leaves."""


def test_the_guessing_game_through_the_image(
    tmp_path: Path, run_image: RunImage, programs_check: Check
) -> None:
    """The inputs and the outputs are the contract's, each program's facts
    and the judge's values `<name>.<fact>`, and `<name>.facts` the file of
    its facts."""
    work = tmp_path / "work"
    items: list[TestItem] = [
        ("main-guess", game("guess"), GAME_LINKS),
        ("main-wrong", game("wrong"), GAME_LINKS),
        ("main-slow", game("slow"), GAME_LINKS),
    ]
    batch_inputs(work, items)
    result = run_image(work, container_limits(items))
    programs_check(
        result,
        {"contestant": frozenset(), "judge": frozenset(GUESSES["values"])},
    )
    outputs = by_run(result)
    assert outputs["main-guess"]["judge.guesses"] == 10
    assert outputs["main-guess"]["judge.verdict"] == "accepted"
    assert outputs["main-guess"]["contestant.ended"] == "finished"
    assert outputs["main-wrong"]["contestant.ended"] in ("finished", "crashed")
    assert outputs["main-slow"]["contestant.ended"] == "time_limit"
    assert outputs["main-slow"]["judge.stopped_by"] == "contestant"
    assert outputs["main-slow"]["judge.values_error"] == (
        "it did not finish but was stopped when contestant ended"
    )
    facts = facts_of(work, outputs["main-wrong"])
    assert facts["judge"]["values"]["verdict"] == "wrong_answer"
    assert outputs["main-slow"]["judge.facts"] == {"file": "out/3/judge.json"}


def test_native_programs_compile_and_play(tmp_path: Path, run_image: RunImage) -> None:
    """A native judge writing to a contestant that left dies of `SIGPIPE`,
    after the contestant ended."""

    def pair(contestant_case: str, judge_case: str) -> dict[str, Spec]:
        return {
            "contestant": Spec(CONTESTANT_CPP, contestant_case, language="cpp"),
            "judge": Spec(
                JUDGE_CPP,
                judge_case,
                language="cpp",
                cpu_time_limit=2,
                data=SECRET,
                manifest=GUESSES,
            ),
        }

    work = tmp_path / "work"
    items: list[TestItem] = [
        ("main-guess", pair("guess", "plain"), GAME_LINKS),
        ("main-hang-up", pair("hang-up", "greet"), GAME_LINKS),
    ]
    batch_inputs(work, items)
    outputs = by_run(run_image(work, container_limits(items)))
    assert outputs["main-guess"]["contestant.log"] == ""
    assert outputs["main-guess"]["judge.guesses"] == 10
    left = facts_of(work, outputs["main-hang-up"])
    assert left["contestant"]["ended"] == "finished"
    assert left["judge"]["signal"] == "SIGPIPE"
    assert left["judge"]["ended_at"] >= left["contestant"]["ended_at"]


def test_programs_the_container_cannot_hold_together_are_an_error_of_the_step(
    tmp_path: Path, run_image: RunImage
) -> None:
    """Two programs of 512 MB each, with their copies and the step's own
    room, do not fit a step of 1088 MB: exec says so before any program
    runs, rather than leave the step's limit to kill one and be read as its
    own memory limit."""
    played = game("guess", contestant_memory_limit=512, judge_memory_limit=512)
    items: list[TestItem] = [("main-1", played, GAME_LINKS)]
    batch_inputs(tmp_path / "work", items)
    limits = container_limits(items) | {"memory_mb": 1088}
    result = run_image(tmp_path / "work", limits)
    assert result["error"].startswith("the run main-1 needs 1025 MB")
    assert "step's 1088 MB leaves 1024 MB" in result["error"]


def test_a_linked_program_given_no_memory_limit_is_held_to_256_mb(
    tmp_path: Path, run_image: RunImage
) -> None:
    played = game("grow", contestant_time_limit=5, contestant_memory_limit=None)
    items: list[TestItem] = [("main-grow", played, GAME_LINKS)]
    limits = container_limits(items)
    assert limits["memory_mb"] == 1024 + 256 + 64
    batch_inputs(tmp_path / "work", items)
    outputs = by_run(run_image(tmp_path / "work", limits))["main-grow"]
    assert outputs["contestant.ended"] == "memory_limit"
    assert 200 * 1024 < outputs["contestant.memory_kb"] <= 256 * 1024


def test_a_judge_that_does_not_finish_gives_a_values_error(
    tmp_path: Path, run_image: RunImage
) -> None:
    """And no verdict, however the contestant ended; one that finishes gives its
    verdict, however the contestant ended."""
    finishes = {
        "main-guess": (game("guess"), True),
        "main-wrong": (game("wrong"), True),
        "main-leave": (game("leave"), True),
        "main-crash": (game("crash"), True),
        "main-slow": (game("slow"), False),
        "main-grow": (game("grow", contestant_memory_limit=48), False),
        "main-hang-up": (game("hang-up", "pipe"), False),
        "main-raise": (game("hang-up", "pipe-python"), False),
        "main-farewell": (game("guess", "farewell"), False),
        "main-judge-crash": (game("guess", "crash"), False),
    }
    work = tmp_path / "work"
    items: list[TestItem] = [
        (run, programs, GAME_LINKS) for run, (programs, _) in finishes.items()
    ]
    batch_inputs(work, items)
    outputs = by_run(run_image(work, container_limits(items)))
    for run, (_, finished) in finishes.items():
        assert ("judge.values_error" in outputs[run]) is not finished, run
        assert ("judge.verdict" in outputs[run]) is finished, run
