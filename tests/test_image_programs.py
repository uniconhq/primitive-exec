"""The image, run on Docker as an interact step container is: privileged, as
root, through `userns.py` (see `conftest.py`).

Every program is given as its source, which exec compiles before the
runs. The verdict script of `judgekit/interactive@v1` is run on exec's image
over the facts interact wrote, the two chained by hand as the forge will
chain them.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from support import (
    BOX_USERS,
    CACHE_CAP_BYTES,
    GAME_LINKS,
    GUESSES,
    ISOLATE_LIMITS,
    NAME,
    ROOT,
    SECRET,
    SIBLING_VERDICT,
    STEP_MEMORY_MB,
    TASK,
    Check,
    RunImage,
    Spec,
    Task,
    TestItem,
    attach,
    by_run,
    facts_of,
    game,
    write_step,
)
from support import (
    programs_batch_inputs as batch_inputs,
)
from support import (
    programs_container_limits as container_limits,
)

pytestmark = pytest.mark.image

ENTRANT_CPP = """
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
    std::ofstream out("/pipes/to_entrant");
    std::ifstream in("/pipes/from_entrant");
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
1 MB before it reads, and `plain` reads first. The native entrant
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
        "outputs_file",
        {"entrant": frozenset(), "judge": frozenset(GUESSES["values"])},
    )
    outputs = by_run(result)
    assert outputs["main-guess"]["judge.guesses"] == 10
    assert outputs["main-guess"]["judge.verdict"] == "accepted"
    assert outputs["main-guess"]["entrant.ended"] == "finished"
    assert outputs["main-wrong"]["entrant.ended"] in ("finished", "crashed")
    assert outputs["main-slow"]["entrant.ended"] == "time_limit"
    assert outputs["main-slow"]["judge.stopped_by"] == "entrant"
    assert outputs["main-slow"]["judge.values_error"] == (
        "it did not finish but was stopped when entrant ended"
    )
    facts = facts_of(work, outputs["main-wrong"])
    assert facts["judge"]["values"]["verdict"] == "wrong_answer"
    assert outputs["main-slow"]["judge.facts"] == {"file": "out/3/judge.json"}


def test_native_programs_compile_and_play(tmp_path: Path, run_image: RunImage) -> None:
    """A native judge and entrant, each compiled once for the batch, play
    the game, and a native judge writing to an entrant that left dies of
    `SIGPIPE`, after the entrant ended."""

    def pair(entrant_case: str, judge_case: str) -> dict[str, Spec]:
        return {
            "entrant": Spec(ENTRANT_CPP, entrant_case, language="cpp"),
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
    assert outputs["main-guess"]["entrant.log"] == ""
    assert outputs["main-guess"]["judge.guesses"] == 10
    left = facts_of(work, outputs["main-hang-up"])
    assert left["entrant"]["ended"] == "finished"
    assert left["judge"]["signal"] == "SIGPIPE"
    assert left["judge"]["ended_at"] >= left["entrant"]["ended_at"]


def test_programs_the_container_cannot_hold_together_are_an_error_of_the_step(
    tmp_path: Path, run_image: RunImage
) -> None:
    """Two programs of 512 MB each, side by side, with their copies and the
    step's own room, do not fit a step of 1088 MB, the compile box's and the
    step's own: exec says so before any program runs, rather than leave the
    step's limit to kill one and be read as its own memory limit."""
    played = game("guess", entrant_memory_limit=512, judge_memory_limit=512)
    items: list[TestItem] = [("main-1", played, GAME_LINKS)]
    batch_inputs(tmp_path / "work", items)
    limits = container_limits(items) | {"memory_mb": 1088}
    result = run_image(tmp_path / "work", limits)
    assert result["error"].startswith("the run main-1 needs 1025 MB")
    assert "step's 1088 MB leaves 1024 MB" in result["error"]


def verdicts(
    tmp_path: Path,
    run_image: RunImage,
    script: str,
    facts: list[tuple[str, dict[str, bytes]]],
) -> dict[str, Any]:
    """Run the verdict script on this image's one-program form over each
    item's facts, the entrant's and the judge's, as the `decide` step of
    `judgekit/interactive@v1` does, and return its outputs.json."""
    manifest = yaml.safe_load((SIBLING_VERDICT / "program.yaml").read_text())
    work = tmp_path / f"exec-{len(list(tmp_path.glob('exec-*')))}"
    task = work / TASK
    (task / "verdict").mkdir(parents=True)
    (task / "verdict" / "verdict.py").write_text(script)
    (task / "program.yaml").write_text(json.dumps(manifest))
    runs = []
    for number, (run, files) in enumerate(facts, 1):
        (task / str(number)).mkdir()
        for name, content in files.items():
            (task / str(number) / name).write_bytes(content)
        ports = {
            "program": [Task("verdict/")],
            "language": "python",
            "manifest": Task("program.yaml"),
            "cpu_time_limit": 5,
            "memory_limit": 64,
            "data": {name: Task(f"{number}/{name}") for name in files},
        }
        runs.append((run, ports))
    attach(work, runs)
    write_step(work, runs)
    return run_image(work)


def test_interactive_v1_judges_through_both_forms(
    tmp_path: Path, run_image: RunImage
) -> None:
    """interact plays each game, and for each whose judge finished the
    verdict script, compiled and run by exec given its manifest and the
    facts, finishes with its verdict and score: the judge's `accepted` or
    `wrong_answer`, a wrong answer for an entrant that left, and
    `runtime_error` for an entrant that crashed after the judge accepted.
    A judge that did not finish, stopped for the entrant's limit, killed by
    `SIGPIPE`, raising or crashing, gives `judge.values_error`, and the
    forge stops the run there, so the script never reads it."""
    folder = Path(os.environ.get("VERDICT_SCRIPT", SIBLING_VERDICT))
    if not (folder / "verdict.py").is_file():
        pytest.skip("no verdict script; set VERDICT_SCRIPT to its folder")
    script = (folder / "verdict.py").read_text()
    right, wrong = "accepted", "wrong_answer"
    expected = {
        "main-guess": (game("guess"), right),
        "main-wrong": (game("wrong"), wrong),
        "main-leave": (game("leave"), wrong),
        "main-crash": (game("crash"), "runtime_error"),
        "main-slow": (game("slow"), None),
        "main-grow": (game("grow", entrant_memory_limit=48), None),
        "main-hang-up": (game("hang-up", "pipe"), None),
        "main-raise": (game("hang-up", "pipe-python"), None),
        "main-farewell": (game("guess", "farewell"), None),
        "main-judge-crash": (game("guess", "crash"), None),
    }
    work = tmp_path / "work"
    items: list[TestItem] = [
        (run, programs, GAME_LINKS) for run, (programs, _) in expected.items()
    ]
    batch_inputs(work, items)
    outputs = by_run(run_image(work, container_limits(items)))
    facts = {
        run: {
            name: (work / outputs[run][f"{name}.facts"]["file"]).read_bytes()
            for name in ("entrant", "judge")
        }
        for run in expected
    }
    assert {run for run in expected if "judge.values_error" in outputs[run]} == {
        run for run, (_, verdict) in expected.items() if not verdict
    }

    judged = [(run, facts[run]) for run, (_, verdict) in expected.items() if verdict]
    result = by_run(verdicts(tmp_path, run_image, script, judged))
    assert {run: result[run]["ended"] for run in result} == {
        run: "finished" for run, (_, verdict) in expected.items() if verdict
    }
    assert {run: result[run]["verdict"] for run in result} == {
        run: verdict for run, (_, verdict) in expected.items() if verdict
    }
    assert {run: result[run]["score"] for run in result} == {
        run: int(verdict == right) for run, (_, verdict) in expected.items() if verdict
    }


def test_on_root_docker_the_image_refuses_to_start(
    tmp_path: Path, run_image: RunImage, rootless: bool
) -> None:
    """Started as its entrypoint is, privileged under root Docker, whose user
    ID map is the identity, the step would be the machine's own root:
    interact runs nothing and says why."""
    if rootless:
        pytest.skip("the daemon is rootless: there is no root Docker here")
    work = tmp_path / "work"
    items: list[TestItem] = [("main-1", game("guess"), GAME_LINKS)]
    batch_inputs(work, items)
    result = run_image(work, container_limits(items), root_docker=True)
    assert set(result) == {"schema_version", "error"}
    assert "machine's own root" in result["error"]
    assert not (work / "out").exists()


def test_the_in_process_tests_pass_in_the_test_container(
    image: str, rootless: bool, environment_cache: str
) -> None:
    """`test_interact.py` in the test container built on the image,
    privileged, as root through `userns.py`, or as it is on a rootless
    daemon, where every test that runs programs makes its boxes as a step
    does and none is skipped."""
    tag = f"{NAME}:test-container"
    build = ["docker", "build", "--quiet", "--tag", tag, "--build-arg"]
    build += [f"IMAGE={image}", "--file", str(ROOT / "tests" / "Dockerfile")]
    subprocess.run([*build, str(ROOT)], check=True, capture_output=True)
    command = ["docker", "run", "--rm", "--privileged", *ISOLATE_LIMITS]
    command += [f"--env=UNICON_BOX_USERS={BOX_USERS}"]
    command += [f"--env=UNICON_CACHE_CAP_BYTES={CACHE_CAP_BYTES}"]
    command += [f"--env=UNICON_STEP_MEMORY_MB={STEP_MEMORY_MB}"]
    command += [
        "--volume",
        f"{ROOT}:/src:ro",
        "--volume",
        f"{environment_cache}:/cache",
        "--env",
        "UNICON_TEST_LOCK=/cache/test-lock.json",
        tag,
    ]
    command += [] if rootless else ["python3", "tests/userns.py"]
    command += ["pytest", "-p", "no:cacheprovider", "tests/test_programs.py"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-2000:]
