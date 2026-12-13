#!/data/data/com.termux/files/usr/bin/bash
# Android: Ubuntu inside Termux (proot-distro) -> enables Playwright BROWSER mode.
# Run inside Termux with:  bash install_android_proot.sh
# Heavy: needs ~2-3 GB free storage and a good network.
set -e
cd "$(dirname "$0")"
pkg update -y
pkg install -y proot-distro
proot-distro list | grep -q "ubuntu.*installed" || proot-distro install ubuntu
ROOTFS="$PREFIX/var/lib/proot-distro/installed-rootfs/ubuntu"
rm -rf "$ROOTFS/root/imgharvest"; mkdir -p "$ROOTFS/root/imgharvest"
cp -r . "$ROOTFS/root/imgharvest/"
proot-distro login ubuntu -- bash -lc \
  "apt-get update -y && apt-get install -y python3 python3-venv python3-pip ca-certificates && cd /root/imgharvest && bash install_ubuntu.sh --browser"
# launcher lives in Termux home (shared storage can't hold executable files)
cat > "$HOME/start_ui_proot.sh" <<'EOS'
#!/data/data/com.termux/files/usr/bin/bash
# Starts the UI inside Ubuntu; downloads land in /sdcard/Download/ImgHarvest (run termux-setup-storage first).
exec proot-distro login ubuntu --bind /sdcard:/sdcard -- bash -lc \
  "cd /root/imgharvest && bash start_ui.sh --root /sdcard/Download/ImgHarvest $*"
EOS
chmod +x "$HOME/start_ui_proot.sh"
echo; echo "Done.  Run:  bash ~/start_ui_proot.sh   then open http://127.0.0.1:8765 in your phone browser."
