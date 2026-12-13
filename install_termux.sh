#!/data/data/com.termux/files/usr/bin/bash
# Android (Termux) installer - STATIC mode, runs natively.
# Run it with:   bash install_termux.sh        (no exec bit needed)
#
# Why it copies the project to ~/imgharvest: Android's shared storage
# (/storage/emulated/0, /sdcard, Download folder) has no symlinks and no
# executable permission, so a Python venv (and ./scripts) cannot live there.
# Downloaded images can still be saved to the shared Download folder.
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/imgharvest"

pkg update -y
pkg install -y python python-pillow          # Pillow from Termux repo: no compiling

if [ "$SRC" != "$DEST" ]; then
  echo ">> copying project to $DEST"
  mkdir -p "$DEST"
  rm -rf "$DEST/.venv"
  cp -r "$SRC"/. "$DEST"/
  rm -rf "$DEST/.venv"                       # never carry over a half-built venv
fi
cd "$DEST"
chmod +x ./*.sh 2>/dev/null || true

python -m venv --system-site-packages .venv  # sees the pkg-installed Pillow
. .venv/bin/activate
pip install requests beautifulsoup4

if [ ! -d "$HOME/storage/downloads" ]; then
  echo ">> allow storage access (a permission popup will appear) so downloads can go to your Download folder"
  termux-setup-storage || true
fi

echo
echo "Installed in: $DEST"
echo "Start the UI:"
echo "    cd ~/imgharvest && bash start_ui.sh"
echo "then open  http://127.0.0.1:8765  in Chrome. Images are saved to Download/ImgHarvest."
echo "Tip: run  termux-wake-lock  before long crawls."
