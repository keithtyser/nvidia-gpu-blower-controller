# NVIDIA GPU Blower Controller

A small Linux service that sets NVIDIA GPU blower speed from GPU temperature.
It uses NVML, identifies each GPU by UUID, and leaves clocks, power limits,
drivers, and running jobs alone.

## Quick install

```bash
git clone https://github.com/keithtyser/nvidia-gpu-blower-controller.git
cd nvidia-gpu-blower-controller
sudo ./install.sh
```

The installer:

1. Detects NVIDIA GPUs and their UUIDs.
2. Runs the curve self-test.
3. Runs a compatibility check without changing fan settings.
4. Installs the controller, systemd unit, and generated UUID configuration.
5. Asks before it enables or starts manual fan control.

Useful options:

```text
--check-only       Detect and test without installing files.
--no-start         Install without enabling or starting the service.
--gpu GPU-...      Select one detected GPU; repeat for more than one.
--yes              Accept prompts, including service activation.
```

AI agents should read [`AGENTS.md`](AGENTS.md) before installing. Its default
workflow checks compatibility and protects running GPU jobs before activation.

## Fan curve

The controller joins these points with straight lines:

| GPU temperature | Blower target |
|---:|---:|
| 45°C | 30% |
| 50°C | 40% |
| 55°C | 50% |
| 60°C | 60% |
| 65°C | 70% |
| 70°C | 75% |
| 75°C | 80% |
| 80°C | 90% |
| 83°C | 100% |

The service checks temperature every two seconds. Hysteresis and a slow ramp
down keep the fan from hunting near a curve point.

## Safety rules built into the controller

- It controls only GPU UUIDs listed in `GPU_UUIDS`.
- It requires each listed GPU to report exactly one blower.
- It takes a process lock, so two copies cannot run at once.
- It changes blower speed only.
- It commands 100% after a temperature-read failure.
- It exits after three failed reads so systemd can restart it.
- It restores NVIDIA's automatic fan policy on a clean exit.
- The systemd unit uses a watchdog and restarts the process if it fails.

## Requirements

- Linux with systemd
- Python 3.10 or newer
- NVIDIA's driver and `libnvidia-ml.so.1`
- A GPU and driver that expose NVML manual fan control
- Root access for fan writes

Not every NVIDIA GPU supports `nvmlDeviceSetFanSpeed_v2`. Run the read-only
check before you start the service.

## Check without installing

```bash
sudo ./install.sh --check-only
```

This detects GPUs and verifies the required NVML calls. It does not change fan
settings or install files. It may create a process lock under `/run`.

## Install without starting

```bash
sudo ./install.sh --no-start
```

Activate the installed service later with:

```bash
sudo systemctl enable --now nvidia-gpu-blower-controller.service
```

## Stop and return control to NVIDIA

```bash
sudo systemctl disable --now nvidia-gpu-blower-controller.service
```

On a clean stop, the script restores NVIDIA's automatic fan policy. Confirm the
fan state and temperature after any change.

## Change the curve

Edit `FAN_CURVE` near the top of the script, then run `--self-test`. Keep the
points ordered by temperature. Make small changes and watch temperature and fan
speed under a safe test load.

## Development

```bash
bash -n install.sh
bash tests/test_install.sh
python3 src/nvidia_gpu_blower_controller.py --self-test
```

## License

MIT
