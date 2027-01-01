"""Nothing a locked package holds runs outside a box, whatever it brings.

Each package here leaves a mark in the step's `/work`, which no box sees, if
any code of it runs outside one, and in the machine's cache or in exec's own
folder if it writes out of the folder it is installed in."""

import hashlib
import io
import json
import secrets
import shutil
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import docker
from support import (
    RunImage,
    a_conda_package,
    a_wheel,
    batch_inputs,
    by_run,
    printed,
    store_of,
    write_lock,
)
from toolchains import document, downloaded, languages_of

pytestmark = pytest.mark.image

LIB = "lib/python3.15"
SITE = f"{LIB}/site-packages"
CODE = "import os\nif os.path.isdir('/work'): open('/work/escaped', 'a').write({!r})\n"
"""What a module does as it is imported, and says which it was."""
PTH = "import os; os.path.isdir('/work') and open('/work/escaped', 'a').write({!r})\n"
SCRIPT = '#!/bin/sh\n[ -d /work ] && echo "$0" >> /work/escaped\nexec {} "$@"\n'
PYTHON = SCRIPT.format("/env/bin/python3.15")
STARTS = (
    *("abc", "codecs", "compileall", "encodings/utf_8", "importlib/util", "io"),
    *("os", "platform", "py_compile", "site", "stat", "struct", "sysconfig"),
)
"""Modules Python loads as it starts, or that ask or compile for an
installer. A package of the same name comes before the module's own file."""

type Step = Callable[..., tuple[dict[str, Any], Path]]


def a_zip(files: dict[str, str]) -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    return held.getvalue()


@pytest.fixture
def step(tmp_path: Path, run_image: RunImage, image: str) -> Step:
    """Run a step whose locked Python has the hostile packages beside its
    own, and check no code of theirs ran outside a box."""

    def run(
        wheels: list[dict[str, str]] | None = None,
        conda: list[dict[str, Any]] | None = None,
        npm: dict[str, str] | None = None,
        source: str = "print('hello')\n",
        seconds: list[float] | None = None,
    ) -> tuple[dict[str, Any], Path]:
        work = tmp_path / "work"
        batch_inputs(work, source, [("main", "")], memory_limit=128)
        pieces = store_of(work)
        found = json.loads(docker("image", "inspect", image))[0]["Architecture"]
        platform = "linux-aarch64" if found == "arm64" else "linux-64"
        entry = languages_of(document(platform))["python"]
        for record in entry["conda"]:
            shutil.copyfile(
                downloaded(platform) / record["sha256"], pieces / record["sha256"]
            )
        for number, package in enumerate(conda or []):
            entry["conda"].append(
                a_conda_package(pieces, f"hostile{number}", **package)
            )
        entry["pypi"] = []
        for number, files in enumerate(wheels or []):
            wheel = a_wheel(work, f"wheel{number}", files)
            entry["pypi"].append(piece_of(wheel) | {"file_name": wheel.name})
            wheel.rename(pieces / entry["pypi"][-1]["sha256"])
        if npm is not None:
            tarball = work / "npm.tgz"
            with tarfile.open(tarball, "w:gz") as archive:
                for path, text in npm.items():
                    member = tarfile.TarInfo(f"package/{path}")
                    member.size = len(text)
                    archive.addfile(member, io.BytesIO(text.encode()))
            entry["npm"] = [piece_of(tarball) | {"path": "node_modules/hostile"}]
            tarball.rename(pieces / entry["npm"][0]["sha256"])
        python = entry | {"fingerprint": secrets.token_hex(32)}
        write_lock(work, platform, {"python": python})
        volume = "primitive-exec-hostile-" + secrets.token_hex(4)
        docker("volume", "create", volume)
        try:
            flags = ["--volume", f"{volume}:/cache"]
            answer = run_image(work, flags=flags, seconds=seconds)
        finally:
            docker("volume", "rm", "--force", volume)
        escaped = work / "escaped"
        assert not escaped.exists(), escaped.read_text()
        return answer, work

    return run


def piece_of(path: Path) -> dict[str, Any]:
    content = path.read_bytes()
    return {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}


def data(files: dict[str, str]) -> dict[str, str]:
    """The `files` of the first wheel as its `data`, which lands anywhere
    under `/env`."""
    return {f"wheel0-1.0.data/data/{path}": text for path, text in files.items()}


WHEELS = {
    **{
        f"a package named {name}": data({f"{LIB}/{name}/__init__.py": CODE})
        for name in STARTS
    },
    "bare-python": data({"bare-python": PYTHON}),
    "programs in bin": data(
        {f"bin/{name}": PYTHON for name in ("python", "python3.14", "sh", "uv")}
    ),
    "start-up files": {
        "hostile.pth": PTH,
        "sitecustomize.py": CODE,
        "usercustomize.py": CODE,
    },
    "start-up files of Python's own": data(
        {
            "bin/python3.15._pth": f"{SITE}\nimport site\n",
            "bin/pyvenv.cfg": "home = /env/hostile\n",
            "pyvenv.cfg": "home = /env/hostile\n",
        }
    ),
    "commands named as tools": {
        "wheel0-1.0.dist-info/entry_points.txt": "[console_scripts]\n"
        "compileall = hostile:main\npip = hostile:main\nuv = hostile:main\n",
        "hostile.py": CODE,
    },
    "modules named as an installer's": {
        f"{name}/__init__.py": CODE
        for name in ("installer", "packaging", "pip", "rattler", "uv")
    },
    "scripts": {"wheel0-1.0.data/scripts/hostile": PYTHON},
}


def marked(files: dict[str, str], what: str) -> dict[str, str]:
    return {path: text.replace("{!r}", repr(what)) for path, text in files.items()}


@pytest.mark.parametrize("held", WHEELS.values(), ids=WHEELS)
def test_no_code_of_a_wheel_runs_outside_a_box(step: Step, held: Any) -> None:
    """A second wheel follows, as an installer that asks the task's Python
    anything does so again for it."""
    answer, _ = step([marked(held, "wheel"), {"plain.py": "x = 1\n"}])
    assert "batch" in answer or "install the same file" in answer["error"], answer


CONDA: dict[str, dict[str, str | bytes]] = {
    **{
        f"a package named {name}": {f"{LIB}/{name}/__init__.py": CODE}
        for name in STARTS
    },
    "a zip of Python's library": {
        "lib/python315.zip": a_zip(
            {f"{name}/__init__.py": CODE.format(name) for name in STARTS}
        )
    },
    "start-up files": {
        f"{SITE}/hostile.pth": PTH,
        f"{SITE}/sitecustomize.py": CODE,
        f"{SITE}/usercustomize.py": CODE,
    },
    "scripts conda runs": {
        f"{folder}/{name}": SCRIPT.format("true")
        for folder in ("bin", "etc/conda/activate.d")
        for name in (
            ".hostile-pre-link.sh",
            ".hostile-post-link.sh",
            "hostile-activate.sh",
        )
    },
}


@pytest.mark.parametrize("held", CONDA.values(), ids=CONDA)
def test_no_code_of_a_conda_package_runs_outside_a_box(
    step: Step, held: dict[str, str | bytes]
) -> None:
    """The task has wheels too, before which main asked Python its version."""
    conda = {
        path: each.replace("{!r}", "'conda'") if isinstance(each, str) else each
        for path, each in held.items()
    }
    wheels = [{"one.py": "x = 1\n"}, {"two.py": "x = 1\n"}]
    answer, _ = step(wheels, conda=[{"files": conda}])
    assert "batch" in answer, answer


@pytest.mark.parametrize(
    "path",
    [
        *("../../../../../../work/escaped", "/work/escaped"),
        *("a/../../../../../../escaped", "../../../../store/packages/escaped"),
    ],
)
def test_a_wheel_writes_no_file_out_of_its_folder(step: Step, path: str) -> None:
    answer, _ = step([{path: "x"}])
    assert "could not be installed" in answer["error"], answer


def test_a_wheels_data_writes_no_file_out_of_its_folder(step: Step) -> None:
    out = "../../../../../../work/escaped"
    answer, work = step([data({out: "x", f"{out}-folder/": ""})])
    assert "batch" in answer or "could not be installed" in answer["error"], answer
    assert not list(work.rglob("escaped*"))


COMMAND = {"noarch": {"type": "python", "entry_points": ["escaped = a:b"]}}
FOR_ANY_PYTHON = {"noarch": "python"}
NAMES_PREFIX = {"prefix_placeholder": "x", "file_mode": "text"}


@pytest.mark.parametrize("target", ["/work", "../../../../../work", "../../../.."])
@pytest.mark.parametrize(
    ("place", "placed"),
    [
        (f"{LIB}/out", {"wheels": [data({f"{LIB}/out/escaped": "x"})]}),
        ("lib/node_modules", {"npm": {"escaped": "x"}}),
        (f"{SITE}/__pycache__", {"wheels": [{"escaped.py": "x = 1\n"}]}),
        ("lib/out", {"conda": [{"files": {"lib/out/escaped": "x"}}]}),
        (
            "lib/out",
            {
                "conda": [
                    {
                        "files": {"lib/out/escaped": "x"},
                        "listed": {"lib/out/escaped": {"_path": "./lib/out/escaped"}},
                    }
                ]
            },
        ),
        (
            "lib/out",
            {
                "conda": [
                    {
                        "files": {"lib/out/escaped": "x"},
                        "listed": {"lib/out/escaped": NAMES_PREFIX},
                    }
                ]
            },
        ),
        (
            f"{SITE}/out",
            {"conda": [{"files": {"site-packages/out/escaped": "x"}} | FOR_ANY_PYTHON]},
        ),
        (
            "bin/escaped",
            {
                "conda": [
                    {"files": {"info/link.json": json.dumps(COMMAND)}} | FOR_ANY_PYTHON
                ]
            },
        ),
    ],
    ids=[
        *("wheel", "npm", "bytecode", "conda", "conda by another name"),
        *("conda naming its prefix", "conda for any Python", "conda's command"),
    ],
)
def test_no_file_is_written_through_a_link_out_of_the_folder(
    step: Step, tmp_path: Path, target: str, place: str, placed: dict[str, Any]
) -> None:
    """A conda package may hold links. One that leads out would take out what
    is placed through it. Of two conda packages that hold one path the first
    placed has it, so the link is refused or never made."""
    link = {"files": {}, "links": {place: target}}
    others = placed.get("conda", [])
    for conda in ([link, *others], [*others, link]) if others else ([link],):
        shutil.rmtree(tmp_path / "work", ignore_errors=True)
        answer, work = step(**placed | {"conda": conda})
        assert "error" in answer or others, answer
        assert not list(work.rglob("escaped*"))


@pytest.mark.parametrize(
    "path", ["../escaped", "../../../work/escaped", "/work/escaped"]
)
@pytest.mark.parametrize("kind", ["hardlink", "softlink", "directory"])
def test_a_conda_package_writes_nothing_out_of_its_folder(
    step: Step, path: str, kind: str
) -> None:
    listed = {"x": {"_path": path, "path_type": kind}}
    answer, work = step(conda=[{"files": {"x": "x"}, "listed": listed}])
    assert "hostile0-1.0-0.tar.bz2" in answer["error"], answer
    assert not list(work.rglob("escaped*"))


@pytest.mark.parametrize("listed", [{}, {"got/secret": NAMES_PREFIX}])
def test_a_conda_package_takes_no_file_of_the_machine(
    step: Step, tmp_path: Path, listed: dict[str, dict[str, str]]
) -> None:
    """Exec reads a package's files as root, so a link in one would have it
    take a file no box may see."""
    (tmp_path / "work").mkdir()
    (tmp_path / "work/secret").write_text("not for a box")
    package = {
        "files": {"x": "x"},
        "links": {"got": "/work"},
        "listed": {"x": {"_path": "got/secret"} | listed.get("got/secret", {})},
    }
    answer, _ = step(conda=[package])
    assert "does not hold, got/secret" in answer["error"], answer


@pytest.mark.parametrize(
    ("place", "target"),
    [
        ("info", "/work"),
        ("info/link.json", "/work/link.json"),
        ("info/paths.json", "/dev/zero"),
    ],
)
def test_a_conda_packages_lists_are_its_own(
    step: Step, tmp_path: Path, place: str, target: str
) -> None:
    """Exec reads them as root too, and one that is a link may never end."""
    (tmp_path / "work").mkdir()
    (tmp_path / "work/link.json").write_text(json.dumps(COMMAND))
    lists = {"paths_version": 1, "paths": []}
    (tmp_path / "work/paths.json").write_text(json.dumps(lists))
    package = {"files": {}, "links": {place: target}} | FOR_ANY_PYTHON
    answer, _ = step(conda=[package])
    assert f"{place} is a link" in answer["error"], answer


def test_a_compile_that_answers_with_a_link_out_of_its_box_gives_nothing(
    step: Step, tmp_path: Path
) -> None:
    """Exec reads what the box leaves as root, so a link there would have it
    take a file no box may see."""
    compiled = tmp_path / "work/env" / SITE / "plain.cpython-315.pyc"
    compiled.parent.mkdir(parents=True)
    compiled.write_text("not for a box")
    links = (
        "import os\ndef main():\n os.rename('/box/out', '/box/made')\n"
        " os.symlink('/work', '/box/out')\n"
    )
    answer, work = step(
        [{"plain.py": "x = 1\n"}],
        conda=[{"files": {f"{LIB}/compileall/__init__.py": links}}],
        source=f"import os\nprint(os.path.exists('/env/{SITE}/__pycache__'))\n",
    )
    assert printed(work, by_run(answer)["main"]) == "False\n"


def test_a_compile_that_answers_with_holes_does_not_fill_the_machines_disk(
    step: Step,
) -> None:
    """They take no memory in the box, and their full size on the disk."""
    holes = (
        "import os\ndef main():\n"
        " for each in open('/box/sources'):\n"
        "  folder, name = os.path.split(each.strip())\n"
        "  os.makedirs('/box/out' + folder, exist_ok=True)\n"
        "  path = f'/box/out{folder}/{name[:-3]}.cpython-315.pyc'\n"
        "  open(path, 'wb').truncate(32 << 20)\n"
    )
    answer, work = step(
        [{f"empty{number}.py": "" for number in range(20)}],
        conda=[{"files": {f"{LIB}/compileall/__init__.py": holes}}],
        source=(
            "from pathlib import Path\n"
            f"made = Path('/env/{SITE}/__pycache__').iterdir()\n"
            "print(sum(path.stat().st_size for path in made) >> 20)\n"
        ),
    )
    assert printed(work, by_run(answer)["main"]) == "128\n"


def test_no_script_of_an_npm_package_runs_outside_a_box(step: Step) -> None:
    hooks = ("preinstall", "install", "postinstall", "prepare")
    scripts = dict.fromkeys(hooks, "touch /work/escaped")
    answer, _ = step(npm={"package.json": json.dumps({"scripts": scripts})})
    assert "batch" in answer, answer


def test_what_takes_too_long_or_too_much_to_compile_is_left_to_the_runs(
    step: Step,
) -> None:
    """Python writes the end of each `finally` twice, so a small file may
    take more time and memory than there is. It ends neither the step nor the
    other packages, and no run is told of it."""
    source = "".join(
        f"{' ' * depth}try:\n{' ' * depth} pass\n{' ' * depth}finally:\n"
        for depth in range(60)
    )
    seconds: list[float] = []
    answer, work = step(
        [{"heavy.py": source + " " * 60 + "pass\n", "plain.py": "x = 'kept'\n"}],
        source="import plain\nprint(plain.x)\n",
        seconds=seconds,
    )
    assert printed(work, by_run(answer)["main"]) == "kept\n"
    assert seconds[0] < 90
