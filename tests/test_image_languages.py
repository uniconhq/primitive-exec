"""Each language exec 4 added, and a package of each source, run in the
image as a step runs them.

Each language's program reads a mode from standard input: `double`
prints twice the number after it, `wrong` one less, the answer a checker
would refuse, which exec still runs to the end as `finished`; `spin`
runs past its time and `grow` past its memory; `crash` exits 3, which
ends `crashed`, as Kotlin's exception does.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from support import (
    RunImage,
    batch_inputs,
    batch_ports,
    by_run,
    printed,
    write_step,
)

pytestmark = pytest.mark.image

KOTLIN = """
fun main() {
    val parts = java.io.File("/data/input").readText().trim().split(" ")
    when (parts[0]) {
        "double" -> println(parts[1].toLong() * 2)
        "wrong" -> println(parts[1].toLong() * 2 - 1)
        "spin" -> { var x = 0L; while (true) { x += 1 } }
        "grow" -> {
            val kept = ArrayList<LongArray>()
            while (true) kept.add(LongArray(1 shl 17) { 1L })
        }
        "crash" -> throw IllegalStateException("crashed")
    }
}
"""
JAVASCRIPT = """
const [mode, value] = require("fs")
  .readFileSync("/data/input", "utf8")
  .trim()
  .split(/\\s+/);
if (mode === "double") console.log(2 * Number(value));
else if (mode === "wrong") console.log(2 * Number(value) - 1);
else if (mode === "spin") for (;;) {}
else if (mode === "grow") {
  const kept = [];
  for (;;) kept.push(Buffer.alloc(1 << 20, 1));
} else if (mode === "crash") process.exit(3);
"""
TYPESCRIPT = """
import { readFileSync } from "node:fs";

const given: string = readFileSync("/data/input", "utf8");
const [mode, value]: string[] = given.trim().split(/\\s+/);
const kept: Buffer[] = [];
if (mode === "double") console.log(2 * Number(value));
else if (mode === "wrong") console.log(2 * Number(value) - 1);
else if (mode === "spin") for (;;) {}
else if (mode === "grow") for (;;) kept.push(Buffer.alloc(1 << 20, 1));
else if (mode === "crash") process.exit(3);
"""
CSHARP = """
using System;
using System.Collections.Generic;

class Program
{
    static void Main()
    {
        var parts = System.IO.File.ReadAllText("/data/input").Trim().Split(' ');
        var kept = new List<byte[]>();
        switch (parts[0])
        {
            case "double": Console.WriteLine(long.Parse(parts[1]) * 2); break;
            case "wrong": Console.WriteLine(long.Parse(parts[1]) * 2 - 1); break;
            case "spin": for (long x = 0; ; x++) { }
            case "grow":
                while (true)
                {
                    var block = new byte[1 << 20];
                    Array.Fill(block, (byte)1);
                    kept.Add(block);
                }
            case "crash": Environment.Exit(3); break;
        }
    }
}
"""
RUST = """
fn main() {
    let input = std::fs::read_to_string("/data/input").unwrap();
    let parts: Vec<&str> = input.split_whitespace().collect();
    let value = || parts[1].parse::<i64>().unwrap();
    match parts[0] {
        "double" => println!("{}", value() * 2),
        "wrong" => println!("{}", value() * 2 - 1),
        "spin" => {
            let mut x: u64 = 0;
            loop {
                x = std::hint::black_box(x.wrapping_add(1));
            }
        }
        "grow" => {
            let mut kept = Vec::new();
            loop {
                kept.push(vec![1u8; 1 << 20]);
            }
        }
        "crash" => std::process::exit(3),
        _ => {}
    }
}
"""
R = """
parts <- strsplit(trimws(readLines("/data/input", n = 1)), " ")[[1]]
mode <- parts[1]
if (mode == "double") {
  cat(as.numeric(parts[2]) * 2, "\\n", sep = "")
} else if (mode == "wrong") {
  cat(as.numeric(parts[2]) * 2 - 1, "\\n", sep = "")
} else if (mode == "spin") {
  repeat {}
} else if (mode == "grow") {
  kept <- list()
  repeat kept[[length(kept) + 1]] <- rep(1, 2^17)
} else if (mode == "crash") {
  quit(status = 3)
}
"""
RUBY = """
mode, value = File.read("/data/input").split
case mode
when "double" then puts value.to_i * 2
when "wrong" then puts value.to_i * 2 - 1
when "spin" then loop {}
when "grow"
  kept = []
  loop { kept << ("x" * (1 << 20)) }
when "crash" then exit 3
end
"""
LANGUAGES = {
    "kotlin": ("main.kt", KOTLIN, 'fun main() { val x: Int = "text" }\n'),
    "javascript": ("main.js", JAVASCRIPT, "console.log(;\n"),
    "typescript": ("main.ts", TYPESCRIPT, "const x: number = 'text';\n"),
    "csharp": (
        "Program.cs",
        CSHARP,
        'class P { static void Main() { int x = "a"; } }\n',
    ),
    "rust": ("main.rs", RUST, 'fn main() { let x: i32 = "text"; }\n'),
    "r": ("main.R", R, None),
    "ruby": ("main.rb", RUBY, "def broken(\n"),
}
"""Each language's program, the file it is in, and a source that does not
compile, or none for a language with no compile."""
ITEMS = [
    ("main-double", "double 21\n"),
    ("main-wrong", "wrong 21\n"),
    ("main-spin", "spin\n"),
    ("main-grow", "grow\n"),
    ("main-crash", "crash\n"),
]


def run_batch(
    run_image: RunImage,
    work: Path,
    source: dict[str, str],
    language: str,
    items: list[tuple[str, str]],
    cpu_time_limit: float = 2.0,
    memory_limit: float = 128,
    entry: str | None = None,
) -> dict[str, dict[str, Any]]:
    runs = batch_ports(
        work, source, items, cpu_time_limit, memory_limit, language=language
    )
    if entry is not None:
        for _, ports in runs:
            ports["entry"] = entry
    write_step(work, runs)
    return by_run(run_image(work))


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_each_new_language_compiles_runs_and_reaches_every_limit(
    tmp_path: Path, run_image: RunImage, language: str
) -> None:
    name, source, _ = LANGUAGES[language]
    work = tmp_path / "work"
    outputs = run_batch(run_image, work, {name: source}, language, ITEMS)
    assert {run: found["ended"] for run, found in outputs.items()} == {
        "main-double": "finished",
        "main-wrong": "finished",
        "main-spin": "time_limit",
        "main-grow": "memory_limit",
        "main-crash": "crashed",
    }
    assert printed(work, outputs["main-double"]) == "42\n"
    assert printed(work, outputs["main-wrong"]) == "41\n"
    assert outputs["main-spin"]["time_ms"] >= 2000
    assert outputs["main-double"]["log"] == outputs["main-grow"]["log"]


@pytest.mark.parametrize(
    "language", sorted(name for name, (*_, broken) in LANGUAGES.items() if broken)
)
def test_a_source_that_does_not_compile_is_a_compile_error_with_its_log(
    tmp_path: Path, run_image: RunImage, language: str
) -> None:
    """A source its compiler or checker refuses runs nothing: every item is
    `compile_error`, with the compiler's log."""
    name, _, broken = LANGUAGES[language]
    assert broken is not None
    work = tmp_path / "work"
    outputs = run_batch(run_image, work, {name: broken}, language, ITEMS[:1])
    assert outputs["main-double"]["outcome"] == "compile_error"
    assert name in outputs["main-double"]["log"]


def test_rust_compiles_in_the_edition_its_lock_names(
    tmp_path: Path, run_image: RunImage
) -> None:
    """`gen` is a keyword from Rust 2024 on, so a program naming a variable
    `gen` does not compile in 2024 but does in 2021, its compile not taken
    from the cache of the other."""
    source = {"main.rs": 'fn main() { let gen = 42; println!("{gen}"); }\n'}
    said = {}
    for edition in ("2024", "2021"):
        work = tmp_path / edition
        batch_inputs(work, source, [("main-gen", "")], 2.0, 128, language="rust")
        path = work / "in/task/lock.json"
        lock = json.loads(path.read_bytes())
        (languages,) = lock["sets"]["task"].values()
        languages["rust"]["asked"]["edition"] = edition
        path.write_text(json.dumps(lock))
        said[edition] = by_run(run_image(work))["main-gen"]
    assert said["2024"]["outcome"] == "compile_error"
    assert said["2021"]["outcome"] == "finished"
    assert printed(tmp_path / "2021", said["2021"]) == "42\n"


def test_a_folder_of_ruby_files_runs_from_the_named_entry(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A script's folder is the program, laid out as given: the entry
    requires a file beside it by its relative path."""
    source = {
        "main.rb": 'require_relative "lib/twice"\n'
        'puts twice(File.read("/data/input").to_i)\n',
        "lib/twice.rb": "def twice(value) = value * 2\n",
    }
    work = tmp_path / "work"
    outputs = run_batch(
        run_image, work, source, "ruby", [("main-1", "21\n")], entry="main.rb"
    )
    assert outputs["main-1"]["ended"] == "finished"
    assert printed(work, outputs["main-1"]) == "42\n"


NAMED_MAIN: dict[str, dict[str, str]] = {
    "python": {
        "main.py": """
from words import said
print(said(open('/data/input').read()))
""",
        "words.py": """
def said(text):
    if text == 'fail':
        raise ValueError('no words')
    return text
""",
    },
    "javascript": {
        "index.js": """
const { said } = require('./words');
console.log(said(require('fs').readFileSync('/data/input', 'utf8')));
""",
        "words.js": """
exports.said = (text) => {
  if (text === 'fail') throw new Error('no words');
  return text;
};
""",
    },
    "typescript": {
        "main.ts": """
import { readFileSync } from 'node:fs';
import { said } from './words.js';
console.log(said(readFileSync('/data/input', 'utf8')));
""",
        "words.ts": """
export function said(text: string): string {
  if (text === 'fail') throw new Error('no words');
  return text;
}
""",
    },
    "r": {
        "main.R": r"""
named <- grep('--file=', commandArgs(FALSE), value = TRUE)
source(file.path(dirname(sub('--file=', '', named)), 'words.R'))
cat(said(readLines('/data/input', warn = FALSE)), '\n', sep = '')
""",
        "words.R": """
said <- function(text) {
  if (text == 'fail') stop('no words')
  text
}
""",
    },
    "ruby": {
        "main.rb": """
require_relative 'words'
puts said(File.read('/data/input'))
""",
        "words.rb": """
def said(text)
  raise 'no words' if text == 'fail'
  text
end
""",
    },
    "csharp": {
        "main.cs": """
var text = System.IO.File.ReadAllText("/data/input");
System.Console.WriteLine(Words.Said(text));
""",
        "Words.cs": """
static class Words
{
    public static string Said(string text)
    {
        if (text == "fail") throw new System.Exception("no words");
        return text;
    }
}
""",
    },
    "java": {
        "Main.java": """
public class Main {
  public static void main(String[] args) throws Exception {
    var path = java.nio.file.Path.of("/data/input");
    System.out.println(Words.said(java.nio.file.Files.readString(path)));
  }
}
""",
        "Words.java": """
class Words {
  static String said(String text) {
    if (text.equals("fail")) throw new RuntimeException("no words");
    return text;
  }
  public static void main(String[] args) {}
}
""",
    },
    "cpp": {
        "main.cpp": r"""
#include <bits/stdc++.h>
std::string said(std::string);
int main() { std::string text; std::ifstream("/data/input") >> text;
  std::cout << said(text) << "\n"; }
""",
        "words.cpp": """
#include <stdexcept>
#include <string>
std::string said(std::string text) {
  if (text == "fail")
    throw std::runtime_error("no words");
  return text;
}
""",
        "try.cpp": """
int main() { return 1; }
""",
    },
}
"""A folder of several files by language, which nothing but the name of one
tells where to start, except that each `main` of C++ and Java starts one."""


@pytest.mark.parametrize("language", sorted(NAMED_MAIN))
def test_a_file_named_main_starts_and_a_crash_says_why(
    tmp_path: Path, run_image: RunImage, language: str
) -> None:
    """The reason each language's runtime gives reaches `stderr`, and names
    no place of exec's own."""
    outputs = run_batch(
        run_image,
        tmp_path / "work",
        NAMED_MAIN[language],
        language,
        [("main-say", "hello"), ("main-fail", "fail")],
    )
    said, failed = outputs["main-say"], outputs["main-fail"]
    assert said["outcome"] == "finished", said
    assert printed(tmp_path / "work", said) == "hello\n"
    assert "stderr" not in said
    assert failed["ended"] == "crashed"
    assert "no words" in failed["stderr"]
    for ours in ("isolate", "box-launch", "/work", "/source"):
        assert ours not in failed["stderr"]


KOTLIN_SOLUTION = """
package task

import task.driver.twice

fun main() = println(twice(java.io.File("/data/input").readText().trim().toInt()))
"""
KOTLIN_DRIVER = """
@file:JvmName("TestDriver")
package task.driver

fun twice(value: Int) = value * 2

fun main() = println("the driver ran")
"""
CSHARP_SOLUTION = """
namespace Task;

static class Solution
{
    static void Main()
    {
        var value = int.Parse(System.IO.File.ReadAllText("/data/input"));
        System.Console.WriteLine(Driver.Twice(value));
    }
}
"""
CSHARP_DRIVER = """
namespace Task
{
    static class Driver
    {
        public static int Twice(int value) => value * 2;

        static void Main() => System.Console.WriteLine("the driver ran");
    }
}
"""
DRIVEN = {
    "kotlin": (
        {"solution.kt": KOTLIN_SOLUTION, "Driver.kt": KOTLIN_DRIVER},
        "solution.kt",
        "Driver.kt",
    ),
    "csharp": (
        {"Solution.cs": CSHARP_SOLUTION, "Driver.cs": CSHARP_DRIVER},
        "Solution.cs",
        "Driver.cs",
    ),
}
"""A folder of two files that each hold main, a solution and a test
driver beside it, by language: the files, and each one as the entry."""


@pytest.mark.parametrize("language", sorted(DRIVEN))
def test_a_folder_of_two_mains_runs_the_named_entrys(
    tmp_path: Path, run_image: RunImage, language: str
) -> None:
    """Kotlin runs the class of the entry's top-level functions, by its
    file's name or its `@file:JvmName`, and C# the type whose `Main` the
    entry declares, though another file declares main too."""
    source, solution, driver = DRIVEN[language]
    for entry, said in ((solution, "42\n"), (driver, "the driver ran\n")):
        work = tmp_path / entry
        outputs = run_batch(
            run_image, work, source, language, [("main-1", "21\n")], entry=entry
        )
        assert outputs["main-1"]["ended"] == "finished", outputs["main-1"]["log"]
        assert printed(work, outputs["main-1"]) == said


def test_a_kotlin_entry_without_main_at_its_top_level_is_a_compile_error(
    tmp_path: Path, run_image: RunImage
) -> None:
    """An entry whose file class kotlinc did not write, as one with no
    top-level function, names the class it looked for."""
    source = {
        "Main.kt": "object Main { @JvmStatic fun main(args: Array<String>) {} }\n",
        "other.kt": "fun main() {}\n",
    }
    work = tmp_path / "work"
    outputs = run_batch(
        run_image, work, source, "kotlin", [("main-1", "")], entry="Main.kt"
    )
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "no class MainKt to run" in outputs["main-1"]["log"]


GARBAGE = """
const live = new Array(16 * 1024 * 1024).fill(1.5);
let kept = null;
for (let i = 0; i < 400; i++) kept = new Array(1024 * 1024).fill(i + 0.5);
console.log(live.length > 0 && kept[0] > 0);
"""


HEAP = """
const kept = [];
for (;;) kept.push(new Array(1 << 17).fill(1.5));
"""


def test_a_javascript_program_dropping_old_garbage_stays_within_its_memory(
    tmp_path: Path, run_image: RunImage
) -> None:
    """Node's heap is the run's memory limit, so V8 collects in time: 3.2 GB
    of 8 MB arrays dropped one by one beside 128 MB kept, under 256 MB,
    run to the end, where a heap past the box was killed as
    `memory_limit`. A heap that only grows reaches its limit, which V8
    ends by `SIGABRT`, `memory_limit` too."""
    for source, outcome in ((GARBAGE, "finished"), (HEAP, "memory_limit")):
        work = tmp_path / outcome
        outputs = run_batch(
            run_image,
            work,
            {"main.js": source},
            "javascript",
            [("main-1", "")],
            cpu_time_limit=10,
            memory_limit=256,
        )
        assert outputs["main-1"]["ended"] == outcome
        if outcome == "finished":
            assert printed(work, outputs["main-1"]) == "true\n"


def test_a_javascript_folder_holding_node_modules_is_a_compile_error(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A JavaScript program's `node_modules` is the locked one, linked
    beside it, so a folder that brings its own is refused."""
    source = {"main.js": "console.log(1)\n", "node_modules/x/index.js": ""}
    work = tmp_path / "work"
    outputs = run_batch(
        run_image, work, source, "javascript", [("main-1", "")], entry="main.js"
    )
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "node_modules/x/index.js" in outputs["main-1"]["log"]


JUNIT = {
    "Main.java": """
import org.junit.platform.launcher.Launcher;
import org.junit.platform.launcher.core.LauncherFactory;
import org.junit.platform.launcher.listeners.SummaryGeneratingListener;
import static org.junit.platform.engine.discovery.DiscoverySelectors.selectClass;
import static org.junit.platform.launcher.core.LauncherDiscoveryRequestBuilder.request;

public class Main {
    public static void main(String[] args) {
        var listener = new SummaryGeneratingListener();
        Launcher launcher = LauncherFactory.create();
        var found = request().selectors(selectClass(AddTest.class)).build();
        launcher.execute(found, listener);
        var summary = listener.getSummary();
        System.out.println(summary.getTestsSucceededCount() + " passed "
            + summary.getTestsFailedCount() + " failed");
    }
}
""",
    "AddTest.java": """
import static org.junit.jupiter.api.Assertions.assertEquals;
import org.junit.jupiter.api.Test;

class AddTest {
    @Test void adds() { assertEquals(4, 2 + 2); }
    @Test void addsWrongly() { assertEquals(5, 2 + 2); }
}
""",
}
KOTLIN_TEST = {
    "main.kt": """
import org.junit.platform.engine.discovery.DiscoverySelectors.selectClass
import org.junit.platform.launcher.core.LauncherDiscoveryRequestBuilder.request
import org.junit.platform.launcher.core.LauncherFactory
import org.junit.platform.launcher.listeners.SummaryGeneratingListener

fun main() {
    val listener = SummaryGeneratingListener()
    val found = request().selectors(selectClass(AddTest::class.java)).build()
    LauncherFactory.create().execute(found, listener)
    val summary = listener.summary
    println("${summary.testsSucceededCount} passed ${summary.testsFailedCount} failed")
}
""",
    "AddTest.kt": """
import kotlin.test.Test
import kotlin.test.assertEquals

class AddTest {
    @Test fun adds() = assertEquals(4, 2 + 2)
    @Test fun addsWrongly() = assertEquals(5, 2 + 2)
}
""",
}
JEST = {
    "main.js": """
process.on("uncaughtException", (error) => console.log(error.stack));
const { runCLI } = require("jest");

const config = JSON.stringify({ rootDir: __dirname });
runCLI(
  { _: [], $0: "jest", config, runInBand: true, watchman: false, cache: false },
  [__dirname],
).then(({ results }) => {
  console.log(`${results.numPassedTests} passed ${results.numFailedTests} failed`);
});
""",
    "add.test.js": """
test("adds", () => expect(2 + 2).toBe(4));
test("adds wrongly", () => expect(2 + 2).toBe(5));
""",
}
CHAI = {
    "main.mts": """
import { expect } from "chai";

let passed = 0;
let failed = 0;
for (const [sum, expected] of [[2 + 2, 4], [2 + 2, 5]]) {
  try {
    expect(sum).to.equal(expected);
    passed += 1;
  } catch {
    failed += 1;
  }
}
console.log(`${passed} passed ${failed} failed`);
""",
}
TESTTHAT = {
    "main.R": """
library(testthat)
script <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
found <- as.data.frame(test_file(file.path(dirname(script), "test_add.R"),
                                 reporter = "silent", stop_on_failure = FALSE))
cat(sum(found$passed), "passed", sum(found$failed), "failed\\n")
""",
    "test_add.R": """
test_that("adds", expect_equal(2 + 2, 4))
test_that("adds wrongly", expect_equal(2 + 2, 5))
""",
}
GTEST = {
    "main.cpp": """
#include <gtest/gtest.h>
#include <iostream>

TEST(Add, Adds) { EXPECT_EQ(2 + 2, 4); }
TEST(Add, AddsWrongly) { EXPECT_EQ(2 + 2, 5); }

int main(int argc, char **argv) {
    ::testing::InitGoogleTest(&argc, argv);
    (void)RUN_ALL_TESTS();
    auto *unit = ::testing::UnitTest::GetInstance();
    std::cout << unit->successful_test_count() << " passed "
              << unit->failed_test_count() << " failed\\n";
}
""",
}
EIGEN = {
    "main.cpp": """
#include <Eigen/Dense>
#include <iostream>

int main() {
    Eigen::Matrix2d m;
    m << 4, 3, 6, 3;
    std::cout << m.determinant() << " passed 0 failed\\n";
}
""",
}
PACKAGES = {
    "junit": ("java", JUNIT, "Main.java", "1 passed 1 failed"),
    "kotlin-test": ("kotlin", KOTLIN_TEST, "main.kt", "1 passed 1 failed"),
    "jest": ("javascript", JEST, "main.js", "1 passed 1 failed"),
    "chai": ("typescript", CHAI, None, "1 passed 1 failed"),
    "testthat": ("r", TESTTHAT, "main.R", "1 passed 1 failed"),
    "gtest": ("cpp", GTEST, None, "1 passed 1 failed"),
    "eigen": ("cpp", EIGEN, None, "-6 passed 0 failed"),
}
"""A program using one locked package of each source, by the package: its
language, its files, its entry, and the last line it prints."""


@pytest.mark.parametrize("package", sorted(PACKAGES))
def test_a_package_of_each_source_is_locked_placed_and_runs(
    tmp_path: Path, run_image: RunImage, package: str
) -> None:
    """Maven's JUnit 5 and kotlin-test from `/env/lib/java/`, npm's Jest,
    run in band, and chai from the `node_modules` beside the program, R's
    testthat and C++'s gtest and eigen from conda, the last two through
    pkg-config: each runs a passing test and a failing one, or for eigen a
    determinant."""
    language, source, entry, last = PACKAGES[package]
    work = tmp_path / "work"
    outputs = run_batch(
        run_image,
        work,
        source,
        language,
        [("main-1", "")],
        cpu_time_limit=10,
        memory_limit=512,
        entry=entry,
    )
    assert outputs["main-1"]["ended"] == "finished", outputs["main-1"]["log"]
    assert printed(work, outputs["main-1"]).splitlines()[-1].strip() == last
