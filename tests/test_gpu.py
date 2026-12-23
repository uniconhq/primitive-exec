"""A program's GPU: the input that asks for one, the box `/dev` that gives
it, and the driver calls that measure and wipe the GPUs, against a fake
driver. `test_image_gpu.py` runs them on a real GPU."""

# The fake driver's methods keep the driver's own names.
# ruff: noqa: N802

import ctypes
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from exec import box, gpu, inputs, programs, shared
from exec.compile.environment import LockedSet

MB = 2**20
DRIVER = gpu.Driver


class FakeCuda:
    """A driver with GPUs of `memory` bytes each, of which `free` are free,
    that hands memory out while it has room."""

    def __init__(self, memory: list[int], free: int, version: int = 13020) -> None:
        self.memory = memory
        self.free = free
        self.version = version
        self.set: list[tuple[int, int, int]] = []
        self.synchronized = 0
        self.next = 1 << 40

    def cuInit(self, flags: int) -> int:
        return 0

    def cuDriverGetVersion(self, version: Any) -> int:
        version._obj.value = self.version
        return 0

    def cuDeviceGetCount(self, count: Any) -> int:
        count._obj.value = len(self.memory)
        return 0

    def cuDeviceGet(self, device: Any, ordinal: int) -> int:
        device._obj.value = ordinal
        return 0

    def cuDeviceTotalMem_v2(self, total: Any, device: ctypes.c_int) -> int:
        total._obj.value = self.memory[device.value]
        return 0

    def cuDevicePrimaryCtxRetain(self, context: Any, device: ctypes.c_int) -> int:
        self.left = self.free
        return 0

    def cuCtxSetCurrent(self, context: ctypes.c_void_p) -> int:
        return 0

    def cuMemGetInfo_v2(self, free: Any, total: Any) -> int:
        free._obj.value = self.left
        return 0

    def cuMemAlloc_v2(self, pointer: Any, size: int) -> int:
        # Asking for all that is free fails, as the driver keeps some.
        if size >= self.left:
            return gpu.OUT_OF_MEMORY
        self.left -= size
        pointer._obj.value = self.next
        self.next += size
        return 0

    def cuMemsetD8_v2(self, pointer: int, value: int, size: int) -> int:
        self.set.append((pointer, value, size))
        return 0

    def cuCtxSynchronize(self) -> int:
        self.synchronized += 1
        return 0


def driver_of(cuda: FakeCuda) -> gpu.Driver:
    found = object.__new__(DRIVER)
    found.cuda = cuda  # type: ignore[assignment]
    return found


def test_measure_gives_the_count_the_smallest_memory_and_the_cuda_major() -> None:
    cuda = FakeCuda([24 * 1024 * MB, 16 * 1024 * MB], 0, version=13020)
    assert gpu.measure(driver_of(cuda)) == {
        "gpus": 2,
        "gpu_memory_mb": 16384,
        "cuda": 13,
    }


def test_a_wipe_zeroes_all_the_free_memory_of_every_gpu_it_can_take() -> None:
    free = 100 * MB + 12345
    cuda = FakeCuda([1024 * MB, 1024 * MB], free)
    gpu.wipe(driver_of(cuda))
    assert {value for _, value, _ in cuda.set} == {0}
    assert all(size % gpu.PAGE == 0 for _, _, size in cuda.set)
    zeroed = sum(size for _, _, size in cuda.set)
    assert 2 * (free - 2 * gpu.PAGE) <= zeroed < 2 * free
    assert cuda.synchronized == 2


def test_a_failing_call_is_named_with_its_error() -> None:
    cuda = FakeCuda([1024 * MB], 10 * MB)
    cuda.cuMemsetD8_v2 = lambda *_: 700  # type: ignore[method-assign]
    with pytest.raises(gpu.CudaError, match="cuMemsetD8_v2 failed with CUDA error 700"):
        gpu.wipe(driver_of(cuda))


def test_the_wipe_moves_into_its_cgroup_before_the_driver_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def loaded() -> gpu.Driver:
        seen.append((tmp_path / "cgroup.procs").read_text())
        return driver_of(FakeCuda([1024 * MB], 10 * MB))

    monkeypatch.setattr(gpu, "Driver", loaded)
    assert gpu.main(["wipe", str(tmp_path)]) == 0
    assert seen == ["0"]


def test_measure_prints_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gpu, "Driver", lambda: driver_of(FakeCuda([1024 * MB], 0)))
    assert gpu.main(["measure"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "gpus": 1,
        "gpu_memory_mb": 1024,
        "cuda": 13,
    }


def test_no_driver_is_an_error_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gpu, "LIBCUDA", "libcuda-absent.so.1")
    assert gpu.main(["measure"]) == 1
    assert "libcuda-absent.so.1" in capsys.readouterr().err
    assert gpu.main(["measure", "more"]) == 2


def program(**more: Any) -> dict[str, Any]:
    locked = LockedSet(Path("in/task/lock.json"), "task", "file:///store")
    source = {"program": [Path("in/p")], "language": "python", "environment": locked}
    return source | {"memory_limit": 64} | more


def test_a_program_uses_no_gpu_unless_it_asks() -> None:
    assert inputs.read_item("main-1", 1, program()).programs[0].gpus == 0
    assert inputs.read_item("main-1", 1, program(gpus=2)).programs[0].gpus == 2
    assert inputs.read_item("main-1", 1, program(gpus=1.0)).programs[0].gpus == 1


@pytest.mark.parametrize("given", [-1, 1.5, True, "1"])
def test_gpus_that_are_not_a_whole_number_are_refused(given: object) -> None:
    with pytest.raises(
        shared.PrimitiveError, match="gpus of run main-1 is not a whole"
    ):
        inputs.read_item("main-1", 1, program(gpus=given))


@pytest.fixture(autouse=True)
def bare_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The mounts of a privileged container, whose /proc nothing covers."""
    mounts = tmp_path / "mountinfo"
    mounts.write_text("25 20 0:22 / /proc rw - proc proc rw\n")
    monkeypatch.setattr(box, "MOUNTS", mounts)
    return mounts


def command_line(gpus: int, scratch: Path) -> list[str]:
    """isolate's, for a Python program that asks for `gpus`."""
    python = scratch / "bin" / "python3"
    python.parent.mkdir(exist_ok=True)
    python.touch()
    entry = inputs.read_item("main-1", 1, program(gpus=gpus)).programs[0]
    toolchain = SimpleNamespace(lock=None, folder=lambda: scratch)
    own = programs.Compiled("python", Path("main.py"), toolchain, "main.py")  # type: ignore[arg-type]
    return box.isolate_command(1, scratch / "meta", own.command(entry))


def test_only_a_program_that_asks_for_a_gpu_gets_the_gpus_dev(tmp_path: Path) -> None:
    for gpus, dev in ((0, box.BOX_DEV), (1, box.GPU_BOX_DEV)):
        assert f"--dir=dev={dev}:dev" in command_line(gpus, tmp_path)


def test_a_box_gets_the_containers_proc_only_where_docker_covers_it(
    tmp_path: Path, bare_proc: Path
) -> None:
    given = "--dir=proc=/proc:noexec"
    assert given not in command_line(0, tmp_path)
    with bare_proc.open("a") as mounts:
        mounts.write("26 25 0:22 /sys /proc/sys ro - proc proc rw\n")
    assert given in command_line(0, tmp_path)


def test_only_a_program_that_asks_for_a_gpu_gets_the_shim(tmp_path: Path) -> None:
    preload = f"--env=LD_PRELOAD={box.GPU_SHIM}"
    for gpus, shimmed in ((0, False), (1, True)):
        command = command_line(gpus, tmp_path)
        assert (preload in command) is shimmed


def fake_dev(
    tmp_path: Path, names: list[str], monkeypatch: pytest.MonkeyPatch
) -> list[Path]:
    dev = tmp_path / "dev"
    dev.mkdir()
    for name in names:
        (dev / name).touch()
    monkeypatch.setattr(box, "DEV", dev)
    monkeypatch.setattr(box, "BOX_DEV", tmp_path / "boxdev")
    monkeypatch.setattr(box, "GPU_BOX_DEV", tmp_path / "boxdev-gpu")
    bound: list[Path] = []
    monkeypatch.setattr(box, "mount", lambda source, *_: bound.append(source))
    return bound


def test_the_gpus_dev_holds_only_what_cuda_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gpus = ["nvidiactl", "nvidia-uvm", "nvidia0", "nvidia1"]
    others = ["nvidia-uvm-tools", "nvidia-modeset", "nvidia-caps", "sda", "dri"]
    bound = fake_dev(tmp_path, [*box.BOX_DEVICES, *gpus, *others], monkeypatch)
    box.set_up_devices()
    dev = tmp_path / "dev"
    assert sorted(bound) == sorted(
        [dev / name for name in box.BOX_DEVICES] * 2 + [dev / name for name in gpus]
    )
    shown = {each.name for each in (tmp_path / "boxdev-gpu").iterdir()}
    assert shown == {*box.BOX_DEVICES, *gpus, *box.BOX_LINKS, "shm"}


def test_a_machine_with_no_gpu_has_no_gpus_dev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dev(tmp_path, list(box.BOX_DEVICES), monkeypatch)
    box.set_up_devices()
    assert not (tmp_path / "boxdev-gpu").exists()


def test_a_wipe_that_fails_is_an_error_of_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(box, "WIPE_CGROUP", tmp_path / "wipe")
    ran: list[list[str]] = []

    def failed(command: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        ran.append(command)
        return subprocess.CompletedProcess(
            command, 1, b"", b"cuInit failed with CUDA error 100"
        )

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(
        shared.PrimitiveError, match="could not be wiped: cuInit failed"
    ):
        box.wipe_gpus()
    assert ran[0][2:] == [str(box.GPU_SCRIPT), "wipe", str(tmp_path / "wipe")]


class StopError(Exception):
    pass


def before_the_first_box(monkeypatch: pytest.MonkeyPatch, run: Any) -> list[str]:
    """What runs, of the wipe and the boxes, until the first box is made."""
    seen: list[str] = []
    monkeypatch.setattr(programs, "wipe_gpus", lambda: seen.append("wipe"))

    def fresh(number: int, size_kb: int) -> None:
        seen.append("box")
        raise StopError

    monkeypatch.setattr(programs, "fresh_box", fresh)
    monkeypatch.setattr(programs, "stage_data", lambda *_: None)
    monkeypatch.setattr(programs, "read_ahead", lambda *_: None)
    with pytest.raises(StopError):
        run()
    return seen


@pytest.mark.parametrize(("gpus", "seen"), [(0, ["box"]), (1, ["wipe", "box"])])
def test_one_program_that_uses_a_gpu_is_wiped_for_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gpus: int, seen: list[str]
) -> None:
    item = inputs.read_item("main-1", 1, program(gpus=gpus))
    compiled = {
        item.programs[0].source: SimpleNamespace(box_kb=lambda: 0, language="python")
    }

    def run() -> None:
        programs.run_item(tmp_path, item, compiled, tmp_path / "data")  # type: ignore[arg-type]

    assert before_the_first_box(monkeypatch, run) == seen


@pytest.mark.parametrize(
    ("gpus", "seen"), [((0, 0), ["box"]), ((0, 1), ["wipe", "box"])]
)
def test_programs_side_by_side_are_wiped_for_once_before_their_boxes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gpus: tuple[int, int],
    seen: list[str],
) -> None:
    given = {"programs": {"a": program(gpus=gpus[0]), "b": program(gpus=gpus[1])}}
    item = inputs.read_item("main-1", 1, given)
    own = SimpleNamespace(box_kb=lambda: 0, language="python")
    compiled = {each.source: own for each in item.programs}

    def run() -> None:
        programs.run_programs(tmp_path, item, compiled, tmp_path, tmp_path)  # type: ignore[arg-type]

    assert before_the_first_box(monkeypatch, run) == seen
