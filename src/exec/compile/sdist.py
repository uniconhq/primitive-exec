"""Building a locked Python package that has no wheel, from its source,
on this machine: in the compile box, with no network, against the
toolchain being assembled, bound read-only at `/env`, and only the locked
build wheels to build with. The wheel it makes is kept in the store, so
each machine builds a package once.
"""

import email.parser
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from exec.box import (
    BOX_FOLDERS,
    Limits,
    box_command,
    check_isolate,
    fresh_box,
    read_meta,
)
from exec.compile import cache
from exec.compile.build import COMPILE_BOX, drain
from exec.compile.environment import (
    DIGEST,
    UV,
    WHEEL_NAME,
    BuildError,
    Lock,
    fetch,
    holds,
    stored_wheels,
)
from exec.compile.recipes import PROCESSES, sdist_memory_kb
from exec.shared import RUN_PATH, PrimitiveError, source_builds

SDIST_NAME = re.compile(r"^[A-Za-z0-9_.+!-]+\.(?:tar\.gz|zip)$")
BUILD_BOX_KB = 512 * 1024
"""The build box's tmpfs: the source unpacked, its build tools and the wheel."""
BUILT_LIMIT = 256 * 1024 * 1024


def built_wheels(fetched: Path, lock: Lock, folder: Path, tools: str) -> list[Path]:
    """The wheel of each of the lock's sources, built for this machine,
    taken from the store, `wheels/<key>/<file name>`, or built now."""
    if not lock.sdists:
        return []
    store = cache.CACHE / "store" / "wheels"
    against = sorted(each["sha256"] for each in lock.conda)
    tooling = stored_wheels(fetched, lock.pieces, lock.build)
    build_shas = sorted(each["sha256"] for each in lock.build)
    store.mkdir(parents=True, exist_ok=True)
    wheels = []
    for sdist in lock.sdists:
        digest, name = sdist["sha256"], sdist["file_name"]
        if not DIGEST.fullmatch(digest) or not SDIST_NAME.fullmatch(name):
            raise PrimitiveError("the environment names an unsafe source piece")
        # The wheel depends on the source, what builds it and the toolchain
        # it is built against.
        key = hashlib.sha256(
            json.dumps([tools, digest, build_shas, against]).encode()
        ).hexdigest()
        entry = store / key
        found = sorted(entry.glob("*.whl")) if entry.is_dir() else []
        if len(found) != 1:
            piece = fetch(lock.pieces[digest], fetched / digest)
            if not holds(piece, sdist["size"], digest):
                raise PrimitiveError(
                    "an environment piece does not match its SHA-256 and size"
                )
            source = piece.with_name(name)
            piece.rename(source)
            built = build_wheel(source, tooling, folder, sdist, sdist_memory_kb(lock))
            found = [keep(built, entry)]
        wheels.append(found[0])
    return wheels


def build_wheel(
    source: Path,
    tooling: list[Path],
    folder: Path,
    sdist: dict[str, Any],
    memory_kb: int,
) -> Path:
    """Build the wheel of `source` in the compile box, with `memory_kb`,
    by its build backend
    (`HOOKS`) run by the Python at `/env`, from the locked build wheels
    alone, installed for it first, and return it, in a folder of its own
    beside `source`. uv cannot run in a box, whose filter refuses the file
    locks it takes."""
    # The folder is made private; the box's user reads it at `/env`.
    folder.chmod(0o755)
    with fresh_box(COMPILE_BOX, BUILD_BOX_KB) as box:
        for name in (*BOX_FOLDERS, "out"):
            (box / name).mkdir()
            (box / name).chmod(0o1777)
        given = box / "in"
        given.mkdir()
        shutil.copyfile(source, given / source.name)
        (given / "hooks.py").write_text(HOOKS)
        install_tools(tooling, box / "tools", folder)
        command = ["/env/bin/python3", "-I", "/box/in/hooks.py"]
        command += [f"/box/in/{source.name}", "/box/out"]
        env = {"PATH": RUN_PATH, "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
        # The declared time holds for CPU and wall clock alike.
        seconds = source_builds()["time_ms"] / 1000
        limits = Limits(seconds, seconds, memory_kb, PROCESSES)
        options = [
            f"--dir=env={folder}",
            "--chdir=/tmp",
            f"--fsize={BUILT_LIMIT // 1024}",
            "--stderr-to-stdout",
        ]
        work = Path(tempfile.mkdtemp(prefix="sdist-", dir=source.parent))
        meta, errors = work / "meta", work / "errors"
        isolate = box_command(COMPILE_BOX, meta, limits, env, options, command)
        with errors.open("wb") as stderr:
            keeper = subprocess.Popen(
                isolate, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr
            )
        with keeper:
            assert keeper.stdout is not None
            kept, _ = drain(keeper.stdout.fileno())
            keeper.stdout.close()
            code = keeper.wait()
        found = read_meta(meta)
        check_isolate(code, found, errors, "the package build")
        log = kept.decode("utf-8", errors="replace")
        made = list((box / "out").iterdir())
        if found.get("status") or code != 0 or len(made) != 1:
            raise BuildError(
                f"the package {sdist['name']} {sdist['version']} did not build "
                f"on this machine:\n{log}{found.get('message', '')}"
            )
        wheel = made[0]
        if (
            wheel.is_symlink()
            or not wheel.is_file()
            or not WHEEL_NAME.fullmatch(wheel.name)
        ):
            raise BuildError(
                f"the package {sdist['name']} {sdist['version']} built no wheel"
            )
        shutil.copyfile(wheel, work / wheel.name)
        return work / wheel.name


def install_tools(tooling: list[Path], target: Path, folder: Path) -> None:
    """Install the build wheels into `target` with uv, for the toolchain's
    Python, offline; installing a wheel runs none of its code."""
    command = [str(UV), "pip", "install", "--offline", "--no-index", "--no-deps"]
    command += ["--no-config", "--no-progress", "--no-cache", "--link-mode", "copy"]
    command += ["--python", str(folder / "bin" / "python3"), "--target", str(target)]
    done = subprocess.run(
        [*command, *map(str, tooling)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        check=False,
    )
    if done.returncode != 0:
        raise PrimitiveError(
            f"the locked build wheels could not be installed: {done.stderr[-500:]}"
        )


def check_needs(prefix: Path, lock: Lock) -> None:
    """Fail the build when a built source needs a package the lock lacks,
    since what a source said it needs was read from its `PKG-INFO`, which
    may not say it all. Each installed package's `METADATA` is read as a
    file here, never by the toolchain's Python, which would run any `.pth`
    file a locked wheel installed."""
    installed = {}
    for dist in prefix.glob("lib/python*/site-packages/*.dist-info"):
        text = (dist / "METADATA").read_text(encoding="utf-8", errors="replace")
        metadata = email.parser.HeaderParser().parsestr(text)
        installed[canonicalize_name(metadata["Name"])] = metadata
    built = {canonicalize_name(each["name"]) for each in lock.sdists}
    environment = markers(lock)
    lacking = []
    for name in sorted(built & set(installed)):
        package = installed[name]["Name"]
        for line in installed[name].get_all("Requires-Dist", []):
            need = Requirement(line)
            if need.marker is not None and not need.marker.evaluate(environment):
                continue
            found = installed.get(canonicalize_name(need.name))
            said = f"The package `{package}` requires `{line}`, but "
            if found is None:
                lacking.append(said + "it's not installed")
            elif not need.specifier.contains(found["Version"], prereleases=True):
                lacking.append(said + f"`{found['Version']}` is installed")
    if lacking:
        raise BuildError(
            "a package built from its source needs one the lock does not hold:\n"
            + "\n".join(lacking)
        )


def markers(lock: Lock) -> dict[str, str]:
    """The environment markers of the lock's Python on this machine."""
    version = next(
        each["record"]["version"]
        for each in lock.conda
        if each["record"].get("name") == "python"
    )
    kernel = os.uname()
    return {
        "implementation_name": "cpython",
        "implementation_version": version,
        "os_name": "posix",
        "platform_machine": MACHINES[lock.platform],
        "platform_python_implementation": "CPython",
        "platform_release": kernel.release,
        "platform_system": "Linux",
        "platform_version": kernel.version,
        "python_full_version": version,
        "python_version": ".".join(version.split(".")[:2]),
        "sys_platform": "linux",
    }


MACHINES = {"linux-64": "x86_64", "linux-aarch64": "aarch64"}
"""`platform_machine` on each platform a lock is for."""


HOOKS = """import importlib, os, sys, tarfile, tomllib, zipfile

source, out = sys.argv[1:]
sys.path.insert(0, "/box/tools")
os.mkdir("/tmp/src")
if source.endswith(".zip"):
    zipfile.ZipFile(source).extractall("/tmp/src")
else:
    tarfile.open(source).extractall("/tmp/src", filter="data")
(top,) = os.listdir("/tmp/src")
os.chdir(os.path.join("/tmp/src", top))
system = {}
if os.path.exists("pyproject.toml"):
    with open("pyproject.toml", "rb") as file:
        system = tomllib.load(file).get("build-system", {})
for path in reversed(system.get("backend-path", [])):
    sys.path.insert(0, os.path.abspath(path))
module, _, names = system.get(
    "build-backend", "setuptools.build_meta:__legacy__"
).partition(":")
backend = importlib.import_module(module)
for name in filter(None, names.split(".")):
    backend = getattr(backend, name)
print("built", backend.build_wheel(out))
"""
"""A PEP 517 front end at its least: the source unpacked, its backend
imported, and its wheel built into `out`."""


def keep(wheel: Path, entry: Path) -> Path:
    """Put the built `wheel` in the store as `entry`, written whole in a
    folder of its own and moved into place, never touched after, since uv
    keys what it has unpacked by the path and change time. A step that
    built it at the same time loses, and takes the one kept."""
    temporary = Path(tempfile.mkdtemp(prefix=f".{entry.name}.", dir=entry.parent))
    try:
        shutil.copyfile(wheel, temporary / wheel.name)
        (temporary / wheel.name).chmod(0o444)
        temporary.chmod(0o755)
        try:
            temporary.rename(entry)
        except OSError:
            if not entry.is_dir():
                raise
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    (found,) = sorted(entry.glob("*.whl"))
    return found
