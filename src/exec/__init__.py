"""The exec primitive: run one program under limits and measure the run, once
per item of a batch.

The command takes the step folder as its one argument, holding the files
under `in/`, and lays out the step's inputs from the job's environment
(`prepare.py`). The inputs are a batch: one item per run, each naming the
program, a list of files and folders put in one folder and compiled
once, its language and optional entry, optional named data files and
folders it reads under `/data`, optional CPU and wall-clock limits in
seconds and a memory limit in megabytes. Its standard input is empty. For
every item, in the order given, it runs the program, copies its outbox,
the folder `/box/out` in its box, with what it printed as `stdout`, to
`out/<n>/output`, `n` being the item's place in the batch, and reports the
CPU time, the wall time, the peak memory and how it ended, then writes
`outputs.json` with one entry per item in the same order. The order
is the forge's: it runs the runs whose results entrants see sooner first,
so a run can tell nothing to one whose results are shown before its own.

A run that goes over a limit is an ordinary result, `ended` saying how
(`time_limit`, `memory_limit`, `output_limit`, `crashed`) and its outcome
`unfinished`, never an error of the step, and every item reports its time
and memory whatever its outcome.
`error` in `outputs.json` is kept for the cases where the primitive could not
work at all, such as a missing input or a program in no format it runs.

Each run goes in an isolate box of its own (https://github.com/ioi/isolate),
made fresh for it and thrown away after it: a box user of its own, its own
PID, IPC, mount and network namespaces, a cgroup that holds its memory and
counts its CPU, and a tmpfs of its own as its folder, holding a fresh copy of
the program, and nothing of the step's but its data, bound read-only. exec runs as
root in a privileged container to make the boxes, and sets the step up for
them first (`set_up_step`): it refuses to start on root Docker's identity
user ID map, where its root would be the machine's own. Any failure there
is an error of the step; no program runs outside a box.

A run given a `manifest`, such as a checker, writes each value the manifest
declares as a file of its name at the top of its outbox. When it finished,
its values become outputs of their own names; when it did not, or a value
does not hold, `values_error` says why, and it gives none, never an error
of the step. exec names no verdict.
"""
