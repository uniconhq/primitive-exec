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


LOGS = {
    "many": """
for (let i = 0; i < 200000; i++) console.error(`line ${i} ${'x'.repeat(66)}`);
console.error('the last line');
""",
    "exit": """
let lines = '';
for (let i = 0; i < 200000; i++) lines += `line ${i}\\n`;
console.error(lines);
console.error('the last line');
process.exit(3);
""",
    "worker": """
import { isMainThread, Worker } from 'node:worker_threads';
if (isMainThread) new Worker(process.argv[1]!);
else console.error('the last line');
""",
}
"""What Node writes to a pipe that is full waits in its own memory, and is lost
when it exits, unless it is told to wait itself."""


@pytest.mark.parametrize("case", sorted(LOGS))
@pytest.mark.parametrize("language", ["javascript", "typescript"])
def test_node_keeps_no_standard_error_in_its_memory(
    tmp_path: Path, run_image: RunImage, language: str, case: str
) -> None:
    source = LOGS[case]
    if language == "javascript":
        source = source.replace("argv[1]!", "argv[1]")
    name = {"javascript": "main.mjs", "typescript": "main.mts"}[language]
    outputs = run_batch(
        run_image,
        tmp_path / "work",
        {name: source},
        language,
        [("main-log", "")],
        cpu_time_limit=10,
        memory_limit=64,
    )["main-log"]
    assert outputs["ended"] == ("crashed" if case == "exit" else "finished"), outputs
    assert outputs["stderr"].endswith("the last line\n")
    assert outputs["memory_kb"] < 60 * 1024


CHILDREN = """
const { fork, spawn, execFileSync } = require('child_process');
const [how, kilobytes] = require('fs').readFileSync('/data/input', 'utf8').split(' ');
if (process.argv[2]) {
  for (let i = 0; i < kilobytes; i++) console.METHOD('y'.repeat(1023));
  if (process.send) process.send('answered', () => process.exit(0));
} else if (how === 'unread') {
  const child = fork(__filename, ['child'], { silent: true });
  child.on('message', (said) => console.log(said));
} else if (how === 'spawn') {
  const child = spawn(process.execPath, [...process.execArgv, __filename, 'child']);
  let size = 0;
  child.STREAM.on('data', (part) => (size += part.length));
  child.on('close', () => console.log(size));
} else {
  const command = [process.execPath, ...process.execArgv, __filename, 'child 2>&1'];
  const options = { maxBuffer: 1e8 };
  const all = execFileSync('/bin/sh', ['-c', command.join(' ')], options);
  console.log(all.length);
}
"""
"""A program whose child writes much, through a pipe of the program's own."""


@pytest.mark.parametrize("output", ["stderr", "stdout"])
def test_what_a_child_of_node_writes_to_its_parent_is_the_parents_to_read(
    tmp_path: Path, run_image: RunImage, output: str
) -> None:
    """A child does not wait on a parent that never reads what it writes, as
    without exec, and one that is read is read whole."""
    method = {"stderr": "error", "stdout": "log"}[output]
    source = CHILDREN.replace("METHOD", method).replace("STREAM", output)
    said = {f"unread {size}": "answered\n" for size in (50, 300, 2000)}
    said |= {f"{how} 2000": f"{2000 * 1024}\n" for how in ("spawn", "exec")}
    work = tmp_path / "work"
    outputs = run_batch(
        run_image,
        work,
        {"main.js": source},
        "javascript",
        [(f"main-{case.replace(' ', '-')}", case) for case in said],
        cpu_time_limit=5,
        memory_limit=256,
    )
    assert {each["ended"] for each in outputs.values()} == {"finished"}, outputs
    for case, line in said.items():
        assert printed(work, outputs[f"main-{case.replace(' ', '-')}"]) == line, case


PRINTS = {
    "log": """
console.log('y'.repeat(200000));
console.log('the end');
process.exit(0);
""",
    "write": """
process.stdout.write('y'.repeat(200000));
process.stdout.write('\\nthe end\\n');
process.exit(0);
""",
    "pipe": """
import { Readable } from 'node:stream';
const parts = Readable.from([...Array(20).fill('y'.repeat(10000)), '\\nthe end\\n']);
parts.on('end', () => process.exit(0));
parts.pipe(process.stdout);
""",
    "worker": """
import { isMainThread, Worker } from 'node:worker_threads';
if (isMainThread) new Worker(process.argv[1]!).on('exit', () => process.exit(0));
else {
  console.log('y'.repeat(200000));
  console.log('the end');
}
""",
    "fork": """
import { fork } from 'node:child_process';
if (process.argv[2] === undefined) {
  process.stdout.write('y'.repeat(100000));
  fork(process.argv[1]!, ['child']).on('exit', () => {
    console.log('the end');
    process.exit(0);
  });
} else {
  console.log('y'.repeat(100000));
  process.exit(0);
}
""",
}
"""Ways to print 200,000 characters and a last line, and exit at once."""


@pytest.mark.parametrize("language", ["javascript", "typescript"])
def test_node_loses_nothing_it_printed_before_it_exits(
    tmp_path: Path, run_image: RunImage, language: str
) -> None:
    """Each way several times, since how much a full pipe lost was a race."""
    name = {"javascript": "main.mjs", "typescript": "main.mts"}[language]
    whole = "y" * 200_000 + "\nthe end\n"
    for case, source in PRINTS.items():
        if language == "javascript":
            source = source.replace("argv[1]!", "argv[1]")
        work = tmp_path / case
        outputs = run_batch(
            run_image,
            work,
            {name: source},
            language,
            [(f"main-{n}", "") for n in range(5)],
            cpu_time_limit=5,
            memory_limit=256,
        )
        ended = {each["ended"] for each in outputs.values()}
        assert (case, ended) == (case, {"finished"}), outputs
        lengths = [len(printed(work, each)) for each in outputs.values()]
        assert (case, lengths) == (case, [len(whole)] * 5)
        assert {printed(work, each) for each in outputs.values()} == {whole}


def test_node_keeps_nothing_it_prints_in_its_memory(
    tmp_path: Path, run_image: RunImage
) -> None:
    """A program that prints faster than it is read waits, and one that prints
    more than it may ends as one of any other language does."""
    source = """
const lines = Number(require('fs').readFileSync('/data/input', 'utf8'));
for (let i = 0; i < lines; i++) console.log('y'.repeat(99));
"""
    outputs = run_batch(
        run_image,
        tmp_path / "work",
        {"main.js": source},
        "javascript",
        [*((f"main-{n}", "250000") for n in range(5)), ("main-over", "400000")],
        cpu_time_limit=10,
        memory_limit=64,
    )
    over = outputs.pop("main-over")
    assert {each["ended"] for each in outputs.values()} == {"finished"}, outputs
    for each in outputs.values():
        assert each["memory_kb"] < 60 * 1024
        assert len(printed(tmp_path / "work", each)) == 25_000_000
    assert over["ended"] == "output_limit"


TOO_DEEP = {
    "python-overflow": (
        "main.py",
        """
def down(depth):
    return across(depth) + 1
def across(depth):
    return down(depth + 1) + 1
print(down(0))
""",
        "RecursionError: maximum recursion depth exceeded",
        True,
    ),
    "java-overflow": (
        "Main.java",
        """
public class Main {
  static int down(int depth) { return down(depth + 1) + 1; }
  public static void main(String[] args) throws Exception {
    var deep = new Thread(null, () -> down(0), "deep", 1 << 24);
    deep.start();
    deep.join();
    System.exit(1);
  }
}
""",
        "java.lang.StackOverflowError",
        True,
    ),
    "csharp-overflow": (
        "main.cs",
        """
var deep = new System.Threading.Thread(() => Deep.Down(0), 1 << 24);
deep.Start();
deep.Join();
static class Deep { public static int Down(int depth) => Down(depth + 1) + 1; }
""",
        "Stack overflow.",
        False,
    ),
    "csharp-exception": (
        "main.cs",
        """
Deep.Down(3000);
static class Deep
{
    public static int Down(int depth) =>
        depth == 0 ? throw new System.Exception("too deep") : Down(depth - 1) + 1;
}
""",
        "System.Exception: too deep",
        True,
    ),
    "javascript-overflow": (
        "main.js",
        """
const down = (depth) => down(depth + 1) + 1;
console.log(down(0));
""",
        "RangeError: Maximum call stack size exceeded",
        False,
    ),
    "javascript-exception": (
        "main.js",
        """
Error.stackTraceLimit = 500;
const down = (depth) => {
  if (depth === 0) throw new Error('too deep');
  return Number.isInteger(Math.sqrt(depth)) ? across(depth) : down(depth - 1);
};
const across = (depth) => down(depth - 1);
down(3000);
""",
        "Error: too deep",
        True,
    ),
}
"""By language and what goes wrong, a program that ends with the trace of many
calls, the error its runtime names, before the trace or after it, and whether
the whole is too long to keep: C# and Node fold calls that repeat. The threads
have stacks of their own size, or the memory limit could come first."""


@pytest.mark.parametrize("case", sorted(TOO_DEEP))
def test_the_error_of_a_long_trace_is_kept(
    tmp_path: Path, run_image: RunImage, case: str
) -> None:
    name, source, error, long = TOO_DEEP[case]
    outputs = run_batch(
        run_image,
        tmp_path / "work",
        {name: source},
        case.partition("-")[0],
        [("main-deep", "")],
        cpu_time_limit=10,
        memory_limit=256,
    )["main-deep"]
    assert outputs["ended"] == "crashed", outputs
    assert error in outputs["stderr"]
    assert (" bytes left out]\n" in outputs["stderr"]) == long
    assert len(outputs["stderr"].encode()) < 4200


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


def test_a_kotlin_entry_without_main_is_a_compile_error(
    tmp_path: Path, run_image: RunImage
) -> None:
    """An entry whose file class kotlinc did not write, as one with no
    top-level function, names the class it looked for."""
    source = {"Main.kt": "object Main\n", "other.kt": "fun main() {}\n"}
    work = tmp_path / "work"
    outputs = run_batch(
        run_image, work, source, "kotlin", [("main-1", "")], entry="Main.kt"
    )
    assert outputs["main-1"]["outcome"] == "compile_error"
    assert "no class MainKt to run" in outputs["main-1"]["log"]


MAIN = 'static void main(String[] args) { System.out.println("started"); }'
NO_CLASS = 'void main() { System.out.println("started"); }\n'
STARTS = {
    "a-helper-class-first": f"class Node {{}} class Solution {{ public {MAIN} }}",
    "a-public-helper": f"public record P() {{}} class Solution {{ public {MAIN} }}",
    "an-interface": f"package a.b; interface Go {{ {MAIN} }}",
    "an-enum": f"enum Go {{ ONE; public {MAIN} }}",
    "a-class-in-a-class": f"class Outer {{ static class Inner {{ {MAIN} }} }}",
    "a-name-of-any-letters": f"class Größe {{}} class Lösung {{ {MAIN} }}",
    "an-instance-main": f"class Node {{}} class Solution {{ {NO_CLASS} }}",
    "no-class": NO_CLASS,
    "no-class-and-a-record": f"public record Point(int x) {{}} {NO_CLASS}",
    "no-class-and-one-named-main": f"{NO_CLASS} class Main {{}}",
}
"""Java files that start, by what is in them."""


@pytest.mark.parametrize("case", sorted(STARTS))
def test_a_java_file_starts_whatever_its_classes_are_named(
    tmp_path: Path, run_image: RunImage, case: str
) -> None:
    work = tmp_path / "work"
    source = {"my solution.java": STARTS[case]}
    outputs = run_batch(run_image, work, source, "java", [("main-1", "")])["main-1"]
    assert outputs.get("ended") == "finished", outputs
    assert printed(work, outputs) == "started\n"


def test_a_java_folder_starts_at_an_instance_main(
    tmp_path: Path, run_image: RunImage
) -> None:
    source = {
        "Point.java": "record Point(int x) {}\n",
        "go.java": "void main() { System.out.println(new Point(3).x()); }\n",
    }
    work = tmp_path / "work"
    outputs = run_batch(run_image, work, source, "java", [("main-1", "")])["main-1"]
    assert outputs.get("ended") == "finished", outputs
    assert printed(work, outputs) == "3\n"


KOTLIN_STARTS = {
    "object": "package a\nobject Main {\n"
    '  @JvmStatic fun main(args: Array<String>) = println("started") }\n',
    "companion": "class App(val x: Int) { companion object {\n"
    '  @JvmStatic fun main(args: Array<String>) = println("started") } }\n',
}


@pytest.mark.parametrize("case", sorted(KOTLIN_STARTS))
def test_a_kotlin_file_starts_at_a_static_main_in_a_type(
    tmp_path: Path, run_image: RunImage, case: str
) -> None:
    work = tmp_path / "work"
    source = {"main.kt": KOTLIN_STARTS[case]}
    outputs = run_batch(run_image, work, source, "kotlin", [("main-1", "")])["main-1"]
    assert outputs.get("ended") == "finished", outputs
    assert printed(work, outputs) == "started\n"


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
