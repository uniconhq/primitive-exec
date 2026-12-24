"""The image in an ordinary container that runs one step after another through
`box-namespace`, as a grading machine that is one container does. With
`UNICON_TEST_UNPRIVILEGED=1` the other image tests run in one too."""

import json
import subprocess
from pathlib import Path

import pytest

from conftest import docker
from support import (
    BOX_NAMESPACE,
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


def mounts_its_own_proc(image: str, flags: list[str]) -> bool:
    """Whether this computer lets a container have a /proc of its own over the
    one Docker masks, as Docker Desktop on Windows does."""
    command = ("unshare", "--user", "--map-root-user", "--mount", "--pid", "--fork")
    return run(image, *command, "--mount-proc", "true", flags=flags).returncode == 0


def test_the_self_test_makes_a_box(image: str) -> None:
    command = ("box-namespace", "exec", "--self-test")
    done = run(image, *command, flags=UNPRIVILEGED_FLAGS)
    assert (done.returncode, done.stderr) == (0, "")


@pytest.mark.parametrize(
    ("flags", "why"),
    [
        (
            [],
            "this container may not make namespaces of its own, which needs "
            "--security-opt seccomp=unconfined, and on Ubuntu and Debian "
            "--security-opt apparmor=rootlesskit too",
        ),
        (
            UNPRIVILEGED_FLAGS[:2],
            "this container may not give a box a /proc of its own, which needs "
            "--security-opt systempaths=unconfined",
        ),
    ],
    ids=["none", "no-systempaths"],
)
def test_a_container_without_its_options_says_why_no_sandbox_starts(
    image: str, flags: list[str], why: str
) -> None:
    if "systempaths" in why and mounts_its_own_proc(image, flags):
        pytest.skip("this computer gives a box its /proc without the option")
    done = run(image, "box-namespace", "exec", "--self-test", flags=flags)
    assert done.returncode == 1
    assert done.stderr == f"The sandbox cannot start: {why}.\n"


def test_exec_makes_no_box_as_the_computers_root(image: str) -> None:
    done = run(image, "exec", "--self-test", flags=UNPRIVILEGED_FLAGS)
    assert done.returncode == 1
    assert "its root is the machine's own root" in done.stderr


OUT_OF_THE_BOX = r"""
cat /proc/self/uid_map
grep -h "^Uid:" /proc/[0-9]*/status | sort -u
for file in /proc/sys/kernel/core_pattern /proc/sys/kernel/modprobe \
  /proc/sysrq-trigger /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max \
  /sys/fs/cgroup/cgroup.max.descendants /usr/local/bin/exec; do
  if (: >> "$file") 2>/dev/null; then echo "may write $file"; fi
done
if mv /usr /usr-gone 2>/dev/null; then echo "moved /usr"; fi
"""
"""What a program could do as the root that starts the boxes, were it to get out
of its own. It opens the files and writes nothing, as some are the computer's."""


def test_what_starts_the_boxes_is_not_the_computers_root(image: str) -> None:
    """No process is left as that root, and neither the files by which it takes
    the computer over, nor the limits Docker set, nor exec can be written."""
    command = ("box-namespace", "sh", "-c", OUT_OF_THE_BOX)
    done = run(image, *command, flags=[*UNPRIVILEGED_FLAGS, "--memory=1g"])
    assert [line.split() for line in done.stdout.splitlines()] == [
        ["0", "2000000000", "65536"],
        ["Uid:", "0", "0", "0", "0"],
    ], done.stderr


TAKES_OVER = """
mkdir -p /cache/envs/earlier/deep
box-namespace true
mkdir -p /cache/envs/later/deep
exec box-namespace rm -r /cache/envs/earlier /cache/envs/later
"""


def test_what_the_computers_root_left_in_the_cache_is_handed_over(image: str) -> None:
    """A machine set up before left the whole volume so, and a development
    stack's own runner, which shares it, adds to it."""
    done = run(image, "sh", "-euc", TAKES_OVER, flags=UNPRIVILEGED_FLAGS)
    assert (done.returncode, done.stderr) == (0, "")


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
        *(*BOX_NAMESPACE, "sh", "-euc", CUT_OFF),
    ).strip()
    try:
        docker("cp", str(tmp_path), f"{container}:/work")
        said = docker("start", "--attach", container)
        docker("cp", f"{container}:/work/second", str(tmp_path / "done"))
    finally:
        docker("rm", "--force", container)
        # Under `userns.py` the tests after this one read the volume as root.
        volume = f"--volume={environment_cache}:/cache"
        back = ("chown", image, "-R", "0:0", "/cache")
        docker("run", "--rm", volume, "--entrypoint", *back)
    assert said.splitlines() == ["programs 0", "boxes 0", "files 0"]
    outputs = json.loads((tmp_path / "done" / "outputs.json").read_text())
    assert outputs["batch"][0]["outputs"]["ended"] == "finished", outputs
