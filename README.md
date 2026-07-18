# NVIDIA GPU Blower Controller

A small Linux service that sets NVIDIA GPU blower speed from GPU temperature.
It uses NVML, identifies each GPU by UUID, and leaves clocks, power limits,
drivers, and running jobs alone.

## The result that led to this script

On a dual RTX PRO 6000 Blackwell Max-Q workstation, a training job used about
300 W and drove one GPU to 83–87°C. Raising the 420 mm radiator and six 140 mm
case fans to full speed did not lower the GPU temperature. The GPU's own blower
still ran at about 59%.

This controller raised the GPU blower to about 75–79% at load. The same job then
ran at 71–74°C, with a live reading of 72°C. The job kept the same PID and VRAM
allocation. The host did not reboot.

That is one machine, not a promise. Your result will depend on your GPU, case,
room temperature, and workload.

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

## Install

First, list your GPU UUIDs:

```bash
nvidia-smi --query-gpu=uuid,name --format=csv,noheader
```

Install the files:

```bash
sudo install -m 0755 src/nvidia_gpu_blower_controller.py \
  /usr/local/sbin/nvidia-gpu-blower-controller.py
sudo install -m 0644 systemd/nvidia-gpu-blower-controller.service \
  /etc/systemd/system/nvidia-gpu-blower-controller.service
sudo install -m 0644 config/nvidia-gpu-blower-controller.env.example \
  /etc/default/nvidia-gpu-blower-controller
sudoedit /etc/default/nvidia-gpu-blower-controller
```

Replace both example values in `GPU_UUIDS`. Use one UUID for a one-GPU system.

Test the curve math without loading NVML:

```bash
python3 src/nvidia_gpu_blower_controller.py --self-test
```

Run the hardware check. This reads GPU state but does not change fan settings:

```bash
sudo sh -c 'set -a; . /etc/default/nvidia-gpu-blower-controller; \
  exec /usr/bin/python3 /usr/local/sbin/nvidia-gpu-blower-controller.py --check'
```

Only continue if the check finds the right GPUs and reports one fan per GPU.
Starting the service takes manual control of those fans. Test that step during a
maintenance window, not during a job you cannot afford to lose.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nvidia-gpu-blower-controller.service
systemctl status nvidia-gpu-blower-controller.service
journalctl -u nvidia-gpu-blower-controller.service -f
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

## Source

The public code comes from the controller first run on the author's workstation
on July 18, 2026. The live source had SHA-256
`7ad561d5761bb024497c29c5c8d75b76fdac29c17d11c6f9b39e318960569fe3`.
This public version removes the workstation name and its two GPU UUIDs. The fan
curve and control logic are unchanged.

## License

MIT
