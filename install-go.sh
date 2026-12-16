#!/usr/bin/env bash
set -euo pipefail

# Zero-dependency Go single-binary installer for agy-gemini-bridge v4.0+.
# Downloads a verified GitHub Release archive or builds locally with --from-source.

REPO="${AGY_BRIDGE_REPO:-tomato991/agy-gemini-bridge}"
PREFIX="${AGY_BRIDGE_PREFIX:-$HOME/.local/bin}"
BIN_NAME="agy-bridge-go"
VERSION="latest"
FROM_SOURCE=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: install-go.sh [options]
  --version <tag>   Release tag to install (default: latest)
  --prefix <dir>    Install directory (default: ~/.local/bin)
  --as-primary      Install binary name as `agy-bridge` instead of `agy-bridge-go`
  --from-source     Build locally from go/ checkout using `go build`
  --dry-run         Print planned steps without modifying disk
  -h, --help        Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION="${2:?missing value for --version}"; shift 2 ;;
    --prefix) PREFIX="${2:?missing value for --prefix}"; shift 2 ;;
    --as-primary) BIN_NAME="agy-bridge"; shift ;;
    --from-source) FROM_SOURCE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

detect_platform() {
  local os arch
  os="$(uname -s | tr '[:upper:]' '[:lower:]')"
  arch="$(uname -m)"
  case "$os" in
    darwin|linux) ;;
    *) echo "Unsupported OS for install-go.sh: $os (use Windows release zip)" >&2; exit 1 ;;
  esac
  case "$arch" in
    x86_64|amd64) arch="amd64" ;;
    arm64|aarch64) arch="arm64" ;;
    *) echo "Unsupported CPU architecture: $arch" >&2; exit 1 ;;
  esac
  printf '%s/%s' "$os" "$arch"
}

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    echo "Neither sha256sum nor shasum found; refusing unverified binary." >&2
    exit 1
  fi
}

PLATFORM="$(detect_platform)"
OS="${PLATFORM%/*}"
ARCH="${PLATFORM#*/}"
DEST="${PREFIX}/${BIN_NAME}"

if [ "$FROM_SOURCE" -eq 1 ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  GO_SRC="${SCRIPT_DIR}/go"
  if [ ! -f "${GO_SRC}/go.mod" ]; then
    echo "go/go.mod not found next to install-go.sh; clone repo first." >&2
    exit 1
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] Would build ${GO_SRC}/cmd/agy-bridge -> ${DEST}"
    exit 0
  fi
  mkdir -p "$PREFIX"
  (cd "$GO_SRC" && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$DEST" ./cmd/agy-bridge)
  chmod 0755 "$DEST"
  echo "Installed ${DEST} (built from source):"
  "$DEST" version --json
  exit 0
fi

ARCHIVE="agy-bridge-${OS}-${ARCH}.tar.gz"
if [ "$VERSION" = "latest" ]; then
  BASE_URL="https://github.com/${REPO}/releases/latest/download"
else
  BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] Platform: ${OS}/${ARCH}"
  echo "[dry-run] Would download: ${BASE_URL}/${ARCHIVE}"
  echo "[dry-run] Would verify SHA-256 against: ${BASE_URL}/SHA256SUMS.txt"
  echo "[dry-run] Would install to: ${DEST}"
  exit 0
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

curl -fsSL "${BASE_URL}/${ARCHIVE}" -o "${TMP_DIR}/${ARCHIVE}"
curl -fsSL "${BASE_URL}/SHA256SUMS.txt" -o "${TMP_DIR}/SHA256SUMS.txt"

EXPECTED="$(awk -v f="$ARCHIVE" '$2 == f || $2 == ("*" f) {print $1; exit}' "${TMP_DIR}/SHA256SUMS.txt")"
if [ -z "$EXPECTED" ]; then
  echo "Checksum entry for ${ARCHIVE} not found in SHA256SUMS.txt; aborting." >&2
  exit 1
fi
ACTUAL="$(sha256_file "${TMP_DIR}/${ARCHIVE}")"
if [ "$EXPECTED" != "$ACTUAL" ]; then
  echo "SHA-256 mismatch for ${ARCHIVE}: expected ${EXPECTED}, got ${ACTUAL}" >&2
  exit 1
fi

tar -C "$TMP_DIR" -xzf "${TMP_DIR}/${ARCHIVE}"
mkdir -p "$PREFIX"
install -m 0755 "${TMP_DIR}/agy-bridge" "$DEST"
echo "Installed verified ${DEST} (${OS}/${ARCH}):"
"$DEST" version --json
"$DEST" doctor || true
