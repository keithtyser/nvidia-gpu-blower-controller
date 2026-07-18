# AGENTS.md

This repository installs a root service that takes manual control of supported
NVIDIA GPU blowers. Treat running GPU jobs as protected workloads.

## Non-negotiable safety rules

- Never reboot the host as part of installation or diagnosis.
- Never stop, pause, signal, or replace a GPU job.
- Never change GPU clocks, power limits, persistence mode, drivers, CUDA, or
  process state.
- Never start manual fan control without clear user approval.
- Never use `--yes` to bypass the activation prompt unless the user explicitly
  asked for unattended installation and activation.
- If any GPU, fan count, temperature limit, or job state is unclear, stop and
  ask the user.

## Repository map

- `install.sh`: GPU detection, compatibility check, installation, and optional
  activation.
- `src/nvidia_gpu_blower_controller.py`: controller and built-in curve test.
- `systemd/nvidia-gpu-blower-controller.service`: hardened service unit.
- `config/nvidia-gpu-blower-controller.env.example`: manual configuration
  example.
- `tests/test_install.sh`: installer detection tests with mocked commands.

## Agent installation protocol

1. Record the current workload without changing it:

   ```bash
   nvidia-smi
   systemctl is-active nvidia-gpu-blower-controller.service || true
   ```

2. Run detection and the no-write compatibility check:

   ```bash
   sudo ./install.sh --check-only --yes
   ```

   This may create a lock file under `/run`, but it does not write fan settings.

3. Report the detected GPU names, UUID count, fan count result, and any active
   compute processes. Do not continue after a failed or ambiguous check.

4. If the user approved file installation but not activation:

   ```bash
   sudo ./install.sh --no-start --yes
   ```

5. If the user explicitly approved installation and immediate activation:

   ```bash
   sudo ./install.sh --yes
   ```

6. Verify the protected jobs and service after activation:

   ```bash
   systemctl show nvidia-gpu-blower-controller.service \
     -p ActiveState -p SubState -p NRestarts --no-pager
   nvidia-smi
   journalctl -u nvidia-gpu-blower-controller.service -n 30 --no-pager
   ```

   Compare job PIDs and VRAM use with the pre-install snapshot. A changed or
   missing job is a failure even if the fan controller is active.

## Compatibility boundaries

- Linux and systemd are required.
- The selected NVIDIA driver must expose NVML manual fan control.
- Each selected GPU must report exactly one blower.
- Consumer cards with several independent fans will fail the compatibility
  check and must not be forced through it.
- GPU UUIDs are detected automatically. Use repeated `--gpu GPU-...` arguments
  only when the user wants a subset of detected GPUs.

## Development checks

Run these before committing installer or controller changes:

```bash
bash -n install.sh
bash tests/test_install.sh
python3 src/nvidia_gpu_blower_controller.py --self-test
```

Run `shellcheck install.sh tests/test_install.sh` when ShellCheck is available.
Do not commit real GPU UUIDs, hostnames, passwords, tokens, logs, or job data.
