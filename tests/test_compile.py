"""Compiling a program's source, in-process: reading the folder, the Python
program, the compile box and the machine's cache.

The tests that compile need root and isolate, so they run in the privileged
test container, where `UNICON_TESTS_IN_BOXES` makes a skip a failure.
"""

import contextlib
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

import write_languages
from exec import box
from exec.compile import (
    build,
    cache,
    dotnet,
    environment,
    java,
    mains,
    native,
    notebook,
    recipes,
    shared,
    source_folder,
)
from exec.compile.environment import Lock, Toolchain
from exec.shared import SCHEMA_VERSION, PrimitiveError
from support import (
    TASK,
    Task,
    attach,
    stepped,
    write_source,
    write_step,
)
from toolchains import folder_for

SOURCES = {
    "c": (
        "main.c",
        '#include <stdio.h>\nint main(void) { int n; scanf("%d", &n);'
        ' printf("%d\\n", n * 2); return 0; }\n',
    ),
    "cpp": (
        "main.cpp",
        "#include <bits/stdc++.h>\nint main() { long long n; std::cin >> n;"
        ' std::cout << n * 2 << "\\n"; }\n',
    ),
    "java": (
        "Solution.java",
        "package contest.a;\nimport java.util.*;\n"
        "public class Solution {\n  public static void main(String[] args) {\n"
        "    System.out.println(new Scanner(System.in).nextInt() * 2);\n  }\n}\n",
    ),
}
"""A program in each language that doubles the number it reads."""


def bare(fingerprint: str = "a" * 64, packages: list[str] | None = None) -> Lock:
    """A linux-64 lock of no packages but the conda ones asked by name."""
    return Lock(fingerprint, "linux-64", {}, [], [], [], [], packages or [], None)


FOLDERS: dict[str, tuple[dict[str, str], str | None]] = {
    "c": (
        {
            "main.c": '#include <stdio.h>\n#include "lib/twice.h"\n'
            'int main(void) { int n; scanf("%d", &n);'
            ' printf("%d\\n", twice(n)); return 0; }\n',
            "lib/twice.h": "int twice(int n);\n",
            "lib/twice.c": '#include "twice.h"\nint twice(int n) { return 2 * n; }\n',
            "notes.txt": "not a source\n",
        },
        None,
    ),
    "cpp": (
        {
            "solution.cpp": "#include <iostream>\nint twice(int n);\n"
            "int main() { int n; std::cin >> n; std::cout << twice(n) << '\\n'; }\n",
            "src/twice.cc": "int twice(int n) { return 2 * n; }\n",
            "test/driver.cpp": "int main() { return 1; }\n",
        },
        "solution.cpp",
    ),
    "java": (
        {
            "com/example/Main.java": "package com.example;\n"
            "import com.example.util.Twice;\n"
            "public class Main {\n  public static void main(String[] args) {\n"
            "    int n = new java.util.Scanner(System.in).nextInt();\n"
            "    System.out.println(Twice.of(n));\n  }\n}\n",
            "com/example/util/Twice.java": "package com.example.util;\n"
            "public class Twice { public static int of(int n) { return 2 * n; } }\n",
        },
        None,
    ),
    "python": (
        {
            "app/main.py": "import sys\nfrom twice import twice\n"
            "print(twice(int(sys.stdin.readline())))\n",
            "app/twice.py": "def twice(n):\n    return 2 * n\n",
            "tools/check.py": 'if __name__ == "__main__":\n    print("not this one")\n',
        },
        "app/main.py",
    ),
}
"""A program of several files in nested folders for each language, and the
entry it names, None when it is found without one. Each doubles the number it
reads."""

BROKEN = {
    "python": ("main.py", "print(int(input()) * 2\n", "was never closed"),
    "c": ("main.c", "int main(void) { return x; }\n", "main.c:1:"),
    "cpp": ("main.cpp", "int main() { return x; }\n", "main.cpp:1:"),
    "java": (
        "Main.java",
        "public class Main { void f() { int x = } }\n",
        "Main.java:1:",
    ),
}


def make_folder(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def packed(
    tmp_path: Path, files: dict[str, str], language: str, entry: str | None = None
) -> Path:
    """Prepare a folder of `files` and pack it as a Python program, as exec
    does once the check passes, unpack it as a box holds it, and return the
    file it starts from."""
    folder = make_folder(tmp_path / "folder", files)
    copy, program = tmp_path / "copy", tmp_path / "program"
    sources = source_folder.prepare((folder,), copy, language, entry)
    this = recipes.Compile(sources, copy, tmp_path, tmp_path, bare(), 64)
    recipes.recipe(language).program(this, program)
    recipes.unpack(program, tmp_path / "unpacked", {})
    return tmp_path / "unpacked" / recipes.folder_start(program)


def run_python(start: Path, stdin: str) -> str:
    return subprocess.run(
        [sys.executable, "-s", "-E", "-B", str(start)],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


@pytest.mark.parametrize(
    ("text", "package", "types"),
    [
        (
            "package a.b;\npublic class Solution { public static class Inner {} }",
            "a.b",
            [("Solution", True)],
        ),
        (
            "/* public class Fake {} */\n// public class Other\n"
            "class Main { String s = \"public class Nope {\"; char c = '{'; }\n"
            "record Pair(int a, int b) {}\nenum Colour { RED }\n",
            "",
            [("Main", False), ("Pair", False), ("Colour", False)],
        ),
        (
            'class Helper { public static class Main {} String t = """\n'
            'public class InText {\n"""; }\npublic final class Main {}\n',
            "",
            [("Helper", False), ("Main", True)],
        ),
        ("package  x . y ;\ninterface Shape {}\n", "x.y", [("Shape", False)]),
        (
            "/* c */ package p;\npublic  final\nclass Solution {}\npublic void x;\n"
            'final public class Twice {}\nclass Open { String t = """\n}',
            "p",
            [("Solution", True), ("Twice", True), ("Open", False)],
        ),
        ("", "", []),
    ],
)
def test_java_declarations(
    text: str, package: str, types: list[tuple[str, bool]]
) -> None:
    """Only top-level types count, and comments and strings never do."""
    source = mains.declared(text, mains.JAVA)
    assert (source.package, list(source.types.items())) == (package, types)


HOLDS_MAIN = "public static void main(String[] a) {}"


@pytest.mark.parametrize(
    ("text", "file", "starts"),
    [
        (f"class Node {{}}\nclass Solution {{ {HOLDS_MAIN} }}", "Main", "Solution"),
        (f"public record P(int x) {{}} class S {{ {HOLDS_MAIN} }}", "P", "S"),
        (f"package a.b; enum E {{ ONE; {HOLDS_MAIN} }}", "Main", "a.b.E"),
        ("interface Shape {} interface Go { static void main() {} }", "Main", "Go"),
        ("class A { static class B { static void main() {} } }", "Main", "A$B"),
        ("class Größe {} class Lösung { static void main() {} }", "Main", "Lösung"),
        ("record P(int x) {}\nvoid main() {}", "Main", "Main"),
        ("public record P(int x) {}\nvoid main() {}", "Main", "Main"),
        ("void main() {}\nclass Main {}", "Main_", "Main_"),
        ("class Node {} class Solution { void main() {} }", "Main", "Solution"),
        (f"class Menu {{ void main() {{}} }} class S {{ {HOLDS_MAIN} }}", "Main", "S"),
        ("class A { private void main() {} } class B { void main() {} }", "Main", "B"),
        # Of several that hold a main, and where none seems to.
        (f"class A {{ {HOLDS_MAIN} }} class B {{ {HOLDS_MAIN} }}", "Main", "A"),
        (f"class A {{ {HOLDS_MAIN} }} class Main {{ {HOLDS_MAIN} }}", "Main", "Main"),
        (
            f"class Main {{ {HOLDS_MAIN} }} public class B {{ {HOLDS_MAIN} }}",
            "B",
            "B",
        ),
        (
            f"class A {{ private static class B {{ {HOLDS_MAIN} }} {HOLDS_MAIN} }}",
            "Main",
            "A",
        ),
        (
            f"class A {{ class B {{ class C {{ {HOLDS_MAIN} }} }}"
            f" class D {{ {HOLDS_MAIN} }} class E {{ {HOLDS_MAIN} }} }}",
            "Main",
            "A$D",
        ),
        ("class Node {} class Main extends Library {}", "Main", "Main"),
        ("class Node {} public class Main extends Library {}", "Main", "Main"),
    ],
)
def test_the_class_a_java_file_starts_is_the_one_that_holds_main(
    tmp_path: Path, text: str, file: str, starts: str
) -> None:
    """Whatever its name, its kind or its place in the file, which is saved
    under the one name javac takes for it."""
    origin = tmp_path / "given.java"
    origin.write_text(text)
    own = recipes.recipe("java")
    assert source_folder.single_file(origin, own) == (f"{file}.java", starts)


@pytest.mark.parametrize(
    ("text", "name", "found"),
    [
        ("fun main() {}\n", "solution.kt", "SolutionKt"),
        ("package a.b\nfun main() {}\n", "src/my-sol.kt", "a.b.My_solKt"),
        ('@file:JvmName("Run")\npackage a\nfun main() {}\n', "x.kt", "a.Run"),
        ('// @file:JvmName("Run")\nfun main() {}\n', "x.kt", "XKt"),
        ("fun main() {}\n", "1st.kt", "1stKt"),
        ("package a\nclass P(val x: Int)\nfun main() {}\n", "x.kt", "a.XKt"),
        ("package a\nobject App { @JvmStatic fun main() {} }\n", "x.kt", "a.App"),
        (
            "class App(val x: Int) { companion object {\n"
            "  @JvmStatic fun main(args: Array<String>) {} } }\n",
            "x.kt",
            "App",
        ),
        (
            "object App { object Try { @JvmStatic fun main() {} }\n"
            "  @JvmStatic fun main() {} }\n",
            "x.kt",
            "App",
        ),
        (
            "object App { @JvmStatic fun main() {} }\nfun main() {}\n",
            "x.kt",
            "XKt",
        ),
        ("object App { @JvmStatic val x = 1\nfun main() {} }\n", "x.kt", "XKt"),
    ],
)
def test_the_class_a_kotlin_entry_runs_is_its_files(
    text: str, name: str, found: str
) -> None:
    """As kotlinc names a file's class: by its `@file:JvmName`, never one in
    a comment, or else by its file's name, with its package. A file with no
    main outside a type starts the type whose `@JvmStatic` main it holds."""
    assert java.kotlin_class(text, name) == found


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("class P { static void Main() {} }", "P"),
        (
            "namespace A.B { class Outer { class P { static int Main() => 0; } } }",
            "A.B.Outer.P",
        ),
        (
            "namespace A;\nrecord struct R(int X);\n"
            "static class P { static void Main() {} }",
            "A.P",
        ),
        (
            "class Q { void M() { } }\nclass P { public static async Task Main() {} }",
            "P",
        ),
        (
            "class P { class Try { static void Main() {} } static void Main() {} }",
            "P",
        ),
        (
            "namespace A.B { class P { static void Main() {} } }\n"
            "class Q { static void Main() {} }",
            "A.B.P",
        ),
        ('System.Console.WriteLine("top-level");', None),
    ],
)
def test_the_type_a_csharp_entry_runs_holds_its_main(
    code: str, found: str | None
) -> None:
    """The outermost type the entry declares `static Main` in, and of those the
    first, with its namespaces and the types around it, file-scoped namespaces
    too."""
    assert dotnet.main_type(code) == found


def test_a_c_program_links_the_tasks_own_conda_packages_through_pkg_config(
    tmp_path: Path,
) -> None:
    """A C or C++ program is linked statically, but one beside conda
    packages the task asked for, which is linked against them in `/env`
    with pkg-config's flags for each `.pc` file they install, a header-only
    one too, read in the box; a package with none adds nothing."""
    folder = tmp_path / "env"
    (folder / "bin").mkdir(parents=True)
    (folder / "bin/g++").write_text("")
    (folder / "conda-meta").mkdir()
    installed = {
        "gtest": [
            "lib/libgtest.so",
            "lib/pkgconfig/gtest.pc",
            "lib/pkgconfig/gtest_main.pc",
        ],
        "eigen": ["include/eigen3/Eigen/Core", "share/pkgconfig/eigen3.pc"],
        "libboost-headers": ["include/boost/version.hpp"],
        "pkg-config": ["bin/pkg-config", "lib/pkgconfig/other.pc"],
    }
    for name, files in installed.items():
        record = {"name": name, "files": files}
        (folder / "conda-meta" / f"{name}-1-0.json").write_text(json.dumps(record))
    sources = shared.Sources(["main.cpp"], ["main.cpp"], "main.cpp")
    alone = bare()
    line = native.command(sources, "cpp", "/box/out/program", folder, alone)
    assert line[0] == "/env/bin/g++" and "-static" in line
    beside = bare(packages=["gtest", "eigen"])
    shell = native.command(sources, "cpp", "/box/out/program", folder, beside)
    assert shell[:2] == ["/bin/sh", "-c"]
    assert "pkg-config --cflags --libs eigen3 gtest gtest_main)" in shell[2]
    compiler = shell[4:]
    assert compiler[0] == "/env/bin/g++" and "-static" not in compiler
    assert ["-I/env/include", "-L/env/lib", "-Wl,-rpath,/env/lib"] == [
        flag for flag in compiler if flag.startswith(("-I/", "-L", "-Wl"))
    ]
    headers = bare(packages=["libboost-headers"])
    plain = native.command(sources, "cpp", "/box/out/program", folder, headers)
    assert plain[0] == "/env/bin/g++" and "-I/env/include" in plain


@pytest.mark.parametrize(
    ("name", "language", "used"),
    [
        ("main.cpp", "cpp", "main.cpp"),
        ("solution.cc", "cpp", "solution.cc"),
        ("solution_2.c", "c", "solution_2.c"),
        ("-o.c", "c", "main.c"),
        ("my file.py", "python", "main.py"),
        ("prog.c", "cpp", "main.cpp"),
        (".hidden.py", "python", "main.py"),
        ("app.mjs", "javascript", "app.mjs"),
        ("app.txt", "r", "main.R"),
    ],
)
def test_source_name(name: str, language: str, used: str) -> None:
    """The contestant's file name is kept when it is of one of the
    language's extensions and cannot be read as an option."""
    extensions = recipes.recipe(language).extensions
    assert source_folder.source_name(Path("in") / name, extensions) == used


@pytest.mark.parametrize(
    ("path", "used"),
    [
        ("main.c", "main.c"),
        ("src/a.c", "src/a.c"),
        ("_util.py", "_util.py"),
        ("-o.c", "./-o.c"),
        ("@args.java", "./@args.java"),
        (".hidden/a.c", "./.hidden/a.c"),
    ],
)
def test_argument(path: str, used: str) -> None:
    """A path a compiler could read as an option or an argument file is
    prefixed with `./`."""
    assert shared.argument(path) == used


@pytest.mark.parametrize(
    ("language", "text", "holds"),
    [
        ("c", "int main(void) { return 0; }\n", True),
        ("c", "int main(int argc, char **argv)\n{\n  return 0;\n}\n", True),
        ("c", "int main(void);\nint helper(void) { return 1; }\n", False),
        ("c", "/* int main(void) { } */\nint f(void) { return 0; }\n", False),
        ("c", 'const char *s = "int main() {";\n', False),
        ("cpp", "auto main() -> int { return 0; }\n", True),
        ("cpp", "struct Game { void run(); };\nvoid Game::main() {}\n", False),
        ("cpp", "int f(Game g) { g.main(); return 0; }\n", False),
        ("java", "class A { public static void main(String[] a) {} }", True),
        ("java", "class A { static public void main(String... a) {} }", True),
        ("java", "class A { public void main(String[] a) {} }", True),
        ("java", "class A { private void main() {} }", False),
        ("java", "void main() {}", True),
        ("java", "class A { // public static void main(String[] a)\n}", False),
        ("java", "class A { final public\n  static void main (String[] a) {} }", True),
        ("java", 'class A { String s = """\nstatic void main(\n"""; }', False),
        ("java", "class A { static int main(String[] a) {} }", False),
        ("c", "int main(void) { /* left open", True),
        ("c", "/* left open\nint main(void) { return 0; }\n", False),
        ("c", 'char *s = "open\nint main(void) { return 0; }\n', True),
        ("cpp", 'int main(int a = f("{")) { return 0; }\n', True),
        ("c", "int main(void) /* x */ ;\n", False),
        ("python", 'if __name__ == "__main__":\n    main()\n', True),
        ("python", "if '__main__' == __name__:\n    main()\n", True),
        ("python", "def main():\n    pass\nmain()\n", False),
        ("python", '    if __name__ == "__main__":\n        pass\n', False),
        ("kotlin", "fun main() {\n    println(1)\n}\n", True),
        ("kotlin", "fun main(args: Array<String>) = Unit\n", True),
        ("kotlin", 'val s = "fun main("\nfun helper() {}\n', False),
        ("kotlin", "x.fun main(\n", False),
        ("rust", "fn main() {\n}\n", True),
        ("rust", "// fn main() {}\nfn helper() {}\n", False),
        ("csharp", "class P { static void Main() {} }\n", True),
        (
            "csharp",
            "class P { public static async Task<int> Main(string[] a) {} }\n",
            True,
        ),
        ("csharp", "class P { void Main() {} }\n", False),
    ],
)
def test_holds_main(tmp_path: Path, language: str, text: str, holds: bool) -> None:
    """A file holds main by the language's own sign of a program's start."""
    path = tmp_path / "source"
    path.write_text(text)
    assert bool(source_folder.holds_main(path, recipes.recipe(language))) is holds


@pytest.mark.parametrize(
    ("text", "language", "code"),
    [
        ("a /* b */ c // d\ne", "c", "a   c  \ne"),
        ('x = "a\\"b"; y', "c", "x =  ; y"),
        ("c = '\\''; d", "java", "c =  ; d"),
        ('s = "open\nnext', "c", "s =  \nnext"),
        ("a /* open", "c", "a  "),
        ("a / b // end", "c", "a / b  "),
        ('t = """\nq " "" \\""" x\n"""; u', "java", "t =  ; u"),
        ('t = """ open /* x', "java", "t =  "),
        ('a """b""" c', "c", "a     c"),
    ],
)
def test_code_only(text: str, language: str, code: str) -> None:
    """Each comment and literal becomes one space; one left open runs to the
    end of its line, or for a block comment or text block to the end."""
    assert shared.code_only(text, language) == code


@pytest.mark.parametrize(
    ("language", "text"),
    [
        ("c", "/*a" * 40000),
        ("java", "/*a" * 40000),
        ("java", 'class A { String s = """\n' + "a" * 200_000),
        ("java", 'class A { String s = """' + '""\\"' * 50_000),
        ("c", "'" * 200_000),
        ("java", "public " * 30_000),
        ("java", "static " * 30_000),
        ("java", "\n" * 200_000),
        ("java", "package " + "a." * 100_000),
        ("java", "class A {" * 30_000),
        ("java", "class A{" * 60_000 + "void main(" * 50_000),
        ("java", "class A{static void main(" * 40_000),
        ("java", "{" * 200_000 + "void main(" * 50_000 + "}" * 200_000),
        ("kotlin", "class A{" * 60_000 + "@JvmStatic fun main(" * 25_000),
        ("kotlin", "companion object{fun main(" * 40_000),
        ("csharp", "class A{" * 60_000 + "static void Main(" * 30_000),
        ("csharp", "namespace a.b{static int Main(" * 30_000),
        ("kotlin", "@JvmStatic " * 30_000),
        ("csharp", "namespace a." * 30_000),
        ("c", "main()" * 40_000),
    ],
)
def test_reading_a_source_takes_linear_time(
    tmp_path: Path, language: str, text: str
) -> None:
    """Sources shaped to make a backtracking search slow, or a list of the
    types around each main long, are read in well under a second."""
    path = tmp_path / "source"
    path.write_text(text)
    own = recipes.recipe(language)
    started = time.monotonic()
    source_folder.holds_main(path, own)
    if own.main_class:
        own.main_class(text, "Main")
    assert time.monotonic() - started < 1


def test_reading_a_folder_that_takes_too_long_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the middle of one file too, as a failed compile with a line in the
    log."""

    def endless(*_: object) -> None:
        while True:
            pass

    monkeypatch.setattr(build, "PREPARE_SECONDS", 1)
    monkeypatch.setattr(build, "prepare", endless)
    folder = make_folder(tmp_path / "folder", {"main.py": "pass\n"})
    built = build.build(
        (folder,),
        "python",
        None,
        tmp_path / "work",
        toolchain=Toolchain(tmp_path, bare()),
    )
    said = "reading the source folder took longer than 1 seconds and was stopped\n"
    assert built == build.Built(said, None)


def test_a_folder_that_cannot_be_prepared_compiles_nothing(tmp_path: Path) -> None:
    """A prepare that fails is the compile's log and no program, before any
    box or the cache is asked."""
    (tmp_path / "folder").mkdir()
    built = build.build(
        (tmp_path / "folder",),
        "python",
        None,
        tmp_path / "work",
        toolchain=Toolchain(tmp_path, bare()),
    )
    assert built == build.Built("the source folder holds no files\n", None)
    assert built.outcome == "compile_error"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux holds a process to it")
def test_a_program_that_takes_too_much_memory_to_read_compiles_nothing(
    tmp_path: Path,
) -> None:
    """A notebook is many times its size once read. It is read in a child
    process held to the compile's memory, so exec, whose memory holds the
    whole step, goes on."""
    text = json.dumps({"nbformat": 4, "cells": [], "metadata": [[[]]] * 1_500_000})
    folder = make_folder(tmp_path / "folder", {"large.ipynb": text})
    toolchain = Toolchain(tmp_path, bare())
    built = build.build(
        (folder,), "ipynb", None, tmp_path / "work", toolchain=toolchain
    )
    assert built == build.Built(
        "reading the program took more than 128 MB of memory and was stopped\n", None
    )


def test_a_program_whose_reading_is_killed_compiles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def killed(*_: object) -> None:
        os.kill(os.getpid(), signal.SIGKILL)

    monkeypatch.setattr(build, "prepare", killed)
    toolchain = Toolchain(tmp_path, bare())
    built = build.build(
        (tmp_path,), "python", None, tmp_path / "work", toolchain=toolchain
    )
    assert built.program is None
    assert built.log.startswith("reading the program took more than ")


def test_folder_files_lists_regular_files_by_sorted_path(tmp_path: Path) -> None:
    """Nested files are listed by their path; links are left out."""
    folder = make_folder(tmp_path / "f", {"b.c": "", "a/z.c": "", "a/b/y.h": ""})
    (folder / "link.c").symlink_to(folder / "b.c")
    (folder / "linked").symlink_to(folder / "a", target_is_directory=True)
    assert source_folder.folder_files(folder) == ["a/b/y.h", "a/z.c", "b.c"]


def test_a_folder_of_too_many_files_is_a_compile_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The number of files and folders is bounded before anything is copied."""
    monkeypatch.setattr(source_folder, "FOLDER_LIMIT", 3)
    folder = make_folder(tmp_path / "f", {f"{n}.c": "" for n in range(4)})
    with pytest.raises(shared.CompileError, match="more than 3 files and folders"):
        source_folder.folder_files(folder)


@pytest.mark.parametrize(
    ("entry", "used"),
    [("src/main.py", "src/main.py"), ("./src/main.py", "src/main.py")],
)
def test_entry_path(entry: str, used: str) -> None:
    """The entry is a path relative to the folder."""
    assert source_folder.entry_path(entry, ["src/main.py"]) == used


@pytest.mark.parametrize(
    "entry", ["main.py", "/src/main.py", "src/../src/main.py", "src", "."]
)
def test_an_entry_not_in_the_folder_is_a_compile_error(entry: str) -> None:
    with pytest.raises(shared.CompileError, match="is not a file of the program"):
        source_folder.entry_path(entry, ["src/main.py"])


GUARDED = 'if __name__ == "__main__": pass\n'
JAVA_MAINS = "class {} {{ public static void main(String[] a) {{}} }}"


@pytest.mark.parametrize(
    ("files", "language", "entry"),
    [
        ({"main.py": "x = 1\n", "data.txt": ""}, "python", "main.py"),
        (
            {"a.py": "", "b.py": 'if __name__ == "__main__":\n    pass\n'},
            "python",
            "b.py",
        ),
        ({"a.c": "int a;\n", "b/c.c": "int main(void) { return 0; }\n"}, "c", "b/c.c"),
        (
            {
                "A.java": "class A {}",
                "B.java": "class B { public static void main(String[] a) {} }",
            },
            "java",
            "B.java",
        ),
        (
            {"A.java": "class A { void main() {} }", "B.java": JAVA_MAINS.format("B")},
            "java",
            "B.java",
        ),
        ({"A.java": "class A {}", "b.java": "void main() {}"}, "java", "b.java"),
        ({"main.py": "", "b.py": GUARDED}, "python", "b.py"),
        ({"main.c": "", "b.c": "int main() {}"}, "c", "b.c"),
        ({"index.js": "", "main.txt": ""}, "javascript", "index.js"),
    ],
)
def test_find_entry(
    tmp_path: Path, files: dict[str, str], language: str, entry: str
) -> None:
    """With no entry named, the one source, or else the one holding main,
    also beside a file named main."""
    folder = make_folder(tmp_path / "f", files)
    own = recipes.recipe(language)
    sources = [name for name in files if name.endswith(own.extensions)]
    assert (
        source_folder.find_entry(folder, sorted(sources), own, one_item=True) == entry
    )


@pytest.mark.parametrize(
    ("files", "language", "message"),
    [
        (
            {"a.py": "", "b.py": ""},
            "python",
            'holds if __name__ == "__main__". Name the starting file main.py,',
        ),
        (
            {"a.c": "int main(void) { return 0; }", "b.c": "int main() {}"},
            "c",
            "a.c, b.c each hold main. Name the starting file main.c,",
        ),
        ({"notes.txt": "", "data.txt": ""}, "java", "holds no Java source file"),
        (
            {"a.rb": "puts 1", "b.rb": "puts 2"},
            "ruby",
            "holds 2 Ruby files. Name the starting file main.rb,",
        ),
        (
            {"main.js": "", "main.mjs": "", "index.js": ""},
            "javascript",
            "3 JavaScript files. Name only one file main, the one that starts: now"
            " main.js, main.mjs have that name.",
        ),
        (
            {"Main.py": "", "main.py": ""},
            "python",
            "Name only one file main, the one that starts: now Main.py, main.py have",
        ),
        (
            {"index.js": "", "index.mjs": ""},
            "javascript",
            "Name the starting file main.js, outside any folder, or send one file.",
        ),
        ({"index.rb": "", "b.rb": ""}, "ruby", "Name the starting file main.rb"),
        (
            {"src/main.py": "", "src/b.py": ""},
            "python",
            "Name the starting file main.py, outside any",
        ),
        ({"main.d.ts": "", "b.ts": ""}, "typescript", "Name the starting file main.ts"),
        ({"Main.java": "class Main {}", "B.java": ""}, "java", "Put it in the file"),
        (
            {"main.c": "", "a.c": "int main() {}", "b.c": "int main() {}"},
            "c",
            "a.c, b.c each hold main. Name only one file main, the one that starts:"
            " now main.c has that name.",
        ),
    ],
)
def test_an_entry_that_is_not_clear_is_a_compile_error(
    tmp_path: Path, files: dict[str, str], language: str, message: str
) -> None:
    """None or several candidates, and no one file named main that could
    start: the message says what to do and asks for no entry, which the form
    a contestant fills in may not have."""
    folder = make_folder(tmp_path / "f", files)
    own = recipes.recipe(language)
    sources = [name for name in files if name.endswith(own.extensions)]
    with pytest.raises(shared.CompileError) as raised:
        source_folder.find_entry(folder, sorted(sources), own, one_item=True)
    assert message in str(raised.value)
    assert "entry" not in str(raised.value)


@pytest.mark.parametrize(
    ("language", "files", "entry"),
    [
        ("python", {"main.py": "", "b.py": ""}, "main.py"),
        ("python", {"main.py": "", "b.py": GUARDED, "c.py": GUARDED}, "main.py"),
        ("python", {"main.py": "", "lib/main.py": "", "index.py": ""}, "main.py"),
        ("ipynb", {"main.ipynb": "", "b.ipynb": ""}, "main.ipynb"),
        ("javascript", {"main.js": "", "index.js": ""}, "main.js"),
        ("javascript", {"index.mjs": "", "b.js": ""}, "index.mjs"),
        ("typescript", {"main.ts": "", "b.ts": "", "main.js": ""}, "main.ts"),
        ("typescript", {"index.ts": "", "b.ts": "", "lib/main.ts": ""}, "index.ts"),
        ("r", {"main.R": "", "b.r": ""}, "main.R"),
        ("ruby", {"main.rb": "", "b.rb": ""}, "main.rb"),
        ("c", {"main.c": "int main() {}", "b.c": "int main() {}"}, "main.c"),
        ("cpp", {"main.cc": "int main() {}", "b.cpp": "int main() {}"}, "main.cc"),
        ("rust", {"main.rs": "fn main() {}", "b.rs": "fn main() {}"}, "main.rs"),
        ("kotlin", {"Main.kt": "fun main() {}", "b.kt": "fun main() {}"}, "Main.kt"),
        ("csharp", {"main.cs": "", "b.cs": ""}, "main.cs"),
        (
            "java",
            {"Main.java": JAVA_MAINS.format("Main"), "B.java": JAVA_MAINS.format("B")},
            "Main.java",
        ),
    ],
)
def test_a_file_named_main_starts_where_nothing_else_tells(
    tmp_path: Path, language: str, files: dict[str, str], entry: str
) -> None:
    """The one at the program's top, and `index` for JavaScript and
    TypeScript without one. A language whose program starts at a main starts
    only a file that holds one."""
    folder = make_folder(tmp_path / "f", files)
    own = recipes.recipe(language)
    sources = [name for name in files if name.endswith(own.extensions)]
    assert (
        source_folder.find_entry(folder, sorted(sources), own, one_item=True) == entry
    )


@pytest.mark.parametrize(
    ("harness", "code", "message"),
    [
        (
            {"grader.py": GUARDED},
            {"main.py": GUARDED},
            'grader.py, main.py each hold if __name__ == "__main__". Take it out of the'
            " files that don't start, or ask the organisers to say which starts.",
        ),
        (
            {"grader.py": ""},
            {"main.py": ""},
            'no Python source holds if __name__ == "__main__". Ask the organisers to'
            " say which starts.",
        ),
    ],
)
def test_a_name_starts_nothing_in_a_program_of_several_items(
    tmp_path: Path, harness: dict[str, str], code: dict[str, str], message: str
) -> None:
    """A contestant's file named main beside an organiser's harness would
    otherwise start in the harness's place."""
    items = make_folder(tmp_path / "h", harness), make_folder(tmp_path / "c", code)
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare(items, tmp_path / "copy", "python", None)
    assert str(raised.value) == f"Unicon can't tell which file starts: {message}"


def test_only_the_entry_keeps_the_start_from_a_contestants_file(
    tmp_path: Path,
) -> None:
    """Which the README and the port's description tell organisers."""
    harness = make_folder(tmp_path / "h", {"checker.py": "import answer\n"})
    code = make_folder(tmp_path / "c", {"answer.py": GUARDED})

    def start(entry: str | None) -> str:
        copy = tmp_path / f"copy-{entry}"
        return source_folder.prepare((harness, code), copy, "python", entry).entry

    assert start(None) == "answer.py"
    assert start("checker.py") == "checker.py"


@pytest.mark.parametrize(
    ("files", "entry", "line"),
    [
        (
            {"a.py": 'if __name__ == "__main__": pass\n', "b.py": ""},
            "c.py",
            "c.py, the file to start from, is not a file of the program.",
        ),
        (
            {"a.py": "", "notes.txt": ""},
            "notes.txt",
            "notes.txt, the file to start from, is not a Python source file (.py).",
        ),
        (
            {
                "a.py": 'if __name__ == "__main__": pass\n',
                "b.py": 'if __name__ == "__main__": pass\n',
            },
            None,
            "Unicon can't tell which file starts: a.py, b.py each hold if __name__ =="
            ' "__main__". Name the starting file main.py, outside any folder, or'
            " send one file.",
        ),
        ({"main.py": ""}, "other.py", "other.py, the file to start from, is not"),
    ],
)
def test_an_entry_problem_is_a_compile_error(
    tmp_path: Path, files: dict[str, str], entry: str | None, line: str
) -> None:
    """A wrong or missing entry is the contestant's to fix: the log says how."""
    folder = make_folder(tmp_path / "folder", files)
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "python", entry)
    assert str(raised.value).startswith(line)


def test_the_items_of_a_program_are_put_in_one_folder(tmp_path: Path) -> None:
    """A folder item keeps its layout and a file item its own name, side by
    side, and the entry may name the file of any item, as a harness given
    beside the contestant's code."""
    harness = make_folder(
        tmp_path / "harness",
        {"grader.py": 'if __name__ == "__main__": pass\n', "lib/util.py": ""},
    )
    solution = tmp_path / "contestant" / "solution.py"
    solution.parent.mkdir()
    solution.write_text('if __name__ == "__main__": pass\n')
    copy = tmp_path / "copy"
    sources = source_folder.prepare((solution, harness), copy, "python", "grader.py")
    assert sources.files == ["grader.py", "lib/util.py", "solution.py"]
    assert sources.entry == "grader.py"
    assert (copy / "lib" / "util.py").is_file()


def test_two_items_holding_the_same_path_are_a_compile_error(tmp_path: Path) -> None:
    """A file item and a folder item may not both hold a path."""
    folder = make_folder(tmp_path / "folder", {"main.py": "", "lib/a.py": ""})
    alone = make_folder(tmp_path / "file", {"main.py": ""}) / "main.py"
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder, alone), tmp_path / "copy", "python", None)
    assert str(raised.value) == "two items of the program hold main.py"


def test_a_folder_that_cannot_be_copied_is_a_compile_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    def failed(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EACCES, "Permission denied")

    folder = make_folder(tmp_path / "folder", {"a.py": "", "b.py": ""})
    monkeypatch.setattr(shutil, "copyfile", failed)
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "python", "a.py")
    assert str(raised.value) == (
        "the program could not be copied to compile it: Permission denied"
    )


def test_a_full_disk_copying_the_folder_or_the_notebook_is_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step's disk is the machine's, so a write it has no room for ends
    the step, never as the contestant's compile error."""

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    folder = make_folder(tmp_path / "folder", {"a.py": "", "b.py": ""})
    monkeypatch.setattr(shutil, "copyfile", full)
    with pytest.raises(PrimitiveError, match="the step's disk is full: No space"):
        source_folder.prepare((folder,), tmp_path / "copy", "python", "a.py")
    monkeypatch.undo()
    notebook = notebook_of(("code", "print(1)\n"))
    folder = make_folder(tmp_path / "notebook", {"main.ipynb": notebook})
    monkeypatch.setattr(Path, "write_text", full)
    with pytest.raises(PrimitiveError, match="the step's disk is full: No space"):
        source_folder.prepare((folder,), tmp_path / "notebook-copy", "ipynb", None)


@pytest.mark.parametrize(
    ("files", "named"),
    [
        ({"anything.java": "public class Solution {}"}, "Solution.java"),
        ({"x.java": "package a.b;\nclass Helper {}"}, "Main.java"),
        ({"x.c": "int main(void) { return 0; }"}, "x.c"),
        ({"my prog.cpp": "int main() {}"}, "main.cpp"),
    ],
)
def test_the_one_file_of_a_folder_is_copied_under_the_name_it_compiles_as(
    tmp_path: Path, files: dict[str, str], named: str
) -> None:
    """Java under its public class's name, the others under their own name
    when it is plain."""
    folder = make_folder(tmp_path / "folder", files)
    language = {"java": "java", "c": "c", "cpp": "cpp"}[named.rsplit(".", 1)[1]]
    sources = source_folder.prepare((folder,), tmp_path / "copy", language, None)
    assert sources.files == sources.sources == [named]
    assert (tmp_path / "copy" / named).is_file()


def test_a_main_beside_the_entry_is_left_out_for_c_and_cpp(tmp_path: Path) -> None:
    """A second `main`, a test driver, is not given the compiler."""
    files, entry = FOLDERS["cpp"]
    folder = make_folder(tmp_path / "folder", files)
    sources = source_folder.prepare((folder,), tmp_path / "copy", "cpp", entry)
    assert sources.sources == ["solution.cpp", "src/twice.cc"]
    assert sources.files == sorted(files)


def test_a_python_folder_keeps_its_layout(tmp_path: Path) -> None:
    """Every file goes in with its path, and the entry imports from its own
    folder."""
    files, entry = FOLDERS["python"]
    start = packed(tmp_path, files, "python", entry)
    held = [name for name, _ in shared.plain_files(tmp_path / "unpacked")]
    assert held == sorted(files)
    assert run_python(start, "21\n") == "42\n"


def test_a_python_entry_runs_as_the_main_module(tmp_path: Path) -> None:
    """The entry sees itself as `__main__`, with its own path as `__file__`."""
    files = {
        "pkg/__init__.py": "",
        "pkg/helper.py": "VALUE = 7\n",
        "run.py": "import sys\nfrom pkg.helper import VALUE\n"
        'if __name__ == "__main__":\n'
        "    print(VALUE, __file__.endswith('/unpacked/run.py'),"
        " sys.modules['__main__'].__file__ == __file__)\n",
    }
    assert run_python(packed(tmp_path, files, "python"), "") == "7 True True\n"


def notebook_of(*cells: tuple[str, str | list[str]], **fields: Any) -> str:
    """A notebook of nbformat 4 holding `cells`, each its type and source."""
    document = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {"cell_type": kind, "metadata": {}, "source": source}
            | ({"outputs": [], "execution_count": None} if kind == "code" else {})
            for kind, source in cells
        ],
    }
    return json.dumps(document | fields)


THREE_CELLS = notebook_of(
    ("markdown", "# Doubling\nRead a number, print twice it."),
    ("code", ["import sys\n", "n = int(sys.stdin.readline())"]),
    ("code", "print(n * 2)"),
)


def test_a_notebook_runs_as_one_program(tmp_path: Path) -> None:
    """Its code cells, in order, are one Python file, packed as a Python
    program is; its markdown is passed over."""
    program = packed(tmp_path, {"double.ipynb": THREE_CELLS}, "ipynb")
    assert run_python(program, "21\n") == "42\n"


def test_a_notebooks_code_names_each_cell() -> None:
    assert notebook.notebook_code(THREE_CELLS, "double.ipynb") == (
        "# coding: utf-8\n# cell 2\nimport sys\nn = int(sys.stdin.readline())\n"
        "# cell 3\nprint(n * 2)\n"
    )


def test_a_notebook_is_checked_with_the_python_beside_it(tmp_path: Path) -> None:
    """The joined notebook comes first among the sources the check is
    given, then the folder's Python files; it imports the modules beside
    it."""
    files = {
        "work/run.ipynb": notebook_of(
            ("code", "from twice import twice\nprint(twice(int(input())))")
        ),
        "work/twice.py": "def twice(n):\n    return 2 * n\n",
        "notes.txt": "kept\n",
    }
    folder = make_folder(tmp_path / "folder", files)
    sources = source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)
    assert sources.sources == ["work/run.ipynb", "work/twice.py"]
    assert run_python(packed(tmp_path / "packed", files, "ipynb"), "4\n") == "8\n"


def test_the_outputs_a_notebook_holds_are_passed_over(tmp_path: Path) -> None:
    text = json.loads(THREE_CELLS)
    text["cells"][2]["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": ["%pip install x\n"]}
    ]
    program = packed(tmp_path, {"double.ipynb": json.dumps(text)}, "ipynb")
    assert run_python(program, "5\n") == "10\n"


@pytest.mark.parametrize(
    ("cell", "shown"),
    [
        ("%pip install numpy", "%pip install numpy"),
        ("import os\n!ls -la", "!ls -la"),
        ("%%time\nx = 1", "%%time"),
        ("for i in range(2):\n    %time f(i)", "%time f(i)"),
        ("a = 1\x0cb = 2\nc = 3\n%who", "%who"),
    ],
)
def test_a_magic_is_a_compile_error_naming_its_cell(
    tmp_path: Path, cell: str, shown: str
) -> None:
    """There is no IPython when the program runs, so a magic or a shell
    command could not run there."""
    text = notebook_of(("markdown", "intro"), ("code", cell), ("code", "print(1)"))
    folder = make_folder(tmp_path / "folder", {"run.ipynb": text})
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)
    assert str(raised.value) == (
        f"cell 2 of the notebook run.ipynb runs {shown!r}, which only IPython"
        " runs; there is none when the program runs"
    )


@pytest.mark.parametrize(
    "cell",
    [
        'print("%d" % 3)',
        "x = (10\n     % 3)\nprint(x)",
        'text = """\n!not a command\n%neither\n"""\nprint(len(text))',
        "# !ls in a comment\nprint(1)",
    ],
)
def test_a_percent_or_bang_python_reads_is_no_magic(tmp_path: Path, cell: str) -> None:
    folder = make_folder(
        tmp_path / "folder", {"run.ipynb": notebook_of(("code", cell))}
    )
    source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)


@pytest.mark.parametrize(
    "cell",
    [
        "print(1)\n\n\ré",
        "x = 1\n\r\n\ré = 2\n",
        "(",
        '"""',
        "\0",
        "if x:\n        a\n    b",
        "if x:\n        a\n\tb",
    ],
)
def test_a_cell_python_cannot_read_as_tokens_is_left_to_the_compile(
    tmp_path: Path, cell: str
) -> None:
    folder = make_folder(
        tmp_path / "folder", {"run.ipynb": notebook_of(("code", cell))}
    )
    source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("{", "the notebook run.ipynb is not valid JSON"),
        ("[]", "the notebook run.ipynb is not a notebook of format 4"),
        (
            json.dumps({"nbformat": 3, "worksheets": []}),
            "the notebook run.ipynb is not a notebook of format 4",
        ),
        (
            json.dumps({"nbformat": 4, "cells": {}}),
            "the notebook run.ipynb is not a notebook of format 4",
        ),
        (
            notebook_of(("code", "print(1)"), ("code", 7)),  # type: ignore[arg-type]
            "cell 2 of the notebook run.ipynb has no source text",
        ),
        (
            notebook_of(("code", "print('\ud83d')")),
            "cell 1 of the notebook run.ipynb holds text that is not Unicode",
        ),
    ],
)
def test_a_notebook_that_is_not_one_is_a_compile_error(
    tmp_path: Path, text: str, line: str
) -> None:
    """What a contestant uploads is theirs, so a broken notebook is an outcome,
    never an `error`."""
    folder = make_folder(tmp_path / "folder", {"run.ipynb": text})
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)
    assert str(raised.value) == line


def test_two_notebooks_need_the_entry_named(tmp_path: Path) -> None:
    files = {
        "a.ipynb": notebook_of(("code", "print('a')")),
        "b.ipynb": notebook_of(("code", "print('b')")),
    }
    folder = make_folder(tmp_path / "folder", files)
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)
    assert str(raised.value) == (
        "Unicon can't tell which file starts: the program holds 2 notebooks."
        " Name the starting file main.ipynb, outside any folder, or send one file."
    )
    assert run_python(packed(tmp_path / "named", files, "ipynb", "b.ipynb"), "") == (
        "b\n"
    )


def test_a_notebook_saved_with_a_byte_order_mark_runs(tmp_path: Path) -> None:
    program = packed(tmp_path, {"double.ipynb": "﻿" + THREE_CELLS}, "ipynb")
    assert run_python(program, "4\n") == "8\n"


def test_a_coding_line_in_the_first_cell_does_not_change_how_it_is_read(
    tmp_path: Path,
) -> None:
    """The joined file is UTF-8 and says so on its first line, so a cell's
    `# -*- coding: latin-1 -*-`, its second, is passed over."""
    code = "# -*- coding: latin-1 -*-\nprint('café')"
    program = packed(tmp_path, {"run.ipynb": notebook_of(("code", code))}, "ipynb")
    assert run_python(program, "") == "café\n"


def test_a_notebook_that_is_not_utf_8_is_a_compile_error(tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "run.ipynb").write_bytes(
        notebook_of(("code", "print('x')")).encode() + b"\xff"
    )
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)
    assert str(raised.value) == "the notebook run.ipynb is not UTF-8 text"


def test_a_notebook_over_32_mb_is_refused_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = notebook_of(("code", "print(1)"))
    monkeypatch.setattr(notebook, "BINARY_LIMIT", len(text) - 1)
    folder = make_folder(tmp_path / "folder", {"run.ipynb": text})
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "ipynb", None)
    assert str(raised.value) == "the notebook run.ipynb is larger than 32 MB"


def test_a_cell_that_is_not_an_object_is_passed_over() -> None:
    text = json.loads(notebook_of(("code", "print(1)")))
    text["cells"].insert(0, "stray")
    assert (
        notebook.notebook_code(json.dumps(text), "run.ipynb")
        == "# coding: utf-8\n# cell 2\nprint(1)\n"
    )


def test_the_cache_key_is_the_compile_and_nothing_else(tmp_path: Path) -> None:
    """Two folders that prepare to the same copy share a key, as one file
    whose name could be an option and one already named `main.py`; a
    change to a file's bytes, its path, the entry, the toolchain, the
    locked environment's fingerprint or the packages the task asked for by
    name does not, though their order does not count."""

    def key_of(
        files: dict[str, str],
        tools: str = "t",
        entry: str | None = None,
        fingerprint: str = "a" * 64,
        packages: tuple[str, ...] = (),
        edition: str | None = None,
    ) -> str:
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        folder = make_folder(root / "folder", files)
        sources = source_folder.prepare((folder,), root / "copy", "python", entry)
        return cache.key(
            tools,
            "python",
            sources,
            root / "copy",
            fingerprint,
            list(packages),
            edition,
        )

    files = {"a.py": 'if __name__ == "__main__": pass\n', "b.py": "x = 1\n"}
    first = key_of(files)
    assert key_of({"-o.py": "print(1)\n"}) == key_of({"main.py": "print(1)\n"})
    assert key_of(files | {"b.py": "x = 2\n"}) != first
    assert key_of({"a.py": files["a.py"], "c/b.py": files["b.py"]}) != first
    assert key_of(files, entry="b.py") != first
    named_main = {"main.py": "", "b.py": ""}
    assert key_of(named_main) == key_of(named_main, entry="main.py")
    assert key_of(named_main) != key_of(named_main, entry="b.py")
    assert key_of(files, tools="u") != first
    assert key_of(files, fingerprint="b" * 64) != first
    gmock = key_of(files, packages=("gmock",))
    both = key_of(files, packages=("gtest", "gmock"))
    assert len({first, gmock, both}) == 3
    assert key_of(files, packages=("gmock", "gtest")) == both
    assert key_of(files, edition="2021") != key_of(files, edition="2024")


def test_a_compile_the_cache_holds_assembles_no_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A compile found under its key, which the lock's fingerprint makes,
    is taken without assembling the toolchain folder it was compiled in."""
    machine = tmp_path / "cache"
    machine.mkdir()
    monkeypatch.setattr(cache, "CACHE", machine)
    (tmp_path / "toolchain").write_text("tools\n")
    monkeypatch.setattr(cache, "TOOLCHAIN", tmp_path / "toolchain")

    def unassembled(*_: object) -> None:
        raise AssertionError("a compile the cache holds assembled its toolchain")

    monkeypatch.setattr(environment, "assembled", unassembled)
    folder = make_folder(tmp_path / "folder", {"main.cpp": "int main() {}\n"})
    sources = source_folder.prepare((folder,), tmp_path / "copy", "cpp", None)
    key = cache.key("tools", "cpp", sources, tmp_path / "copy", "a" * 64, [], None)
    cache.store_program(key, "compile_error", "cached log\n", None)
    toolchain = Toolchain(tmp_path, bare())
    built = build.build((folder,), "cpp", None, tmp_path / "work", toolchain=toolchain)
    assert built == build.Built("cached log\n", None)
    assert toolchain.environment is None


def test_a_changed_fingerprint_of_the_same_language_compiles_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same source, its language's lock changed, is a miss: it is
    compiled again in the new toolchain and stored beside the first. So is
    a lock of the same fingerprint asking for other packages by name,
    which link the program with other flags."""
    machine = tmp_path / "cache"
    machine.mkdir()
    monkeypatch.setattr(cache, "CACHE", machine)
    (tmp_path / "toolchain").write_text("tools\n")
    monkeypatch.setattr(cache, "TOOLCHAIN", tmp_path / "toolchain")

    def assembled(root: Path, lock: environment.Lock) -> Path:
        return tmp_path / lock.fingerprint

    compiled_in: list[Path] = []

    def compiled(
        sources: shared.Sources,
        copy: Path,
        language: str,
        work: Path,
        toolchain: Toolchain,
    ) -> build.Built:
        env = toolchain.folder()
        compiled_in.append(env)
        return build.Built(f"compiled in {env.name}\n", None)

    monkeypatch.setattr(environment, "assembled", assembled)
    monkeypatch.setattr(build, "compile_sources", compiled)
    folder = make_folder(tmp_path / "folder", {"main.cpp": "int main() {}\n"})

    def built(
        fingerprint: str, work: str, packages: tuple[str, ...] = ()
    ) -> build.Built:
        lock = bare(fingerprint, packages=[*packages])
        toolchain = Toolchain(tmp_path, lock)
        return build.build((folder,), "cpp", None, tmp_path / work, toolchain=toolchain)

    assert built("a" * 64, "first").log == f"compiled in {'a' * 64}\n"
    assert built("a" * 64, "again").log == f"compiled in {'a' * 64}\n"
    assert built("b" * 64, "changed").log == f"compiled in {'b' * 64}\n"
    assert built("a" * 64, "gtest", ("gtest",)).log == f"compiled in {'a' * 64}\n"
    assert compiled_in == [tmp_path / name for name in ("a" * 64, "b" * 64, "a" * 64)]
    assert len(list((machine / "programs").iterdir())) == 3


@pytest.fixture
def machine_cache(boxes: None) -> Iterator[Path]:
    """The machine's cache at `/cache`, the programs in it removed after."""
    (cache.CACHE / "programs").mkdir(parents=True, exist_ok=True)
    try:
        yield cache.CACHE
    finally:
        shutil.rmtree(cache.CACHE / "programs")


@pytest.fixture
def compile_box(boxes: None) -> Iterator[box.Box]:
    """The step set up and the compile box made, as `build` makes it."""
    box.set_up_step(box.box_users(), box.step_memory_kb())
    with box.fresh_box(build.COMPILE_BOX, build.COMPILE_BOX_KB) as made:
        (made.folder / "out").mkdir()
        (made.folder / "out").chmod(0o1777)
        yield made


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """An empty prepared copy of a source folder."""
    made = tmp_path / "copy"
    made.mkdir()
    return made


def compile_step(
    work: Path,
    source: str | dict[str, str],
    language: str,
    entry: str | None = None,
    runs: tuple[str, ...] = ("main-1",),
) -> dict[str, dict[str, Any]]:
    """Run exec over a batch of the build form, each item compiling the
    one source folder `1/source/` of the task, and return each item's
    outputs by run."""
    write_source(work / TASK / "1" / "source", source, language)
    inputs: dict[str, Any] = {"source": [Task("1/source/")], "language": language}
    if entry is not None:
        inputs["entry"] = entry
    batch = [(run, dict(inputs)) for run in runs]
    attach(work, batch)
    write_step(work, batch)
    assert stepped(work) == 0
    result = json.loads((work / "outputs.json").read_text(encoding="utf-8"))
    assert "error" not in result, result
    return {entry["run"]: entry["outputs"] for entry in result["batch"]}


PYTHON = os.path.realpath(sys.executable)
"""The image's interpreter, which the box sees under `/usr`."""
PLAIN = recipes.recipe("python")
MB = 256 * 1024
"""A compile box's memory for the tools a test runs in it."""
"""A recipe of the compile limits every language but Kotlin has, and no
compile environment of its own."""


def test_the_log_is_cut_at_its_limit(compile_box: box.Box, copy: Path) -> None:
    command = [PYTHON, "-c", "import sys; sys.stdout.write('e' * 300000)"]
    tool = build.run_tool(compile_box, command, copy, folder_for("python"), PLAIN, MB)
    assert tool.ok
    assert tool.log.startswith("e" * shared.LOG_LIMIT + "\n[compile log cut at")
    assert f"{300000 - shared.LOG_LIMIT} more bytes left out" in tool.log


def test_the_log_holds_no_nul(compile_box: box.Box, copy: Path) -> None:
    """A compiler quotes the source, and the backend keeps no text with a
    NUL."""
    command = [PYTHON, "-c", "print('let a = \\0;')"]
    tool = build.run_tool(compile_box, command, copy, folder_for("python"), PLAIN, MB)
    assert tool.log == "let a = \N{REPLACEMENT CHARACTER};\n"


def test_a_compiler_that_runs_too_long_is_stopped(
    compile_box: box.Box, copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build, "COMPILE_SECONDS", 1)
    command = [
        PYTHON,
        "-c",
        "import time; print('started', flush=True); time.sleep(30)",
    ]
    tool = build.run_tool(compile_box, command, copy, folder_for("python"), PLAIN, MB)
    assert not tool.ok
    assert (
        tool.log == "started\n\ncompiling took longer than 1 seconds and was stopped\n"
    )


def test_a_compiler_over_its_memory_is_stopped(
    compile_box: box.Box, copy: Path
) -> None:
    """A compile is held to its recipe's compile memory."""
    command = [PYTHON, "-c", "x = bytearray(256 << 20)"]
    tool = build.run_tool(
        compile_box, command, copy, folder_for("python"), PLAIN, 64 * 1024
    )
    assert not tool.ok
    assert tool.log.endswith(
        "\ncompiling took more than 64 MB of memory and was stopped\n"
    )


def test_a_compiler_writing_a_file_over_the_limit_is_stopped(
    compile_box: box.Box, copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build, "BINARY_LIMIT", 1024 * 1024)
    command = [
        PYTHON,
        "-c",
        "import signal; signal.signal(signal.SIGXFSZ, signal.SIG_DFL);"
        " open('/tmp/big', 'wb').write(bytes(2 << 20))",
    ]
    tool = build.run_tool(compile_box, command, copy, folder_for("python"), PLAIN, MB)
    assert not tool.ok
    assert tool.log.endswith(shared.TOO_LARGE)


def test_a_command_line_too_long_to_start_is_a_compile_error(
    compile_box: box.Box, copy: Path
) -> None:
    """Paths the contestant chose can make a command too long for the system."""
    command = [PYTHON, "-c", "pass", "x" * (256 * 1024)]
    tool = build.run_tool(compile_box, command, copy, folder_for("python"), PLAIN, MB)
    assert not tool.ok
    assert tool.log == "the source folder's paths are too long to compile\n"


def test_the_compiler_reads_the_source_and_cannot_change_it(
    compile_box: box.Box, copy: Path
) -> None:
    """The prepared copy is the compiler's working directory, bound
    read-only, so not even a copy anyone may write changes."""
    copy.chmod(0o777)
    (copy / "main.c").write_text("int main(void) { return 0; }\n")
    (copy / "main.c").chmod(0o666)
    command = [
        PYTHON,
        "-c",
        "import os; print(os.getcwd(), open('main.c').read().strip(), flush=True);"
        " open('main.c', 'a')",
    ]
    tool = build.run_tool(compile_box, command, copy, folder_for("python"), PLAIN, MB)
    assert not tool.ok
    assert tool.log.startswith("/source int main(void) { return 0; }\n")
    assert "Read-only file system" in tool.log
    assert (copy / "main.c").read_text() == "int main(void) { return 0; }\n"


@pytest.mark.parametrize("language", ["c", "cpp", "java", "python"])
def test_each_language_compiles_a_folder(
    boxes: None, tmp_path: Path, language: str
) -> None:
    """A folder of nested sources gives one program, in the build form."""
    files, entry = FOLDERS[language]
    outputs = compile_step(tmp_path, files, language, entry)
    assert outputs == {"main-1": {"log": "", "outcome": "finished"}}


@pytest.mark.parametrize("language", ["c", "cpp", "java", "python"])
def test_a_source_that_does_not_compile_is_a_compile_error(
    boxes: None, tmp_path: Path, language: str
) -> None:
    """The compiler's message is the log, and every item gives it."""
    name, text, expected = BROKEN[language]
    outputs = compile_step(tmp_path, {name: text}, language, runs=("a", "b"))
    assert outputs["a"] == outputs["b"]
    assert outputs["a"]["outcome"] == "compile_error"
    assert expected in outputs["a"]["log"]


def test_a_program_whose_items_clash_is_a_compile_error(
    boxes: None, tmp_path: Path
) -> None:
    """Two items of `source` holding the same name end the build as
    `compile_error`, with the name in the log."""
    write_source(tmp_path / TASK / "1" / "source", "print(1)\n", "python")
    (tmp_path / TASK / "2").mkdir()
    (tmp_path / TASK / "2" / "main.py").write_text("print(2)\n")
    program = [Task("1/source/"), Task("2/main.py")]
    runs = [("alone", {"source": program, "language": "python"})]
    attach(tmp_path, runs)
    write_step(tmp_path, runs, batched=False)
    assert stepped(tmp_path) == 0
    result = json.loads((tmp_path / "outputs.json").read_text())
    assert result["outputs"]["outcome"] == "compile_error"
    assert "two items of the program hold main.py" in result["outputs"]["log"]


def test_a_build_given_alone_is_answered_alone(boxes: None, tmp_path: Path) -> None:
    """A step the backend does once gives no value per run, and exec answers
    with its outputs alone."""
    write_source(tmp_path / TASK / "1" / "source", "print(1)\n", "python")
    runs = [("alone", {"source": [Task("1/source/")], "language": "python"})]
    attach(tmp_path, runs)
    write_step(tmp_path, runs, batched=False)
    assert stepped(tmp_path) == 0
    result = json.loads((tmp_path / "outputs.json").read_text(encoding="utf-8"))
    assert result == {
        "schema_version": 6,
        "outputs": {"log": "", "outcome": "finished"},
    }


def test_every_python_source_is_checked(boxes: None, tmp_path: Path) -> None:
    """A broken file the entry never imports is still a compile error."""
    files = {"main.py": "print(1)\n", "unused/broken.py": "def f(:\n"}
    outputs = compile_step(tmp_path, files, "python", "main.py")
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "broken.py" in outputs["main-1"]["log"]


def test_a_broken_module_beside_a_notebook_fails_the_compile(
    boxes: None, tmp_path: Path
) -> None:
    files = {"run.ipynb": notebook_of(("code", "print(1)")), "helper.py": "def f(:\n"}
    outputs = compile_step(tmp_path, files, "ipynb")
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "helper.py" in outputs["main-1"]["log"]


def test_a_syntax_error_in_a_cell_names_the_notebook(
    boxes: None, tmp_path: Path
) -> None:
    text = notebook_of(("code", "x = 1"), ("code", "print(x"))
    outputs = compile_step(tmp_path, {"run.ipynb": text}, "ipynb")
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "run.ipynb" in outputs["main-1"]["log"]
    assert "was never closed" in outputs["main-1"]["log"]


def test_java_with_no_class_to_run_is_a_compile_error(
    boxes: None, tmp_path: Path
) -> None:
    """The jar runs the entry's class; an entry that declares none looks for
    `Main`, and the log says it is not there."""
    files = {
        "A.java": "class A { public static void main(String[] a) {} }\n",
        "B.java": "// nothing here yet\n",
    }
    outputs = compile_step(tmp_path, files, "java", "B.java")
    assert outputs["main-1"] == {
        "log": "javac wrote no class Main to run\n",
        "outcome": "compile_error",
    }


def test_a_program_over_the_limit_is_a_compile_error(
    boxes: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder program and a jar are written by exec, so their size is
    checked once written."""
    monkeypatch.setattr(build, "BINARY_LIMIT", 100)
    outputs = compile_step(tmp_path, "print(1)\n" * 100, "python")
    assert outputs["main-1"] == {"log": shared.TOO_LARGE, "outcome": "compile_error"}


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "/cache/programs/x", f"{box.BOX_ROOT}/x", "/work/x"]
)
def test_the_compiler_cannot_read_outside_its_box(
    machine_cache: Path, tmp_path: Path, path: str
) -> None:
    """A source naming a file of the container, the machine's cache, the
    folder every box is made in or the working directory finds nothing
    there, though each is there."""
    secrets = [machine_cache / "programs" / "x", box.BOX_ROOT / "x"]
    secrets.append(tmp_path / "x")
    for secret in secrets:
        secret.write_text("secret\n")
    text = f'#include "{path.replace("/work", str(tmp_path))}"\n'
    text += "int main(void) { return 0; }\n"
    try:
        outputs = compile_step(tmp_path, text, "c")
    finally:
        (box.BOX_ROOT / "x").unlink()
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "No such file or directory" in outputs["main-1"]["log"]
    assert "secret" not in outputs["main-1"]["log"]


@pytest.mark.parametrize("path", ["/proc/1/environ", "/proc/self/environ"])
def test_the_compiler_reads_nothing_of_the_steps_environment(
    machine_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The step's environment reaches no compile: a source including a
    process's environment is told none of it, the compiler's own being
    empty in its box."""
    monkeypatch.setenv("UNICON_DATA_TOKEN", "secret-token")
    text = f'#include "{path}"\nint main(void) {{ return 0; }}\n'
    outputs = compile_step(tmp_path, text, "c")
    assert "secret-token" not in json.dumps(outputs)


def test_a_second_compile_of_the_same_source_comes_from_the_cache(
    machine_cache: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The second step compiles nothing, and gets the same outputs."""
    name, text = SOURCES["c"]
    first = compile_step(tmp_path / "first", {name: text}, "c")
    assert "exec: compiled the c source" in capsys.readouterr().err
    (stored,) = (machine_cache / "programs").iterdir()
    key = stored.name
    assert (stored / "program").stat().st_mode & 0o777 == cache.PROGRAM_MODE
    assert json.loads((stored / "result.json").read_text())["outcome"] == "finished"
    second = compile_step(tmp_path / "second", {name: text}, "c")
    said = capsys.readouterr().err
    assert f"exec: took the compiled program {key} from the cache" in said
    assert "exec: compiled" not in said
    assert second == first


def test_a_compile_error_is_cached_with_its_log(
    machine_cache: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name, text, _ = BROKEN["c"]
    first = compile_step(tmp_path / "first", {name: text}, "c")
    capsys.readouterr()
    second = compile_step(tmp_path / "second", {name: text}, "c")
    assert "from the cache" in capsys.readouterr().err
    assert second == first
    assert first["main-1"]["outcome"] == "compile_error"


@pytest.mark.parametrize("damage", ["program", "result", "link"])
def test_a_cached_compile_that_is_not_whole_is_compiled_again(
    machine_cache: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    """A folder of the cache that does not hold what it says is removed,
    compiled again and stored again."""
    name, text = SOURCES["c"]
    compile_step(tmp_path / "first", {name: text}, "c")
    (stored,) = (machine_cache / "programs").iterdir()
    key = stored.name
    program = stored / "program"
    if damage == "program":
        program.chmod(0o644)
        program.write_bytes(b"\x7fELF not this one")
    elif damage == "result":
        (stored / "result.json").write_text("{")
    else:
        program.unlink()
        program.symlink_to("/etc/passwd")
    capsys.readouterr()
    outputs = compile_step(tmp_path / "second", {name: text}, "c")
    said = capsys.readouterr().err
    assert f"exec: the cached compile {key} is not whole" in said
    assert "exec: compiled the c source" in said
    assert outputs == {"main-1": {"log": "", "outcome": "finished"}}
    assert not program.is_symlink()
    sha256 = json.loads((stored / "result.json").read_text())["program_sha256"]
    assert cache.file_sha256(program) == sha256


def test_a_step_without_the_machines_cache_is_a_fault(
    boxes: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cache, "CACHE", tmp_path / "no-cache")
    write_source(tmp_path / TASK / "source", "print(1)\n", "python")
    runs = [("alone", {"source": [Task("source/")], "language": "python"})]
    attach(tmp_path, runs)
    write_step(tmp_path, runs, batched=False)
    assert stepped(tmp_path) == 0
    result = json.loads((tmp_path / "outputs.json").read_text())
    assert result == {
        "schema_version": 6,
        "error": f"the machine's cache at {tmp_path}/no-cache could not be locked: "
        "No such file or directory",
    }


def test_a_compile_stopped_at_a_limit_is_not_cached(
    machine_cache: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A busy machine can stop a compile another would finish, so the next
    step compiles again rather than read the stop from the cache. So little
    memory stops it at that limit or, reading its own files again and again,
    at the time limit."""
    monkeypatch.setattr(build, "build_memory_kb", lambda language: 8 * 1024)
    name, text = SOURCES["cpp"]
    outputs = compile_step(tmp_path / "first", {name: text}, "cpp")
    assert outputs["main-1"]["log"].endswith(" and was stopped\n")
    assert list((machine_cache / "programs").iterdir()) == []
    capsys.readouterr()
    compile_step(tmp_path / "second", {name: text}, "cpp")
    assert "exec: compiled the cpp source" in capsys.readouterr().err


def test_a_cached_compile_missing_its_program_is_compiled_again(
    machine_cache: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name, text = SOURCES["c"]
    compile_step(tmp_path / "first", {name: text}, "c")
    (stored,) = (machine_cache / "programs").iterdir()
    (stored / "program").unlink()
    capsys.readouterr()
    outputs = compile_step(tmp_path / "second", {name: text}, "c")
    said = capsys.readouterr().err
    assert f"exec: the cached compile {stored.name} is not whole" in said
    assert outputs == {"main-1": {"log": "", "outcome": "finished"}}
    assert (stored / "program").is_file()


def test_a_program_left_as_a_link_is_no_program(
    compile_box: Path, tmp_path: Path
) -> None:
    """What the compiler leaves in `/box/out` is the box user's; a link
    there is read as no program, never followed."""
    out = box.BOX_ROOT / str(build.COMPILE_BOX) / "box" / "out"
    (out / "program").symlink_to("/etc/passwd")
    sources = shared.Sources(["main.c"], ["main.c"], "main.c")
    lock = bare()
    this = recipes.Compile(sources, compile_box, out, tmp_path, lock, 64)
    tool = build.take_program(
        build.Tool(0, ""), recipes.recipe("c"), this, tmp_path / "program"
    )
    assert tool == build.Tool(1, "the compiler wrote no program\n")
    assert not (tmp_path / "program").exists()


@pytest.mark.parametrize("language", ["python", "c"])
def test_a_program_that_cannot_be_written_is_a_compile_error_but_on_a_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    """The folder is the contestant's, so packing or taking its program failing
    is theirs too, but a write the step's disk has no room for is the
    step's error."""
    raised = OSError(errno.EFBIG, "File too large")

    def failed(*args: object) -> None:
        raise raised

    monkeypatch.setattr(recipes, "write_folder", failed)
    monkeypatch.setattr(recipes, "copy_plain", failed)
    name = "main.py" if language == "python" else "main.c"
    folder = make_folder(tmp_path / "folder", {name: "int main() {}\n"})
    sources = source_folder.prepare((folder,), tmp_path / "copy", language, None)
    (tmp_path / "out").mkdir()
    (tmp_path / "out/program").write_bytes(b"program")

    lock = bare()
    this = recipes.Compile(
        sources, tmp_path / "copy", tmp_path / "out", tmp_path, lock, 64
    )

    def taken() -> build.Tool:
        return build.take_program(
            build.Tool(0, ""), recipes.recipe(language), this, tmp_path / "program"
        )

    log = (
        shared.TOO_LARGE if language == "python" else "the compiler wrote no program\n"
    )
    assert taken() == build.Tool(1, log)
    raised = OSError(errno.ENOSPC, "No space left on device")
    with pytest.raises(PrimitiveError, match="the step's disk is full: No space"):
        taken()


def test_a_full_disk_anywhere_is_written_as_the_steps_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write the step's disk has no room for, wherever exec makes it,
    ends the step with its error in `outputs.json`, which the harness
    takes as a `system_error`, rather than crash exec, what exec
    wrote for the runs removed first to make room for it; any other
    failure of exec's own still crashes it."""
    from exec import main as entry

    raised = OSError(errno.ENOSPC, "No space left on device")

    def failed(root: Path, items: object) -> None:
        raise raised

    monkeypatch.setattr(entry, "run_batch", failed)
    monkeypatch.setattr("exec.leftovers.clear", lambda: None)
    monkeypatch.setattr(cache, "exclusive", contextlib.nullcontext)
    (tmp_path / "out/1").mkdir(parents=True)
    (tmp_path / "out/1/output").write_text("a run's output")
    (tmp_path / "compile-left").mkdir()
    (tmp_path / "in").mkdir()
    (tmp_path / "in/kept").write_text("the harness's")
    assert entry.run(tmp_path, []) == 0
    assert json.loads((tmp_path / "outputs.json").read_text()) == {
        "schema_version": SCHEMA_VERSION,
        "error": "the step's disk is full: No space left on device",
    }
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "in",
        "out",
        "outputs.json",
    ]
    assert list((tmp_path / "out").iterdir()) == []
    raised = OSError(errno.EIO, "Input/output error")
    with pytest.raises(OSError, match="Input/output error"):
        entry.run(tmp_path, [])


def test_a_source_over_32_mb_is_refused_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """exec reads a source whole to find the entry, so one that could make
    no program is the contestant's to fix, never exec's memory."""
    monkeypatch.setattr(shared, "BINARY_LIMIT", 10)
    folder = make_folder(
        tmp_path / "folder", {"a.c": "int x;\n", "b.c": "int y;\n" * 2}
    )
    with pytest.raises(shared.CompileError) as raised:
        source_folder.prepare((folder,), tmp_path / "copy", "c", None)
    assert str(raised.value) == "the source file b.c is larger than 32 MB"


def test_a_jvm_compilers_heap_is_half_its_build_memory(tmp_path: Path) -> None:
    """javac's and kotlinc's heaps are half the box their language's build
    figure gives them, the rest the JVM's own, so a large compile collects
    garbage rather than being killed at the box's limit."""
    sources = shared.Sources(["Main.java"], ["Main.java"], "Main.java")
    heaps = {}
    for name in ("java", "kotlin"):
        own = recipes.recipe(name)
        memory_mb = recipes.build_memory_kb(name) // 1024
        this = recipes.Compile(sources, tmp_path, tmp_path, tmp_path, bare(), memory_mb)
        heaps[name] = [arg for arg in own.command(this) or [] if "-Xmx" in arg]
    assert heaps == {"java": ["-J-Xmx128m"], "kotlin": ["-J-Xmx800m"]}


def test_the_declaration_lists_the_languages_the_recipes_hold() -> None:
    """Else run `scripts/write_languages.py`."""
    text = write_languages.DECLARATION.read_text()
    assert text == write_languages.written(text)
    for recipe in recipes.RECIPES.values():
        assert {recipe.uses, recipe.companion} <= {None, *recipes.RECIPES}
        assert bool(recipe.tool and recipe.versions) != bool(recipe.uses)


def test_the_declaration_says_how_each_language_starts_compiles_and_runs() -> None:
    """In its recipe's own words, so a change there that is not written to the
    declaration fails the test above."""
    declared = yaml.safe_load(write_languages.DECLARATION.read_text())["languages"]
    assert declared["cpp"]["compile"].startswith("g++ -x c++ -std=gnu++20 ")
    assert "-Xmx<memory_limit>m" in declared["java"]["run"].split()
    assert declared["java"]["start"] == {
        "endings": [".java"],
        "mark": "void main",
        "needs_mark": True,
        "names": ["main"],
    }
    assert declared["javascript"]["start"]["names"] == ["main", "index"]
    assert [name for name, each in declared.items() if "compile" not in each] == ["r"]


def test_a_released_language_is_never_dropped_or_renamed() -> None:
    """A contest that uses a language exec no longer lists cannot be opened.
    Add a language here once a release has it; never take one out."""
    released = {
        *("c", "cpp", "java", "python", "ipynb"),  # v2.0.0
        *("kotlin", "javascript", "typescript", "csharp"),  # v5.0.0
        *("rust", "r", "ruby"),
    }
    declared = yaml.safe_load(write_languages.DECLARATION.read_text())["languages"]
    assert released <= set(declared)
