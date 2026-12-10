"""The image on a machine with an NVIDIA GPU, given to the step container
as a grading machine's runner gives it, by NVIDIA's CDI device.

Skipped unless `UNICON_TEST_GPU=1`: only a machine with a GPU, its driver
and NVIDIA's container toolkit runs these.
"""

import os
from pathlib import Path
from typing import Any

import pytest

from support import RunImage, batch_ports, by_run, printed, write_step

pytestmark = [
    pytest.mark.image,
    pytest.mark.skipif(
        os.environ.get("UNICON_TEST_GPU") != "1",
        reason="needs a GPU: UNICON_TEST_GPU=1",
    ),
]

GPU = ["--device", "nvidia.com/gpu=all"]
PATTERN = 0xA5

PROBE = f"""
import ctypes, os
command = open("/data/input").read().split()[0]
if command == "dev":
    print(" ".join(sorted(os.listdir("/dev"))))
    raise SystemExit
cuda = ctypes.CDLL("libcuda.so.1")
cuda.cuMemAlloc_v2.argtypes = [ctypes.POINTER(ctypes.c_uint64), ctypes.c_size_t]
cuda.cuMemsetD8_v2.argtypes = [ctypes.c_uint64, ctypes.c_ubyte, ctypes.c_size_t]
cuda.cuMemcpyDtoH_v2.argtypes = [ctypes.c_void_p, ctypes.c_uint64, ctypes.c_size_t]
def call(name, *arguments):
    code = getattr(cuda, name)(*arguments)
    assert code == 0, (name, code)
call("cuInit", 0)
count = ctypes.c_int()
call("cuDeviceGetCount", ctypes.byref(count))
if command == "count":
    print(count.value)
    raise SystemExit
device = ctypes.c_int()
call("cuDeviceGet", ctypes.byref(device), 0)
context = ctypes.c_void_p()
call("cuDevicePrimaryCtxRetain", ctypes.byref(context), device)
call("cuCtxSetCurrent", context)
free, total = ctypes.c_size_t(), ctypes.c_size_t()
call("cuMemGetInfo_v2", ctypes.byref(free), ctypes.byref(total))
page = 2 * 2**20
pieces, pages = [], free.value // page
while pages:
    pointer = ctypes.c_uint64()
    if cuda.cuMemAlloc_v2(ctypes.byref(pointer), pages * page) != 0:
        pages //= 2
        continue
    pieces.append((pointer.value, pages * page))
found = 0
step = 64 * 2**20
buffer = ctypes.create_string_buffer(step)
for pointer, size in pieces:
    if command == "write":
        call("cuMemsetD8_v2", pointer, {PATTERN}, size)
        continue
    for start in range(0, size, step):
        length = min(step, size - start)
        call("cuMemcpyDtoH_v2", buffer, pointer + start, length)
        found += buffer.raw[:length].count({PATTERN})
call("cuCtxSynchronize")
print(sum(size for _, size in pieces), found)
"""


def run_probe(
    run_image: RunImage, work: Path, items: list[tuple[str, str]], gpus: int
) -> dict[str, dict[str, Any]]:
    runs = batch_ports(work, PROBE, items, None, 1024, 120)
    for _, ports in runs:
        ports["gpus"] = gpus
    write_step(work, runs)
    return by_run(run_image(work, flags=GPU))


def test_a_program_that_uses_a_gpu_sees_it(tmp_path: Path, run_image: RunImage) -> None:
    work = tmp_path / "work"
    outputs = run_probe(
        run_image, work, [("main-count", "count"), ("main-dev", "dev")], 1
    )
    assert int(printed(work, outputs["main-count"])) >= 1
    dev = printed(work, outputs["main-dev"]).split()
    assert {"nvidiactl", "nvidia-uvm", "nvidia0"} <= set(dev)
    assert "nvidia-uvm-tools" not in dev and "nvidia-modeset" not in dev


def test_a_program_that_uses_no_gpu_cannot_name_one(
    tmp_path: Path, run_image: RunImage
) -> None:
    work = tmp_path / "work"
    outputs = run_probe(run_image, work, [("main-dev", "dev")], 0)
    assert not [
        name for name in printed(work, outputs["main-dev"]).split() if "nvidia" in name
    ]


def test_a_program_reads_nothing_an_earlier_one_left_in_gpu_memory(
    tmp_path: Path, run_image: RunImage
) -> None:
    work = tmp_path / "work"
    outputs = run_probe(
        run_image, work, [("main-write", "write"), ("main-read", "read")], 1
    )
    written, _ = map(int, printed(work, outputs["main-write"]).split())
    read, found = map(int, printed(work, outputs["main-read"]).split())
    assert written > 0 and read > 0
    assert found == 0
