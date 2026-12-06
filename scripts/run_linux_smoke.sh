#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 ]]; then
  echo "Usage: bash scripts/run_linux_smoke.sh PYTHON SMOKE_BUNDLE_DIR EVIDENCE_DIR" >&2
  exit 2
fi

release_python=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
bundle=$(realpath "$2")
evidence=$(mkdir -p "$3" && realpath "$3")
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
runner=$(dirname "$release_python")/azahar-mcp-run

if [[ -z "${AZAHAR_PATH:-}" ]]; then
  azahar_dir=$(mktemp -d "${RUNNER_TEMP:-/tmp}/azahar-app.XXXXXX")
  if [[ -z "${AZAHAR_SMOKE_KEEP_APPIMAGE:-}" ]]; then
    trap 'rm -rf "$azahar_dir"' EXIT
  fi
  curl --fail --location --silent --show-error --connect-timeout 15 --max-time 180 -o "$azahar_dir/azahar.AppImage" \
    https://github.com/azahar-emu/azahar/releases/download/2127.1/azahar.AppImage
  (
    cd "$azahar_dir"
    echo "da8c528b4af8a992a32e9dc1f388ba9a796b2d7fc481c53bd39533e049e099d1  azahar.AppImage" | sha256sum -c -
    # SquashFS starts at the end of the runtime in the pinned AppImage.
    unsquashfs -no-progress -o 944632 azahar.AppImage > /dev/null
  )
  export AZAHAR_PATH="$azahar_dir/squashfs-root/AppRun"
fi

export LIBGL_ALWAYS_SOFTWARE=1 QT_QPA_PLATFORM=xcb
xvfb-run --auto-servernum --server-args="-screen 0 1280x1024x24" bash -euc '
  openbox > "$4/openbox.log" 2>&1 &
  manager=$!
  trap "kill $manager 2>/dev/null || true" EXIT
  for _ in {1..50}; do
    if wmctrl -m >/dev/null 2>&1; then
      exec_status=0
      "$1" "$2/check_release_smoke.py" "$3" "$5" "$4" || exec_status=$?
      exit "$exec_status"
    fi
    sleep 0.1
  done
  echo "Openbox did not bring up an X11 window manager" >&2
  exit 1
' _ "$release_python" "$scripts" "$runner" "$evidence" "$bundle"
