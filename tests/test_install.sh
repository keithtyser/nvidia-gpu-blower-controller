#!/usr/bin/env bash
set -Eeuo pipefail

readonly REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd)"
test_dir=$(mktemp -d)
trap 'rm -rf -- "${test_dir}"' EXIT
mkdir -p "${test_dir}/bin"

cat > "${test_dir}/bin/nvidia-smi" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' \
  'GPU-AAAA, NVIDIA Test Blower A' \
  'GPU-BBBB, NVIDIA Test Blower B'
EOF

cat > "${test_dir}/bin/python3" <<'EOF'
#!/usr/bin/env bash
last_arg=${!#}
if [[ ${last_arg} == "--check" && ${GPU_UUIDS:-} != "${MOCK_EXPECTED_GPU_UUIDS:-}" ]]; then
    printf 'unexpected GPU_UUIDS: %s\n' "${GPU_UUIDS:-<empty>}" >&2
    exit 1
fi
printf 'mock python passed: %s\n' "${last_arg}"
EOF

cat > "${test_dir}/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
state_file=${MOCK_SYSTEMCTL_STATE_FILE:-}
case "${1:-}" in
    is-active)
        if [[ -n ${state_file} && -e ${state_file} ]]; then
            printf 'active\n'
            exit 0
        fi
        printf 'inactive\n'
        exit 3
        ;;
    enable)
        [[ -z ${state_file} ]] || printf 'active\n' > "${state_file}"
        ;;
    disable)
        [[ -z ${state_file} ]] || rm -f -- "${state_file}"
        ;;
    show)
        printf 'ActiveState=active\nSubState=running\nNRestarts=0\n'
        ;;
esac
exit 0
EOF

cat > "${test_dir}/bin/install" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${MOCK_INSTALL_LOG:?}"
exit 0
EOF

chmod +x "${test_dir}/bin/nvidia-smi" "${test_dir}/bin/python3" \
  "${test_dir}/bin/systemctl" "${test_dir}/bin/install"

export PATH="${test_dir}/bin:${PATH}"

output=$(MOCK_EXPECTED_GPU_UUIDS='GPU-AAAA,GPU-BBBB' \
  "${REPO_ROOT}/install.sh" --check-only --yes)
grep -q 'Detected and selected 2 NVIDIA GPU(s)' <<< "${output}"
grep -q 'compatibility check passed' <<< "${output}"
grep -q 'no files or fan settings changed' <<< "${output}"

output=$(MOCK_EXPECTED_GPU_UUIDS='GPU-BBBB' \
  "${REPO_ROOT}/install.sh" --check-only --yes --gpu GPU-BBBB)
grep -q 'Detected and selected 1 NVIDIA GPU(s)' <<< "${output}"
grep -q 'NVIDIA Test Blower B' <<< "${output}"

if "${REPO_ROOT}/install.sh" --check-only --yes --gpu GPU-MISSING \
    >/dev/null 2>&1; then
    printf 'missing-GPU test unexpectedly passed\n' >&2
    exit 1
fi

install_log="${test_dir}/install.log"
output=$(MOCK_EXPECTED_GPU_UUIDS='GPU-AAAA,GPU-BBBB' \
  MOCK_INSTALL_LOG="${install_log}" \
  "${REPO_ROOT}/install.sh" --no-start --yes)
grep -q 'service was not enabled or started' <<< "${output}"
[[ $(wc -l < "${install_log}") -eq 3 ]]

: > "${install_log}"
state_file="${test_dir}/systemctl.state"
output=$(MOCK_EXPECTED_GPU_UUIDS='GPU-AAAA,GPU-BBBB' \
  MOCK_INSTALL_LOG="${install_log}" \
  MOCK_SYSTEMCTL_STATE_FILE="${state_file}" \
  "${REPO_ROOT}/install.sh" --yes)
grep -q 'installation complete' <<< "${output}"
grep -q '^active$' "${state_file}"
[[ $(wc -l < "${install_log}") -eq 3 ]]

printf 'installer tests passed\n'
