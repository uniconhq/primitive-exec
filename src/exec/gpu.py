"""The machine's NVIDIA GPUs, through the driver's own library,
`libcuda.so.1`, which NVIDIA's container toolkit mounts into a job's
container: what they have, and wiping their free memory.

Python's standard library alone, so it runs as a script, apart from exec:

    python3 -I gpu.py measure
    python3 -I gpu.py wipe <cgroup>

`measure` prints the GPUs' count, the smallest one's memory in MB and the
major of the newest CUDA the driver runs, as JSON, the figures a grading
machine's setup script labels it by, read there with its own copy of
these calls, since setup pulls no exec. `wipe` fills every GPU's free
memory with zeros, from inside `<cgroup>`, so its own memory is not the
step's; exec runs it before each box of a program that uses a GPU. Its
memory goes back to the driver when it exits.
"""

import ctypes
import json
import sys
from pathlib import Path

LIBCUDA = "libcuda.so.1"
OUT_OF_MEMORY = 2
"""`CUDA_ERROR_OUT_OF_MEMORY`."""
PAGE = 2 * 2**20
"""The driver's page: a wipe asks for whole pages, so it zeroes all it is
given."""


class CudaError(Exception):
    pass


class Driver:
    """`libcuda.so.1`, initialised."""

    def __init__(self) -> None:
        self.cuda = ctypes.CDLL(LIBCUDA)
        self.cuda.cuMemAlloc_v2.argtypes = [
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.c_size_t,
        ]
        self.cuda.cuMemsetD8_v2.argtypes = [
            ctypes.c_uint64,
            ctypes.c_ubyte,
            ctypes.c_size_t,
        ]
        self.call("cuInit", 0)

    def call(self, name: str, *arguments: object) -> None:
        code = getattr(self.cuda, name)(*arguments)
        if code != 0:
            raise CudaError(f"{name} failed with CUDA error {code}")

    def devices(self) -> list[ctypes.c_int]:
        count = ctypes.c_int()
        self.call("cuDeviceGetCount", ctypes.byref(count))
        found = []
        for ordinal in range(count.value):
            device = ctypes.c_int()
            self.call("cuDeviceGet", ctypes.byref(device), ordinal)
            found.append(device)
        return found


def measure(driver: Driver) -> dict[str, int]:
    """The GPUs' count, the smallest one's memory in MB, and the major of
    the newest CUDA the driver runs, which it gives as 1000 * major + 10 *
    minor."""
    version = ctypes.c_int()
    driver.call("cuDriverGetVersion", ctypes.byref(version))
    memory = []
    for device in driver.devices():
        total = ctypes.c_size_t()
        driver.call("cuDeviceTotalMem_v2", ctypes.byref(total), device)
        memory.append(total.value // 2**20)
    return {
        "gpus": len(memory),
        "gpu_memory_mb": min(memory, default=0),
        "cuda": version.value // 1000,
    }


def wipe(driver: Driver) -> None:
    """Every GPU's free memory taken in pieces of whole pages, each piece
    halved when the GPU has no room for it, down to one page, and set to
    zeros. Nothing is freed: the pieces go back when the process ends. The
    memory the wipe's own context takes is not reached: that rests on the
    Linux driver zeroing freed memory, as its code does on Turing and newer
    GPUs, though NVIDIA does not promise it."""
    for device in driver.devices():
        context = ctypes.c_void_p()
        driver.call("cuDevicePrimaryCtxRetain", ctypes.byref(context), device)
        driver.call("cuCtxSetCurrent", context)
        free, total = ctypes.c_size_t(), ctypes.c_size_t()
        driver.call("cuMemGetInfo_v2", ctypes.byref(free), ctypes.byref(total))
        pages = free.value // PAGE
        while pages:
            pointer = ctypes.c_uint64()
            code = driver.cuda.cuMemAlloc_v2(ctypes.byref(pointer), pages * PAGE)
            if code == OUT_OF_MEMORY:
                pages //= 2
                continue
            if code != 0:
                raise CudaError(f"cuMemAlloc_v2 failed with CUDA error {code}")
            driver.call("cuMemsetD8_v2", pointer.value, 0, pages * PAGE)
        # A memset runs on the GPU after the call returns.
        driver.call("cuCtxSynchronize")


def main(argv: list[str]) -> int:
    try:
        match argv:
            case ["measure"]:
                print(json.dumps(measure(Driver())))
            case ["wipe", cgroup]:
                (Path(cgroup) / "cgroup.procs").write_text("0")
                wipe(Driver())
            case _:
                print("usage: gpu.py measure | gpu.py wipe <cgroup>", file=sys.stderr)
                return 2
    except (OSError, CudaError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
