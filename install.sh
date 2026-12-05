#!/usr/bin/env bash
set -euo pipefail

# Cross-platform standalone installer for agy-gemini-bridge (Linux + macOS).
# Zero GNU readlink -f, zero external shared repo deps, zero Emoji.

SOURCE="${BASH_SOURCE[0]}"
while [ -L "${SOURCE}" ]; do
  DIR="$(cd -P -- "$(dirname -- "${SOURCE}")" && pwd)"
  SOURCE="$(readlink -- "${SOURCE}")"
  [[ "${SOURCE}" != /* ]] && SOURCE="${DIR}/${SOURCE}"
done
REPO_DIR="$(cd -P -- "$(dirname -- "${SOURCE}")" && pwd)"

PREFIX="${HOME}/.local"
MODE="advisory"
BROWSER_POLICY="auto"
LEGACY_SKILL=0
INSTALL_SYSTEMD=0
WITH_DRIVE=0
OFFLINE=0
FORCE=0
DRY_RUN=0
UNINSTALL=0
DEPLOY_MODE="symlink"

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Zero-friction standalone installer for agy-gemini-bridge (Linux & macOS).

Options:
  --prefix <dir>              Install CLI symlinks under <dir>/bin (default: ~/.local)
  --mode <mode>               Guard mode: advisory | shadow | enforce | off (default: advisory)
  --browser-policy <policy>   Browser launch policy: auto | existing-only | existing-first | warm-pool (default: auto)
  --symlink                   Symlink plugins/agy-gemini-bridge directly for zero-drift SSOT (default)
  --copy                      Copy plugins/agy-gemini-bridge instead of symlinking (fallback)
  --legacy-skill              Also symlink ~/.gemini/config/skills/agy-gemini-bridge
  --systemd                   Install optional systemd --user units (Linux only)
  --with-drive                Initialize optional rclone Google Drive bus during setup
  --offline                   Skip live HTTPS reachability check during post-setup doctor
  --force                     Overwrite conflicting symlinks/files (with .bak backup) and update mode
  --dry-run                   Preview changes without modifying disk
  --uninstall                 Remove repo-owned CLI/plugin/skill symlinks (preserves user archives & config)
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
    --systemd)
      INSTALL_SYSTEMD=1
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
  advisory|shadow|enforce|off) ;;
  *)
    echo "Error: invalid --mode '${MODE}' (expected: advisory, shadow, enforce, off)" >&2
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

# Expand leading ~/ in PREFIX portably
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

if [ "${UNINSTALL}" -eq 1 ]; then
  echo "Uninstalling agy-gemini-bridge symlinks (user archives and guard.json will be preserved)..."
  unlink_cli_bin "agy-bridge"
  unlink_cli_bin "bridge-usage"

  GUARD_UNINSTALL_ARGS=()
  if [ "${DRY_RUN}" -eq 1 ]; then
    GUARD_UNINSTALL_ARGS+=(--dry-run)
  fi
  python3 -B "${REPO_DIR}/bridge.py" --no-sync guard uninstall ${GUARD_UNINSTALL_ARGS[@]+"${GUARD_UNINSTALL_ARGS[@]}"}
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

SETUP_ARGS=(--mode "${MODE}" --browser-policy "${BROWSER_POLICY}")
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

if [ "${INSTALL_SYSTEMD}" -eq 1 ]; then
  OS_NAME="$(uname -s 2>/dev/null || echo unknown)"
  if [ "${OS_NAME}" != "Linux" ]; then
    echo "[skip] --systemd is only supported on Linux (detected ${OS_NAME})."
  elif [ "${DRY_RUN}" -eq 1 ]; then
    echo "[dry-run] would copy systemd units to ${HOME}/.config/systemd/user/ and enable agy-bridge-telemetry.timer"
  else
    UNIT_DST="${HOME}/.config/systemd/user"
    mkdir -p "${UNIT_DST}"
    cp "${REPO_DIR}"/systemd/*.service "${UNIT_DST}/"
    cp "${REPO_DIR}"/systemd/*.timer "${UNIT_DST}/"
    echo "[ok] installed systemd user units into ${UNIT_DST}"
    if command -v systemctl >/dev/null 2>&1 && systemctl --user daemon-reload >/dev/null 2>&1; then
      systemctl --user enable --now agy-bridge-telemetry.timer >/dev/null 2>&1 || true
      echo "[ok] enabled agy-bridge-telemetry.timer"
    else
      echo "[warn] systemd user session unavailable; run 'systemctl --user daemon-reload && systemctl --user enable --now agy-bridge-telemetry.timer' in a desktop session."
    fi
  fi
fi

if [ "${PATH_NEEDS_EXPORT}" -eq 1 ]; then
  echo ""
  echo "PATH notice: ${BIN_DIR} is not currently on your PATH."
  echo "Add this to your shell profile (~/.bashrc or ~/.zshrc) and run it now:"
  echo "  export PATH=\"${BIN_DIR}:\$PATH\""
fi
