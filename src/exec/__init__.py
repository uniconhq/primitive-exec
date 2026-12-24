"""The exec primitive: run one program under limits and measure the run, once
per item of a batch, each run in an isolate box of its own, made fresh for
it. A run that goes over a limit is an ordinary result, never an error of
the step.

The order is the backend's: it runs the runs whose results contestants see
sooner first, so a run can tell nothing to one whose results are shown before
its own.
"""
