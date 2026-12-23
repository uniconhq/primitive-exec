"""The image in an ordinary container that runs one step after another through
`box-namespace`, as a grading machine that is one container does. With
`UNICON_TEST_UNPRIVILEGED=1` the other image tests run in one too."""

import json
import subprocess
from pathlib import Path

import pytest

from conftest import docker
from support import (
    BOX_USERS,
    CACHE_CAP_BYTES,
    ISOLATE_LIMITS,
    RUN_DOCUMENT,
    STEP_MEMORY_MB,
    UNPRIVILEGED_FLAGS,
    batch_inputs,
)

pytestmark = pytest.mark.image

SETTINGS = [
    f"--env=UNICON_BOX_USERS={BOX_USERS}",
    f"--env=UNICON_CACHE_CAP_BYTES={CACHE_CAP_BYTES}",
    f"--env=UNICON_STEP_MEMORY_MB={STEP_MEMORY_MB}",
]

LEAVES = """
import os, time
open("/tmp/left", "w").close()
if os.fork() == 0:
    os.setsid()
time.sleep(600)
"""

CUT_OFF = r"""
python3 -I /run_document.py /work/first 2>/dev/null &
step=$!
until ls /var/local/lib/isolate/*/box/tmp/left >/dev/null 2>&1; do sleep 0.1; done
kill -9 $step
wait $step || true
touch /tmp/exec-file
ln -sfn /nowhere /env
python3 -I /run_document.py /work/second
echo "programs $(cat $(find /sys/fs/cgroup/step -name cgroup.procs) | wc -l)"
echo "boxes $(grep -c /var/local/lib/isolate /proc/mounts)"
echo "files $(find /tmp -name 'exec-*' | wc -l)"
"""
"""Kills a step while its program runs, then runs the next one."""


def run(
    image: str, *command: str, flags: list[str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "run", "--rm", *flags, *ISOLATE_LIMITS, *SETTINGS, image, *command],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_self_test_makes_a_box(image: str) -> None:
    command = ("box-namespace", "exec", "--self-test")
    done = run(image, *command, flags=UNPRIVILEGED_FLAGS)
    assert (done.returncode, done.stderr) == (0, "")


def test_a_container_without_its_options_says_why_no_sandbox_starts(image: str) -> None:
    done = run(image, "box-namespace", "exec", "--self-test", flags=[])
    assert done.returncode == 1
    assert done.stderr == (
        "The sandbox cannot start: this container may not make namespaces of its own, "
        "which needs --security-opt seccomp=unconfined, and on Ubuntu and Debian "
        "--security-opt apparmor=rootlesskit too.\n"
    )


def test_nothing_a_step_cut_off_left_reaches_the_next(
    image: str, tmp_path: Path, environment_cache: str
) -> None:
    batch_inputs(tmp_path / "first", LEAVES, [("main-1", "")], 600)
    batch_inputs(
        tmp_path / "second", "print(open('/data/input').read())", [("main-1", "21")]
    )
    container = docker(
        "create",
        *UNPRIVILEGED_FLAGS,
        *ISOLATE_LIMITS,
        *SETTINGS,
        f"--volume={environment_cache}:/cache",
        f"--volume={RUN_DOCUMENT}:/run_document.py:ro",
        image,
        *("box-namespace", "sh", "-euc", CUT_OFF),
    ).strip()
    try:
        docker("cp", str(tmp_path), f"{container}:/work")
        said = docker("start", "--attach", container)
        docker("cp", f"{container}:/work/second", str(tmp_path / "done"))
    finally:
        docker("rm", "--force", container)
    assert said.splitlines() == ["programs 0", "boxes 0", "files 0"]
    outputs = json.loads((tmp_path / "done" / "outputs.json").read_text())
    assert outputs["batch"][0]["outputs"]["ended"] == "finished", outputs
