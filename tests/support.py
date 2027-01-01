"""What the tests share: the declaration, the sandbox flags and test inputs."""

import ast
import base64
import hashlib
import inspect
import io
import json
import math
import os
import platform
import re
import stat
import tarfile
import textwrap
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
NAME = "primitive-exec"
SCHEMA_VERSION = 6
USERNS = Path(__file__).resolve().parent / "userns.py"
RUN_DOCUMENT = Path(__file__).resolve().parent / "run_document.py"
ENV = "env.json"
"""The job's environment a test writes in its step folder: `RUNS`, `TYPES`
and each `PORT_<port>`, as the backend gives exec."""
TASK = "in/task"
"""The task's checkout, where a test puts every file it gives exec."""
STORE = "server/unicon/packages.git/info/lfs/objects"
"""Where a test's pieces are fetched from, under its step folder, which
exec reaches as the platform's package store."""
BOX_USERS = "60000-60009"
"""The box users the tests give exec: one step's range."""
CACHE_CAP_BYTES = str(10 * 1024**3)
"""The cache cap the tests give exec, as a runner does."""
STEP_MEMORY_MB = "1088"
"""The memory the in-process tests give exec's step: the compile box's
1024 MB and the 64 MB the step needs beside it, which holds a run of
512 MB, the most a test gives one, with its copies too."""
ISOLATE_LIMITS = ["--ulimit=nofile=1024:1048576", "--ulimit=stack=8388608:-1"]
"""Hard limits that let exec raise its soft limits for isolate's cleanup;
the Docker daemon's defaults can be lower than the deepest box needs."""

UNPRIVILEGED = os.environ.get("UNICON_TEST_UNPRIVILEGED") == "1"
"""Set to run the image tests in an ordinary container, through
`box-namespace`, in place of a privileged one."""
UNPRIVILEGED_FLAGS = [
    "--security-opt=seccomp=unconfined",
    "--security-opt=apparmor=rootlesskit",
    "--security-opt=systempaths=unconfined",
]
BOX_NAMESPACE = [
    *("sh", "-c"),
    '[ ! -d /work ] || chown -R 2000000000:2000000000 /work; exec box-namespace "$@"',
    "sh",
]
"""How such a container starts exec, on a `/work` the tests copied in: a machine's
is made by the runner, which starts through `box-namespace` too."""
CONTAINER = (
    [*UNPRIVILEGED_FLAGS, "--env=UNICON_TEST_UNPRIVILEGED=1"]
    if UNPRIVILEGED
    else ["--privileged"]
)

RunImage = Callable[..., dict[str, Any]]
Check = Callable[..., None]

SCORE = {"values": {"score": {"better": "higher", "at_least": 0, "at_most": 1}}}
"""A manifest as the diff script's: a score between 0 and 1, higher better."""


def a_wheel(folder: Path, name: str, files: dict[str, str]) -> Path:
    """A wheel of `name` 1.0 in `folder`, for any Python, holding `files`
    and its `dist-info`, each file's hash in its `RECORD`, as an installer
    reads one. A file that starts with `#!` is executable."""
    dist = f"{name}-1.0.dist-info"
    content = files | {
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n",
        f"{dist}/WHEEL": "Wheel-Version: 1.0\nGenerator: tests\n"
        "Root-Is-Purelib: true\nTag: py3-none-any\n",
    }
    rows = []
    for path, text in content.items():
        digest = hashlib.sha256(text.encode()).digest()
        encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        rows.append(f"{path},sha256={encoded},{len(text.encode())}")
    wheel = folder / f"{name}-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in content.items():
            member = zipfile.ZipInfo(path)
            mode = 0o755 if text.startswith("#!") else 0o644
            member.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(member, text)
        archive.writestr(f"{dist}/RECORD", "\n".join([*rows, f"{dist}/RECORD,,"]))
    return wheel


def a_conda_package(
    folder: Path,
    name: str,
    files: Mapping[str, str | bytes],
    links: Mapping[str, str] | None = None,
    listed: Mapping[str, dict[str, str]] | None = None,
    noarch: str | None = None,
    depends: Sequence[str] = (),
    version: str = "1.0",
) -> dict[str, Any]:
    """A conda package of `name` in `folder`, for any platform, holding
    `files` and the symbolic `links`, named by its SHA-256, and the piece a
    lock lists it as. A file that starts with `#!` is executable. `listed` is
    what the package's list says of a path beside or in place of what it is,
    one of `noarch` "python" is for any Python, and it `depends` on others."""
    links, listed = links or {}, listed or {}
    held = {
        path: each.encode() if isinstance(each, str) else each
        for path, each in files.items()
    }
    record = {"name": name, "version": version, "build": "0", "build_number": 0}
    record |= {"depends": list(depends), "subdir": "noarch"}
    record |= {"noarch": noarch} if noarch else {}
    paths: list[dict[str, Any]] = [
        {
            "_path": path,
            "path_type": "hardlink",
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_in_bytes": len(content),
        }
        for path, content in held.items()
        if not path.startswith("info/")
    ]
    paths += [{"_path": path, "path_type": "softlink"} for path in links]
    paths = [path | listed.get(path["_path"], {}) for path in paths]
    held |= {
        "info/index.json": json.dumps(record).encode(),
        "info/paths.json": json.dumps({"paths_version": 1, "paths": paths}).encode(),
        "info/files": "".join(f"{path}\n" for path in [*files, *links]).encode(),
    }
    package = folder / f"{name}-{version}-0.tar.bz2"
    with tarfile.open(package, "w:bz2") as archive:
        for path, target in links.items():
            link = tarfile.TarInfo(path)
            link.type, link.linkname = tarfile.SYMTYPE, target
            archive.addfile(link)
        for path, content in held.items():
            if path in links or path.split("/")[0] in links:
                continue
            member = tarfile.TarInfo(path)
            member.size = len(content)
            member.mode = 0o755 if content.startswith(b"#!") else 0o644
            archive.addfile(member, io.BytesIO(content))
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    size = package.stat().st_size
    package.rename(folder / digest)
    piece = {"sha256": digest, "file_name": package.name, "size": size}
    return piece | {"record": record}


class Task(str):
    """A path in the task's checkout, `TASK`, which a folder's ends in `/`."""


class Pointer(dict[str, Any]):
    """A port's value written as it is, the same for every run."""


Ports = dict[str, Any]
"""One run's ports as a test gives them: a value, a `Task` file or folder,
a `Pointer`, a list of files or folders for a port that takes several,
a mapping for named files, or `programs`' programs by name."""


def env_of(work: Path) -> dict[str, str]:
    """The job's environment a test wrote in `work`, with the package store
    under it."""
    env: dict[str, str] = json.loads((work / ENV).read_text())
    return env | {"GITHUB_SERVER_URL": f"file://{work}/server"}


def filters_with(more: int) -> str:
    """How many seccomp filters a process has with `more` beside the
    container's own: Docker Desktop gives even a privileged container one."""
    found = re.search(
        r"^Seccomp_filters:\s*(\d+)$", Path("/proc/self/status").read_text(), re.M
    )
    assert found
    return str(int(found[1]) + more)


def stepped(work: Path) -> int:
    from exec.main import step

    return step(work, env_of(work))


def prepared(work: Path) -> list[Any]:
    from exec.prepare import prepare

    items = prepare(work, env_of(work))
    assert items is not None
    return items


def port_types() -> dict[str, Any]:
    """Each port's type, as the backend gives exec in `TYPES`: every form's
    ports as one set, a programs port's by each program's input."""
    document = yaml.safe_load((ROOT / "primitive.yaml").read_text())
    found: dict[str, Any] = {}
    for each in document["forms"].values():
        for name, port in each["inputs"].items():
            found[name] = (
                {inner: one["type"] for inner, one in port["inputs"].items()}
                if port["type"] == "programs"
                else port["type"]
            )
    return found


def leaves(value: Any, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    """Each value of a run's ports by its path, a list of files or folders
    by each one's place."""
    if isinstance(value, Pointer) or value == {}:
        return [(path, value)]
    if isinstance(value, dict):
        return [
            found for key, each in value.items() for found in leaves(each, (*path, key))
        ]
    if isinstance(value, list) and all(isinstance(each, Task) for each in value):
        return [((*path, str(n)), each) for n, each in enumerate(value)]
    return [(path, value)]


def text_of(value: Any) -> Any:
    """A value as the backend writes it: a scalar as text, links as they
    are."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return json.dumps(value)
    return value


def write_step(work: Path, runs: list[tuple[str, Ports]], batched: bool = True) -> None:
    """Write the job's environment for `runs`, each run's ports: a step done
    per run gives each port a value per run, and one done once, `batched`
    false, its one run's values alone. Every run gives the same ports."""
    columns: dict[tuple[str, ...], list[Any]] = {}
    for _, ports in runs:
        for path, value in leaves(ports):
            columns.setdefault(path, []).append(value)
    env = {
        "RUNS": json.dumps([run for run, _ in runs]),
        "TYPES": json.dumps(port_types()),
    }
    for path, values in columns.items():
        assert len(values) == len(runs), f"a run gives no {'/'.join(path)}"
        first = values[0]
        if isinstance(first, Pointer) or first == {}:
            written: Any = first
        elif isinstance(first, Task):
            written = {"task": values if batched else first}
        else:
            texts = [text_of(each) for each in values]
            written = {"value": texts} if batched else texts[0]
        env[f"PORT_{'/'.join(path)}"] = json.dumps(written)
    work.mkdir(parents=True, exist_ok=True)
    (work / ENV).write_text(json.dumps(env))


def attach(work: Path, runs: list[tuple[str, dict[str, Any]]]) -> None:
    """Give each program of `runs` the required environment input: the
    test lock, `UNICON_TEST_LOCK`, as the task's, or one locking nothing."""
    from exec.compile.environment import PLATFORMS

    template = Path(os.environ.get("UNICON_TEST_LOCK", "/nonexistent-test-lock"))
    lock = (
        json.loads(template.read_bytes())
        if template.is_file()
        else {
            "version": 5,
            "prefix": "/env",
            "sets": {"task": {PLATFORMS[platform.machine().lower()]: {}}},
        }
    )
    task = work / "in/task"
    task.mkdir(parents=True, exist_ok=True)
    (task / "lock.json").write_text(json.dumps(lock))
    given = {"task": "lock.json", "set": "task"}
    for _, ports in runs:
        programs = ports.get("programs", {})
        for each in programs.values() if programs else [ports]:
            each.setdefault("environment", Pointer(given))


def store_of(work: Path) -> Path:
    folder = work / STORE
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def write_lock(work: Path, platform: str, languages: dict[str, Any]) -> Pointer:
    """Write the task's lock of `languages` for `platform` as its set
    `task`, and return the environment input naming it."""
    lock = {"version": 5, "prefix": "/env", "sets": {"task": {platform: languages}}}
    (work / TASK).mkdir(parents=True, exist_ok=True)
    (work / TASK / "lock.json").write_text(json.dumps(lock))
    return Pointer({"task": "lock.json", "set": "task"})


def declaration(form: str = "one") -> dict[str, Any]:
    """This repo's primitive.yaml, the shared keys with one form's keys on top.

    `form` is `one` or `programs`.
    """
    document: dict[str, Any] = yaml.safe_load((ROOT / "primitive.yaml").read_text())
    forms = document.pop("forms")
    chosen = forms[form]
    document.pop("description", None)
    if "description" in chosen:
        document["description"] = chosen.pop("description")
    document.update(chosen)
    return document


def returned_outcomes(function: Callable[..., object]) -> set[str]:
    """Every outcome `function` can give, read from its source rather than
    from runs: each word a `return` gives, or, where it returns a mapping,
    the word under its "outcome", a lookup's keys left out. So a new way to
    an outcome is found though no test takes it.
    """
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Return) or node.value is None:
            continue
        value: ast.expr | None = node.value
        if isinstance(value, ast.Dict):
            value = next(
                (
                    word
                    for key, word in zip(value.keys, value.values, strict=True)
                    if isinstance(key, ast.Constant) and key.value == "outcome"
                ),
                None,
            )
        if value is None:
            continue
        keys = {
            id(key)
            for part in ast.walk(value)
            if isinstance(part, ast.Dict)
            for key in part.keys
            if key is not None
        }
        found |= {
            part.value
            for part in ast.walk(value)
            if isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and id(part) not in keys
        }
    return found


def container_limits(
    cpu_time_limit: float | None,
    memory_limit: float | None,
    items: int,
    wall_time_limit: float | None = None,
    language: str = "python",
    gpus: float | None = None,
    gpu_memory: float | None = None,
) -> dict[str, int]:
    """The container limits the harness gives a batch, from the declaration.

    Each limit is raised by each of its `limits_from` sources whose input is
    given or has a default, the memory a language's compile takes for its
    name, rounded up, the largest winning; a batch's time and CPU are the
    per-item value times the number of items, and its time has `once_time_ms`
    added once, for the compile.
    """
    document = declaration()
    inputs = {
        "cpu_time_limit": cpu_time_limit,
        "wall_time_limit": wall_time_limit,
        "memory_limit": memory_limit,
        "language": language,
        "gpus": gpus,
        "gpu_memory": gpu_memory,
    }
    limits: dict[str, int] = {}
    for name, value in document["limits"].items():
        if name == "once_time_ms":
            continue
        for rule in document.get("limits_from", {}).get(name, []):
            given = inputs[rule["input"]]
            if given is None:
                given = document["inputs"][rule["input"]].get("default")
            if isinstance(given, str):
                given = document["languages"][given]["memory_mb"]
            if given is not None:
                raised = given * rule.get("scale", 1) + rule.get("add", 0)
                value = max(value, math.ceil(raised))
        limits[name] = value * items if name == "time_ms" else value
    limits["time_ms"] += document["limits"]["once_time_ms"]
    return limits


def limits_of(work: Path) -> dict[str, int]:
    """The container limits the harness gives the batch written in `work`,
    from its first run's values."""
    env = env_of(work)

    def given(name: str) -> Any:
        value = json.loads(env.get(f"PORT_{name}", "null"))
        if isinstance(value, dict):
            value = value["value"][0]
        return value if value is None or name == "language" else float(value)

    return container_limits(
        given("cpu_time_limit"),
        given("memory_limit"),
        len(json.loads(env["RUNS"])),
        given("wall_time_limit"),
        given("language"),
        given("gpus"),
        given("gpu_memory"),
    )


def step_flags(limits: dict[str, int]) -> list[str]:
    """The docker run flags an exec step container gets: `CONTAINER`, so exec
    can make its boxes, and the network Docker gives it, as a job's step has
    one. Under root Docker, as on Docker Desktop and a CI machine, exec
    refuses to start, so the tests start it through `USERNS`.
    """
    memory = f"{limits['memory_mb']}m"
    return [
        *CONTAINER,
        *ISOLATE_LIMITS,
        f"--memory={memory}",
        f"--memory-swap={memory}",
        f"--pids-limit={limits['pids']}",
        "--cpus=1",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m",
        f"--env=UNICON_BOX_USERS={BOX_USERS}",
        f"--env=UNICON_CACHE_CAP_BYTES={CACHE_CAP_BYTES}",
        f"--env=UNICON_STEP_MEMORY_MB={limits['memory_mb']}",
    ]


def assemble_flags(volume: str, archives: Path, lock: Path, prepare: Path) -> list[str]:
    """The docker run flags to assemble the toolchains of `lock` from
    `archives` into the cache `volume` with the script `prepare`, as a step
    does, so exec can make its boxes."""
    flags = [*step_flags({"memory_mb": int(STEP_MEMORY_MB), "pids": 160})]
    flags += ["--network", "none", "--volume", f"{volume}:/cache"]
    flags += ["--volume", f"{archives}:/archives:ro"]
    flags += ["--volume", f"{lock}:/fixture.json:ro"]
    flags += ["--volume", f"{USERNS}:/userns.py:ro"]
    return [*flags, "--volume", f"{prepare}:/prepare.py:ro"]


SOURCE_NAMES = {
    "c": "main.c",
    "cpp": "main.cpp",
    "java": "Main.java",
    "python": "main.py",
    "ipynb": "main.ipynb",
}
"""The file a test program's source is written to, by language."""


def write_source(folder: Path, source: str | dict[str, str], language: str) -> None:
    """Write a program's source folder: one file of the language's own
    name, or each file of `source`, by its path in the folder."""
    files = source if isinstance(source, dict) else {SOURCE_NAMES[language]: source}
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)


def batch_inputs(
    work: Path,
    source: str | dict[str, str],
    items: list[tuple[str, str]],
    cpu_time_limit: float | None = 1.0,
    memory_limit: float | None = 64,
    wall_time_limit: float | None = None,
    data: Mapping[str, Mapping[str, bytes | Mapping[str, bytes]]] | None = None,
    manifest: dict[str, Any] | None = None,
    language: str = "python",
) -> None:
    """Write the step's job for `batch_ports`."""
    write_step(
        work,
        batch_ports(
            work,
            source,
            items,
            cpu_time_limit,
            memory_limit,
            wall_time_limit,
            data,
            manifest,
            language,
        ),
    )


def batch_ports(
    work: Path,
    source: str | dict[str, str],
    items: list[tuple[str, str]],
    cpu_time_limit: float | None = 1.0,
    memory_limit: float | None = 64,
    wall_time_limit: float | None = None,
    data: Mapping[str, Mapping[str, bytes | Mapping[str, bytes]]] | None = None,
    manifest: dict[str, Any] | None = None,
    language: str = "python",
) -> list[tuple[str, Ports]]:
    """Write the files of the step's runs under `TASK`, as the job checks
    them out, and return each run's ports: the program is the folder
    `1/source/` (`write_source`), in `language`, and the nth item's input
    its data file `input`, `<n + 1>/data/input`. A `manifest`, given every
    item, is `manifest.yaml`.

    `items` are (run, input) pairs, all run under the same limits,
    a limit of none left out; `data` gives each run it names its other data
    items, by name and content, under `<n + 1>/data/`: a file's bytes, or
    a folder's files by name.
    """
    task = work / TASK
    (task / "1" / "source").mkdir(parents=True)
    write_source(task / "1" / "source", source, language)
    if manifest is not None:
        (task / "manifest.yaml").write_text(json.dumps(manifest))
    runs = []
    for number, (run, text) in enumerate(items, 2):
        folder = task / str(number) / "data"
        folder.mkdir(parents=True)
        given = {"input": text.encode(), **(data or {}).get(run, {})}
        files = {}
        for name, content in given.items():
            path = f"{number}/data/{name}"
            if isinstance(content, Mapping):
                (task / path).mkdir()
                for inner, each in content.items():
                    (task / path / inner).write_bytes(each)
                files[name] = Task(f"{path}/")
            else:
                (task / path).write_bytes(content)
                files[name] = Task(path)
        ports: Ports = {
            "program": [Task("1/source/")],
            "language": language,
            "data": files,
        }
        if memory_limit is not None:
            ports["memory_limit"] = memory_limit
        if cpu_time_limit is not None:
            ports["cpu_time_limit"] = cpu_time_limit
        if wall_time_limit is not None:
            ports["wall_time_limit"] = wall_time_limit
        if manifest is not None:
            ports["manifest"] = Task("manifest.yaml")
        runs.append((run, ports))
    attach(work, runs)
    return runs


def peek_input(work: str) -> str:
    """The input of a `peek` run after a first run: the paths it
    tries to read, which are the other run's output and input, the step's own
    files and directories, the container's own `/etc`, its own /tmp, and one
    system file.
    """
    paths = [
        f"{work}/out/1/output",
        f"{work}/in/task/2/data/input",
        f"{work}/env.json",
        f"{work}/out",
        work,
        "/etc/resolv.conf",
        "/tmp",
        "/usr/lib/os-release",
    ]
    return "\n".join(["peek", *paths, ""])


def peeked(work: str) -> list[str]:
    """What a `peek` run prints in a box: none of the step's paths is there to
    name, nor the container's `/etc`, and it lists its own /tmp and reads the
    system file."""
    return [
        f"refused {work}/out/1/output 2",
        f"refused {work}/in/task/2/data/input 2",
        f"refused {work}/env.json 2",
        f"refused {work}/out 2",
        f"refused {work} 2",
        "refused /etc/resolv.conf 2",
        "read /tmp",
        "read /usr/lib/os-release",
    ]


def by_run(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["run"]: entry["outputs"] for entry in result["batch"]}


def printed(work: Path, outputs: dict[str, Any]) -> str:
    """What one item's program printed, the `stdout` of its `output`."""
    return (work / str(outputs["output"]["folder"]) / "stdout").read_text()


def outbox_of(work: Path, output: dict[str, Any]) -> dict[str, str]:
    """Every file of an `output` folder but `stdout`, by its path in it."""
    folder = work / str(output["folder"])
    return {
        str(path.relative_to(folder)): path.read_text()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path != folder / "stdout"
    }


PROGRAM = """
import os, signal, sys, time
given = open("/data/input", errors="surrogateescape")
case = given.readline().strip()
if case == "double":
    print(int(given.readline()) * 2)
elif case == "spin":
    while True:
        pass
elif case == "sleep":
    time.sleep(60)
elif case == "grow":
    blocks = []
    while True:
        blocks.append(b"x" * (8 * 1024 * 1024))
elif case == "flood":
    line = "y" * 1023 + "\\n"
    while True:
        sys.stdout.write(line)
elif case == "fail":
    print("partial")
    sys.exit(3)
elif case == "escape":
    work = given.readline().strip()
    for path in (work + "/escaped", work + "/env.json", "/tmp/escaped"):
        try:
            open(path, "w").close()
            print("wrote", path)
        except OSError as error:
            print("refused", path, error.errno)
    open("here", "w").write("fine")
    print("cwd", sorted(os.listdir(".")))
elif case == "peek":
    for path in given.read().split():
        try:
            if os.path.isdir(path):
                os.listdir(path)
            else:
                open(path, "rb").close()
            print("read", path)
        except OSError as error:
            print("refused", path, error.errno)
elif case == "linger":
    if os.fork() == 0:
        os.setsid()
        time.sleep(60)
        os._exit(0)
    print("left one behind")
elif case == "chmod":
    work = given.readline().strip()
    print("changed")
    sys.stdout.flush()
    for path in (work + "/out/1", work + "/out", work + "/in/task/3/data/input", work):
        try:
            os.chmod(path, 0)
        except OSError:
            pass
    try:
        os.fchmod(1, 0)
    except OSError:
        pass
elif case == "deep":
    for _ in range(17):
        os.mkdir("a" * 255)
        os.chdir("a" * 255)
    print("deep")
elif case == "census":
    print(len([p for p in os.listdir("/proc") if p.isdigit()]))
elif case == "parricide":
    try:
        os.kill(os.getppid(), 9)
    except OSError as error:
        print("refused", error.errno, flush=True)
        os._exit(1)
    print("after")
elif case == "freeze":
    try:
        os.kill(os.getppid(), signal.SIGSTOP)
    except OSError:
        pass
    while True:
        pass
elif case == "hidden-work":
    if os.fork() == 0:
        while True:
            pass
    time.sleep(30)
elif case == "hidden-memory":
    child = os.fork()
    if child == 0:
        blocks = []
        while True:
            blocks.append(b"x" * (8 * 1024 * 1024))
    os.waitpid(child, 0)
elif case in ("split-memory", "undumpable-split-memory"):
    if case.startswith("undumpable"):
        import ctypes
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
    child = os.fork()
    block = b"x" * (40 * 1024 * 1024)
    time.sleep(0.5)
    if child == 0:
        os._exit(0)
    os.waitpid(child, 0)
    print("held", 2 * len(block) // 1024 // 1024)
elif case in ("hold-memory", "shared-memory"):
    block = b"x" * (40 * 1024 * 1024)
    if case == "shared-memory" and os.fork() == 0:
        time.sleep(0.5)
        os._exit(0)
    time.sleep(0.5)
    print("held", len(block) // 1024 // 1024)
elif case in ("file-memory", "unlinked-memory", "memfd-memory"):
    block = b"x" * (24 * 1024 * 1024)
    chunk = b"y" * (1024 * 1024)
    for name in ("one", "two"):
        if case == "memfd-memory":
            if hasattr(os, "memfd_create"):
                kept = os.memfd_create(name)
            else:
                # Some interpreters omit the wrapper; call the same kernel API.
                import ctypes
                kept = ctypes.CDLL(None, use_errno=True).memfd_create(name.encode(), 1)
                if kept < 0:
                    raise OSError(ctypes.get_errno(), "memfd_create")
        else:
            kept = os.open(name, os.O_RDWR | os.O_CREAT)
            if case == "unlinked-memory":
                os.unlink(name)
        for _ in range(24):
            os.write(kept, chunk)
    time.sleep(0.5)
    print("held", (len(block) + 48 * len(chunk)) // 1024 // 1024)
elif case == "pipe-memory":
    block = b"x" * (24 * 1024 * 1024)
    pipes = []
    for _ in range(48 * 16):
        read_end, write_end = os.pipe()
        os.set_blocking(write_end, False)
        os.write(write_end, b"y" * (64 * 1024))
        os.close(read_end)
        pipes.append(write_end)
    time.sleep(0.5)
    print("held", (len(block) + 48 * 1024 * 1024) // 1024 // 1024)
elif case == "socket-memory":
    import socket
    block = b"x" * (24 * 1024 * 1024)
    pairs, sent = [], 0
    while sent < 48 * 1024 * 1024 and len(pairs) < 400:
        one, two = socket.socketpair()
        one.setblocking(False)
        try:
            while True:
                sent += one.send(b"y" * 65536)
        except BlockingIOError:
            pass
        pairs.append((one, two))
    time.sleep(0.5)
    print("held", (len(block) + sent) // 1024 // 1024)
elif case == "small-file":
    block = b"x" * (40 * 1024 * 1024)
    with open("note", "wb") as note:
        note.write(b"z" * (1024 * 1024))
    time.sleep(0.5)
    print("held", len(block) // 1024 // 1024)
elif case == "prying":
    for path in ("/proc/%d/fd/3" % os.getppid(), "/proc/1/mem"):
        try:
            open(path, "rb").close()
            print("opened", path)
        except OSError as error:
            print("refused", error.errno)
elif case == "interrupt":
    import signal
    try:
        os.kill(1, signal.SIGINT)
    except OSError as error:
        print("refused", error.errno)
    print("still here")
elif case == "leave-sysv":
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    kind, count = given.readline().split()
    made = 0
    for key in range(0x5EED0000, 0x5EED0000 + int(count)):
        if kind == "shm":
            made += libc.shmget(key, 4096, 0o1600) >= 0
        elif kind == "msg":
            made += libc.msgget(key, 0o1600) >= 0
        else:
            made += libc.semget(key, 1, 0o1600) >= 0
    print("made", kind, made)
elif case == "find-sysv":
    kind = given.readline().strip()
    with open("/proc/sysvipc/" + kind) as table:
        print("found", kind, len(table.read().splitlines()) - 1)
elif case == "core-limit":
    import ctypes, errno, platform, resource

    libc = ctypes.CDLL(None, use_errno=True)
    x86 = platform.machine() == "x86_64"
    core, none = resource.RLIMIT_CORE, (ctypes.c_uint64 * 2)(0, 0)
    calls = {
        "setrlimit": (160 if x86 else 164, core, none),
        "prlimit64": (302 if x86 else 261, 0, core, none, None),
    }
    for name, call in calls.items():
        done = libc.syscall(*call)
        print(name, "made" if done >= 0 else errno.errorcode[ctypes.get_errno()])
    print(*resource.getrlimit(core))
elif case == "mark":
    os.setxattr(sys.argv[0], "user.leak", b"hidden input")
    os.utime(sys.argv[0], (1000000000, 1000000000))
    print("marked")
elif case == "bury":
    megabytes = int(given.readline())
    for _ in range(17):
        os.mkdir("a" * 255)
        os.chdir("a" * 255)
    os.mkdir("box")
    os.chdir("box")
    for number in range(megabytes):
        with open(f"part-{number}", "wb") as part:
            part.write(b"z" * 2**20)
    os.chdir("..")
    os.chmod("box", 0)
    print("buried", megabytes)
elif case == "folders":
    for number in range(int(given.readline())):
        os.mkdir(f"f{number}")
    print("made them")
elif case == "free":
    status = os.statvfs(".")
    print("free", status.f_bavail * status.f_frsize // 2**20)
elif case == "lock-scratch":
    for path, mode in (
        (os.path.dirname(os.path.abspath(sys.argv[0])), 0o500),
        (sys.argv[0], 0),
        ("/work/in/task/1/source/main.py", 0),
    ):
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    print("locked")
elif case == "leave-mq":
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    made = libc.mq_open(b"/leak", os.O_CREAT | os.O_RDWR, 0o600, None)
    print("made" if made >= 0 else "refused", ctypes.get_errno() if made < 0 else 0)
elif case == "find-mq":
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    found = libc.mq_open(b"/leak", os.O_RDONLY)
    print("found" if found >= 0 else "none", ctypes.get_errno() if found < 0 else 0)
elif case == "named":
    for name in sorted(os.listdir("/data")):
        with open("/data/" + name, "rb") as stream:
            data = stream.read()
        mode = oct(os.stat("/data/" + name).st_mode & 0o777)
        print(name, mode, len(data), data[:16].decode(errors="replace").strip())
    mounts = [line.split() for line in open("/proc/self/mountinfo")]
    print("ro", any(f[4] == "/data" and "ro" in f[5].split(",") for f in mounts))
    for name in given.read().split():
        try:
            open("/data/" + name, "w").close()
            print("wrote", name)
        except OSError as error:
            print("refused", name, error.errno)
elif case == "big":
    with open("/data/big", "rb") as stream:
        stream.seek(-4096, os.SEEK_END)
        print(stream.tell() + len(stream.read()))
    tmp = os.statvfs("/tmp")
    print(tmp.f_blocks * tmp.f_frsize < 1 << 30)
    mounts = [line.split() for line in open("/proc/self/mountinfo")]
    print("ro", any(f[4] == "/data" and "ro" in f[5].split(",") for f in mounts))
    try:
        open("/data/big", "ab").close()
    except OSError as error:
        print("refused", error.errno)
elif case == "notify":
    import ctypes, errno

    libc = ctypes.CDLL(None, use_errno=True)
    for name, args in (
        ("inotify_init", ()),
        ("inotify_init1", (0,)),
        ("fanotify_init", (0x200, 0)),
    ):
        made = getattr(libc, name)(*args)
        print(name, "made" if made >= 0 else errno.errorcode[ctypes.get_errno()])
elif case == "shared-pages":
    import ctypes, errno, platform

    libc = ctypes.CDLL(None, use_errno=True)
    numbers = {
        "fadvise64": (221, 223),
        "cachestat": (451, 451),
        "preadv2": (327, 286),
        "io_setup": (206, 0),
        "openat2": (437, 437),
        "mbind": (237, 235),
        "move_pages": (279, 239),
        "migrate_pages": (256, 238),
    }
    for name, (x86_64, aarch64) in numbers.items():
        number = x86_64 if platform.machine() == "x86_64" else aarch64
        made = libc.syscall(number, *[ctypes.c_long(0)] * 6)
        print(name, "made" if made >= 0 else errno.errorcode[ctypes.get_errno()])
elif case == "bpf":
    import ctypes, errno, platform, struct

    # BPF_MAP_CREATE of an array map of one entry, its key and value 4 bytes.
    # An empty request would be refused as invalid though the call is allowed.
    libc = ctypes.CDLL(None, use_errno=True)
    number = {"x86_64": 321, "aarch64": 280}[platform.machine()]
    asked = struct.pack("IIII", 2, 4, 4, 1).ljust(128, bytes(1))
    made = libc.syscall(number, 0, asked, len(asked))
    print("bpf", "made" if made >= 0 else errno.errorcode[ctypes.get_errno()])
elif case == "shared-calls":
    import ctypes, errno, fcntl, platform, socket, struct

    libc = ctypes.CDLL(None, use_errno=True)
    x86_64 = platform.machine() == "x86_64"
    shared = os.open("/usr/bin/env", os.O_RDONLY)
    folder = os.open("/usr/bin", os.O_RDONLY)
    lock = struct.pack("hhqqi4x", fcntl.F_RDLCK, 0, 0, 1, 0)
    commands = {
        "F_SETLK": (shared, lock),
        "F_SETLKW": (shared, lock),
        "F_OFD_SETLK": (shared, lock),
        "F_OFD_SETLKW": (shared, lock),
        "F_SETLEASE": (shared, ctypes.c_long(fcntl.F_RDLCK)),
        "F_NOTIFY": (folder, ctypes.c_long(fcntl.DN_CREATE)),
    }

    def said(number, *arguments):
        made = libc.syscall(ctypes.c_long(number), *arguments)
        return "made" if made >= 0 else errno.errorcode[ctypes.get_errno()]

    # The kernel reads the low 32 bits of the argument that says what is asked.
    for high in (0, 1 << 32):
        family = ctypes.c_ulong(socket.AF_VSOCK | high)
        kind = ctypes.c_long(socket.SOCK_STREAM)
        made = said(41 if x86_64 else 198, family, kind, ctypes.c_long(0))
        print("AF_VSOCK", high, made)
        for name, (opened, argument) in commands.items():
            command = ctypes.c_ulong(getattr(fcntl, name) | high)
            made = said(72 if x86_64 else 25, ctypes.c_long(opened), command, argument)
            print(name, high, made)
elif case == "leave-marks":
    import mmap

    for path in given.read().split():
        if not os.path.exists(path):
            continue
        with open(path, "rb") as stream:
            mapped = mmap.mmap(stream.fileno(), 0, prot=mmap.PROT_READ)
        mapped.madvise(mmap.MADV_RANDOM)
        print("read", sum(mapped[at] >= 0 for at in range(0, len(mapped), 1 << 16)))
elif case == "filter":
    import ctypes, errno, platform

    libc = ctypes.CDLL(None, use_errno=True)

    def said(result):
        return "done" if result >= 0 else errno.errorcode[ctypes.get_errno()]

    class Rule(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte),
            ("k", ctypes.c_uint),
        ]

    class Filter(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("rules", ctypes.POINTER(Rule))]

    # PR_SET_NO_NEW_PRIVS is 38, PR_SET_SECCOMP 22, SECCOMP_MODE_FILTER 2,
    # and the one rule returns SECCOMP_RET_ALLOW for every call.
    print("clear no_new_privs", said(libc.prctl(38, 0, 0, 0, 0)))
    allow = (Rule * 1)(Rule(0x06, 0, 0, 0x7FFF0000))
    print("allow all", said(libc.prctl(22, 2, ctypes.byref(Filter(1, allow)), 0, 0)))
    add_key = {"x86_64": 248, "aarch64": 217}[platform.machine()]
    print("add_key", said(libc.syscall(add_key, b"user", b"left", b"secret", 6, -3)))
    print("inotify_init1", said(libc.inotify_init1(0)))
    child = os.fork()
    if child == 0:
        os._exit(0 if libc.inotify_init1(0) >= 0 else ctypes.get_errno())
    code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    print("child inotify_init1", errno.errorcode.get(code, code))
    with open("/proc/self/status") as stream:
        status = dict(line.split(":", 1) for line in stream)
    for name in ("NoNewPrivs", "Seccomp", "Seccomp_filters", "CapPrm", "CapEff"):
        print(name, status[name].strip())
elif case == "spoil":
    for action in (
        lambda: os.chmod("/data/answer", 0o644),
        lambda: open("/data/answer", "w").write("spoiled"),
        lambda: os.remove("/data/answer"),
    ):
        try:
            action()
        except OSError as error:
            print("refused", error.errno)
    print("spoiled")
elif case == "sockets":
    import ctypes
    import socket
    libc = ctypes.CDLL(None, use_errno=True)
    for name, family, address in (
        ("AF_INET", socket.AF_INET, ("1.1.1.1", 443)),
        ("AF_INET6", socket.AF_INET6, ("2606:4700:4700::1111", 443)),
    ):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as made:
                made.settimeout(2)
                made.connect(address)
            print("connect", name, True)
        except OSError as error:
            print("connect", name, error.errno)
    one, two = socket.socketpair()
    one.sendall(b"x")
    print("socketpair AF_UNIX", two.recv(1) == b"x")
    params = ctypes.create_string_buffer(120)
    ring = libc.syscall(425, 8, params)
    print("io_uring_setup", ring >= 0 or ctypes.get_errno())
    import platform
    keyring = {"x86_64": (248, 249, 250), "aarch64": (217, 218, 219)}
    add_key, request_key, keyctl = keyring[platform.machine()]
    made = libc.syscall(add_key, b"user", b"left", b"secret", 6, -3)
    print("add_key", made >= 0 or ctypes.get_errno())
    found = libc.syscall(request_key, b"user", b"left", None, 0)
    print("request_key", found >= 0 or ctypes.get_errno())
    session = libc.syscall(keyctl, 0, -3, 0)
    print("keyctl", session >= 0 or ctypes.get_errno())
elif case == "find-key":
    import ctypes
    import platform
    libc = ctypes.CDLL(None, use_errno=True)
    request_key = {"x86_64": 249, "aarch64": 218}[platform.machine()]
    found = libc.syscall(request_key, b"user", b"left", None, 0)
    print("request_key", found >= 0 or ctypes.get_errno())
    with open("/proc/keys") as keys:
        print("listed", "left" in keys.read())
elif case == "devices":
    print("dev", sorted(os.listdir("/dev")))
    for path in given.read().split():
        try:
            os.close(os.open(path, os.O_RDONLY))
            print("opened", path)
        except OSError as error:
            print("refused", path, error.errno)
elif case == "leave-files":
    for path in ("left", "/tmp/left", "/dev/shm/left"):
        with open(path, "w") as stream:
            stream.write("hidden answer")
    print("left")
elif case == "find-files":
    for path in ("left", "/tmp/left", "/dev/shm/left"):
        print(path, os.path.exists(path))
    print("box", sorted(os.listdir("/box")))
elif case == "fill":
    folder = given.readline().strip()
    written = 0
    with open(os.path.join(folder, "fill"), "wb") as stream:
        while True:
            stream.write(b"z" * 2**20)
            stream.flush()
            written += 1
elif case == "files":
    folder = given.readline().strip() or "."
    made = 0
    try:
        while True:
            open(os.path.join(folder, f"f{made}"), "w").close()
            made += 1
    except OSError as error:
        # Most of the box's 60,000 inodes. An earlier ENOSPC is not the cap.
        print("stopped", error.errno, made > 50_000)
elif case == "nest":
    made = 0
    try:
        while True:
            os.mkdir("d")
            os.chdir("d")
            made += 1
    except OSError as error:
        # Most of the box's 60,000 inodes. An earlier ENOSPC is not the cap.
        print("nested", error.errno, made > 50_000)
elif case == "stdin":
    import stat
    print(repr(sys.stdin.read()), stat.S_ISCHR(os.fstat(0).st_mode))
elif case == "child-memory":
    child = os.fork()
    if child == 0:
        block = b"x" * (40 * 1024 * 1024)
        time.sleep(0.5)
        os._exit(0)
    os.waitpid(child, 0)
    print("waited")
elif case == "fork-hold":
    children = 0
    try:
        while children < 200:
            if os.fork() == 0:
                time.sleep(3)
                os._exit(0)
            children += 1
    except OSError:
        pass
    print("forked", children, flush=True)
    time.sleep(3)
elif case == "fork-bomb":
    children = 0
    try:
        while True:
            pid = os.fork()
            if pid == 0:
                time.sleep(60)
                os._exit(0)
            children += 1
    except OSError as error:
        print("stopped", error.errno, children < 128)
elif case == "values":
    for line in given.read().splitlines():
        name, _, value = line.partition(" ")
        with open(os.path.join("/box/out", name), "w") as stream:
            stream.write(value + "\\n")
    print("wrote")
elif case == "values-then-fail":
    with open("/box/out/score", "w") as stream:
        stream.write("1\\n")
    sys.exit(1)
elif case == "outbox":
    os.makedirs("/box/out/plots/inner")
    open("/box/out/notes.txt", "w").write("kept\\n")
    open("/box/out/plots/one.svg", "w").write("<svg/>")
    open("/box/out/plots/inner/two", "w").write("2")
    os.link("/box/out/notes.txt", "/box/out/again.txt")
    open("/box/out/stdout", "w").write("forged\\n")
    os.symlink("notes.txt", "/box/out/link")
    os.symlink("/etc", "/box/out/plots/folder-link")
    os.mkfifo("/box/out/fifo")
    open("/box/out/.hidden", "w").write("x")
    open("/box/out/my out.txt", "w").write("x")
    print("printed")
elif case == "outbox-unnamed":
    open(b"/box/out/\\xff", "w").write("x")
elif case == "outbox-size":
    printed, left = (int(word) for word in given.readline().split())
    sys.stdout.write("y" * printed)
    sys.stdout.flush()
    with open("/box/out/left", "wb") as stream:
        stream.write(b"z" * left)
    open("/box/out/kept", "w").write("kept")
elif case == "outbox-files":
    files, folders = (int(word) for word in given.readline().split())
    for number in range(folders):
        os.mkdir(f"/box/out/d{number}")
    for number in range(files):
        open(f"/box/out/f{number}", "w").close()
    print("made them")
elif case == "outbox-deep":
    os.chdir("/box/out")
    for number in range(int(given.readline())):
        os.mkdir("d" * 250)
        os.chdir("d" * 250)
    print("made them")
elif case == "outbox-where":
    print("outbox", os.listdir("/box/out"), os.access("/box/out", os.W_OK))
elif case == "outbox-link":
    target = given.readline().strip()
    open("/box/out/score", "w").write("1")
    os.symlink(target, "/box/out/message")
    print("linked")
elif case == "outbox-swap":
    target = given.readline().strip()
    os.rename("/box/out", "/box/out-gone")
    os.symlink(target, "/box/out")
    print("swapped")
elif case == "outbox-hardlink":
    target = given.readline().strip()
    try:
        os.link(target, "/box/out/message")
        print("linked")
    except OSError as error:
        print("refused", error.errno)
elif case == "data-tree":
    for root, _, files in sorted(os.walk("/data")):
        mode = oct(os.stat(root).st_mode & 0o777)
        print(root, mode, sorted(files))
        for name in sorted(files):
            path = os.path.join(root, name)
            mode = oct(os.stat(path).st_mode & 0o777)
            print(" ", name, mode, open(path).read().strip())
    try:
        open("/data/tests/one", "w").close()
    except OSError as error:
        print("refused", error.errno)
elif case == "read-mark":
    try:
        print("attribute", os.getxattr(sys.argv[0], "user.leak").decode())
    except OSError:
        print("no attribute")
    marked = os.stat(sys.argv[0]).st_mtime == 1000000000
    print("time", "marked" if marked else "fresh")
"""


GUESSES = {
    "values": {
        "verdict": {
            "type": "outcome",
            "outcomes": {"accepted": "green", "wrong_answer": "red"},
        },
        "message": {"type": "text", "optional": True},
        "guesses": {"better": "lower", "at_least": 1, "optional": True},
    }
}
"""The manifest of `JUDGE`'s guessing game: its verdict, `accepted` or
`wrong_answer`, what it says of it, and how many guesses the contestant took."""

NOTES: dict[str, Any] = {"values": {"message": {"type": "text"}}}
"""The manifest of a test program that says what it saw in its
`message`."""

SECRET = {"secret": b"737\n"}
"""The judge's hidden input for the guessing game: the number to guess."""

GAME_LINKS = ["contestant -> judge", "judge -> contestant"]


@dataclass(frozen=True)
class Spec:
    """One program of a test item: its source, which exec compiles, in its
    language, the words it reads from its data file `args`, its limits, a
    limit of none left out, its other data files, by name and content, the
    manifest it is given, and whether it stops the others."""

    source: str
    args: str
    language: str = "python"
    cpu_time_limit: float | None = 1.0
    memory_limit: float | None = 64
    wall_time_limit: float | None = None
    data: dict[str, bytes] = field(default_factory=dict)
    manifest: dict[str, Any] | None = None
    stops_others: bool = False
    gpus: int | None = None
    gpu_memory: int | None = None


Programs = dict[str, Spec]
TestItem = tuple[str, Programs, list[str]]
"""A test item: its run, its programs by name, and its links."""


def programs_container_limits(items: list[TestItem]) -> dict[str, int]:
    """The container limits the harness gives a batch, from the declaration.

    Each limit is raised by each of its `limits_from` sources, the sum or
    the largest of a number the item's programs take, or its `values` gives
    their language, over those that give it or its default, rounded up, the
    largest winning; a batch's time and CPU are summed over its items, and
    the others are the largest. The time has `once_time_ms` added once, for
    the compile.
    """
    document = declaration("programs")
    ports = document["inputs"]["programs"]["inputs"]
    limits: dict[str, int] = {}
    for name, floor in document["limits"].items():
        if name == "once_time_ms":
            continue
        values = []
        for _, programs, _ in items:
            value = floor
            for rule in document.get("limits_from", {}).get(name, []):
                over = (rule.get("sum") or rule.get("max")).split(".")[1]
                numbers = [
                    document["languages"][number]["memory_mb"]
                    if "values" in rule
                    else number
                    for spec in programs.values()
                    if (number := getattr(spec, over) or ports[over].get("default"))
                ]
                if not numbers:
                    continue
                total = sum(numbers) if "sum" in rule else max(numbers)
                raised = total * rule.get("scale", 1) + rule.get("add", 0)
                value = max(value, math.ceil(raised))
            values.append(value)
        limits[name] = sum(values) if name == "time_ms" else max(values)
    limits["time_ms"] += document["limits"]["once_time_ms"]
    return limits


def programs_batch_inputs(work: Path, items: list[TestItem]) -> None:
    """Write the step's job for `programs_batch_ports`."""
    write_step(work, programs_batch_ports(work, items))


def programs_batch_ports(work: Path, items: list[TestItem]) -> list[tuple[str, Ports]]:
    """Write every source and file of the step's runs under `TASK`, as the
    job checks them out, and return each run's ports: each source once, as
    the folder `programs/<k>/`, and the `n`th item's program `p`'s data
    files, `args` among them, and manifest under `<n>/<p>/`.
    """
    task = work / TASK
    stored: dict[tuple[str, str], str] = {}
    (task / "programs").mkdir(parents=True)
    runs = []
    for number, (run, programs, links) in enumerate(items, 1):
        given: dict[str, Any] = {}
        for name, spec in programs.items():
            written = (spec.language, spec.source)
            if written not in stored:
                path = f"programs/{len(stored)}"
                (task / path).mkdir()
                write_source(task / path, spec.source, spec.language)
                stored[written] = path
            folder = task / str(number) / name
            folder.mkdir(parents=True)
            inputs: dict[str, Any] = {
                "program": [Task(f"{stored[written]}/")],
                "language": spec.language,
            }
            for limit in ("memory_limit", "cpu_time_limit", "wall_time_limit"):
                if (value := getattr(spec, limit)) is not None:
                    inputs[limit] = value
            data = {"args": spec.args.encode()} | spec.data
            (folder / "data").mkdir()
            for file_name, content in data.items():
                (folder / "data" / file_name).write_bytes(content)
            inputs["data"] = {
                file_name: Task(f"{number}/{name}/data/{file_name}")
                for file_name in data
            }
            if spec.manifest is not None:
                (folder / "manifest.yaml").write_text(json.dumps(spec.manifest))
                inputs["manifest"] = Task(f"{number}/{name}/manifest.yaml")
            if spec.stops_others:
                inputs["stops_others"] = True
            given[name] = inputs
        ports: Ports = {"programs": given}
        if links:
            ports["links"] = links
        runs.append((run, ports))
    attach(work, runs)
    return runs


def facts_of(work: Path, outputs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """One item's facts files, every program's facts by name."""
    return {
        key.removesuffix(".facts"): json.loads((work / str(each["file"])).read_text())
        for key, each in outputs.items()
        if key.endswith(".facts")
    }


def game(contestant: str, judge: str = "guess", **limits: float | None) -> Programs:
    """The guessing game: `CONTESTANT` playing `contestant` against `JUDGE`
    playing `judge`, with the secret and `GUESSES`. `limits` gives either's
    time or memory limit as `contestant_time_limit` and the like; the judge's
    time limit is 2 s and the contestant's 1 s, so the contestant's wall clock
    runs out first, as `unicon/interactive@v3` asks."""
    return {
        "contestant": Spec(
            CONTESTANT,
            contestant,
            cpu_time_limit=limits.get("contestant_time_limit", 1.0),
            memory_limit=limits.get("contestant_memory_limit", 64),
        ),
        "judge": Spec(
            JUDGE,
            judge,
            cpu_time_limit=limits.get("judge_time_limit", 2.0),
            memory_limit=limits.get("judge_memory_limit", 64),
            data=SECRET,
            manifest=GUESSES,
        ),
    }


CONTESTANT = r"""
import os, sys, time

case = open("/data/args").read().split()[0]
if os.path.exists("/pipes/to_judge"):
    to_judge, from_judge = open("/pipes/to_judge", "w"), open("/pipes/from_judge")


def ask(guess):
    print(guess, file=to_judge, flush=True)
    return from_judge.readline().strip()


def search(spin=0.0):
    low, high = 1, 1000
    while True:
        guess = (low + high) // 2
        end = time.process_time() + spin
        while time.process_time() < end:
            pass
        answer = ask(guess)
        if answer == "higher":
            low = guess + 1
        elif answer == "lower":
            high = guess - 1
        else:
            return


if case == "guess":
    search()
elif case == "slow":
    search(spin=0.4)
elif case == "wrong":
    while True:
        ask(1)
elif case == "leave":
    pass
elif case == "fail":
    sys.exit(3)
elif case == "hang-up":
    from_judge.read(1)
elif case == "hang-up-fail":
    from_judge.read(1)
    sys.exit(3)
elif case == "crash":
    search()
    sys.exit(3)
elif case == "sleep":
    time.sleep(60)
elif case == "grow":
    blocks = []
    while True:
        blocks.append(b"x" * (8 * 1024 * 1024))
elif case == "unflushed":
    to_judge.write("500\n")
    from_judge.readline()
"""
"""The contestant, the case it plays the first word of its `args`, talking to
`JUDGE` through `/pipes/to_judge` and `/pipes/from_judge` when it has them:
`guess` finds the judge's number by halving; `slow` does too, too slowly;
`wrong` guesses 1 for ever; `leave` exits at once and `fail` exits 3 at
once; `hang-up` reads the judge's first byte and exits, and `hang-up-fail`
exits 3 then; `crash` guesses right and exits 3; `sleep` waits for nothing;
`grow` takes memory without end; `unflushed` writes its guess without
flushing it and waits for an answer that never comes."""

JUDGE = r'''
import os, signal, sys, time

case = open("/data/args").read().split()[0]
to_contestant = open("/pipes/to_contestant", "w")
from_contestant = open("/pipes/from_contestant")


def put(name, value):
    with open(os.path.join("/box/out", name), "w") as stream:
        stream.write(f"{value}\n")


def judge(verdict, message, **values):
    put("verdict", verdict)
    put("message", message)
    for name, value in values.items():
        put(name, value)


def tell(text):
    """Answer the contestant, which judges it on a closed pipe: it left."""
    try:
        print(text, file=to_contestant, flush=True)
    except BrokenPipeError:
        judge("wrong_answer", "the program left")
        os._exit(0)


if case == "guess":
    secret = int(open("/data/secret").read())
    for guesses in range(1, 21):
        line = from_contestant.readline()
        if not line.strip():
            judge("wrong_answer", "the program stopped guessing")
            break
        guess = int(line)
        if guess == secret:
            judge("accepted", "found", guesses=guesses)
            tell("correct")
            break
        tell("higher" if guess < secret else "lower")
    else:
        judge("wrong_answer", "too many guesses")
    os._exit(0)
elif case == "crash":
    sys.exit(3)
elif case == "grow":
    blocks = []
    while True:
        blocks.append(b"x" * (8 * 1024 * 1024))
elif case == "pipe":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    to_contestant.write("y" * (1 << 20))
    to_contestant.flush()
    judge("accepted", "it read it all", guesses=1)
elif case == "pipe-python":
    to_contestant.write("y" * (1 << 20))
    to_contestant.flush()
elif case in ("farewell", "farewell-native"):
    if case == "farewell-native":
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    secret = int(open("/data/secret").read())
    guesses = 1
    while (guess := int(from_contestant.readline())) != secret:
        print("higher" if guess < secret else "lower", file=to_contestant, flush=True)
        guesses += 1
    judge("accepted", "found", guesses=guesses)
    print("correct", file=to_contestant, flush=True)
    time.sleep(0.3)
    to_contestant.write("bye " * (1 << 18))
    to_contestant.flush()
elif case == "judge-pipe":
    judge("wrong_answer", "no")
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    to_contestant.write("y" * (1 << 20))
    to_contestant.flush()
elif case == "judge-wait":
    judge("wrong_answer", "no")
    time.sleep(60)
elif case == "accept-now":
    judge("accepted", "yes", guesses=1)
elif case == "accept-wait":
    judge("accepted", "yes", guesses=1)
    time.sleep(60)
elif case == "no-verdict":
    put("message", "forgot")
elif case == "bad-number":
    judge("accepted", "counted", guesses=0)
elif case == "word":
    from_contestant.readline()
    judge("time_limit", "too slow")
'''
"""The judge, the case it plays the first word of its `args`, talking to
the contestant through `/pipes/to_contestant` and `/pipes/from_contestant`:
`guess` holds the number in its `secret` data file and answers each guess
`higher`, `lower` or `correct`, reporting how many it took, and a wrong answer
after 20 or when the contestant stops; `pipe` writes 1 MB with
`SIGPIPE` as a native program has it, and judges `accepted` if it lives;
`pipe-python` does the same as Python has it, so the write raises and it
exits 1, with no verdict; `farewell` plays `guess`, then after its
`accepted` writes 1 MB of goodbye to the contestant that has gone, and raises,
and `farewell-native` dies of `SIGPIPE` doing so; `judge-pipe` does as
`pipe` after a `wrong_answer`; `crash` exits 3; `grow` takes memory without
end; `judge-wait` writes a `wrong_answer` and waits; `accept-now` judges
`accepted` and exits; `accept-wait` judges `accepted` and waits;
`no-verdict` and `bad-number` write values that do not hold; `word` reads
a line and gives `time_limit`, a verdict it does not list."""

PROGRAMS_PROGRAM = r'''
import errno, json, os, sys, time

case, *words = open("/data/args").read().split()


def note(text):
    """Say what this program saw, as its message."""
    with open("/box/out/message", "w") as stream:
        stream.write(text)


def attempt(action):
    try:
        action()
        return "done"
    except OSError as error:
        return errno.errorcode[error.errno]


def pipes(way, mode="r"):
    """This program's pipes one way, `to` or `from`, opened."""
    names = sorted(os.listdir("/pipes"))
    return [open(f"/pipes/{name}", mode) for name in names if name.startswith(way)]


def send(text):
    """Write a line to each pipe out, or print it when there is none."""
    for stream in pipes("to_", "w") or [sys.stdout]:
        print(text, file=stream, flush=True)


def receive():
    """A line from the first pipe in, or nothing when there is none."""
    found = pipes("from_")
    return found[0].readline().strip() if found else ""


if case == "say":
    send(words[0])
elif case == "add":
    send(f"{receive()} {words[0]}")
elif case == "end":
    note(receive())
elif case == "ring":
    send(words[0])
    note(receive())
elif case == "hub":
    to_y, to_z = open("/pipes/to_y", "w"), open("/pipes/to_z", "w")
    print("a", file=to_z, flush=True)
    print("b", file=to_y, flush=True)
    got = [open(f"/pipes/from_{name}").readline().strip() for name in "zy"]
    note(f"{sorted(os.listdir('.'))} {sorted(os.listdir('/pipes'))} {got}")
elif case == "late":
    time.sleep(float(words[0]))
    got = [stream.read() for stream in pipes("from_")]
    sent = [
        attempt(lambda: print("x", file=stream, flush=True))
        for stream in pipes("to_", "w")
    ]
    note(f"{got} {sent}")
elif case == "fds":
    held = [number for number in map(int, os.listdir("/proc/self/fd")) if number > 2]
    kinds = []
    for number in sorted(held):
        try:
            kinds.append(os.readlink(f"/proc/self/fd/{number}")[:5])
        except FileNotFoundError:
            pass
    note(json.dumps(kinds))
elif case == "stdin":
    import stat
    note(f"{sys.stdin.read()!r} {stat.S_ISCHR(os.fstat(0).st_mode)}")
elif case == "fill":
    with open("/tmp/fill", "wb") as stream:
        for _ in range(int(words[0])):
            stream.write(b"x" * (1024 * 1024))
            stream.flush()
    send("full")
    time.sleep(60)
elif case == "free":
    receive()
    found = os.statvfs("/tmp")
    free = found.f_bavail * found.f_frsize // (1024 * 1024)
    with open("/tmp/mine", "wb") as stream:
        for _ in range(int(words[0])):
            stream.write(b"x" * (1024 * 1024))
    note(f"free {free} wrote {words[0]}")
elif case == "hold":
    kept = bytearray(int(words[0]) * 1024 * 1024)
    for start in range(0, len(kept), 4096):
        kept[start] = 1
    send("held")
    time.sleep(60)
elif case == "small":
    receive()
    note("small")
elif case == "grow":
    if words:
        receive()
    blocks = []
    while True:
        blocks.append(b"x" * (8 * 1024 * 1024))
elif case == "sleep":
    time.sleep(60)
elif case == "spin":
    while True:
        pass
elif case == "flood":
    line = "y" * 1023 + "\n"
    while True:
        sys.stdout.write(line)
elif case == "leave":
    pass
elif case == "secret":
    send("ready")
    time.sleep(60)
elif case == "pry":
    (given,) = pipes("from_")
    given.readline()
    other = words[0]
    found = [
        attempt(lambda: open(f"/var/local/lib/isolate/{other}/box/run/secret").close()),
        attempt(lambda: open(f"/proc/self/fd/{given.fileno()}", "w").close()),
        attempt(lambda: open("/proc/self/fd/1").close()),
    ]
    pids = sorted(int(entry) for entry in os.listdir("/proc") if entry.isdigit())
    others = [pid for pid in pids if pid != os.getpid()]
    tried = []
    for pid in others:
        tried.append(attempt(lambda: open(f"/proc/{pid}/root/data/secret").close()))
        tried.append(attempt(lambda: os.listdir(f"/proc/{pid}/fd")))
    note(json.dumps({"found": found, "seen": len(others), "tried": sorted(set(tried))}))
elif case == "streams":
    found = [
        attempt(lambda: os.fchmod(1, 0o640)),
        attempt(lambda: open("/proc/self/fd/1").close()),
    ]
    note(json.dumps(found))
elif case == "pipe-ways":
    import ctypes
    import fcntl
    import platform

    def shrink(end):
        # The kernel reads only the low 32 bits of the command.
        libc = ctypes.CDLL(None, use_errno=True)
        number = {"x86_64": 72, "aarch64": 25}[platform.machine()]
        command = ctypes.c_ulong(fcntl.F_SETPIPE_SZ | 1 << 32)
        if libc.syscall(number, end.fileno(), command, 4096) < 0:
            raise OSError(ctypes.get_errno(), "")

    writing, reading = open("/pipes/to_b", "wb", 0), open("/pipes/from_b", "rb", 0)
    writing.write(b"x")
    found = {
        "to": [
            attempt(lambda: open("/pipes/to_b", "rb").close()),
            attempt(lambda: os.chmod("/pipes/to_b", 0)),
            attempt(lambda: os.chown("/pipes/to_b", -1, os.getgid())),
            attempt(lambda: fcntl.fcntl(writing, fcntl.F_SETPIPE_SZ, 4096)),
            attempt(lambda: shrink(writing)),
        ],
        "from": [
            attempt(lambda: open("/pipes/from_b", "wb").close()),
            attempt(lambda: os.chmod("/pipes/from_b", 0)),
            attempt(lambda: os.chown("/pipes/from_b", -1, os.getgid())),
            attempt(lambda: fcntl.fcntl(reading, fcntl.F_SETPIPE_SZ, 4096)),
            attempt(lambda: shrink(reading)),
        ],
    }
    note(json.dumps(found))
elif case == "swap-outbox":
    os.rename("/box/out", "/box/out-gone")
    os.symlink(words[0], "/box/out")
elif case == "link-outbox":
    note("linked")
    os.symlink("/etc/hostname", "/box/out/label")
elif case == "leave-out":
    with open("/box/out/big", "wb") as stream:
        stream.write(b"x" * (int(words[0]) * 1024 * 1024))
elif case == "leave-files":
    for number in range(int(words[0])):
        open(f"/box/out/f{number}", "w").close()
elif case == "keep":
    send(words[0])
    with open("/box/out/kept.txt", "w") as stream:
        stream.write("kept")
elif case == "leave-tmp":
    open("/tmp/left", "w").write("left")
    note("left")
elif case == "find-tmp":
    note(f"{sorted(os.listdir('/tmp'))} {sorted(os.listdir('.'))}")
elif case == "fill-at":
    folder = words[0]
    with open(os.path.join(folder, "fill"), "wb") as stream:
        while True:
            stream.write(b"x" * (1024 * 1024))
            stream.flush()
elif case == "many-at":
    folder = words[0]
    try:
        for made in range(200000):
            open(os.path.join(folder, str(made)), "w").close()
    except OSError:
        pass
elif case == "nest":
    try:
        while True:
            os.mkdir("d")
            os.chdir("d")
    except OSError:
        pass
elif case == "fork-bomb":
    made = 0
    try:
        while True:
            pid = os.fork()
            if pid == 0:
                time.sleep(60)
                os._exit(0)
            made += 1
    except OSError:
        note(f"stopped {made < 128}")
elif case == "dev":
    blocked = []
    for path in words:
        blocked.append(attempt(lambda: open(path).close()))
    note(json.dumps({"dev": sorted(os.listdir("/dev")), "blocked": blocked}))
elif case == "etc":
    note(json.dumps(sorted(os.listdir("/etc")) if os.path.isdir("/etc") else []))
elif case == "net":
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(2)
    note(attempt(lambda: sock.connect(("8.8.8.8", 53))))
elif case == "keyring":
    import ctypes
    import platform

    libc = ctypes.CDLL(None, use_errno=True)
    keyring = {"x86_64": (248, 249, 250), "aarch64": (217, 218, 219)}
    add_key, request_key, keyctl = keyring[platform.machine()]
    found = {}
    for name, made in (
        ("add_key", libc.syscall(add_key, b"user", b"leak", b"secret", 6, -3)),
        ("request_key", libc.syscall(request_key, b"user", b"leak", None, 0)),
        ("keyctl", libc.syscall(keyctl, 0, -3, 0)),
    ):
        found[name] = "made" if made >= 0 else errno.errorcode[ctypes.get_errno()]
    note(json.dumps(found))
elif case == "notify":
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    found = {}
    for name, args in (
        ("inotify_init", ()),
        ("inotify_init1", (0,)),
        ("fanotify_init", (0x200, 0)),
    ):
        made = getattr(libc, name)(*args)
        found[name] = "made" if made >= 0 else errno.errorcode[ctypes.get_errno()]
    note(json.dumps(found))
elif case == "filter":
    import ctypes
    import platform

    libc = ctypes.CDLL(None, use_errno=True)

    def said(result):
        return "done" if result >= 0 else errno.errorcode[ctypes.get_errno()]

    class Rule(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte),
            ("k", ctypes.c_uint),
        ]

    class Filter(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("rules", ctypes.POINTER(Rule))]

    # PR_SET_NO_NEW_PRIVS is 38, PR_SET_SECCOMP 22, SECCOMP_MODE_FILTER 2,
    # and the one rule returns SECCOMP_RET_ALLOW for every call.
    found = {"clear no_new_privs": said(libc.prctl(38, 0, 0, 0, 0))}
    allow = (Rule * 1)(Rule(0x06, 0, 0, 0x7FFF0000))
    found["allow all"] = said(libc.prctl(22, 2, ctypes.byref(Filter(1, allow)), 0, 0))
    add_key = {"x86_64": 248, "aarch64": 217}[platform.machine()]
    found["add_key"] = said(libc.syscall(add_key, b"user", b"leak", b"secret", 6, -3))
    found["inotify_init1"] = said(libc.inotify_init1(0))
    with open("/proc/self/status") as stream:
        status = dict(line.split(":", 1) for line in stream)
    for name in ("NoNewPrivs", "Seccomp", "Seccomp_filters", "CapPrm", "CapEff"):
        found[name] = status[name].strip()
    note(json.dumps(found))
'''
"""The general test program, the case it plays the first word of its data file
`args` and the rest its words. A program sends a line to each of its pipes
out, or prints it when it has none, and reads a line from its first pipe
in. `say` sends a word; `add` reads a line and sends it with a word added;
`end` notes the line it reads; `ring` sends a word and notes the line that
comes back; `hub` writes to `to_z` and `to_y`, reads `from_z` and
`from_y`, and notes them with its folders; `late` waits that many seconds,
then reads each pipe in, writes a line to each pipe out and notes what it
read and the errno of each write; `fds` notes the kind of each file it
holds open beyond its standard three; `stdin` notes what its standard input
holds and whether it is a device; `fill` writes megabytes into `/tmp`, says
so and waits; `free` reads a line, then notes the room its own
`/tmp` has and writes megabytes there; `hold` holds megabytes and waits;
`small` reads a line and notes it; `grow`, after reading a line if it has a
word, `sleep`, `spin`, `flood` and `leave` take memory, time or output, or
leave; `secret` says it is ready and waits; `pry` reads a line, then tries
another box's files, its pipe and its standard output the wrong way, and
each process it can see, its root and its open files, noting the errno of
each and how many it saw; `pipe-ways` tries its pipes the wrong way and
changing one's mode; `link-outbox` leaves a link in its outbox; `streams`
tries to change the mode of its standard output and to reopen it the
wrong way, noting each errno; `swap-outbox`
puts a link to its word where its outbox was; `keep` prints a word and
leaves a file in its outbox; `leave-out` leaves megabytes in its outbox;
`leave-files` leaves that many files in its outbox; `leave-tmp` and `find-tmp`
leave a file in `/tmp` and look for one; `fill-at` and `many-at` fill
a folder with bytes or files until they cannot; `nest` nests folders until
it cannot; `fork-bomb` forks until it cannot and notes whether it stopped
under 128; `dev` lists `/dev` and tries to open each path given; `etc`
lists `/etc`; `net` tries to connect out; `keyring` tries to add, find and
use a key of its box user's keyrings; `notify` tries to make an inotify and
a fanotify instance; `filter` tries to clear `no_new_privs` and to load a
filter allowing every call, then to add a key and make an inotify instance,
and notes its standing."""
