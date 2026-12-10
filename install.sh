#!/usr/bin/env bash
set -euo pipefail

# Cross-platform one-click installer for agy-gemini-bridge (Linux + macOS).
# Supports both local `./install.sh` and piped `curl -fsSL .../install.sh | bash`.
# Zero GNU readlink -f, zero external shared repo deps, zero Emoji.

DEFAULT_REPO_URL="${AGY_BRIDGE_REPO_URL:-https://github.com/tomato991/agy-gemini-bridge.git}"
DEFAULT_REPO_REF="${AGY_BRIDGE_REF:-main}"
DEFAULT_INSTALL_DIR="${AGY_BRIDGE_INSTALL_DIR:-${HOME}/.local/share/agy-gemini-bridge}"

_resolve_local_repo_dir() {
  local src="${BASH_SOURCE[0]:-}"
  if [ -z "${src}" ] || [ ! -f "${src}" ]; then
    return 1
  fi
  local dir
  while [ -L "${src}" ]; do
    dir="$(cd -P -- "$(dirname -- "${src}")" && pwd)"
    src="$(readlink -- "${src}")"
    [[ "${src}" != /* ]] && src="${dir}/${src}"
  done
  dir="$(cd -P -- "$(dirname -- "${src}")" && pwd)"
  if [ -f "${dir}/bridge.py" ] && [ -f "${dir}/dx_ops.py" ]; then
    printf '%s\n' "${dir}"
    return 0
  fi
  return 1
}

_bootstrap_remote_checkout() {
  local target="${DEFAULT_INSTALL_DIR}"
  case "${target}" in
    "~") target="${HOME}" ;;
    "~/"*) target="${HOME}/${target#~/}" ;;
  esac
  if ! command -v git >/dev/null 2>&1; then
    echo "Error: git is required for remote one-click install." >&2
    exit 1
  fi
  local is_dry=0
  local arg
  for arg in "$@"; do
    if [ "${arg}" = "--dry-run" ]; then
      is_dry=1
    fi
  done
  if [ -d "${target}/.git" ]; then
    echo "[bootstrap] existing checkout found at ${target}"
    if [ "${is_dry}" -eq 0 ]; then
      if [ -z "$(git -C "${target}" status --porcelain 2>/dev/null || true)" ]; then
        git -C "${target}" fetch origin "${DEFAULT_REPO_REF}" --quiet 2>/dev/null || true
        git -C "${target}" pull --ff-only origin "${DEFAULT_REPO_REF}" --quiet 2>/dev/null || true
      else
        echo "[bootstrap] local edits detected in ${target}; skipping git pull"
      fi
    else
      echo "[dry-run] would fast-forward ${target} from ${DEFAULT_REPO_URL}"
    fi
  else
    if [ "${is_dry}" -eq 1 ]; then
      echo "[dry-run] would clone ${DEFAULT_REPO_URL} (${DEFAULT_REPO_REF}) -> ${target}"
      exit 0
    fi
    echo "[bootstrap] cloning ${DEFAULT_REPO_URL} (${DEFAULT_REPO_REF}) -> ${target}..."
    mkdir -p "$(dirname -- "${target}")"
    git clone --depth 1 --branch "${DEFAULT_REPO_REF}" "${DEFAULT_REPO_URL}" "${target}"
  fi
  exec bash "${target}/install.sh" "$@"
}

if ! REPO_DIR="$(_resolve_local_repo_dir)"; then
  _bootstrap_remote_checkout "$@"
fi

PREFIX="${HOME}/.local"
MODE="hybrid"
BROWSER_POLICY="auto"
HOSTS="auto"
WAVE11_DEFAULTS=1
LEGACY_SKILL=0
AUTOSTART=1
INSTALL_SYSTEMD=0
WITH_SIDECAR=0
WITH_DRIVE=0
OFFLINE=0
FORCE=0
DRY_RUN=0
UNINSTALL=0
DEPLOY_MODE="symlink"

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]
   or: curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash
   or: curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- [OPTIONS]

Zero-friction one-click installer for agy-gemini-bridge (Linux & macOS).

Options:
  --prefix <dir>              Install CLI symlinks under <dir>/bin (default: ~/.local)
  --mode <mode>               Guard mode: hybrid | advisory | shadow | enforce | off (default: hybrid)
  --browser-policy <policy>   Browser launch policy: auto | existing-only | existing-first | warm-pool (default: auto)
  --hosts <spec>              Hosts to wire: auto | all | ultra | csv of agy,opencode,pi,omp,claude,amp,hermes,openclaw,fx (default: auto)
  --no-wave11-defaults        Skip writing Wave 10/11 recommended defaults into guard.json
  --symlink                   Symlink plugins/agy-gemini-bridge directly for zero-drift SSOT (default)
  --copy                      Copy plugins/agy-gemini-bridge instead of symlinking (fallback)
  --legacy-skill              Also symlink ~/.gemini/config/skills/agy-gemini-bridge
  --autostart                 Enable background sidecar + telemetry autostart (Linux systemd / macOS launchd; default ON)
  --no-autostart              Skip installing background autostart services (sidecar + telemetry)
  --systemd                   Alias for --autostart on Linux (kept for backward compatibility)
  --with-sidecar              Install sidecar background service (included in default --autostart)
  --with-drive                Initialize optional rclone Google Drive bus during setup
  --offline                   Skip live HTTPS reachability check during post-setup doctor
  --force                     Overwrite conflicting symlinks/files (with .bak backup) and update mode
  --dry-run                   Preview changes without modifying disk
  --uninstall                 Remove repo-owned CLI/plugin/skill/host links and autostart services (preserves archives & guard.json)
  -h, --help                  Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --prefix)
      [ "$#" -ge 2 ] || { echo "Error: --prefix requires an argument" >&2; exit 2; }
      PREFIX="$2"
      shift 2
      ;;
    --prefix=*)
      PREFIX="${1#*=}"
      shift
      ;;
    --mode)
      [ "$#" -ge 2 ] || { echo "Error: --mode requires an argument" >&2; exit 2; }
      MODE="$2"
      shift 2
      ;;
    --mode=*)
      MODE="${1#*=}"
      shift
      ;;
    --browser-policy)
      [ "$#" -ge 2 ] || { echo "Error: --browser-policy requires an argument" >&2; exit 2; }
      BROWSER_POLICY="$2"
      shift 2
      ;;
    --browser-policy=*)
      BROWSER_POLICY="${1#*=}"
      shift
      ;;
    --hosts)
      [ "$#" -ge 2 ] || { echo "Error: --hosts requires an argument" >&2; exit 2; }
      HOSTS="$2"
      shift 2
      ;;
    --hosts=*)
      HOSTS="${1#*=}"
      shift
      ;;
    --no-wave11-defaults)
      WAVE11_DEFAULTS=0
      shift
      ;;
    --legacy-skill)
      LEGACY_SKILL=1
      shift
      ;;
    --symlink)
      DEPLOY_MODE="symlink"
      shift
      ;;
    --copy)
      DEPLOY_MODE="copy"
      shift
      ;;
    --autostart)
      AUTOSTART=1
      shift
      ;;
    --no-autostart)
      AUTOSTART=0
      INSTALL_SYSTEMD=0
      WITH_SIDECAR=0
      shift
      ;;
    --systemd)
      AUTOSTART=1
      INSTALL_SYSTEMD=1
      WITH_SIDECAR=1
      shift
      ;;
    --with-sidecar)
      AUTOSTART=1
      WITH_SIDECAR=1
      shift
      ;;
    --with-drive)
      WITH_DRIVE=1
      shift
      ;;
    --offline)
      OFFLINE=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "${MODE}" in
  hybrid|advisory|shadow|enforce|off) ;;
  *)
    echo "Error: invalid --mode '${MODE}' (expected: hybrid, advisory, shadow, enforce, off)" >&2
    exit 2
    ;;
esac

case "${BROWSER_POLICY}" in
  auto|existing-only|existing-first|warm-pool) ;;
  *)
    echo "Error: invalid --browser-policy '${BROWSER_POLICY}' (expected: auto, existing-only, existing-first, warm-pool)" >&2
    exit 2
    ;;
esac

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required (>= 3.8) but was not found on PATH." >&2
  exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)'; then
  PY_VER="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo unknown)"
  echo "Error: Python >= 3.8 is required (found ${PY_VER})." >&2
  exit 1
fi

case "${PREFIX}" in
  "~") PREFIX="${HOME}" ;;
  "~/"*) PREFIX="${HOME}/${PREFIX#~/}" ;;
esac
BIN_DIR="${PREFIX%/}/bin"

realpath_py() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

link_cli_bin() {
  local name="$1"
  local src="${REPO_DIR}/bin/${name}"
  local dst="${BIN_DIR}/${name}"
  if [ ! -f "${src}" ]; then
    echo "Error: missing binary wrapper ${src}" >&2
    exit 1
  fi

  local src_real
  src_real="$(realpath_py "${src}")"

  if [ -L "${dst}" ] || [ -e "${dst}" ]; then
    if [ -L "${dst}" ] && [ ! -e "${dst}" ]; then
      echo "[relink] broken symlink at ${dst}"
      if [ "${DRY_RUN}" -eq 0 ]; then
        rm -f "${dst}"
      fi
    else
      local dst_real
      dst_real="$(realpath_py "${dst}")"
      if [ -L "${dst}" ] && [ "${dst_real}" = "${src_real}" ]; then
        echo "[ok] ${dst} -> ${src_real}"
        return 0
      fi
      if [ "${FORCE}" -eq 0 ]; then
        echo "Error: ${dst} already exists and points elsewhere. Re-run with --force to back up and replace." >&2
        exit 1
      fi
      if [ "${DRY_RUN}" -eq 0 ]; then
        if [ -L "${dst}" ]; then
          rm -f "${dst}"
        else
          local ts
          ts="$(date -u +%Y%m%dT%H%M%SZ)"
          mv "${dst}" "${dst}.bak.${ts}"
          echo "[backup] moved existing ${dst} -> ${dst}.bak.${ts}"
        fi
      else
        echo "[dry-run] would replace ${dst} -> ${src_real}"
        return 0
      fi
    fi
  fi

  if [ "${DRY_RUN}" -eq 1 ]; then
    echo "[dry-run] would symlink ${dst} -> ${src_real}"
  else
    mkdir -p "${BIN_DIR}"
    [ -x "${src}" ] || chmod +x "${src}"
    ln -s "${src_real}" "${dst}"
    echo "[linked] ${dst} -> ${src_real}"
  fi
}

unlink_cli_bin() {
  local name="$1"
  local src="${REPO_DIR}/bin/${name}"
  local dst="${BIN_DIR}/${name}"
  if [ ! -L "${dst}" ] && [ ! -e "${dst}" ]; then
    echo "[skip] ${dst} not present"
    return 0
  fi
  if [ ! -L "${dst}" ]; then
    echo "[skip] ${dst} is not a symlink (preserved)"
    return 0
  fi
  local src_real dst_real
  src_real="$(realpath_py "${src}")"
  dst_real="$(realpath_py "${dst}")"
  if [ -e "${dst}" ] && [ "${dst_real}" != "${src_real}" ] && [ "${FORCE}" -eq 0 ]; then
    echo "[skip] ${dst} points outside this repo (${dst_real}); pass --force to remove"
    return 0
  fi
  if [ "${DRY_RUN}" -eq 1 ]; then
    echo "[dry-run] would unlink ${dst}"
  else
    rm -f "${dst}"
    echo "[unlinked] ${dst}"
  fi
}

_render_launchd_plist() {
  local tmpl="$1"
  local dst="$2"
  local bridge_bin="${BIN_DIR}/agy-bridge"
  local log_dir="${HOME}/.cache/agy-guard"
  mkdir -p "$(dirname -- "${dst}")" "${log_dir}"
  python3 -B -c '
import sys, xml.sax.saxutils as xsu
from pathlib import Path
src, dst, bbin, bdir, ldir = sys.argv[1:6]
txt = Path(src).read_text(encoding="utf-8")
for k, v in (("__BRIDGE_BIN__", bbin), ("__BIN_DIR__", bdir), ("__LOG_DIR__", ldir)):
    txt = txt.replace(k, xsu.escape(v))
Path(dst).write_text(txt, encoding="utf-8")
' "${tmpl}" "${dst}" "${bridge_bin}" "${BIN_DIR}" "${log_dir}"
}

_can_activate_host_services() {
  if [ "${AGY_BRIDGE_SKIP_SERVICE_ACTIVATE:-0}" = "1" ]; then
    return 1
  fi
  if [ -n "${PYTEST_CURRENT_TEST:-}" ]; then
    return 1
  fi
  python3 -B -c '
import os, pwd, sys
try:
    real_home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    cur_home = os.path.realpath(os.environ.get("HOME", ""))
    sys.exit(0 if (real_home and cur_home == real_home) else 1)
except Exception:
    sys.exit(1)
' >/dev/null 2>&1
}

_uninstall_autostart_services() {
  local os_name="${AGY_BRIDGE_FAKE_UNAME:-$(uname -s 2>/dev/null || echo unknown)}"
  if [ "${os_name}" = "Linux" ]; then
    local unit_dst="${HOME}/.config/systemd/user"
    local u
    local any_u=0
    local can_act=0
    if _can_activate_host_services && command -v systemctl >/dev/null 2>&1; then
      can_act=1
    fi
    for u in agy-bridge-sidecar.service agy-bridge-telemetry.timer agy-bridge-telemetry.service agy-bridge-watch.service; do
      if [ -e "${unit_dst}/${u}" ] || [ -L "${unit_dst}/${u}" ]; then
        any_u=1
        if [ "${DRY_RUN}" -eq 1 ]; then
          echo "[dry-run] would disable and remove ${unit_dst}/${u}"
        else
          if [ "${can_act}" -eq 1 ]; then
            systemctl --user disable --now "${u}" >/dev/null 2>&1 || true
          fi
          rm -f "${unit_dst}/${u}"
          echo "[removed] ${unit_dst}/${u}"
        fi
      fi
    done
    if [ "${any_u}" -eq 1 ] && [ "${DRY_RUN}" -eq 0 ] && [ "${can_act}" -eq 1 ]; then
      systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
  elif [ "${os_name}" = "Darwin" ]; then
    local la_dir="${HOME}/Library/LaunchAgents"
    local uid_val
    uid_val="$(id -u 2>/dev/null || echo 501)"
    local can_act=0
    if _can_activate_host_services && command -v launchctl >/dev/null 2>&1; then
      can_act=1
    fi
    local p
    for p in com.agy-bridge.sidecar.plist com.agy-bridge.telemetry.plist; do
      if [ -e "${la_dir}/${p}" ] || [ -L "${la_dir}/${p}" ]; then
        if [ "${DRY_RUN}" -eq 1 ]; then
          echo "[dry-run] would bootout and remove ${la_dir}/${p}"
        else
          if [ "${can_act}" -eq 1 ]; then
            launchctl bootout "gui/${uid_val}" "${la_dir}/${p}" >/dev/null 2>&1 || launchctl unload -w "${la_dir}/${p}" >/dev/null 2>&1 || true
          fi
          rm -f "${la_dir}/${p}"
          echo "[removed] ${la_dir}/${p}"
        fi
      fi
    done
  fi
}

if [ "${UNINSTALL}" -eq 1 ]; then
  echo "Uninstalling agy-gemini-bridge symlinks, host hooks & autostart services (user archives and guard.json will be preserved)..."
  unlink_cli_bin "agy-bridge"
  unlink_cli_bin "bridge-usage"
  _uninstall_autostart_services

  GUARD_UNINSTALL_ARGS=()
  if [ "${DRY_RUN}" -eq 1 ]; then
    GUARD_UNINSTALL_ARGS+=(--dry-run)
  fi
  python3 -B "${REPO_DIR}/bridge.py" --no-sync guard uninstall ${GUARD_UNINSTALL_ARGS[@]+"${GUARD_UNINSTALL_ARGS[@]}"}
  PYTHONPATH="${REPO_DIR}${PYTHONPATH:+:$PYTHONPATH}" python3 -B -c '
import json, sys
from pathlib import Path
import dx_ops
res = dx_ops.sync_host_integrations(Path(sys.argv[1]), hosts="all", dry_run=(sys.argv[2] == "1"), force=(sys.argv[3] == "1"), uninstall=True)
print("[hosts]", json.dumps(res["results"], sort_keys=True))
' "${REPO_DIR}" "${DRY_RUN}" "${FORCE}"
  echo "Uninstall complete. User archives (bridge_work/, telemetry/) and guard.json were preserved."
  exit 0
fi

echo "Installing agy-gemini-bridge from ${REPO_DIR}..."
link_cli_bin "agy-bridge"
link_cli_bin "bridge-usage"

PATH_NEEDS_EXPORT=0
case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    PATH_NEEDS_EXPORT=1
    ;;
esac

SETUP_ARGS=(--mode "${MODE}" --browser-policy "${BROWSER_POLICY}" --hosts "${HOSTS}")
if [ "${WAVE11_DEFAULTS}" -eq 1 ]; then
  SETUP_ARGS+=(--wave11-defaults)
fi
if [ "${LEGACY_SKILL}" -eq 1 ]; then
  SETUP_ARGS+=(--legacy-skill)
fi
if [ "${WITH_DRIVE}" -eq 1 ]; then
  SETUP_ARGS+=(--with-drive)
fi
if [ "${OFFLINE}" -eq 1 ]; then
  SETUP_ARGS+=(--offline)
fi
if [ "${FORCE}" -eq 1 ]; then
  SETUP_ARGS+=(--force)
fi
if [ "${DRY_RUN}" -eq 1 ]; then
  SETUP_ARGS+=(--dry-run)
fi

if python3 -B "${REPO_DIR}/bridge.py" setup --help >/dev/null 2>&1; then
  PYTHONPATH="${REPO_DIR}${PYTHONPATH:+:$PYTHONPATH}" \
    python3 -B "${REPO_DIR}/bridge.py" --no-sync setup "${SETUP_ARGS[@]}"
else
  PYTHONPATH="${REPO_DIR}${PYTHONPATH:+:$PYTHONPATH}" \
    python3 -B "${REPO_DIR}/dx_ops.py" setup "${SETUP_ARGS[@]}"
fi

PLUGIN_DST="${HOME}/.gemini/config/plugins/agy-gemini-bridge"
if [ "${DEPLOY_MODE}" = "copy" ]; then
  if [ "${DRY_RUN}" -eq 1 ]; then
    echo "[dry-run] would copy ${REPO_DIR}/plugins/agy-gemini-bridge -> ${PLUGIN_DST}"
  else
    if [ -L "${PLUGIN_DST}" ]; then
      rm -f "${PLUGIN_DST}"
    elif [ -e "${PLUGIN_DST}" ]; then
      rm -rf "${PLUGIN_DST}"
    fi
    mkdir -p "$(dirname -- "${PLUGIN_DST}")"
    cp -R "${REPO_DIR}/plugins/agy-gemini-bridge" "${PLUGIN_DST}"
    echo "[copied] ${PLUGIN_DST} <- ${REPO_DIR}/plugins/agy-gemini-bridge"
  fi
fi

if [ "${AUTOSTART}" -eq 1 ] || [ "${INSTALL_SYSTEMD}" -eq 1 ] || [ "${WITH_SIDECAR}" -eq 1 ]; then
  OS_NAME="${AGY_BRIDGE_FAKE_UNAME:-$(uname -s 2>/dev/null || echo unknown)}"
  if [ "${OS_NAME}" = "Linux" ]; then
    UNIT_DST="${HOME}/.config/systemd/user"
    if [ "${DRY_RUN}" -eq 1 ]; then
      echo "[dry-run] would install & enable Linux systemd --user autostart units (sidecar + telemetry) in ${UNIT_DST}"
      echo "          (pass --no-autostart to opt out)"
    else
      mkdir -p "${UNIT_DST}"
      cp "${REPO_DIR}"/systemd/*.service "${UNIT_DST}/"
      cp "${REPO_DIR}"/systemd/*.timer "${UNIT_DST}/"
      if [ -f "${REPO_DIR}/deploy/agy-bridge-sidecar.service" ]; then
        cp "${REPO_DIR}/deploy/agy-bridge-sidecar.service" "${UNIT_DST}/"
      fi
      echo "[ok] installed Linux systemd --user autostart units into ${UNIT_DST}"
      if _can_activate_host_services && command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload >/dev/null 2>&1; then
        systemctl --user enable --now agy-bridge-telemetry.timer >/dev/null 2>&1 || true
        systemctl --user enable --now agy-bridge-sidecar.service >/dev/null 2>&1 || true
        echo "[ok] enabled autostart: agy-bridge-sidecar.service + agy-bridge-telemetry.timer"
      else
        echo "[info] systemd --user units staged (isolated HOME, test env, or session bus inactive); enable later with: systemctl --user daemon-reload && systemctl --user enable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer"
      fi
      echo "[note] Autostart (sidecar + telemetry) is ON by default. To disable manually anytime:"
      echo "       systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer"
    fi
  elif [ "${OS_NAME}" = "Darwin" ]; then
    LA_DIR="${HOME}/Library/LaunchAgents"
    SIDE_PLIST="${LA_DIR}/com.agy-bridge.sidecar.plist"
    TEL_PLIST="${LA_DIR}/com.agy-bridge.telemetry.plist"
    if [ "${DRY_RUN}" -eq 1 ]; then
      echo "[dry-run] would install & load macOS launchd autostart LaunchAgents in ${LA_DIR}"
      echo "          (pass --no-autostart to opt out)"
    else
      _render_launchd_plist "${REPO_DIR}/deploy/launchd/com.agy-bridge.sidecar.plist.tmpl" "${SIDE_PLIST}"
      _render_launchd_plist "${REPO_DIR}/deploy/launchd/com.agy-bridge.telemetry.plist.tmpl" "${TEL_PLIST}"
      echo "[ok] installed macOS launchd LaunchAgents into ${LA_DIR}"
      if _can_activate_host_services && command -v launchctl >/dev/null 2>&1; then
        UID_VAL="$(id -u 2>/dev/null || echo 501)"
        launchctl bootout "gui/${UID_VAL}" "${SIDE_PLIST}" >/dev/null 2>&1 || true
        launchctl bootout "gui/${UID_VAL}" "${TEL_PLIST}" >/dev/null 2>&1 || true
        launchctl bootstrap "gui/${UID_VAL}" "${SIDE_PLIST}" >/dev/null 2>&1 || launchctl load -w "${SIDE_PLIST}" >/dev/null 2>&1 || true
        launchctl bootstrap "gui/${UID_VAL}" "${TEL_PLIST}" >/dev/null 2>&1 || launchctl load -w "${TEL_PLIST}" >/dev/null 2>&1 || true
        echo "[ok] loaded macOS launchd agents: com.agy-bridge.sidecar + com.agy-bridge.telemetry"
      else
        echo "[info] macOS LaunchAgents staged (isolated HOME, test env, or launchctl unavailable)."
      fi
      echo "[note] Autostart (sidecar + telemetry) is ON by default. To disable manually anytime:"
      echo "       launchctl bootout gui/\$(id -u) ~/Library/LaunchAgents/com.agy-bridge.sidecar.plist ~/Library/LaunchAgents/com.agy-bridge.telemetry.plist"
    fi
  else
    echo "[skip] background autostart is supported on Linux (systemd) and macOS (launchd); detected ${OS_NAME}."
  fi
else
  echo "[skip] background autostart disabled via --no-autostart."
fi

if [ "${PATH_NEEDS_EXPORT}" -eq 1 ]; then
  echo ""
  echo "PATH notice: ${BIN_DIR} is not currently on your PATH."
  echo "Add this to your shell profile (~/.bashrc or ~/.zshrc) and run it now:"
  echo "  export PATH=\"${BIN_DIR}:\$PATH\""
fi
