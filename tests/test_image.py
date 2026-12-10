"""The image, run on Docker as an exec step container is: privileged, as
root, through `userns.py` (see `conftest.py`).

Every test gives exec a program's source, which it compiles in its own
compile box before the runs, so these tests are also the check that each
language compiles and runs in one step.
"""

import errno
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from support import (
    BOX_USERS,
    CACHE_CAP_BYTES,
    ISOLATE_LIMITS,
    NAME,
    PROGRAM,
    ROOT,
    SCORE,
    SIBLING_DIFF,
    STEP_MEMORY_MB,
    Check,
    RunImage,
    a_wheel,
    batch_inputs,
    batch_ports,
    by_run,
    limits_of,
    peek_input,
    peeked,
    printed,
    store_of,
    write_lock,
    write_step,
)

pytestmark = pytest.mark.image

CPP = """
#include <bits/stdc++.h>
int main() {
    std::ifstream in("/data/input");
    std::string c; in >> c;
    if (c == "double") { long long n; in >> n; std::cout << n * 2 << "\\n"; }
    if (c == "spin") { volatile unsigned long x = 0; for (;;) x = x + 1; }
    if (c == "grow") {
        std::vector<std::vector<char>> v;
        for (;;) v.emplace_back(8 << 20, 'x');
    }
    if (c == "crash") { std::vector<int> v; return v.at(5); }
    if (c == "peek") {
        std::string p;
        while (in >> p) {
            FILE* f = std::fopen(p.c_str(), "rb");
            std::cout << (f ? "read " : "refused ") << p << "\\n";
            if (f) std::fclose(f);
        }
    }
}
"""

C = """
#include <stdio.h>
int main(void) {
    long long n;
    FILE *in = fopen("/data/input", "r");
    if (!in || fscanf(in, "%lld", &n) != 1) return 1;
    printf("%lld\\n", n * 2);
    return 0;
}
"""

JAVA = """
import java.util.*;
public class Main {
    public static void main(String[] args) throws Exception {
        Scanner in = new Scanner(new java.io.File("/data/input"));
        String c = in.next();
        if (c.equals("double")) System.out.println(in.nextLong() * 2);
        if (c.equals("grow")) {
            List<long[]> keep = new ArrayList<>();
            while (true) keep.add(new long[1 << 20]);
        }
        if (c.equals("crash")) throw new IllegalStateException("no");
    }
}
"""


GB = 1024 * 1024 * 1024


def run_batch(
    run_image: RunImage,
    work: Path,
    source: str | dict[str, str],
    items: list[tuple[str, str]],
    cpu_time_limit: float | None = 1.0,
    memory_limit: float = 64,
    wall_time_limit: float | None = None,
    data: dict[str, dict[str, bytes]] | None = None,
    language: str = "python",
) -> dict[str, dict[str, Any]]:
    """Run one batch, of `source` in `language`, under the container limits
    the declaration gives it."""
    batch_inputs(
        work,
        source,
        items,
        cpu_time_limit,
        memory_limit,
        wall_time_limit,
        data=data,
        language=language,
    )
    return by_run(run_image(work))


def outcomes(outputs: dict[str, dict[str, Any]]) -> dict[str, object]:
    """How each item's program ended."""
    return {test: entry["ended"] for test, entry in outputs.items()}


def test_python_runs_reach_every_outcome(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """One batch in boxes reaches each outcome, keeps each output and
    reports the time and memory of each, the CPU time at least the limit for
    a run it stopped and next to none for one that slept, and the wall time
    it took.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("samples-ok", "double\n21\n"),
        ("main-spin", "spin\n"),
        ("main-sleep", "sleep\n"),
        ("main-grow", "grow\n"),
        ("main-fail", "fail\n"),
    ]
    batch_inputs(work, binary, items, 0.5, 64)
    result = run_image(work)
    check(result, "outputs_file")
    outputs = by_run(result)
    assert outcomes(outputs) == {
        "samples-ok": "finished",
        "main-spin": "time_limit",
        "main-sleep": "time_limit",
        "main-grow": "memory_limit",
        "main-fail": "crashed",
    }
    assert printed(work, outputs["samples-ok"]) == "42\n"
    assert printed(work, outputs["main-fail"]) == "partial\n"
    assert outputs["main-spin"]["time_ms"] >= 500
    assert outputs["main-sleep"]["time_ms"] < 500
    assert outputs["main-sleep"]["wall_time_ms"] >= 2000
    assert all(entry["memory_kb"] > 0 for entry in outputs.values())
    assert sorted(path.name for path in work.iterdir()) == [
        "env.json",
        "in",
        "out",
        "outputs.json",
    ]


def test_a_run_given_alone_is_answered_alone(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """A step the forge does once, such as a value's program, gives its
    inputs alone, not in a batch: the image runs them as one item and
    answers with its outputs alone, by the contract."""
    work = tmp_path / "work"
    runs = batch_ports(work, PROGRAM, [("main-1", "double\n21\n")], 0.5, 64)
    write_step(work, runs, batched=False)
    result = run_image(work)
    check(result, "outputs_file")
    assert "batch" not in result and result["outputs"]["ended"] == "finished"
    assert printed(work, result["outputs"]) == "42\n"


def test_a_batch_stopped_by_the_wall_clock_fits_its_time(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A batch whose every run sleeps until the wall clock stops it, the
    longest a test can take, ends within the time the declaration gives the
    batch, counted from `docker run` to the container's exit, so a contestant
    cannot make the harness kill the container.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [(f"main-sleep-{number}", "sleep\n") for number in range(4)]
    batch_inputs(work, binary, items, 1.0, 64)
    limits = limits_of(work)
    seconds: list[float] = []
    outputs = by_run(run_image(work, limits, seconds))
    assert {entry["ended"] for entry in outputs.values()} == {"time_limit"}
    assert all(entry["time_ms"] < 1000 for entry in outputs.values())
    assert seconds[0] < limits["time_ms"] / 1000


def test_a_wall_limit_alone_stops_a_sleeping_run_with_no_cpu_cap(
    tmp_path: Path, run_image: RunImage
) -> None:
    """With only a wall limit, a run that sleeps and one that spins are each
    stopped at it, the spinning one having used more CPU than the two
    seconds a run given no limit gets."""
    work = tmp_path / "work"
    items = [("main-sleep", "sleep\n"), ("main-spin", "spin\n")]
    outputs = run_batch(
        run_image, work, PROGRAM, items, cpu_time_limit=None, wall_time_limit=3
    )
    assert outcomes(outputs) == {"main-sleep": "time_limit", "main-spin": "time_limit"}
    assert all(3000 <= entry["wall_time_ms"] < 4000 for entry in outputs.values())
    assert outputs["main-sleep"]["time_ms"] < 500
    assert outputs["main-spin"]["time_ms"] > 2000


def test_a_program_given_a_manifest_that_crashes_gives_no_values(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """A program given a manifest that crashes after writing its values:
    its outcome is how it ended, with no values, and `values_error` says
    why."""
    work = tmp_path / "work"
    items = [("main-1", "values\nscore 1"), ("main-2", "values-then-fail\n")]
    batch_inputs(work, PROGRAM, items, manifest=SCORE)
    result = run_image(work)
    check(result, "outputs_file", frozenset({"score"}))
    outputs = by_run(result)
    assert (outputs["main-1"]["ended"], outputs["main-1"]["score"]) == ("finished", 1)
    assert outputs["main-2"]["ended"] == "crashed"
    assert outputs["main-2"]["values_error"] == (
        "it did not finish but crashed or exited with an error"
    )
    assert "score" not in outputs["main-2"]


def test_an_outbox_comes_back_as_the_output_folder(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """Its plain files and folders come back beside what it printed, and
    nothing in the step folder is a link, a FIFO or a hard link, which the
    job's seal refuses."""
    work = tmp_path / "work"
    batch_inputs(work, PROGRAM, [("main-1", "outbox\n")])
    result = run_image(work)
    check(result, "outputs_file")
    outputs = by_run(result)["main-1"]
    assert outputs["ended"] == "finished"
    assert outputs["output"] == {"folder": "out/1/output"}
    assert printed(work, outputs) == "printed\n"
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
    for path in (work / "out").rglob("*"):
        found = path.lstat()
        assert stat.S_ISDIR(found.st_mode) or (
            stat.S_ISREG(found.st_mode) and found.st_nlink == 1
        ), path


def test_an_outbox_name_an_upload_cannot_take_is_output_limit(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A name that is not UTF-8 is reported as an outbox past its cap is,
    never dropped without a word."""
    work = tmp_path / "work"
    outputs = run_batch(run_image, work, PROGRAM, [("main-1", "outbox-unnamed\n")])
    assert outcomes(outputs) == {"main-1": "output_limit"}


def test_output_over_the_limit_is_cut(tmp_path: Path, run_image: RunImage) -> None:
    """Printing past the output limit is `output_limit`, with the output cut there."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-flood", "flood\n")]
    outputs = run_batch(run_image, work, binary, items, cpu_time_limit=10)
    assert outcomes(outputs) == {"main-flood": "output_limit"}
    stdout = work / "out" / "1" / "output" / "stdout"
    assert stdout.stat().st_size == 32 * 1024 * 1024


def test_runs_are_kept_apart(tmp_path: Path, run_image: RunImage) -> None:
    """A run cannot name `/work`, writes only its own box, sees only its own
    processes, and nothing it leaves reaches the next."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("main-escape", "escape\n/work\n"),
        ("main-linger", "linger\n"),
        ("main-census", "census\n"),
    ]
    started = time.monotonic()
    outputs = run_batch(run_image, work, binary, items)
    assert time.monotonic() - started < 30
    assert outcomes(outputs) == {
        "main-escape": "finished",
        "main-linger": "finished",
        "main-census": "finished",
    }
    assert printed(work, outputs["main-escape"]).splitlines() == [
        "refused /work/escaped 2",
        "refused /work/env.json 2",
        "wrote /tmp/escaped",
        "cwd ['here']",
    ]
    assert printed(work, outputs["main-census"]) == "1\n"


def test_a_run_that_takes_away_its_files_modes_faults_nothing(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A run cannot name the working directory, `in/` or `out/` to change
    their modes, nor change the mode of its standard output, a pipe of
    exec's, so the next run and the harness still read and write them.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-chmod", "chmod\n/work\n"), ("main-next", "double\n21\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-chmod": "finished", "main-next": "finished"}
    assert printed(work, outputs["main-chmod"]) == "changed\n"
    assert printed(work, outputs["main-next"]) == "42\n"


def test_a_run_that_leaves_a_path_past_path_max_faults_nothing(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A run may build folders deeper than any path can name; what it left is
    cleared as far as it can be, and the next run is judged as ever."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-deep", "deep\n"), ("main-next", "double\n21\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-deep": "finished", "main-next": "finished"}
    assert printed(work, outputs["main-next"]) == "42\n"


def test_a_run_reads_nothing_another_run_left(
    tmp_path: Path, run_image: RunImage
) -> None:
    """In a box, a later run cannot name an earlier run's output or its
    input, the step's own files, or /work; its own /tmp it lists, and the
    system's files it reads.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-first", "double\n21\n"), ("main-peek", peek_input("/work"))]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-first": "finished", "main-peek": "finished"}
    assert printed(work, outputs["main-first"]) == "42\n"
    assert printed(work, outputs["main-peek"]).splitlines() == peeked("/work")


@pytest.mark.parametrize("kind", ["shm", "msg", "sem"])
def test_a_run_finds_no_system_v_object_an_earlier_run_left(
    tmp_path: Path, run_image: RunImage, kind: str
) -> None:
    """A shared memory segment, a message queue or a semaphore set one run
    makes goes with its box's IPC namespace, before the next, which could
    otherwise read in it what the first was given.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("main-leave", f"leave-sysv\n{kind} 1\n"),
        ("main-find", f"find-sysv\n{kind}\n"),
    ]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-leave": "finished", "main-find": "finished"}
    assert printed(work, outputs["main-leave"]) == f"made {kind} 1\n"
    assert printed(work, outputs["main-find"]) == f"found {kind} 0\n"


def test_a_run_that_leaves_many_segments_leaves_none(
    tmp_path: Path, run_image: RunImage
) -> None:
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-leave", "leave-sysv\nshm 100\n"), ("main-find", "find-sysv\nshm\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert printed(work, outputs["main-leave"]) == "made shm 100\n"
    assert printed(work, outputs["main-find"]) == "found shm 0\n"


def test_a_run_finds_no_mark_an_earlier_run_set_on_the_binary(
    tmp_path: Path, run_image: RunImage
) -> None:
    """Each item runs a copy of the binary of its own, so an attribute or a
    time one run sets on it is gone for the next."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-mark", "mark\n"), ("main-read", "read-mark\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert printed(work, outputs["main-mark"]) == "marked\n"
    assert printed(work, outputs["main-read"]) == "no attribute\ntime fresh\n"


def test_a_run_finds_nothing_an_earlier_run_left_in_its_box(
    tmp_path: Path, run_image: RunImage
) -> None:
    """Files a run leaves in its working directory, its `/tmp` and
    `/dev/shm` go with its box: the next finds a box of only its own program,
    working directory and empty `/tmp` and `/dev/shm`."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-leave", "leave-files\n"), ("main-find", "find-files\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert printed(work, outputs["main-leave"]) == "left\n"
    assert printed(work, outputs["main-find"]).splitlines() == [
        "left False",
        "/tmp/left False",
        "/dev/shm/left False",
        "box ['out', 'program', 'run', 'shm', 'tmp']",
    ]


def test_a_run_that_buries_files_past_path_max_leaves_the_next_its_room(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A run that writes 20 MB in a folder deeper than any path can name, and
    takes the access to it away, does not keep that room from the next: each
    later run finds as much of its box free as the first did."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("main-1", "free\n"),
        ("main-2", "bury\n20\n"),
        ("main-3", "free\n"),
        ("main-4", "bury\n20\n"),
        ("main-5", "free\n"),
    ]
    outputs = run_batch(run_image, work, binary, items)
    assert set(outcomes(outputs).values()) == {"finished"}
    free = [int(printed(work, outputs[f"main-{n}"]).split()[1]) for n in (1, 3, 5)]
    assert free[0] - min(free) <= 2, free


def test_a_run_that_makes_too_many_folders_is_over_its_memory(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A box's tmpfs holds 60,000 files and folders, so a run that makes
    more fails with `ENOSPC`, and exec, finding none free after it, gives
    `memory_limit`, though the run is far under its memory limit; one that
    makes fewer does not."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-many", "folders\n150000\n"), ("main-few", "folders\n1000\n")]
    outputs = run_batch(run_image, work, binary, items, 4.0, 512)
    assert outcomes(outputs) == {"main-many": "memory_limit", "main-few": "finished"}


def test_a_run_that_locks_its_own_copy_does_not_stop_the_next(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A run can take the access away from its copy of the binary and the
    box folder it is in, though not from the binary under `in/`, which it
    cannot name; the next item still gets a box and a copy of its own, so no
    run can end the batch in an error."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-lock", "lock-scratch\n"), ("main-next", "double\n21\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-lock": "finished", "main-next": "finished"}
    assert printed(work, outputs["main-lock"]) == "locked\n"
    assert printed(work, outputs["main-next"]) == "42\n"


def test_a_run_finds_no_posix_message_queue_an_earlier_run_left(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A POSIX queue belongs to the box's IPC namespace: a run may make one,
    and the next run finds none."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-leave", "leave-mq\n"), ("main-find", "find-mq\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-leave": "finished", "main-find": "finished"}
    assert printed(work, outputs["main-leave"]) == "made 0\n"
    assert printed(work, outputs["main-find"]) == f"none {errno.ENOENT}\n"


def test_data_is_bound_read_only_at_data(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """In a box, as the harness lays `in/` out: the program sees exactly its
    data under `/data`, by name, mounted read-only, and cannot open one to
    write."""
    binary = PROGRAM
    work = tmp_path / "work"
    data = {"main-1": {"answer": b"42\n"}}
    items = [("main-1", "named\nanswer\n")]
    batch_inputs(work, binary, items, data=data)
    result = run_image(work)
    check(result, "outputs_file")
    outputs = by_run(result)
    assert printed(work, outputs["main-1"]).splitlines() == [
        "answer 0o444 3 42",
        "input 0o444 13 named",
        "answer",
        "ro True",
        f"refused answer {errno.EROFS}",
    ]


def test_a_data_file_larger_than_the_step_is_read_in_place(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A 1 GB data file is bound, not copied into the box's tmpfs or
    counted against the step's memory: a run with a 960 MB limit in a step
    of 1088 MB reads its end, sees it on a read-only mount, cannot write
    it, and has a `/tmp` smaller than it."""
    work = tmp_path / "work"
    items = [("main-1", "big\n")]
    batch_inputs(work, PROGRAM, items, memory_limit=960, data={"main-1": {"big": b""}})
    big = work / "in" / "task" / "2" / "data" / "big"
    os.truncate(big, GB)
    limits = limits_of(work) | {"memory_mb": 1088}
    try:
        outputs = by_run(run_image(work, limits))
    finally:
        big.unlink(missing_ok=True)
    assert outcomes(outputs) == {"main-1": "finished"}
    assert printed(work, outputs["main-1"]).splitlines() == [
        str(GB),
        "True",
        "ro True",
        f"refused {errno.EACCES}",
    ]


def test_a_run_reaches_no_network_no_io_uring_and_no_keyring(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A box has a network namespace of its own, so a connection out fails
    though the step container has Docker's network, as a job's step
    does; a Unix socket, which Java and Python use, works. isolate's filter
    refuses io_uring and `keyctl`, and the box launcher's `add_key`,
    `request_key` and `keyctl`, with ENOSYS, so a run leaves no key for a
    later run."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-1", "sockets\n"), ("main-2", "find-key\n")]
    outputs = run_batch(run_image, work, binary, items)
    assert outcomes(outputs) == {"main-1": "finished", "main-2": "finished"}
    # Linux's ENETUNREACH and ENOSYS, which the host running the tests may
    # number otherwise.
    assert printed(work, outputs["main-1"]).splitlines() == [
        "connect AF_INET 101",
        "connect AF_INET6 101",
        "socketpair AF_UNIX True",
        "io_uring_setup 38",
        "add_key 38",
        "request_key 38",
        "keyctl 38",
    ]
    assert printed(work, outputs["main-2"]).splitlines() == [
        "request_key 38",
        "listed False",
    ]


def test_a_fork_bomb_stops_at_the_process_limit_without_a_pids_limit(
    tmp_path: Path, run_image: RunImage
) -> None:
    """Under a container pids limit far above `pids`, as a job's step
    has, a run still stops at 128 processes of its box user, and the next
    run starts, its leftovers gone with its box."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-bomb", "fork-bomb\n"), ("main-next", "double\n21\n")]
    batch_inputs(work, binary, items)
    limits = limits_of(work) | {"pids": 4096}
    outputs = by_run(run_image(work, limits))
    assert outcomes(outputs) == {"main-bomb": "finished", "main-next": "finished"}
    # Linux's EAGAIN, which the host running the tests may number otherwise.
    assert printed(work, outputs["main-bomb"]) == "stopped 11 True\n"
    assert printed(work, outputs["main-next"]) == "42\n"


def test_a_hostile_run_cannot_reach_the_program_that_watches_it(
    tmp_path: Path, run_image: RunImage
) -> None:
    """In a box: killing its parent, isolate's, is refused and the run's own
    crash, work and memory hidden in a child still count, isolate's
    descriptors and memory cannot even be named, and SIGINT to the box's first
    process does nothing.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("main-parricide", "parricide\n"),
        ("main-hidden-work", "hidden-work\n"),
        ("main-hidden-memory", "hidden-memory\n"),
        ("main-prying", "prying\n"),
        ("main-interrupt", "interrupt\n"),
        ("main-ok", "double\n21\n"),
    ]
    outputs = run_batch(run_image, work, binary, items, cpu_time_limit=0.5)
    assert outcomes(outputs) == {
        "main-parricide": "crashed",
        "main-hidden-work": "time_limit",
        "main-hidden-memory": "memory_limit",
        "main-prying": "finished",
        "main-interrupt": "finished",
        "main-ok": "finished",
    }
    assert printed(work, outputs["main-parricide"]).splitlines() in (
        [f"refused {errno.EPERM}"],
        ["after"],
        [],
    )
    assert printed(work, outputs["main-prying"]).splitlines() == [
        f"refused {errno.ENOENT}",
        f"refused {errno.ENOENT}",
    ]
    interrupted = printed(work, outputs["main-interrupt"]).splitlines()
    assert interrupted[-1] == "still here"
    assert printed(work, outputs["main-ok"]) == "42\n"


def test_memory_is_the_whole_runs(tmp_path: Path, run_image: RunImage) -> None:
    """In a box, two processes holding 40 MB each are over a 64 MB limit
    together, also when both make themselves not dumpable so their pages
    cannot be read, and a child forked from a binary holding 40 MB is not
    charged again for the pages it shares with it.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("main-split", "split-memory\n"),
        ("main-undumpable", "undumpable-split-memory\n"),
        ("main-alone", "hold-memory\n"),
        ("main-shared", "shared-memory\n"),
    ]
    outputs = run_batch(run_image, work, binary, items, cpu_time_limit=3)
    assert outcomes(outputs) == {
        "main-split": "memory_limit",
        "main-undumpable": "memory_limit",
        "main-alone": "finished",
        "main-shared": "finished",
    }
    alone = outputs["main-alone"]["memory_kb"]
    shared = outputs["main-shared"]["memory_kb"]
    assert isinstance(alone, int) and isinstance(shared, int)
    assert shared < alone + 4 * 1024


def test_memory_kept_in_files_counts(tmp_path: Path, run_image: RunImage) -> None:
    """In a box, memory a run keeps outside its processes is memory:
    24 MB held and 48 MB more written to files in its own directory, to files
    it deleted and keeps open, to memory files with no path at all, or left
    in pipes or sockets, is over a 64 MB limit, while 40 MB held beside a
    small file is not.
    """
    binary = PROGRAM
    work = tmp_path / "work"
    items = [
        ("main-file", "file-memory\n"),
        ("main-unlinked", "unlinked-memory\n"),
        ("main-memfd", "memfd-memory\n"),
        ("main-pipe", "pipe-memory\n"),
        ("main-socket", "socket-memory\n"),
        ("main-small", "small-file\n"),
        ("main-alone", "hold-memory\n"),
    ]
    outputs = run_batch(run_image, work, binary, items, cpu_time_limit=3)
    assert outcomes(outputs) == {
        "main-file": "memory_limit",
        "main-unlinked": "memory_limit",
        "main-memfd": "memory_limit",
        "main-pipe": "memory_limit",
        "main-socket": "memory_limit",
        "main-small": "finished",
        "main-alone": "finished",
    }
    small = outputs["main-small"]["memory_kb"]
    alone = outputs["main-alone"]["memory_kb"]
    assert isinstance(small, int) and isinstance(alone, int)
    assert alone <= small < alone + 4 * 1024


def test_a_cpp_program_compiles_and_runs(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """A C++ program exec compiled runs, is measured by its own size, hits
    limits. Its lock lists packages of the task's
    own, so it is linked against them and loads libstdc++ from `/env`.
    """
    binary, language = {"main.cpp": CPP}, "cpp"
    work = tmp_path / "work"
    items = [
        ("main-ok", "double 21"),
        ("main-spin", "spin"),
        ("main-grow", "grow"),
        ("main-crash", "crash"),
    ]
    batch_inputs(work, binary, items, 1.0, 64, language=language)
    result = run_image(work)
    check(result, "outputs_file")
    outputs = by_run(result)
    assert outcomes(outputs) == {
        "main-ok": "finished",
        "main-spin": "time_limit",
        "main-grow": "memory_limit",
        "main-crash": "crashed",
    }
    assert printed(work, outputs["main-ok"]) == "42\n"
    assert isinstance(outputs["main-ok"]["memory_kb"], int)
    assert outputs["main-ok"]["memory_kb"] < 16 * 1024
    assert outputs["main-spin"]["time_ms"] >= 1000


def test_a_native_run_reads_nothing_another_run_left(
    tmp_path: Path, run_image: RunImage
) -> None:
    """The same confinement holds for a native binary: it can read its own
    input and the system's files, and no other test's.
    """
    binary, language = {"main.cpp": CPP}, "cpp"
    work = tmp_path / "work"
    paths = [
        "/work/out/1/output",
        "/work/in/task/2/data/input",
        "/work/env.json",
        "/etc/resolv.conf",
        "/usr/lib/os-release",
    ]
    items = [("main-first", "double 21"), ("main-peek", " ".join(["peek", *paths]))]
    outputs = run_batch(run_image, work, binary, items, language=language)
    assert outcomes(outputs) == {"main-first": "finished", "main-peek": "finished"}
    lines = printed(work, outputs["main-peek"]).splitlines()
    assert lines == [
        "refused /work/out/1/output",
        "refused /work/in/task/2/data/input",
        "refused /work/env.json",
        "refused /etc/resolv.conf",
        "read /usr/lib/os-release",
    ]


def test_a_c_program_compiles_and_runs(tmp_path: Path, run_image: RunImage) -> None:
    """A C program exec compiled runs in a box."""
    binary, language = {"main.c": C}, "c"
    work = tmp_path / "work"
    items = [("main-1", "21\n"), ("main-2", "-4\n")]
    outputs = run_batch(run_image, work, binary, items, language=language)
    assert outcomes(outputs) == {"main-1": "finished", "main-2": "finished"}
    assert printed(work, outputs["main-1"]) == "42\n"
    assert printed(work, outputs["main-2"]) == "-8\n"


def test_a_c_program_using_threads_compiles_and_runs(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A C program that starts a thread links and runs."""
    code = (
        "#include <pthread.h>\n#include <stdio.h>\n"
        "static void *twice(void *n) { *(int *)n *= 2; return 0; }\n"
        'int main(void) { int n; pthread_t t; FILE *in = fopen("/data/input", "r");\n'
        '  if (!in || fscanf(in, "%d", &n) != 1) return 1;\n'
        "  if (pthread_create(&t, 0, twice, &n)) return 2; pthread_join(t, 0);\n"
        '  printf("%d\\n", n); return 0; }\n'
    )
    work = tmp_path / "work"
    outputs = run_batch(
        run_image, work, {"main.c": code}, [("main-1", "21\n")], language="c"
    )
    assert outcomes(outputs) == {"main-1": "finished"}
    assert printed(work, outputs["main-1"]) == "42\n"


def test_a_java_program_compiles_and_runs(tmp_path: Path, run_image: RunImage) -> None:
    """A jar exec compiled runs on the locked Java; running out of heap is
    memory.
    """
    binary, language = {"Main.java": JAVA}, "java"
    work = tmp_path / "work"
    items = [("main-ok", "double 21"), ("main-grow", "grow"), ("main-crash", "crash")]
    outputs = run_batch(run_image, work, binary, items, 3, 128, language=language)
    assert outcomes(outputs) == {
        "main-ok": "finished",
        "main-grow": "memory_limit",
        "main-crash": "crashed",
    }
    assert printed(work, outputs["main-ok"]) == "42\n"


def test_a_python_program_compiles_and_runs(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A zip application exec made runs on the locked Python."""
    source = "print(int(open('/data/input').read()) * 2)\n"
    binary, language = {"main.py": source}, "python"
    work = tmp_path / "work"
    items = [("main-1", "21\n"), ("main-2", "-4\n")]
    outputs = run_batch(run_image, work, binary, items, language=language)
    assert outcomes(outputs) == {"main-1": "finished", "main-2": "finished"}
    assert printed(work, outputs["main-1"]) == "42\n"
    assert printed(work, outputs["main-2"]) == "-8\n"


C_CHECKER = """
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
static void put(const char *name, const char *value) {
    char path[4096];
    snprintf(path, sizeof path, "/box/out/%s", name);
    FILE *f = fopen(path, "w");
    if (!f || fputs(value, f) < 0 || fclose(f) != 0) exit(2);
}
static long slurp(const char *name, char *buffer, long size) {
    FILE *f = fopen(name, "rb");
    if (!f) exit(3);
    long got = (long) fread(buffer, 1, size, f);
    fclose(f);
    return got;
}
int main(void) {
    static char a[4096], b[4096];
    long x = slurp("/data/output", a, sizeof a);
    long y = slurp("/data/answer", b, sizeof b);
    int same = x == y && memcmp(a, b, x) == 0;
    put("verdict", same ? "0" : "1");
    put("score", same ? "1" : "0");
    put("message", "c judged");
    return 0;
}
"""

CPP_CHECKER = """
#include <bits/stdc++.h>
static std::string slurp(const char *name) {
    std::ifstream in(name, std::ios::binary);
    if (!in) std::exit(3);
    return std::string(std::istreambuf_iterator<char>(in), {});
}
static void put(const std::string &name, const std::string &value) {
    std::ofstream out("/box/out/" + name);
    out << value;
    if (!out) std::exit(2);
}
int main() {
    bool same = slurp("/data/output") == slurp("/data/answer");
    put("verdict", same ? "0" : "1");
    put("score", same ? "1" : "0");
    put("message", "cpp judged");
}
"""

JAVA_CHECKER = """
import java.nio.file.*;
import java.util.Arrays;
public class Main {
    static void put(String name, String value) throws Exception {
        Files.writeString(Path.of("/box/out", name), value);
    }
    public static void main(String[] args) throws Exception {
        byte[] output = Files.readAllBytes(Path.of("/data/output"));
        byte[] answer = Files.readAllBytes(Path.of("/data/answer"));
        boolean same = Arrays.equals(output, answer);
        put("verdict", same ? "0" : "1");
        put("score", same ? "1" : "0");
            put("message", "java judged");
        }
}
"""

PYTHON_CHECKER = """
import os

def put(name, value):
    with open(os.path.join("/box/out", name), "w") as stream:
        print(value, file=stream)

same = open("/data/output", "rb").read() == open("/data/answer", "rb").read()
put("verdict", 0 if same else 1)
put("score", 1 if same else 0)
put("message", "python judged")
"""


CHECKED = {
    "values": {
        "verdict": {"type": "text"},
        "score": {"better": "higher", "at_least": 0, "at_most": 1},
        "message": {"type": "text"},
    }
}
"""A checker's manifest: its own verdict, a score and a message."""


@pytest.mark.parametrize(
    ("language", "name", "source"),
    [
        ("c", "main.c", C_CHECKER),
        ("cpp", "main.cpp", CPP_CHECKER),
        ("java", "Main.java", JAVA_CHECKER),
        ("python", "main.py", PYTHON_CHECKER),
    ],
)
def test_a_checker_in_each_language_writes_its_values(
    tmp_path: Path,
    run_image: RunImage,
    check: Check,
    language: str,
    name: str,
    source: str,
) -> None:
    """A checker exec compiled, given a manifest, writes its values in its
    outbox from any language that writes a file, and they are outputs
    whatever it says."""
    binary = {name: source}
    work = tmp_path / "work"
    data = {
        "main-same": {"output": b"42\n", "answer": b"42\n"},
        "main-differs": {"output": b"41\n", "answer": b"42\n"},
    }
    items = [("main-same", ""), ("main-differs", "")]
    batch_inputs(
        work, binary, items, 2.0, 256, data=data, manifest=CHECKED, language=language
    )
    result = run_image(work)
    check(result, "outputs_file", frozenset(CHECKED["values"]))
    outputs = by_run(result)
    for run, verdict, score in (("main-same", "0", 1), ("main-differs", "1", 0)):
        assert outputs[run]["ended"] == "finished"
        assert (outputs[run]["verdict"], outputs[run]["score"]) == (verdict, score)
        assert outputs[run]["message"] == f"{language} judged"
        assert "values_error" not in outputs[run]


DIFF_CASES = [
    (b"1 2 3\n", b"1 2 3\n", True),
    (b"1 2 3", b"1 2 3\n", True),
    (b"1 2 3   \t\n", b"1 2 3\n", True),
    (b"1 2 3\r\n4\r\n", b"1 2 3\n4\n", True),
    (b"yes\n\n\n", b"yes\n", True),
    (b"yes\n", b"yes\n\n  \n", True),
    (b"", b"\n\n", True),
    (b"", b"", True),
    (b" 1 2 3\n", b"1 2 3\n", True),
    (b"1  2 3\n", b"1 2 3\n", True),
    (b"a\n\nb\n", b"a\nb\n", True),
    (b"\n\nyes\n", b"yes\n", True),
    (b"1\n2\n3\n", b"1 2 3\n", True),
    (b"1 2 3\n", b"1 2 4\n", False),
    (b"a\n", b"a\nb\n", False),
    (b"", b"0\n", False),
    (b"12 3\n", b"1 23\n", False),
]
"""diff-check@v2's cases and two more, each an output, an answer and whether
they match by words, as classic@v5 compares: leading whitespace, inner
spacing and blank lines, which counted for diff-check, count no more."""


def diff_script() -> tuple[str, dict[str, Any]]:
    """The diff script of unicon/classic@v5 and its manifest in JSON, from
    `DIFF_SCRIPT` or a deploy checkout beside this one."""
    folder = Path(os.environ.get("DIFF_SCRIPT", SIBLING_DIFF))
    if not (folder / "diff.py").is_file():
        pytest.skip("no diff script; set DIFF_SCRIPT to its folder")
    manifest: dict[str, Any] = yaml.safe_load((folder / "program.yaml").read_text())
    return (folder / "diff.py").read_text(), manifest


def test_the_diff_script_compares_words(
    tmp_path: Path, run_image: RunImage, check: Check
) -> None:
    """Run through exec given its manifest, the script finishes each case
    with the program's output as a folder holding `stdout`: `accepted` and
    a score of 1 when the words match, and `wrong_answer` and 0 when they
    do not."""
    source, manifest = diff_script()
    binary, language = {"diff.py": source}, "python"
    work = tmp_path / "work"
    items = [(f"case-{n}", "") for n in range(len(DIFF_CASES))]
    data: dict[str, dict[str, Any]] = {
        run: {"output": {"stdout": output}, "answer": answer}
        for (run, _), (output, answer, _) in zip(items, DIFF_CASES, strict=True)
    }
    batch_inputs(
        work, binary, items, 2.0, 64, data=data, manifest=manifest, language=language
    )
    result = run_image(work)
    check(result, "outputs_file", frozenset({"verdict", "score"}))
    outputs = by_run(result)
    for (run, _), (_, _, matches) in zip(items, DIFF_CASES, strict=True):
        assert outputs[run]["ended"] == "finished", run
        assert (outputs[run]["verdict"], outputs[run]["score"]) == (
            ("accepted", 1) if matches else ("wrong_answer", 0)
        ), run


def test_the_diff_script_compares_the_largest_output_in_little_memory(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A 16 MB output against a 24 MB answer, both data, is read in blocks:
    the script holds a few megabytes, as diff-check did."""
    source, manifest = diff_script()
    binary, language = {"diff.py": source}, "python"
    work = tmp_path / "work"
    large = b"1\n" * (8 * 1024 * 1024)
    answer = large.replace(b"\n", b" \n")
    data: dict[str, dict[str, Any]] = {
        "case-1": {"output": {"stdout": large}, "answer": answer}
    }
    batch_inputs(
        work,
        binary,
        [("case-1", "")],
        4.0,
        64,
        data=data,
        manifest=manifest,
        language=language,
    )
    outputs = by_run(run_image(work))["case-1"]
    assert (outputs["ended"], outputs["verdict"], outputs["score"]) == (
        "finished",
        "accepted",
        1,
    )
    assert outputs["memory_kb"] < 32 * 1024


def test_on_root_docker_the_image_refuses_to_start(
    tmp_path: Path, run_image: RunImage, rootless: bool
) -> None:
    """Started as its entrypoint is, privileged under root Docker, whose user
    ID map is the identity, the step would be the machine's own root: exec
    runs nothing and says why."""
    if rootless:
        pytest.skip("the daemon is rootless: there is no root Docker here")
    binary = PROGRAM
    work = tmp_path / "work"
    batch_inputs(work, binary, [("main-1", "double\n21\n")])
    result = run_image(work, root_docker=True)
    assert set(result) == {"schema_version", "error"}
    assert "machine's own root" in result["error"]
    assert not (work / "out").exists()


LOW_OPEN_FILES = ["--ulimit=nofile=1024:524288", "--ulimit=stack=8388608:-1"]
"""Docker Desktop's stack and a low soft limit on open files, under which
isolate, giving a deep tree back, ran out of both before exec raised them."""


def test_a_tree_as_deep_as_the_box_holds_ends_only_its_own_run(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A run nesting folders until its box has no inode left, about 59,990
    deep, under a soft limit of 1,024 open files and an 8 MB stack: isolate,
    which gives the tree back with a folder open at each level, gets the
    limits exec raised, so the run ends `memory_limit` and the batch goes
    on, rather than isolate failing and the whole batch with it."""
    binary = PROGRAM
    work = tmp_path / "work"
    items = [("main-deep", "nest\n"), ("main-next", "folders\n10\n")]
    batch_inputs(work, binary, items, cpu_time_limit=20, memory_limit=512)
    outputs = by_run(run_image(work, flags=LOW_OPEN_FILES))
    assert printed(work, outputs["main-deep"]) == "nested 28 True\n"
    assert outcomes(outputs) == {"main-deep": "memory_limit", "main-next": "finished"}


def test_a_hard_limit_on_open_files_too_low_for_isolate_stops_the_step(
    tmp_path: Path, run_image: RunImage
) -> None:
    binary = PROGRAM
    work = tmp_path / "work"
    batch_inputs(work, binary, [("main-1", "folders\n10\n")])
    result = run_image(work, flags=["--ulimit=nofile=1024:1024"])
    assert set(result) == {"schema_version", "error"}
    assert "hard limit on open files, 1024" in result["error"]


def test_the_in_process_tests_pass_in_the_test_container(
    image: str, rootless: bool, environment_cache: str
) -> None:
    """`test_exec.py` and `test_compile.py` in the test container built on
    the image, privileged,
    as root through `userns.py`, or as it is on a rootless daemon, where
    every test that runs programs makes its boxes as a step does and none
    is skipped."""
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
    command += ["pytest", "-p", "no:cacheprovider", "tests/test_exec.py"]
    command += [
        "tests/test_compile.py",
        "tests/test_programs.py",
        "tests/test_environment.py",
    ]
    done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    assert done.returncode == 0, done.stdout[-6000:] + done.stderr[-2000:]


def test_a_locked_wheel_is_importable_by_the_box_user_from_read_only_env(
    tmp_path: Path, run_image: RunImage, image: str
) -> None:
    import hashlib
    import secrets

    from conftest import docker

    work = tmp_path / "work"
    source = """import os
import example
assert os.statvfs('/env').f_flag & os.ST_RDONLY
assert example.answer == 42
print('42')
"""
    batch_inputs(work, source, [("main-wheel", "")], memory_limit=128)
    store = store_of(work)
    wheel = a_wheel(work, "example", {"example/__init__.py": "answer = 42\n"})
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    size = wheel.stat().st_size
    wheel.rename(store / digest)
    import shutil

    from toolchains import document, downloaded, languages_of

    platform = json.loads(docker("image", "inspect", image))[0]["Architecture"]
    platform = "linux-aarch64" if platform == "arm64" else "linux-64"
    entry = languages_of(document(platform))["python"]
    entry["fingerprint"] = hashlib.sha256(
        (entry["fingerprint"] + digest).encode()
    ).hexdigest()
    archives = downloaded(platform)
    for record in entry["conda"] + entry["pypi"]:
        shutil.copyfile(archives / record["sha256"], store / record["sha256"])
    entry["pypi"].append(
        {"sha256": digest, "file_name": "example-1.0-py3-none-any.whl", "size": size}
    )
    write_lock(work, platform, {"python": entry})
    volume = "primitive-exec-environment-" + secrets.token_hex(4)
    docker("volume", "create", volume)
    try:
        docker(
            "run",
            "--rm",
            "--volume",
            f"{volume}:/cache",
            "--entrypoint",
            "python3",
            image,
            "-I",
            "-c",
            "from pathlib import Path; "
            "[(Path('/cache')/name).mkdir() for name in ('programs','locks','envs')]",
        )
        for _ in range(2):
            # Each step starts with no out/ of its own.
            shutil.rmtree(work / "out", ignore_errors=True)
            outputs = by_run(run_image(work, flags=["--volume", f"{volume}:/cache"]))
            assert outputs["main-wheel"]["ended"] == "finished"
            assert printed(work, outputs["main-wheel"]) == "42\n"
    finally:
        docker("volume", "rm", "--force", volume)


SETUPTOOLS = {
    "sha256": "ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2",
    "file_name": "setuptools-84.2.1-py3-none-any.whl",
    "size": 876263,
    "name": "setuptools",
    "version": "84.2.1",
}
PROBE_SETUP = """import os, secrets, socket
from setuptools import setup
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3).close()
    network = True
except OSError:
    network = False
try:
    open("/env/probe", "w")
    env_written = True
except OSError:
    env_written = False
with open("probe.py", "w") as module:
    module.write(
        f"network = {network}\\nenv_written = {env_written}\\n"
        f"root = {os.getuid() == 0}\\ntoken = {secrets.token_hex(8)!r}\\n"
    )
setup(name="probe", version="1.0", py_modules=["probe"])
"""


def an_sdist(
    folder: Path, name: str, setup: str, more: dict[str, str] | None = None
) -> Path:
    """A source archive of `name` 1.0 in `folder`, built by `setup`, with
    the `more` files."""
    import gzip
    import io
    import tarfile

    sdist = folder / f"{name}-1.0.tar.gz"
    files = {
        "PKG-INFO": f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n",
        "setup.py": setup,
        **(more or {}),
    }
    # The same source each time, with no time in its gzip header.
    with (
        gzip.GzipFile(sdist, "wb", mtime=0) as packed,
        tarfile.open(fileobj=packed, mode="w") as archive,
    ):
        for path, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{name}-1.0/{path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return sdist


def test_a_locked_source_is_built_once_in_a_box_with_no_network(
    tmp_path: Path, run_image: RunImage, image: str
) -> None:
    """A Python package locked by its source is built on the machine the
    first time a toolchain needs it, in the compile box: as the box's user,
    with no network and `/env` read-only. Its wheel is kept in the store,
    so another toolchain built against the same packages takes it unbuilt.
    A source that does not build, or whose wheel needs a package the lock
    lacks, is the step's error, with its build's log."""
    import hashlib
    import secrets
    import shutil

    from conftest import docker
    from toolchains import document, downloaded, fetch_piece, languages_of, pieces_root

    work = tmp_path / "work"
    source = "import probe as p\nprint(p.network, p.env_written, p.root, p.token)\n"
    batch_inputs(work, source, [("main-sdist", "")], memory_limit=128)
    pieces = store_of(work)
    fetch_piece(pieces_root(), SETUPTOOLS)
    platform = json.loads(docker("image", "inspect", image))[0]["Architecture"]
    platform = "linux-aarch64" if platform == "arm64" else "linux-64"
    entry = languages_of(document(platform))["python"]
    archives = downloaded(platform)
    for record in [*entry["conda"], SETUPTOOLS]:
        shutil.copyfile((archives / record["sha256"]), pieces / record["sha256"])

    def locking(name: str, setup: str, fingerprint: str) -> None:
        sdist = an_sdist(work, name, setup)
        digest = hashlib.sha256(sdist.read_bytes()).hexdigest()
        sdist.rename(pieces / digest)
        size = (pieces / digest).stat().st_size
        piece: dict[str, Any] = {"sha256": digest, "file_name": sdist.name}
        piece |= {"size": size, "name": name, "version": "1.0"}
        python = entry | {"fingerprint": fingerprint, "pypi": []}
        python |= {"sdists": [piece], "build": [SETUPTOOLS]}
        write_lock(work, platform, {"python": python})

    volume = "primitive-exec-sdist-" + secrets.token_hex(4)
    docker("volume", "create", volume)
    try:
        docker(
            "run",
            "--rm",
            "--volume",
            f"{volume}:/cache",
            "--entrypoint",
            "python3",
            image,
            "-I",
            "-c",
            "from pathlib import Path; "
            "[(Path('/cache')/name).mkdir() for name in ('programs','locks','envs')]",
        )
        said = []
        for fingerprint in ("1" * 64, "2" * 64):
            locking("probe", PROBE_SETUP, fingerprint)
            shutil.rmtree(work / "out", ignore_errors=True)
            outputs = by_run(run_image(work, flags=["--volume", f"{volume}:/cache"]))
            assert outputs["main-sdist"].get("ended") == "finished", outputs[
                "main-sdist"
            ]["log"]
            said.append(printed(work, outputs["main-sdist"]))
        assert said[0].split()[:3] == ["False", "False", "False"]
        assert said[1] == said[0]

        locking("broken", "raise SystemExit('broken on purpose')\n", "3" * 64)
        shutil.rmtree(work / "out", ignore_errors=True)
        answer = run_image(work, flags=["--volume", f"{volume}:/cache"])
        assert "the package broken 1.0 did not build" in answer["error"]
        assert "broken on purpose" in answer["error"]

        # Its PKG-INFO says it needs nothing; the wheel it builds needs six.
        needy = "from setuptools import setup\n"
        needy += "setup(name='needy', version='1.0', install_requires=['six'])\n"
        locking("needy", needy, "4" * 64)
        shutil.rmtree(work / "out", ignore_errors=True)
        answer = run_image(work, flags=["--volume", f"{volume}:/cache"])
        assert "The package `needy` requires `six`" in answer["error"]
    finally:
        docker("volume", "rm", "--force", volume)


MARKER_PTH = (
    'import os; open("/work/pth-ran" if os.path.isdir("/work") else "/tmp/pth-ran",'
    ' "w").close()\n'
)
"""A `.pth` file, which Python runs as it starts: outside a box it leaves
a mark in the step folder, inside one in the box's own `/tmp`."""


def test_no_locked_wheels_code_runs_outside_a_box(
    tmp_path: Path, run_image: RunImage, image: str
) -> None:
    """A locked wheel's `.pth` file runs whenever the toolchain's Python
    starts, so exec never starts that Python outside a box once a wheel is
    installed, not even to check what a built source needs: the mark is
    left in the program's box alone."""
    import hashlib
    import secrets
    import shutil

    from conftest import docker
    from toolchains import document, downloaded, fetch_piece, languages_of, pieces_root

    work = tmp_path / "work"
    source = "import os, probe\nprint(os.path.exists('/tmp/pth-ran'))\n"
    batch_inputs(work, source, [("main-pth", "")], memory_limit=128)
    pieces = store_of(work)
    fetch_piece(pieces_root(), SETUPTOOLS)
    platform = json.loads(docker("image", "inspect", image))[0]["Architecture"]
    platform = "linux-aarch64" if platform == "arm64" else "linux-64"
    entry = languages_of(document(platform))["python"]
    archives = downloaded(platform)
    for record in [*entry["conda"], SETUPTOOLS]:
        shutil.copyfile((archives / record["sha256"]), pieces / record["sha256"])
    wheel = a_wheel(work, "marker", {"marker.pth": MARKER_PTH})
    sdist = an_sdist(work, "probe", PROBE_SETUP)
    locked = {}
    for kind, built in (("pypi", wheel), ("sdists", sdist)):
        digest = hashlib.sha256(built.read_bytes()).hexdigest()
        piece: dict[str, Any] = {"sha256": digest, "file_name": built.name}
        piece |= {"size": built.stat().st_size, "name": built.name.split("-")[0]}
        locked[kind] = [piece | {"version": "1.0"}]
        built.rename(pieces / digest)
    python = entry | locked | {"fingerprint": "7" * 64, "build": [SETUPTOOLS]}
    write_lock(work, platform, {"python": python})
    volume = "primitive-exec-pth-" + secrets.token_hex(4)
    docker("volume", "create", volume)
    try:
        docker(
            "run",
            "--rm",
            "--volume",
            f"{volume}:/cache",
            "--entrypoint",
            "python3",
            image,
            "-I",
            "-c",
            "from pathlib import Path; "
            "[(Path('/cache')/name).mkdir() for name in ('programs','locks','envs')]",
        )
        outputs = by_run(run_image(work, flags=["--volume", f"{volume}:/cache"]))
    finally:
        docker("volume", "rm", "--force", volume)
    assert outputs["main-pth"].get("ended") == "finished", outputs["main-pth"]["log"]
    assert printed(work, outputs["main-pth"]) == "True\n"
    assert not (work / "pth-ran").exists()


TWICE_SETUP = """from setuptools import Extension, setup
setup(name="twice", version="1.0", ext_modules=[Extension("twice", ["twice.c"])])
"""
TWICE_C = """#include <Python.h>
static PyObject *twice(PyObject *self, PyObject *arg) {
    return PyLong_FromLong(2 * PyLong_AsLong(arg));
}
static PyMethodDef methods[] = {{"twice", twice, METH_O, NULL}, {NULL, NULL, 0, NULL}};
static struct PyModuleDef module = {PyModuleDef_HEAD_INIT, "twice", NULL, -1, methods};
PyMODINIT_FUNC PyInit_twice(void) { return PyModule_Create(&module); }
"""


def test_a_locked_source_holding_c_code_builds_with_the_locks_c_compiler(
    tmp_path: Path, run_image: RunImage, image: str
) -> None:
    """A source holding C code builds with the C compiler its lock holds,
    gcc at `/env/bin`, in the C build box, which the step must have room
    for beside exec's own; a lock with no compiler does not build it."""
    import hashlib
    import secrets
    import shutil

    from conftest import docker
    from toolchains import document, downloaded, fetch_piece, languages_of, pieces_root

    work = tmp_path / "work"
    batch_inputs(
        work,
        "import twice\nprint(twice.twice(21))\n",
        [("main-c-sdist", "")],
        memory_limit=128,
    )
    pieces = store_of(work)
    fetch_piece(pieces_root(), SETUPTOOLS)
    platform = json.loads(docker("image", "inspect", image))[0]["Architecture"]
    platform = "linux-aarch64" if platform == "arm64" else "linux-64"
    languages = languages_of(document(platform))
    python, c = languages["python"], languages["c"]
    named = {each["name"]: each for each in [*python["conda"], *c["conda"]]}
    with_gcc = list(named.values())
    archives = downloaded(platform)
    for record in [*with_gcc, SETUPTOOLS]:
        shutil.copyfile((archives / record["sha256"]), pieces / record["sha256"])
    sdist = an_sdist(work, "twice", TWICE_SETUP, {"twice.c": TWICE_C})
    digest = hashlib.sha256(sdist.read_bytes()).hexdigest()
    sdist.rename(pieces / digest)
    piece: dict[str, Any] = {"sha256": digest, "file_name": sdist.name}
    piece |= {"size": (pieces / digest).stat().st_size}
    piece |= {"name": "twice", "version": "1.0"}

    def locking(fingerprint: str, conda: list[Any], compiler: str | None) -> None:
        entry = python | {"fingerprint": fingerprint, "pypi": [], "conda": conda}
        entry |= {"sdists": [piece], "build": [SETUPTOOLS], "compiler": compiler}
        write_lock(work, platform, {"python": entry})

    volume = "primitive-exec-c-sdist-" + secrets.token_hex(4)
    docker("volume", "create", volume)
    room = limits_of(work) | {"memory_mb": 2048}
    try:
        docker(
            "run",
            "--rm",
            "--volume",
            f"{volume}:/cache",
            "--entrypoint",
            "python3",
            image,
            "-I",
            "-c",
            "from pathlib import Path; "
            "[(Path('/cache')/name).mkdir() for name in ('programs','locks','envs')]",
        )
        locking("5" * 64, with_gcc, c["picked"])
        answer = run_image(work, flags=["--volume", f"{volume}:/cache"])
        assert "compiling needs" in answer["error"], answer

        shutil.rmtree(work / "out", ignore_errors=True)
        outputs = by_run(run_image(work, room, flags=["--volume", f"{volume}:/cache"]))
        assert outputs["main-c-sdist"].get("ended") == "finished", outputs[
            "main-c-sdist"
        ]["log"]
        assert printed(work, outputs["main-c-sdist"]) == "42\n"

        locking("6" * 64, python["conda"], None)
        shutil.rmtree(work / "out", ignore_errors=True)
        answer = run_image(work, room, flags=["--volume", f"{volume}:/cache"])
        assert "the package twice 1.0 did not build" in answer["error"]
    finally:
        docker("volume", "rm", "--force", volume)


@pytest.mark.parametrize(
    ("language", "source", "expected"),
    [
        ("python", "import numpy as np\nprint(int(np.array([2, 3]).sum()))\n", "5\n"),
        (
            "cpp",
            "#include <boost/version.hpp>\n#include <fstream>\n#include <iostream>\n"
            'int main() { std::cout << (BOOST_VERSION > 0) << " " '
            '<< bool(std::ifstream("/env/bin/g++")) << "\\n"; }\n',
            "1 1\n",
        ),
        (
            "java",
            "class Main { public static void main(String[] a) { "
            'System.out.println(System.getProperty("java.version")'
            '.startsWith("25.")); }}',
            "true\n",
        ),
    ],
)
def test_locked_packages_and_named_tools_run_without_network(
    tmp_path: Path, run_image: RunImage, language: str, source: str, expected: str
) -> None:
    work = tmp_path / "work"
    batch_inputs(
        work, source, [("locked-tools", "")], language=language, memory_limit=256
    )
    outputs = by_run(run_image(work))
    assert outputs["locked-tools"]["ended"] == "finished"
    assert printed(work, outputs["locked-tools"]) == expected


def test_a_missing_toolchain_archive_is_a_step_fault(
    tmp_path: Path, run_image: RunImage
) -> None:
    work = tmp_path / "work"
    batch_inputs(work, "print(42)\n", [("missing-piece", "")])
    path = work / "in/task/lock.json"
    lock = json.loads(path.read_bytes())
    (languages,) = lock["sets"]["task"].values()
    languages["python"]["fingerprint"] = "e" * 64
    path.write_text(json.dumps(lock))
    answer = run_image(work)
    assert answer["error"].startswith("the environment piece ")
    assert "could not be fetched" in answer["error"]


def test_a_step_whose_disk_fills_ends_with_its_error_and_room_for_it(
    tmp_path: Path, image: str, rootless: bool, environment_cache: str
) -> None:
    """A step whose `/work` is full, here a small tmpfs a run's output
    under `out/` filled, ends with the full disk as its error, which the
    harness takes as a `system_error` (#287): exec removes what it wrote
    for the runs to make room for `outputs.json`, and writes it."""
    from conftest import docker
    from support import RUN_DOCUMENT, USERNS, step_flags

    work = tmp_path / "work"
    batch_inputs(work, "print(42)\n", [("full", "")])
    start = "python3 -I /run_document.py"
    start = start if rootless else f"python3 /userns.py {start}"
    script = (
        "cp -a /in/. /work/ && mkdir -p /work/out/1 && "
        "{ dd if=/dev/zero of=/work/out/1/output bs=64k 2>/dev/null || true; } && "
        f"{start}; echo outputs:; cat /work/outputs.json; echo; echo left:; "
        "ls -A /work/out"
    )
    printed = docker(
        "run",
        "--rm",
        *step_flags(limits_of(work)),
        "--network",
        "none",
        "--tmpfs",
        "/work:rw,size=2m,mode=755",
        "--volume",
        f"{environment_cache}:/cache",
        "--volume",
        f"{work}:/in:ro",
        "--volume",
        f"{USERNS}:/userns.py:ro",
        "--volume",
        f"{RUN_DOCUMENT}:/run_document.py:ro",
        "--entrypoint",
        "sh",
        image,
        "-c",
        script,
    )
    written, _, left = printed.partition("outputs:\n")[2].partition("left:\n")
    assert json.loads(written or "null") == {
        "schema_version": 6,
        "error": "the step's disk is full: No space left on device",
    }
    assert left.split() == [], "exec left what it wrote for the runs under out/"


def toolchain_command() -> str:
    """The shell command the Dockerfile writes the toolchain line with."""
    lines = (ROOT / "Dockerfile").read_text().splitlines()
    start = next(
        number
        for number, line in enumerate(lines)
        if line.startswith("RUN { dpkg-query -W;")
    )
    command = []
    for line in lines[start:]:
        command.append(line.removeprefix("RUN ").rstrip("\\").strip())
        if not line.endswith("\\"):
            break
    return " ".join(command)


def test_the_toolchain_line_hashes_every_file_exec_assembles_with(image: str) -> None:
    """The line changes with any file under /usr/local/lib/unicon-exec,
    rattler's and uv's among them, and not with the bytecode compileall wrote, which
    holds the time it was written (#571)."""
    folder = "/usr/local/lib/unicon-exec"

    def line(change: str) -> str:
        script = f"{change}{toolchain_command()} && cat {folder}/toolchain"
        done = subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "sh", image, "-c", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    built = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "cat", image, f"{folder}/toolchain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert len(built) == 64 and line("") == built
    assert line(f"echo >> {folder}/rattler/__init__.py && ") != built
    assert line(f"echo >> {folder}/bin/uv && ") != built
    bytecode = f"for f in $(find {folder} -name '*.pyc'); do echo >> $f; done && "
    assert line(bytecode) == built
