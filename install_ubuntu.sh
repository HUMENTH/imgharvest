#!/usr/bin/env bash
# Ubuntu / Debian installer.   ./install_ubuntu.sh            -> static mode only
#                              ./install_ubuntu.sh --browser  -> + Playwright & Chromium (JS sites)
set -euo pipefail
cd "$(dirname "$0")"

SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
  echo ">> installing python3-venv"; $SUDO apt-get update -y; $SUDO apt-get install -y python3 python3-venv python3-pip
fi

python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt

if [ "${1:-}" = "--browser" ]; then
  # Ubuntu 26.04 needs Playwright >= 1.61 (pinned in requirements-browser.txt)
  pip install -r requirements-browser.txt
  python -m playwright install --with-deps chromium
fi
echo; echo "Done.  Start the UI with:  ./start_ui.sh      (check setup: ./.venv/bin/python -m imgharvest doctor)"
