# primitive-exec

The `exec` primitive, `unicon/exec` in workflows. It compiles contestant
and organiser code and runs it under limits, each run in an
[isolate](https://github.com/ioi/isolate) box of its own. It has three
forms: `one` runs one program, `programs` runs up to 8 programs linked by
pipes, and `build` only compiles.

A program is a list of files and folders, put in one folder; a list
even for one. It reads its data, files or folders, read-only, at
`/data/<name>`, and every input comes that way: its standard input is
empty, so Python's `input()` fails. It starts in an empty folder,
`/box/run`. What it prints and leaves in `/box/out` is kept, and some of
what it writes to standard error; anything else it writes is lost.

It runs under a CPU limit, `cpu_time_limit` (2 s when no time limit is
given, none when only the wall clock's is), a wall-clock limit,
`wall_time_limit` (else twice the CPU limit plus 1 s), and
`memory_limit` (256 MB when left out), which counts the files it writes
too. Java, Kotlin, JavaScript, TypeScript, C#, R and Ruby get 16 to 72 MB
more for their runtime, so `memory_kb` may read above the limit.

`entry` names the file a program starts from. Left out, it is the only
file of the language, or of several:

| Language | The one file that | Else, of the files at the top, the one named |
|---|---|---|
| C, C++, Rust | defines `main` | `main`, if it defines `main` |
| Java, Kotlin | declares `void main`, `fun main` | `Main`, if it declares it |
| C# | declares `static Main` | `Main`, which may hold top-level statements |
| Python | checks `__name__ == "__main__"` | `main` |
| R, Ruby, notebooks | | `main` |
| JavaScript, TypeScript | | `main`, or `index` when there is no `main` |

In a Java, Kotlin or C# file the type that holds that main starts, whatever
its name, and the outermost when several do; a Java instance main counts only
where no file has a static one.

Capitals in the name don't matter. When that leaves none, the program does
not compile, and `log` says what to do.

**With the organiser's and the contestant's files in one program, always
name the `entry`.** Left out, a contestant's file can become the start: one
that checks `__name__ == "__main__"` starts in place of an organiser's
script that doesn't. A name such as `main` decides nothing there.

A program that asks for `gpus` gets the machine's NVIDIA GPUs in its box:
`/dev/nvidiactl`, `/dev/nvidia-uvm` and each `/dev/nvidia<N>`, with the
driver's libraries the machine's runner mounts. Before its box, exec fills
the GPUs' free memory with zeros (`src/exec/gpu.py`), so it reads nothing
an earlier program left there. A program that asks for none never sees a
GPU. `gpus` and `gpu_memory` also raise the step's `gpus` and
`gpu_memory_mb` limits, which Unicon's backend asks machines for.

In the `programs` form, a link `a -> b` is a pipe: `a` writes the file
`/pipes/to_b` and `b` reads `/pipes/from_a`. A link is never a standard
input or output. Each program holds its ends from its start, so opening
one never waits: once the other program has ended, reading gives what is
left and then the end, and writing fails, as on any pipe.

exec reports facts, never a verdict. A program's `ended` is `finished`,
`time_limit`, `memory_limit`, `output_limit` or `crashed` (any exit code
but 0, or a signal), and exec gives its time and memory too; nothing runs
on `compile_error`. A step's `outcome` is what the backend reads:
`finished`, `unfinished` (the `one` form's program did not finish) or
`compile_error`.

In the `programs` form, a program that goes over a limit always stops the
others, and one with `stops_others` stops them however it ends. A stopped
program is `crashed`, unless it was over a limit already, such as
`output_limit` for what it left in its outbox, and `stopped_by` names the
one that stopped it; it is `wall_clock` for one its own wall clock stopped,
which is `time_limit`. `signal` is the signal that ended a program,
`ended_at` when it ended, and `facts` all of this as one JSON file.

Two texts say what went wrong. `log` is what the compiler printed, up to
64 KB, the same for every run. `stderr` is what the program wrote to
standard error, crashed or not: a Python traceback, say. Above 4 KB it is
the first 1 KB and the last 3 KB, with a line such as
`[52000 bytes left out]` between, since some languages name an error before
its trace and others after. There is none when the program wrote nothing.
Writing it takes CPU time as printing does: for a program that writes a
million short lines, about a tenth more than if nobody read them.
A program can write anything there that it can read, hidden test data
included, so it is never part of `log` or `facts`, and a workflow should
show it to contestants only for runs whose data they may see.

Every program gets an empty, writable outbox, `/box/out`. Its `output` is
a folder holding `stdout`, what it printed, and every plain file and
folder it left in its outbox. Links, FIFOs and other special files are
left out. Each program may print and leave 32 MB, or less in a step of many
runs, whose programs share 1,536 MB equally. A run's programs may leave
1000 files and folders, each an equal share of them. Over that it
ends `output_limit`, and only the first 1 MB of `stdout` is kept; the same
goes for one that leaves something the backend would refuse as an upload: a
name with a `:` or a line break in it (`outbox_name_ok` in
`src/exec/shared.py`), a path over 900 bytes, or two files whose paths
differ only in case.

A program given a manifest declares values under `values:`, each read
from the file of its name at the top of its outbox: a `number`, a `text`,
or an `outcome`, one word of those it lists, each with a colour, such as
`{type: outcome, outcomes: {accepted: green, wrong_answer: red}}`. The
colours are `green`, `red`, `amber`, `yellow`, `blue`, `purple` and `grey`.
So a checker that declares a `verdict` and a `score` writes
`/box/out/verdict`, holding `accepted`, and `/box/out/score`, holding `0.5`,
and ends with exit code 0. No value may have the name of an output of exec's
own, such as `log` or `stderr`. They are read only when it finished;
otherwise, or when one does not hold, there are none and `values_error` says
why (`<name>.values_error` in the `programs` form). That never fails the step.

Its image is the one every grading job runs in: the runner's job
container, run as root, with git, git-lfs and node for the job's
checkouts and artifacts, and curl for `score.yml`'s fetch. A step job
checks out the files its step reads under `step/in/`, then runs
`/usr/local/bin/exec step`. exec lays out the step's inputs from the
job's environment (`RUNS`, `TYPES` and one `PORT_<port>` per port), runs
them and writes `step/outputs.json`, or `step/skipped` when no run is left.
Toolchains are not in the image: each one is assembled from the task's
locked environment and kept in the machine's cache, with the compiled
programs. A step holds the cache to its end, so a second step on the
machine waits for it (`src/exec/compile/cache.py`). A task's Python packages
are compiled as its toolchain is assembled, until 25 seconds after that began,
downloads included. What is left then stays so on that machine: each run
compiles it again on its own clock, until the cache drops the toolchain
(`src/exec/compile/bytecode.py`).

What is here:

- `src/exec/`: the Python package the image runs; `prepare.py` lays out
  a step from the job's environment.
- `src/box-launch.c`: the box launcher every program starts through.
- `src/node-output.js`: what makes Node wait on what it prints.
- `Dockerfile`: the image, `ghcr.io/uniconhq/primitive-exec`.
- `primitive.yaml`: the declaration the backend reads to check workflows. A
  site copies it out of this image. Its `languages` are written from the
  recipes by `scripts/write_languages.py`.
- `contract/`: the jobs exec runs and what it writes in `outputs.json`,
  which the backend is held to (see below).
- `tests/`: unit tests, and image tests that run the image on Docker.

## Running it locally

You need Python 3.14, [uv](https://docs.astral.sh/uv/) and Docker, and no
other Unicon repo.

```
uv sync --locked
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest -m "not image"
uv run pytest -m image
```

The image tests build the image from this checkout. Set `PRIMITIVE_IMAGE`
to test a built image, and `UNICON_TEST_UNPRIVILEGED=1` to run exec in a
container that is not privileged. They download toolchain pieces the first
time, into `UNICON_EXEC_TEST_PIECES` or a temp folder. Without Docker they
are skipped.

Tests that run programs need Linux, root and isolate, so on a laptop they
are skipped. An image test runs them inside the test container
(`tests/Dockerfile`), where none may skip but the two that measure a large
input's page cache, when the machine runs short of free memory.

To build the image by hand:

```
docker build -t primitive-exec:test .
```

## Releasing

CI (`.github/workflows/ci.yaml`) runs on pushes to `main` and on pull
requests: the checks above, and the image tests on x86_64 and arm64.

To release, bump `version` in `pyproject.toml`, run `uv lock`, merge to
`main`, and push a tag such as `v5.0.1`. The tag runs
`.github/workflows/release.yaml`, which:

- refuses a tag that is not on `main` or does not match `pyproject.toml`;
- runs the same checks as CI, the image tests natively on x86_64 and arm64;
- pushes `ghcr.io/uniconhq/primitive-exec:<tag>`, one name for both
  processors' images, each also pushed as `<tag>-amd64` and `<tag>-arm64`;
- makes a GitHub release with `images.json` (the image by tag and digest)
  and `primitive.yaml`.

Then name that image as `exec` in `deploy/images.json` of
[unicon-platform](https://github.com/uniconhq/unicon-platform).

## What unicon-platform uses

These are all it may read; the rest is free to change. Nothing here reads
another repo. The backend's tests compare it with each of the first six, so
change one here first and then the backend, on a branch of the same name.

- `primitive.yaml`: the ports, limits and languages, each with its tool,
  versions, how the file that starts is told (`start`), and the command lines
  it is compiled and run with. The backend reads it when it starts.
- `contract/jobs/`: the jobs exec is tested on, with only what reaches exec:
  its own step, the lines run in its image, and what a call passes on. The
  backend writes each of these into its own jobs.
- `contract/outputs.schema.json`: the shape of `outputs.json`, which the
  image tests hold exec to.
- `read_manifest`, `own_names`, `VALUE_NAME`, `VALUE_KEYS` and
  `Item.output_limit` in `exec.inputs`: how exec reads a `program.yaml` and
  shares a step's output, which the backend works out too.
- `read` in `exec.values`, and the kinds it gives: how exec reads what a job
  gives each input, which the backend writes.
- `prepare_folder` in `exec.compile.source_folder` and `CompileError` in
  `exec.compile.shared`: how exec finds the file that starts.
- The image, which a site runs and the Standard grading machine is built on,
  and a release's `images.json`, which `deploy/images.json` there names it by.
- `box-namespace <command>` and `exec --self-test` in the image, below.

## Before you change things

- A language is its one recipe in `src/exec/compile/recipes.py`: its name,
  toolchain, versions, memory, compile and run. After a change there, run
  `PYTHONPATH=src uv run scripts/write_languages.py`. The backend needs no
  change, unless the language's packages come from somewhere new.
- A language that was in a release stays in `primitive.yaml` under the same
  name: a contest that uses one exec has dropped can no longer be opened.
- The backend reads exec's ports from the `primitive.yaml` in the image it
  grades with. A change to the ports needs a new major.
- `primitive.yaml` names no image. unicon-platform's `deploy/images.json`
  picks it, and the backend gives its name to each job. A runner's labels say
  whose machine it is and what it has.
- exec refuses to start under root Docker, and needs `UNICON_BOX_USERS`
  and `UNICON_STEP_MEMORY_MB`. A dev stack sets `UNICON_DEV_ROOT_DOCKER=1`;
  a grading machine never does.
- exec makes its boxes in a privileged container, or in an ordinary one
  whose command runs through `box-namespace` and that has `--security-opt`
  `seccomp=unconfined`, `systempaths=unconfined` and, on Ubuntu and Debian,
  `apparmor=rootlesskit`. With the second, the computer's root could take the
  computer over through `/proc`, so nothing may run before `box-namespace`,
  which hands over to a user of no account. Start it once per container, as
  its command: it gives that user the container's cgroup, and `/cache`.
- `exec --self-test` makes one box and prints why when it cannot. There is
  no way to run a program without its box.
- One container may run one step after another: each clears what an earlier
  one left (`src/exec/leftovers.py`).
