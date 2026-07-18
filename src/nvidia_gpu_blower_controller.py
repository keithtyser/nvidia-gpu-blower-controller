#!/usr/bin/env python3
"""Temperature-based controller for supported NVIDIA GPU blowers.

This service controls only the built-in blowers on explicitly configured GPUs.
It never changes clocks, power limits, persistence mode, driver state, or GPU
processes.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


VERSION = "1.0.0"
GPU_UUIDS_ENV_VAR = "GPU_UUIDS"

# Linear interpolation is used between points.
FAN_CURVE = (
    (45, 30),
    (50, 40),
    (55, 50),
    (60, 60),
    (65, 70),
    (70, 75),
    (75, 80),
    (80, 90),
    (83, 100),
)

POLL_SECONDS = 2.0
STATUS_SECONDS = 30.0
HYSTERESIS_C = 2
MIN_WRITE_DELTA_PCT = 2
MAX_RAMP_DOWN_PCT = 5
RAMP_DOWN_INTERVAL_SECONDS = 5.0
EMERGENCY_TEMP_C = 83
FAILURE_LIMIT = 3

NVML_SUCCESS = 0
NVML_TEMPERATURE_GPU = 0
NVML_FAN_POLICY_AUTO = 0
NVML_FAN_POLICY_MANUAL = 1
NVML_UUID_BUFFER_SIZE = 96

LOCK_PATH = Path("/run/nvidia-gpu-blower-controller/controller.lock")


def configured_gpu_uuids() -> tuple[str, ...]:
    """Read and validate the comma-separated GPU UUID allowlist."""
    raw = os.environ.get(GPU_UUIDS_ENV_VAR, "")
    uuids = tuple(value.strip() for value in raw.split(",") if value.strip())
    if not uuids:
        raise RuntimeError(
            f"{GPU_UUIDS_ENV_VAR} is empty; list each GPU UUID explicitly"
        )
    if len(set(uuids)) != len(uuids):
        raise RuntimeError(f"{GPU_UUIDS_ENV_VAR} contains a duplicate UUID")
    invalid = [uuid for uuid in uuids if not uuid.startswith("GPU-")]
    if invalid:
        raise RuntimeError(
            f"invalid GPU UUID in {GPU_UUIDS_ENV_VAR}: {', '.join(invalid)}"
        )
    return uuids


def log(level: str, message: str) -> None:
    print(f"{level}: {message}", flush=True)


def target_for_temperature(temp_c: int) -> int:
    """Return an interpolated fan target from the configured curve."""
    if temp_c <= FAN_CURVE[0][0]:
        return FAN_CURVE[0][1]
    if temp_c >= FAN_CURVE[-1][0]:
        return FAN_CURVE[-1][1]

    for (low_t, low_f), (high_t, high_f) in zip(FAN_CURVE, FAN_CURVE[1:]):
        if low_t <= temp_c <= high_t:
            fraction = (temp_c - low_t) / (high_t - low_t)
            return int(round(low_f + fraction * (high_f - low_f)))
    raise AssertionError("fan curve interpolation fell through")


def systemd_notify(message: str) -> None:
    """Send READY/WATCHDOG/STATUS messages without an external dependency."""
    notify_socket = os.environ.get("NOTIFY_SOCKET")
    if not notify_socket:
        return
    address = "\0" + notify_socket[1:] if notify_socket.startswith("@") else notify_socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
        notifier.connect(address)
        notifier.sendall(message.encode("utf-8"))


class NvmlError(RuntimeError):
    pass


class Nvml:
    def __init__(self) -> None:
        self.lib = ctypes.CDLL("libnvidia-ml.so.1")
        self._u = ctypes.c_uint
        self._p = ctypes.c_void_p
        self._bind()
        self.initialized = False

    def _bind_function(self, name: str, argtypes: list[object]) -> None:
        function = getattr(self.lib, name)
        function.argtypes = argtypes
        function.restype = ctypes.c_int

    def _bind(self) -> None:
        u, p = self._u, self._p
        self.lib.nvmlInit_v2.restype = ctypes.c_int
        self.lib.nvmlShutdown.restype = ctypes.c_int
        self.lib.nvmlErrorString.argtypes = [ctypes.c_int]
        self.lib.nvmlErrorString.restype = ctypes.c_char_p
        self._bind_function("nvmlDeviceGetCount_v2", [ctypes.POINTER(u)])
        self._bind_function("nvmlDeviceGetHandleByIndex_v2", [u, ctypes.POINTER(p)])
        self._bind_function("nvmlDeviceGetUUID", [p, ctypes.c_char_p, u])
        self._bind_function("nvmlDeviceGetNumFans", [p, ctypes.POINTER(u)])
        self._bind_function("nvmlDeviceGetTemperature", [p, u, ctypes.POINTER(u)])
        self._bind_function("nvmlDeviceGetFanSpeed_v2", [p, u, ctypes.POINTER(u)])
        self._bind_function("nvmlDeviceGetFanControlPolicy_v2", [p, u, ctypes.POINTER(u)])
        self._bind_function("nvmlDeviceSetFanSpeed_v2", [p, u, u])
        self._bind_function("nvmlDeviceSetFanControlPolicy", [p, u, u])

    def error_string(self, result: int) -> str:
        raw = self.lib.nvmlErrorString(result)
        return raw.decode("utf-8", "replace") if raw else f"NVML error {result}"

    def check(self, result: int, operation: str) -> None:
        if result != NVML_SUCCESS:
            raise NvmlError(f"{operation}: {result} {self.error_string(result)}")

    def init(self) -> None:
        self.check(self.lib.nvmlInit_v2(), "nvmlInit_v2")
        self.initialized = True

    def shutdown(self) -> None:
        if self.initialized:
            result = self.lib.nvmlShutdown()
            if result != NVML_SUCCESS:
                log("WARNING", f"nvmlShutdown: {result} {self.error_string(result)}")
            self.initialized = False

    def handles_by_uuid(self) -> dict[str, ctypes.c_void_p]:
        count = self._u()
        self.check(self.lib.nvmlDeviceGetCount_v2(ctypes.byref(count)), "get device count")
        devices: dict[str, ctypes.c_void_p] = {}
        for index in range(count.value):
            handle = self._p()
            self.check(
                self.lib.nvmlDeviceGetHandleByIndex_v2(self._u(index), ctypes.byref(handle)),
                f"get device handle {index}",
            )
            buffer = ctypes.create_string_buffer(NVML_UUID_BUFFER_SIZE)
            self.check(
                self.lib.nvmlDeviceGetUUID(handle, buffer, self._u(len(buffer))),
                f"get UUID for device {index}",
            )
            devices[buffer.value.decode("ascii")] = handle
        return devices

    def num_fans(self, handle: ctypes.c_void_p) -> int:
        value = self._u()
        self.check(self.lib.nvmlDeviceGetNumFans(handle, ctypes.byref(value)), "get fan count")
        return value.value

    def temperature(self, handle: ctypes.c_void_p) -> int:
        value = self._u()
        self.check(
            self.lib.nvmlDeviceGetTemperature(
                handle, self._u(NVML_TEMPERATURE_GPU), ctypes.byref(value)
            ),
            "get GPU temperature",
        )
        return value.value

    def fan_speed(self, handle: ctypes.c_void_p, fan: int = 0) -> int:
        value = self._u()
        self.check(
            self.lib.nvmlDeviceGetFanSpeed_v2(handle, self._u(fan), ctypes.byref(value)),
            "get fan speed",
        )
        return value.value

    def fan_policy(self, handle: ctypes.c_void_p, fan: int = 0) -> int:
        value = self._u(999)
        self.check(
            self.lib.nvmlDeviceGetFanControlPolicy_v2(
                handle, self._u(fan), ctypes.byref(value)
            ),
            "get fan policy",
        )
        return value.value

    def set_fan_speed(self, handle: ctypes.c_void_p, speed: int, fan: int = 0) -> None:
        self.check(
            self.lib.nvmlDeviceSetFanSpeed_v2(
                handle, self._u(fan), self._u(max(0, min(100, speed)))
            ),
            f"set fan {fan} to {speed}%",
        )

    def set_fan_policy(self, handle: ctypes.c_void_p, policy: int, fan: int = 0) -> None:
        self.check(
            self.lib.nvmlDeviceSetFanControlPolicy(
                handle, self._u(fan), self._u(policy)
            ),
            f"set fan {fan} policy to {policy}",
        )


@dataclass
class GpuState:
    uuid: str
    handle: ctypes.c_void_p
    short_name: str
    last_target: int
    last_down_time: float
    failures: int = 0
    touched: bool = False


class Controller:
    def __init__(self, check_only: bool = False) -> None:
        self.check_only = check_only
        self.nvml = Nvml()
        self.stop_event = threading.Event()
        self.gpus: list[GpuState] = []
        self.lock_file = None

    def acquire_lock(self) -> None:
        LOCK_PATH.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        self.lock_file = LOCK_PATH.open("w", encoding="ascii")
        try:
            fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another controller instance already holds the lock") from error
        self.lock_file.write(f"{os.getpid()}\n")
        self.lock_file.flush()

    def discover(self) -> None:
        expected_gpu_uuids = configured_gpu_uuids()
        available = self.nvml.handles_by_uuid()
        missing = [uuid for uuid in expected_gpu_uuids if uuid not in available]
        if missing:
            raise RuntimeError(f"configured GPUs are missing: {', '.join(missing)}")

        now = time.monotonic()
        for index, uuid in enumerate(expected_gpu_uuids):
            handle = available[uuid]
            fan_count = self.nvml.num_fans(handle)
            if fan_count != 1:
                raise RuntimeError(f"{uuid} reports {fan_count} fans; expected exactly 1")
            speed = self.nvml.fan_speed(handle)
            policy = self.nvml.fan_policy(handle)
            temperature = self.nvml.temperature(handle)
            target = target_for_temperature(temperature)
            self.gpus.append(
                GpuState(
                    uuid=uuid,
                    handle=handle,
                    short_name=f"GPU{index}",
                    last_target=speed,
                    last_down_time=now,
                )
            )
            log(
                "INFO",
                f"{index} {uuid}: temp={temperature}C speed={speed}% "
                f"policy={policy} calculated_target={target}%",
            )

    def set_target(self, gpu: GpuState, target: int, reason: str) -> None:
        self.nvml.set_fan_speed(gpu.handle, target)
        gpu.touched = True
        policy = self.nvml.fan_policy(gpu.handle)
        if policy != NVML_FAN_POLICY_MANUAL:
            raise RuntimeError(
                f"{gpu.short_name}: manual policy readback was {policy} after fan write"
            )
        gpu.last_target = target
        log("INFO", f"{gpu.short_name}: target={target}% ({reason})")

    def initialize_targets(self) -> None:
        for gpu in self.gpus:
            temperature = self.nvml.temperature(gpu.handle)
            target = target_for_temperature(temperature)
            self.set_target(gpu, target, f"startup temp={temperature}C")

    def fail_high(self, gpu: GpuState, reason: str) -> None:
        try:
            self.set_target(gpu, 100, f"FAILSAFE {reason}")
        except Exception as error:  # Best effort when NVML is already unhealthy.
            log("CRITICAL", f"{gpu.short_name}: unable to command 100% failsafe: {error}")

    def update_gpu(self, gpu: GpuState, now: float) -> tuple[int, int]:
        policy = self.nvml.fan_policy(gpu.handle)
        if policy != NVML_FAN_POLICY_MANUAL:
            log("WARNING", f"{gpu.short_name}: manual policy was lost; reasserting")
            self.set_target(gpu, gpu.last_target, "manual policy reassertion")

        try:
            temperature = self.nvml.temperature(gpu.handle)
            gpu.failures = 0
        except Exception as error:
            gpu.failures += 1
            log(
                "ERROR",
                f"{gpu.short_name}: temperature read failure "
                f"{gpu.failures}/{FAILURE_LIMIT}: {error}",
            )
            self.fail_high(gpu, "temperature unavailable")
            if gpu.failures >= FAILURE_LIMIT:
                raise RuntimeError(
                    f"{gpu.short_name}: repeated temperature failures; restarting controller"
                ) from error
            return -1, gpu.last_target

        raw_target = target_for_temperature(temperature)
        if temperature >= EMERGENCY_TEMP_C:
            desired = 100
        elif raw_target > gpu.last_target:
            desired = raw_target
        elif raw_target < gpu.last_target:
            # On cooling, evaluate the curve two degrees warmer and limit the
            # downward step.  This prevents hunting around a boundary.
            held_target = target_for_temperature(temperature + HYSTERESIS_C)
            held_target = min(gpu.last_target, held_target)
            desired = max(raw_target, held_target, gpu.last_target - MAX_RAMP_DOWN_PCT)
            if now - gpu.last_down_time < RAMP_DOWN_INTERVAL_SECONDS:
                desired = gpu.last_target
        else:
            desired = raw_target

        desired = max(30, min(100, desired))
        if abs(desired - gpu.last_target) >= MIN_WRITE_DELTA_PCT:
            previous_target = gpu.last_target
            direction = "rising" if desired > gpu.last_target else "cooling"
            self.set_target(gpu, desired, f"{direction} temp={temperature}C")
            if desired < previous_target:
                gpu.last_down_time = now
        return temperature, gpu.last_target

    def restore_auto(self) -> None:
        for gpu in self.gpus:
            if not gpu.touched:
                continue
            try:
                self.nvml.set_fan_policy(gpu.handle, NVML_FAN_POLICY_AUTO)
                policy = self.nvml.fan_policy(gpu.handle)
                if policy != NVML_FAN_POLICY_AUTO:
                    raise RuntimeError(f"automatic policy readback was {policy}")
                log("INFO", f"{gpu.short_name}: NVIDIA automatic fan policy restored")
            except Exception as error:
                log("CRITICAL", f"{gpu.short_name}: automatic restore failed: {error}")
                self.fail_high(gpu, "automatic restore failed")

    def handle_signal(self, signum: int, _frame: object) -> None:
        log("INFO", f"received signal {signum}; stopping cleanly")
        self.stop_event.set()

    def run(self) -> int:
        self.acquire_lock()
        self.nvml.init()
        try:
            self.discover()
            if self.check_only:
                log("INFO", "read-only hardware check passed; no fan settings changed")
                return 0

            signal.signal(signal.SIGTERM, self.handle_signal)
            signal.signal(signal.SIGINT, self.handle_signal)
            self.initialize_targets()
            systemd_notify(
                f"READY=1\nSTATUS=Controlling {len(self.gpus)} GPU blowers; v{VERSION}"
            )
            log("INFO", f"controller v{VERSION} ready; curve={FAN_CURVE}")

            last_status = 0.0
            while not self.stop_event.is_set():
                loop_started = time.monotonic()
                status: list[str] = []
                for gpu in self.gpus:
                    temperature, target = self.update_gpu(gpu, loop_started)
                    temp_text = "unknown" if temperature < 0 else f"{temperature}C"
                    status.append(f"{gpu.short_name}={temp_text}/{target}%")

                status_text = " ".join(status)
                if loop_started - last_status >= STATUS_SECONDS:
                    log("INFO", f"status {status_text}")
                    last_status = loop_started
                systemd_notify(f"WATCHDOG=1\nSTATUS={status_text}")
                self.stop_event.wait(POLL_SECONDS)
            return 0
        finally:
            if not self.check_only:
                self.restore_auto()
            self.nvml.shutdown()


def self_test() -> int:
    expected = {
        0: 30,
        45: 30,
        50: 40,
        55: 50,
        60: 60,
        65: 70,
        70: 75,
        72: 77,
        75: 80,
        80: 90,
        83: 100,
        100: 100,
    }
    for temperature, target in expected.items():
        actual = target_for_temperature(temperature)
        if actual != target:
            raise AssertionError(
                f"curve self-test failed at {temperature}C: expected {target}, got {actual}"
            )
    values = [target_for_temperature(temperature) for temperature in range(0, 121)]
    if values != sorted(values):
        raise AssertionError("fan curve is not monotonic")
    log("INFO", "self-test passed")
    return 0


def parse_args(arguments: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="perform read-only NVML/GPU discovery and exit",
    )
    mode.add_argument(
        "--self-test",
        action="store_true",
        help="test curve calculations without loading NVML",
    )
    parser.add_argument("--version", action="version", version=VERSION)
    return parser.parse_args(list(arguments))


def main(arguments: Iterable[str] = sys.argv[1:]) -> int:
    args = parse_args(arguments)
    if args.self_test:
        return self_test()
    controller = Controller(check_only=args.check)
    try:
        return controller.run()
    except Exception as error:
        log("CRITICAL", str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
