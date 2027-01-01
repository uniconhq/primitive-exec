"""Environment assembly links each file from the machine's store, lists
the entries it links, and refuses a file it copied."""

import errno
import hashlib
import io
import itertools
import json
import os
import platform
import resource
import shutil
import signal
import socketserver
import stat
import sys
import tarfile
import threading
import time
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from rattler import package_streaming
from rattler.exceptions import ExtractError

from exec.compile import bytecode, cache, conda, environment
from exec.compile.environment import Toolchain
from exec.shared import PrimitiveError
from support import a_conda_package, a_wheel

TOOLS = hashlib.sha256(b"tools").hexdigest()
"""The toolchain line the tests' exec has."""
NEWER = hashlib.sha256(b"newer tools").hexdigest()
"""The toolchain line of another exec on the same machine."""
WHEEL = "example-1.0-py3-none-any.whl"
SITE = "lib/python3.14/site-packages"
BUILT_AT = "/a/prefix/longer/than/that/of/env"
MACHINE = environment.PLATFORMS[platform.machine().lower()]
"""The lock's platform for the machine the tests run on."""


def setup_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path, str]:
    """A work folder with a lock of a conda package, its Python, and a wheel,
    each with where it is stored, and the machine's cache. Nothing makes a box,
    so no bytecode is written."""
    root = tmp_path / "work"
    root.mkdir()
    machine = tmp_path / "cache"
    machine.mkdir()
    monkeypatch.setattr(cache, "CACHE", machine)
    toolchain = tmp_path / "toolchain"
    toolchain.write_text(TOOLS + "\n")
    monkeypatch.setattr(cache, "TOOLCHAIN", toolchain)
    monkeypatch.setattr(environment, "write_bytecode", lambda *_: None)
    # macOS cannot look up its proxies in a forked child.
    monkeypatch.setenv("no_proxy", "*")
    lock = root / "lock.json"
    entry_points = "[console_scripts]\nexample = example:main\n"
    files = {
        "example/__init__.py": "answer = 42\n",
        "example-1.0.dist-info/entry_points.txt": entry_points,
    }
    wheel = stored(lock, a_wheel(root, "example", files))
    digest = wheel.name
    python = a_conda_package(
        store(lock),
        "python",
        {
            "bin/python3.14": "#!python",
            "etc/python.cfg": f"prefix={BUILT_AT}\n",
            f"{SITE}/README.txt": "",
        },
        {"bin/python3": "python3.14"},
        {"etc/python.cfg": {"prefix_placeholder": BUILT_AT, "file_mode": "text"}},
        version="3.14",
    )
    lock.write_text(
        json.dumps(
            {
                "version": 5,
                "prefix": "/env",
                "sets": {
                    "task": {
                        MACHINE: {
                            "python": {
                                "fingerprint": "a" * 64,
                                "conda": [python],
                                "pypi": [
                                    {
                                        "sha256": digest,
                                        "file_name": WHEEL,
                                        "size": wheel.stat().st_size,
                                    }
                                ],
                                "maven": [],
                                "npm": [],
                                "asked": {},
                            }
                        }
                    }
                },
            }
        )
    )
    return root, lock, wheel, python["sha256"]


def store(lock: Path) -> Path:
    return lock.parent / "store"


def stored(lock: Path, piece: Path) -> Path:
    digest = hashlib.sha256(piece.read_bytes()).hexdigest()
    store(lock).mkdir(exist_ok=True)
    return Path(shutil.copyfile(piece, store(lock) / digest))


def locked(lock: Path) -> environment.LockedSet:
    """The environment input of the set `task` of `lock`."""
    return environment.LockedSet(lock, "task", store(lock).as_uri())


def held(document: dict[str, Any]) -> dict[str, Any]:
    """The languages a lock document locks in its set for this machine."""
    found: dict[str, Any] = document["sets"]["task"][MACHINE]
    return found


def assembled(root: Path, lock: Path, language: str) -> Path:
    return environment.assembled(root, environment.read_lock(locked(lock), language))


def add_conda(lock: Path, name: str, *given: Any, **more: Any) -> None:
    """Lock one more conda package, after those `lock` has."""
    document = json.loads(lock.read_text())
    piece = a_conda_package(store(lock), name, *given, **more)
    held(document)["python"]["conda"].append(piece)
    lock.write_text(json.dumps(document))


def add_wheel(lock: Path, name: str, files: dict[str, str]) -> None:
    """Lock one more wheel, after those `lock` has."""
    lock_wheel(lock, a_wheel(lock.parent, name, files))


def lock_wheel(lock: Path, wheel: Path) -> None:
    size, piece = wheel.stat().st_size, stored(lock, wheel)
    document = json.loads(lock.read_text())
    held(document)["python"]["pypi"].append(
        {"sha256": piece.name, "file_name": wheel.name, "size": size}
    )
    lock.write_text(json.dumps(document))


def test_a_folder_links_its_files_from_the_store_lists_its_entries_and_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file of its own is read-only and a linked one has the store's mode.
    A wheel is unpacked in the store once, where it goes under `/env`, its
    programs started by the Python there."""
    root, lock, wheel, python = setup_environment(tmp_path, monkeypatch)
    store = cache.CACHE / "store"
    folder = assembled(root, lock, "python")
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    listed = json.loads((folder / "ready.json").read_text())
    conda, example = f"packages/{python}-conda", f"packages/{wheel.name}-python3.14"
    entries = sorted([conda, example])
    assert listed == environment.marker("a" * 64, TOOLS) | {"store": entries}
    module = folder / SITE / "example/__init__.py"
    unpacked = store / example
    assert module.samefile(unpacked / SITE / "example/__init__.py")
    assert stat.S_IMODE(module.stat().st_mode) == 0o444
    program = folder / "bin/example"
    assert program.read_text().startswith("#!/env/bin/python3\n")
    assert stat.S_IMODE(program.stat().st_mode) == 0o555
    dist = folder / SITE / "example-1.0.dist-info"
    assert "../../../bin/example,sha256=" in (dist / "RECORD").read_text()
    stored = store / conda / "bin/python3.14"
    assert (folder / "bin/python3").samefile(stored)
    assert (folder / "etc/python.cfg").read_text() == "prefix=/env\n"
    assert not stat.S_IMODE((folder / "etc/python.cfg").stat().st_mode) & 0o222
    assert stat.S_IMODE((folder / "etc").stat().st_mode) == 0o555
    wheel.unlink()
    assert assembled(root, lock, "python") == folder
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    newer = assembled(root, lock, "python")
    assert newer != folder and module.samefile(newer / SITE / "example/__init__.py")


def npm_tarball(path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> str:
    with tarfile.open(path, "w:gz") as archive:
        for member, content in members:
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tar_member(name: str, kind: bytes = tarfile.REGTYPE, mode: int = 0o644) -> Any:
    member = tarfile.TarInfo(name)
    member.type, member.mode = kind, mode
    if kind == tarfile.SYMTYPE:
        member.linkname = "/etc/passwd"
    return member


def test_maven_jars_and_npm_packages_are_placed_from_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locked jar is linked into `lib/java/` and an npm package into its
    place under `lib/`, each from its store entry,
    unpacked once and read-only, which the folder's `ready.json` lists; an
    npm tarball's first folder is dropped and what npm would not write, a
    link or a path out, is passed over."""
    root, lock, wheel, python = setup_environment(tmp_path, monkeypatch)
    jar = root / "jar-piece"
    jar.write_bytes(b"PK jar")
    jar_digest = hashlib.sha256(jar.read_bytes()).hexdigest()
    tarball = root / "npm-piece"
    npm_digest = npm_tarball(
        tarball,
        [
            (tar_member("package/index.js"), b"module.exports = 1\n"),
            (tar_member("package/bin/run", mode=0o755), b"#!/usr/bin/env node\n"),
            (tar_member("package/../../escape"), b"out"),
            (tar_member("package/link", tarfile.SYMTYPE), b""),
        ],
    )
    stored(lock, jar)
    stored(lock, tarball)
    document = json.loads(lock.read_text())
    language = held(document)["python"]
    language["maven"] = [
        {"sha256": jar_digest, "file_name": "lib-1.0.jar", "size": 6},
    ]
    language["npm"] = [
        {
            "sha256": npm_digest,
            "path": "node_modules/a/node_modules/@b/c",
            "size": tarball.stat().st_size,
        }
    ]
    lock.write_text(json.dumps(document))
    store = cache.CACHE / cache.STORE
    folder = assembled(root, lock, "python")
    assert (folder / "lib/java/lib-1.0.jar").samefile(
        store / f"{jar_digest}-jar" / cache.STORED_JAR
    )
    placed = folder / "lib/node_modules/a/node_modules/@b/c"
    assert sorted(path.name for path in placed.rglob("*")) == [
        "bin",
        "index.js",
        "run",
    ]
    assert (placed / "index.js").samefile(store / f"{npm_digest}-npm" / "index.js")
    assert stat.S_IMODE((placed / "index.js").stat().st_mode) == 0o444
    assert stat.S_IMODE((placed / "bin/run").stat().st_mode) == 0o555
    assert stat.S_IMODE((store / f"{npm_digest}-npm").stat().st_mode) == 0o555
    listed = json.loads((folder / "ready.json").read_text())["store"]
    entries = {f"{python}-conda", f"{jar_digest}-jar", f"{npm_digest}-npm"}
    entries.add(f"{wheel.name}-python3.14")
    assert set(listed) == {f"packages/{entry}" for entry in entries}
    assert not (tmp_path / "escape").exists()
    assert {path.name for path in store.iterdir()} == entries


def test_one_file_locked_as_two_kinds_of_package_is_unpacked_as_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store is every task's, so a jar that is some conda package's very
    file must not be found where that package's files are looked for."""
    root, lock, _, python = setup_environment(tmp_path, monkeypatch)
    before = lock.read_text()
    document = json.loads(before)
    (package,) = held(document)["python"]["conda"]
    other = a_conda_package(store(lock), "other", {"bin/other": ""})
    jar = {"sha256": python, "file_name": "python.jar", "size": package["size"]}
    held(document)["python"] |= {"conda": [other], "pypi": [], "maven": [jar]}
    held(document)["python"]["fingerprint"] = "b" * 64
    lock.write_text(json.dumps(document))
    assert (assembled(root, lock, "python") / "lib/java/python.jar").is_file()
    lock.write_text(before)
    assert (assembled(root, lock, "python") / "bin/python3.14").is_file()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("maven", {"file_name": "../x.jar"}, "is not a plain jar name"),
        ("npm", {"path": "node_modules/../x"}, "place .* is not safe"),
        ("npm", {"path": "lib/x"}, "place .* is not safe"),
    ],
)
def test_a_jar_or_npm_package_placed_outside_its_folder_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: dict[str, str],
    message: str,
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    piece = root / "piece-2"
    piece.write_bytes(b"x")
    digest = hashlib.sha256(b"x").hexdigest()
    stored(lock, piece)
    document = json.loads(lock.read_text())
    shape = {
        "sha256": digest,
        "size": 1,
        "file_name": "x.jar",
        "path": "node_modules/x",
    }
    held(document)["python"][field] = [shape | value]
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match=message):
        assembled(root, lock, "python")


def test_what_a_power_cut_left_half_written_is_unpacked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An environment names its store entries once they are on the disk, so
    after a power cut an entry no environment names is not trusted."""
    root, lock, _, python = setup_environment(tmp_path, monkeypatch)

    def power_cut() -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as cut, pytest.raises(KeyboardInterrupt):
        cut.setattr(os, "sync", power_cut)
        assembled(root, lock, "python")
    file = cache.CACHE / cache.STORE / f"{python}-conda/bin/python3.14"
    assert file.exists() and not list((cache.CACHE / "envs").glob("*/ready.json"))
    file.chmod(0o600)
    file.write_text("")
    monkeypatch.setattr(cache, "machine_started", lambda: time.time() + 1)
    folder = assembled(root, lock, "python")
    assert (folder / "bin/python3").read_text() == "#!python"


@pytest.mark.parametrize("needs", [("low", "high"), ("high", "low")])
def test_of_conda_packages_that_hold_one_file_the_one_that_needs_the_other_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, needs: tuple[str, str]
) -> None:
    """As with conda, which keeps the environment working where two packages
    ship one file by mistake. A link counts as the file it is."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    last, first = needs
    for name in ("low", "high"):
        add_conda(
            lock,
            name,
            {"share/one": name, f"share/{last}/file": name, "share/both": name}
            if name == last
            else {"share/one": name},
            {f"share/{last}": "one"} if name == first else {},
            depends=[first] if name == last else [],
        )
    folder = assembled(root, lock, "python")
    assert (folder / "share/one").read_text() == last
    assert (folder / f"share/{last}/file").read_text() == last


def test_a_wheel_and_a_conda_package_installing_one_file_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    add_wheel(lock, "clash", {"clash-1.0.data/scripts/python3.14": "#!python\n"})
    with pytest.raises(PrimitiveError, match=r"clash-1.0-.*same file bin/python3.14"):
        assembled(root, lock, "python")


def test_two_wheels_may_install_one_file_as_with_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some projects ship a stray file, such as `docs/conf.py`, at the top of
    their wheel. The last wins, and the store keeps each."""
    root, lock, wheel, _ = setup_environment(tmp_path, monkeypatch)
    add_wheel(lock, "other", {"example/__init__.py": "answer = 43\n"})
    folder = assembled(root, lock, "python")
    module = f"{SITE}/example/__init__.py"
    assert (folder / module).read_text() == "answer = 43\n"
    entry = cache.CACHE / cache.STORE / f"{wheel.name}-python3.14"
    assert (entry / module).read_text() == "answer = 42\n"


def test_a_wheel_writes_nothing_but_its_own_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path that climbs out is refused, a link is written as the text it
    holds, bytecode, which could say other than its source, is left out, and a
    file named as exec's own marker is replaced, not written through to the
    store."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    before = lock.read_text()
    add_wheel(
        lock,
        "odd",
        {
            "odd-1.0.data/data/ready.json": "{}",
            "odd-1.0.data/data/../../../../out": "x",
            "odd/__pycache__/odd.cpython-314.pyc": "x",
        },
    )
    folder = assembled(root, lock, "python")
    assert json.loads((folder / "ready.json").read_text())["fingerprint"] == "a" * 64
    (kept,) = (cache.CACHE / cache.STORE).glob("*/ready.json")
    assert kept.read_text() == "{}"
    assert not list(folder.rglob("odd.cpython-314.pyc"))
    assert not (tmp_path / "out").exists() and not (cache.CACHE / "out").exists()
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    for path in ("../../../out", str(tmp_path / "out")):
        lock.write_text(before)
        add_wheel(lock, "odd", {path: "x"})
        with pytest.raises(PrimitiveError, match=r"odd-1.0-.* could not be installed"):
            assembled(root, lock, "python")
        assert not (tmp_path / "out").exists()


def test_a_wheel_that_spells_or_marks_things_its_own_way_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its name and version may be written otherwise in its file's name, its
    `.dist-info` and its `.data`, its `RECORD` may have blank lines, its scripts
    no mark that they run, and its folders nothing in them."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    info, data = "Odd.Name-1.0.dist-info", "odd_name-1.0.0.data"
    commands = "[console_scripts]\ndashed = odd-name:run-it [more]\n"
    files = {
        "x.dist-info": "a file",
        "odd/empty/": "",
        f"{data}/purelib/odd/main.py": "",
        f"{data}/scripts/tool": "#!python\n",
        f"{data}/data/share/empty/": "",
        f"{data}/data/share/odd": "",
        f"{data}/headers/odd.h": "",
        f"{info}/entry_points.txt": commands,
        f"{info}/WHEEL": "Wheel-Version: 1.0\n",
        f"{info}/RECORD": f"\n\n{info}/RECORD,,\n\n",
    }
    wheel = root / "ODD_name-1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in files.items():
            archive.writestr(zipfile.ZipInfo(path), text)
    lock_wheel(lock, wheel)
    folder = assembled(root, lock, "python")
    for path in ("odd/main.py", "odd/empty", "x.dist-info"):
        assert (folder / SITE / path).exists()
    for path in ("share/empty", "share/odd", "include/python3.14/odd-name/odd.h"):
        assert (folder / path).exists()
    assert (folder / "bin/tool").read_text() == "#!/env/bin/python3\n"
    assert (folder / "bin/tool").stat().st_mode & 0o111
    assert "from odd-name import run-it\n" in (folder / "bin/dashed").read_text()
    said = (folder / SITE / info / "RECORD").read_text()
    assert "../../../bin/tool,sha256=" in said and "bin/dashed,sha256=" in said
    add_wheel(lock, "lost", {"lost-1.0.data/other/file": ""})
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    with pytest.raises(PrimitiveError, match="in no folder a wheel's data may have"):
        assembled(root, lock, "python")


@pytest.mark.parametrize("missing", ["WHEEL", "RECORD", None])
def test_a_malformed_wheel_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str | None
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    wheel = root / "bad-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in {"WHEEL", "RECORD"} - {missing}:
            archive.writestr(f"bad-1.0.dist-info/{name}", "Wheel-Version: 1.0\n")
    if missing is None:
        wheel.write_bytes(b"not a zip")
    piece = stored(lock, wheel)
    document = json.loads(lock.read_text())
    held(document)["python"]["pypi"] = [
        {"sha256": piece.name, "file_name": wheel.name, "size": wheel.stat().st_size}
    ]
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match=r"bad-1.0-.* could not be installed: ."):
        assembled(root, lock, "python")
    assert not list((cache.CACHE / cache.STORE).glob("*-python3.14"))


def test_a_conda_packages_files_name_the_prefix_a_box_sees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text file names it as it is. In a binary one each text keeps its
    length, so nothing after it moves."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    at = BUILT_AT.encode()
    binary = b"\x00\xff" + at + b"/lib:" + at + b"/bin\x00next\x00" + at + b"\x00\xff"
    padding = b"\x00" * (len(at) - len("/env"))
    text = {"prefix_placeholder": BUILT_AT, "file_mode": "text"}
    add_conda(
        lock,
        "named",
        {
            "bin/run": f"#!{BUILT_AT}/bin/python {BUILT_AT}\n",
            "lib/named.so": binary,
            "lib/empty": "",
            "lib/unlisted": BUILT_AT,
        },
        listed={
            "bin/run": text,
            "lib/named.so": text | {"file_mode": "binary"},
            "lib/empty": text,
        },
    )
    folder = assembled(root, lock, "python")
    assert (folder / "bin/run").read_text() == "#!/env/bin/python /env\n"
    assert stat.S_IMODE((folder / "bin/run").stat().st_mode) == 0o555
    named = (folder / "lib/named.so").read_bytes()
    said = b"/env/lib:/env/bin" + padding * 2 + b"\x00next\x00/env" + padding
    assert named == b"\x00\xff" + said + b"\x00\xff" and len(named) == len(binary)
    assert (folder / "lib/empty").read_text() == ""
    assert (folder / "lib/unlisted").read_text() == BUILT_AT


def test_a_conda_package_for_any_python_goes_where_the_locked_one_has_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its commands, which it only names, are written, and it may come before
    its Python in the lock."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    commands = {"type": "python", "entry_points": ["any = any.main:run"]}
    add_conda(
        lock,
        "any",
        {
            "site-packages/any/main.py": "def run(): ...\n",
            "python-scripts/other": "#!/bin/sh\n",
            "info/link.json": json.dumps(
                {"noarch": commands, "package_metadata_version": 1}
            ),
        },
        noarch="python",
    )
    document = json.loads(lock.read_text())
    held(document)["python"]["conda"].reverse()
    lock.write_text(json.dumps(document))
    folder = assembled(root, lock, "python")
    assert (folder / SITE / "any/main.py").exists() and (folder / "bin/other").exists()
    command = (folder / "bin/any").read_text()
    assert command.startswith("#!/env/bin/python3.14\n")
    assert "from any.main import run\n" in command
    record = json.loads((folder / "conda-meta/any-1.0-0.json").read_text())
    assert record == {
        "name": "any",
        "version": "1.0",
        "build": "0",
        "files": [f"{SITE}/any/main.py", "bin/other", "bin/any"],
    }


@pytest.mark.parametrize(
    ("files", "listed", "message"),
    [
        ({"x": "x"}, {"x": {"_path": "../x"}}, "a file it does not hold, ../x"),
        (
            {"x": "x"},
            {"x": {"_path": "../x", "path_type": "directory"}},
            "outside its environment, ../x",
        ),
        ({"x": "x"}, {"x": {"_path": "/x"}}, "a file it does not hold, /x"),
        ({"x": "x"}, {"x": {"_path": "y"}}, "lists a file it does not hold, y"),
        ({"x": "x"}, {"x": {"_path": ""}}, "could not be installed"),
        ({"info/link.json": "{"}, {}, "odd-1.0-0.tar.bz2 could not be installed: ."),
        ({"info/link.json": "{}"}, {}, "could not be installed: 'noarch'"),
        (
            {
                "info/link.json": json.dumps(
                    {"noarch": {"entry_points": ["../../x = a:b"]}}
                )
            },
            {},
            "outside its environment, bin/../../x",
        ),
    ],
)
def test_a_malformed_conda_package_is_a_named_step_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    listed: dict[str, dict[str, str]],
    message: str,
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    add_conda(lock, "odd", files, listed=listed, noarch="python")
    with pytest.raises(PrimitiveError, match=message):
        assembled(root, lock, "python")
    assert not list((cache.CACHE / "envs").iterdir())
    assert not (cache.CACHE / "x").exists() and not (cache.CACHE / "envs/x").exists()


def test_a_store_on_another_filesystem_fails_the_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rather than fill the cache with copies."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)

    def apart(*_: object) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "link", apart)
    with pytest.raises(PrimitiveError, match=r"could not be assembled: .*ross-device"):
        assembled(root, lock, "python")
    assert list((cache.CACHE / "envs").iterdir()) == []


def test_conda_packages_are_unpacked_in_a_child_process_that_frees_its_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    unpack = package_streaming.extract

    def extract(source: Path, folder: Path) -> object:
        (tmp_path / "pid").write_text(str(os.getpid()))
        return len(b"\x01" * 300 * 1024 * 1024), unpack(source, folder)

    monkeypatch.setattr(package_streaming, "extract", extract)
    own = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    assembled(root, lock, "python")
    assert int((tmp_path / "pid").read_text()) != os.getpid()
    mb = 1024 * 1024 if sys.platform == "darwin" else 1024
    children = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    assert children >= 300 * mb
    assert resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - own < 100 * mb


def test_what_the_child_raises_or_its_end_is_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)

    def failing(work: Callable[[], object]) -> pytest.ExceptionInfo[PrimitiveError]:
        monkeypatch.setattr(package_streaming, "extract", lambda *_: work())
        with pytest.raises(PrimitiveError) as raised:
            assembled(root, lock, "python")
        return raised

    def full() -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    def broken() -> None:
        raise ExtractError("not an archive")

    # main reads a full disk from the cause.
    cause = failing(full).value.__cause__
    assert isinstance(cause, OSError) and cause.errno == errno.ENOSPC
    assert failing(broken).match("^the locked package python-.*: not an archive$")
    killed = failing(lambda: os.kill(os.getpid(), signal.SIGKILL))
    assert killed.match(r"installer was killed by signal 9$")
    assert failing(lambda: os._exit(3)).match(r"installer exited with code 3$")


def test_what_ends_the_placing_of_conda_packages_is_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may take more memory than there is, since a file that names its
    prefix is written anew."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    before = lock.read_text()
    add_conda(lock, "own", {"conda-meta/own-1.0-0.json": "{}"})
    with pytest.raises(PrimitiveError, match=r"same file conda-meta/own-1.0-0.json"):
        assembled(root, lock, "python")
    lock.write_text(before)
    tests = os.getpid()

    def killed(*_: object) -> None:
        assert os.getpid() != tests
        os.kill(os.getpid(), signal.SIGKILL)

    monkeypatch.setattr(conda, "place", killed)
    with pytest.raises(PrimitiveError, match=r"installer was killed by signal 9$"):
        assembled(root, lock, "python")


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (b"HTTP/1.0 404 Not Found\r\n\r\n", "HTTP Error 404: Not Found"),
        (b"not http at all\r\n", "not http at all\r\n"),
        (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
            "IncompleteRead(0 bytes read)",
        ),
        (b"", "Remote end closed connection without response"),
    ],
    ids=["refused", "no-status", "broken-off", "closed"],
)
def test_a_conda_piece_that_cannot_be_fetched_is_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: bytes, said: str
) -> None:
    """It is fetched in a child process, so what is raised has to come back
    from there whatever the server did."""
    root, lock, _, python = setup_environment(tmp_path, monkeypatch)

    class Answers(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            while self.rfile.readline().strip():
                pass
            self.wfile.write(answer)

    server = socketserver.TCPServer(("127.0.0.1", 0), Answers)
    threading.Thread(target=server.handle_request, daemon=True).start()
    read = environment.read_lock(locked(lock), "python")
    read.pieces[python] = f"http://127.0.0.1:{server.server_address[1]}/piece"
    with pytest.raises(PrimitiveError) as raised:
        environment.assembled(root, read)
    assert str(raised.value) == (
        f"the environment piece {python} could not be fetched: {said}"
    )


@pytest.mark.parametrize("place", ["lib/java", "lib/node_modules", SITE, "."])
@pytest.mark.parametrize("target", ["outside", "../../../../outside", "/env"])
def test_an_installed_link_out_of_the_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str, target: str
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    to = str(tmp_path / "outside") if target == "outside" else target
    add_conda(lock, "linking", {}, {f"{place}/link": to})
    with pytest.raises(PrimitiveError, match="links outside its environment"):
        assembled(root, lock, "python")


def test_no_file_is_written_through_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whichever package holds the link and whichever the file, however each
    names it."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    before = lock.read_text()
    outside = tmp_path / "outside"
    outside.mkdir()
    prefix = {"prefix_placeholder": "x", "file_mode": "text"}
    commands = {"noarch": {"type": "python", "entry_points": ["out = a:b"]}}
    linked = {"out": str(outside), "bin/out": str(outside / "file")}
    linked |= {f"{SITE}/out": str(outside), "conda-meta/link": str(outside / "file")}
    packages: list[dict[str, Any]] = [
        {"files": {}, "links": linked},
        {
            "files": {"out/a": "x", "out/b": "x"},
            "listed": {"out/a": {"_path": "./out/a"}, "out/b": prefix},
        },
        {
            "files": {
                "site-packages/out/a": "x",
                "info/link.json": json.dumps(commands),
            },
            "noarch": "python",
        },
    ]
    for order in itertools.permutations(packages):
        lock.write_text(before)
        for number, package in enumerate(order):
            add_conda(lock, f"package{number}", **package)
        with pytest.raises(PrimitiveError, match="links outside its environment"):
            assembled(root, lock, "python")
        assert not list(outside.iterdir())


@pytest.mark.parametrize("said", ["../../x/lib/python3/site-packages", "/x", "lib"])
def test_a_python_whose_packages_are_not_where_a_python_has_them_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    record = held(document)["python"]["conda"][0]["record"]
    record["python_site_packages_path"] = said
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match=f"has its packages at {said}"):
        assembled(root, lock, "python")


def test_wheels_with_no_python_are_a_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    held(document)["python"]["conda"] = [a_conda_package(store(lock), "other", {})]
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="come with no Python"):
        assembled(root, lock, "python")


def test_a_folder_is_ready_only_with_its_fingerprint_prefix_and_toolchain_line(
    tmp_path: Path,
) -> None:
    (tmp_path / "ready.json").write_text(
        json.dumps(environment.marker("a" * 64, TOOLS) | {"store": ["conda/x"]})
    )
    assert environment.ready(tmp_path, "a" * 64, TOOLS)
    assert not environment.ready(tmp_path, "a" * 64, NEWER)
    assert not environment.ready(tmp_path, "c" * 64, TOOLS)
    (tmp_path / "ready.json").write_text("[]")
    assert not environment.ready(tmp_path, "a" * 64, TOOLS)


def test_two_toolchain_lines_give_two_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder is named by the lock's fingerprint and the toolchain line,
    so an exec of another line assembles a folder of its own and leaves the
    first's."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    first = assembled(root, lock, "python")
    inode = first.stat().st_ino
    cache.TOOLCHAIN.write_text(NEWER + "\n")
    second = assembled(root, lock, "python")
    for folder, line in ((first, TOOLS), (second, NEWER)):
        assert folder.name == f"{'a' * 64}-{line}"
        marker = json.loads((folder / "ready.json").read_text())
        assert marker.items() >= environment.marker("a" * 64, line).items()
    assert first.stat().st_ino == inode
    assert set((cache.CACHE / "envs").iterdir()) == {first, second}


def test_a_toolchain_line_that_is_not_a_sha256_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image whose line is not one was built wrong, and could share a
    folder with another that assembles differently."""
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    cache.TOOLCHAIN.write_text("tools\n")
    with pytest.raises(PrimitiveError, match="is not a SHA-256"):
        assembled(root, lock, "python")


def test_a_wrong_or_missing_piece_is_a_primitive_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A piece is fetched from its link into a folder of the step's own,
    removed after, and checked against its SHA-256 and size."""
    root, lock, wheel, _ = setup_environment(tmp_path, monkeypatch)
    wheel.write_bytes(b"not the wheel")
    with pytest.raises(PrimitiveError, match="does not match"):
        assembled(root, lock, "python")
    wheel.unlink()
    with pytest.raises(
        PrimitiveError, match=r"piece [0-9a-f]{64} could not be fetched"
    ):
        assembled(root, lock, "python")
    assert list(root.glob("pieces-*")) == []


@pytest.mark.parametrize(
    "spoil",
    [
        lambda lock: lock.update(version=4),
        lambda lock: lock.update(prefix="/usr"),
        lambda lock: held(lock)["python"].update(fingerprint=7),
        lambda lock: held(lock)["python"].update(conda={}),
        lambda lock: held(lock)["python"]["conda"][0].pop("size"),
        lambda lock: held(lock)["python"]["conda"][0].update(size=True),
        lambda lock: held(lock)["python"]["conda"][0].update(record=[]),
        lambda lock: held(lock)["python"]["pypi"][0].update(size="1"),
        lambda lock: held(lock)["python"]["pypi"].append(None),
        lambda lock: held(lock)["python"].update(maven=[{"sha256": "a"}]),
        lambda lock: held(lock)["python"].update(npm=[{"path": 1}]),
        lambda lock: held(lock)["python"].update(asked=[]),
        lambda lock: held(lock)["python"].update(asked={"conda": [1]}),
        lambda lock: held(lock)["python"].update(asked={"edition": "2024"}),
        lambda lock: held(lock)["python"].pop("npm"),
        lambda lock: held(lock)["python"].pop("asked"),
        lambda lock: lock.update(sets=[]),
    ],
)
def test_a_lock_of_the_wrong_shape_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    spoil(document)
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="lock could not be read"):
        assembled(root, lock, "python")


def test_a_rust_lock_names_its_edition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    held(document)["rust"] = held(document).pop("python")
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="lock could not be read"):
        environment.read_lock(locked(lock), "rust")
    held(document)["rust"]["asked"] = {"edition": "2021"}
    lock.write_text(json.dumps(document))
    assert environment.read_lock(locked(lock), "rust").edition == "2021"


def test_a_set_that_locks_nothing_for_this_machine_is_a_named_step_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    document["sets"]["task"] = {"linux-sparc": held(document)}
    lock.write_text(json.dumps(document))
    with pytest.raises(PrimitiveError, match="locks nothing for this machine"):
        environment.read_lock(locked(lock), "python")


def test_two_programs_of_one_set_assemble_its_toolchain_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from exec import inputs, programs
    from exec.compile.build import Built

    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(programs, "box_users", lambda: [60000, 60001])
    monkeypatch.setattr(programs, "step_memory_kb", lambda: 1024 * 1024)
    monkeypatch.setattr(programs, "check_room", lambda *_: None)
    monkeypatch.setattr(programs, "set_up_step", lambda *_: None)

    def refused(*_: object, toolchain: Toolchain) -> Built:
        toolchain.folder()
        return Built("refused", None)

    monkeypatch.setattr(programs, "build", refused)
    item = inputs.Item(
        run="main",
        number=1,
        programs=tuple(
            inputs.Entry(
                name, inputs.Source((root / name,), "python", None, locked(lock)), 64
            )
            for name in ("contestant", "judge")
        ),
    )
    outputs = programs.run_batch(root, [item])[0]["outputs"]
    assert isinstance(outputs, dict) and outputs["outcome"] == "compile_error"
    said = capsys.readouterr().err
    assert said.count("exec: assembled environment") == 1
    assert "exec: reused" not in said


@pytest.mark.parametrize(
    ("language", "content", "assembles"),
    [
        ("cpp", b"\x7fELF native", False),
        ("python", b"python", True),
    ],
)
def test_a_cached_compile_assembles_the_toolchain_only_for_a_box_that_needs_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    content: bytes,
    assembles: bool,
) -> None:
    """A compile the machine's cache holds assembles no toolchain folder,
    and a native program runs without one; a Python or Java program runs on
    its toolchain at `/env`, assembled before any run."""
    from exec import inputs, programs
    from exec.compile.build import Built

    root, lock, _, _ = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    held(document)["cpp"] = held(document)["python"] | {
        "fingerprint": "c" * 64,
        "pypi": [],
    }
    lock.write_text(json.dumps(document))
    if content == b"python":
        with zipfile.ZipFile(tmp_path / "program", "w") as archive:
            archive.comment = b"main.py"
            archive.writestr("main.py", "pass\n")
        content = (tmp_path / "program").read_bytes()
    monkeypatch.setattr(programs, "box_users", lambda: [60000])
    monkeypatch.setattr(programs, "step_memory_kb", lambda: 1024 * 1024)
    monkeypatch.setattr(programs, "check_room", lambda *_: None)
    monkeypatch.setattr(programs, "set_up_step", lambda *_: None)
    monkeypatch.setattr(programs, "check_memory", lambda *_: None)
    monkeypatch.setattr(programs, "read_ahead", lambda *_: None)
    folders: list[Path] = []

    def from_the_cache(
        program: tuple[Path, ...],
        language: str,
        entry: str | None,
        work: Path,
        *,
        toolchain: Toolchain,
    ) -> Built:
        work.mkdir()
        (work / "program").write_bytes(content)
        return Built("", work / "program")

    def ran(
        root: Path, item: inputs.Item, compiled: dict[Any, Any], *_: object
    ) -> dict[str, object]:
        (own,) = compiled.values()
        folders.append(own.toolchain.environment)
        return {"outcome": "finished"}

    monkeypatch.setattr(programs, "build", from_the_cache)
    monkeypatch.setattr(programs, "run_item", ran)
    source = inputs.Source((root / "main",), language, None, locked(lock))
    item = inputs.Item(
        run="main",
        number=1,
        programs=(inputs.Entry("main", source, 64),),
        form="one",
    )
    programs.run_batch(root, [item])
    (found,) = folders
    assert (found is not None) == assembles
    assert [path.name for path in (cache.CACHE / "envs").glob("*")] == (
        [f"{'a' * 64}-{TOOLS}"] if assembles else []
    )


@pytest.mark.parametrize(
    ("changed", "content", "message"),
    [
        ({"sha256": "../python"}, None, "names an unsafe file piece"),
        ({}, None, "could not be fetched"),
        ({}, b"wrong", "does not match its SHA-256 and size"),
        ({"size": 1}, None, "does not match its SHA-256 and size"),
    ],
)
def test_an_unsafe_missing_or_wrong_conda_piece_is_a_step_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: dict[str, Any],
    content: bytes | None,
    message: str,
) -> None:
    root, lock, _, python = setup_environment(tmp_path, monkeypatch)
    document = json.loads(lock.read_text())
    held(document)["python"]["conda"][0] |= changed
    lock.write_text(json.dumps(document))
    if content is not None:
        (store(lock) / python).write_bytes(content)
    elif not changed:
        (store(lock) / python).unlink()
    with pytest.raises(PrimitiveError, match=message):
        assembled(root, lock, "python")
    assert not list((cache.CACHE / "envs").iterdir())


@pytest.mark.parametrize("late", [False, True])
def test_no_more_bytecode_is_taken_than_a_box_can_have_made(
    tmp_path: Path, late: bool
) -> None:
    """A package may answer with files that are all holes, which take none of
    the box's memory. What is taken is whole, and the rest is left out."""
    made = tmp_path / "made"
    with made.open("wb") as file:
        file.truncate(32 * 1024 * 1024)
    compiled = {PurePosixPath(f"__pycache__/{each}.pyc"): made for each in range(6)}
    folder = tmp_path / "folder"
    folder.mkdir()
    deadline = time.monotonic() + (-1 if late else 60)
    assert not bytecode.taken(folder, dict(compiled), deadline)
    sizes = [path.stat().st_size for path in folder.rglob("*.pyc")]
    assert sizes == ([] if late else [32 * 1024 * 1024] * 4)
