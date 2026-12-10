"""The image as a grading job's container, the one every job runs in: it
has what the job's own steps need, runs as root, has git write a link in
a checkout as a plain file, smudges a workflow's large files as the job
does, and runs a step job's exec step, seal and upload as forge writes them
(fixtures/jobs/), each its own process in the one container, as the
runner runs them.
"""

import json
import secrets
from pathlib import Path

import pytest

from conftest import docker
from support import USERNS, container_limits, step_flags
from test_prepare import GRADE, RUN, SEAL, jobs, variables

pytestmark = pytest.mark.image

SHELL = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
"""How the runner runs a `run:` step where the container has bash."""


def run(image: str, script: str) -> list[str]:
    return docker("run", "--rm", image, *SHELL, script).splitlines()


def test_the_image_has_what_a_jobs_own_steps_need(image: str) -> None:
    user, node, lfs, curl, symlinks = run(
        image,
        "id -u; node --version; git lfs version >/dev/null && echo lfs; "
        "curl --version >/dev/null && echo curl; git config --system core.symlinks",
    )
    assert user == "0"
    assert node.startswith("v20.")
    assert (lfs, curl, symlinks) == ("lfs", "curl", "false")


def test_git_writes_a_link_in_a_checkout_as_a_plain_file(image: str) -> None:
    found = run(
        image,
        "cd /tmp && git init -q a && ln -s /etc/hostname a/link "
        "&& git -C a add link && git -C a -c user.name=u -c user.email=u@u "
        "commit -qm link && git clone -q a b "
        "&& if test -L b/link; then echo link; else echo plain $(cat b/link); fi",
    )
    assert found == ["plain /etc/hostname"]


def test_a_workflows_large_files_are_smudged_as_the_job_does(image: str) -> None:
    """The job's loop puts back each large file a checkout left as its
    pointer, here from the object git-lfs keeps beside the repo."""
    steps = jobs("box-workflow", "main.yml")["count"]["steps"]
    pull = next(
        each["run"]
        for each in steps
        if each.get("run", "").startswith("cd step/in/workflow\n")
    )
    found = run(
        image,
        "mkdir -p step/in/workflow && cd step/in/workflow && git init -q "
        "&& git lfs install --local >/dev/null && git lfs track big >/dev/null "
        "&& echo large > big && echo small > plain "
        "&& git add . && git -c user.name=u -c user.email=u@u commit -qm files "
        "&& git lfs pointer --file=big > pointer 2>/dev/null && mv pointer big "
        f"&& cd / && {pull} && cat big plain",
    )
    assert found == ["large", "small"]


def test_a_step_job_lays_out_its_step_from_its_environment_and_runs_it(
    tmp_path: Path, image: str, rootless: bool, environment_cache: str
) -> None:
    """The classic task's `solution` job as the runner runs it, each step a
    `docker exec` in the job's container: exec, given the job's variables,
    lays out its step and runs it, then the seal passes what it wrote and
    node, as the upload runs, reads it."""
    lock = json.loads((Path(__file__).parent / "fixtures/environment.lock").read_text())
    platforms = {
        name: {"python": entry["python"]}
        for name, entry in lock["sets"]["task"].items()
    }
    work = tmp_path / "work"
    task, code = work / "step/in/task", work / "step/in/submission/files/code"
    task.mkdir(parents=True)
    code.mkdir(parents=True)
    (task / "1.in").write_text("21\n")
    (task / "lock.json").write_text(json.dumps(lock | {"sets": {"task": platforms}}))
    (code / "main.py").write_text("print(int(open('/data/input').read()) * 2)\n")
    (work / "step/in/submission/submission.json").write_text(
        json.dumps(
            {
                "schema_version": 6,
                "inputs": {
                    "code": {"files": ["files/code/main.py"]},
                    "language": {"value": "python"},
                },
            }
        )
    )
    env = variables("solution", GRADE)
    env |= {"RUNS": json.dumps([RUN]), "GITHUB_SERVER_URL": "http://forge.invalid"}
    start = ["/usr/local/bin/exec", "step"]
    start = start if rootless else ["python3", "/userns.py", *start]
    volume = "primitive-exec-job-" + secrets.token_hex(4)
    docker("volume", "create", volume)
    container = ""
    try:
        container = docker(
            "run",
            "--detach",
            # The classic task gives its one run 2 seconds and 256 MB.
            *step_flags(container_limits(2, 256, 1)),
            "--network",
            "none",
            "--volume",
            f"{environment_cache}:/cache",
            "--volume",
            f"{volume}:/w",
            "--volume",
            f"{work}:/in:ro",
            "--volume",
            f"{USERNS}:/userns.py:ro",
            "--entrypoint",
            "tail",
            image,
            "-f",
            "/dev/null",
        ).strip()

        def step(*command: str, env: dict[str, str] | None = None) -> str:
            """One step of the job, its own process in the container."""
            given = (
                option
                for each in (env or {}).items()
                for option in ("--env", "=".join(each))
            )
            return docker("exec", "--workdir", "/w", *given, container, *command)

        step(*SHELL, "cp -a /in/. /w/")
        step(*start, env=env)
        step(*SHELL, SEAL)
        outputs = step(
            "node",
            "-e",
            "process.stdout.write(require('fs').readFileSync('step/outputs.json'))",
        )
    finally:
        if container:
            docker("rm", "--force", container)
        docker("volume", "rm", "--force", volume)
    (only,) = json.loads(outputs)["batch"]
    assert only["run"] == RUN
    assert only["outputs"]["ended"] == "finished", only
