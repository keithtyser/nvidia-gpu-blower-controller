#!/usr/bin/env bash
set -Eeuo pipefail

readonly SERVICE_NAME="nvidia-gpu-blower-controller.service"
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
readonly SOURCE_SCRIPT="${SCRIPT_DIR}/src/nvidia_gpu_blower_controller.py"
readonly SOURCE_UNIT="${SCRIPT_DIR}/systemd/nvidia-gpu-blower-controller.service"
readonly DEST_SCRIPT="/usr/local/sbin/nvidia-gpu-blower-controller.py"
readonly DEST_UNIT="/etc/systemd/system/${SERVICE_NAME}"
readonly DEST_CONFIG="/etc/default/nvidia-gpu-blower-controller"

ASSUME_YES=0
CHECK_ONLY=0
NO_START=0
declare -a REQUESTED_UUIDS=()

usage() {
    cat <<'EOF'
Usage: sudo ./install.sh [options]

Detect supported NVIDIA GPUs, run a no-write fan compatibility check, install
the controller, and optionally enable it.

Options:
  --check-only       Detect GPUs and run checks without installing files.
  --no-start         Install and configure, but do not enable or start service.
  --gpu UUID         Select one detected GPU. Repeat to select more than one.
  -y, --yes          Accept prompts, including service activation.
  -h, --help         Show this help.

The default is to select every detected NVIDIA GPU. The compatibility check
stops before installation if any selected GPU lacks the required single-blower
NVML interface.
EOF
}

info() {
    printf 'INFO: %s\n' "$*"
}

die() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

confirm() {
    local prompt=$1
    local answer
    if (( ASSUME_YES )); then
        return 0
    fi
    read -r -p "${prompt} [y/N] " answer
    [[ ${answer} =~ ^[Yy]$ ]]
}

trim() {
    local value=$1
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    printf '%s' "${value}"
}

while (( $# )); do
    case "$1" in
        --check-only)
            CHECK_ONLY=1
            shift
            ;;
        --no-start)
            NO_START=1
            shift
            ;;
        --gpu)
            (( $# >= 2 )) || die "--gpu requires a UUID"
            REQUESTED_UUIDS+=("$2")
            shift 2
            ;;
        --gpu=*)
            REQUESTED_UUIDS+=("${1#*=}")
            shift
            ;;
        -y|--yes)
            ASSUME_YES=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown option: $1 (use --help)"
            ;;
    esac
done

(( EUID == 0 )) || die "run this installer with sudo"
[[ $(uname -s) == "Linux" ]] || die "this installer supports Linux only"
[[ -r ${SOURCE_SCRIPT} ]] || die "missing ${SOURCE_SCRIPT}"
[[ -r ${SOURCE_UNIT} ]] || die "missing ${SOURCE_UNIT}"

declare -a required_commands=(nvidia-smi python3 systemctl)
if (( ! CHECK_ONLY )); then
    required_commands+=(install mktemp)
fi
for command_name in "${required_commands[@]}"; do
    command -v "${command_name}" >/dev/null 2>&1 \
        || die "required command not found: ${command_name}"
done

if (( ! CHECK_ONLY )) && [[ ! -d /run/systemd/system ]]; then
    die "systemd is not running"
fi

service_state=$(systemctl is-active "${SERVICE_NAME}" 2>/dev/null || true)
case "${service_state}" in
    active|activating|deactivating|reloading)
        die "${SERVICE_NAME} is ${service_state}; this installer will not replace an active controller"
        ;;
esac

gpu_output=$(nvidia-smi --query-gpu=uuid,name --format=csv,noheader 2>&1) \
    || die "nvidia-smi failed: ${gpu_output}"

declare -a DETECTED_UUIDS=()
declare -A DETECTED_NAMES=()
while IFS= read -r line; do
    [[ -n ${line//[[:space:]]/} ]] || continue
    [[ ${line} == *,* ]] || die "could not parse nvidia-smi line: ${line}"
    uuid=$(trim "${line%%,*}")
    name=$(trim "${line#*,}")
    [[ ${uuid} == GPU-* ]] || die "unexpected GPU UUID: ${uuid}"
    DETECTED_UUIDS+=("${uuid}")
    DETECTED_NAMES["${uuid}"]="${name}"
done <<< "${gpu_output}"

(( ${#DETECTED_UUIDS[@]} > 0 )) || die "no NVIDIA GPUs detected"

declare -a SELECTED_UUIDS=()
declare -A SELECTED_SEEN=()
if (( ${#REQUESTED_UUIDS[@]} > 0 )); then
    for uuid in "${REQUESTED_UUIDS[@]}"; do
        [[ -n ${DETECTED_NAMES[${uuid}]+present} ]] \
            || die "requested GPU was not detected: ${uuid}"
        if [[ -z ${SELECTED_SEEN[${uuid}]+present} ]]; then
            SELECTED_UUIDS+=("${uuid}")
            SELECTED_SEEN["${uuid}"]=1
        fi
    done
else
    SELECTED_UUIDS=("${DETECTED_UUIDS[@]}")
fi

printf 'Detected and selected %d NVIDIA GPU(s):\n' "${#SELECTED_UUIDS[@]}"
for uuid in "${SELECTED_UUIDS[@]}"; do
    printf '  - %s (%s)\n' "${DETECTED_NAMES[${uuid}]}" "${uuid}"
done

if ! confirm "Continue with these GPUs?"; then
    info "cancelled; no files or fan settings changed"
    exit 0
fi

GPU_UUIDS_CSV=$(IFS=,; printf '%s' "${SELECTED_UUIDS[*]}")

info "testing fan-curve calculations"
python3 "${SOURCE_SCRIPT}" --self-test

info "running compatibility check; this does not change fan settings"
GPU_UUIDS="${GPU_UUIDS_CSV}" python3 "${SOURCE_SCRIPT}" --check
info "compatibility check passed"

if (( CHECK_ONLY )); then
    info "check-only mode complete; no files or fan settings changed"
    exit 0
fi

declare -a existing_paths=()
for path in "${DEST_SCRIPT}" "${DEST_UNIT}" "${DEST_CONFIG}"; do
    [[ -e ${path} ]] && existing_paths+=("${path}")
done
if (( ${#existing_paths[@]} > 0 )); then
    printf 'An inactive installation already has these files:\n'
    printf '  - %s\n' "${existing_paths[@]}"
    if ! confirm "Replace these files?"; then
        info "cancelled; existing files were not changed"
        exit 0
    fi
fi

config_tmp=""
cleanup() {
    if [[ -n ${config_tmp} && -e ${config_tmp} ]]; then
        rm -f -- "${config_tmp}"
    fi
}
trap cleanup EXIT

config_tmp=$(mktemp)
printf '# Generated by nvidia-gpu-blower-controller install.sh\nGPU_UUIDS=%s\n' \
    "${GPU_UUIDS_CSV}" > "${config_tmp}"

[[ -d /etc/default ]] || install -d -m 0755 /etc/default
install -m 0755 "${SOURCE_SCRIPT}" "${DEST_SCRIPT}"
install -m 0644 "${SOURCE_UNIT}" "${DEST_UNIT}"
install -m 0644 "${config_tmp}" "${DEST_CONFIG}"
systemctl daemon-reload

info "installed controller and UUID configuration"
if (( NO_START )); then
    info "service was not enabled or started"
    printf 'To activate it later:\n  sudo systemctl enable --now %s\n' "${SERVICE_NAME}"
    exit 0
fi

if ! confirm "Enable and start manual GPU fan control now?"; then
    info "installed, but not enabled or started"
    printf 'To activate it later:\n  sudo systemctl enable --now %s\n' "${SERVICE_NAME}"
    exit 0
fi

if ! systemctl enable --now "${SERVICE_NAME}"; then
    systemctl disable --now "${SERVICE_NAME}" >/dev/null 2>&1 || true
    die "service failed to start and was disabled"
fi

sleep 2
if ! systemctl is-active --quiet "${SERVICE_NAME}"; then
    if command -v journalctl >/dev/null 2>&1; then
        journalctl -u "${SERVICE_NAME}" -n 25 --no-pager >&2 || true
    fi
    systemctl disable --now "${SERVICE_NAME}" >/dev/null 2>&1 || true
    die "service did not stay active and was disabled"
fi

systemctl show "${SERVICE_NAME}" \
    -p ActiveState -p SubState -p NRestarts --no-pager
info "installation complete"
printf 'Monitor with:\n  journalctl -u %s -f\n' "${SERVICE_NAME}"
